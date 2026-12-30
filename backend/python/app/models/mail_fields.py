"""The shared mail fields a connector writes on a ``Mail`` node, and which connectors write them.

A connector reads these values on every sync, but they reach the store only for a connector in
``MAIL_FIELD_WRITERS``. The store schema that accepts them ships a release before any connector is listed, so a
build that rolls back to the previous release can still update a mail that holds them. Each addition to the set is
its own reviewed change.

Absent means unknown: a value that could not be read is left out, never written as null or as an empty value.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.utils.mail_address import mail_addresses, mail_domains, normalise_mail_address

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


def _addresses(raw: str | Iterable[str] | None) -> list[str] | None:
    if raw is None:
        return None
    return mail_addresses(raw if isinstance(raw, str) else list(raw))


def address_fields(
    sender: str | None, to: str | Iterable[str] | None, cc: str | Iterable[str] | None,
) -> dict[str, Any]:
    """The address fields of a mail, in stored form. ``to`` and ``cc`` are a header value or a list of addresses,
    ``None`` when the source did not say (they stay unknown); an empty one is a mail read with no such recipients."""
    from_address = normalise_mail_address(sender)
    to_addresses = _addresses(to)
    cc_addresses = _addresses(cc)
    recipients = None if to_addresses is None or cc_addresses is None else mail_domains([*to_addresses, *cc_addresses])
    return {
        "from_address": from_address,
        "from_domain": from_address.rpartition("@")[2] if from_address else None,
        "to_addresses": to_addresses,
        "cc_addresses": cc_addresses,
        "recipient_domains": recipients,
    }


def mailbox_id_or_none(value: str | None) -> str | None:
    """A mailbox id fit to store: the thread key is composed as ``<mailboxId>:<threadId>`` and split on the first
    ``:``, so an id holding one is not stored."""
    if not value or ":" in value:
        return None
    return value
