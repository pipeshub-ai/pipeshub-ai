"""The shared mail fields of a Gmail message, from the ``full`` message the sync already reads."""

from __future__ import annotations

import unicodedata
from typing import Any

from app.connectors.sources.google.common.gmail_attachment_rule import (
    gmail_has_attachment,
)
from app.models.mail_fields import address_fields, mailbox_id_or_none
from app.utils.mail_address import parse_address_header, split_address_header

_ADDRESS_HEADERS = ("from", "to", "cc")


def _epoch_ms(value: object) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _address_headers(message: dict[str, Any]) -> dict[str, list[str]] | None:
    """Every value of From, To and Cc on the message's top-level part, by lower-case name; None when the message
    carries no header list, so nothing about its addresses was read."""
    payload = message.get("payload")
    headers = payload.get("headers") if isinstance(payload, dict) else None
    if not isinstance(headers, list):
        return None
    found: dict[str, list[str]] = {name: [] for name in _ADDRESS_HEADERS}
    for header in headers:
        if not isinstance(header, dict):
            continue
        name = str(header.get("name") or "").lower()
        value = header.get("value")
        if name in found and isinstance(value, str) and value.strip():
            found[name].append(value)
    return found


def _sender(values: list[str]) -> str | None:
    # RFC 5322 allows one From field, and it is a mailbox-list (section 3.6.2): a message with two fields that differ,
    # or one field naming more than one author, names no one sender. An entry that holds no address may be a second
    # author, so it too leaves the sender unknown rather than naming the one address that could be read.
    if len(set(values)) != 1:
        return None
    parsed = parse_address_header(values[0], limit=None)
    return values[0] if not parsed.unparsed and len(parsed.addresses) <= 1 else None


def _entries(values: list[str]) -> list[str]:
    # Each header split on its own: an open quote or bracket in one cannot swallow the separator before the next.
    return [entry for value in values for entry in split_address_header(unicodedata.normalize("NFC", value))]


def gmail_core_fields(message: dict[str, Any], mailbox_id: str | None) -> dict[str, Any]:
    """The shared mail fields of ``message`` (a ``users.messages.get`` answer in ``full`` or ``metadata`` format).

    To and Cc that the message does not have are read as no recipients of that kind; a header repeated (which
    RFC 5322 forbids, but mail in the wild carries) is read as one list of every recipient it names, so a stored list
    never leaves out one of them. A message with no header list leaves every address field unknown, and
    ``labelIds`` that Gmail did not return leave the draft state unknown. Bcc is never read here.

    ``internalDate`` is Gmail's own timestamp of the mail (the one the inbox is ordered by), not the sender's Date
    header, which the sender writes. ``DRAFT`` is a system label Gmail applies itself and that cannot be applied by
    hand."""
    headers = _address_headers(message)
    if headers is None:
        fields = address_fields(None, None, None)
    else:
        fields = address_fields(_sender(headers["from"]), _entries(headers["to"]), _entries(headers["cc"]))
    label_ids = message.get("labelIds")
    fields["has_attachments"] = gmail_has_attachment(message.get("payload"))
    fields["is_draft"] = "DRAFT" in label_ids if isinstance(label_ids, list) else None
    fields["received_at_timestamp"] = _epoch_ms(message.get("internalDate"))
    fields["mailbox_id"] = mailbox_id_or_none(mailbox_id)
    return fields
