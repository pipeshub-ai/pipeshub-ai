"""The shared mail fields of a Gmail message, from the ``full`` message the sync already reads."""

from __future__ import annotations

from typing import Any

from app.connectors.sources.google.common.gmail_attachment_rule import (
    gmail_has_attachment,
)
from app.models.mail_fields import address_fields, mailbox_id_or_none


def _epoch_ms(value: object) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def gmail_core_fields(message: dict[str, Any], headers: dict[str, str], mailbox_id: str | None) -> dict[str, Any]:
    """``headers``: the message's parsed headers (lower-case names). A header the message does not have is read as
    no recipients of that kind; ``labelIds`` that Gmail did not return leave the draft state unknown.

    ``internalDate`` is Gmail's own timestamp of the mail (the one the inbox is ordered by), not the sender's Date
    header, which the sender writes. ``DRAFT`` is a system label Gmail applies itself and that cannot be applied by
    hand."""
    fields = address_fields(headers.get("from") or None, headers.get("to", ""), headers.get("cc", ""))
    label_ids = message.get("labelIds")
    fields["has_attachments"] = gmail_has_attachment(message.get("payload"))
    fields["is_draft"] = "DRAFT" in label_ids if isinstance(label_ids, list) else None
    fields["received_at_timestamp"] = _epoch_ms(message.get("internalDate"))
    fields["mailbox_id"] = mailbox_id_or_none(mailbox_id)
    return fields
