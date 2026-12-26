""".eml files as HTML pages, and the guarantee that reading one never fetches its images."""
from __future__ import annotations

import base64
import pickle
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bs4 import BeautifulSoup

from app.modules.parsers.email import eml_to_html as eml_module
from app.modules.parsers.email import msg_to_html as msg_module
from app.modules.parsers.email.eml_to_html import eml_to_html
from app.services.parsing.interface import (
    NeverTextFileError,
    UnreadableFileError,
    damaged_file_reason,
)
from app.services.parsing.text_fallback import is_content_rejection
from tests.support.new_type_samples import make_eml

if TYPE_CHECKING:
    from collections.abc import Callable

_HEADERS = b"From: a@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"


def _multipart(kind: str, *parts: bytes, boundary: str = "b") -> bytes:
    b = boundary.encode()
    return (
        f'Content-Type: multipart/{kind}; boundary="{boundary}"\r\n\r\n'.encode()
        + b"".join(b"--" + b + b"\r\n" + part + b"\r\n" for part in parts) + b"--" + b + b"--\r\n"
    )


def _part(content_type: str, body: bytes, *headers: str) -> bytes:
    return "\r\n".join([f"Content-Type: {content_type}", *headers]).encode() + b"\r\n\r\n" + body


def _body(page: str) -> str:
    return page.partition("<hr/>")[2]


def test_a_mail_reads_with_its_headers_body_and_attachment_list() -> None:
    page = eml_to_html(make_eml("SENTINEL"))
    assert "<title>Größe &lt;x&gt;</title>" in page and "<h1>Größe &lt;x&gt;</h1>" in page
    assert "<strong>From:</strong> Jörg &lt;joerg@x.test&gt;" in page
    assert "<strong>To:</strong> &quot;To, Person&quot; &lt;to@x.test&gt;, second@x.test" in page  # a folded header
    assert "<strong>Cc:</strong> cc@x.test" in page
    assert "<strong>Date:</strong> 2026-02-03T04:30:00+00:00" in page
    assert "hidden@x.test" not in page  # Bcc, as for a .msg
    assert "<p>SENTINEL</p>" in page and "plain version" not in page
    assert "<li>Résumé&lt;1&gt;.pdf (application/pdf, 10 bytes)</li>" in page
    assert "ATTACHED-CONTENT" not in page


def test_a_plain_text_mail_reads_with_its_body_escaped() -> None:
    page = eml_to_html(_HEADERS + b"\r\n1 < 2 <script>x()</script>\r\nsecond line\r\n\r\nnext\r\n")
    assert "<p>1 &lt; 2 &lt;script&gt;x()&lt;/script&gt;<br/>second line</p><p>next" in page
    assert "Attachments" not in page and "Date:" not in page


@pytest.mark.parametrize("html", [
    _part("text/html", b""), _part("text/html", b"  \r\n"), _part("text/html", b"IA==", "Content-Transfer-Encoding: base64"),
    _part("text/html", b"<head><title>t</title><style>p{}</style></head><body><p>&nbsp;</p><img src='https://a.test/x.gif'></body>"),
])
def test_an_empty_html_version_leaves_the_plain_one(html: bytes) -> None:
    page = eml_to_html(_HEADERS + _multipart("alternative", _part("text/plain", b"plain kept"), html))
    assert "plain kept" in page


def test_the_html_version_is_found_inside_a_related_part_and_a_calendar_does_not_win() -> None:
    related = _multipart(
        "related", _part("text/html", b"<p>html kept</p><img src='cid:1'>"),
        _part("image/png", b"x", "Content-Disposition: inline; filename=logo.png"), boundary="r",
    )
    page = eml_to_html(_HEADERS + _multipart(
        "alternative", _part("text/plain", b"plain dropped"), related, _part("text/calendar", b"BEGIN:VCALENDAR"),
    ))
    assert "html kept" in page and "plain dropped" not in page and "VCALENDAR" not in page
    assert "<li>logo.png (image/png, 1 bytes)</li>" in page and "cid:" not in page


