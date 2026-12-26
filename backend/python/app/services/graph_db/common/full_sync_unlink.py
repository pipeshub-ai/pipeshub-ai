"""Which nodes lose their links after a full sync ran to the end, and which of its records a full sync may delete.

Shared by the graph providers: the reads go through the generic primitives, and this decides what to unlink, what a
full sync keeps, and which records nobody can read any more.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, OriginTypes
from app.core.org_context import MissingOrgContext, SystemContextNotAllowed
from app.services.graph_db.common.containment import CONTAINMENT_RELATIONS
from app.services.graph_db.conditions import EdgeSpec
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

#: The edge collections a full sync rewrites, and so the ones it may remove from
#: a node it did not see. The same list the old pre-sync delete used.
FULL_SYNC_EDGE_COLLECTIONS: tuple[str, ...] = (
    CollectionNames.BELONGS_TO.value,
    CollectionNames.NODE_RELATIONS.value,
    CollectionNames.PERMISSION.value,
    CollectionNames.INHERIT_PERMISSIONS.value,
    CollectionNames.USER_APP_RELATION.value,
    CollectionNames.ENTITY_RELATIONS.value,
    CollectionNames.ANYONE.value,
)

#: The connector's nodes that a full sync tracks. The connector's own app node is
#: left out: its incoming edges are the connector's sharing and its user list,
#: written at creation and by sharing as well as by syncs, and none of them lets
#: anyone read a record by itself.
TRACKED_COLLECTIONS: tuple[str, ...] = (
    CollectionNames.RECORDS.value,
    CollectionNames.RECORD_GROUPS.value,
    CollectionNames.GROUPS.value,
    CollectionNames.ROLES.value,
)

_COLLECTED_KEYS = {
    CollectionNames.RECORDS.value: "record_keys",
    CollectionNames.RECORD_GROUPS.value: "record_group_keys",
    CollectionNames.GROUPS.value: "group_keys",
    CollectionNames.ROLES.value: "role_keys",
}


def unseen_node_keys(
    collected: Mapping[str, Any], seen: Mapping[str, Collection[str]]
) -> dict[str, list[str]]:
    """The connector's node keys, per collection, that the sync did not write."""
    unseen: dict[str, list[str]] = {}
    for collection in TRACKED_COLLECTIONS:
        seen_ids = seen.get(collection) or ()
        unseen[collection] = [
            key for key in (collected.get(_COLLECTED_KEYS[collection]) or []) if key not in seen_ids
        ]
    return unseen


def split_unseen_by_window(
    unseen: Mapping[str, list[str]],
    record_fields: Mapping[str, Mapping[str, Any]],
    group_fields: Mapping[str, Mapping[str, Any]],
    window_start_ms: int | None,
    windowed_group_types: Collection[str],
) -> tuple[list[str], list[str]]:
    """Split the unseen nodes into those to unlink and those outside the window.

    Returns ``(unlink, outside_window)`` as ``collection/key`` node ids.

    Without a window every unseen node is unlinked: a sync that reads the whole
    source and did not see a node means the node is gone or filtered out.

    With one, an unseen record created before the window start was simply not
    read, and keeps its links; so does an unseen group of a windowed type (a
    Slack thread) created before it, and every unseen record in such a group,
    since the group's records are read only when the group is. A node with no
    creation time is treated as inside the window, which unlinks it as before.

    ``record_fields`` maps an unseen record key to its ``sourceCreatedAtTimestamp``
    and ``recordGroupId``; ``group_fields`` maps an unseen group key to its
    ``sourceCreatedAtTimestamp`` and ``groupType``.
    """
    records = CollectionNames.RECORDS.value
    groups = CollectionNames.RECORD_GROUPS.value

    def before_window(fields: Mapping[str, Any] | None) -> bool:
        created = (fields or {}).get("sourceCreatedAtTimestamp")
        return (
            window_start_ms is not None
            and isinstance(created, (int, float))
            and not isinstance(created, bool)
            and created < window_start_ms
        )

    kept_groups: set[str] = set()
    if window_start_ms is not None:
        kept_groups = {
            key
            for key in unseen.get(groups, [])
            if (group_fields.get(key) or {}).get("groupType") in windowed_group_types
            and before_window(group_fields.get(key))
        }

    unlink: list[str] = []
    outside_window: list[str] = []
    for collection in TRACKED_COLLECTIONS:
        for key in unseen.get(collection, []):
            if collection == groups:
                kept = key in kept_groups
            elif collection == records:
                fields = record_fields.get(key)
                kept = before_window(fields) or (fields or {}).get("recordGroupId") in kept_groups
            else:
                kept = False
            (outside_window if kept else unlink).append(f"{collection}/{key}")
    return unlink, outside_window


