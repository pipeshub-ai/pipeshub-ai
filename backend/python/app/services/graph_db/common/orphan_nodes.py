"""The orphan sweep (``IGraphDBProvider.delete_orphan_nodes``), once for every backend, on the generic primitives.

A page of the org's nodes of one collection is read with the fields below; ``keys_with_edges`` says which have an edge
that keeps them (``_KEEPING_EDGES``); ``pick_orphans`` decides; ``delete_nodes_if`` (for taxonomy through
``delete_unlinked_taxonomy``) deletes, checking the edges, the node and its age again in the statement that deletes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.conditions import (
    EQ,
    IS_NULL,
    IS_TRUE,
    NOT_FALSE,
    NOT_TRUE,
    NULL_OR_LE,
    Cond,
    EdgeSpec,
)
from app.services.graph_db.taxonomy import (
    MERGED_INTO_FIELD,
    TAXONOMY_COLLECTIONS,
    TAXONOMY_EDGE_COLLECTIONS,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PEOPLE = CollectionNames.PEOPLE.value
ORGS = CollectionNames.ORGS.value
USERS = CollectionNames.USERS.value
RECORDS = CollectionNames.RECORDS.value

#: A user's BELONGS_TO its org: the one edge that does not keep a stub user.
_TO_ORG = EdgeSpec(CollectionNames.BELONGS_TO.value, "out", ORGS)

#: The order the sweep walks an org's collections in.
ORPHAN_SWEEP_COLLECTIONS: tuple[str, ...] = (*sorted(TAXONOMY_COLLECTIONS), PEOPLE, ORGS, USERS)

#: Node fields a provider returns for each row (plus ``id`` and ``blocking``).
ORPHAN_FIELDS: tuple[str, ...] = (
    "createdAtTimestamp", "updatedAtTimestamp", "isActive", "connectorStub", "kind", "isDeleted", "deletedAt",
    "mergedInto", "pushAddress",
)


def check_orphan_collection(collection: str) -> None:
    if collection not in ORPHAN_SWEEP_COLLECTIONS:
        raise ValueError(f"{collection!r} is not swept for orphans")


def empty_page() -> dict[str, Any]:
    return {"examined": 0, "deleted": [], "legacy_candidates": 0, "next_key": None}


def _last_written(row: Mapping[str, Any]) -> float | None:
    for field in ("updatedAtTimestamp", "createdAtTimestamp"):
        value = row.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def pick_orphans(
    collection: str, rows: Iterable[Mapping[str, Any]], older_than_ms: int, *, include_legacy_stub_users: bool,
) -> tuple[list[str], int]:
    """``(ids to delete, legacy stub users only counted)`` among the rows of one page.

    ``blocking`` is the number of edges that keep the node: record links for a taxonomy node, edges other than
    BELONGS_TO an org for a user, any edge otherwise. A taxonomy row also says whether a merge points at it
    (``isMergeWinner``).
    """
    orphans: list[str] = []
    legacy = 0
    for row in rows:
        written = _last_written(row)
        if written is None or written >= older_than_ms or (row.get("blocking") or 0) > 0:
            continue
        if collection == PEOPLE and row.get("pushAddress"):     # a pen of a custom source (``push_rows.py``)
            continue
        if collection in TAXONOMY_COLLECTIONS and (row.get("mergedInto") or row.get("isMergeWinner")):
            continue
        if collection == USERS:
            if row.get("isActive") is not False or row.get("isDeleted") is True or row.get("deletedAt"):
                continue
            if row.get("connectorStub") is not True:
                # Written before stubs were marked; a person's account carries kind or a false mark.
                if row.get("connectorStub") is not None or row.get("kind"):
                    continue
                if not include_legacy_stub_users:
                    legacy += 1
                    continue
        orphans.append(str(row["id"]))
    return orphans, legacy


def _keeping_edges(collection: str) -> tuple[list[EdgeSpec], list[EdgeSpec]]:
    """``(match, ignore)``: the edges that keep a node of ``collection``. A record link for a taxonomy node, any edge
    but BELONGS_TO an org for a user, any edge otherwise."""
    if collection in TAXONOMY_COLLECTIONS:
        return [_record_link(collection)], []
    return [EdgeSpec()], [_TO_ORG] if collection == USERS else []


def _owned(org_id: str, collection: str) -> tuple[dict[str, Any], list[Cond]]:
    """The org's nodes of ``collection``, as page filters and as the conditions the delete checks again: for ``orgs``
    its external organisations, otherwise the nodes that carry its id."""
    if collection == ORGS:
        return {"isExternal": True, "parentOrgId": org_id}, [Cond("isExternal", IS_TRUE), Cond("parentOrgId", EQ, org_id)]
    return {"orgId": org_id}, [Cond("orgId", EQ, org_id)]


def _record_link(collection: str) -> EdgeSpec:
    """The edge that keeps a taxonomy node: a record's link to it. A link edge whose record is gone still counts (the
    record delete removes its links, so such an edge is a fault to repair, not a reason to delete)."""
    return EdgeSpec(TAXONOMY_EDGE_COLLECTIONS[collection], "in", RECORDS)


async def _merge_winners(graph: IGraphDBProvider, org_id: str, collection: str, keys: list[str]) -> set[str]:
    losers = await graph.get_nodes_by_field_in(collection, MERGED_INTO_FIELD, keys, return_fields=[MERGED_INTO_FIELD, "orgId"],
                                               raise_on_error=True)
    return {str(r[MERGED_INTO_FIELD]) for r in losers if r.get("orgId") == org_id and r.get(MERGED_INTO_FIELD)}


async def delete_unlinked_taxonomy(
    graph: IGraphDBProvider, org_id: str, targets: Mapping[str, list[str]], *, conditions: Sequence[Cond] = (),
    batch_size: int = 1000,
) -> int:
    """The body of ``IGraphDBProvider.delete_unlinked_taxonomy_nodes``: of the given taxonomy nodes of ``org_id``, delete
    those no record links, that are no merge loser (``mergedInto`` set) and that no loser of the org points at, with every
    edge around them (their hierarchy edges included); ``conditions`` are checked as well. The record link, the org and
    ``mergedInto`` are checked again in the statement that deletes (``delete_nodes_if``).

    The merge winners are read just before the delete, not in it: a merge that points a loser at a node in that gap
    leaves the loser redirecting to a deleted node, and the resolver then treats the loser's name as new.
    """
    if not org_id:
        return 0
    deleted = 0
    for collection, keys in targets.items():
        if collection not in TAXONOMY_COLLECTIONS:
            raise ValueError(f"{collection!r} is not a taxonomy collection")
        for i in range(0, len(keys), batch_size):
            batch = list(dict.fromkeys(keys[i:i + batch_size]))
            winners = await _merge_winners(graph, org_id, collection, batch)
            candidates = [k for k in batch if k not in winners]
            if not candidates:
                continue
            deleted += len(await graph.delete_nodes_if(
                collection, candidates,
                conditions=[Cond("orgId", EQ, org_id), Cond(MERGED_INTO_FIELD, IS_NULL), *conditions],
                unless_edges=[_record_link(collection)],
            ))
    return deleted


async def sweep_orphan_page(
    graph: IGraphDBProvider, org_id: str, collection: str, *, older_than_ms: int, after_key: str | None, limit: int,
    dry_run: bool, include_legacy_stub_users: bool = False,
) -> dict[str, Any]:
    """The body of ``IGraphDBProvider.delete_orphan_nodes``: one page, see there."""
    check_orphan_collection(collection)
    filters, owned = _owned(org_id, collection)
    # The first page is read from the empty key: with a key to start after, the (orgId, id) index gives the page in order. Without one Neo4j
    # read and sorted every node of the organisation.
    rows = await graph.get_documents_paginated(
        collection, limit=limit, filters=filters, sort_field="_key", after_key=after_key or "",
        return_fields=["_key", *ORPHAN_FIELDS], raise_on_error=True,
    )
    page = empty_page()
    if not rows:
        return page
    keys = [str(r["_key"]) for r in rows]
    page["examined"] = len(rows)
    page["next_key"] = keys[-1] if len(rows) >= limit else None
    match, ignore = _keeping_edges(collection)
    kept = await graph.keys_with_edges(collection, keys, match=match, ignore=ignore)
    winners: set[str] = set()
    if collection in TAXONOMY_COLLECTIONS:
        winners = await _merge_winners(graph, org_id, collection, keys)
    ids, page["legacy_candidates"] = pick_orphans(
        collection,
        [{**r, "id": key, "blocking": int(key in kept), "isMergeWinner": key in winners} for key, r in zip(keys, rows)],
        older_than_ms, include_legacy_stub_users=include_legacy_stub_users,
    )
    if dry_run or not ids:
        page["deleted"] = ids
        return page
    # Still old: a sync that wrote the node again since the page was read writes its keeping edge next.
    still_old = Cond("updatedAtTimestamp", NULL_OR_LE, older_than_ms - 1)
    if collection in TAXONOMY_COLLECTIONS:
        await delete_unlinked_taxonomy(graph, org_id, {collection: ids}, conditions=[still_old])
        left = await graph.get_existing_keys(collection, ids)
        page["deleted"] = [i for i in ids if i not in left]
        return page
    owned = [*owned, still_old]
    if collection == USERS:
        # Still a stub: not activated, deleted or claimed by a person meanwhile.
        owned = [*owned, Cond("isActive", NOT_TRUE), Cond("connectorStub", NOT_FALSE), Cond("isDeleted", NOT_TRUE),
                 Cond("deletedAt", IS_NULL)]
    page["deleted"] = await graph.delete_nodes_if(collection, ids, conditions=owned, unless_edges=match, ignore_edges=ignore)
    return page
