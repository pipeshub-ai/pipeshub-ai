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


HEADERS = [
    ("From", '"Doe, John" <John.Doe@Example.COM>'),
    ("To", '"Lee, Ann" <ann@partner.example>, ops@faß.de'),
    ("Cc", "undisclosed-recipients:;"),
]


def _message(headers: list[tuple[str, str]] | None = None, **overrides: object) -> dict:
    payload = _part("multipart/mixed", parts=[PLAIN, PDF])
    payload["headers"] = [*payload["headers"], *({"name": n, "value": v} for n, v in (HEADERS if headers is None else headers))]
    message = {"id": "m1", "threadId": "t1", "labelIds": ["INBOX", "UNREAD"], "internalDate": "1767225600000",
               "payload": payload}
    message.update(overrides)
    return message


def test_a_message_gives_the_stored_forms() -> None:
    assert gmail_core_fields(_message(), "1029384756") == {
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
    assert gmail_core_fields(_message(labelIds=["DRAFT"]), None)["is_draft"] is True


def test_missing_labels_and_date_stay_unknown() -> None:
    fields = gmail_core_fields(_message([], labelIds=None, internalDate=None), None)
    assert fields["is_draft"] is None
    assert fields["received_at_timestamp"] is None
    assert fields["from_address"] is None and fields["from_domain"] is None


def test_a_header_the_message_does_not_have_is_no_recipients_of_that_kind() -> None:
    fields = gmail_core_fields(_message([("From", "a@x.com"), ("To", "b@y.com")]), None)
    assert (fields["to_addresses"], fields["cc_addresses"]) == (["b@y.com"], [])
    assert fields["recipient_domains"] == ["y.com"] and fields["recipients_partial"] is False


@pytest.mark.parametrize("payload", [None, {}, {"headers": None}, {"headers": "To: b@y.com"}], ids=repr)
def test_a_message_with_no_header_list_leaves_every_address_field_unknown(payload: object) -> None:
    fields = gmail_core_fields({"id": "m1", "labelIds": ["INBOX"], "payload": payload}, None)
    assert all(fields[k] is None for k in (
        "from_address", "from_domain", "to_addresses", "cc_addresses", "recipient_domains", "recipients_partial"))


def test_quoted_names_with_commas_comments_and_encoded_words_stay_one_recipient_each() -> None:
    fields = gmail_core_fields(_message([
        ("From", "=?UTF-8?B?Sm9obg==?= <j@x.com>"),
        ("To", '"Lee, Ann" <ann@p.example>, "O\\"Neil, Pat" <pat@p.example>, c@d.com (Team West)'),
    ]), None)
    assert fields["from_address"] == "j@x.com"
    assert fields["to_addresses"] == ["ann@p.example", "pat@p.example", "c@d.com"]
    assert fields["recipients_partial"] is False


def test_a_group_gives_its_members_and_an_empty_group_gives_none() -> None:
    fields = gmail_core_fields(_message([
        ("From", "a@x.com"), ("To", 'Team: b@y.com, "Doe, J" <j@z.example>;'), ("Cc", "undisclosed-recipients:;"),
    ]), None)
    assert fields["to_addresses"] == ["b@y.com", "j@z.example"] and fields["cc_addresses"] == []
    assert fields["recipients_partial"] is False


def test_a_header_with_no_address_in_it_is_unknown_not_empty() -> None:
    fields = gmail_core_fields(_message([("From", "not an address"), ("To", "garbage"), ("Cc", "c@d.com")]), None)
    assert fields["from_address"] is None and fields["from_domain"] is None
    assert fields["to_addresses"] is None, "no address read is unknown, never no recipients"
    assert fields["cc_addresses"] == ["c@d.com"]
    assert fields["recipient_domains"] is None and fields["recipients_partial"] is True


def test_a_malformed_entry_keeps_the_good_ones_and_marks_the_mail_partial() -> None:
    fields = gmail_core_fields(_message([("From", "a@x.com"), ("To", 'b@y.com, "open <c@d.com>')]), None)
    assert fields["to_addresses"] == ["b@y.com"] and fields["recipients_partial"] is True


def test_a_repeated_header_gives_every_recipient_and_each_is_read_alone() -> None:
    # RFC 5322 allows one To field; a second one still names recipients, and an open quote in one cannot eat the next.
    fields = gmail_core_fields(_message([
        ("From", "a@x.com"), ("To", '"open <b@y.com>'), ("To", "c@d.com"), ("Cc", "e@f.com"), ("Cc", "E@F.com"),
    ]), None)
    assert fields["to_addresses"] == ["c@d.com"] and fields["cc_addresses"] == ["e@f.com"]
    assert fields["recipients_partial"] is True


def test_two_different_senders_name_no_sender() -> None:
    fields = gmail_core_fields(_message([("From", "a@x.com"), ("From", "b@y.com"), ("To", "c@d.com")]), None)
    assert fields["from_address"] is None and fields["from_domain"] is None
    same = gmail_core_fields(_message([("From", "a@x.com"), ("From", "a@x.com")]), None)
    assert same["from_address"] == "a@x.com"


def test_a_from_naming_several_authors_names_no_sender() -> None:
    # RFC 5322 section 3.6.2: From is a mailbox-list, the author(s); a Sender field must go with more than one.
    fields = gmail_core_fields(_message([
        ("From", 'a@x.com, "Doe, B" <b@y.com>'), ("Sender", "a@x.com"), ("To", "c@d.com"),
    ]), None)
    assert fields["from_address"] is None and fields["from_domain"] is None
    assert fields["to_addresses"] == ["c@d.com"]
    quoted = gmail_core_fields(_message([("From", '"Doe, John" <j@x.com>')]), None)
    assert quoted["from_address"] == "j@x.com"
    twice = gmail_core_fields(_message([("From", "a@x.com, A@X.com")]), None)
    assert twice["from_address"] == "a@x.com"


@pytest.mark.parametrize("value", ["a@x.com, b@", "Doe, John <j@x.com>", "a@x.com, not an address"])
def test_a_from_with_an_entry_that_is_no_address_names_no_sender(value: str) -> None:
    # The entry that cannot be read may be a second author, so the one address that can be read is not the sender.
    fields = gmail_core_fields(_message([("From", value), ("To", "c@d.com")]), None)
    assert fields["from_address"] is None and fields["from_domain"] is None
    assert fields["to_addresses"] == ["c@d.com"]


def test_bcc_on_the_senders_copy_reaches_no_field() -> None:
    # Gmail keeps Bcc only on the sender's copy; no shared field holds it, so no recipient's reader reaches it.
    sent = _message([("From", "a@x.com"), ("To", "b@y.com"), ("Bcc", "hidden@z.example")], labelIds=["SENT"])
    fields = gmail_core_fields(sent, None)
    assert "hidden@z.example" not in repr(fields) and "z.example" not in repr(fields)
    assert fields["to_addresses"] == ["b@y.com"] and fields["recipient_domains"] == ["y.com"]


def test_delivered_to_and_reply_to_are_not_recipients() -> None:
    fields = gmail_core_fields(_message([
        ("From", "a@x.com"), ("To", "b@y.com"), ("Delivered-To", "me@z.example"), ("Reply-To", "r@w.example"),
    ]), None)
    assert fields["to_addresses"] == ["b@y.com"] and fields["recipient_domains"] == ["y.com"]


def test_both_gmail_connectors_are_writers() -> None:
    from app.config.constants.arangodb import Connectors

    assert Connectors.GOOGLE_MAIL in MAIL_FIELD_WRITERS
    assert Connectors.GOOGLE_MAIL_WORKSPACE in MAIL_FIELD_WRITERS
