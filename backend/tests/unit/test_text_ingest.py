"""bleach removed (issues log #40): what the ingest sanitiser and the evidence
fallback now hand on. audit/2026-12-04_bleach_replacement_design.md §2 T2-T3.
"""

import ast
import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from app.pipeline.ingest import BaseIngester
from app.services import evidence as ev

BACKEND = Path(__file__).resolve().parents[2]


def _sanitize(content, **kw):
    return asyncio.run(BaseIngester().sanitize_content(content, **kw))


def test_plain_text_is_not_parsed_or_escaped():
    """bleach escaped plain text (AT&T -> AT&amp;T) and dropped tag-like words."""
    text = "AT&T said 5 > 3 and x<y, while 3 <4.\n  Next   line"
    assert (
        _sanitize(text, is_html=False)
        == "AT&T said 5 > 3 and x<y, while 3 <4. Next line"
    )


def test_html_input_becomes_text():
    html = "<p>Rates &amp; <em>yields</em> rose 3.<b>5</b>%</p><script>x()</script><p>end</p>"
    assert _sanitize(html, is_html=True) == "Rates & yields rose 3.5% end"


def test_is_html_must_be_stated():
    """A future caller must say what it passes; it cannot fall into a default."""
    with pytest.raises(TypeError):
        _sanitize("<p>x</p>")


def test_every_ingest_call_site_states_the_right_input_kind():
    """Only readability's summary is HTML; trafilatura text, OCR and transcripts
    are plain text (design C1/C5)."""
    tree = ast.parse((BACKEND / "app/pipeline/ingest.py").read_text(encoding="utf-8"))
    seen = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "sanitize_content"
        ):
            arg = ast.unparse(node.args[0])
            kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
            seen[arg] = kw.get("is_html")
    assert seen == {
        "extracted": "False",
        "summary": "True",
        "extracted_text or ''": "False",
        "full_transcript": "False",
    }


def _fallback(summary_html: str):
    extractor = ev.EvidenceExtractor.__new__(ev.EvidenceExtractor)

    class Doc:
        def __init__(self, html):
            pass

        def summary(self):
            return summary_html

    with patch.object(ev.trafilatura, "extract", return_value=None), patch.object(
        ev, "Document", Doc
    ):
        return extractor._extract_main_content(
            "<html>ignored</html>", "https://example.org/x"
        )


def test_evidence_fallback_gives_decoded_text():
    """Shared by evidence retrieval, the fact-check article fetch and the
    COMPARE tab's article reader (all call _extract_main_content)."""
    body = (
        "<div><p>"
        + "The index rose 3.<b>5</b>% at AT&amp;T. " * 5
        + "</p><p>Second block.</p></div>"
    )
    out = _fallback(body)
    assert out.startswith("The index rose 3.5% at AT&T.")
    assert out.endswith("Second block.")
    assert "&amp;" not in out


def test_evidence_fallback_noscript_banner_is_not_evidence():
    """bleach stored this banner as the item's content (TRU-C1A0-0001 policymogul page)."""
    body = (
        '<body id="readabilityBody">\n    <noscript>You need to enable JavaScript to run '
        "this app. You need to enable JavaScript to run this app.</noscript>\n\n"
        '    <p id="root"></p>\n  </body>\n'
    )
    assert not _fallback(body)
