"""The hidden header block the Outlook connectors put in front of a mail's HTML, so its headers are indexed with its text."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.entities import MailRecord


def with_searchable_headers(email_body: str, record: MailRecord) -> str:
    """``email_body`` with a hidden block of the sender, To, Cc and subject in front; unchanged when none is known.

    Bcc is left out: only the sender's copy holds it, and the block is indexed text, so it would make a Bcc address a
    search key on Outlook mail while it is none on any other mail source.
    """
    metadata_parts = {
        "From": record.from_email,
        "To": ", ".join(record.to_emails) if record.to_emails else None,
        "CC": ", ".join(record.cc_emails) if record.cc_emails else None,
        "Subject": record.subject,
    }
    metadata_lines = [f"{key}: {html.escape(value)}" for key, value in metadata_parts.items() if value]
    if not metadata_lines:
        return email_body
    metadata_content = "<br>\n".join(metadata_lines)
    return f'<div style="display:none;" class="email-metadata">{metadata_content}</div>\n' + email_body
