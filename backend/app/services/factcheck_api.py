import hashlib

import httpx
from app.core.url_safety import UnsafeUrlError, safe_async_client
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime, timedelta, timezone
from app.core.config import settings

logger = logging.getLogger(__name__)


class FactCheckAPI:
    """Google Fact Check Explorer API integration"""

    def __init__(self):
        self.api_key = settings.GOOGLE_FACTCHECK_API_KEY
        self.base_url = "https://factchecktools.googleapis.com/v1alpha1/claims:search"
        self.cache = {}  # Simple in-memory cache
        self.cache_ttl = timedelta(hours=24)

    async def search_fact_checks(
        self, claim_text: str, language: str = "en"
    ) -> List[Dict[str, Any]]:
        """
        Search for existing fact-checks for a claim.

        Args:
            claim_text: The claim to search for
            language: Language code (default: "en")

        Returns:
            List of fact-check results with normalized verdicts
        """
        if not self.api_key:
            logger.warning("Google Fact Check API key not configured")
            return []

        # Check cache
        cache_key = f"{claim_text}:{language}"
        if cache_key in self.cache:
            cached_result, cached_time = self.cache[cache_key]
            if datetime.now(timezone.utc) - cached_time < self.cache_ttl:
                logger.debug(f"Fact-check cache hit for: {claim_text[:50]}")
                return cached_result

        try:
            async with safe_async_client(timeout=10.0) as client:
                params = {
                    "key": self.api_key,
                    "query": claim_text,
                    "languageCode": language,
                }

                response = await client.get(self.base_url, params=params)
                response.raise_for_status()

                data = response.json()
                claims = data.get("claims", [])

                results = []
                seen_urls = set()
                for claim in claims:
                    for review in claim.get("claimReview", []):
                        result = self._parse_fact_check(claim, review)
                        if result:
                            url = result.get("url", "")
                            if url and url not in seen_urls:
                                seen_urls.add(url)
                                results.append(result)

                # Cache results
                self.cache[cache_key] = (results, datetime.now(timezone.utc))

                logger.info(
                    f"Found {len(results)} fact-checks for claim: {claim_text[:50]}"
                )
                return results

        except httpx.HTTPStatusError as e:
            logger.error(f"Fact Check API HTTP error: {e.response.status_code}")
            return []
        except Exception as e:
            logger.error(f"Fact Check API error: {e}")
            return []

    def _parse_fact_check(self, claim: Dict, review: Dict) -> Optional[Dict[str, Any]]:
        """
        Parse and normalize fact-check result.

        Args:
            claim: Original claim data
            review: ClaimReview data

        Returns:
            Normalized fact-check dictionary
        """
        try:
            publisher = review.get("publisher", {})
            rating = review.get("textualRating", "")

            return {
                "claim_text": claim.get("text", ""),
                "claim_date": claim.get("claimDate"),
                "claimant": claim.get("claimant", "Unknown"),
                "publisher": publisher.get("name", "Unknown"),
                "publisher_site": publisher.get("site"),
                "url": review.get("url", ""),
                "title": review.get("title", ""),
                "rating": rating,
                "normalized_rating": self._normalize_rating(rating),
                "review_date": review.get("reviewDate"),
                "language": review.get("languageCode", "en"),
            }
        except Exception as e:
            logger.warning(f"Failed to parse fact-check result: {e}")
            return None

    def _normalize_rating(self, rating: str) -> str:
        """
        Normalize different fact-check rating formats to standard categories.

        Maps various external fact-checker ratings to:
        - SUPPORTED (true, mostly true, correct)
        - CONTRADICTED (false, mostly false, incorrect, pants on fire)
        - UNCERTAIN (mixture, unproven, needs context)

        Args:
            rating: Original textual rating from external fact-checker

        Returns:
            Normalized rating category string
        """
        rating_lower = rating.lower()

        # Multi-word phrases first (order matters — prevents substring collisions)
        if "pants on fire" in rating_lower:
            return "CONTRADICTED"
        if "mostly true" in rating_lower:
            return "SUPPORTED"
        if "half true" in rating_lower:
            return "UNCERTAIN"
        if "mostly false" in rating_lower:
            return "UNCERTAIN"
        if "needs context" in rating_lower:
            return "UNCERTAIN"

        # Contradicted single-word checks (before Supported to prevent
        # "incorrect" matching "correct", "inaccurate" matching "accurate")
        if any(
            keyword in rating_lower
            for keyword in [
                "false",
                "incorrect",
                "inaccurate",
                "debunked",
                "misleading",
                "wrong",
            ]
        ):
            return "CONTRADICTED"

        # Supported/True
        if any(
            keyword in rating_lower
            for keyword in ["true", "correct", "accurate", "verified", "confirmed"]
        ):
            return "SUPPORTED"

        # Uncertain/Mixed
        if any(
            keyword in rating_lower
            for keyword in [
                "mixture",
                "mixed",
                "mostly",
                "unproven",
                "unclear",
                "unsubstantiated",
            ]
        ):
            return "UNCERTAIN"

        # Default to uncertain if we can't classify
        logger.debug(f"Unknown rating format: {rating}, defaulting to UNCERTAIN")
        return "UNCERTAIN"

    async def _extract_factcheck_text(self, url: str) -> Optional[str]:
        """Fetch and extract article text from a fact-check URL."""
        try:
            from app.services.evidence import EvidenceExtractor

            extractor = EvidenceExtractor()
            async with safe_async_client(timeout=10.0, follow_redirects=True) as client:
                response = await client.get(url)
                response.raise_for_status()
                # A PDF is not article HTML: its bytes would reach the model
                # as text (issues log #47). No text, the existing fallback.
                from app.services.pdf_evidence import is_pdf_response

                if is_pdf_response(response):
                    logger.info(f"[FACTCHECK] PDF response skipped: {url}")
                    return None
                content = extractor._extract_main_content(response.text, url)
                if content and len(content) > 50:
                    # Truncate at word boundary to avoid splitting text mid-word
                    truncated = content[:2000]
                    if len(content) > 2000:
                        last_space = truncated.rfind(" ")
                        if last_space > 1500:
                            truncated = truncated[:last_space]
                    return truncated
        except UnsafeUrlError as e:
            logger.warning(f"[URL LEDGER] dropped stage=unsafe_url url={url} reason={e}")
        except Exception as e:
            logger.warning(f"Failed to extract fact-check text from {url}: {e}")
        return None

    def convert_to_evidence(
        self,
        fact_check: Dict[str, Any],
        claim_text: str,
        extracted_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Convert fact-check result to Evidence format for pipeline integration.

        Args:
            fact_check: Parsed fact-check result
            claim_text: Original claim being checked
            extracted_text: Pre-extracted article text (if available)

        Returns:
            Evidence-compatible dictionary
        """
        # Without article text, the snippet must still carry the FINDING: the
        # claim that was rated, not only the rating. A snippet reading only
        # "Fact-check rating: False" was badged `supports` on two of three
        # blind-reviewed runs (2026-09-10) — a reader cannot tell WHAT was
        # false. Both the mapper and the blind reviewer see this text.
        rating = fact_check.get("rating", "Unknown")
        rated = (fact_check.get("claim_text") or "").strip()
        if extracted_text:
            snippet = extracted_text
        elif rated:
            snippet = f'Fact-check of the claim "{rated}" \u2014 rating: {rating}'
        else:
            snippet = f"Fact-check rating: {rating}"

        url = fact_check.get("url", "")
        ev_hash = hashlib.sha256((url + snippet).encode()).hexdigest()[:12]

        return {
            "evidence_id": f"ev-{ev_hash}",
            "source": fact_check.get("publisher", "Unknown"),
            "url": url,
            "title": fact_check.get("title", ""),
            "snippet": snippet,
            "published_date": fact_check.get("review_date"),
            "is_factcheck": True,
            "factcheck_publisher": fact_check.get("publisher"),
            "factcheck_rating": fact_check.get("rating"),
            "factcheck_date": fact_check.get("review_date"),
            "source_type": "factcheck",
        }


