"""What was said on an issue or project when its text was read, kept as a stamp in the record's revision.

Comments and project updates are part of the indexed text, but Linear moves no ``updatedAt`` of the issue or project
for them. One written or edited has an ``updatedAt`` of its own. One deleted is in no listing any more, with
``includeArchived`` or without: only a comparison finds it, so the revision says which ones the text was made from.

    <updatedAt>:c=<stamp>            the text was made from these.
    <updatedAt>:c=<stamp>~<listed>   the same, and the listing named others when they were last compared: the issue itself
                                     may name comments that the listing leaves out.
    <updatedAt>:c~<listed>           Linear listed these when it was last asked, and the text may be of others: it was
                                     indexed before stamps were kept. A deletion from here on shows; a full sync takes
                                     the record for changed and indexes it again.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

_PART = re.compile(r":c(?:=([0-9a-f]{16})(?:~([0-9a-f]{16}))?|~([0-9a-f]{16}))")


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


def _stamps(revision: str | None) -> tuple[str | None, str | None]:
    """The stamp of what the text was made from, and that of the listing it was last compared with."""
    found = _PART.search(revision or "")
    return (found[1], found[2] or found[3]) if found else (None, None)


def stamp_of(revision: str | None) -> str | None:
    """The stamp a stored revision goes by: its text's, or the listing's where that is not known. None for one written
    before stamps were kept."""
    own, listed = _stamps(revision)
    return own or listed


def listed_of(revision: str | None) -> str | None:
    """The stamp of the listing a stored revision was last compared with, when that named other comments."""
    return _stamps(revision)[1]


def as_listed(revision: str, listed: str) -> str:
    """``revision`` with the stamp of Linear's listing beside its own."""
    own = _stamps(revision)[0]
    updated_at, colon, rest = _PART.sub("", revision).partition(":")
    return f"{updated_at}:c{f'={own}' if own else ''}~{listed}{colon}{rest}"


def kept(stored: str | None, read: str | None) -> str | None:
    """The revision of an item that was read again: the stored one while the item says the same, for that also carries
    the listing it was compared with."""
    own, listed = _stamps(stored) if isinstance(stored, str) else (None, None)
    return stored if own and listed and stored.replace(f"~{listed}", "", 1) == read else read


__all__ = ["as_listed", "entry", "kept", "listed_of", "said_on", "stamp", "stamp_of", "with_stamp"]
