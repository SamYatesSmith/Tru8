import base64
import logging
import asyncio
import random
from typing import Dict, Any, Optional
from urllib.parse import urlparse, parse_qs
import re
import requests
import trafilatura
from readability import Document
from youtube_transcript_api import YouTubeTranscriptApi
from app.core.config import settings
from app.utils.html_text import html_to_text
from app.core.url_safety import UnsafeUrlError, safe_get

# Note: PIL imports moved inside functions to prevent heavy ML libraries (numpy)
# from loading at startup. They will only load when image OCR is actually used.

logger = logging.getLogger(__name__)

# Browser-like User-Agents for sites that block bots
# Using common browser UA strings improves success rate
USER_AGENTS = [
    # Chrome on Windows (most common)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    # Firefox on Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    # Safari on macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15",
    # Chrome on macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
]


# The formats Pillow may try when the OCR path opens an uploaded image: exactly
# those of the upload route's extensions (checks.ACCEPTED_UPLOAD_EXTENSIONS).
# Anything else (TIFF, PSD, ICO, EPS, ...) is refused before its decoder runs,
# the same way a malformed file is (B2, audit/2026-12-03_b2_file_parsers_design.md).
ACCEPTED_IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "BMP", "WEBP")


class BaseIngester:
    """Base class for content ingesters"""

    def __init__(self):
        self.timeout = settings.PIPELINE_TIMEOUT_SECONDS

    async def sanitize_content(self, content: str, *, is_html: bool) -> str:
        """Normalise ingested content to plain text for claim extraction.

        ``is_html`` is required, so every caller states what it passes:
        True only for readability's summary HTML, which goes through
        ``html_to_text`` (script/style contents dropped, entities decoded).
        Plain text (trafilatura's text output, OCR, transcripts) is NOT parsed:
        any HTML parser loses words that look like tags (``x<y``). It used to
        go through bleach, which escaped ``&``/``<``/``>`` into the text the
        model read (``AT&amp;T``) - issues log #40,
        audit/2026-12-04_bleach_replacement_design.md.
        """
        if not content:
            return ""
        text = html_to_text(content) if is_html else content
        return re.sub(r"\s+", " ", text).strip()


