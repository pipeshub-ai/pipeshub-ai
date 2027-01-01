"""The Gmail attachment rule and the shared mail fields of a Gmail message.

The corpus below fixes what ``hasAttachments`` means for Gmail. A changed expectation is a changed rule: it raises
GMAIL_ATTACHMENT_RULE_VERSION and needs a re-read of the mail stored under the old one.
"""
from __future__ import annotations

import base64

import pytest

from app.connectors.sources.google.common import gmail_attachment_rule
from app.connectors.sources.google.common.gmail_attachment_rule import (
    GMAIL_ATTACHMENT_RULE_VERSION,
    gmail_has_attachment,
)
from app.connectors.sources.google.common.gmail_mail_fields import gmail_core_fields
from app.models.mail_fields import MAIL_FIELD_WRITERS


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _part(mime: str, filename: str = "", *, disposition: str = "", cid: str = "", data: str = "",
          parts: list | None = None) -> dict:
    headers = [{"name": "Content-Type", "value": mime}]
    if disposition:
        headers.append({"name": "Content-Disposition", "value": disposition})
    if cid:
        headers.append({"name": "Content-ID", "value": cid})
    part: dict = {"mimeType": mime, "filename": filename, "headers": headers, "body": {"data": _b64(data)} if data else {}}
    if parts is not None:
        part["parts"] = parts
    return part


def _html(body: str) -> dict:
    return _part("text/html", data=body)


PLAIN = _part("multipart/alternative", parts=[_part("text/plain", data="hi"), _html("<p>hi</p>")])
PDF = _part("application/pdf", "quote.pdf", disposition='attachment; filename="quote.pdf"')
LOGO = _part("image/png", "logo.png", disposition='inline; filename="logo.png"', cid="<logo@x>")
# Gmail serves a large body by ``attachmentId`` instead of inline ``data``: the html is not in the payload.
HTML_BY_ID = {"mimeType": "text/html", "filename": "", "headers": [{"name": "Content-Type", "value": "text/html"}],
              "body": {"attachmentId": "ANGjdJ8", "size": 2_400_000}}

# (case, payload, answer)
CORPUS = [
    ("plain text and html, no file", PLAIN, False),
    ("a file with disposition attachment", _part("multipart/mixed", parts=[PLAIN, PDF]), True),
    ("a logo the html shows by its content id",
     _part("multipart/related", parts=[_html('<img src="cid:logo@x">'), LOGO]), False),
    ("a content id compared without case", _part("multipart/related", parts=[_html('<img src="CID:Logo@X">'), LOGO]), False),
    ("a named inline part the html never shows",
     _part("multipart/related", parts=[_html("<p>no image</p>"), LOGO]), True),
    ("a named part with no content id and no disposition", _part("multipart/mixed", parts=[
        PLAIN, _part("text/csv", "rows.csv")]), True),
    ("a disposition attachment also shown in the html", _part("multipart/related", parts=[
        _html('<img src="cid:chart@x">'),
        _part("image/png", "chart.png", disposition='attachment; filename="chart.png"', cid="<chart@x>")]), True),
    ("the mail is itself one file (the payload root)", PDF, True),
    ("an attached message with no file name", _part("multipart/mixed", parts=[PLAIN, _part("message/rfc822")]), True),
    ("an S/MIME signature does not count", _part("multipart/signed", parts=[
        PLAIN, _part("application/pkcs7-signature", "smime.p7s", disposition="attachment")]), False),
    ("a PGP signature does not count", _part("multipart/signed", parts=[
        PLAIN, _part("application/pgp-signature", "signature.asc")]), False),
    ("an encrypted S/MIME mail is unknown", _part("application/pkcs7-mime", "smime.p7m", disposition="attachment"), None),
    ("a PGP-encrypted mail is unknown", _part("multipart/encrypted", parts=[
        _part("application/pgp-encrypted"), _part("application/octet-stream", "encrypted.asc")]), None),
    ("an inline picture next to an html body not in the payload is unknown",
     _part("multipart/related", parts=[HTML_BY_ID, LOGO]), None),
    ("a file with disposition attachment counts though the html is not in the payload",
     _part("multipart/mixed", parts=[_part("multipart/related", parts=[HTML_BY_ID, LOGO]), PDF]), True),
    ("an html body not in the payload and no named part", _part("multipart/alternative", parts=[
        _part("text/plain", data="hi"), HTML_BY_ID]), False),
    ("a reference that only starts with the content id is another picture",
     _part("multipart/related", parts=[_html('<img src="cid:logo@xy">'), LOGO]), True),
    ("a content id named in the text is no reference",
     _part("multipart/related", parts=[_html("<p>old image: cid:logo@x</p>"), LOGO]), True),
    ("a percent-encoded reference (RFC 2392)",
     _part("multipart/related", parts=[_html('<img src="cid:logo%40x">'), LOGO]), False),
    ("an html-escaped reference", _part("multipart/related", parts=[
        _html('<img src="cid:a&amp;b@x">'),
        _part("image/png", "a.png", disposition="inline", cid="<a&b@x>")]), False),
    ("an unquoted attribute reference", _part("multipart/related", parts=[_html("<img src=cid:logo@x>"), LOGO]), False),
    ("a css url() reference", _part("multipart/related", parts=[
        _html("<td style=\"background: url('cid:logo@x') no-repeat\">"), LOGO]), False),
    ("a css url() reference in a style block", _part("multipart/related", parts=[
        _html("<style>.h { background-image: url(cid:logo@x); }</style>"), LOGO]), False),
    ("no payload is unknown", {}, None),
    ("a payload that is not an object is unknown", None, None),
]


