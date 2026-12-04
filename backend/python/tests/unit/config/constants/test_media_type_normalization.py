"""A source's MIME type must reach a response header as a legal value.

Jira returns an attachment's type as an email client wrote it, folded over two
lines; sent as ``Content-Type`` it made the HTTP server drop the response, and the
indexer read the dropped connection as a temporary outage on every retry.
"""

import pytest

from app.config.constants.arangodb import (
    get_mime_type_for_extension,
    normalize_media_type,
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
    ["application/vnd.ms-excel.sheet.macroEnabled.12", "notion/pageCommentText", "application/pdf"],
)
def test_a_clean_type_is_unchanged(value: str) -> None:
    assert normalize_media_type(value) == value


@pytest.mark.parametrize("value", [None, "", "UNKNOWN", "\r\n", "text/"])
def test_not_a_type_is_none(value: str | None) -> None:
    assert normalize_media_type(value) is None


def test_extension_fallback_is_normalized() -> None:
    assert get_mime_type_for_extension("lic", fallback=FOLDED[0]) == "text/plain"
    assert get_mime_type_for_extension(None, fallback=FOLDED[1]) == "image/png"


def test_known_extension_still_wins() -> None:
    assert get_mime_type_for_extension("pdf", fallback=FOLDED[0]) == "application/pdf"


def test_fallback_that_is_not_a_type_is_kept() -> None:
    assert get_mime_type_for_extension("zzz", fallback="UNKNOWN") == "UNKNOWN"