class UrlIngester(BaseIngester):
    """Ingest content from URLs"""

    # Cookie consent / GDPR boilerplate patterns
    COOKIE_CONSENT_PATTERNS = [
        "cookie settings",
        "cookie policy",
        "cookie preferences",
        "manage cookies",
        "accept cookies",
        "reject cookies",
        "accept all",
        "reject all",
        "manage privacy",
        "privacy settings",
        "privacy preferences",
        "privacy dashboard",
        "consent to cookies",
        "cookie consent",
        "gdpr",
        "we use cookies",
        "this site uses cookies",
        "personal data",
        "partners use cookies",
        "legitimate interest",
        "manage preferences",
        "customise your choices",
        "customize your choices",
    ]

    def _is_cookie_consent_content(self, content: str) -> bool:
        """
        Detect if extracted content is primarily cookie consent boilerplate.
        Returns True if content appears to be a consent wall, not actual article.
        """
        if not content:
            return False

        content_lower = content.lower()
        word_count = len(content.split())

        # Count cookie/consent pattern matches
        pattern_matches = sum(
            1 for pattern in self.COOKIE_CONSENT_PATTERNS if pattern in content_lower
        )

        # If content is short AND has multiple consent patterns, it's likely a consent wall
        # Threshold: 3+ patterns in content under 500 words suggests consent wall
        if word_count < 500 and pattern_matches >= 3:
            logger.info(
                f"[INGEST] Cookie consent detected: {pattern_matches} patterns in {word_count} words"
            )
            return True

        # High density check: if >20% of patterns match in short content
        if word_count < 300 and pattern_matches >= 2:
            logger.info(
                f"[INGEST] Cookie consent detected (high density): {pattern_matches} patterns in {word_count} words"
            )
            return True

        return False

    def _get_browser_headers(self, user_agent: str) -> Dict[str, str]:
        """Return browser-like headers to avoid bot detection"""
        return {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9,en-US;q=0.8",
            "Accept-Encoding": "gzip, deflate",  # Removed 'br' (Brotli) - requests library has buggy Brotli support
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Cache-Control": "max-age=0",
        }

    async def process(self, url: str) -> Dict[str, Any]:
        """Fetch and extract content from URL"""
        try:
            # Use synchronous requests library to avoid asyncio DNS issues on Windows
            # Run in thread pool to keep async interface
            loop = asyncio.get_event_loop()

            def fetch_url() -> requests.Response:
                """Fetch URL with retry logic for 403 errors using different User-Agents"""
                # DISABLED: robots.txt checker was incorrectly blocking legitimate requests
                # For MVP: We access publicly available content for fact-checking purposes (fair use)
                # Note: robots.txt is advisory, not legally binding. We respect paywalls (HTTP 402).

                session = requests.Session()
                session.max_redirects = 5

                # Shuffle User-Agents to try different ones on each attempt
                user_agents = USER_AGENTS.copy()
                random.shuffle(user_agents)

                last_error = None
                for attempt, user_agent in enumerate(user_agents):
                    try:
                        headers = self._get_browser_headers(user_agent)
                        # F-SEC-02: safe_get validates the URL + every redirect
                        # hop. Replaces the previous allow_redirects=True path
                        # that would happily follow a 302 to http://10.0.0.1/.
                        response = safe_get(
                            url,
                            session=session,
                            timeout=self.timeout,
                            headers=headers,
                        )
                        response.raise_for_status()
                        return response

                    except UnsafeUrlError as e:
                        # Refuse to retry an SSRF-flagged URL with a different UA —
                        # the address resolution doesn't depend on UA. Fail fast.
                        logger.warning(f"Refusing unsafe URL {url}: {e}")
                        raise

                    except requests.HTTPError as e:
                        last_error = e
                        status_code = (
                            e.response.status_code if e.response is not None else 0
                        )

                        # For 403/429, try next User-Agent
                        if status_code in (403, 429) and attempt < len(user_agents) - 1:
                            logger.debug(
                                f"Got {status_code} on attempt {attempt + 1}, trying different User-Agent"
                            )
                            continue

                        # For other errors or final attempt, raise
                        raise

                # Should not reach here, but just in case
                raise last_error or requests.HTTPError("All User-Agent attempts failed")

            # Fetch content in thread pool to avoid blocking
            response = await loop.run_in_executor(None, fetch_url)

            # Extract with trafilatura (primary)
            extracted = trafilatura.extract(
                response.text,
                include_comments=False,
                include_tables=False,
                with_metadata=True,
                url=url,
            )

            if extracted:
                # Parse metadata (removed fast=True for compatibility)
                metadata = trafilatura.extract_metadata(response.text)

                content = await self.sanitize_content(extracted, is_html=False)

                # Check if content is actually usable
                if not content or len(content.strip()) < 50:
                    # Fall through to readability fallback
                    pass
                # Check for cookie consent wall
                elif self._is_cookie_consent_content(content):
                    return {
                        "success": False,
                        "error": "cookie_consent_wall",
                        "message": "This article appears to be behind a cookie consent wall. Please visit the URL directly, accept cookies, then copy and paste the article text instead.",
                        "metadata": {"url": url, "cookie_wall": True},
                    }
                else:
                    return {
                        "success": True,
                        "content": content,
                        "metadata": {
                            "title": metadata.title if metadata else "",
                            "author": metadata.author if metadata else "",
                            "date": metadata.date if metadata else "",
                            "url": url,
                            "word_count": len(content.split()),
                        },
                    }

            # Fallback to readability
            doc = Document(response.text)
            summary = doc.summary()

            if not summary:
                return {
                    "success": False,
                    "error": "Could not extract content from URL - both trafilatura and readability failed",
                    "metadata": {"url": url},
                }

            content = await self.sanitize_content(summary, is_html=True)

            # Final check - ensure we got actual content
            if not content or len(content.strip()) < 50:
                return {
                    "success": False,
                    "error": "Extracted content too short - URL may be behind paywall or block bot access",
                    "metadata": {"url": url},
                }

            # Check for cookie consent wall (readability fallback)
            if self._is_cookie_consent_content(content):
                return {
                    "success": False,
                    "error": "cookie_consent_wall",
                    "message": "This article appears to be behind a cookie consent wall. Please visit the URL directly, accept cookies, then copy and paste the article text instead.",
                    "metadata": {"url": url, "cookie_wall": True},
                }

            return {
                "success": True,
                "content": content,
                "metadata": {
                    "title": doc.title(),
                    "url": url,
                    "word_count": len(content.split()),
                    "extraction_method": "readability",
                },
            }

        except requests.Timeout:
            logger.error(f"Timeout fetching URL: {url}")
            return {"success": False, "error": "Request timeout", "content": ""}

        except requests.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else 0
            domain = urlparse(url).netloc

            if status_code == 402:
                # Paywall detected
                return {
                    "success": False,
                    "error": "Paywall detected - this content requires a subscription",
                    "content": "",
                    "metadata": {"paywall": True, "url": url},
                }
            elif status_code == 403:
                # Access forbidden - site is blocking automated access
                logger.warning(
                    f"Site {domain} blocked access (403 Forbidden) after all User-Agent attempts"
                )
                return {
                    "success": False,
                    "error": f"Site blocked access - {domain} does not allow automated fact-checking. Try pasting the article text directly",
                    "content": "",
                    "metadata": {"blocked": True, "url": url, "domain": domain},
                }
            elif status_code == 429:
                # Rate limited
                logger.warning(f"Rate limited by {domain}")
                return {
                    "success": False,
                    "error": "Rate limited - please try again in a few minutes",
                    "content": "",
                    "metadata": {"rate_limited": True, "url": url},
                }
            elif status_code == 404:
                return {
                    "success": False,
                    "error": "Page not found - the URL may be incorrect or the content removed",
                    "content": "",
                    "metadata": {"url": url},
                }
            else:
                logger.error(f"HTTP error fetching URL {url}: {e}")
                return {
                    "success": False,
                    "error": f"HTTP error ({status_code}) - unable to access this URL",
                    "content": "",
                    "metadata": {"url": url, "status_code": status_code},
                }

        except requests.exceptions.ConnectionError as e:
            # Connection errors (site dropped connection, DNS failure, etc.)
            error_str = str(e)
            if "RemoteDisconnected" in error_str or "Connection aborted" in error_str:
                logger.warning(f"Site {urlparse(url).netloc} dropped connection: {e}")
                return {
                    "success": False,
                    "error": f"Site refused connection - {urlparse(url).netloc} may be blocking automated access. Try pasting the article text directly.",
                    "content": "",
                    "metadata": {"blocked": True, "url": url},
                }
            else:
                logger.error(f"Connection error for URL {url}: {e}")
                return {
                    "success": False,
                    "error": "Connection failed - unable to reach the website. Please check the URL and try again.",
                    "content": "",
                }

        except Exception as e:
            logger.error(f"Error processing URL {url}: {e}")
            return {"success": False, "error": str(e), "content": ""}


