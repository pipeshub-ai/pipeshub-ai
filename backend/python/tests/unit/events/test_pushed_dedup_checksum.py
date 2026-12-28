"""A pushed item's checksum is of its bytes and of how they are read; other connectors' checksums are as they were."""
from __future__ import annotations

import hashlib
import logging
from unittest.mock import MagicMock

import pytest

from app.events.events import EventProcessor
from app.utils.spool import SpoolHandle

PUSH = "CUSTOM SOURCE"
DIFFERING = [
    ("COMMENT", "text/plain", b"code <alpha>", b"code <omega>"),
    ("FILE", "text/html", b'<a href="a">x</a>', b'<a href="b">x</a>'),
    ("FILE", "text/plain", b'{"blocks": [{"data": 1}], "n": 1}', b'{"blocks": [{"data": 1}], "n": 2}'),
    ("FILE", "application/json", b'{"a":1,"b":2}', b'{"b":2,"a":1}'),
]


def _processor() -> EventProcessor:
    return EventProcessor(logging.getLogger(__name__), MagicMock(), MagicMock(), MagicMock())


@pytest.mark.parametrize(("record_type", "mime", "one", "other"), DIFFERING)
def test_pushed_bytes_that_differ_never_compare_equal(record_type: str, mime: str, one: bytes, other: bytes) -> None:
    ep = _processor()
    assert ep._hash_for_dedup(one, record_type, mime, PUSH) != ep._hash_for_dedup(other, record_type, mime, PUSH)


def test_equal_pushed_bytes_read_the_same_way_compare_equal() -> None:
    ep = _processor()
    first = ep._hash_for_dedup(b"same text", "FILE", "text/plain", PUSH)
    assert first == ep._hash_for_dedup(b"same text", "FILE", "text/plain", PUSH)
    assert first != ep._hash_for_dedup(b"same text", "FILE", "text/html", PUSH)


def test_the_name_decides_how_text_is_read_so_it_is_part_of_the_checksum() -> None:
    ep = _processor()
    assert ep._hash_for_dedup(b"x = 1", "CODE_FILE", "text/plain", PUSH, "a.py") != \
        ep._hash_for_dedup(b"x = 1", "CODE_FILE", "text/plain", PUSH, "a.rb")


def test_a_pushed_text_is_not_another_connectors_text() -> None:
    ep = _processor()
    page = b"<p>Payroll runs <a href='s'>on Friday</a></p>"
    assert ep._hash_for_dedup(b"Payroll runs\non Friday", "FILE", "text/plain", PUSH) != \
        ep._hash_for_dedup(page, "FILE", "text/html", "WEB")


def test_a_pushed_binary_file_still_shares_with_the_same_file_elsewhere() -> None:
    ep = _processor()
    data = b"%PDF-1.7\n\xe2\xe3\xcf\xd3\x00 body"
    assert ep._hash_for_dedup(data, "FILE", "application/pdf", PUSH) == hashlib.md5(data).hexdigest()


@pytest.mark.parametrize("content", [b"", b" \n "])
def test_blank_pushed_content_has_no_checksum(content: bytes) -> None:
    assert _processor()._hash_for_dedup(content, "FILE", "text/plain", PUSH) is None


def test_another_connectors_html_is_compared_as_before() -> None:
    ep = _processor()
    assert ep._hash_for_dedup(b'<p id="1">x</p>', "COMMENT", "text/html", "CONFLUENCE") == \
        ep._hash_for_dedup(b'<p id="2">x</p>', "COMMENT", "text/html", "CONFLUENCE")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [b"", b"  \n", b"text <b>x</b>", "é".encode() * 700_000, b"a" * 1_500_000 + b"\xff", b"\xff" + b"a" * 1_500_000],
    ids=["empty", "blank", "text", "large-utf8", "binary-at-the-end", "binary-at-the-start"],
)
async def test_the_spooled_checksum_is_that_of_the_bytes(tmp_path, data: bytes) -> None:
    path = tmp_path / "f"
    path.write_bytes(data)
    handle = MagicMock(spec=SpoolHandle, path=str(path), size=len(data))
    handle.read_head.side_effect = lambda n: data[:n]
    ep = _processor()
    assert await ep._spooled_md5(handle, "FILE", "text/plain", PUSH, "a.txt") == \
        ep._hash_for_dedup(data, "FILE", "text/plain", PUSH, "a.txt")
