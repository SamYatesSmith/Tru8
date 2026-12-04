#!/usr/bin/env python3
"""Smoke-test the BUILT backend image's native and ML dependencies (P0.4).

Run inside the running production container by `.github/workflows/images.yml`:

    docker exec <container> python -m scripts.image_smoke
    python -m scripts.image_smoke pdf_parse images html   # a subset, by name

Each check prints one PASS/FAIL line; the exit code is non-zero if any failed.
These are the things a dependency upgrade (B2, B5, B6, the torch/transformers
line) can break while every unit test still passes, because the unit tests run
in a venv rather than this image, mock the model, or skip on missing native
libraries:

  embedding   SentenceTransformer.encode called DIRECTLY with the service's model
              name and options. The service itself cannot be used as the probe:
              `EmbeddingService.embed_text` returns a zero vector on an encode
              failure and reads the Redis cache first, so "loaded successfully"
              at boot proves load, not inference. Asserts real 384-d unit vectors
              and that a paraphrase scores closer than an unrelated sentence.
  pdf_parse   a generated multi-page PDF through `pdf_evidence`'s own parser
              (pypdf metadata + pdfplumber page search). The metadata reader
              swallows exceptions into fallback values, so exact values are
              asserted, not merely "no exception".
  images      Image.open + load, restricted to ingest's ACCEPTED_IMAGE_FORMATS
              exactly as the OCR path opens uploads, for every accepted format;
              a multi-picture JPEG (MPO) must open, a TIFF must be refused.
  html        bs4 + soupsieve: `.select()` works (soupsieve is imported by
              `import bs4`, so a broken one stops boot), and html_to_text
              (which replaced bleach, #40) gives the pinned text.
  pdf_render  WeasyPrint render with the PRODUCTION url fetcher
              (`checks._block_pdf_network_fetch`) and the embedded brand fonts:
              a valid PDF, the external <img> refused, the data: image served.
  brotli      an httpx Response with `content-encoding: br` decodes (httpx
              silently skips br when no brotli package is importable).

No network is used: the model is baked into the image at build time and the
image runs with HF_HUB_OFFLINE=1 (B3); CI also runs `embedding` with
`--network none` to prove it.
"""

from __future__ import annotations

import base64
import io
import os
import sys
import time
import traceback

# Run as `python -m scripts.image_smoke` from /app, or as a plain script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RESULTS: list[tuple[str, bool, str]] = []


def check(name):
    def wrap(fn):
        def run():
            started = time.time()
            try:
                detail = fn() or ""
                ok = True
            except Exception as exc:  # noqa: BLE001 — report every failure
                detail = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
                ok = False
            took = time.time() - started
            RESULTS.append((name, ok, detail))
            print(
                f"{'PASS' if ok else 'FAIL'} {name} ({took:.1f}s) {detail}", flush=True
            )

        run.check_name = name
        return run

    return wrap


# ── embedding ────────────────────────────────────────────────────────────────


def _load_model(model_name: str, revision: str):
    """Exactly as EmbeddingService loads it. In the image this runs with
    HF_HUB_OFFLINE=1, so it must come from the baked cache (B3)."""
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(model_name, revision=revision)


def _encode(model, texts):
    """Same call shape as EmbeddingService.embed_text."""
    return model.encode(texts, normalize_embeddings=True)