class ImageIngester(BaseIngester):
    """Extract text from images using Gemini vision (preferred) or OpenAI vision (fallback)"""

    async def process(self, image_path: str) -> Dict[str, Any]:
        """Extract text from image.

        Strategy: try Gemini vision first (handles stylised text, infographics,
        varied fonts). Falls back to OpenAI vision if Gemini is unavailable.

        image_path may be a local filesystem path or a remote URL
        (S3/R2). Remote files are downloaded via the storage service first.
        """
        try:
            import io

            from PIL import Image

            # Load image bytes — download from storage if remote
            if image_path.startswith(("http://", "https://", "s3://")):
                from app.services.storage import storage_service

                image_bytes = await storage_service.download(image_path)
            else:
                # Local files only from our own uploads folder: never an
                # arbitrary path on the server (security sweep 2026-11-02, #5).
                from pathlib import Path

                uploads_dir = Path("uploads").resolve()
                resolved = Path(image_path).resolve()
                if uploads_dir not in resolved.parents:
                    logger.warning(f"[INGEST] refused image path outside uploads: {image_path!r}")
                    return {
                        "success": False,
                        "error": "Image not found",
                        "content": "",
                    }
                with open(resolved, "rb") as f:
                    image_bytes = f.read()

            # Check file size (6MB limit)
            max_size = 6 * 1024 * 1024
            if len(image_bytes) > max_size:
                return {
                    "success": False,
                    "error": "Image too large (max 6MB)",
                    "content": "",
                }

            image = Image.open(io.BytesIO(image_bytes), formats=ACCEPTED_IMAGE_FORMATS)

            # Detect MIME type from PIL format
            fmt = (image.format or "PNG").upper()
            mime_map = {
                "PNG": "image/png",
                "JPEG": "image/jpeg",
                "JPG": "image/jpeg",
                # Multi-picture JPEG (phone cameras): Pillow's JPEG opener
                # reports it as MPO. It used to fall through to image/png.
                "MPO": "image/jpeg",
                "GIF": "image/gif",
                "WEBP": "image/webp",
                "BMP": "image/bmp",
            }
            mime_type = mime_map.get(fmt, "image/png")

            # Try Gemini vision first
            extracted_text = await self._extract_with_gemini_vision(
                image_bytes, mime_type
            )
            extraction_method = "gemini_vision"

            # Fall back to OpenAI vision if Gemini failed
            if not extracted_text:
                logger.info(
                    "Gemini vision unavailable or failed, falling back to OpenAI vision"
                )
                extracted_text = await self._extract_with_openai_vision(
                    image_bytes, mime_type
                )
                extraction_method = "openai_vision"

            # Clean up extracted text
            content = await self.sanitize_content(extracted_text or "", is_html=False)

            if len(content.strip()) < 10:
                return {
                    "success": False,
                    "error": "Insufficient text extracted from image",
                    "content": content,
                }

            return {
                "success": True,
                "content": content,
                "metadata": {
                    "extraction_method": extraction_method,
                    "image_size": image.size if image else None,
                    "word_count": len(content.split()),
                },
            }

        except Exception as e:
            logger.error(f"Error processing image {image_path}: {e}")
            return {"success": False, "error": str(e), "content": ""}

    async def _extract_with_gemini_vision(
        self, image_bytes: bytes, mime_type: str
    ) -> Optional[str]:
        """Use Gemini vision to extract text from an image."""
        try:

            import httpx

            api_key = getattr(settings, "GOOGLE_AI_API_KEY", "")
            if not api_key:
                return None

            # Use the full flash model for vision — lite may not support multimodal
            model = getattr(settings, "MAPPING_GOOGLE_MODEL", "gemini-3.7-flash")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={api_key}"
            )

            b64_data = base64.b64encode(image_bytes).decode("utf-8")

            body = {
                "contents": [
                    {
                        "parts": [
                            {
                                "text": (
                                    "Extract ALL text visible in this image — every panel, section, card, and caption. "
                                    "The image may contain multiple distinct statements or claims side by side. "
                                    "Reproduce each one exactly as written, preserving the original wording. "
                                    "Separate each distinct statement with a blank line. "
                                    "Do not summarise, merge, or skip any text. "
                                    "Do not add commentary — only return the text from the image."
                                )
                            },
                            {"inline_data": {"mime_type": mime_type, "data": b64_data}},
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.1,
                    "maxOutputTokens": 2000,
                },
            }

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0)
            ) as client:
                response = await client.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    json=body,
                    timeout=30.0,
                )

            if response.status_code != 200:
                logger.warning("Gemini vision returned %d", response.status_code)
                return None

            result = response.json()
            text = result["candidates"][0]["content"]["parts"][0]["text"]
            logger.info(
                "[IMAGE OCR] Gemini vision extracted %d chars from image", len(text)
            )
            return text

        except Exception as e:
            logger.warning("Gemini vision extraction failed: %s", e)
            return None

    async def _extract_with_openai_vision(
        self, image_bytes: bytes, mime_type: str
    ) -> Optional[str]:
        """Fallback: use OpenAI GPT-4o-mini vision to extract text from an image."""
        try:
            import httpx

            api_key = getattr(settings, "OPENAI_API_KEY", "")
            if not api_key:
                return None

            b64_data = base64.b64encode(image_bytes).decode("utf-8")
            data_url = f"data:{mime_type};base64,{b64_data}"

            body = {
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Extract ALL text visible in this image — every panel, section, card, and caption. "
                                    "The image may contain multiple distinct statements or claims side by side. "
                                    "Reproduce each one exactly as written, preserving the original wording. "
                                    "Separate each distinct statement with a blank line. "
                                    "Do not summarise, merge, or skip any text. "
                                    "Do not add commentary — only return the text from the image."
                                ),
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": data_url, "detail": "high"},
                            },
                        ],
                    }
                ],
                "max_tokens": 2000,
                "temperature": 0.1,
            }

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0)
            ) as client:
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                    },
                    json=body,
                    timeout=30.0,
                )

            if response.status_code != 200:
                logger.warning("OpenAI vision returned %d", response.status_code)
                return None

            result = response.json()
            text = result["choices"][0]["message"]["content"]
            logger.info(
                "[IMAGE OCR] OpenAI vision extracted %d chars from image", len(text)
            )
            return text

        except Exception as e:
            logger.warning("OpenAI vision extraction failed: %s", e)
            return None


