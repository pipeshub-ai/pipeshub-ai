"""The shared mail fields a connector writes on a ``Mail`` node, and which connectors write them.

A connector reads these values on every sync, but they reach the store only for a connector in
``MAIL_FIELD_WRITERS``. The store schema that accepts them ships a release before any connector is listed, so a
build that rolls back to the previous release can still update a mail that holds them. Each addition to the set is
its own reviewed change.

Absent means unknown: a value that could not be read is left out, never written as null or as an empty value.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.utils.mail_address import (
    MAIL_RECIPIENTS_STORED_MAX,
    mail_domains,
    normalise_mail_address,
    parse_address_entries,
    parse_address_header,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.constants.arangodb import Connectors

MAIL_FIELD_WRITERS: frozenset[Connectors] = frozenset()

# Mail record attribute -> stored property, in the order they are written.
MAIL_FIELD_PROPERTIES: dict[str, str] = {
    "from_address": "fromAddress",
    "from_domain": "fromDomain",
    "to_addresses": "toAddresses",
    "cc_addresses": "ccAddresses",
    "recipient_domains": "recipientDomains",
    "has_attachments": "hasAttachments",
    "is_draft": "isDraft",
    "received_at_timestamp": "receivedAtTimestamp",
    "mailbox_id": "mailboxId",
}


def writes_mail_fields(connector: object) -> bool:
    """Whether ``connector`` (a ``Connectors`` member or its value) writes the shared mail fields."""
    return any(connector in (member, member.value) for member in MAIL_FIELD_WRITERS)


def _recipients(raw: str | Iterable[str] | None) -> list[str] | None:
    # A string is a raw header and keeps header syntax; a list is the source's own entries, one mailbox each.
    if raw is None:
        return None
    parsed = parse_address_header(raw, limit=None) if isinstance(raw, str) else parse_address_entries(raw, limit=None)
    return parsed.known()


def address_fields(
    sender: str | None, to: str | Iterable[str] | None, cc: str | Iterable[str] | None,
) -> dict[str, Any]:
    """The address fields of a mail, in stored form. ``to`` and ``cc`` are a raw header or a list of entries, one
    mailbox each. A list stays unknown (``None``) when the source did not say, or when it named recipients and none
    was an address (a legacy DN only); an empty one is a mail read with no such recipients. The recipient domains
    come from every recipient, so they stay complete when a list is cut, and are unknown when either list is."""
    from_address = normalise_mail_address(sender)
    to_all = _recipients(to)
    cc_all = _recipients(cc)
    return {
        "from_address": from_address,
        "from_domain": from_address.rpartition("@")[2] if from_address else None,
        "to_addresses": None if to_all is None else to_all[:MAIL_RECIPIENTS_STORED_MAX],
        "cc_addresses": None if cc_all is None else cc_all[:MAIL_RECIPIENTS_STORED_MAX],
        "recipient_domains": None if to_all is None or cc_all is None else mail_domains([*to_all, *cc_all]),
    }


def mailbox_id_or_none(value: str | None) -> str | None:
    """A mailbox id fit to store: the thread key is composed as ``<mailboxId>:<threadId>`` and split on the first
    ``:``, so an id holding one is not stored."""
    if not value or ":" in value:
        return None
    return value
