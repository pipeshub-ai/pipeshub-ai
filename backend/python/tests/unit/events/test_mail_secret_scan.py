"""A repository's mail file is read with its secrets masked in the text its reader decodes: a body sent base64 or
quoted-printable, and every part of a .msg, which the scan of the file's bytes cannot see. Other connectors' mail is read
as it is."""
from __future__ import annotations

import base64
import os
from unittest.mock import MagicMock, patch

import pytest

from app.modules.parsers.code_parser.secret_scan import redact_secrets_bytes
from app.modules.parsers.email.eml_to_html import eml_to_html
from tests.support import new_type_samples as samples
from tests.unit.events.test_events_code_file_dispatch import (
    _as_code_file,
    _drain,
    _legacy_processor,
    _repository_event,
    _service_processor,
)
from tests.unit.events.test_orchestrator_flow import _make_event_processor, _noop_gen

# A fake credential in the shape the generic rule masks.
_BODY = b'Deploy notes\r\nDB_PASSWORD = "CANARYSECRET-7f3a9c1e5b2d4086"\r\n'
# A fake token in GitHub's shape. Quoted-printable splits it with a soft line break, as any long line is wrapped.
_TOKEN = b"ghp_CANARYSECRET0123456789abcdefghijklmnop"
_QP_BODY = b"Use " + _TOKEN[:20] + b"=\r\n" + _TOKEN[20:] + b" for CI.\r\n"


def _mail(encoding: str) -> bytes:
    body = base64.encodebytes(_BODY) if encoding == "base64" else _QP_BODY
    return (
        b"From: a@x.test\r\nTo: b@x.test\r\nSubject: notes\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: " + encoding.encode() + b"\r\n\r\n" + body
    )


def _in_process() -> MagicMock:
    processor = _legacy_processor()
    processor.process_msg_document = MagicMock(side_effect=lambda **_: _noop_gen())
    return processor


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
def test_the_raw_scan_cannot_see_an_encoded_body(encoding: str) -> None:
    raw = _mail(encoding)
    scanned, result = redact_secrets_bytes(raw)
    assert result.count == 0 and scanned == raw
    assert "CANARYSECRET" in eml_to_html(raw)
    assert "CANARYSECRET" not in eml_to_html(raw, True)


def test_a_msg_file_is_binary_to_the_raw_scan() -> None:
    raw = samples.msg_with_text_body()
    scanned, result = redact_secrets_bytes(raw)
    assert result.count == 0 and scanned == raw


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
async def test_in_process_a_repository_eml_is_read_with_its_secrets_masked(encoding: str) -> None:
    processor = _in_process()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "message/rfc822")
    await _drain(ep, _repository_event("notes.eml", "message/rfc822", _mail(encoding)))
    sent = processor.process_msg_document.call_args.kwargs
    assert sent["redact_secrets"] is True
    assert "CANARYSECRET" not in eml_to_html(bytes(sent["msg_binary"]), sent["redact_secrets"])


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_through_the_service_a_repository_eml_is_read_with_its_secrets_masked(encoding: str) -> None:
    ep, parsing_client = _service_processor(_legacy_processor())
    _as_code_file(ep, "message/rfc822")
    await _drain(ep, _repository_event("notes.eml", "message/rfc822", _mail(encoding)))
    sent = parsing_client.parse.await_args.kwargs
    assert sent["redact_secrets"] is True
    assert "CANARYSECRET" not in eml_to_html(bytes(sent["file_content"]), sent["redact_secrets"])


async def test_in_process_a_repository_msg_is_read_with_its_secrets_masked() -> None:
    processor = _in_process()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "application/vnd.ms-outlook")
    await _drain(ep, _repository_event("mail.msg", "application/vnd.ms-outlook", samples.msg_with_text_body()))
    assert processor.process_msg_document.call_args.kwargs["redact_secrets"] is True


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_through_the_service_a_repository_msg_is_read_with_its_secrets_masked() -> None:
    ep, parsing_client = _service_processor(_legacy_processor())
    _as_code_file(ep, "application/vnd.ms-outlook")
    await _drain(ep, _repository_event("mail.msg", "application/vnd.ms-outlook", samples.msg_with_text_body()))
    assert parsing_client.parse.await_args.kwargs["redact_secrets"] is True


def _uploaded(name: str, mime_type: str, content: bytes) -> dict:
    event = _repository_event(name, mime_type, content)
    event["payload"]["connectorName"] = "KB"
    return event


async def test_in_process_an_uploaded_mail_is_read_as_it_is() -> None:
    processor = _in_process()
    ep = _make_event_processor(processor=processor)
    await _drain(ep, _uploaded("notes.eml", "message/rfc822", _mail("base64")))
    assert processor.process_msg_document.call_args.kwargs["redact_secrets"] is False


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_through_the_service_an_uploaded_mail_is_sent_as_before() -> None:
    ep, parsing_client = _service_processor(_legacy_processor())
    await _drain(ep, _uploaded("notes.eml", "message/rfc822", _mail("base64")))
    assert "redact_secrets" not in parsing_client.parse.await_args.kwargs


@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_through_the_service_a_repository_file_that_is_no_mail_is_sent_as_before() -> None:
    ep, parsing_client = _service_processor(_legacy_processor())
    _as_code_file(ep, "text/x-python")
    await _drain(ep, _repository_event("main.py", "text/x-python", b"x = 1\n"))
    parsing_client.parse.assert_awaited()
    assert "redact_secrets" not in parsing_client.parse.await_args.kwargs


async def test_the_flag_reaches_the_parsing_client_request() -> None:
    ep, parsing_client = _service_processor(_legacy_processor())
    await ep._parse_or_hand_back(
        record_id="r", org_id="o", record_name="a.eml", mime_type="message/rfc822", extension="eml", file_content=b"x",
        provider=MagicMock(), file_path=None, content_rev=None, redact_secrets=True,
    )
    assert parsing_client.parse.await_args.kwargs["redact_secrets"] is True


# A copy indexed before mail text was masked carries the same "scanned" mark as one indexed after: a repository mail
# never takes a finished twin's copy, and is indexed itself.
@pytest.mark.parametrize("mime_type", ["message/rfc822", "application/vnd.ms-outlook"])
async def test_a_repository_mail_never_takes_a_finished_twins_copy(mime_type: str) -> None:
    processor = _in_process()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, mime_type)
    name = "notes.eml" if mime_type == "message/rfc822" else "mail.msg"
    content = _mail("base64") if name.endswith(".eml") else samples.msg_with_text_body()
    with patch.object(ep, "_check_duplicate_by_md5", wraps=ep._check_duplicate_by_md5) as dedup:
        await _drain(ep, _repository_event(name, mime_type, content))
    assert dedup.await_args.kwargs["mail"] is True
    assert dedup.await_args.kwargs["scans_for_secrets"] is True


async def test_a_repository_code_file_is_not_treated_as_mail_by_dedup() -> None:
    processor = _in_process()
    ep = _make_event_processor(processor=processor)
    _as_code_file(ep, "text/x-python")
    with patch.object(ep, "_check_duplicate_by_md5", wraps=ep._check_duplicate_by_md5) as dedup:
        await _drain(ep, _repository_event("main.py", "text/x-python", b"x = 1\n"))
    assert dedup.await_args.kwargs["mail"] is False
