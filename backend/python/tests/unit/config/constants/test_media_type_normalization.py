"""A source's MIME type must reach a response header as a legal value.

Jira returns an attachment's type as an email client wrote it, folded over two
lines; sent as ``Content-Type`` it made the HTTP server drop the response, and the
indexer read the dropped connection as a temporary outage on every retry.
"""

from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import (
    get_mime_type_for_extension,
    normalize_media_type,
    sanitize_content_type,
)

FOLDED = [
    "text/plain;\r\n name=sample.lic; charset=utf-8",
    "image/png; \r\n\tname=jira-generated-image-static-0a2a0b08",
]


@pytest.mark.parametrize("value", FOLDED)
def test_folded_header_reduces_to_its_type(value: str) -> None:
    assert normalize_media_type(value) in {"text/plain", "image/png"}


@pytest.mark.parametrize(
    "value",
    [
        "application/vnd.ms-excel.sheet.macroEnabled.12",
        "notion/pageCommentText",
        "application/pdf",
        # Every RFC 9110 token character is legal in a type and a subtype.
        "application/x-acme~json",
        "application/x-a!b#c$d%e&f'g*h+i-j.k^l_m`n|o",
    ],
)
def test_a_clean_type_is_unchanged(value: str) -> None:
    assert normalize_media_type(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None, "", "UNKNOWN", "\r\n", "text/", "/plain",
        # Part of a type is never kept: a stray character makes the whole value unusable.
        "text/pla in", "text/plain\r\n name=a.lic", "text/plain@x", "text/plain/extra",
        # A record whose attribute is not text (an unset mock, a dict from a store).
        MagicMock(), {"type": "text/plain"}, 3,
    ],
)
def test_not_a_type_is_none(value: object) -> None:
    assert normalize_media_type(value) is None


def test_extension_fallback_is_normalized() -> None:
    assert get_mime_type_for_extension("lic", fallback=FOLDED[0]) == "text/plain; charset=utf-8"
    assert get_mime_type_for_extension(None, fallback=FOLDED[1]) == "image/png"


def test_known_extension_still_wins() -> None:
    assert get_mime_type_for_extension("pdf", fallback=FOLDED[0]) == "application/pdf"


def test_fallback_that_is_not_a_type_is_kept() -> None:
    assert get_mime_type_for_extension("zzz", fallback="UNKNOWN") == "UNKNOWN"


@pytest.mark.parametrize(
    "value,expected",
    [
        # The bytes are served unchanged, so their declared charset must survive.
        ("text/plain; charset=iso-8859-1", "text/plain; charset=iso-8859-1"),
        ('text/csv; charset="windows-1252"', "text/csv; charset=windows-1252"),
        ("text/plain;\r\n name=a.lic; CharSet=UTF-8", "text/plain; charset=UTF-8"),
        # Everything else is dropped: a name, a boundary, a charset that is not a token.
        ("image/png; \r\n\tname=x.png", "image/png"),
        ("text/plain; charset=utf 8", "text/plain"),
        ("text/plain; charset=\"a\r\nb\"", "text/plain"),
        ("text/plain; charset=", "text/plain"),
        ("application/pdf", "application/pdf"),
        # A quoted value is one value: its ";" never starts a parameter.
        ('text/plain; name="report; charset=utf-8; final.lic"; charset=iso-8859-1', "text/plain; charset=iso-8859-1"),
        ('text/plain; name="a \\"q\\"; charset=utf-8"; charset=koi8-r', "text/plain; charset=koi8-r"),
        ('text/plain; name="a; charset=utf-8"', "text/plain"),
        # The first charset counts; a later one never replaces an invalid first one.
        ("text/plain; charset=bad value; charset=utf-8", "text/plain"),
        ("text/plain; charset=koi8-r; charset=utf-8", "text/plain; charset=koi8-r"),
        ('text/plain; name="unterminated; charset=utf-8', "text/plain"),
    ],
)
def test_content_type_keeps_only_a_valid_charset(value: str, expected: str) -> None:
    assert sanitize_content_type(value) == expected


@pytest.mark.parametrize("value", [None, "", "\r\n", "text/pla in; charset=utf-8", MagicMock()])
def test_content_type_of_no_type_is_none(value: object) -> None:
    assert sanitize_content_type(value) is None
