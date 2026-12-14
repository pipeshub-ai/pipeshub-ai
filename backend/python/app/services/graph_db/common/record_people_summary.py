"""The Author and Last modified by of many records, read in one query per store and picked here.

Each store returns every ``entityRelations`` edge of the asked types from the records to a ``users`` or ``person``
node of the org, as a row; :func:`pick_people_summary` makes the choice the same on every store.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, EntityRelations

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# The records one ``get_records_people_summary`` call may read: a search page, or one batch of the chat access check.
RECORDS_PEOPLE_SUMMARY_MAX_IDS = 500
PEOPLE_SUMMARY_NODE_COLLECTIONS = (CollectionNames.USERS.value, CollectionNames.PEOPLE.value)
_EDGE_TYPES = frozenset(r.value for r in EntityRelations)


def check_people_summary_args(
    record_ids: Sequence[str], org_id: str, author_edges: Sequence[str], modifier_edges: Sequence[str],
) -> tuple[list[str], list[str]]:
    """The distinct non-empty record ids and the edge types to read. An empty org, an unknown edge type or more ids
    than the cap is the caller's error, raised before any query."""
    if not org_id:
        raise ValueError("org_id is required")
    edges = list(dict.fromkeys([*author_edges, *modifier_edges]))
    if any(e not in _EDGE_TYPES for e in edges):
        raise ValueError("unknown edge type")
    ids = list(dict.fromkeys(str(i) for i in record_ids if i))
    if len(ids) > RECORDS_PEOPLE_SUMMARY_MAX_IDS:
        raise ValueError(f"at most {RECORDS_PEOPLE_SUMMARY_MAX_IDS} record ids per call")
    return ids, edges


def display_name(full_name: object, first_name: object = None, last_name: object = None) -> str | None:
    """The node's own name: ``fullName``, else first and last name. Never the email."""
    if isinstance(full_name, str) and full_name.strip():
        return full_name.strip()
    parts = [p.strip() for p in (first_name, last_name) if isinstance(p, str) and p.strip()]
    return " ".join(parts) or None


def _timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def pick_people_summary(
    rows: Iterable[dict[str, Any]], author_edges: Sequence[str], modifier_edges: Sequence[str],
    *, name_from_email: bool = False,
) -> dict[str, dict[str, dict[str, Any] | None]]:
    """``{record_id: {"author": person | None, "lastModifiedBy": person | None}}``, a person being
    ``{"id", "collection", "name"}``. Rows are ``{"recordId", "edgeType", "id", "collection", "fullName", "firstName",
    "lastName", "email", "sourceTimestamp"}``.

    A node with no name is left out, unless ``name_from_email`` is set: then a ``users`` node (an org member) with an
    email is named by that email, as the people lookup names a member. A ``person`` node (an outsider) is never named
    by its email. Of a role's people the earliest edge ``sourceTimestamp`` wins (an edge without
    one comes after every dated one), then the node id, then its collection: the answer does not depend on row order.
    A record none of whose people has a name is absent.
    """
    roles = (("author", frozenset(author_edges)), ("lastModifiedBy", frozenset(modifier_edges)))
    best: dict[tuple[str, str], tuple[tuple, dict[str, Any]]] = {}
    for row in rows:
        rid, node_id, coll = row.get("recordId"), row.get("id"), row.get("collection")
        if not rid or not node_id or coll not in PEOPLE_SUMMARY_NODE_COLLECTIONS:
            continue
        name = display_name(row.get("fullName"), row.get("firstName"), row.get("lastName"))
        if name is None and name_from_email and coll == CollectionNames.USERS.value:
            email = row.get("email")
            name = email.strip() if isinstance(email, str) and email.strip() else None
        if name is None:
            continue
        ts = _timestamp(row.get("sourceTimestamp"))
        key = (ts is None, ts or 0.0, str(node_id), str(coll))
        for role, edges in roles:
            if row.get("edgeType") not in edges:
                continue
            current = best.get((str(rid), role))
            if current is None or key < current[0]:
                best[(str(rid), role)] = (key, {"id": str(node_id), "collection": str(coll), "name": name})
    out: dict[str, dict[str, dict[str, Any] | None]] = {}
    for (rid, role), (_key, person) in best.items():
        out.setdefault(rid, {"author": None, "lastModifiedBy": None})[role] = person
    return out
