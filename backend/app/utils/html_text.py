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

Linear by construction: ONE iterative walk that reads the tree and never
changes it. A first version inserted spaces with ``insert_before`` /
``insert_after`` / ``unwrap``, each of which scans the parent's children, so a
flat page of N paragraphs cost O(N^2) (4,000 paragraphs 1.9 s; a 2.3 MB page
did not finish in two minutes) on the event loop. Iterative, not recursive,
so deep nesting cannot hit the recursion limit.
"""

from bs4 import BeautifulSoup, CData, NavigableString, Tag

# Elements whose content is never readable text.
_NOT_TEXT = frozenset(("script", "style", "noscript", "template"))

# Inline (phrasing) elements: their text runs on with its neighbours, so
# `inter<em>national</em>`, `3.<b>5</b>%` and `H<sub>2</sub>O` stay one word.
# Every other element (p, div, li, td, h1-h6, title, unknown tags …) is a
# boundary and gets a space on each side, so adjacent blocks never glue.
# `img` is inline for parity with bleach (`foo<img>bar` stayed `foobar`);
# ruby markup is inline so `<ruby>漢<rt>kan</rt></ruby>字` stays one word
# (the reading text itself is a RubyTextString, never yielded).
_INLINE = frozenset(
    """a abbr acronym b bdi bdo big cite code data del dfn em font i img ins
    kbd label mark nobr q rb rp rt rtc ruby s samp small span strike strong
    sub sup time tt u var wbr""".split()
)

# Exactly the string types `Tag.get_text()` yields by default: comments,
# doctypes, declarations and processing instructions are not text.
_TEXT_TYPES = (NavigableString, CData)

_BOUNDARY = object()  # marks the end of a block element on the stack


def html_to_text(html: str) -> str:
    """Readable text of readability-serialised HTML: entities decoded, the
    contents of script/style/noscript/template dropped, a space at every block
    boundary and ``<br>``, none inside inline markup. Whitespace is not
    collapsed here; callers already normalise it."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    out: list = []
    stack: list = list(reversed(soup.contents))
    while stack:
        node = stack.pop()
        if node is _BOUNDARY:
            out.append(" ")
            continue
        if type(node) in _TEXT_TYPES:
            out.append(str(node))
            continue
        if not isinstance(node, Tag) or node.name in _NOT_TEXT:
            continue
        # `br` gets a space; html.parser makes `<br/>` a CONTAINER of the
        # text after it, so its children are still walked.
        if node.name not in _INLINE:
            out.append(" ")
            if node.name != "br":
                stack.append(_BOUNDARY)
        stack.extend(reversed(node.contents))
    return "".join(out)
