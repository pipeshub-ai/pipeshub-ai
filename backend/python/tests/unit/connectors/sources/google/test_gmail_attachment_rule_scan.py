"""The ``cid:`` scan of a Gmail HTML body takes time that grows linearly with the body, and finds what the rule's patterns find.

The body is sender-controlled and the scan runs on the connector's event loop, so an input made of openers that never
close (``<a``, ``<style>``, ``url(``) must not cost time quadratic in its length.
"""
from __future__ import annotations

import base64
import html
import random
import re
import time
from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.google.common import gmail_attachment_rule as rule

if TYPE_CHECKING:
    from collections.abc import Callable

# A ratio, not a time bound: coverage and a shared core slow both sizes alike. Linear work grows by GROWTH when the body
# does, quadratic work by GROWTH squared; the fastest of three runs, since load only ever adds time. The floor keeps a
# scan of a few milliseconds from failing on timer noise.
SMALL_CHARS = 16 * 1024
GROWTH = 4
MAX_RATIO = 8
FLOOR_SECONDS = 0.02


def fastest_seconds(run: Callable[[], object]) -> float:
    times = []
    for _ in range(3):
        started = time.perf_counter()
        run()
        times.append(time.perf_counter() - started)
    return min(times)


def assert_linear(make: Callable[[int], Callable[[], object]]) -> None:
    small = fastest_seconds(make(SMALL_CHARS))
    large = fastest_seconds(make(SMALL_CHARS * GROWTH))
    assert large < small * MAX_RATIO + FLOOR_SECONDS, f"{small:.4f}s at {SMALL_CHARS} chars, {large:.4f}s at {GROWTH}x"


# The rule's patterns, as plain regexes: what the scan must find. The body is read as HTML reads it, in order:
# - a comment (``<!-- ... -->``, ``--!>``, or the short ``<!-->`` and ``<!--->``) holds no tag, nor does a bogus comment
#   (``<!...>``, ``<?...>``, ``</`` and no tag name) or an end tag (``</p ...>``, which may hold quoted values);
# - a quoted attribute value may hold ">";
# - a style element's content is raw text up to ``</style>``: no tag or comment is read in it;
# - a construct that never ends (no ">", a quoted value or a comment never closed, a style never ended) takes the rest
#   of the body, so nothing follows it.
_BODY = r"""(?:[^>="']|=\s*+(?:"[^"]*+"|'[^']*+')|=(?!\s*+["'])|["'])*+>"""
_MARKUP_START = re.compile(r"<[!?/a-z]", re.IGNORECASE)
_COMMENT = re.compile(r"<!--(?:>|->|.*?--!?>)", re.DOTALL)
_BOGUS = re.compile(r"<[!?][^>]*+>")
_END_TAG = re.compile(rf"</(?:>|[a-z]{_BODY}|(?![a-z])[^>]*+>)", re.IGNORECASE)
_START_TAG = re.compile(rf"<[a-z]{_BODY}", re.IGNORECASE)
_STYLE_START_TAG = re.compile(r"<style[\s/>]", re.IGNORECASE)
_STYLE_CONTENT = re.compile(r"(.*?)</style\s*>", re.IGNORECASE | re.DOTALL)
_ATTRIBUTE_VALUE = re.compile(r"""=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s]*))\s*\)""", re.IGNORECASE)


def reference_markup(text: str) -> tuple[list[str], list[str]]:
    """The start tags and the style contents of ``text``."""
    tags: list[str] = []
    styles: list[str] = []
    position = 0
    while start := _MARKUP_START.search(text, position):
        at = start.start()
        if text.startswith("<!--", at):
            found = _COMMENT.match(text, at)
        elif text[at + 1] in "!?":
            found = _BOGUS.match(text, at)
        elif text[at + 1] == "/":
            found = _END_TAG.match(text, at)
        else:
            found = _START_TAG.match(text, at)
            if found:
                tags.append(found.group())
                if _STYLE_START_TAG.match(found.group()):
                    found = _STYLE_CONTENT.match(text, found.end())
                    if found:
                        styles.append(found.group(1))
        if found is None:
            break
        position = found.end()
    return tags, styles


