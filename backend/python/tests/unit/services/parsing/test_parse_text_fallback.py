"""A typed parser that rejects a file whose bytes are text leaves the file indexed as plain text, with a note."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.exceptions.indexing_exceptions import PasswordProtectedError
from app.modules.parsers.email.msg_parser import EmlParser
from app.modules.parsers.json.json_parser import JSONParser
from app.modules.parsers.text.plain_text_parser import PlainTextParser
from app.services.parsing.interface import (
    NeverTextFileError,
    ParseError,
    ParseErrorCode,
    ParserProvider,
    UnreadableFileError,
)
from app.services.parsing.registry import ParserRegistry
from app.services.parsing.text_fallback import INDEXED_AS_TEXT_KEY
from tests.support.parsing_app import build_app

_GATE = "app.api.routes.parsing.acquire_gate_with_backpressure"


class _Raises:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.calls = 0

    async def parse(self, content: bytes, record_name: str, config: dict | None = None) -> object:
        self.calls += 1
        raise self._exc


def _registry(**typed: object) -> ParserRegistry:
    registry = ParserRegistry()
    registry.register("json", ParserProvider.DEFAULT, JSONParser())
    registry.register("log", ParserProvider.DEFAULT, PlainTextParser())
    for fmt, parser in typed.items():
        registry.register(fmt, ParserProvider.DEFAULT, parser)  # type: ignore[arg-type]
    return registry


def _post(registry: ParserRegistry, name: str, body: bytes, ext: str) -> object:
    client = TestClient(build_app(registry))
    with patch(_GATE, AsyncMock(return_value=True)):
        return client.post(
            "/api/v1/parse",
            files={"file": (name, body, "application/octet-stream")},
            data={"record_name": name, "extension": ext, "provider": "default"},
        )


def _text_of(response: object) -> str:
    blocks = response.json()["block_container"]["blocks"]  # type: ignore[attr-defined]
    return "\n".join(b["data"] for b in blocks)


def test_json_that_is_not_json_is_indexed_as_text_with_a_note() -> None:
    body = b'{"network": "guest", "retries": 3 "oops": true'  # not repairable
    response = _post(_registry(), "TestSelectNetwork.json", body, "json")
    assert response.status_code == 200  # type: ignore[attr-defined]
    payload = response.json()  # type: ignore[attr-defined]
    assert "guest" in _text_of(response)
    assert payload["metadata"][INDEXED_AS_TEXT_KEY] is True
    assert ".json" in payload["metadata"]["indexing_note"]
    assert "plain text" in payload["metadata"]["indexing_note"]


def test_a_file_the_typed_parser_reads_has_no_note() -> None:
    response = _post(_registry(), "ok.json", b'{"a": 1}', "json")
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert INDEXED_AS_TEXT_KEY not in response.json()["metadata"]  # type: ignore[attr-defined]


def test_a_file_named_msg_that_is_text_is_indexed_as_text() -> None:
    # The same bytes as a real fixture: ten bytes of prose under a .msg name.
    msg = _Raises(UnreadableFileError("msg", "This .msg file is damaged or isn't really a .msg file."))
    response = _post(_registry(msg=msg), "404.msg", b"not found\n", "msg")
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert "not found" in _text_of(response)
    assert ".msg" in response.json()["metadata"]["indexing_note"]  # type: ignore[attr-defined]


def test_html_whose_parser_raises_an_ordinary_error_is_indexed_as_text() -> None:
    html = _Raises(RuntimeError("selector blew up"))
    body = b"<!doctype html>\nSystem accent colour.<br>\n<img src=\"data:image/svg+xml;utf8,<svg>\n</svg>\">\n"
    response = _post(_registry(html=html), "page.html", body, "html")
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert "System accent colour" in _text_of(response)


def test_bytes_that_are_not_text_keep_the_typed_error() -> None:
    reason = "This .msg file is damaged or isn't really a .msg file."
    msg = _Raises(UnreadableFileError("msg", reason))
    response = _post(_registry(msg=msg), "bad.msg", bytes(range(256)) * 4, "msg")
    assert response.status_code == 422  # type: ignore[attr-defined]
    assert response.json()["error"]["message"] == reason  # type: ignore[attr-defined]


def test_an_oversized_mail_is_never_turned_into_text() -> None:
    eml = _Raises(NeverTextFileError("eml", "too large"))
    response = _post(_registry(eml=eml), "big.eml", b"From: a@x.test\n\nbody\n", "eml")
    assert response.status_code == 422  # type: ignore[attr-defined]
    assert response.json()["error"]["message"] == "too large"  # type: ignore[attr-defined]


def test_a_mail_whose_page_the_html_reader_refuses_is_never_read_from_its_source() -> None:
    eml = EmlParser(_Raises(RuntimeError("selector blew up")))  # type: ignore[arg-type]
    with patch("app.modules.parsers.parse_pool.run_blocking", side_effect=lambda fn, *a, **_k: fn(*a)):
        read = _post(_registry(eml=eml), "a.eml", b"From: a@x.test\n\nU0VDUkVU\n", "eml")
        prose = _post(_registry(eml=eml), "b.eml", b"only prose, no headers\n", "eml")
    assert read.status_code >= 400 and "U0VDUkVU" not in read.text  # type: ignore[attr-defined]
    assert prose.status_code == 200 and "only prose" in _text_of(prose)  # type: ignore[attr-defined]


def test_a_password_verdict_is_never_turned_into_text() -> None:
    locked = _Raises(PasswordProtectedError("locked"))
    response = _post(_registry(html=locked), "locked.html", b"plain looking", "html")
    assert response.status_code == 422  # type: ignore[attr-defined]
    assert response.json()["error"]["code"] == ParseErrorCode.PASSWORD_REQUIRED.value  # type: ignore[attr-defined]


@pytest.mark.parametrize("code", [ParseErrorCode.EMPTY_CONTENT, ParseErrorCode.UNSUPPORTED_FORMAT])
def test_other_verdicts_are_kept(code: ParseErrorCode) -> None:
    parser = _Raises(ParseError(code, "nothing to read"))
    response = _post(_registry(html=parser), "x.html", b"text", "html")
    assert response.status_code == 422  # type: ignore[attr-defined]
    assert response.json()["error"]["code"] == code.value  # type: ignore[attr-defined]


def test_a_format_that_is_not_text_is_never_read_as_text() -> None:
    docx = _Raises(ParseError(ParseErrorCode.PARSE_FAILED, "bad zip"))
    response = _post(_registry(docx=docx), "a.docx", b"looks like text", "docx")
    assert response.status_code == 422  # type: ignore[attr-defined]