#: Edges that make a record the parent of another (a folder of its files, a page of its attachments).
PARENT_RELATIONSHIP_TYPES: tuple[str, ...] = CONTAINMENT_RELATIONS

_READ_BATCH = 1000


@dataclass(frozen=True)
class FullSyncRemovalPlan:
    """What a complete full sync did not see, per collection, before anything is removed."""

    unlink: dict[str, list[str]]           # collection -> keys missed inside the window
    outside_window: dict[str, list[str]]   # collection -> keys outside it (not read, so not gone)
    live_records: int                      # the connector's records not in the trash


def _by_collection(node_ids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {collection: [] for collection in TRACKED_COLLECTIONS}
    for node_id in node_ids:
        collection, _, key = node_id.partition("/")
        out.setdefault(collection, []).append(key)
    return out


async def plan_unseen(
    collect: Callable[[], Awaitable[Mapping[str, Any]]],
    fields_by_key: Callable[[str, list[str], tuple[str, ...]], Awaitable[Mapping[str, Mapping[str, Any]]]],
    seen: Mapping[str, Collection[str]],
    window_start_ms: int | None,
    windowed_group_types: Collection[str],
    *,
    count_live: bool = False,
) -> tuple[list[str], list[str], int]:
    """``(unlink, outside_window, live_records)`` as ``collection/key`` ids, read through a provider's own
    entity collector and field reader. ``live_records`` is only counted with ``count_live`` and some record unseen
    (0 otherwise)."""
    records = CollectionNames.RECORDS.value
    collected = await collect()
    unseen = unseen_node_keys(collected, seen)
    record_fields: Mapping[str, Mapping[str, Any]] = {}
    group_fields: Mapping[str, Mapping[str, Any]] = {}
    if window_start_ms is not None:
        record_fields = await fields_by_key(records, unseen[records], ("sourceCreatedAtTimestamp", "recordGroupId"))
        group_fields = await fields_by_key(
            CollectionNames.RECORD_GROUPS.value, unseen[CollectionNames.RECORD_GROUPS.value],
            ("sourceCreatedAtTimestamp", "groupType"),
        )
    unlink, outside = split_unseen_by_window(unseen, record_fields, group_fields, window_start_ms, windowed_group_types)
    live = 0
    # Only a share of something needs the count: with no unseen record nothing is deleted by it.
    if count_live and unseen[records]:
        keys = list(collected.get("record_keys") or [])
        for i in range(0, len(keys), _READ_BATCH):
            fields = await fields_by_key(records, keys[i:i + _READ_BATCH], ("isDeleted",))
            live += sum(1 for key in keys[i:i + _READ_BATCH] if (fields.get(key) or {}).get("isDeleted") is not True)
    return unlink, outside, live


async def _fields_by_key(
    graph: IGraphDBProvider, collection: str, keys: list[str], fields: tuple[str, ...], transaction: str | None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(keys), _READ_BATCH):
        rows = await graph.get_nodes_by_field_in(
            collection, "_key", keys[i:i + _READ_BATCH], return_fields=["_key", *fields], transaction=transaction,
            raise_on_error=True,
        )
        out.update({str(r["_key"]): {f: r.get(f) for f in fields} for r in rows or []})
    return out


async def plan_missed(
    graph: IGraphDBProvider,
    connector_id: str,
    seen: Mapping[str, Collection[str]],
    window_start_ms: int | None,
    windowed_group_types: Collection[str],
    transaction: str | None = None,
    *,
    count_live: bool = False,
) -> tuple[list[str], list[str], int]:
    """``plan_unseen`` on the graph's own collector and field reads: what ``unlink_nodes_missed_by_full_sync`` unlinks
    and ``plan_nodes_missed_by_full_sync`` reports."""
    return await plan_unseen(
        lambda: graph.collect_connector_entities(connector_id, transaction),
        lambda collection, keys, fields: _fields_by_key(graph, collection, keys, fields, transaction),
        seen, window_start_ms, windowed_group_types, count_live=count_live,
    )


def _logger(graph: IGraphDBProvider) -> logging.Logger:
    return getattr(graph, "logger", None) or logging.getLogger(__name__)


async def _without_trashed(graph: IGraphDBProvider, node_ids: list[str], transaction: str | None) -> list[str]:
    """``node_ids`` less the records in the trash and the groups kept for them: they are unseen because they are gone
    at the source, and keep their edges so a restore brings them back whole."""
    drop: set[str] = set()
    for collection, flag in ((CollectionNames.RECORDS.value, "isDeleted"),
                             (CollectionNames.RECORD_GROUPS.value, "isDeletedAtSource")):
        prefix = f"{collection}/"
        keys = [n[len(prefix):] for n in node_ids if n.startswith(prefix)]
        if keys:
            fields = await _fields_by_key(graph, collection, keys, (flag,), transaction)
            drop.update(prefix + k for k, f in fields.items() if f.get(flag) is True)
    return [n for n in node_ids if n not in drop]


async def unlink_missed(
    graph: IGraphDBProvider,
    connector_id: str,
    seen: Mapping[str, Collection[str]],
    *,
    window_start_ms: int | None,
    windowed_group_types: Collection[str],
    transaction: str | None = None,
) -> tuple[int, bool]:
    """The body of ``IGraphDBProvider.unlink_nodes_missed_by_full_sync``: the full-sync edges of the nodes the sync
    missed go; outside the window only their grants (the source was not read there, so who may see them could not be
    checked: the structure stays). A missing org raises; any other failure answers ``(0, False)``."""
    log = _logger(graph)
    try:
        unlink, outside, _ = await plan_missed(graph, connector_id, seen, window_start_ms, windowed_group_types, transaction)
        unlink = await _without_trashed(graph, unlink, transaction)
        outside = await _without_trashed(graph, outside, transaction)
        unlinked, failed = await graph.delete_edges_of_nodes(unlink, list(FULL_SYNC_EDGE_COLLECTIONS), transaction=transaction)
        ungranted, failed_grants = await graph.delete_edges_of_nodes(
            outside, [CollectionNames.PERMISSION.value], transaction=transaction,
        )
    except (MissingOrgContext, SystemContextNotAllowed):
        raise
    except Exception as e:
        error_class.log_failure(log, "graph.provider.failed", e, include_error_text=False,
                                op="unlink_nodes_missed_by_full_sync", connector_id=connector_id)
        return (0, False)
    if failed or failed_grants:
        log.warning(
            "Full sync of %s: could not remove the links of the %d node(s) it missed from %s, or the grants of the %d "
            "outside its window from %s", connector_id, len(unlink), failed or [], len(outside), failed_grants or [],
        )
    else:
        log.info("Full sync of %s missed %d node(s), now unlinked; %d outside its window kept their links",
                 connector_id, len(unlink), len(outside))
    return (unlinked + ungranted, not failed and not failed_grants)


def removal_plan(unlink: list[str], outside_window: list[str], live_records: int) -> FullSyncRemovalPlan:
    return FullSyncRemovalPlan(_by_collection(unlink), _by_collection(outside_window), live_records)


def records_to_keep(rows: Iterable[Mapping[str, Any]], unseen: Collection[str]) -> set[str]:
    """The unseen records a full sync must not delete, from rows ``{id, isDeleted, origin, children}``:
    trashed ones (the trash purge owns them), uploads, and the parent of a record the sync did see."""
    keep: set[str] = set()
    for row in rows:
        record_id = row.get("id")
        if not record_id:
            continue
        if (
            row.get("isDeleted") is True
            or row.get("origin") == OriginTypes.UPLOAD.value
            or any(child and child not in unseen for child in row.get("children") or ())
        ):
            keep.add(record_id)
    return keep


#: The edges that let someone read a record: a grant on it, or the inheritance of its parent's grants.
_GRANTING_EDGES = (
    EdgeSpec(CollectionNames.PERMISSION.value, "in"),
    EdgeSpec(CollectionNames.INHERIT_PERMISSIONS.value, "out"),
)
_CHILDREN = EdgeSpec(CollectionNames.NODE_RELATIONS.value, "out", CollectionNames.RECORDS.value, PARENT_RELATIONSHIP_TYPES)


async def _connector_records(
    graph: IGraphDBProvider, connector_id: str, record_ids: list[str], fields: tuple[str, ...], transaction: str | None,
) -> list[dict[str, Any]] | None:
    """The connector's own records among ``record_ids`` (in its org, or with no org on them), with ``fields``; ``None``
    when the connector is gone, so its org is unknown."""
    app = await graph.get_document(connector_id, CollectionNames.APPS.value, transaction, raise_on_error=True)
    if app is None:
        return None
    org = app.get("orgId")
    out: list[dict[str, Any]] = []
    for i in range(0, len(record_ids), _READ_BATCH):
        rows = await graph.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "_key", record_ids[i:i + _READ_BATCH],
            return_fields=["_key", "connectorId", "orgId", *fields], transaction=transaction, raise_on_error=True,
        )
        out.extend(r for r in rows or [] if r.get("connectorId") == connector_id and r.get("orgId") in (org, None))
    return out


