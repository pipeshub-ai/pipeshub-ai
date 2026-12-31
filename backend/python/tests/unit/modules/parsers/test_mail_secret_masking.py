"""A mail file read for a record scanned for secrets (``redact``) shows its secrets masked in every decoded text the page
holds: bodies, headers, attachment names and types. Read without it, the page is as it always was."""
from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers.email import msg_to_html as msg_module
from app.modules.parsers.email.eml_to_html import eml_to_html
from app.modules.parsers.email.msg_parser import EmlParser, MsgParser
from app.modules.parsers.email.msg_to_html import msg_to_html
from app.services.parsing.interface import UnreadableFileError
from tests.support import new_type_samples as samples

# Fake credentials: one in the shape the generic (assignment) rule masks, one in GitHub's token shape.
GEN = 'DB_PASSWORD = "CANARYSECRET-7f3a9c1e5b2d4086"'
TOK = "ghp_CANARYSECRET0123456789abcdefghijklmnop"
HDR = "From: a@x.test\r\nTo: b@x.test\r\nSubject: notes\r\nMIME-Version: 1.0\r\n"


def _one(ctype: str, cte: str, body: bytes) -> bytes:
    return (HDR + f"Content-Type: {ctype}; charset=utf-8\r\nContent-Transfer-Encoding: {cte}\r\n\r\n").encode() + body


def _masked_only_with_the_flag(raw: bytes) -> None:
    # Lower case: the mail reader shows a part's type in lower case.
    assert "canarysecret" in eml_to_html(raw).lower()
    assert "canarysecret" not in eml_to_html(raw, True).lower()


def test_a_base64_plain_body() -> None:
    _masked_only_with_the_flag(_one("text/plain", "base64", base64.encodebytes(f"Notes\r\n{GEN}\r\n".encode())))


def test_a_token_a_quoted_printable_soft_break_splits() -> None:
    _masked_only_with_the_flag(_one("text/plain", "quoted-printable", f"Use {TOK[:20]}=\r\n{TOK[20:]} for CI.\r\n".encode()))


def test_a_base64_html_body() -> None:
    _masked_only_with_the_flag(_one("text/html", "base64", base64.encodebytes(f"<p>key {TOK}</p>".encode())))


def test_an_html_body_that_writes_its_quotes_as_character_references() -> None:
    body = b"<p>DB_PASSWORD = &quot;CANARYSECRET-7f3a9c1e5b2d4086&quot;</p>"
    page = eml_to_html(_one("text/html", "base64", base64.encodebytes(body)), True)
    assert "CANARYSECRET" not in page and "DB_PASSWORD" in page


def test_a_token_in_a_link_target() -> None:
    _masked_only_with_the_flag(
        _one("text/html", "base64", base64.encodebytes(f'<p><a href="https://ci.x.test/?t={TOK}">ci</a></p>'.encode()))
    )


def test_a_token_in_a_link_target_that_writes_a_character_as_a_reference() -> None:
    href = f"https://ci.x.test/?t={TOK.replace('_', '&#95;')}"
    _masked_only_with_the_flag(_one("text/html", "base64", base64.encodebytes(f'<p><a href="{href}">ci</a></p>'.encode())))


def test_a_masked_comment_stays_a_comment() -> None:
    body = f"<p>hi</p><!-- {GEN} -->".encode()
    page = eml_to_html(_one("text/html", "base64", base64.encodebytes(body)), True)
    assert "CANARYSECRET" not in page
    assert "<!--" in page.split("DB_PASSWORD")[0] and "-->" in page.split("DB_PASSWORD")[1]


def test_a_quoted_key_in_a_plain_body_is_read_before_its_quotes_are_escaped() -> None:
    _masked_only_with_the_flag(_one("text/plain", "base64", base64.encodebytes(b'{"password": "CANARYSECRET-7f3a9c1e5b2d4086"}\r\n')))