@check("embedding")
def embedding():
    import numpy as np

    from app.services.embeddings import EmbeddingService

    service = EmbeddingService()
    model = _load_model(service.model_name, service.model_revision)
    texts = [
        "The cat sat on the mat.",
        "A cat was sitting on the rug.",
        "Interest rates rose by a quarter of a percentage point.",
    ]
    vecs = np.asarray(_encode(model, texts), dtype=float)

    assert vecs.shape == (3, service.dimension), f"shape {vecs.shape}"
    norms = np.linalg.norm(vecs, axis=1)
    assert np.all(np.abs(norms - 1.0) < 1e-3), f"norms {norms.round(4).tolist()}"
    para = float(vecs[0] @ vecs[1])
    unrelated = float(vecs[0] @ vecs[2])
    assert para > 0.5, f"paraphrase cosine {para:.3f} <= 0.5"
    assert para - unrelated > 0.2, f"paraphrase {para:.3f} vs unrelated {unrelated:.3f}"
    offline = os.environ.get("HF_HUB_OFFLINE", "0")
    return f"model={service.model_name}@{service.model_revision[:8]} offline={offline} norms~1 paraphrase={para:.3f} unrelated={unrelated:.3f}"


# ── pdf_parse ────────────────────────────────────────────────────────────────

PDF_TITLE = "Annual Rainfall Statistics 2025"
PDF_AUTHOR = "Office for Weather Records"
PDF_PAGES = [
    "Introduction to the national weather records series.",
    "Annual rainfall in Exampleshire rose to 1200 millimetres in 2025.",
    "Appendix with station list and methodology notes.",
]


def _hand_built_pdf(page_texts) -> bytes:
    """A minimal valid PDF with an Info dictionary (as tests/unit/test_p0_pdf_metadata)."""
    n = len(page_texts)
    page_ids = [5 + 2 * i for i in range(n)]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            b"<< /Type /Pages /Kids ["
            + b" ".join(f"{p} 0 R".encode() for p in page_ids)
            + f"] /Count {n} >>".encode()
        ),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        4: f"<< /Title ({PDF_TITLE}) /Author ({PDF_AUTHOR}) >>".encode(),
    }
    for i, text in enumerate(page_texts):
        page_id, content_id = page_ids[i], page_ids[i] + 1
        stream = f"BT /F1 11 Tf 40 700 Td ({text}) Tj ET".encode()
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode()
        objects[content_id] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objects[num] + b"\nendobj\n"
    xref_at = len(out)
    size = max(objects) + 1
    out += f"xref\n0 {size}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, size):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {size} /Root 1 0 R /Info 4 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


@check("pdf_parse")
def pdf_parse():
    from app.services.pdf_evidence import PDFEvidenceExtractor

    pdf = _hand_built_pdf(PDF_PAGES)
    extractor = PDFEvidenceExtractor()
    meta = extractor._extract_pdf_metadata(io.BytesIO(pdf))
    assert meta["title"] == PDF_TITLE, meta
    assert meta["author"] == PDF_AUTHOR, meta
    assert meta["total_pages"] == 3, meta

    matches = extractor._search_pdf_for_claim(io.BytesIO(pdf), PDF_PAGES[1], 3)
    assert matches, "no passage matched"
    assert matches[0]["page_number"] == 2, matches[0]
    assert "1200 millimetres" in matches[0]["text"], matches[0]
    return "metadata + page-2 passage"


# ── images ───────────────────────────────────────────────────────────────────


@check("images")
def images():
    from PIL import Image

    from app.pipeline.ingest import ACCEPTED_IMAGE_FORMATS

    def saved(fmt, **kwargs):
        buf = io.BytesIO()
        Image.new("RGB", (32, 16), (10, 120, 200)).save(buf, format=fmt, **kwargs)
        return buf.getvalue()

    opened = []
    for fmt in ACCEPTED_IMAGE_FORMATS:
        with Image.open(io.BytesIO(saved(fmt)), formats=ACCEPTED_IMAGE_FORMATS) as img:
            img.load()
            assert img.format == fmt, f"{fmt} opened as {img.format}"
            assert img.size == (32, 16), f"{fmt} size {img.size}"
        opened.append(fmt)

    frames = [Image.new("RGB", (32, 16), c) for c in ((200, 0, 0), (0, 200, 0))]
    buf = io.BytesIO()
    frames[0].save(buf, format="MPO", save_all=True, append_images=frames[1:])
    with Image.open(io.BytesIO(buf.getvalue()), formats=ACCEPTED_IMAGE_FORMATS) as img:
        assert img.format == "MPO", f"MPO opened as {img.format}"
    opened.append("MPO")

    try:
        Image.open(io.BytesIO(saved("TIFF")), formats=ACCEPTED_IMAGE_FORMATS)
    except Exception as exc:  # noqa: BLE001
        assert "cannot identify image file" in str(exc), exc
    else:
        raise AssertionError("TIFF opened despite the formats allowlist")
    return ",".join(opened) + "; TIFF refused"


