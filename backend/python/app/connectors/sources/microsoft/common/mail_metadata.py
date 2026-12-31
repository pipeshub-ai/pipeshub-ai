"""The hidden header block the Outlook connectors put in front of a mail's HTML, so its headers are indexed with its text."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.entities import MailRecord


def with_searchable_headers(email_body: str, record: MailRecord) -> str:
    """``email_body`` with a hidden block of the sender, To, Cc, Bcc and subject in front; unchanged when none is known.

    Graph lists Bcc only on the sender's copy, and a copy is readable only by its mailbox's readers, who see the same
    Bcc in Outlook. A recipient's copy has none, so it gets no Bcc line.
    """
    metadata_parts = {
        "From": record.from_email,
        "To": ", ".join(record.to_emails) if record.to_emails else None,
        "CC": ", ".join(record.cc_emails) if record.cc_emails else None,
        "BCC": ", ".join(record.bcc_emails) if record.bcc_emails else None,
        "Subject": record.subject,
    }
    metadata_lines = [f"{key}: {html.escape(value)}" for key, value in metadata_parts.items() if value]
    if not metadata_lines:
        return email_body
    metadata_content = "<br>\n".join(metadata_lines)
    return f'<div style="display:none;" class="email-metadata">{metadata_content}</div>\n' + email_body