def test_the_line_start_rule_in_a_later_paragraph() -> None:
    _masked_only_with_the_flag(_one("text/plain", "base64", base64.encodebytes(f"intro\r\n\r\n{GEN}\r\n".encode())))


def test_an_encoded_word_subject() -> None:
    enc = base64.b64encode(f"deploy {TOK}".encode()).decode()
    _masked_only_with_the_flag((
        f"From: a@x.test\r\nTo: b@x.test\r\nSubject: =?utf-8?B?{enc}?=\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/plain\r\n\r\nhi\r\n"
    ).encode())


@pytest.mark.parametrize("header", ["From", "To", "Cc"])
def test_an_address_header(header: str) -> None:
    others = "".join(f"{h}: x@x.test\r\n" for h in ("From", "To", "Cc") if h != header)
    _masked_only_with_the_flag(f"{others}{header}: {TOK} <a@x.test>\r\nSubject: s\r\nContent-Type: text/plain\r\n\r\nhi\r\n".encode())


def test_a_date_header_that_is_no_date() -> None:
    _masked_only_with_the_flag(f"From: a@x.test\r\nDate: {TOK}\r\nSubject: s\r\nContent-Type: text/plain\r\n\r\nhi\r\n".encode())


def test_an_rfc2231_attachment_name_and_its_type() -> None:
    for disposition, ctype in ((f"attachment; filename*=utf-8''{TOK}.pdf", "application/pdf"), ("attachment; filename=a.pdf", f"application/{TOK}")):
        _masked_only_with_the_flag((
            HDR + "Content-Type: multipart/mixed; boundary=m\r\n\r\n--m\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
            f"--m\r\nContent-Type: {ctype}\r\nContent-Disposition: {disposition}\r\n\r\nx\r\n--m--\r\n"
        ).encode())


def test_a_wrapped_mail_its_body_and_subject() -> None:
    inner = f"From: c@x.test\r\nSubject: {TOK}\r\nContent-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    raw = (HDR + "Content-Type: message/rfc822\r\n\r\n").encode() + inner.encode() + base64.encodebytes(GEN.encode())
    _masked_only_with_the_flag(raw)
    assert "DB_PASSWORD" in eml_to_html(raw, True)


def test_an_attached_mail_listed_by_its_subject() -> None:
    _masked_only_with_the_flag((
        HDR + "Content-Type: multipart/mixed; boundary=m\r\n\r\n--m\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        f"--m\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\nFrom: c@x.test\r\nSubject: {TOK}\r\n\r\nbody\r\n--m--\r\n"
    ).encode())


def test_an_attached_text_part_is_listed_by_name_only_so_nothing_in_it_is_indexed() -> None:
    raw = (
        HDR + "Content-Type: multipart/mixed; boundary=m\r\n\r\n--m\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        f"--m\r\nContent-Type: text/plain\r\nContent-Disposition: attachment; filename=a.txt\r\n\r\n{GEN}\r\n--m--\r\n"
    ).encode()
    assert "CANARYSECRET" not in eml_to_html(raw)


def test_a_mail_with_no_secret_reads_the_same_either_way() -> None:
    for raw in (samples.make_eml("x &amp; y"), _one("text/html", "base64", base64.encodebytes(b"<p>a &quot;b&quot; <a href='https://x.test/'>c</a></p>"))):
        assert eml_to_html(raw, True) == eml_to_html(raw)
    for raw in (samples.msg_with_html_body(), samples.msg_with_text_body()):
        assert msg_to_html(raw, True) == msg_to_html(raw)


def test_the_flag_ends_with_the_file_even_a_damaged_one() -> None:
    with pytest.raises(UnreadableFileError):
        eml_to_html(b"\x00\x01 not a mail", True)
    with pytest.raises(UnreadableFileError):
        msg_to_html(samples.not_a_msg(), True)
    assert msg_module._REDACT.get() is False
    assert eml_to_html(samples.make_eml(TOK)).count("CANARYSECRET") >= 1


