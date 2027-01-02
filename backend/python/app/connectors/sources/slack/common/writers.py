"""Who posted a Slack message: a person, or an app. One definition for the authors, the bot-message filter and the
record's writer fields, so a message is "app" for all of them or for none.

Slack marks an app's message by ``bot_id`` and ``bot_profile``; ``subtype`` ``bot_message`` is a post by an integration
with no user, and its ``username`` overrides the bot's name on that one message
(https://docs.slack.dev/reference/events/message/bot_message, read 2026-12-31). A bot has an ``id``, a ``name`` and the
``app_id`` of the app it belongs to (https://docs.slack.dev/reference/methods/bots.info, read 2026-12-31), and a message
read from history carries that ``app_id`` (https://api.slack.com/metadata/using, read 2026-12-31). The fields inside
``bot_profile`` are not listed on Slack's current pages; ``id``, ``app_id`` and ``name`` are read from it when present.
``username`` is never a key or a name here: any post can set it to any text, a person's name included.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.schema.arango.documents import MESSAGE_APPS_STORED_MAX

if TYPE_CHECKING:
    from collections.abc import Iterable

SLACKBOT_USER_ID = "USLACKBOT"

HUMAN, APP, MIXED = "HUMAN", "APP", "MIXED"


def app_posted(msg: dict[str, Any]) -> bool:
    # An app's message carries bot_id beside the app's own user id. A user id is opaque ("not to rely on a particular
    # structure", https://docs.slack.dev/reference/objects/user-object, read 2027-01-02), so its letters decide nothing.
    return (bool(msg.get("bot_id")) or bool(msg.get("bot_profile")) or msg.get("subtype") == "bot_message"
            or msg.get("user") == SLACKBOT_USER_ID)


def _profile(msg: dict[str, Any]) -> dict[str, Any]:
    profile = msg.get("bot_profile")
    return profile if isinstance(profile, dict) else {}


def app_key(msg: dict[str, Any]) -> str | None:
    """The app's id, else the bot's: one app keeps its key across a rename of its bot."""
    profile = _profile(msg)
    for value in (msg.get("app_id"), profile.get("app_id"), msg.get("bot_id"), profile.get("id")):
        if isinstance(value, str) and value:
            return value
    return None


def app_name(msg: dict[str, Any]) -> str:
    name = _profile(msg).get("name")
    return name.strip() if isinstance(name, str) else ""


def message_app_fields(messages: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """``writer_kind``, ``app_ids`` and ``app_names`` as ``MessageRecord`` keyword arguments, with ``writers_read`` so
    the save writes all three even where one is not known: a value stored by an earlier save never outlives the read.

    A message with no user that no app posted (a system message) counts for neither kind; a record of only those has no
    kind. The lists are in the order the apps first posted, each name the newest that app gave; they are None (unknown)
    when an app-posted message names no app or there are more apps than the stored bound, and [] for people only."""
    names: dict[str, str] = {}
    human = app = keyless = False
    for msg in messages:
        if app_posted(msg):
            app = True
            key = app_key(msg)
            if key is None:
                keyless = True
            else:
                names[key] = app_name(msg) or names.get(key, "")
        elif msg.get("user"):
            human = True
    kind = MIXED if human and app else APP if app else HUMAN if human else None
    if kind is None:
        return {"writer_kind": None, "app_ids": None, "app_names": None, "writers_read": True}
    if keyless or len(names) > MESSAGE_APPS_STORED_MAX:
        return {"writer_kind": kind, "app_ids": None, "app_names": None, "writers_read": True}
    return {"writer_kind": kind, "app_ids": list(names), "app_names": list(names.values()), "writers_read": True}


__all__ = ["APP", "HUMAN", "MIXED", "SLACKBOT_USER_ID", "app_key", "app_name", "app_posted", "message_app_fields"]


def set_message_app_fields(record: Any, messages: Iterable[dict[str, Any]]) -> None:  # noqa: ANN401 - a MessageRecord
    """Set who posted on a loaded ``MessageRecord`` that is saved again from ``messages`` read now: without this, the
    fields it was loaded with are written back, though the messages read may no longer say the same."""
    for name, value in message_app_fields(messages).items():
        setattr(record, name, value)