def test_every_text_part_of_a_mixed_mail_is_read_in_order_and_an_attached_one_is_listed() -> None:
    page = eml_to_html(_HEADERS + _multipart(
        "mixed", _part("text/plain", b"first"), _part("text/html", b"<p>second</p>"), _part("text/plain", b"footer"),
        _part("text/plain", b"NOT READ", "Content-Disposition: attachment; filename=notes.txt"),
    ))
    assert page.index("first") < page.index("second") < page.index("footer")
    assert "NOT READ" not in page and "<li>notes.txt (text/plain, 8 bytes)</li>" in page


@pytest.mark.parametrize(
    ("charset", "content"),
    [
        ('; charset="windows-1252"', "café – ok".encode("cp1252")),
        ("; charset=utf-8", "café – ok".encode()),
        ("", "café – ok".encode()),
        ("; charset=us-ascii", "café – ok".encode()),  # declared wrong
        ("; charset=no-such-charset", "café – ok".encode()),
        ("; charset=rot13", "café – ok".encode()),  # a Python codec that is no charset
    ],
)
def test_the_body_reads_in_its_charset_or_the_one_its_bytes_are_in(charset: str, content: bytes) -> None:
    assert "café – ok" in eml_to_html(_HEADERS + _part(f"text/plain{charset}", content, "Content-Transfer-Encoding: 8bit"))


def test_bytes_in_no_charset_at_all_keep_the_rest_of_the_body() -> None:
    page = eml_to_html(_HEADERS + _part("text/plain; charset=utf-8", b"a body kept as it is \x00 with a broken \xff byte in it"))
    assert "a body kept as it is" in page and "byte in it" in page
    page.encode("utf-8")


def test_an_attached_mail_is_listed_by_its_subject_and_not_read() -> None:
    inner = b"Subject: =?utf-8?B?SW5uZXIgdGl0bGU=?=\r\nFrom: i@x.test\r\n\r\nINNER BODY\r\n"
    page = eml_to_html(_HEADERS + _multipart(
        "mixed", _part("text/plain", b"see attached"), _part("message/rfc822", inner),
        _part("message/rfc822", inner, 'Content-Disposition: attachment; filename="fwd.eml"'),
    ))
    assert "<li>Inner title (message/rfc822)</li>" in page and "<li>fwd.eml (message/rfc822)</li>" in page
    assert "INNER BODY" not in page and "i@x.test" not in page