@pytest.mark.parametrize(("case", "payload", "answer"), CORPUS, ids=[c[0] for c in CORPUS])
def test_the_attachment_rule(case: str, payload: object, answer: bool | None) -> None:
    assert gmail_has_attachment(payload) is answer, case


def test_the_rule_version_is_one() -> None:
    assert GMAIL_ATTACHMENT_RULE_VERSION == 1


def test_the_rule_reads_no_state() -> None:
    # A pure function of the payload: the same payload gives the same answer, and it is not changed.
    payload = _part("multipart/related", parts=[_html('<img src="cid:logo@x">'), LOGO])
    before = repr(payload)
    assert gmail_has_attachment(payload) is gmail_has_attachment(payload) is False
    assert repr(payload) == before
    assert not [name for name in vars(gmail_attachment_rule) if name.startswith("_cache")]


def _message(**overrides: object) -> dict:
    message = {
        "id": "m1", "threadId": "t1", "labelIds": ["INBOX", "UNREAD"], "internalDate": "1767225600000",
        "payload": _part("multipart/mixed", parts=[PLAIN, PDF]),
    }
    message.update(overrides)
    return message


HEADERS = {
    "from": '"Doe, John" <John.Doe@Example.COM>',
    "to": '"Lee, Ann" <ann@partner.example>, ops@faß.de',
    "cc": "undisclosed-recipients:;",
}


def test_a_message_gives_the_stored_forms() -> None:
    assert gmail_core_fields(_message(), HEADERS, "1029384756") == {
        "from_address": "john.doe@example.com",
        "from_domain": "example.com",
        "to_addresses": ["ann@partner.example", "ops@xn--fa-hia.de"],
        "cc_addresses": [],
        "recipient_domains": ["partner.example", "xn--fa-hia.de"],
        "recipients_partial": False,
        "has_attachments": True,
        "is_draft": False,
        "received_at_timestamp": 1767225600000,
        "mailbox_id": "1029384756",
    }


def test_a_draft_is_told_by_its_system_label() -> None:
    assert gmail_core_fields(_message(labelIds=["DRAFT"]), HEADERS, None)["is_draft"] is True


def test_missing_labels_and_date_stay_unknown() -> None:
    fields = gmail_core_fields(_message(labelIds=None, internalDate=None), {}, None)
    assert fields["is_draft"] is None
    assert fields["received_at_timestamp"] is None
    assert fields["from_address"] is None
    # A header the message does not have: no recipients of that kind.
    assert fields["to_addresses"] == []


def test_gmail_is_not_a_writer() -> None:
    from app.config.constants.arangodb import Connectors

    assert Connectors.GOOGLE_MAIL not in MAIL_FIELD_WRITERS
    assert Connectors.GOOGLE_MAIL_WORKSPACE not in MAIL_FIELD_WRITERS
