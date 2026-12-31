"""The hidden header block both Outlook connectors put in front of a mail's HTML, which is indexed as the mail's text.

It makes the sender, recipients and subject searchable. Bcc is left out: it is held only by the sender's copy, and a Bcc
address must not be a text-search key on Outlook when it is none on any other mail source.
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
        "bcc_emails": ["hidden.one@example.net", "Hidden.Two@Example.NET"], "subject": "Q3 plan",
    }
    return SimpleNamespace(**{**fields, **over})


def _augment(cls: type, body: str, record: SimpleNamespace) -> str:
    return cls.__new__(cls)._augment_email_html_with_metadata(body, record)


@CONNECTORS
def test_bcc_never_reaches_the_indexed_block(cls: type) -> None:
    result = _augment(cls, "<p>Body</p>", _mail())

    lowered = result.lower()
    assert "hidden.one@example.net" not in lowered and "hidden.two@example.net" not in lowered
    assert "bcc" not in lowered


@CONNECTORS
def test_the_sender_recipients_and_subject_stay_searchable(cls: type) -> None:
    result = _augment(cls, "<p>Body</p>", _mail())

    assert result.startswith('<div style="display:none;" class="email-metadata">')
    for line in ("From: ada@example.com", "To: bo@example.org", "CC: cy@example.org", "Subject: Q3 plan"):
        assert line in result
    assert result.endswith("<p>Body</p>")


@CONNECTORS
def test_a_mail_with_only_bcc_gets_no_block(cls: type) -> None:
    record = _mail(from_email=None, to_emails=[], cc_emails=[], subject=None)

    assert _augment(cls, "<p>Body</p>", record) == "<p>Body</p>"
