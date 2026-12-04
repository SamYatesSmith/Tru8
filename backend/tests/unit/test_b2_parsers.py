"""B2 — untrusted-file parsers (audit/2026-12-03_b2_file_parsers_design.md).

T3  a real image in a format the upload route does not accept is refused by
    the OCR ingest path exactly as a malformed file is: Pillow is told which
    formats to try, so TIFF/ICO never reach their decoders.
T4  a multi-picture JPEG (MPO — what phone cameras write) still opens and is
    handed to the vision model as image/jpeg, not image/png.
T5  the ingest allowlist covers every extension the upload route accepts.
T6  (retired 2026-12-04: bleach was removed, issues log #40; its successor is
    pinned in test_html_text.py and test_text_ingest.py.)
"""

import io

import pytest
from PIL import Image

from app.api.v1.checks import ACCEPTED_UPLOAD_EXTENSIONS
from app.pipeline.ingest import ACCEPTED_IMAGE_FORMATS, ImageIngester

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
