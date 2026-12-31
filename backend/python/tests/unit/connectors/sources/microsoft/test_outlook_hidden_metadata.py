"""The hidden header block both Outlook connectors put in front of a mail's HTML, which is indexed as the mail's text.

Graph lists Bcc only on the sender's copy (a recipient's copy has no ``bccRecipients``), and a copy is readable only by
its mailbox's readers. So the sender's copy keeps its Bcc line and a recipient's copy never gets one.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)

CONNECTORS = pytest.mark.parametrize("cls", [OutlookConnector, OutlookIndividualConnector], ids=["outlook", "outlook-individual"])


def _mail(**over: object) -> SimpleNamespace:
    fields = {
        "from_email": "ada@example.com", "to_emails": ["bo@example.org"], "cc_emails": ["cy@example.org"],
        "bcc_emails": [], "subject": "Q3 plan",
    }
    return SimpleNamespace(**{**fields, **over})


def _augment(cls: type, body: str, record: SimpleNamespace) -> str:
    return cls.__new__(cls)._augment_email_html_with_metadata(body, record)


@CONNECTORS
@pytest.mark.parametrize("bcc", [[], None], ids=["empty", "absent"])
def test_a_recipients_copy_gets_no_bcc_line(cls: type, bcc: list[str] | None) -> None:
    # What _process_single_message builds from a received message: Graph sends no bccRecipients on it.
    result = _augment(cls, "<p>Body</p>", _mail(bcc_emails=bcc))

    assert "bcc" not in result.lower()
    for line in ("From: ada@example.com", "To: bo@example.org", "CC: cy@example.org", "Subject: Q3 plan"):
        assert line in result


@CONNECTORS
def test_the_senders_copy_keeps_its_bcc_line(cls: type) -> None:
    result = _augment(cls, "<p>Body</p>", _mail(bcc_emails=["dee@example.net", "eve@example.net"]))

    assert result.startswith('<div style="display:none;" class="email-metadata">')
    assert "BCC: dee@example.net, eve@example.net" in result
    assert result.endswith("<p>Body</p>")


@CONNECTORS
def test_the_block_is_html_escaped(cls: type) -> None:
    result = _augment(cls, "<p>Body</p>", _mail(subject="<script>x</script> & co", bcc_emails=['"Dee" <dee@example.net>']))

    assert "<script>" not in result.split("</div>", 1)[0]
    assert "Subject: &lt;script&gt;x&lt;/script&gt; &amp; co" in result
    assert "BCC: &quot;Dee&quot; &lt;dee@example.net&gt;" in result


@CONNECTORS
def test_a_mail_with_no_known_headers_gets_no_block(cls: type) -> None:
    record = _mail(from_email=None, to_emails=[], cc_emails=None, bcc_emails=[], subject=None)

    assert _augment(cls, "<p>Body</p>", record) == "<p>Body</p>"
