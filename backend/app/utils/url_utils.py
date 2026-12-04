"""URL utility functions for domain extraction and normalization."""

from urllib.parse import urlparse
import logging

logger = logging.getLogger(__name__)


def extract_domain(url: str, fallback: str = "") -> str:
    """
    Extract clean domain from URL with consistent normalization.

    This utility consolidates domain extraction logic used across the codebase
    to ensure consistency and reduce code duplication.

    Args:
        url: Full URL string (e.g., "https://www.bbc.co.uk/news/article")
        fallback: Value to return on error or invalid URL (default: empty string)

    Returns:
        Clean domain in lowercase without www prefix (e.g., "bbc.co.uk")

    Examples:
        >>> extract_domain("https://www.bbc.co.uk/news/article")
        "bbc.co.uk"
        >>> extract_domain("http://example.com/path")
        "example.com"
        >>> extract_domain("invalid-url", fallback="unknown")
        "unknown"
    """
    if not url:
        return fallback

    try:
        parsed = urlparse(url)
        domain = parsed.netloc

        # Remove www. prefix for consistency
        if domain.startswith('www.'):
            domain = domain[4:]

        # Validate domain is not empty or protocol-only
        if domain and domain not in ['', 'http:', 'https:']:
            return domain.lower()

        return fallback

    except Exception as e:
        logger.warning(f"Failed to extract domain from URL '{url}': {e}")
        return fallback


def is_pdf_url(url: str) -> bool:
    """True when the URL's PATH ends in ``.pdf`` (any case); the query and
    fragment are ignored. ``url.lower().endswith(".pdf")`` missed
    ``…summary.pdf?la=fr`` and sent the PDF down the HTML path, its bytes
    reaching the model as text (issues log #47). A PDF served with no
    ``.pdf`` in its URL at all is caught after the fetch, by content type
    (``EvidenceExtractor._extract_from_page``)."""
    if not url:
        return False
    try:
        return urlparse(url).path.lower().endswith(".pdf")
    except ValueError:
        return False