async def unseen_records_to_keep(
    graph: IGraphDBProvider, connector_id: str, record_ids: list[str], unseen: Collection[str], transaction: str | None = None,
) -> set[str]:
    """The body of ``IGraphDBProvider.get_unseen_records_to_keep``: ``records_to_keep`` over the connector's records
    and their PARENT_CHILD / ATTACHMENT children. With the connector gone every one is kept; so is an id that is not one
    of the connector's records in its org (another org's record carrying this connector's id is logged, never deleted)."""
    rows = await _connector_records(graph, connector_id, record_ids, ("isDeleted", "origin"), transaction)
    if rows is None:
        return set(record_ids)
    own = {r["_key"] for r in rows}
    keep: set[str] = {k for k in record_ids if k not in own}
    if keep:
        _logger(graph).warning(
            "Full sync of %s: %d record id(s) are not the connector's records in its org (another org's, or gone) and are "
            "kept, e.g. %s",
            connector_id, len(keep), sorted(keep)[:5],
        )
    for i in range(0, len(rows), _READ_BATCH):
        batch = rows[i:i + _READ_BATCH]
        children = await graph.edge_neighbors(
            CollectionNames.RECORDS.value, [r["_key"] for r in batch], match=_CHILDREN, transaction=transaction,
        )
        keep |= records_to_keep(
            ({"id": r["_key"], "isDeleted": r.get("isDeleted"), "origin": r.get("origin"),
              "children": [c.partition("/")[2] for c in children.get(r["_key"], [])]} for r in batch),
            unseen,
        )
    return keep


async def records_without_grants(
    graph: IGraphDBProvider, connector_id: str, record_ids: list[str], transaction: str | None = None,
) -> list[str]:
    """The body of ``IGraphDBProvider.get_records_without_grants``: the connector's records with no granting edge.
    With the connector gone, none (its org is unknown, so nothing is offered for deletion)."""
    rows = await _connector_records(graph, connector_id, record_ids, (), transaction)
    if not rows:
        return []
    out: list[str] = []
    for i in range(0, len(rows), _READ_BATCH):
        keys = [r["_key"] for r in rows[i:i + _READ_BATCH]]
        granted = await graph.keys_with_edges(
            CollectionNames.RECORDS.value, keys, match=_GRANTING_EDGES, transaction=transaction,
        )
        out.extend(k for k in keys if k not in granted)
    return out