def reference_cid_references(text: str) -> set[str]:
    values: list[str] = []
    tags, styles = reference_markup(text)
    for tag in tags:
        for match in _ATTRIBUTE_VALUE.finditer(tag):
            value = next(group for group in match.groups() if group is not None)
            values.append(value)
            values.extend(next(g for g in url.groups() if g is not None)
                          for url in _CSS_URL.finditer(html.unescape(value)))
    for block in styles:
        values.extend(next(g for g in url.groups() if g is not None) for url in _CSS_URL.finditer(block))
    return {cid for cid in map(rule._cid, values) if cid}


def repeated(piece: str, chars: int) -> str:
    return piece * (chars // len(piece))


ADVERSARIAL: dict[str, Callable[[int], str]] = {
    "unclosed tags": lambda n: repeated("<a ", n),
    "unclosed style blocks": lambda n: repeated("<style>", n),
    "style openers with no end": lambda n: repeated("<style ", n),
    "url openers in a style block": lambda n: "<style>" + repeated("url(", n) + "</style>",
    "url with spaces and no close": lambda n: "<style>url(" + " " * n + "</style>",
    "url openers in an attribute": lambda n: '<p style="' + repeated("url(", n) + '">',
    "quoted url openers": lambda n: "<style>" + repeated('url("x', n) + "</style>",
    "attribute values with spaces": lambda n: "<p " + repeated("=  ", n) + ">",
    "unclosed quoted values": lambda n: repeated('<a b="', n),
    "quoted values in tags that never end": lambda n: repeated('<a b="x" ', n),
    "quoted values holding openers": lambda n: '<a b="' + repeated("<a ", n) + '">',
    "unclosed comments": lambda n: repeated("<!-- ", n),
    "comments that hold openers": lambda n: "<!--" + repeated('<a b="', n) + "-->",
    "bogus comment openers": lambda n: repeated("<!x ", n),
    "end tags that never end": lambda n: repeated('</a b="x" ', n),
    "short comments": lambda n: repeated("<!--><!--->", n),
}


@pytest.mark.parametrize("build", list(ADVERSARIAL.values()), ids=list(ADVERSARIAL))
def test_a_body_of_openers_that_never_close_is_scanned_in_linear_time(build: Callable[[int], str]) -> None:
    assert rule._cid_references(build(SMALL_CHARS)) == set()

    def scan_of(chars: int) -> Callable[[], object]:
        body = build(chars)  # built outside the timed run
        return lambda: rule._cid_references(body)

    assert_linear(scan_of)


def related_mail(body: str) -> dict:
    html_data = base64.urlsafe_b64encode(body.encode()).decode()
    return {"mimeType": "multipart/related", "parts": [
        {"mimeType": "text/html", "body": {"data": html_data}},
        {"mimeType": "image/png", "filename": "logo.png", "headers": [{"name": "Content-ID", "value": "<logo>"}]},
    ]}


def test_the_rule_over_such_a_body_answers_in_linear_time() -> None:
    assert rule.gmail_has_attachment(related_mail(ADVERSARIAL["unclosed style blocks"](SMALL_CHARS))) is True

    def rule_over(chars: int) -> Callable[[], object]:
        payload = related_mail(ADVERSARIAL["unclosed style blocks"](chars))
        return lambda: rule.gmail_has_attachment(payload)

    assert_linear(rule_over)


FRAGMENTS = [
    "<", ">", "<a", "<A ", "<img src=", "<style", "<STYLE>", "<style x>", "</style>", "</style  >", "</STYLE", "url(",
    "URL(", ")", " ", "\n", '"', "'", "=", "cid:", "cid:Logo", "cid:a%40b", "&quot;", "&#40;", "x", "(", "background:",
    "<style>url(cid:a)</style>", '<img src="cid:b">', "<p style='background:url(\"cid:c\")'>", "`",
    'alt="a > b"', 'src="cid:logo"', "='>'", "= \"", "<img alt='x>y' src=cid:d>",
    "<!--", "-->", "--!>", "<!-->", "<!--->", "<!x>", "<?x>", "</a>", "</>", "</ x>", '<!-- <a b="x -->', "<style/>",
    "<stylex>", "<style-x>", "-", "!", "?", "/",
]


@pytest.mark.parametrize("seed", range(40))
def test_the_scan_finds_what_the_rules_patterns_find(seed: int) -> None:
    pick = random.Random(seed)
    for _ in range(250):
        text = "".join(pick.choice(FRAGMENTS) for _ in range(pick.randint(1, 40)))
        assert rule._cid_references(text) == reference_cid_references(text), text


@pytest.mark.parametrize("text", [
    '<img src="cid:logo">', "<IMG SRC=cid:logo>", "<style>p{background:url( 'cid:logo' )}</style>",
    "<style>url(aurl(\"cid:logo\"))</style>", "<style>url(xurl(\"cid:logo\")</style>", "<style>url(cid:logo)</style >",
    '<p style="background: url(&quot;cid:logo&quot;)">', "<style><style>url(cid:logo)</style>",
    "<a <b src=cid:logo>", "<style>url(url( cid:logo )</style>",
])
def test_the_scan_agrees_on_the_shapes_a_reference_takes(text: str) -> None:
    assert rule._cid_references(text) == reference_cid_references(text)


@pytest.mark.parametrize(("text", "found"), [
    ('<img alt="a > b" src="cid:logo">', {"logo"}),
    ("<img alt='a > b' src=cid:logo>", {"logo"}),
    ('<img alt = "a > b" src="cid:logo">', {"logo"}),
    ('<img alt="a > b src="cid:logo">', set()),  # the alt value runs to the next quote; src is no attribute
    ('<p title="never closed <img src="cid:logo">', set()),  # an open value takes the rest of the body
    ('<a b="<img src=cid:logo>">', set()),  # a tag written inside a value is text
    ('<img alt="x" src="cid:logo"', set()),  # a tag that never ends
])
def test_a_quoted_attribute_value_is_read_whole(text: str, found: set[str]) -> None:
    assert rule._cid_references(text) == found


@pytest.mark.parametrize(("text", "found"), [
    ('<!-- <p title="x --> <img src=cid:logo>', {"logo"}),  # a quote in a comment opens no value
    ('<!-- <img src="cid:logo"> -->', set()),
    ("<!--><img src=cid:logo>", {"logo"}),
    ("<!---><img src=cid:logo>", {"logo"}),
    ("<!-- a --!><img src=cid:logo>", {"logo"}),
    ("<!-- never closed <img src=cid:logo>", set()),
    ('<?xml version="1.0"?><img src=cid:logo>', {"logo"}),
    ("<!x <img src=cid:logo>", set()),  # a bogus comment runs to the first ">"
    ('</p class="<img src=cid:logo>">', set()),  # an end tag's quoted value holds the text
    ("</ x><img src=cid:logo>", {"logo"}),
    ("<style><img src=cid:logo></style>", set()),  # a style element's content is raw text
    ("<style><!--</style><img src=cid:logo>", {"logo"}),
    ("<!-- <style>url(cid:logo)</style> -->", set()),
    ("<style-x src=cid:logo>", {"logo"}),  # another tag name, not a style element
    ("<style-x>url(cid:logo)</style>", set()),
])
def test_a_comment_an_end_tag_or_a_style_element_is_read_as_html_reads_it(text: str, found: set[str]) -> None:
    assert rule._cid_references(text) == found


def test_an_inline_picture_after_a_value_holding_a_close_bracket_is_no_attachment() -> None:
    assert rule.gmail_has_attachment(related_mail('<img alt="a > b" src="cid:logo">')) is False
    assert rule.gmail_has_attachment(related_mail('<img alt="a b" src="cid:logo">')) is False
    assert rule.gmail_has_attachment(related_mail('<!-- <p title="x --> <img src=cid:logo>')) is False
