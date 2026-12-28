"""What was said on an issue or project when its text was read, kept as a stamp in the record's revision.

Comments and project updates are part of the indexed text, but Linear moves no ``updatedAt`` of the issue or project
for them. One written or edited has an ``updatedAt`` of its own. One deleted is in no listing any more, with
``includeArchived`` or without: only a comparison finds it, so the revision says which ones the text was made from.

    <updatedAt>:c=<stamp>   the text was made from these.
    <updatedAt>:c~<stamp>   Linear listed these when it was last asked, and the text may be of others: it was indexed
                            before stamps were kept, or the issue names other comments than the listing. A deletion from
                            here on shows; a full sync takes the record for changed and indexes it again.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

_PART = re.compile(r":c[=~]([0-9a-f]{16})")


def entry(node: Mapping[str, Any]) -> str:
    return f"{node.get('id')}@{node.get('updatedAt')}"


def stamp(entries: Iterable[str]) -> str:
    return hashlib.sha256("|".join(sorted(entries)).encode()).hexdigest()[:16]


def said_on(item: Mapping[str, Any]) -> set[str] | None:
    """The comments of an issue; the comments and updates of a project, and the comments on those. None when one of
    these lists was not asked for, or not read to its end."""
    lists = [item.get("comments")]
    if "projectUpdates" in item:
        updates = item["projectUpdates"]
        lists += [updates, *(u.get("comments") for u in (updates or {}).get("nodes") or [] if u)]
    said: set[str] = set()
    for connection in lists:
        if not isinstance(connection, dict) or (connection.get("pageInfo") or {}).get("hasNextPage"):
            return None
        said.update(entry(node) for node in connection.get("nodes") or [] if node)
    return said


def with_stamp(revision: str | None, item: Mapping[str, Any]) -> str | None:
    """``revision`` (an ``updatedAt``) with what is said on ``item``; as it is when that is not fully known."""
    said = said_on(item)
    return f"{revision}:c={stamp(said)}" if revision and said is not None else revision


def stamp_of(revision: str | None) -> str | None:
    """The stamp a stored revision carries; None for one written before stamps were kept."""
    found = _PART.search(revision or "")
    return found.group(1) if found else None


def as_listed(revision: str, listed: str) -> str:
    """``revision`` with the stamp of Linear's listing in place of its own."""
    updated_at, colon, rest = _PART.sub("", revision).partition(":")
    return f"{updated_at}:c~{listed}{colon}{rest}"


__all__ = ["as_listed", "entry", "said_on", "stamp", "stamp_of", "with_stamp"]
