"""HTML to plain text, for text that a model or a person reads (2026-12-04).

Replaces ``bleach.clean(html, tags=[], strip=True)`` (bleach is end-of-life,
issues log #40). bleach was a sanitiser used as a text extractor, and it showed:
it escaped ``&``/``<``/``>`` into the text (``AT&amp;T`` reached prompts and
claims), kept the CONTENT of ``<script>``/``<style>``/``<noscript>`` as text
(a "You need to enable JavaScript" banner was stored as evidence), and glued
words across block boundaries. nh3, the planned replacement, returned EMPTY
text for a 149 KB SEC filing whose ``<title>`` sat inside ``<body>``.
Design and measurements: audit/2026-12-04_bleach_replacement_design.md.

Input contract: HTML that readability/lxml has already serialised (every
caller passes ``Document(html).summary()``). Never raw page HTML: CPython's
``html.parser`` is quadratic on unterminated ``<`` runs, a shape lxml's
serialisation removes (issues log #45). And never plain text: any HTML parser
loses words that look like tags (``x<y``).
"""

from bs4 import BeautifulSoup

# Elements whose content is never readable text.
_NOT_TEXT = ("script", "style", "noscript", "template")

# Inline (phrasing) elements: their text runs on with its neighbours, so
# `inter<em>national</em>`, `3.<b>5</b>%` and `H<sub>2</sub>O` stay one word.
# Every other element (p, div, li, td, h1-h6, title, unknown tags …) is a
# boundary and gets a space on each side, so adjacent blocks never glue.
_INLINE = frozenset(
    """a abbr acronym b bdi bdo big cite code data del dfn em font i ins kbd
    label mark nobr q s samp small span strike strong sub sup time tt u var
    """.split()
)


def html_to_text(html: str) -> str:
    """Readable text of readability-serialised HTML: entities decoded, the
    contents of script/style/noscript/template dropped, a space at every block
    boundary and ``<br>``, none inside inline markup. Whitespace is not
    collapsed here; callers already normalise it."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(_NOT_TEXT):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.name in ("br", "wbr"):
            # html.parser turns a self-closing `<br/>` (what lxml serialises)
            # into a CONTAINER of the text after it: unwrap, never replace,
            # or that text is lost.
            if tag.name == "br":
                tag.insert_before(" ")
            tag.unwrap()
        elif tag.name not in _INLINE:
            tag.insert_before(" ")
            tag.insert_after(" ")
    return soup.get_text("")