def _fake_message(**fields: object) -> SimpleNamespace:
    props = SimpleNamespace(binary_prop_value=lambda _p: None, str_prop_value=lambda _p: "", int_prop_value=lambda _p: None)
    message = {
        "html_body": None, "body": None, "subject": "", "sender": None, "recipients": [], "attachments": [],
        "sent_date": None, "properties": props,
    }
    message.update(fields)
    return SimpleNamespace(**message)


_PROPS = SimpleNamespace(binary_prop_value=lambda _p: None, str_prop_value=lambda _p: "", int_prop_value=lambda _p: None)


@pytest.mark.parametrize(
    "fields",
    [
        {"html_body": f"<p>{GEN}</p>"},
        {"body": f"x\r\n{GEN}\r\n"},
        {"subject": TOK},
        {"sender": TOK},
        {"recipients": [SimpleNamespace(name=TOK, email_address="b@x.test", properties=SimpleNamespace(int_prop_value=lambda _p: 1))]},
        {"attachments": [SimpleNamespace(file_name=f"{TOK}.txt", mime_type="text/plain", properties=_PROPS)]},
    ],
    ids=["html-body", "plain-body", "subject", "sender", "recipient", "attachment"],
)
def test_every_part_of_a_msg(fields: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    import oxmsg

    monkeypatch.setattr(oxmsg.Message, "load", staticmethod(lambda _b: _fake_message(**fields)))
    assert "CANARYSECRET" in msg_to_html(b"x")
    assert "CANARYSECRET" not in msg_to_html(b"x", True)


@pytest.mark.parametrize("parser_class", [MsgParser, EmlParser])
@pytest.mark.parametrize(("config", "expected"), [
    ({"redact_secrets": True}, True), ({}, False), (None, False),
    # The config the route always builds, without the field: never empty.
    ({"extension": "eml", "org_id": "o1"}, False),
])
async def test_the_services_mail_parser_passes_the_flag_to_the_reader(parser_class, config, expected) -> None:
    html = MagicMock()
    html.parse = AsyncMock(return_value="parsed")
    with patch("app.modules.parsers.parse_pool.run_blocking", return_value="<p>page</p>") as run:
        await parser_class(html).parse(b"mail", "a.mail", config)
    assert run.call_args.args[2] is expected


@pytest.mark.parametrize(("kwargs", "expected"), [({"redact_secrets": True}, True), ({}, False)])
async def test_the_in_process_reader_gets_the_flag(kwargs: dict, expected: bool) -> None:
    from app.events.processor import Processor

    async def no_events(*_a: object, **_k: object):  # noqa: ANN202
        return
        yield

    processor = Processor.__new__(Processor)
    processor.process_html_document = no_events  # type: ignore[method-assign]
    with patch("app.events.processor.parse_pool.run_blocking", return_value="<p>page</p>") as run:
        _ = [e async for e in processor.process_msg_document(
            "a.eml", "r1", 1, "GITLAB", "org", b"mail", "v1", extension="eml", **kwargs,
        )]
    assert run.call_args.args == (eml_to_html, b"mail", expected)


def test_masking_many_lines_in_one_block_does_not_search_the_block_once_per_line() -> None:
    # replace_with() looks a node up in its parent's children, so masking n lines of one block took time in n squared.
    from bs4.element import Tag

    lines = "".join(f"&#103;{TOK[1:]}<br/>" for _ in range(200))
    with patch.object(Tag, "index", side_effect=Tag.index, autospec=True) as index:
        token = msg_module._REDACT.set(True)
        try:
            page = msg_module.body_html(f"<div>{lines}</div>")
        finally:
            msg_module._REDACT.reset(token)
    assert "CANARYSECRET" not in page and page.count("<br/>") == 200
    assert index.call_count < 10
