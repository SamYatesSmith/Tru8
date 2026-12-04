"""
PDF Evidence Extractor with Page Number Tracking
Extracts evidence from PDF documents with precise page citations
"""

import logging
import re
import asyncio
from typing import Dict, Any, List
from io import BytesIO
import httpx
from app.core.url_safety import UnsafeUrlError, safe_async_client

from app.utils.browser_headers import binary_fetch_headers

logger = logging.getLogger(__name__)

# ── Peak-memory guards (2026-07-23, check 46406547 outage) ──────────────────
# One 7.8MB treaty PDF (UK-EU TCA, gov.uk) measured ~600MB RSS through the
# pypdf parse below, and parses ran under the SHARED url-fetch semaphore
# (MAX_CONCURRENT_URL_FETCHES=25) — several treaty-sized PDFs in flight
# OOM-killed the container (SIGKILL: no exception, no Sentry, no lifespan
# guard, check row stuck 'processing'). Two mechanical guards:
#   1. Byte cap on the download (content-length precheck + streamed cap) —
#      oversize PDFs are skipped with a logged receipt, never buffered.
#   2. Module-wide parse semaphore of 1 — at most ONE PDF parse at a time,
#      so peak parse memory is ~one-PDF-sized regardless of fetch fan-out.
#      Large primary sources (the treaty itself) stay INCLUDED, just queued.
MAX_PDF_BYTES = 20 * 1024 * 1024
_PARSE_SEMAPHORE = asyncio.Semaphore(1)

_PDF_CONTENT_TYPES = frozenset(("application/pdf", "application/x-pdf"))


def is_pdf_response(response: httpx.Response) -> bool:
    """A fetched response that IS a PDF, whatever its URL says (issues log
    #47): content type ``application/pdf`` / ``application/x-pdf`` (parameters
    and case ignored — the corpus has ``application/pdf;charset=utf-8``), or
    the ``%PDF-`` header within the first 1 KB (servers that send
    ``application/octet-stream``; the PDF spec allows leading bytes before the
    header). The bytes are sniffed only when the content type is not
    ``text/*``: an HTML page that merely mentions "%PDF-1.7" near its top
    must stay HTML. Reads ``response.content`` only, never ``.text``."""
    ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype in _PDF_CONTENT_TYPES:
        return True
    if ctype.startswith("text/"):
        return False
    return b"%PDF-" in response.content[:1024]


