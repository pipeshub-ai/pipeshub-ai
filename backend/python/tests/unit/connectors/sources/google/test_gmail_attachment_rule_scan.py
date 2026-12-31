"""The ``cid:`` scan of a Gmail HTML body takes time linear in the body, and finds what the rule's patterns find.

The body is sender-controlled and the scan runs on the connector's event loop, so an input made of openers that never
close (``<a``, ``<style>``, ``url(``) must not cost time quadratic in its length.
"""
from __future__ import annotations

import base64
import html
import random
import re
import time

import pytest

from app.connectors.sources.google.common import gmail_attachment_rule as rule

# The scan of a body this size, if quadratic, takes tens of seconds; linear, a few milliseconds.
BODY_CHARS = 256 * 1024
SECONDS_ALLOWED = 2.0

# The rule as first written, with plain regexes: what the scan must keep finding.
_TAG = re.compile(r"<[a-z][^>]*>", re.IGNORECASE)
_ATTRIBUTE_VALUE = re.compile(r"""=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.IGNORECASE | re.DOTALL)
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s]*))\s*\)""", re.IGNORECASE)


def reference_cid_references(text: str) -> set[str]:
    values: list[str] = []
    for tag in _TAG.findall(text):
        for match in _ATTRIBUTE_VALUE.finditer(tag):
            value = next(group for group in match.groups() if group is not None)
            values.append(value)
            values.extend(next(g for g in url.groups() if g is not None)
                          for url in _CSS_URL.finditer(html.unescape(value)))
    for block in _STYLE_BLOCK.findall(text):
        values.extend(next(g for g in url.groups() if g is not None) for url in _CSS_URL.finditer(block))
    return {cid for cid in map(rule._cid, values) if cid}


def repeated(piece: str) -> str:
    return piece * (BODY_CHARS // len(piece))


ADVERSARIAL = {
    "unclosed tags": repeated("<a "),
    "unclosed style blocks": repeated("<style>"),
    "style openers with no end": repeated("<style "),
    "url openers in a style block": "<style>" + repeated("url(") + "</style>",
    "url with spaces and no close": "<style>url(" + " " * BODY_CHARS + "</style>",
    "url openers in an attribute": '<p style="' + repeated("url(") + '">',
    "quoted url openers": "<style>" + repeated('url("x') + "</style>",
    "attribute values with spaces": "<p " + repeated("=  ") + ">",
}


@pytest.mark.parametrize("body", list(ADVERSARIAL.values()), ids=list(ADVERSARIAL))
def test_a_body_of_openers_that_never_close_is_scanned_in_linear_time(body: str) -> None:
    started = time.perf_counter()
    found = rule._cid_references(body)
    elapsed = time.perf_counter() - started
    assert elapsed < SECONDS_ALLOWED, f"{elapsed:.2f}s for {len(body)} chars"
    assert found == set()


def test_the_rule_over_such_a_body_answers_in_linear_time() -> None:
    html = base64.urlsafe_b64encode(ADVERSARIAL["unclosed style blocks"].encode()).decode()
    payload = {"mimeType": "multipart/related", "parts": [
        {"mimeType": "text/html", "body": {"data": html}},
        {"mimeType": "image/png", "filename": "logo.png", "headers": [{"name": "Content-ID", "value": "<logo>"}]},
    ]}
    started = time.perf_counter()
    assert rule.gmail_has_attachment(payload) is True
    assert time.perf_counter() - started < SECONDS_ALLOWED


FRAGMENTS = [
    "<", ">", "<a", "<A ", "<img src=", "<style", "<STYLE>", "<style x>", "</style>", "</style  >", "</STYLE", "url(",
    "URL(", ")", " ", "\n", '"', "'", "=", "cid:", "cid:Logo", "cid:a%40b", "&quot;", "&#40;", "x", "(", "background:",
    "<style>url(cid:a)</style>", '<img src="cid:b">', "<p style='background:url(\"cid:c\")'>", "`",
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
