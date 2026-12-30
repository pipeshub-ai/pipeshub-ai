"""Slack users as SourcePerson values for authorship links."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models.entities import SourcePerson

if TYPE_CHECKING:
    from collections.abc import Iterable

SLACKBOT_USER_ID = "USLACKBOT"


def file_uploader(
    file: dict[str, Any], user_id_to_email: dict[str, str], user_id_to_name: dict[str, str],
) -> SourcePerson | None:
    """The user who uploaded ``file``; email and name only from the caches already loaded."""
    uid = file.get("user")
    if not uid:
        return None
    return SourcePerson(
        source_id=uid,
        email=user_id_to_email.get(uid),
        display_name=user_id_to_name.get(uid),
        # Bot ids start with "B"; app uploads may carry bot_id beside a user id.
        is_service_account=bool(file.get("bot_id")) or uid == SLACKBOT_USER_ID or uid.startswith("B"),
    )


def message_authors(
    messages: Iterable[dict[str, Any]], user_id_to_email: dict[str, str], user_id_to_name: dict[str, str],
) -> list[SourcePerson]:
    """The writers of ``messages``, once each in the order they first wrote; email and name only from the caches."""
    authors: dict[str, SourcePerson] = {}
    for msg in messages:
        uid = msg.get("user")
        if not uid or uid in authors:
            continue
        authors[uid] = SourcePerson(
            source_id=uid,
            email=user_id_to_email.get(uid),
            display_name=user_id_to_name.get(uid),
            # An app's message carries bot_id beside the app's own user id.
            is_service_account=bool(msg.get("bot_id")) or msg.get("subtype") == "bot_message"
            or uid == SLACKBOT_USER_ID or uid.startswith("B"),
        )
    return list(authors.values())
