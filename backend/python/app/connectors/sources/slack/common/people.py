"""Slack users as SourcePerson values for authorship links."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.sources.slack.common.writers import SLACKBOT_USER_ID, app_posted
from app.models.entities import SourcePerson

if TYPE_CHECKING:
    from collections.abc import Iterable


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
    """The writers of ``messages``, once each in the order they first wrote; email and name only from the caches.

    A writer is a service account only when every message of theirs here was posted by an app: a member whose one
    message came through an app and whose other was typed is a person, and is never dropped."""
    app_only: dict[str, bool] = {}
    for msg in messages:
        uid = msg.get("user")
        if uid:
            app_only[uid] = app_only.get(uid, True) and app_posted(msg)
    return [
        SourcePerson(
            source_id=uid,
            email=user_id_to_email.get(uid),
            display_name=user_id_to_name.get(uid),
            is_service_account=app_only_flag,
        )
        for uid, app_only_flag in app_only.items()
    ]