# ── html ─────────────────────────────────────────────────────────────────────


@check("html")
def html():
    import soupsieve
    from bs4 import BeautifulSoup

    from app.utils.html_text import html_to_text

    soup = BeautifulSoup(
        "<div><p>one</p><section><p>two</p></section></div>", "html.parser"
    )
    assert [p.text for p in soup.select("div > p")] == ["one"]
    assert soup.select_one("section p").text == "two"

    # html_to_text (replaced bleach, #40): script content dropped, entities
    # decoded, blocks separated, inline markup joined (3.<b>5</b>% stays 3.5%).
    out = " ".join(
        html_to_text(
            "<p>AT&amp;T 3.<b>5</b>%<script>x</script></p><p>next<br/>line</p>"
        ).split()
    )
    assert out == "AT&T 3.5% next line", out
    return f"soupsieve {soupsieve.__version__}, html_to_text ok"


# ── pdf_render ───────────────────────────────────────────────────────────────

EXTERNAL = "https://example.com/x.png"


@check("pdf_render")
def pdf_render():
    import weasyprint
    from PIL import Image

    from app.api.v1 import checks
    from app.core.pdf_assets import FONT_FACE_CSS

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (0, 128, 0)).save(buf, format="PNG")
    data_png = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    seen = []

    def spy(url, *args, **kwargs):
        try:
            result = checks._block_pdf_network_fetch(url, *args, **kwargs)
        except Exception:
            seen.append((url, "refused"))
            raise
        seen.append((url, "served"))
        return result

    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<style>{FONT_FACE_CSS}</style></head><body>"
        "<h1>Image smoke</h1>"
        f"<img src='{EXTERNAL}' alt='external'><img src='{data_png}' alt='inline'>"
        "</body></html>"
    )
    pdf = weasyprint.HTML(string=html, url_fetcher=spy).write_pdf()

    assert pdf[:5] == b"%PDF-", pdf[:16]
    assert (EXTERNAL, "refused") in seen, seen
    assert not [u for u, o in seen if o == "served" and not u.startswith("data:")], seen
    assert any(u.startswith("data:image/png") and o == "served" for u, o in seen), seen
    return f"{len(pdf)} bytes, external refused, {sum(o == 'served' for _, o in seen)} data: served"


# ── brotli ───────────────────────────────────────────────────────────────────


@check("brotli")
def brotli_decode():
    import brotli
    import httpx

    body = b"<html><body>brotli smoke</body></html>" * 20
    response = httpx.Response(
        200,
        headers={"content-encoding": "br", "content-type": "text/html"},
        content=brotli.compress(body),
    )
    assert response.content == body, f"got {response.content[:40]!r}"
    return f"{len(body)} bytes decoded"


ALL = (embedding, pdf_parse, images, html, pdf_render, brotli_decode)


def main(names: list[str]) -> int:
    known = {run.check_name: run for run in ALL}
    unknown = [n for n in names if n not in known]
    if unknown:
        print(f"unknown check(s): {', '.join(unknown)}; known: {', '.join(known)}")
        return 2
    for run in [known[n] for n in names] if names else ALL:
        run()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(
        f"IMAGE SMOKE: {len(RESULTS) - len(failed)}/{len(RESULTS)} passed"
        + (f"; FAILED: {', '.join(failed)}" if failed else ""),
        flush=True,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
