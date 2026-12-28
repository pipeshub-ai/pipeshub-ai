"""Keep a SOQL query to the fields the connected user can read.

Salesforce fails a whole query that names one field the user cannot see (INVALID_FIELD): a
field that field-level security hides, or one the org's edition or settings leave out. The
describe call lists exactly the fields this user can read on an object, so the connector asks
it once per object and sync, and leaves the rest out of its queries. A record then lacks that
value instead of the whole object type going unsynced.

Only a field that describes the record may be left out (``DROPPABLE``). A field that places
the record (its account, its parent, its owner) or links it to people decides which group
and readers the record gets: without it a task would look unlinked and land in an org-wide
group. When the user cannot read such a field the query stays as written, Salesforce
refuses it, and the sync reports that object type as unread.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

# REST answers 414 past 16,384 bytes of URI, and 431 past 16,384 bytes of URI and headers together (REST API
# Developer Guide, "Status Codes and Error Responses"), and a query travels in the URI. The rest of the request line
# and the headers (a bearer token among them) take the difference.
MAX_QUERY_BYTES = 14_000
# What the custom fields added to one record query may take, so the query and its WHERE clause (a backfill's id list
# included) still fit in MAX_QUERY_BYTES.
MAX_ADDED_FIELD_BYTES = 6_000

# Per object, the selected fields that only describe a record (lower case). Every other field is
# needed to place the record or to link it, so a query is never sent without it.
DROPPABLE: dict[str, frozenset[str]] = {
    "Account": frozenset({
        "website", "industry", "ownership", "phone", "dunsnumber", "owner.name", "type", "rating",
    }),
    "Contact": frozenset({
        "phone", "account.name", "title", "department", "description", "leadsource",
    }),
    "Lead": frozenset({
        "phone", "company", "title", "status", "rating", "industry", "leadsource", "annualrevenue",
        "converteddate",
    }),
    "Product2": frozenset({"productcode", "family", "stockkeepingunit", "description"}),
    "Opportunity": frozenset({
        "account.name", "stagename", "amount", "expectedrevenue", "closedate", "probability", "type",
        "description", "owner.name", "iswon", "isclosed",
    }),
    "Case": frozenset({
        "subject", "status", "priority", "type", "owner.email", "owner.name", "contact.email",
        "contact.name", "createdby.email", "createdby.name", "isclosed", "description",
    }),
    "Task": frozenset({
        "subject", "status", "priority", "activitydate", "description", "what.name", "tasksubtype",
        "owner.name", "owner.email", "createdby.name", "createdby.email",
    }),
}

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


def selected_fields(soql: str) -> list[str]:
    """The items of the outer SELECT of ``soql`` (a subquery is one item), or none if it has none."""
    cut = _top_level_from(soql)
    if not soql.upper().startswith(_SELECT) or cut < 0:
        return []
    return _split_top_level(soql[len(_SELECT):cut])


def readable_select(
    soql: str, describe: dict[str, Any], droppable: frozenset[str],
) -> tuple[str, list[str], list[str]]:
    """``soql`` without the selected fields ``describe`` does not list, the fields left out, and
    the unreadable fields that could not be left out (``droppable`` does not name them: the query
    is then returned as written).

    A plain field is kept when the object lists it. A path through a relationship (``Owner.Email``)
    is kept when the object lists that relationship, or its id field (``OwnerId``); the far
    object's own field is not checked. A subquery, and a query this cannot read, are kept as
    written: the query then fails as before, and the sync reports it.
    """
    fields = describe.get("fields")
    if not isinstance(fields, list) or not soql.upper().startswith(_SELECT):
        return soql, [], []
    names = {str(f.get("name")).lower() for f in fields if isinstance(f, dict) and f.get("name")}
    relationships = {
        str(f.get("relationshipName")).lower()
        for f in fields if isinstance(f, dict) and f.get("relationshipName")
    }
    if not names:
        return soql, [], []
    cut = _top_level_from(soql)
    if cut < 0:
        return soql, [], []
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
    needed = [item for item in dropped if item.lower() not in droppable]
    if needed:
        return soql, [], needed
    if not dropped or not kept:
        # Nothing to leave out, or nothing left to select: the query stays as it was.
        return soql, [], []
    return f"{_SELECT}{', '.join(kept)}{soql[cut:]}", dropped, []


def with_fields(soql: str, fields: list[str]) -> str:
    """``soql`` with ``fields`` added to its outer SELECT, skipping any it already selects; a query this cannot
    read is returned as written."""
    cut = _top_level_from(soql)
    if not fields or not soql.upper().startswith(_SELECT) or cut < 0:
        return soql
    have = {item.lower() for item in _split_top_level(soql[len(_SELECT):cut])}
    extra = [f for f in dict.fromkeys(fields) if f.lower() not in have]
    if not extra:
        return soql
    return f"{soql[:cut]}, {', '.join(extra)}{soql[cut:]}"


def query_bytes(soql: str) -> int:
    """``soql``'s length once percent-encoded into the URI (an upper bound: a space may travel as one byte)."""
    return len(quote(soql, safe=""))


def fields_within(fields: list[str], budget: int = MAX_ADDED_FIELD_BYTES) -> list[str]:
    """The leading ``fields`` whose addition to a SELECT (``, name`` each) takes at most ``budget`` encoded bytes."""
    out: list[str] = []
    used = 0
    for name in fields:
        used += query_bytes(f", {name}")
        if used > budget:
            break
        out.append(name)
    return out


def id_batches(base_bytes: int, ids: list[str], most: int) -> list[list[str]]:
    """``ids`` in batches of at most ``most``, each small enough that its quoted IN list, added to a query of
    ``base_bytes`` encoded bytes, keeps the query within MAX_QUERY_BYTES. A batch holds one id at least."""
    room = MAX_QUERY_BYTES - base_bytes
    batches: list[list[str]] = []
    batch: list[str] = []
    used = 0
    for value in ids:
        cost = query_bytes(f"'{value}',")
        if batch and (len(batch) >= most or used + cost > room):
            batches.append(batch)
            batch, used = [], 0
        batch.append(value)
        used += cost
    if batch:
        batches.append(batch)
    return batches
