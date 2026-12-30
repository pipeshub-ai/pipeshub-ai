"""Who commented on a Jira issue or a Confluence page, read from the comments its text shows.

The text builder and this module take the same list: each connector has one function that returns the comments its
text shows (Jira ``JiraConnector._comments_the_text_shows``, Confluence ``_comments_the_text_shows``), and nothing here
reads a comment payload any other way. A person is linked only when the text names them; one it shows as "Unknown" is
counted, never linked, so the record's count says a commenter exists that no edge names.
"""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from app.connectors.sources.atlassian.core.people import atlassian_person
from app.models.entities import Commenter, SourcePerson

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

# What the comment headers print when the author's name could not be read (Jira's ``author.displayName`` missing,
# Confluence's user lookup failed).
UNNAMED = "Unknown"


def commenters_named(
    comments: Iterable[dict[str, Any]],
    *,
    author_of: Callable[[dict[str, Any]], SourcePerson | None],
    name_shown: Callable[[dict[str, Any], SourcePerson], str | None],
    time_of: Callable[[dict[str, Any]], int | None],
) -> tuple[list[Commenter], int]:
    """``(commenters, unlinked)`` of ``comments``, which must be the comments the record's text shows.

    ``commenters`` holds each distinct person the text names, in the order of their first comment, with the time of
    their latest one. ``unlinked`` counts the distinct people the text shows without their name. Apps and accounts
    with no id are neither: the text names no person for them.
    """
    order: list[tuple[str, str]] = []
    people: dict[tuple[str, str], Commenter] = {}
    named: set[tuple[str, str]] = set()
    for comment in comments:
        person = author_of(comment)
        if person is None or not person.identifiable:
            continue
        key = ("id", person.source_id) if person.source_id else ("email", str(person.email).lower())
        shown = name_shown(comment, person)
        when = time_of(comment)
        held = people.get(key)
        if held is None:
            order.append(key)
            people[key] = Commenter(**person.model_dump(), last_commented_at=when)
        elif when is not None and (held.last_commented_at is None or when > held.last_commented_at):
            people[key] = held.model_copy(update={"last_commented_at": when})
        if shown and shown != UNNAMED:
            named.add(key)
            if not people[key].display_name:
                people[key] = people[key].model_copy(update={"display_name": shown})
    return [people[k] for k in order if k in named], sum(1 for k in order if k not in named)


def jira_commenters(
    shown: Iterable[dict[str, Any]], parse_time: Callable[[str | None], int],
) -> tuple[list[Commenter], int]:
    """Commenters of a Jira issue from the comments its text shows. The text heads each comment with the author's
    ``displayName`` (``_build_comment_block_groups``)."""
    return commenters_named(
        shown,
        author_of=lambda c: atlassian_person(c.get("author")),
        name_shown=lambda c, _p: (c.get("author") or {}).get("displayName") if isinstance(c.get("author"), dict) else None,
        time_of=lambda c: parse_time(c.get("created")) or None,
    )


def confluence_commenters(
    shown: Iterable[dict[str, Any]], names: dict[str, str], parse_time: Callable[[str | None], int | None],
    *, apps: Collection[str] = (),
) -> tuple[list[Commenter], int]:
    """Commenters of a Confluence page or blog post from the comments its text shows. The text names the current
    version's author (``version.authorId``) through ``names``, the same lookup its headers print; ``apps`` holds the
    authors that lookup named app accounts, which are nobody, as in Jira."""

    def author_of(comment: dict[str, Any]) -> SourcePerson | None:
        account_id = (comment.get("version") or {}).get("authorId")
        if not isinstance(account_id, str) or not account_id:
            return None
        return SourcePerson(source_id=account_id, is_service_account=account_id in apps)

    return commenters_named(
        shown,
        author_of=author_of,
        name_shown=lambda _c, p: names.get(str(p.source_id)),
        time_of=lambda c: parse_time((c.get("version") or {}).get("createdAt") or c.get("createdAt")),
    )


def comment_set_digest(shown: Iterable[dict[str, Any]]) -> str:
    """A short digest of which comments the text shows (their ids), so a sync can tell the set changed when the
    issue's own ``updated`` did not move (a comment deleted or restricted)."""
    ids = sorted(str(c.get("id")) for c in shown if isinstance(c, dict))
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:16]
