"""Who commented on a Linear issue, read from the comments its text shows.

The issue's text (``LinearConnector._parse_issue_to_blocks``) and its commenters take the same list,
``comments_the_text_shows``, and the text heads each comment with ``shown_name``. Linear has no comment visible to only
some of an issue's readers: every comment on an issue is seen by everyone who can open the issue.

A comment's ``user`` is null when an app wrote it (``botActor`` set), when it came from an integration's external user,
or when the author's account was deleted (https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql,
``type Comment``, read 2027-01-01). An app is nobody. Any other comment with no user is counted and never linked: it may be
a person of this org, so the issue's count says a commenter exists that no edge names.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models.entities import Commenter

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

# What the text prints for a comment's author it cannot name.
UNNAMED = "Unknown"


def comments_the_text_shows(comments: Iterable[Any]) -> list[dict[str, Any]]:
    """The comments of ``comments`` the issue's text shows: those with a body. The text builder and the commenters
    take this list and nothing else."""
    return [c for c in comments if isinstance(c, dict) and (c.get("body") or "")]


def shown_name(user: Mapping[str, Any] | None) -> str:
    """The author's name as the text prints it."""
    user = user or {}
    return user.get("displayName") or user.get("name") or UNNAMED


def linear_commenters(
    shown: Iterable[dict[str, Any]], parse_time: Callable[[str], int | None],
) -> tuple[list[Commenter], int]:
    """``(commenters, unlinked)`` of ``shown``, which must be ``comments_the_text_shows``'s answer.

    ``commenters`` holds each distinct user the text names, in the order of their first comment, with the time of their
    latest one. ``unlinked`` counts the comments with no user that no app wrote, and the distinct users the text shows
    as ``UNNAMED``."""
    order: list[str] = []
    people: dict[str, Commenter] = {}
    named: set[str] = set()
    unlinked = 0
    for comment in shown:
        user = comment.get("user")
        if not isinstance(user, dict):
            if not comment.get("botActor"):
                unlinked += 1
            continue
        key = str(user.get("id") or "") or str(user.get("email") or "").lower()
        if not key:
            unlinked += 1
            continue
        when = parse_time(comment.get("createdAt") or "") or None
        held = people.get(key)
        if held is None:
            order.append(key)
            people[key] = Commenter(source_id=user.get("id") or None, email=user.get("email") or None,
                                    display_name=user.get("displayName") or user.get("name") or None,
                                    last_commented_at=when)
        elif when is not None and (held.last_commented_at is None or when > held.last_commented_at):
            people[key] = held.model_copy(update={"last_commented_at": when})
        if shown_name(user) != UNNAMED:
            named.add(key)
    return [people[k] for k in order if k in named], unlinked + sum(1 for k in order if k not in named)


__all__ = ["UNNAMED", "comments_the_text_shows", "linear_commenters", "shown_name"]
