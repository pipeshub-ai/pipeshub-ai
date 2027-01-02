"""The shared mail fields a connector writes on a ``Mail`` node, and which connectors write them.

A connector reads these values on every sync, but they reach the store only for a connector in
``MAIL_FIELD_WRITERS``. The store schema that accepts them ships a release before any connector is listed, so a
build that rolls back to the previous release can still update a mail that holds them. Each addition to the set is
its own reviewed change.

Absent means unknown: a value that could not be read is left out, never written as null or as an empty value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.utils.mail_address import (
    MAIL_RECIPIENTS_STORED_MAX,
    mail_domains,
    normalise_mail_address,
    parse_address_entries,
    parse_address_header,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from logging import Logger

    from app.utils.mail_address import MailAddressList

# Gmail is not listed: its records answer no mail field (``record_fields.MAIL_FIELDS_NOT_ANSWERED``).
MAIL_FIELD_WRITERS: frozenset[Connectors] = frozenset({Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL})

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
    "recipients_partial": "recipientsPartial",
}


def writes_mail_fields(connector: object) -> bool:
    """Whether ``connector`` (a ``Connectors`` member or its value) writes the shared mail fields."""
    return any(connector in (member, member.value) for member in MAIL_FIELD_WRITERS)


def _recipients(raw: str | Iterable[str] | None) -> MailAddressList | None:
    # A string is a raw header and keeps header syntax; a list is the source's own entries, one mailbox each.
    if raw is None:
        return None
    return parse_address_header(raw, limit=None) if isinstance(raw, str) else parse_address_entries(raw, limit=None)


def _partial(lists: list[MailAddressList | None]) -> bool | None:
    """True when a read list named an entry that is not an address; False only when both were read and clean."""
    if any(parsed is not None and parsed.unparsed for parsed in lists):
        return True
    return False if all(parsed is not None for parsed in lists) else None


@dataclass
class RecipientParseTally:
    """What one sync round's To and Cc lists held that was not an address: counts only, never an entry."""

    mails_read: int = 0
    mails_partial: int = 0
    mails_recipients_unknown: int = 0
    entries_legacy_dn: int = 0
    entries_no_address: int = 0
    entries_malformed: int = 0

    def add(self, lists: list[MailAddressList | None], *, partial: bool | None) -> None:
        read = [parsed for parsed in lists if parsed is not None]
        if not read:
            return
        self.mails_read += 1
        self.mails_partial += partial is True
        self.mails_recipients_unknown += any(parsed.known() is None for parsed in read)
        for parsed in read:
            self.entries_legacy_dn += parsed.legacy_dn
            self.entries_no_address += parsed.no_address
            self.entries_malformed += parsed.malformed

    def counts(self) -> dict[str, int]:
        return dict(vars(self))

    def log(self, logger: Logger, connector_id: str) -> None:
        """One line for the round, only when an entry was not an address."""
        if self.entries_legacy_dn or self.entries_no_address or self.entries_malformed or self.mails_recipients_unknown:
            logger.info("mail_fields.recipients_unparsed", extra={"connector_id": connector_id, **self.counts()})


def address_fields(
    sender: str | None, to: str | Iterable[str] | None, cc: str | Iterable[str] | None,
    *, tally: RecipientParseTally | None = None,
) -> dict[str, Any]:
    """The address fields of a mail, in stored form. ``to`` and ``cc`` are a raw header or a list of entries, one
    mailbox each. A list stays unknown (``None``) when the source did not say, or when it named recipients and none
    was an address (a legacy DN only); an empty one is a mail read with no such recipients. The recipient domains
    come from every recipient, so they stay complete when a list is cut, and are unknown when either list is.

    ``recipients_partial`` is true when To or Cc named an entry that is not an address (its good addresses are kept),
    false when both were read and every entry parsed, and unknown otherwise. Bcc is never passed here."""
    from_address = normalise_mail_address(sender)
    to_parsed, cc_parsed = _recipients(to), _recipients(cc)
    partial = _partial([to_parsed, cc_parsed])
    if tally is not None:
        tally.add([to_parsed, cc_parsed], partial=partial)
    to_all = None if to_parsed is None else to_parsed.known()
    cc_all = None if cc_parsed is None else cc_parsed.known()
    return {
        "from_address": from_address,
        "from_domain": from_address.rpartition("@")[2] if from_address else None,
        "to_addresses": None if to_all is None else to_all[:MAIL_RECIPIENTS_STORED_MAX],
        "cc_addresses": None if cc_all is None else cc_all[:MAIL_RECIPIENTS_STORED_MAX],
        "recipient_domains": None if to_all is None or cc_all is None else mail_domains([*to_all, *cc_all]),
        "recipients_partial": partial,
    }


def mailbox_id_or_none(value: str | None) -> str | None:
    """A mailbox id fit to store: the thread key is composed as ``<mailboxId>:<threadId>`` and split on the first
    ``:``, so an id holding one is not stored."""
    if not value or ":" in value:
        return None
    return value
