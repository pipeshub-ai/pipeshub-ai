"""Make a local repository's synced graph match what a sync of it writes today (one visible tree).

A sync used to file a repository's code files under a record group of their own, listed beside the
connector's root group with the same name. A sync now marks that group as carrying access only (never a
browse row) and also lists a code file with no folder above it in the root group. This does the same for a
graph a sync has not rewritten, since an unchanged file is skipped by a sync and the group row is the only
thing it would rewrite.

Writes only a group's ``accessOnly`` flag and, for each code file with no parent record, the root group's
membership and hierarchy edge: no record is rewritten, so nothing is fetched, parsed, embedded or
reindexed, and no grant is written. Through the transaction store the sync writes with, so the three graph
stores take the same path. Idempotent and resumable: a record is skipped when its edges exist, a group is
flagged last, and a failure leaves the flag unset so the next start runs it again. Org by org.
"""
from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    RecordRelations,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_jobs import for_each_org
from app.services.graph_db.page_budget import (
    PROBE_ROWS,
    is_timeout,
    measured_row_bytes,
    next_chunk_rows,
    process_memory_budget,
    rows_per_page,
)
from app.services.permissions.structure_generation import note_org_structure_change
from app.utils import error_class
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["MIGRATION_FLAG_KEY", "run_local_repo_browse_migration"]

MIGRATION_FLAG_KEY = "/migrations/local_repo_browse_v1"
# The group ids ``connectors/sources/local_folder/connector.py`` writes: ``folder:<connector>`` for the root,
# ``folder:<connector>:<repo>-code-repository`` for a repository.
_ROOT_PREFIX = "folder:"
_REPO_SUFFIX = "-code-repository"
# The page is the memory budget (the smaller of the store's per-transaction cap and a share of what this process can still
# use) over the measured size of a row (``services/graph_db/page_budget.py``), never fixed. DEFAULT_PAGE is only the fallback
# when neither is readable, and the size of the first page, which is the sample the row is measured on.
DEFAULT_PAGE = 500
# What a listed record costs a transaction: its row, the membership edge and the hierarchy edge.
_COPIES_PER_RECORD = 3


def _root_external_id(repo_external_id: str) -> str | None:
    """``folder:c1`` from ``folder:c1:shop-code-repository``; None for an id this connector does not write."""
    if not (repo_external_id.startswith(_ROOT_PREFIX) and repo_external_id.endswith(_REPO_SUFFIX)):
        return None
    connector = repo_external_id[len(_ROOT_PREFIX):].split(":", 1)
    return f"{_ROOT_PREFIX}{connector[0]}" if len(connector) == 2 and connector[0] else None


MembershipPublisher = Callable[[list[dict[str, Any]]], Awaitable[object]]


async def _repo_groups(graph_provider: IGraphDBProvider, org_id: str, page_size: int | None) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    after: str | None = None
    limit = page_size or DEFAULT_PAGE
    while True:
        page = await graph_provider.get_documents_paginated(
            collection=CollectionNames.RECORD_GROUPS.value, limit=limit, sort_field="_key", after_key=after,
            raise_on_error=True,
            filters={"orgId": org_id, "connectorName": Connectors.LOCAL_REPO.value},
            return_fields=["_key", "orgId", "connectorId", "externalGroupId", "accessOnly"],
        ) or []
        groups += [g for g in page if _root_external_id(str(g.get("externalGroupId") or ""))]
        if len(page) < limit:
            return groups
        after = page[-1].get("_key")


