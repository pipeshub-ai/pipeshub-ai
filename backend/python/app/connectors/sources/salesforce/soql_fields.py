"""Keep a SOQL query to the fields the connected user can read.

Salesforce fails a whole query that names one field the user cannot see (INVALID_FIELD): a
field that field-level security hides, or one the org's edition or settings leave out. The
describe call lists exactly the fields this user can read on an object, so the connector asks
it once per object and sync, and leaves the rest out of its queries. A record then lacks that
value instead of the whole object type going unsynced.
"""

from __future__ import annotations

from typing import Any

_SELECT = "SELECT "
_FROM = " FROM "


def _split_top_level(text: str) -> list[str]:
    """``text`` cut at its commas outside parentheses (a subquery keeps its own)."""
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return parts


def _top_level_from(soql: str) -> int:
    """Where the outer query's `` FROM `` starts, or -1."""
    depth = 0
    upper = soql.upper()
    for i, ch in enumerate(soql):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and upper.startswith(_FROM, i):
            return i
    return -1


def readable_select(soql: str, describe: dict[str, Any]) -> tuple[str, list[str]]:
    """``soql`` without the selected fields ``describe`` does not list, and those fields.

    A plain field is kept when the object lists it. A path through a relationship (``Owner.Email``)
    is kept when the object lists that relationship, or its id field (``OwnerId``); the far
    object's own field is not checked. A subquery, and a query this cannot read, are kept as
    written: the query then fails as before, and the sync reports it.
    """
    fields = describe.get("fields")
    if not isinstance(fields, list) or not soql.upper().startswith(_SELECT):
        return soql, []
    names = {str(f.get("name")).lower() for f in fields if isinstance(f, dict) and f.get("name")}
    relationships = {
        str(f.get("relationshipName")).lower()
        for f in fields if isinstance(f, dict) and f.get("relationshipName")
    }
    if not names:
        return soql, []
    cut = _top_level_from(soql)
    if cut < 0:
        return soql, []
    selected = _split_top_level(soql[len(_SELECT):cut])
    kept: list[str] = []
    dropped: list[str] = []
    for item in selected:
        if item.startswith("(") or "(" in item:
            kept.append(item)  # a subquery or an aggregate
            continue
        head, dot, _ = item.partition(".")
        lowered = head.lower()
        readable = (
            lowered in relationships or f"{lowered}id" in names
            if dot else lowered in names
        )
        (kept if readable else dropped).append(item)
    if not dropped or not kept:
        # Nothing to leave out, or nothing left to select: the query stays as it was.
        return soql, []
    return f"{_SELECT}{', '.join(kept)}{soql[cut:]}", dropped
