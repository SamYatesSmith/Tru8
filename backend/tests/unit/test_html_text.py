"""html_to_text replaces bleach as the HTML-to-text step (issues log #40).

audit/2026-12-04_bleach_replacement_design.md §2 T1. Each case is a shape
measured on the bench's recorded pages or a fault bleach/nh3 showed.
"""

import re

from app.utils.html_text import html_to_text


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def test_script_style_noscript_template_contents_are_not_text():
    html = (
        "<p>kept</p><script>alert(1)</script><style>p{color:red}</style>"
        "<noscript>enable JS</noscript><template><p>tpl</p></template>"
    )
    assert _norm(html_to_text(html)) == "kept"


def test_a_noscript_only_page_gives_no_text():
    """bleach stored this banner as evidence content (TRU-A3E8 TikTok page)."""
    html = (
        '<body id="readabilityBody">\n    <noscript>You need to enable '
        'JavaScript to run this app.</noscript>\n\n    <p id="root"></p>\n  </body>\n'
    )
    assert _norm(html_to_text(html)) == ""


def test_entities_are_decoded_not_escaped():
    out = _norm(
        html_to_text("<p>AT&amp;T: 5 &gt; 3 &amp; 2 &lt; 4, a&nbsp;b &copy;</p>")
    )
    assert out == "AT&T: 5 > 3 & 2 < 4, a b ©"
    assert "&amp;" not in out and "&gt;" not in out


def test_adjacent_blocks_are_not_glued():
    """bleach glued words across blocks on the SEC 6-K (21,610 vs 23,428 words)."""
    assert _norm(
        html_to_text("<p>link</p><div>Body</div><li>one</li><li>two</li>")
    ) == ("link Body one two")
    assert _norm(html_to_text("first<br>second<br/>third")) == "first second third"


def test_title_inside_body_keeps_the_body_text():
    """The shape on which nh3 returned EMPTY text for a 149 KB SEC filing."""
    html = (
        "<html><body><div><text>\n<title>Document</title><p></p>"
        "<p><font>UNITED STATES</font></p><p><font>SECURITIES AND EXCHANGE "
        "COMMISSION</font></p><p><font>Form 6-K</font></p></text></div></body></html>"
    )
    out = _norm(html_to_text(html))
    assert "UNITED STATES SECURITIES AND EXCHANGE COMMISSION Form 6-K" in out


def test_comments_are_not_text_and_malformed_markup_survives():
    assert _norm(html_to_text("a <!-- hidden --> b")) == "a b"
    assert _norm(html_to_text("<p>unclosed <b>bold<p>next")) == "unclosed bold next"


def test_empty_input():
    assert html_to_text("") == ""
    assert html_to_text(None) == ""


def test_inline_markup_does_not_split_words_or_figures():
    """Review finding 1: a separator at every tag turned `3.<b>5</b>%` into
    `3. 5 %` — the figure, date and temporal gates read this text."""
    html = (
        "<p>inter<em>national</em> H<sub>2</sub>O 10<sup>th</sup> "
        "&pound;<span>5</span>bn <span>T</span>he 3.<b>5</b>% "
        '<a href="x">li</a>nk wo<wbr>rd</p>'
    )
    assert _norm(html_to_text(html)) == (
        "international H2O 10th £5bn The 3.5% link word"
    )


def test_table_cells_and_headings_are_boundaries():
    html = "<h2>Title</h2><table><tr><td>2023</td><td>4.2%</td></tr></table>"
    assert _norm(html_to_text(html)) == "Title 2023 4.2%"


def test_self_closing_br_keeps_the_text_after_it():
    """html.parser makes `<br/>` a container of what follows it; replacing the
    tag dropped that text. lxml (readability) serialises breaks as `<br/>`."""
    assert _norm(html_to_text("<p>a<br/>b<br/>c</p><p>d<br>e</p>")) == "a b c d e"