def _membership_events(org_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One ``syncVectorMembership`` event per record that has content in the vector store (a virtual record id): the same event a
    sync publishes after it moves a record between groups. The consumer recomputes the arrays from the graph and merges them onto
    the points' payload, so nothing is embedded again."""
    now = get_epoch_timestamp_in_ms()
    seen: set[str] = set()
    events: list[dict[str, Any]] = []
    for row in rows:
        vrid = row.get("virtualRecordId")
        if not vrid or vrid in seen:
            continue
        seen.add(vrid)
        events.append({
            "eventType": EventTypes.SYNC_VECTOR_MEMBERSHIP.value, "timestamp": now,
            "payload": {"virtualRecordId": vrid, "orgId": org_id, "connectorId": row.get("connectorId")},
        })
    return events


async def _budget(graph_provider: IGraphDBProvider) -> int:
    """The bytes one page may hold: the store's per-transaction cap when it reports one, bounded by the process's own share."""
    own = process_memory_budget()
    cap = await graph_provider.transaction_memory_cap()
    return min(cap, own) if cap > 0 and own > 0 else cap or own


def _edges_of(graph_provider: IGraphDBProvider, rows: list[dict[str, Any]], root_key: str, *, member: bool) -> list[dict[str, Any]]:
    """The membership edge (record -> root group) or the hierarchy edge (root group -> record) of each row. On a store whose edge write
    can be missed by two writers at once the edge carries a key every writer derives the same way, so the second one collides on it."""
    now = get_epoch_timestamp_in_ms()
    records, groups = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
    edges: list[dict[str, Any]] = []
    for row in rows:
        rid = row["_key"]
        edge: dict[str, Any] = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        if member:
            edge |= {"from_id": rid, "from_collection": records, "to_id": root_key, "to_collection": groups}
            kind = CollectionNames.BELONGS_TO.value
        else:
            edge |= {"from_id": root_key, "from_collection": groups, "to_id": rid, "to_collection": records,
                     "relationshipType": RecordRelations.PARENT_CHILD.value}
            kind = RecordRelations.PARENT_CHILD.value
        key = graph_provider.deterministic_edge_key(f"{edge['from_collection']}/{edge['from_id']}", f"{edge['to_collection']}/{edge['to_id']}", kind)
        if key:
            edge["_key"] = key
        edges.append(edge)
    return edges


async def _write_chunked(
    store: GraphDataStore, graph_provider: IGraphDBProvider, org_id: str, top: list[dict[str, Any]], root_key: str,
    publish: MembershipPublisher | None, *, clock: Callable[[], float] = time.monotonic,
) -> None:
    """Write the edges of ``top`` in transactions that each fit the store's transaction timeout, then publish each chunk's refreshes.

    The read page is bounded by memory; how long a transaction takes is a different bound: one transaction over a flat repository of
    150,000 top-level files outlived Neo4j's 120 s timeout, rolled back, and the next attempt asked for the same page. The first
    chunk is a probe (``PROBE_ROWS``); each later chunk is sized from the time per row of the one before it against the store's
    timeout (``next_chunk_rows``), and a transaction the store cancels for time is retried at half the size, so the backfill
    always progresses (down to one row, which then fails the step as any other error)."""
    timeout = await graph_provider.transaction_timeout_seconds()
    chunk = min(len(top), PROBE_ROWS) if timeout > 0 else len(top)
    index = 0
    ceiling: int | None = None  # what the store was seen to refuse, halved: a later chunk does not ask for more
    while index < len(top):
        rows = top[index:index + chunk]
        started = clock()
        try:
            async with store.transaction() as tx:
                await tx.create_edges_if_absent(_edges_of(graph_provider, rows, root_key, member=True), CollectionNames.BELONGS_TO.value)
                await tx.create_edges_if_absent(_edges_of(graph_provider, rows, root_key, member=False), CollectionNames.NODE_RELATIONS.value)
        except Exception as exc:
            if not is_timeout(exc) or chunk <= 1:
                raise
            chunk = ceiling = max(1, chunk // 2)
            continue
        took = clock() - started
        events = _membership_events(org_id, rows)
        if events:
            if publish is None:
                raise RuntimeError("no way to publish vector membership refreshes")
            results = await publish(events)
            # A message the broker rejected is a False, not an exception: the edges are only written where absent, so a failed step
            # sends the chunk again on the next start.
            if isinstance(results, list) and not all(results):
                raise RuntimeError(f"the broker rejected {sum(1 for ok in results if not ok)} of {len(results)} membership refreshes")
        index += len(rows)
        chunk = next_chunk_rows(len(rows), took, timeout, len(top) - index)
        if ceiling:
            chunk = min(chunk, ceiling)


async def _list_in_root_group(
    store: GraphDataStore, graph_provider: IGraphDBProvider, org_id: str, repo: dict[str, Any], root_key: str,
    page_size: int | None, publish: MembershipPublisher | None,
) -> int:
    """Give each code file of ``repo`` that has no parent record the root group's membership and hierarchy edge, then have the
    vector store's membership of it refreshed. A page is published after it commits, and the group is flagged only after the last page,
    so a run that stops anywhere finds the same files again."""
    done = 0
    after: str | None = None
    limit = page_size or DEFAULT_PAGE
    while True:
        asked = limit
        page = await graph_provider.get_documents_paginated(
            collection=CollectionNames.RECORDS.value, limit=asked, sort_field="_key", after_key=after,
            raise_on_error=True, filters={"orgId": org_id, "recordGroupId": repo["_key"]},
            return_fields=["_key", "externalParentId", "isDeleted", "virtualRecordId", "connectorId"],
        ) or []
        if page_size is None and after is None:
            # The first page is the sample the row is measured on; the pages after it carry what the store can hold.
            limit = rows_per_page(await _budget(graph_provider), measured_row_bytes(page, copies=_COPIES_PER_RECORD), fallback=DEFAULT_PAGE)
        top = [r for r in page if not r.get("externalParentId") and not r.get("isDeleted")]
        if top:
            await _write_chunked(store, graph_provider, org_id, top, root_key, publish)
            done += len(top)
        if len(page) < asked:
            return done
        after = page[-1].get("_key")


async def migrate_org(
    graph_provider: IGraphDBProvider, org_id: str, logger: Any, *, page_size: int | None = None,
    publish: MembershipPublisher | None = None,
) -> dict[str, int]:
    store = GraphDataStore(logger, graph_provider)
    counts = {"groups": 0, "listed": 0}
    for repo in await _repo_groups(graph_provider, org_id, page_size):
        # Never skipped for being flagged: a sync flags the group too, and it leaves unchanged files as they are, so a flagged
        # group is not a listed one. The edges are written only where absent, so this is safe to repeat; the migration flag
        # says when the whole job is done.
        root_external = _root_external_id(repo["externalGroupId"])
        async with store.transaction() as tx:
            root = await tx.get_record_group_by_external_id(repo["connectorId"], root_external or "")
        if root is None:
            logger.warning("local repository group %s has no root group; left as it is", repo["_key"])
            continue
        counts["listed"] += await _list_in_root_group(store, graph_provider, org_id, repo, root.id, page_size, publish)
        # After the listing, so a group is never hidden while its top-level files are listed nowhere.
        if repo.get("accessOnly") is not True:
            async with store.transaction() as tx:
                await tx.batch_update_nodes([{"id": repo["_key"], "accessOnly": True}], CollectionNames.RECORD_GROUPS.value)
        counts["groups"] += 1
    return counts


async def run_local_repo_browse_migration(
    graph_provider: IGraphDBProvider, config_service: ConfigurationService, logger: Any, *, page_size: int | None = None,
    publish_membership: MembershipPublisher | None = None,
) -> dict[str, Any]:
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY)
        if flag and flag.get("done") is True:
            # A run that crashed between the flag and the drop left the index behind.
            with contextlib.suppress(Exception):
                await graph_provider.drop_record_group_walk_index()
            return {"success": True, "skipped": True}
    except Exception as e:
        logger.debug(f"Unable to read migration flag (assuming not done): {error_text(e)}")
    totals = {"groups": 0, "listed": 0}
    try:
        # For the length of the walk only: every page of a group's records is a seek of it, and it is no permanent cost of writing records.
        # A run that stops anywhere finds it again (it is built only where absent) and the next start builds nothing twice.
        await graph_provider.ensure_record_group_walk_index()
    except Exception as e:
        error_class.log_failure(logger, "migration.local_repo_browse.failed", e, include_error_text=False, op="build_walk_index")
        return {"success": False, "error": type(e).__name__, **totals}

    async def work(org_id: str) -> None:
        for key, value in (await migrate_org(graph_provider, org_id, logger, page_size=page_size, publish=publish_membership)).items():
            totals[key] += value

    try:
        failed = await for_each_org(graph_provider, "local_repo_browse", work, logger, raise_on_error=True)
    except Exception as e:
        error_class.log_failure(logger, "migration.local_repo_browse.failed", e, include_error_text=False, op="walk")
        return {"success": False, "error": type(e).__name__, **totals}
    if failed:
        return {"success": False, "error": f"failed for {len(failed)} org(s)", **totals}
    if not await note_org_structure_change(graph_provider, None, logger):
        return {"success": False, "error": "structure change not recorded", **totals}
    try:
        await config_service.set_config(MIGRATION_FLAG_KEY, {"done": True, **totals, "timestamp": get_epoch_timestamp_in_ms()})
    except Exception as e:
        error_class.log_failure(logger, "migration.local_repo_browse.step_failed", e, include_error_text=False, level=logging.WARNING,
                                op="set_flag")      # it will re-run (harmlessly)
    try:
        await graph_provider.drop_record_group_walk_index()
    except Exception as e:
        error_class.log_failure(logger, "migration.local_repo_browse.step_failed", e, include_error_text=False, level=logging.WARNING,
                                op="drop_walk_index")      # a later start drops it
    return {"success": True, **totals}
