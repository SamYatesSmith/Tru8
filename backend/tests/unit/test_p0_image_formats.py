"""Every accepted upload format opens in the OCR ingest path (P0.3).

Guards B2 (pillow 10.3 -> 13, and ``Image.open(..., formats=[...])`` hardening
at ingest.py). The upload route accepts jpg/jpeg/png/gif/bmp/webp
(checks.py); each is generated here with Pillow and pushed through
``ImageIngester.process`` from the uploads folder, exactly as a check does.
The vision model is stubbed: what is pinned is that Pillow opens the file and
the MIME type handed to the model, not OCR quality.

A malformed file must fail the way it does today: a ``success: False`` result
with Pillow's "cannot identify image file" error, never an exception, and the
vision model never called.
"""

import io

import pytest
from PIL import Image

from app.pipeline.ingest import ImageIngester

# (Pillow save format, file extension, MIME handed to the vision model)
FORMATS = [
    ("JPEG", ".jpg", "image/jpeg"),
    ("JPEG", ".jpeg", "image/jpeg"),
    ("PNG", ".png", "image/png"),
    ("GIF", ".gif", "image/gif"),
    ("BMP", ".bmp", "image/bmp"),
    ("WEBP", ".webp", "image/webp"),
]

OCR_TEXT = "The quick brown fox jumps over the lazy dog in 2026."


def _image_bytes(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 16), (10, 120, 200)).save(buf, format=fmt)
    return buf.getvalue()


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
        calls.append(("gemini", mime_type, len(image_bytes)))
        return OCR_TEXT

    async def _openai(self, image_bytes, mime_type):
        calls.append(("openai", mime_type, len(image_bytes)))
        return None

    monkeypatch.setattr(ImageIngester, "_extract_with_gemini_vision", _gemini)
    monkeypatch.setattr(ImageIngester, "_extract_with_openai_vision", _openai)
    return calls


@pytest.mark.parametrize("fmt,ext,mime", FORMATS, ids=[f[1] for f in FORMATS])
async def test_accepted_format_opens_and_reaches_ocr(uploads, vision, fmt, ext, mime):
    """B2: Pillow opens every format the upload route accepts."""
    data = _image_bytes(fmt)
    path = uploads / f"img{ext}"
    path.write_bytes(data)

    result = await ImageIngester().process(f"uploads/img{ext}")

    assert result["success"] is True, result
    assert result["content"] == OCR_TEXT
    assert result["metadata"]["extraction_method"] == "gemini_vision"
    assert tuple(result["metadata"]["image_size"]) == (32, 16)
    assert vision == [("gemini", mime, len(data))]


async def test_malformed_image_fails_cleanly(uploads, vision):
    """B2: a file with an image extension that is not an image -> success False,
    Pillow's identification error, and no model call."""
    (uploads / "bad.png").write_bytes(b"\x89PNG\r\n\x1a\nthis is not really a png")

    result = await ImageIngester().process("uploads/bad.png")

    assert result["success"] is False
    assert "cannot identify image file" in result["error"]
    assert result["content"] == ""
    assert vision == []


def _variant_bytes(fmt: str, **kwargs) -> bytes:
    frames = [Image.new("RGB", (32, 16), c) for c in ((10, 120, 200), (200, 120, 10))]
    buf = io.BytesIO()
    if kwargs.pop("animated", False):
        frames[0].save(
            buf,
            format=fmt,
            save_all=True,
            append_images=frames[1:],
            duration=100,
            loop=0,
        )
    else:
        frames[0].save(buf, format=fmt, **kwargs)
    return buf.getvalue()


# (Pillow save format, save options, extension, MIME) — common real-world
# variants of the accepted formats (B2 review R10).
VARIANTS = [
    ("JPEG", {"progressive": True}, ".jpg", "image/jpeg"),
    ("GIF", {"animated": True}, ".gif", "image/gif"),
    ("WEBP", {"animated": True}, ".webp", "image/webp"),
]


@pytest.mark.parametrize(
    "fmt,opts,ext,mime",
    VARIANTS,
    ids=["progressive-jpeg", "animated-gif", "animated-webp"],
)
async def test_accepted_format_variants_open_and_reach_ocr(
    uploads, vision, fmt, opts, ext, mime
):
    """B2: progressive JPEG and animated GIF/WEBP still open in the OCR path."""
    data = _variant_bytes(fmt, **dict(opts))
    path = uploads / f"v{ext}"
    path.write_bytes(data)

    result = await ImageIngester().process(f"uploads/v{ext}")

    assert result["success"] is True, result
    assert tuple(result["metadata"]["image_size"]) == (32, 16)
    assert vision == [("gemini", mime, len(data))]
