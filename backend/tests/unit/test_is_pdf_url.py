"""is_pdf_url (issues log #47, audit/2026-12-04_pdf_detection_design.md §2)."""

import pytest

from app.utils.url_utils import is_pdf_url


@pytest.mark.parametrize(
    "url",
    [
        "https://a.org/r.pdf",
        "https://a.org/R.PDF",
        "https://www.hklaw.com/-/media/files/2022/08/080822inflationreductionactsummary.pdf?la=fr",
        "https://a.org/r.pdf#page=2",
        "https://a.org/r.pdf?",
    ],
)
def test_pdf_paths(url):
    assert is_pdf_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.bankofengland.co.uk/-/media/boe/files/working-paper/2024/fire-sales-of-safe-assets",
        "https://a.org/pdf/viewer",
        "https://a.org/view?file=a.pdf",
        "https://a.org/r.pdfx",
        "",
        None,
        "http://[::1",
    ],
)
def test_not_pdf_paths(url):
    assert not is_pdf_url(url)