def test_a_mail_that_is_nothing_but_another_mail_shows_that_one() -> None:
    deeper = b"Content-Type: message/rfc822\r\n\r\nSubject: Third\r\n\r\nDEEPER BODY"
    inner = b"Subject: Inner title\r\nFrom: i@x.test\r\n" + _multipart(
        "mixed", _part("text/plain", b"INNER BODY"), _part("application/pdf", b"%PDF", 'Content-Disposition: attachment; filename="a.pdf"'), deeper,
    )
    wrapper = b"Content-Type: message/rfc822\r\n\r\n"
    for page in (eml_to_html(_HEADERS + wrapper + inner), eml_to_html(wrapper + inner)):
        for shown in ("<h1>Inner title</h1>", "i@x.test", "INNER BODY", "a.pdf", "Third"):
            assert shown in page, shown
        assert "DEEPER BODY" not in page
    # Sent encoded, the mail inside cannot be told from any other data: it is listed, and its source stays out.
    encoded = base64.b64encode(b"Subject: s\r\n\r\nINNER BODY")
    page = eml_to_html(_HEADERS + b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n" + encoded)
    assert "Attachments" in page and encoded.decode()[:12] not in page


@pytest.mark.parametrize("named", ['Content-Disposition: attachment; filename="bundle.mime"', 'Content-Disposition: inline; filename="bundle.mime"'])
def test_an_attached_multipart_is_one_attachment_and_not_read(named: str) -> None:
    bundle = named.encode() + b"\r\n" + _multipart(
        "mixed", _part("text/plain", b"INSIDE THE BUNDLE"), boundary="inner")
    page = eml_to_html(_HEADERS + _multipart("mixed", _part("text/plain", b"see attached"), bundle))
    assert "see attached" in page and "<li>bundle.mime (multipart/mixed)</li>" in page
    assert "INSIDE THE BUNDLE" not in page


@pytest.mark.parametrize("body", [_multipart("mixed", _part("text/plain", b"the body")), _part("text/plain", b"the body")])
def test_a_mail_that_calls_itself_an_attachment_is_still_opened(body: bytes) -> None:
    page = eml_to_html(_HEADERS + b'Content-Disposition: attachment; filename="mail.eml"\r\n' + body)
    assert "the body" in _body(page) and "Attachments" not in page


def test_a_text_part_with_only_a_name_is_an_attachment() -> None:
    page = eml_to_html(_HEADERS + _multipart(
        "mixed", _part("text/plain", b"see attached"), _part('text/plain; name="notes.txt"', b"ATTACHED TEXT")))
    assert "see attached" in page and "notes.txt" in page and "ATTACHED TEXT" not in page


def test_the_unnamed_version_is_the_body_when_the_other_is_a_named_file() -> None:
    page = eml_to_html(_HEADERS + _multipart(
        "alternative", _part("text/plain", b"the body"), _part('text/html; name="page.html"', b"<p>ATTACHED PAGE</p>")))
    assert "the body" in page and "ATTACHED PAGE" not in page
    assert "<li>page.html (text/html" in page


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le"])
def test_a_mail_saved_as_utf_16_is_read_as_the_mail_it_is(codec: str) -> None:
    mail = _HEADERS + _multipart(
        "mixed", _part("text/plain", b"the body"),
        _part("text/plain", b"U0VDUkVU", "Content-Transfer-Encoding: base64", 'Content-Disposition: attachment; filename="a.txt"'),
    )
    page = eml_to_html(mail.decode().encode(codec))
    assert "the body" in page and "a.txt" in page and "U0VDUkVU" not in page


def test_a_file_inside_the_version_not_read_is_still_listed() -> None:
    logo = _part('image/png; name="logo.png"', b"iVBORw0KGgo=", "Content-Transfer-Encoding: base64", "Content-Disposition: inline")
    related = _multipart("related", _part("text/html", b"<title>t</title>"), logo, boundary="inner")
    page = eml_to_html(_HEADERS + _multipart("alternative", _part("text/plain", b"plain body here"), related))
    assert "plain body here" in page and "logo.png (image/png" in page


@pytest.mark.parametrize("html", [
    b"<html><head><title>t</title><style>p{}</style><body><p>the message</p></body></html>",  # </head> may be left out
    b"<html><head><title>t</title><p>the message</p></html>", b"<html><head>the message</head></html>",
    b"<p>the message</p><!DOCTYPE html><html><body>quoted</body></html>", b"<html><body>quoted</body></html><p>the message</p>",
])
def test_a_message_outside_the_body_tag_is_not_lost(html: bytes) -> None:
    page = eml_to_html(_HEADERS + _multipart("alternative", _part("text/plain", b"plain"), _part("text/html", html)))
    assert "the message" in _body(page) and "p{}" not in page and "DOCTYPE" not in _body(page)


def test_a_deeply_nested_page_is_cleaned_in_linear_time() -> None:
    page = "<html><body>" * 4_000 + "message" + "</body></html>" * 4_000

    def cpu(read: Callable[[], object]) -> float:
        start = time.process_time()
        read()
        return time.process_time() - start

    assert msg_module.body_html(page) == "message"
    parsing = min(cpu(lambda: BeautifulSoup(page, "html.parser")) for _ in range(3))
    # Against parsing the same page, so the machine's speed cancels out: about 2 times it, and 65 when unwrapped.
    assert min(cpu(lambda: msg_module.body_html(page)) for _ in range(3)) < 20 * parsing


def test_accents_in_a_transcoded_mail_are_read_whatever_charset_it_declares() -> None:
    mail = (_HEADERS + _multipart(
        "mixed", _part("text/plain; charset=windows-1252", b"caf\xe9 \x96 raw"),
        _part("text/plain; charset=windows-1252", b"Y2Fm6SBlbmNvZGVk", "Content-Transfer-Encoding: base64"),
    )).decode("windows-1252")
    page = eml_to_html(mail.encode("utf-16"))
    assert "café – raw" in page and "café encoded" in page


@pytest.mark.parametrize("line_end", ["\r\n", "\r"])
@pytest.mark.parametrize("codec", ["utf-8", "utf-16"])
def test_a_mail_behind_a_line_of_junk_is_refused_and_never_read_as_text(codec: str, line_end: str) -> None:
    mail = _HEADERS + _part("text/plain", b"U0VDUkVU", "Content-Transfer-Encoding: base64", 'Content-Disposition: attachment; filename="a"')
    with pytest.raises(NeverTextFileError):
        eml_to_html(("Exported by a tool\r\n" + mail.decode()).replace("\r\n", line_end).encode(codec))


def test_an_attachment_without_a_name_is_still_listed() -> None:
    page = eml_to_html(_HEADERS + _part("application/octet-stream", b"abc"))
    assert "<li>attachment (application/octet-stream, 3 bytes)</li>" in page


def test_a_multipart_that_lost_its_boundary_is_read_as_its_text() -> None:
    assert "still here" in eml_to_html(_HEADERS + b"Content-Type: multipart/mixed\r\n\r\nstill here\r\n")


@pytest.mark.parametrize("content_type", [b"multipart/mixed", b'multipart/mixed; boundary="another"'])
def test_a_multipart_whose_parts_cannot_be_told_apart_is_never_read_as_text(content_type: bytes) -> None:
    """Its text is raw mail source, encoded attachments included."""
    parts = _multipart("mixed", _part("text/plain", b"hi"), _part("text/plain", b"U0VDUkVU", "Content-Transfer-Encoding: base64"))
    with pytest.raises(NeverTextFileError) as caught:
        eml_to_html(_HEADERS + b"Content-Type: " + content_type + b"\r\n\r\n" + parts.partition(b"\r\n\r\n")[2])
    assert not is_content_rejection(caught.value)


def test_a_date_that_is_not_one_is_shown_as_written_and_the_sender_stands_in_for_from() -> None:
    page = eml_to_html(b"Sender: s@x.test\r\nDate: some <day>\r\n\r\nhi")
    assert "<strong>Date:</strong> some &lt;day&gt;" in page and "<strong>From:</strong> s@x.test" in page


def test_a_malformed_header_does_not_lose_the_mail() -> None:
    """The library's current header rules raise IndexError on this one."""
    page = eml_to_html(_HEADERS + _part("text/plain; filename*0*", b"kept"))
    assert "kept" in page


@pytest.mark.parametrize("prefix", [b"\xef\xbb\xbf", b"\r\n\r\n", b"From a@x.test Tue Feb  3 10:00:00 2026\r\n"])
def test_what_an_export_puts_ahead_of_the_headers_is_skipped(prefix: bytes) -> None:
    assert "<strong>From:</strong> a@x.test" in eml_to_html(prefix + _HEADERS + b"\r\nhi")


@pytest.mark.parametrize("content", [
    b"", b"   ", b"just prose\nand: a colon\n", b"HTTP notes\n\nContent-Type: application/json\nThe payload is JSON.\n",
    b"\x89PNG\r\n\x1a\n" + b"\x00" * 100])
def test_a_file_that_is_not_a_mail_is_damaged(content: bytes) -> None:
    with pytest.raises(UnreadableFileError) as caught:
        eml_to_html(content)
    assert caught.value.details["user_reason"] == damaged_file_reason("eml")
    assert is_content_rejection(caught.value)  # so it is indexed as text when it is text


def test_a_mail_over_the_limit_is_refused_and_never_read_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """An .eml is text, so the text fallback would index every byte of its encoded attachments."""
    monkeypatch.setattr(eml_module, "MSG_MAX_BYTES", 10)
    with pytest.raises(NeverTextFileError, match=r"This \.eml file is larger than") as caught:
        eml_to_html(_HEADERS)
    back = pickle.loads(pickle.dumps(caught.value))  # the trip back from a parse worker
    assert type(back) is NeverTextFileError and back.details == caught.value.details
    assert not is_content_rejection(back)


@pytest.mark.parametrize("kind", ["mixed", "alternative"])
def test_nesting_is_followed_to_a_limit_and_never_by_recursion(kind: str) -> None:
    def nested(levels: int) -> bytes:
        parts = [f'Content-Type: multipart/{kind}; boundary="b{i}"\r\n\r\n--b{i}\r\n'.encode() for i in range(levels)]
        return _HEADERS + b"".join(parts) + b"Content-Type: text/plain\r\n\r\ndeep text\r\n"

    assert "deep text" in eml_to_html(nested(60))
    for levels in (300, 5000):
        with pytest.raises(NeverTextFileError) as caught:
            eml_to_html(nested(levels))
        assert not is_content_rejection(caught.value)
    assert "Attachments" in eml_to_html(_HEADERS + b"Content-Type: message/rfc822\r\n\r\n" * 300 + b"\r\nx")


def test_a_very_long_recipient_list_is_cut_not_slow() -> None:
    to = ", ".join(f'"User {i}" <user{i}@x.test>' for i in range(20_000))
    page = eml_to_html(f"From: a@x.test\r\nTo: {to}\r\n\r\nthe body".encode())
    assert "user1000@x.test" in page and "user19999@x.test" not in page and "the body" in page


_REMOTE = (
    '<p>kept</p><img src="https://tracker.test/a.gif"><table background="https://tracker.test/bg.png"></table>'
    '<style>p{background:url(https://tracker.test/s.png)}</style><p style="background:url(https://tracker.test/i.png)">x</p>'
    '<script src="https://tracker.test/s.js">run()</script><iframe src="https://tracker.test/f"></iframe>'
    '<link href="https://tracker.test/c.css">'
)


def test_remote_content_and_scripts_are_removed_from_the_body() -> None:
    page = eml_to_html(_HEADERS + _part("text/html", _REMOTE.encode()))
    assert "kept" in page and "tracker.test" not in page and "run()" not in page
    assert _body(page).startswith(msg_module.body_html(_REMOTE))  # the .msg cleaning, not a copy of it


_TRACKED_MAIL = _HEADERS + _part(
    "text/html", b'<p>Hello</p><img src="https://tracker.test/a.gif"><img src="data:image/png;base64,iVBORw0KGgo=">',
)


async def _remote_fetches_allowed(parse: object) -> list[bool]:
    from app.modules.parsers.image_parser.image_parser import ImageParser

    calls: list[bool] = []

    async def spy(urls: list[str], *_a: object, allow_remote_fetch: bool, **_k: object) -> list[None]:
        calls.append(allow_remote_fetch)
        return [None] * len(urls)

    # With the strip bypassed the remote image reaches the parser, which must still not fetch it.
    with patch.object(ImageParser, "urls_to_base64", side_effect=spy), \
         patch.object(msg_module, "_strip_remote", lambda _soup: None), \
         patch("app.modules.parsers.parse_pool.run_blocking", side_effect=lambda fn, *a, **_k: fn(*a)):
        await parse()  # type: ignore[operator]
    return calls


async def test_the_parsing_service_never_fetches_a_mail_s_images() -> None:
    from app.modules.parsers.email.msg_parser import EmlParser
    from app.modules.parsers.html_parser.selectolax_html_parser import (
        SelectolaxHtmlParser,
    )

    parser = EmlParser(SelectolaxHtmlParser(allow_remote_fetch=False))
    calls = await _remote_fetches_allowed(lambda: parser.parse(_TRACKED_MAIL, "mail.eml"))
    assert calls and not any(calls)


async def test_the_in_process_pipeline_never_fetches_a_mail_s_images() -> None:
    from app.events.processor import Processor
    from app.exceptions.indexing_exceptions import RecordDeletedError
    from app.modules.parsers.html_parser.selectolax_html_parser import (
        SelectolaxHtmlParser,
    )
    from app.modules.parsers.image_parser.image_parser import ImageParser

    processor = Processor.__new__(Processor)
    processor.logger = MagicMock()
    processor.parsers = {"html": SelectolaxHtmlParser(), "png": ImageParser(MagicMock())}
    processor.graph_provider = AsyncMock()
    processor.graph_provider.get_document = AsyncMock(return_value=None)

    async def run() -> None:
        with pytest.raises(RecordDeletedError):
            async for _ in processor.process_msg_document(
                "mail.eml", "r1", 1, "SMB", "org", _TRACKED_MAIL, "v1", extension="eml",
            ):
                pass

    calls = await _remote_fetches_allowed(run)
    assert calls and not any(calls)
