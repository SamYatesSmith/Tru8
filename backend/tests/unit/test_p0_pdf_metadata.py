"""A real PDF through the evidence parser, no mocks (P0.3).

Guards B2 (``PyPDF2`` -> ``pypdf``; pdfplumber stays). The PDF is written by
hand here — plain PDF syntax with a byte-exact xref table — so the fixture does
not depend on the library being swapped. Pinned: title, author, page count and
the raw creation-date string returned by ``_extract_pdf_metadata``, and the
page number ``_search_pdf_for_claim`` cites for a matching passage.
"""

from io import BytesIO

from app.services.pdf_evidence import PDFEvidenceExtractor

TITLE = "Annual Rainfall Statistics 2025"
AUTHOR = "Office for Weather Records"
CREATED = "D:20250314093000Z"

PAGE_TEXT = [
    "Introduction to the national weather records series.",
    "Annual rainfall in Exampleshire rose to 1200 millimetres in 2025.",
    "Appendix with station list and methodology notes.",
]


def _pdf(page_texts, title=TITLE, author=AUTHOR, created=CREATED) -> bytes:
    """A minimal, valid multi-page PDF with an Info dictionary."""
    n = len(page_texts)
    # Object numbering: 1 catalog, 2 pages, 3 font, 4 info,
    # then (page, content) pairs from 5.
    page_ids = [5 + 2 * i for i in range(n)]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            b"<< /Type /Pages /Kids ["
            + b" ".join(f"{p} 0 R".encode() for p in page_ids)
            + f"] /Count {n} >>".encode()
        ),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        4: f"<< /Title ({title}) /Author ({author}) /CreationDate ({created}) >>".encode(),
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
    out += f"xref\n0 {size}\n".encode()
    out += b"0000000000 65535 f \n"
    for num in range(1, size):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {size} /Root 1 0 R /Info 4 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def test_metadata_is_read_from_a_real_pdf():
    """B2: title, author, page count and creation date, as returned today."""
    meta = PDFEvidenceExtractor()._extract_pdf_metadata(BytesIO(_pdf(PAGE_TEXT)))

    assert meta == {
        "title": TITLE,
        "author": AUTHOR,
        "total_pages": 3,
        "creation_date": CREATED,
    }
    # Plain strings, not library objects: callers put them into evidence dicts.
    assert all(isinstance(meta[k], str) for k in ("title", "author", "creation_date"))


def test_missing_info_falls_back_to_defaults():
    """B2: a PDF without Title/Author keeps today's defaults."""
    pdf = _pdf(PAGE_TEXT[:2]).replace(
        f"/Title ({TITLE}) /Author ({AUTHOR}) ".encode(),
        b" " * len(f"/Title ({TITLE}) /Author ({AUTHOR}) "),
    )
    meta = PDFEvidenceExtractor()._extract_pdf_metadata(BytesIO(pdf))

    assert meta["title"] == "Untitled Document"
    assert meta["author"] == "Unknown"
    assert meta["total_pages"] == 2
    assert meta["creation_date"] == CREATED


def test_garbage_bytes_fall_back_without_raising():
    """B2: an unparseable file returns the fallback metadata, never raises."""
    meta = PDFEvidenceExtractor()._extract_pdf_metadata(BytesIO(b"not a pdf at all"))

    assert meta == {
        "title": "Document",
        "author": "Unknown",
        "total_pages": 0,
        "creation_date": "",
    }


def test_matching_passage_cites_its_page():
    """B2: the passage search (pdfplumber) cites the right 1-based page."""
    matches = PDFEvidenceExtractor()._search_pdf_for_claim(
        BytesIO(_pdf(PAGE_TEXT)),
        "Annual rainfall in Exampleshire rose to 1200 millimetres in 2025",
        3,
    )

    assert matches, "the passage on page 2 should match"
    assert matches[0]["page_number"] == 2
    assert "1200 millimetres" in matches[0]["text"]