class PDFEvidenceExtractor:
    """Extract evidence from PDFs with page-level precision"""

    def __init__(self):
        self.timeout = 30  # PDFs can be large
        self.max_pages_to_search = 200  # Prevent timeout on huge PDFs

    async def extract_evidence_from_pdf(
        self, url: str, claim: str, max_results: int = 3
    ) -> List[Dict[str, Any]]:
        """Download a PDF (streamed, hard byte cap) and return the evidence
        snippets that match ``claim``, with page numbers. ``[]`` on any
        failure: the caller treats that as no PDF evidence."""
        try:
            logger.info(f"Downloading PDF: {url}")
            # Same identification as the HTML evidence fetch — a PDF host that
            # rejects "python-httpx/<version>" blocks us just as readily, and a
            # blocked primary-source PDF is a silently lost citation.
            # follow_redirects (2026-12-04, PDF detection design): httpx does
            # not follow by default and raise_for_status raises on a 3xx, so
            # every .pdf URL that redirected (http->https, CDN) returned []
            # silently. safe_async_client still validates every hop.
            async with safe_async_client(
                timeout=self.timeout,
                follow_redirects=True,
                headers=binary_fetch_headers(),
            ) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    declared = int(response.headers.get("content-length") or 0)
                    if declared > MAX_PDF_BYTES:
                        logger.warning(
                            f"[PDF GUARD] skipped oversize PDF "
                            f"({declared} bytes > {MAX_PDF_BYTES} cap): {url}"
                        )
                        return []
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf += chunk
                        if len(buf) > MAX_PDF_BYTES:
                            logger.warning(
                                f"[PDF GUARD] skipped PDF exceeding "
                                f"{MAX_PDF_BYTES}-byte cap mid-stream: {url}"
                            )
                            return []
        except UnsafeUrlError as e:
            logger.warning(f"[URL LEDGER] dropped stage=unsafe_url url={url} reason={e}")
            return []
        except httpx.HTTPStatusError as e:
            # A8b: recoverable, caller treats [] as no PDF evidence available
            logger.warning(f"Failed to download PDF {url}: {e}")
            return []
        except Exception as e:
            # A8b: recoverable, caller treats [] as no PDF evidence available
            logger.warning(f"PDF extraction error for {url}: {e}")
            return []

        return await self.extract_from_bytes(bytes(buf), url, claim, max_results)

    async def extract_from_bytes(
        self, data: bytes, url: str, claim: str, max_results: int = 3
    ) -> List[Dict[str, Any]]:
        """Evidence snippets from PDF bytes already in hand — the download
        path above, and a PDF that arrived on the HTML fetch path because its
        URL did not say ``.pdf`` (issues log #47). The SAME guards for both:
        the byte cap (checked before queueing, so oversize bytes never wait
        for the semaphore) and the module-wide parse semaphore."""
        if len(data) > MAX_PDF_BYTES:
            logger.warning(
                f"[PDF GUARD] skipped PDF exceeding {MAX_PDF_BYTES}-byte cap "
                f"({len(data)} bytes): {url}"
            )
            return []
        try:
            pdf_bytes = BytesIO(data)

            # Run blocking PDF operations in executor to avoid blocking event
            # loop — serialised module-wide (memory guard 2): pypdf parse RSS
            # is ~75x file size, so concurrent parses are the OOM vector.
            loop = asyncio.get_running_loop()

            queued = loop.time()
            async with _PARSE_SEMAPHORE:
                waited = loop.time() - queued
                if waited >= 1:
                    logger.info(f"[PDF GUARD] parse waited {waited:.1f}s: {url}")
                # Extract metadata (blocking operation)
                metadata = await loop.run_in_executor(
                    None, self._extract_pdf_metadata, pdf_bytes
                )
                logger.info(
                    f"PDF metadata: {metadata['title']}, {metadata['total_pages']} pages"
                )

                # Search for relevant content (blocking operation)
                pdf_bytes.seek(0)  # Reset stream
                matches = await loop.run_in_executor(
                    None,
                    self._search_pdf_for_claim,
                    pdf_bytes,
                    claim,
                    metadata["total_pages"],
                )

            # Return top matches
            return matches[:max_results]

        except Exception as e:
            # A8b: recoverable, caller treats [] as no PDF evidence available
            logger.warning(f"PDF extraction error for {url}: {e}")
            return []

    def _extract_pdf_metadata(self, pdf_bytes: BytesIO) -> Dict[str, Any]:
        """Extract PDF metadata (title, author, pages)"""
        try:
            from pypdf import PdfReader

            reader = PdfReader(pdf_bytes)
            metadata = reader.metadata or {}

            return {
                "title": metadata.get("/Title", "Untitled Document"),
                "author": metadata.get("/Author", "Unknown"),
                "total_pages": len(reader.pages),
                "creation_date": metadata.get("/CreationDate", ""),
            }
        except Exception as e:
            logger.warning(f"Failed to extract PDF metadata: {e}")
            return {
                "title": "Document",
                "author": "Unknown",
                "total_pages": 0,
                "creation_date": "",
            }

    def _search_pdf_for_claim(
        self, pdf_bytes: BytesIO, claim: str, total_pages: int
    ) -> List[Dict[str, Any]]:
        """
        Search PDF for relevant passages matching claim.

        Returns list of matches with page numbers and relevance scores.
        """
        matches = []
        claim_keywords = self._extract_keywords(claim)

        # Use pdfplumber for better text extraction
        try:
            import pdfplumber

            with pdfplumber.open(pdf_bytes) as pdf:
                pages_to_search = min(len(pdf.pages), self.max_pages_to_search)
                logger.info(f"Searching {pages_to_search} pages for relevant content")

                for page_num in range(pages_to_search):
                    # Log progress every 20 pages for large PDFs
                    if page_num % 20 == 0 and page_num > 0:
                        logger.info(
                            f"PDF search progress: {page_num}/{pages_to_search} pages processed"
                        )

                    page = pdf.pages[page_num]
                    try:
                        page_text = page.extract_text()
                    finally:
                        # Memory guard 3 (2026-09-28, restart at 09:00 UTC):
                        # pdfplumber caches every parsed page's objects until
                        # the document closes. A 2.1 MB, 259-page PDF peaked at
                        # 1,175 MB over 200 pages this way, and 22 MB with each
                        # page released after reading. The 20 MB byte cap never
                        # saw it: memory scales with pages parsed, not bytes.
                        page.close()

                    if not page_text:
                        continue

                    # Calculate relevance score
                    relevance_score = self._calculate_relevance(
                        page_text, claim, claim_keywords
                    )

                    if relevance_score > 0.3:  # Threshold for relevance
                        # Extract relevant snippet from page
                        snippet = self._extract_relevant_snippet(
                            page_text, claim, claim_keywords
                        )

                        matches.append(
                            {
                                "text": snippet,
                                "page_number": page_num + 1,  # 1-indexed
                                "relevance_score": relevance_score,
                                "context_before": self._get_context(
                                    page_text, snippet, before=True
                                ),
                                "context_after": self._get_context(
                                    page_text, snippet, after=True
                                ),
                            }
                        )

        except Exception as e:
            # A8b: recoverable, caller treats [] as no matches found in PDF
            logger.warning(f"Error searching PDF: {e}")
            return []

        # Sort by relevance
        matches.sort(key=lambda x: x["relevance_score"], reverse=True)
        return matches

    def _extract_keywords(self, text: str) -> List[str]:
        """Extract important keywords from claim text"""
        # Remove stopwords and extract meaningful terms
        stopwords = {
            "the",
            "a",
            "an",
            "and",
            "or",
            "but",
            "in",
            "on",
            "at",
            "to",
            "for",
            "of",
            "with",
            "by",
        }
        words = re.findall(r"\b\w+\b", text.lower())
        keywords = [w for w in words if w not in stopwords and len(w) > 3]
        return keywords

    def _calculate_relevance(
        self, page_text: str, claim: str, keywords: List[str]
    ) -> float:
        """Calculate relevance score for page text"""
        page_lower = page_text.lower()
        claim_lower = claim.lower()

        # Exact phrase match (highest weight)
        if claim_lower in page_lower:
            return 1.0

        # Keyword density
        keyword_matches = sum(1 for kw in keywords if kw in page_lower)
        keyword_score = keyword_matches / len(keywords) if keywords else 0

        return keyword_score

    def _extract_relevant_snippet(
        self, page_text: str, claim: str, keywords: List[str], snippet_length: int = 300
    ) -> str:
        """Extract most relevant snippet from page"""
        sentences = re.split(r"[.!?]+", page_text)

        best_sentence_idx = 0
        best_score = 0

        # Find sentence with most keyword matches
        for idx, sentence in enumerate(sentences):
            sentence_lower = sentence.lower()
            score = sum(1 for kw in keywords if kw in sentence_lower)

            if score > best_score:
                best_score = score
                best_sentence_idx = idx

        # Extract snippet around best sentence
        start_idx = max(0, best_sentence_idx - 1)
        end_idx = min(len(sentences), best_sentence_idx + 2)

        snippet = ". ".join(sentences[start_idx:end_idx]).strip()

        # Truncate if too long
        if len(snippet) > snippet_length:
            snippet = snippet[:snippet_length] + "..."

        return snippet

    def _get_context(
        self, page_text: str, snippet: str, before: bool = False, after: bool = False
    ) -> str:
        """Get surrounding context for snippet"""
        # Find snippet position
        snippet_start = page_text.find(snippet)
        if snippet_start == -1:
            return ""

        if before:
            # Get 100 chars before
            context_start = max(0, snippet_start - 100)
            return "..." + page_text[context_start:snippet_start].strip()

        if after:
            # Get 100 chars after
            snippet_end = snippet_start + len(snippet)
            context_end = min(len(page_text), snippet_end + 100)
            return page_text[snippet_end:context_end].strip() + "..."

        return ""


# Singleton instance
_pdf_extractor_instance = None


def get_pdf_extractor() -> PDFEvidenceExtractor:
    """Get singleton PDFEvidenceExtractor instance"""
    global _pdf_extractor_instance
    if _pdf_extractor_instance is None:
        _pdf_extractor_instance = PDFEvidenceExtractor()
    return _pdf_extractor_instance
