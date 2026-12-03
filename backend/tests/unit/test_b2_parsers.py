"""B2 — untrusted-file parsers (audit/2026-12-03_b2_file_parsers_design.md).

T3  a real image in a format the upload route does not accept is refused by
    the OCR ingest path exactly as a malformed file is: Pillow is told which
    formats to try, so TIFF/ICO never reach their decoders.
T4  a multi-picture JPEG (MPO — what phone cameras write) still opens and is
    handed to the vision model as image/jpeg, not image/png.
T5  the ingest allowlist covers every extension the upload route accepts.
T6  bleach output on our two call shapes, pinned across the 6.1 -> 6.4 move,
    including the bare-"<" inputs 6.2 changed.
"""

import asyncio
import io

import bleach
import pytest
from PIL import Image

from app.api.v1.checks import ACCEPTED_UPLOAD_EXTENSIONS
from app.pipeline.ingest import ACCEPTED_IMAGE_FORMATS, BaseIngester, ImageIngester

OCR_TEXT = "The quick brown fox jumps over the lazy dog in 2026."


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "uploads"
    d.mkdir()
    return d


@pytest.fixture
def vision(monkeypatch):
    calls = []

    async def _gemini(self, image_bytes, mime_type):
        calls.append(("gemini", mime_type))
        return OCR_TEXT

    async def _openai(self, image_bytes, mime_type):
        calls.append(("openai", mime_type))
        return None

    monkeypatch.setattr(ImageIngester, "_extract_with_gemini_vision", _gemini)
    monkeypatch.setattr(ImageIngester, "_extract_with_openai_vision", _openai)
    return calls


def _saved(fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 16), (10, 120, 200)).save(buf, format=fmt, **kwargs)
    return buf.getvalue()


# ── T3 ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fmt", ["TIFF", "ICO", "PCX", "TGA"])
async def test_unaccepted_real_image_is_refused_like_a_malformed_file(
    uploads, vision, fmt
):
    """A genuine image in a format the route does not accept, renamed .png,
    must not be decoded: same failure as a malformed file, no model call."""
    data = _saved(fmt)
    with Image.open(io.BytesIO(data)) as img:  # sanity: Pillow CAN read it
        assert img.format == fmt
    (uploads / "x.png").write_bytes(data)

    result = await ImageIngester().process("uploads/x.png")

    assert result["success"] is False
    assert "cannot identify image file" in result["error"]
    assert vision == []


# ── T4 ───────────────────────────────────────────────────────────────────────


async def test_multi_picture_jpeg_opens_and_is_sent_as_jpeg(uploads, vision):
    frames = [Image.new("RGB", (32, 16), c) for c in ((200, 0, 0), (0, 200, 0))]
    buf = io.BytesIO()
    frames[0].save(buf, format="MPO", save_all=True, append_images=frames[1:])
    data = buf.getvalue()
    with Image.open(io.BytesIO(data)) as img:  # sanity: it really is an MPO
        assert img.format == "MPO"
    (uploads / "photo.jpg").write_bytes(data)

    result = await ImageIngester().process("uploads/photo.jpg")

    assert result["success"] is True, result
    assert vision == [("gemini", "image/jpeg")]


# ── T5 ───────────────────────────────────────────────────────────────────────


def test_ingest_allowlist_covers_every_accepted_upload_extension():
    registered = Image.registered_extensions()
    needed = {registered[ext] for ext in ACCEPTED_UPLOAD_EXTENSIONS}
    assert needed <= set(ACCEPTED_IMAGE_FORMATS), needed - set(ACCEPTED_IMAGE_FORMATS)
    # and nothing broader than the route admits
    assert set(ACCEPTED_IMAGE_FORMATS) == needed


# ── T6 ───────────────────────────────────────────────────────────────────────

HTML_IN = (
    "<p>Rates rose: a < b and x<y, 3 <4.</p><script>alert(1)</script>"
    '<a href="javascript:alert(1)">link</a><img src=x onerror=alert(1)>'
    '<div onclick="go()">Body &amp; <em>more</em></div><style>p{}</style> tail <'
)


def test_ingest_sanitiser_output_is_pinned():
    out = asyncio.run(BaseIngester().sanitize_content(HTML_IN))
    assert out == (
        "<p>Rates rose: a &lt; b and xalert(1)link</p>"
        "<div>Body &amp; <em>more</em></div>p{} tail &lt;"
    ), bleach.__version__


def test_evidence_text_strip_output_is_pinned():
    out = bleach.clean(HTML_IN, tags=[], strip=True)
    assert out == (
        "Rates rose: a &lt; b and xalert(1)link\nBody &amp; morep{} tail &lt;"
    ), bleach.__version__
