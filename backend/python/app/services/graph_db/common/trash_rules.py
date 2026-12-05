"""Trash purge bookkeeping rules, once for every backend, on the generic primitives.

``reset_stuck_purges`` and ``backfill_trash_timestamps`` are the bodies of the ``IGraphDBProvider`` methods of the same
name: a page read with conditions, then ``update_nodes_if`` with the same conditions, so a record that changed in
between is left alone and the batch size is a real bound. ``live_held_records`` says which held parents of a walk page
have a live PARENT_CHILD record child.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, DeleteSource
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.graph_db.conditions import (
    EQ,
    GE,
    IS_NULL,
    IS_TRUE,
    NULL_OR_LE,
    ONE_OF,
    Cond,
    EdgeSpec,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
_LIVE_CHILD = EdgeSpec(CollectionNames.NODE_RELATIONS.value, "out", RECORDS, ("PARENT_CHILD",))


def _no_transaction(transaction: str | None) -> None:
    if transaction is not None:
        raise ValueError("this rule reads and writes in units of its own; it takes no caller transaction")


async def reset_stuck_purges(
    graph: IGraphDBProvider, org_id: str, max_attempts: int, failed_before: int, *, limit: int,
    transaction: str | None = None,
) -> int:
    """See ``IGraphDBProvider.reset_stuck_purges``."""
    _no_transaction(transaction)
    if limit <= 0:
        return 0
    stuck = [
        Cond("orgId", EQ, org_id), Cond("isDeleted", IS_TRUE), Cond("deletedAtTimestamp", GE, 0),
        Cond("purgeAttempts", GE, max_attempts), Cond("purgeLastFailedAt", NULL_OR_LE, failed_before),
    ]
    rows = await graph.get_documents_paginated(
        RECORDS, limit=limit, filters={"orgId": org_id}, conditions=stuck, return_fields=["_key"], raise_on_error=True,
    )
    if not rows:
        return 0
    return len(await graph.update_nodes_if(RECORDS, {str(r["_key"]): {"purgeAttempts": 0} for r in rows}, stuck))


async def backfill_trash_timestamps(
    graph: IGraphDBProvider, org_id: str, *, record_type: str, reasons: list[str], limit: int,
    transaction: str | None = None,
) -> int:
    """See ``IGraphDBProvider.backfill_trash_timestamps``."""
    _no_transaction(transaction)
    if limit <= 0 or not reasons:
        return 0
    undated = [
        Cond("orgId", EQ, org_id), Cond("isDeleted", IS_TRUE), Cond("deletedAtTimestamp", IS_NULL),
        Cond("recordType", EQ, record_type), Cond("reason", ONE_OF, list(reasons)),
    ]
    rows = await graph.get_documents_paginated(
        RECORDS, limit=limit, filters={"orgId": org_id, "recordType": record_type}, conditions=undated,
        return_fields=["_key", "updatedAtTimestamp"], raise_on_error=True,
    )
    if not rows:
        return 0
    now = get_epoch_timestamp_in_ms()

    def stamp(updated: object) -> object:
        return updated if isinstance(updated, (int, float)) and not isinstance(updated, bool) else now

    updates = {
        str(r["_key"]): {"deletedAtTimestamp": stamp(r.get("updatedAtTimestamp")), "deleteSource": DeleteSource.SYSTEM.value}
        for r in rows
    }
    return len(await graph.update_nodes_if(RECORDS, updates, undated))


async def live_held_records(graph: IGraphDBProvider, held_ids: list[str]) -> list[str]:
    """Those of ``held_ids`` (trashed records a walk page found held) with a live PARENT_CHILD child that is a record;
    a child of another collection or a dangling edge holds nothing live."""
    if not held_ids:
        return []
    children = await graph.edge_neighbors(RECORDS, held_ids, match=_LIVE_CHILD)
    child_keys = {c.partition("/")[2] for found in children.values() for c in found}
    if not child_keys:
        return []
    rows = await graph.get_nodes_by_field_in(
        RECORDS, "_key", sorted(child_keys), return_fields=["_key", "isDeleted"], raise_on_error=True,
    )
    live = {str(r["_key"]) for r in rows or [] if is_live_record(r)}
    return [k for k in held_ids if any(c.partition("/")[2] in live for c in children.get(k, ()))]
