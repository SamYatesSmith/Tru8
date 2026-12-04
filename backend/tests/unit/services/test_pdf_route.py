"""PDFs that reach the HTML fetch path (issues log #47).

audit/2026-12-04_pdf_detection_design.md §2. Three of the 14 PDFs in the bench
recordings had no `.pdf` path (hklaw `…summary.pdf?la=fr`, a Bank of England
working paper, an OSTI report): their bytes went down the HTML path and reached
the model as text. They are now read as PDFs, from the bytes already fetched.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services import evidence as ev
from app.services import factcheck_api
from app.services import pdf_evidence as pdfmod
from app.services.pdf_evidence import (
    MAX_PDF_BYTES,
    PDFEvidenceExtractor,
    is_pdf_response,
)
from app.services.search import SearchResult

PDF_BYTES = b"%PDF-1.5\r%\xe2\xe3\xcf\xd3 2648 0 obj <</Filter/FlateDecode>> stream"
MATCH = {
    "text": "The Act authorises $369 billion.",
    "page_number": 3,
    "relevance_score": 0.8,
    "context_before": "b",
    "context_after": "a",
}


class _NoTextResponse(httpx.Response):
    """`.text` must never be read for a PDF: it decodes the binary."""

    @property
    def text(self):  # pragma: no cover - the assertion is that it is not hit
        raise AssertionError("response.text read on a PDF")


def _resp(content, ctype, url="https://x.org/doc", cls=httpx.Response):
    return cls(
        200,
        headers={"content-type": ctype} if ctype else {},
        content=content,
        request=httpx.Request("GET", url),
    )


# ── is_pdf_response ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ctype",
    [
        "application/pdf",
        "application/pdf;charset=utf-8",
        "Application/PDF",
        "application/x-pdf",
    ],
)
def test_pdf_content_types(ctype):
    assert is_pdf_response(_resp(b"anything", ctype, cls=_NoTextResponse))


def test_octet_stream_with_pdf_header_within_1kb():
    assert is_pdf_response(
        _resp(PDF_BYTES, "application/octet-stream", cls=_NoTextResponse)
    )
    lead = b"\n" * 100 + PDF_BYTES  # the spec allows leading bytes
    assert is_pdf_response(_resp(lead, "application/octet-stream", cls=_NoTextResponse))
    assert not is_pdf_response(
        _resp(b"x" * 2000 + PDF_BYTES, "application/octet-stream")
    )


def test_html_is_not_pdf():
    assert not is_pdf_response(_resp(b"<html><p>%PDF mention</p></html>", "text/html"))
    # Verifier nit: a real HTML page naming the format must not be sniffed.
    page = b"<html><head><title>Export as %PDF-1.7</title></head></html>"
    assert not is_pdf_response(_resp(page, "text/html; charset=utf-8"))
    assert not is_pdf_response(_resp(b"<html></html>", None))


# ── _extract_from_page routing ───────────────────────────────────────────────


class _Client:
    def __init__(self, response):
        self.response = response
        self.get = AsyncMock(return_value=response)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _run(url, response=None):
    extractor = ev.EvidenceExtractor()
    sr = SearchResult(
        title="Doc", url=url, snippet="search snippet", published_date=None
    )
    client = _Client(response) if response is not None else None
    with patch.object(ev, "safe_async_client", lambda **kw: client), patch.object(
        PDFEvidenceExtractor, "extract_from_bytes", AsyncMock(return_value=[MATCH])
    ) as from_bytes, patch.object(
        PDFEvidenceExtractor,
        "extract_evidence_from_pdf",
        AsyncMock(return_value=[MATCH]),
    ) as from_url, patch.object(
        ev.trafilatura, "extract", side_effect=AssertionError("HTML path taken")
    ):
        out = asyncio.run(
            extractor._extract_from_page(sr, "claim", asyncio.Semaphore(1))
        )
    return out, from_bytes, from_url, client


@pytest.mark.parametrize(
    "ctype,body",
    [("application/pdf", PDF_BYTES), ("application/octet-stream", PDF_BYTES)],
)
def test_pdf_at_a_non_pdf_url_is_read_as_pdf_from_the_bytes(ctype, body):
    url = "https://www.bankofengland.co.uk/-/media/boe/files/working-paper/2024/fire-sales"
    out, from_bytes, from_url, client = _run(
        url, _resp(body, ctype, url, cls=_NoTextResponse)
    )
    assert out is not None and out.content_basis == "pdf"
    assert out.text == MATCH["text"] and out.title == "Doc (p. 3)"
    assert out.metadata["page_number"] == 3
    from_bytes.assert_awaited_once()
    assert from_bytes.await_args.args[0] == body  # the bytes in hand
    from_url.assert_not_awaited()  # no second request
    client.get.assert_awaited_once()


def test_pdf_suffix_hidden_by_a_query_takes_the_download_branch():
    url = "https://www.hklaw.com/-/media/files/2022/08/summary.pdf?la=fr"
    out, from_bytes, from_url, client = _run(url)
    assert out is not None and out.content_basis == "pdf"
    from_url.assert_awaited_once()
    from_bytes.assert_not_awaited()
    assert client is None  # the HTML client was never built


def test_html_still_takes_the_html_path():
    url = "https://news.example.org/story"
    html = b"<html><head><title>Story</title></head><body><p>Article.</p></body></html>"
    extractor = ev.EvidenceExtractor()
    sr = SearchResult(title="S", url=url, snippet="s", published_date=None)
    client = _Client(_resp(html, "text/html; charset=utf-8", url))
    with patch.object(ev, "safe_async_client", lambda **kw: client), patch.object(
        ev.EvidenceExtractor, "_extract_main_content", return_value="Article text."
    ) as main, patch.object(
        ev.EvidenceExtractor, "_find_relevant_snippet", AsyncMock(return_value="Article text.")
    ), patch.object(
        PDFEvidenceExtractor, "extract_from_bytes", AsyncMock(return_value=[MATCH])
    ) as from_bytes:
        out = asyncio.run(extractor._extract_from_page(sr, "claim", asyncio.Semaphore(1)))
    main.assert_called_once()
    from_bytes.assert_not_awaited()
    assert out is not None and out.content_basis == "full"


def test_routed_pdf_with_no_matching_page_returns_none():
    url = "https://www.osti.gov/pages/servlets/purl/1768585"
    extractor = ev.EvidenceExtractor()
    sr = SearchResult(title="R", url=url, snippet="s", published_date=None)
    client = _Client(_resp(PDF_BYTES, "application/pdf", url, cls=_NoTextResponse))
    with patch.object(ev, "safe_async_client", lambda **kw: client), patch.object(
        PDFEvidenceExtractor, "extract_from_bytes", AsyncMock(return_value=[])
    ):
        assert (
            asyncio.run(extractor._extract_from_page(sr, "claim", asyncio.Semaphore(1)))
            is None
        )


# ── extract_from_bytes guards ────────────────────────────────────────────────


def test_bytes_over_the_cap_are_refused_before_the_parse():
    with patch.object(
        PDFEvidenceExtractor,
        "_extract_pdf_metadata",
        side_effect=AssertionError("parsed"),
    ):
        out = asyncio.run(
            PDFEvidenceExtractor().extract_from_bytes(
                b"x" * (MAX_PDF_BYTES + 1), "u", "c"
            )
        )
    assert out == []


def test_bytes_and_download_share_one_parse_semaphore():
    """A routed PDF and a downloaded PDF never parse at the same time."""
    in_parse = max_in_parse = 0

    def slow_metadata(self, pdf_bytes):
        nonlocal in_parse, max_in_parse
        import time

        in_parse += 1
        max_in_parse = max(max_in_parse, in_parse)
        time.sleep(0.05)
        in_parse -= 1
        return {"title": "t", "total_pages": 1}

    class _Stream:
        status_code = 200
        headers = {"content-length": "13"}

        def raise_for_status(self):
            pass

        async def aiter_bytes(self):
            yield b"%PDF-1.4 tiny"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

    class _StreamClient:
        def stream(self, m, u):
            return _Stream()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *e):
            return False

    async def both():
        x = PDFEvidenceExtractor()
        await asyncio.gather(
            x.extract_from_bytes(b"%PDF-1.4 a", "u1", "c"),
            x.extract_evidence_from_pdf("https://a.org/b.pdf", "c"),
            x.extract_from_bytes(b"%PDF-1.4 c", "u3", "c"),
        )

    with patch.object(
        pdfmod.httpx, "AsyncClient", lambda **kw: _StreamClient()
    ), patch.object(
        PDFEvidenceExtractor, "_extract_pdf_metadata", slow_metadata
    ), patch.object(
        PDFEvidenceExtractor, "_search_pdf_for_claim", lambda *a: []
    ):
        asyncio.run(both())
    assert max_in_parse == 1


def test_pdf_download_follows_redirects():
    """httpx does not follow redirects by default and raise_for_status raises
    on a 3xx, so every redirecting .pdf URL returned [] silently."""
    seen = {}

    def factory(**kw):
        seen.update(kw)
        raise RuntimeError("stop after construction")

    with patch.object(pdfmod.httpx, "AsyncClient", factory):
        asyncio.run(
            PDFEvidenceExtractor().extract_evidence_from_pdf("https://a.org/r.pdf", "c")
        )
    assert seen.get("follow_redirects") is True


# ── fact-check article fetch ─────────────────────────────────────────────────


def test_factcheck_fetch_skips_a_pdf_response():
    url = "https://factcheck.example.org/report"
    client = _Client(_resp(PDF_BYTES, "application/pdf", url, cls=_NoTextResponse))
    svc = factcheck_api.FactCheckAPI.__new__(factcheck_api.FactCheckAPI)
    with patch.object(factcheck_api, "safe_async_client", lambda **kw: client):
        assert asyncio.run(svc._extract_factcheck_text(url)) is None


# ── a real PDF through extract_from_bytes, no mocks ──────────────────────────


def test_real_pdf_bytes_give_a_page_numbered_match():
    """Verifier nit: every other test mocks the parse. A hand-written 3-page
    PDF (the P0.3 fixture) through extract_from_bytes cites page 2."""
    from tests.unit.test_p0_pdf_metadata import PAGE_TEXT, _pdf

    out = asyncio.run(
        PDFEvidenceExtractor().extract_from_bytes(
            _pdf(PAGE_TEXT),
            "https://example.gov/rainfall",
            "Annual rainfall in Exampleshire rose to 1200 millimetres in 2025",
            max_results=1,
        )
    )
    assert len(out) == 1 and out[0]["page_number"] == 2
    assert "1200 millimetres" in out[0]["text"]
