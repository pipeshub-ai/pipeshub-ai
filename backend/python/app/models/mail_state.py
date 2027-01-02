"""A mail's own state on its ``Mail`` node: read, flag, importance, attachment names and mailing list.

These are the properties generation 2 of the mails rule adds. The rule ships a release before any connector writes
them, so a build rolled back by one release still accepts a mail that holds them. Every bound here is part of that
rule's hash: changing one is a new generation.

Absent means unknown. ``NONE`` and an empty list are known answers, never written in place of an absent value, and no
property is ever written as null.
"""

from __future__ import annotations

from app.config.constants.arangodb import Connectors

MAIL_FLAG_STATUSES: tuple[str, ...] = ("FLAGGED", "COMPLETE", "NONE")
MAIL_IMPORTANCES: tuple[str, ...] = ("HIGH", "NORMAL", "LOW")

# A stored list of this length is read as cut: a name it does not hold is unknown for that mail, not a miss.
MAIL_ATTACHMENT_NAMES_STORED_MAX = 100
# A name longer than this is never shortened: the writer leaves the whole list absent.
MAIL_ATTACHMENT_NAME_MAX_LENGTH = 255
# The RFC 2919 list identifier (the text inside the last ``<...>`` of ``List-Id``, lower-cased) is at most 255 characters.
MAIL_LIST_ID_MAX_LENGTH = 255

# Mail record attribute -> stored property.
MAIL_STATE_PROPERTIES: dict[str, str] = {
    "is_read": "isRead",
    "flag_status": "flagStatus",
    "importance": "importance",
    "attachment_names": "attachmentNames",
    "list_id": "listId",
}

# The connectors whose mails carry their state to the store. Each addition is its own reviewed change, as for
# ``mail_fields.MAIL_FIELD_WRITERS``; a connector not listed keeps every state property absent, so it reads as unknown.
MAIL_STATE_WRITERS: frozenset[Connectors] = frozenset({Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL})


def writes_mail_state(connector: object) -> bool:
    """Whether ``connector`` (a ``Connectors`` member or its value) writes the mail state properties."""
    return any(connector in (member, member.value) for member in MAIL_STATE_WRITERS)
