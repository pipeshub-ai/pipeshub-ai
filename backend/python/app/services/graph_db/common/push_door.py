"""The door of custom sources. Their grants count for a person only while the person's node says it is open for the
account it names now: ``pushOpenFor`` equals ``userId``, both non-empty. Anything else is closed. Other connector types are
not concerned. Every query that decides who reaches a connector carries this (each store's ``accessLimit`` helpers)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors

if TYPE_CHECKING:
    from collections.abc import Mapping

#: An app's ``type`` is compared upper-cased with this.
CUSTOM_SOURCE_TYPE = Connectors.CUSTOM_SOURCE.value
#: Every field of the door on a person node. Closing removes them all in one write: a ``users`` schema an older release put
#: back knows none of them and refuses a write that leaves any behind.
PUSH_DOOR_FIELDS = ("pushOpenFor", "pushCheck", "pushOwnerAccount", "pushOwnerLife", "pushAddresses")


def is_custom_source(app_type: object) -> bool:
    return str(app_type or "").upper() == CUSTOM_SOURCE_TYPE


def door_value(person: Mapping[str, object] | None) -> str:
    """What a cached answer about a custom source is keyed by: "" while the door is closed, else the account it is open
    for and the life of the account whose grants the node carries."""
    person = person or {}
    user_id = person.get("userId")
    if not isinstance(user_id, str) or not user_id or person.get("pushOpenFor") != user_id:
        return ""
    return "\x1f".join((user_id, str(person.get("pushOwnerAccount") or ""), str(person.get("pushOwnerLife") or "")))