class VideoIngester(BaseIngester):
    """Extract transcripts from videos"""

    async def process(self, video_url: str) -> Dict[str, Any]:
        """Extract transcript from video URL"""
        try:
            # Check if YouTube video
            if self._is_youtube_url(video_url):
                return await self._process_youtube(video_url)

            # POST-RELEASE TODO: Add support for other video platforms (Vimeo, Dailymotion)
            return {
                "success": False,
                "error": "Unsupported video platform",
                "content": "",
            }

        except Exception as e:
            logger.error(f"Error processing video {video_url}: {e}")
            return {"success": False, "error": str(e), "content": ""}

    def _is_youtube_url(self, url: str) -> bool:
        """Check if URL is a YouTube video"""
        youtube_domains = ["youtube.com", "youtu.be", "m.youtube.com"]
        parsed = urlparse(url)
        return any(domain in parsed.netloc for domain in youtube_domains)

    def _extract_youtube_id(self, url: str) -> Optional[str]:
        """Extract YouTube video ID from URL"""
        parsed = urlparse(url)

        if "youtu.be" in parsed.netloc:
            return parsed.path.lstrip("/")

        if "youtube.com" in parsed.netloc:
            query = parse_qs(parsed.query)
            return query.get("v", [None])[0]

        return None

    async def _process_youtube(self, url: str) -> Dict[str, Any]:
        """Process YouTube video transcript"""
        try:
            video_id = self._extract_youtube_id(url)
            if not video_id:
                return {
                    "success": False,
                    "error": "Could not extract YouTube video ID",
                    "content": "",
                }

            # Get transcript in thread pool
            loop = asyncio.get_event_loop()
            transcript_list = await loop.run_in_executor(
                None,
                YouTubeTranscriptApi.get_transcript,
                video_id,
                ["en", "en-US", "en-GB"],  # Prefer English
            )

            # Combine transcript segments
            full_transcript = " ".join([entry["text"] for entry in transcript_list])

            # Check 8-minute limit (from project overview)
            duration = (
                transcript_list[-1]["start"] + transcript_list[-1]["duration"]
                if transcript_list
                else 0
            )
            if duration > 8 * 60:  # 8 minutes
                return {
                    "success": False,
                    "error": "Video too long (max 8 minutes for Quick mode)",
                    "content": full_transcript[:1000] + "...",  # Return partial
                }

            content = await self.sanitize_content(full_transcript, is_html=False)

            return {
                "success": True,
                "content": content,
                "metadata": {
                    "video_id": video_id,
                    "duration_seconds": duration,
                    "word_count": len(content.split()),
                    "transcript_segments": len(transcript_list),
                },
            }

        except Exception as e:
            # POST-RELEASE TODO: Fallback to Whisper API for videos without transcripts
            logger.warning(f"YouTube transcript failed for {url}: {e}")
            return {
                "success": False,
                "error": f"Transcript unavailable: {str(e)}",
                "content": "",
                "metadata": {"requires_whisper_fallback": True},
            }
