"""Deleting one record with its permission rules, its attachments and the event, and the unlink of what a full sync did not see.

A record goes with its type documents, blocks and every edge (``_delete_records_with_their_types``), in one transaction. Every method resolves the
ambient org before anything else (and before any ``try``); every statement is a literal with bound parameters.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
)
from app.core.db import DbTimeout
from app.core.org_context import current_org_id
from app.edition import extra_record_describing_nodes
from app.services.graph_db import attr_rev
from app.services.graph_db.common.connector_delete import (
    KEEPS_A_PERSON,
    PEOPLE_LINKS,
    removable_person,
)
from app.services.graph_db.common.delete_roles import may_delete
from app.services.graph_db.common.orphan_nodes import PEOPLE
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.graph_db.common.utils import (
    deleted_record_taxonomy_refs,
    soft_delete_request_result,
)
from app.services.graph_db.deletion_log import SCOPE_CONNECTOR, SCOPE_ORG
from app.services.graph_db.postgres import hierarchy, ingest_rows, record_status
from app.services.graph_db.postgres.base import (
    MENTIONS_BOUND,
    PgBase,
    _doc,
    _j,
    _lock_people,
)
from app.services.graph_db.postgres.core import _remove_nodes_if
from app.services.graph_db.postgres.hierarchy import _EDGE_COLLS
from app.services.graph_db.postgres.kg.flush import settle_removed
from app.services.graph_db.postgres.kg.reader import records_after, seeks
from app.services.graph_db.postgres.records import _TYPE_COLLS
from app.services.graph_db.postgres.trash import _sweep_edges
from app.services.graph_db.taxonomy import (
    RECORD_ACCESS_EDGE_COLLECTIONS,
    TAXONOMY_EDGE_COLLECTIONS,
)
from app.services.graph_db.vector_membership_queries import can_use_membership_cleanup
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.core.db import Tx

_ORG_FIELD = "orgId"  # the org property of a graph document
# The roles that may delete a connector's record on a user's request, as on ArangoDB (Drive, Gmail, Outlook, Local FS); a connector not listed needs
# OWNER or WRITER, so a user who can only view a record never deletes it.

_CHUNK = 5000      # nodes removed per statement (and per transaction, when a connector is deleted in batches)
_SCAN = 50_000      # nodes one statement looks at to find the connector's: row-level security keeps a document's field out of every index condition
_EDGES = 200_000      # edges, or extracted values, one transaction removes around a batch
_LABELS = 500      # labels one transaction holds: indexing that links one of them waits for it
_LABEL_FAILURES = 3      # failed transactions of the label step at which it is given up
_HANDLES = "connectorDeleteHandles"      # the ids a delete in batches must still name after the nodes are gone: written in the transaction that removes them
_CONNECTOR_NODE_COLLS = ("syncPoints", "stageStates", "agentKnowledge", "blocks", "sourceAccounts")      # nodes that name their connector and hang off no edge the cascade follows
_NAMED_COLLS = ("recordGroups", "roles", "groups", *_CONNECTOR_NODE_COLLS)      # every collection but the records whose nodes name their connector
_EDGELESS_COLLS = ("syncPoints", "stageStates")      # no edge starts or ends at these
_LATE_WRITE_COLLS = ("blocks", "stageStates")      # what indexing already in flight can still write for a connector after its delete
_LATE_LINK_COLLS = ("nodeRelations", "recordLinks")      # where its code links land; they carry the record group, not the connector


async def _remove_nodes(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
    """Removes nodes of one collection with every edge around them; the rows are locked in key order first."""
    if not keys:
        return 0
    keys = sorted(set(keys))
    await tx.execute("/* pipeshub:graph.connector_delete_lock */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) ORDER BY id FOR UPDATE", org, coll, keys)
    if coll not in _EDGELESS_COLLS:
        await _sweep_edges(tx, org, _EDGE_COLLS, [f"{coll}/{k}" for k in keys])
    return await tx.fetchval("/* pipeshub:graph.connector_delete_nodes */ WITH d AS (DELETE FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) RETURNING 1) SELECT count(*) FROM d",
                             org, coll, keys)


async def _remove_records(tx: Tx, org: str, ids: list[str]) -> int:
    """The records with their type documents and every edge around them. Their blocks name the connector and go with its other nodes (``_named_page``)."""
    return await hierarchy._remove_records(tx, org, ids, find_blocks=False)


async def _page_end(tx: Tx, org: str, coll: str, after: str) -> str | None:
    """The key of the ``_SCAN``-th node of the collection after key ``after``, from the primary key alone; None when fewer are left."""
    return await tx.fetchval("/* pipeshub:graph.connector_delete_page_end */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id > $3 ORDER BY id OFFSET $4 LIMIT 1",
                             org, coll, after, _SCAN - 1)


async def _named_page(tx: Tx, org: str, coll: str, connector_id: str, after: str) -> tuple[list[str], str | None]:
    """The connector's nodes among the next ``_SCAN`` nodes of the collection after key ``after``, ``_CHUNK`` at most, and the key the next page starts after (None: no
    page is left). A block that names no connector counts when its record is gone: the connector's records go before their blocks."""
    async with seeks(tx):
        end = await _page_end(tx, org, coll, after)
        rows = await tx.fetch("""/* pipeshub:graph.connector_delete_named_page */ SELECT n.id, CASE WHEN n.doc->>'connectorId' IS NULL THEN n.doc->>'recordId' END AS record
            FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND n.id > $3 AND ($4::text IS NULL OR n.id <= $4) AND (n.doc->>'connectorId' = $5
              OR ($2 = 'blocks' AND n.doc->>'connectorId' IS NULL AND n.doc->>'recordId' IS NOT NULL)) ORDER BY n.id LIMIT $6""", org, coll, after, end, connector_id, _CHUNK)
        there: set[str] = set()
        if records := sorted({r["record"] for r in rows if r["record"]}):
            there = {r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_records_there */ SELECT id FROM graph.nodes
                WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) ORDER BY id""", org, records)}
    return [r["id"] for r in rows if r["record"] not in there], rows[-1]["id"] if len(rows) >= _CHUNK else end


async def _hand_over_shared_states(tx: Tx, org: str, connector_id: str, ids: list[str]) -> list[str]:
    """The stage states ``ids`` whose content a record of another connector still holds go to that connector; answers the others, which go. Without them the copies of
    that content read as content no stage ever saw, and end without the classification they wait for."""
    rows = await tx.fetch("""/* pipeshub:graph.connector_delete_state_contents */ SELECT id, doc->>'virtualRecordId' AS vrid FROM graph.nodes
        WHERE org_id = $1 AND coll = 'stageStates' AND id = ANY($2::text[]) ORDER BY id""", org, ids)
    vrids = sorted({r["vrid"] for r in rows if r["vrid"] and len(r["vrid"]) <= 200})      # what the vetted read takes: 1,000 ids of up to 200 characters
    heirs: dict[str, str] = {}
    for i in range(0, len(vrids), 1000):
        ask = vrids[i:i + 1000]
        while ask:
            found = await tx.fetch("""/* pipeshub:graph.connector_delete_state_heirs */ SELECT doc->>'virtualRecordId' AS vrid, doc->>'connectorId' AS holder
                FROM graph.records_by_virtual_id($1::text[])""", ask)
            heirs.update({r["vrid"]: r["holder"] for r in found if r["holder"] and r["holder"] != connector_id})
            seen = {r["vrid"] for r in found}
            ask = [v for v in ask if v not in seen] if len(found) >= 5000 else []      # the most rows one call answers: content with many copies can crowd out the rest
    shared = {r["id"]: heirs[r["vrid"]] for r in rows if r["vrid"] in heirs}
    if shared:
        await tx.execute("""/* pipeshub:graph.connector_delete_hand_over_states */ UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('connectorId', h.heir)
            FROM unnest($2::text[], $3::text[]) h(id, heir) WHERE n.org_id = $1 AND n.coll = 'stageStates' AND n.id = h.id""", org, list(shared), list(shared.values()))
    return [i for i in ids if i not in shared]


async def _cut_edges(tx: Tx, org: str, coll: str, keys: list[str]) -> set[tuple[str, str]] | None:
    """None when the nodes have no more than ``_EDGES`` edges. Else that is too many for the transaction that removes the nodes: a part of them is then gone, and the
    caller stashes the people they named (the answer, as (collection, id)), ends its transaction and comes back to the same nodes. The link to a record's type document is not among them: the document is found by it."""
    colls = [c for c in _EDGE_COLLS if c != CollectionNames.IS_OF_TYPE.value]
    held = await tx.fetchval("""/* pipeshub:graph.connector_delete_edge_count */ SELECT
          (SELECT count(*) FROM (SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($2::text[]) AND from_coll = $3 AND from_id = ANY($4::text[]) LIMIT $5) f)
        + (SELECT count(*) FROM (SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($2::text[]) AND to_coll = $3 AND to_id = ANY($4::text[]) LIMIT $5) t)""",
                             org, colls, coll, keys, _EDGES + 1)
    if held <= _EDGES:
        return None
    cut = await tx.fetchrow("""/* pipeshub:graph.connector_delete_cut_edges_from */ WITH d AS (DELETE FROM graph.edges WHERE (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) IN (
          SELECT org_id, coll, from_id, from_coll, to_id, to_coll, ekey FROM graph.edges WHERE org_id = $1 AND coll = ANY($2::text[]) AND from_coll = $3 AND from_id = ANY($4::text[]) LIMIT $5)
        RETURNING to_coll, to_id) SELECT count(*) AS n, array_agg(DISTINCT to_id) FILTER (WHERE to_coll = $6) AS people FROM d""", org, colls, coll, keys, _EDGES, PEOPLE)
    people = set(cut["people"] or ())
    if cut["n"] < _EDGES:
        people |= {r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_cut_edges_to */ WITH d AS (DELETE FROM graph.edges WHERE (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) IN (
              SELECT org_id, coll, from_id, from_coll, to_id, to_coll, ekey FROM graph.edges WHERE org_id = $1 AND coll = ANY($2::text[]) AND to_coll = $3 AND to_id = ANY($4::text[]) LIMIT $5)
            RETURNING from_coll, from_id) SELECT DISTINCT from_id AS id FROM d WHERE from_coll = $6""", org, colls, coll, keys, _EDGES - cut["n"], PEOPLE)}
    return {(PEOPLE, i) for i in people}


async def _remove_group_links_batch(tx: Tx, org: str, groups: list[str]) -> int:
    """Up to ``_CHUNK`` code links that carry one of the groups. The (org_id, coll) prefix of the key bounds the scan to the org's links."""
    return int(await tx.fetchval("""/* pipeshub:graph.late_write_links */ WITH d AS (DELETE FROM graph.edges
        WHERE (org_id, coll, from_id, from_coll, to_id, to_coll, ekey) IN (
            SELECT org_id, coll, from_id, from_coll, to_id, to_coll, ekey FROM graph.edges
            WHERE org_id = $1 AND coll = ANY($2::text[]) AND doc->>'recordGroupId' = ANY($3::text[]) LIMIT $4)
        RETURNING 1) SELECT count(*) FROM d""", org, list(_LATE_LINK_COLLS), groups, _CHUNK) or 0)


async def _unlinked(tx: Tx, org: str, coll: str, keys: list[str]) -> list[str]:
    """The labels of ``keys`` that no record links: one probe each that stops at the first link. A label that this build adds (``extra_record_describing_nodes``) links
    its records itself."""
    async with seeks(tx):
        if coll in TAXONOMY_EDGE_COLLECTIONS:
            return [r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_unlinked_labels */ SELECT k.id FROM unnest($3::text[]) AS k(id)
                LEFT JOIN LATERAL (SELECT 1 AS one FROM graph.edges e WHERE e.org_id = $1 AND e.coll = $4 AND e.to_id >= k.id AND e.to_id <= k.id AND e.to_coll = $2
                  AND e.from_coll = 'records' ORDER BY e.to_id LIMIT 1) l ON true WHERE l.one IS NULL""", org, coll, keys, TAXONOMY_EDGE_COLLECTIONS[coll])]
        for edge in extra_record_describing_nodes()[coll][0]:
            keys = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_unlinked_nodes */ SELECT k.id FROM unnest($3::text[]) AS k(id)
                LEFT JOIN LATERAL (SELECT 1 AS one FROM graph.edges e WHERE e.org_id = $1 AND e.coll = $4 AND e.from_id >= k.id AND e.from_id <= k.id AND e.from_coll = $2
                  AND e.to_coll = 'records' ORDER BY e.from_id LIMIT 1) l ON true WHERE l.one IS NULL""", org, coll, keys, edge)]
        return keys


async def _lock_labels(tx: Tx, org: str, coll: str, keys: list[str]) -> list[str]:
    """Locks the labels that are there and not merged away; one that another transaction holds is about to be linked (``_hold_taxonomy_nodes``) and is left out."""
    return [r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_lock_labels */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])
        AND doc->>'mergedInto' IS NULL ORDER BY id FOR UPDATE SKIP LOCKED""", org, coll, keys)]


async def _remove_unlinked_labels(tx: Tx, org: str, coll: str, keys: list[str]) -> int:
    """Removes the taxonomy nodes of ``keys`` that no record links, with every edge around them; the caller has left out the ones a merge points at. A writer holds the
    label it links until it commits, so a link is either seen by the second check, made under the lock, or its writer waits and finds the label gone. The first check
    keeps a label that others use from being locked at all.

    It spells the rule of ``common/orphan_nodes.delete_unlinked_taxonomy``: a link edge from ``records`` keeps the node even when its record row is gone."""
    held = await _lock_labels(tx, org, coll, await _unlinked(tx, org, coll, keys))
    gone = await _unlinked(tx, org, coll, held)
    await _sweep_edges(tx, org, _EDGE_COLLS, [f"{coll}/{k}" for k in gone])
    return await tx.fetchval("/* pipeshub:graph.connector_delete_labels */ WITH d AS (DELETE FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) RETURNING 1) SELECT count(*) FROM d",
                             org, coll, gone)


async def _merge_targets(run: Callable[..., Awaitable[Any]], org: str, coll: str) -> set[str]:
    """The labels of the collection that another one is merged into, read once, ``_SCAN`` labels a transaction."""
    async def page(tx: Tx, after: str) -> tuple[list[str], str | None]:
        async with seeks(tx):
            end = await _page_end(tx, org, coll, after)
            return [r["target"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_merge_targets */ SELECT n.doc->>'mergedInto' AS target FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND n.id > $3 AND ($4::text IS NULL OR n.id <= $4) AND n.doc->>'mergedInto' IS NOT NULL ORDER BY n.id""", org, coll, after, end)], end
    targets: set[str] = set()
    after: str | None = ""
    while after is not None:
        found, after = await run(lambda tx: page(tx, after))      # noqa: B023
        targets.update(found)
    return targets


async def _purge_scope(tx: Tx, org: str, scope: str, connector_id: str | None) -> None:
    """One deletion log row of ``scope`` for the purge this transaction is part of, and no row per node it removes
    (``graph.deletion_log_nodes`` reads the setting): a reader of the log drops the whole connector or org at once. Written in
    every transaction of a purge, so a node one of them removes is never left without a row that covers it. Nothing while the
    release switch is off, as the trigger writes nothing then."""
    if not attr_rev.ATTR_REV_WRITE:
        return
    await tx.execute("/* pipeshub:graph.deletion_scope */ SELECT set_config('pipeshub.deletion_scope', $1, true)", scope)
    await tx.execute("""/* pipeshub:graph.deletion_log_scope */ INSERT INTO graph.deletion_log (org_id, scope, connector_id, deleted_at)
        VALUES ($1, $2, $3, (extract(epoch FROM clock_timestamp()) * 1000)::bigint)""", org, scope, connector_id)


async def _delete_connector(tx: Tx, org: str, connector_id: str) -> dict[str, Any]:
    row = await tx.fetchrow("/* pipeshub:graph.connector_delete_app */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2 FOR UPDATE", org, connector_id)
    if not row:
        return {"success": False, "error": f"Connector instance {connector_id} not found"}
    app = _doc(row["doc"])
    needs_vrids = not can_use_membership_cleanup(app)
    held = {r["coll"]: r for r in await tx.fetch("""/* pipeshub:graph.connector_delete_collect */ SELECT coll, array_agg(id ORDER BY id) AS ids,
          array_agg(DISTINCT doc->>'virtualRecordId') FILTER (WHERE doc->>'virtualRecordId' IS NOT NULL) AS vrids FROM graph.nodes
        WHERE org_id = $1 AND coll IN ('records', 'recordGroups', 'roles', 'groups') AND doc->>'connectorId' = $2 GROUP BY coll""", org, connector_id)}
    ids = {c: list(held[c]["ids"]) if c in held else [] for c in ("records", "recordGroups", "roles", "groups")}
    vrids = list(held["records"]["vrids"] or []) if needs_vrids and "records" in held else []
    taxonomy: dict[str, list[str]] = {}      # read before the records go: only these nodes are looked at afterwards
    for coll, edge in TAXONOMY_EDGE_COLLECTIONS.items():
        found = [r["to_id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_taxonomy */ SELECT DISTINCT e.to_id FROM graph.edges e
            JOIN graph.nodes r ON r.org_id = e.org_id AND r.coll = 'records' AND r.id = e.from_id AND r.doc->>'connectorId' = $3
            WHERE e.org_id = $1 AND e.coll = $2 AND e.from_coll = 'records' AND e.to_coll = $4""", org, edge, connector_id, coll)] if ids["records"] else []
        if found:
            taxonomy[coll] = found
    # The connector's records are joined in the database, not bound as a list: a connector can hold millions (one distinct count over all of them).
    typed = await tx.fetchval("""/* pipeshub:graph.connector_delete_type_count */ SELECT count(DISTINCT t.id) FROM (
          SELECT e.to_id AS id FROM graph.edges e JOIN graph.nodes r ON r.org_id = e.org_id AND r.coll = 'records' AND r.id = e.from_id AND r.doc->>'connectorId' = $2
            WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.to_coll = ANY($3::text[])
          UNION SELECT n.id FROM graph.nodes n JOIN graph.nodes r ON r.org_id = n.org_id AND r.coll = 'records' AND r.id = n.id AND r.doc->>'connectorId' = $2
            WHERE n.org_id = $1 AND n.coll = ANY($3::text[])) t""", org, connector_id, _TYPE_COLLS) if ids["records"] else 0
    removed_records = 0
    for pass_ in range(3):      # a record written while this ran is taken in the same unit, then the unit is checked
        if pass_ == 0:
            keys = ids["records"]
        else:
            late = await tx.fetch("/* pipeshub:graph.connector_delete_late */ SELECT id, doc->>'virtualRecordId' AS vrid FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND doc->>'connectorId' = $2",
                                  org, connector_id)
            keys = [r["id"] for r in late]
            if needs_vrids:      # a late record's vector must be named for the cleanup like the others
                vrids.extend(sorted({r["vrid"] for r in late if r["vrid"]} - set(vrids)))
        if not keys:
            break
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i:i + _CHUNK]
            while await _remove_values(tx, org, chunk) >= MENTIONS_BOUND:
                pass
            removed_records += await _remove_records(tx, org, chunk)
        if pass_:
            ids["records"] = [*ids["records"], *keys]
    counts = {}
    for coll in ("recordGroups", "roles", "groups"):
        counts[coll] = await _remove_nodes(tx, org, coll, ids[coll])
    blocks = 0
    for coll in _CONNECTOR_NODE_COLLS:
        after: str | None = ""
        while after is not None:
            keys, after = await _named_page(tx, org, coll, connector_id, after)
            if coll == "stageStates" and keys:
                keys = await _hand_over_shared_states(tx, org, connector_id, keys)
            removed = await _remove_nodes(tx, org, coll, keys)
            blocks += removed if coll == "blocks" else 0
    await tx.execute("/* pipeshub:graph.connector_delete_links */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs' AND doc->>'connectorId' = $2", org, connector_id)
    await _remove_nodes(tx, org, "apps", [connector_id])
    left = await tx.fetchval("""/* pipeshub:graph.connector_delete_left */ SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND doc->>'connectorId' = $2
        AND coll IN ('records', 'recordGroups', 'roles', 'groups', 'syncPoints', 'stageStates', 'agentKnowledge', 'blocks', 'sourceAccounts')""", org, connector_id)
    if left:
        raise RuntimeError(f"{left} node(s) of the connector remain")
    async def here(fn: Callable[[Tx], Awaitable[Any]]) -> Any:      # noqa: ANN401
        return await fn(tx)
    labels = 0
    for coll, found in taxonomy.items():      # the nodes only this connector's records linked; a merge loser, and the node a loser points at, are left for the redirect
        labels += await _remove_unlinked_labels(tx, org, coll, sorted(set(found) - await _merge_targets(here, org, coll)))
    return {"success": True, "deleted_records_count": removed_records, "deleted_record_groups_count": counts["recordGroups"], "deleted_roles_count": counts["roles"],
            "deleted_groups_count": counts["groups"], "deleted_blocks_count": blocks, "deleted_isoftype_targets_count": typed, "cascade_retries": 0,
            "deleted_orphan_type_docs_count": 0, "deleted_orphan_taxonomy_count": labels, "virtual_record_ids": vrids, "record_group_ids": ids["recordGroups"],
            "vector_membership_backfilled": bool(app.get("vectorMembershipBackfilled", False)),
            "vector_membership_backfill_exhausted": bool(app.get("vectorMembershipBackfillExhausted", False)), "connector_id": connector_id, "connector_name": app.get("type")}


async def _delete_connector_atomically(tx: Tx, org: str, connector_id: str, *, savepoint: bool) -> dict[str, Any]:
    """``_delete_connector`` as one unit inside a caller's transaction: a failure part way rolls back to the savepoint, so the caller's later commit
    keeps none of it. Without a caller's transaction the unit itself rolls back on the error."""
    if not savepoint:
        return await _delete_connector_logged(tx, org, connector_id)
    async with tx.savepoint("connector_delete"):
        return await _delete_connector_logged(tx, org, connector_id)


async def _delete_connector_logged(tx: Tx, org: str, connector_id: str) -> dict[str, Any]:
    await _purge_scope(tx, org, SCOPE_CONNECTOR, connector_id)
    out = await _delete_connector(tx, org, connector_id)
    # The caller's transaction goes on: its later deletes are of other nodes, each logged on its own. Reset on success only: a
    # failed statement leaves the transaction aborted, where the reset would fail too and replace the delete's error, and the
    # rollback to the savepoint (or of the whole unit) undoes the setting anyway.
    await tx.execute("/* pipeshub:graph.deletion_scope */ SELECT set_config('pipeshub.deletion_scope', '', true)")
    return out


async def _stash(tx: Tx, org: str, connector_id: str, kind: str, ids: list[str]) -> None:
    for i in range(0, len(ids), _CHUNK):
        await tx.execute("/* pipeshub:graph.connector_delete_stash */ INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, $2, $3, $4::jsonb)", org, _HANDLES,
                         f"{connector_id}:{uuid.uuid4().hex}", _j({"orgId": org, "connectorId": connector_id, "kind": kind, "ids": ids[i:i + _CHUNK]}))


async def _stashed(tx: Tx, org: str, connector_id: str, wanted: list[str]) -> dict[str, list[str]]:
    """What the attempts of this connector's delete stashed of the ``wanted`` kinds, by kind."""
    kinds: dict[str, list[str]] = {}
    rows = await tx.fetch("""/* pipeshub:graph.connector_delete_stashed */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>'connectorId' = $3
        AND doc->>'kind' = ANY($4::text[])""", org, _HANDLES, connector_id, wanted)
    for r in rows:
        d = _doc(r["doc"])
        kinds.setdefault(d["kind"], []).extend(d["ids"])
    return kinds


async def _close_connector(tx: Tx, org: str, connector_id: str) -> dict[str, Any] | None:
    """The connector's document, after nobody can reach it any more: the grants on the app (they are the gate every access check starts from) and the
    source-account links go first, so a delete that stops part way leaves records no one can open, never a half-deleted tree that opens more than it did."""
    row = await tx.fetchrow("/* pipeshub:graph.connector_delete_app */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2 FOR UPDATE", org, connector_id)
    if not row:
        return None
    people = await tx.fetch("""/* pipeshub:graph.connector_delete_gate */ WITH d AS (DELETE FROM graph.edges
          WHERE org_id = $1 AND coll IN ('permission', 'userAppRelation') AND to_coll = 'apps' AND to_id = $2 RETURNING from_coll, from_id)
        SELECT DISTINCT from_id AS id FROM d WHERE from_coll = $3""", org, connector_id, PEOPLE)
    await _stash_labels(tx, org, connector_id, {(PEOPLE, r["id"]) for r in people})      # outsiders with access
    await tx.execute("/* pipeshub:graph.connector_delete_links */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs' AND doc->>'connectorId' = $2", org, connector_id)
    return _doc(row["doc"])


async def _next_records(tx: Tx, org: str, connector_id: str, after: str) -> list[str]:
    """The ids of the connector's next ``_CHUNK`` records after key ``after``, by the index on the connector (its vetted read gives at most 1,000 a call)."""
    ids: list[str] = []
    while len(ids) < _CHUNK and (page := await records_after(tx, org, connector_id, ids[-1] if ids else after, _CHUNK - len(ids))):
        ids += page
    return ids


async def _remove_values(tx: Tx, org: str, ids: list[str]) -> int:
    """The values extracted from the records, ``MENTIONS_BOUND`` at most. Nothing but their record leads to them."""
    return await tx.fetchval("""/* pipeshub:graph.connector_delete_values */ WITH v AS MATERIALIZED (SELECT node_id FROM graph.value_mentions_by_records($2::text[])),
          d AS (DELETE FROM graph.nodes n USING v WHERE n.org_id = $1 AND n.coll = 'valueMentions' AND n.id = v.node_id RETURNING 1) SELECT count(*) FROM d""",
                             org, [i for i in ids if 0 < len(i) <= 200])      # the ids the vetted read takes


async def _labels_of(tx: Tx, org: str, ids: list[str]) -> set[tuple[str, str]]:
    """The labels of the records as (collection, id): the taxonomy nodes they link, and the nodes this build adds that describe them (``extra_record_describing_nodes``)."""
    rows = await tx.fetch("""/* pipeshub:graph.connector_delete_batch_taxonomy */ SELECT DISTINCT e.to_coll AS coll, e.to_id AS id FROM graph.edges e
        WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = 'records' AND e.from_id = ANY($3::text[]) AND e.to_coll = ANY($4::text[])""",
                          org, sorted(set(TAXONOMY_EDGE_COLLECTIONS.values())), ids, sorted(TAXONOMY_EDGE_COLLECTIONS))
    if extra := extra_record_describing_nodes():
        rows += await tx.fetch("""/* pipeshub:graph.connector_delete_batch_describing */ SELECT DISTINCT e.from_coll AS coll, e.from_id AS id FROM graph.edges e
            WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_coll = 'records' AND e.to_id = ANY($3::text[]) AND e.from_coll = ANY($4::text[])""",
                               org, sorted({edge for edges, _ in extra.values() for edge in edges}), ids, sorted(extra))
    return {(r["coll"], r["id"]) for r in rows}


async def _stash_labels(tx: Tx, org: str, connector_id: str, labels: set[tuple[str, str]]) -> None:
    for coll in sorted({c for c, _ in labels}):
        await _stash(tx, org, connector_id, f"label:{coll}", sorted(i for c, i in labels if c == coll))


async def _people_of(tx: Tx, org: str, coll: str, ids: list[str]) -> set[tuple[str, str]]:
    """The people the nodes name (``PEOPLE_LINKS``), as (collection, id)."""
    found: set[str] = set()
    for link in PEOPLE_LINKS:
        if link.direction == "out":
            rows = await tx.fetch("""/* pipeshub:graph.connector_delete_people_from */ SELECT DISTINCT e.to_id AS id FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = $2 AND e.from_coll = $3 AND e.from_id = ANY($4::text[]) AND e.to_coll = $5""", org, link.collection, coll, ids, PEOPLE)
        else:
            rows = await tx.fetch("""/* pipeshub:graph.connector_delete_people_to */ SELECT DISTINCT e.from_id AS id FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = $2 AND e.to_coll = $3 AND e.to_id = ANY($4::text[]) AND e.from_coll = $5""", org, link.collection, coll, ids, PEOPLE)
        found |= {r["id"] for r in rows}
    return {(PEOPLE, i) for i in found}


async def _remove_lone_people(tx: Tx, org: str, keys: list[str]) -> int:
    """Removes the people of ``keys`` that nothing links. The first check keeps one that others use from being locked at all."""
    async with seeks(tx):
        lone = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_lone_people */ SELECT k.id FROM unnest($2::text[]) AS k(id)
            LEFT JOIN LATERAL (SELECT 1 AS one FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($3::text[]) AND e.from_id = k.id AND e.from_coll = $4 LIMIT 1) f ON true
            LEFT JOIN LATERAL (SELECT 1 AS one FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($3::text[]) AND e.to_id = k.id AND e.to_coll = $4 LIMIT 1) t ON true
            WHERE f.one IS NULL AND t.one IS NULL""", org, keys, _EDGE_COLLS, PEOPLE)]
    if not lone:
        return 0
    await _lock_people(tx, org, lone)
    return len(await _remove_nodes_if(tx, org, PEOPLE, lone, removable_person(org), KEEPS_A_PERSON))


class _RecordBatch(NamedTuple):
    after: str      # the key the next batch starts after: this batch's own again when it only made room
    records: int
    types: int
    labels: set[tuple[str, str]]      # the labels and people it stashed


async def _record_batch(tx: Tx, org: str, connector_id: str, after: str, *, needs_vrids: bool, stashed: set[tuple[str, str]]) -> _RecordBatch | None:
    """The next records of the connector after key ``after``, removed with what hangs off them; None when there are no more. Their virtual record ids (when the app needs
    them) and the labels and people they link that no batch of this run stashed are stashed in this transaction. When too much hangs off them for one transaction it removes a part
    of that and leaves the records to the next call."""
    ids = await _next_records(tx, org, connector_id, after)
    if not ids:
        return None
    labels = await _labels_of(tx, org, ids) - stashed
    await _stash_labels(tx, org, connector_id, labels)
    if await _remove_values(tx, org, ids) >= MENTIONS_BOUND:
        return _RecordBatch(after, 0, 0, labels)
    cut = await _cut_edges(tx, org, "records", ids)
    people = (await _people_of(tx, org, "records", ids) if cut is None else cut) - stashed
    await _stash_labels(tx, org, connector_id, people)
    labels |= people
    if cut is not None:
        return _RecordBatch(after, 0, 0, labels)
    if needs_vrids:
        vrids = [r["vrid"] for r in await tx.fetch("""/* pipeshub:graph.connector_delete_batch_vrids */ SELECT DISTINCT doc->>'virtualRecordId' AS vrid FROM graph.nodes
            WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) AND doc->>'virtualRecordId' IS NOT NULL""", org, ids)]
        await _stash(tx, org, connector_id, "virtualRecord", sorted(vrids))
    typed = await tx.fetchval("""/* pipeshub:graph.connector_delete_batch_types */ SELECT count(DISTINCT t.id) FROM (
          SELECT e.to_id AS id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = ANY($2::text[]) AND e.to_coll = ANY($3::text[])
          UNION SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = ANY($3::text[]) AND n.id = ANY($2::text[])) t""", org, ids, _TYPE_COLLS)
    return _RecordBatch(ids[-1], await _remove_records(tx, org, ids), typed, labels)


async def _node_batch(tx: Tx, org: str, connector_id: str, coll: str, after: str, *, stash: bool) -> tuple[str | None, int]:
    """The connector's nodes on the next page of the collection, removed with their edges: the key to go on after (None: the collection is done) and how many went.
    A page whose nodes cannot be removed fails rather than being passed over."""
    ids, last = await _named_page(tx, org, coll, connector_id, after)
    if coll == "stageStates" and ids:
        ids = await _hand_over_shared_states(tx, org, connector_id, ids)
    if not ids:
        return last, 0
    if coll not in _EDGELESS_COLLS:
        cut = await _cut_edges(tx, org, coll, ids)
        if stash and coll in ("recordGroups", "roles", "groups"):
            await _stash_labels(tx, org, connector_id, await _people_of(tx, org, coll, ids) if cut is None else cut)
        if cut is not None:
            return after, 0
    if stash and coll == "recordGroups":
        await _stash(tx, org, connector_id, "recordGroup", ids)
    removed = await _remove_nodes(tx, org, coll, ids)
    if removed < len(ids) and await tx.fetchval("/* pipeshub:graph.connector_delete_left */ SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])",
                                                org, coll, ids):      # else another run took them first
        raise RuntimeError(f"nodes of the connector remain in {coll}")
    return last, removed


class _PartlyDeletedError(RuntimeError):
    """A delete in batches stopped part way."""


class _LabelsHeldError(RuntimeError):
    """The stash row could not be locked in time: another run holds it, and the labels of the batch were not looked at."""


async def _label_batch(tx: Tx, org: str, coll: str, keys: list[str], stash_id: str) -> None:
    """``_remove_unlinked_labels``, counted on the stash row the labels are from: the answer counts what every run of the delete removed. The row is locked first: another
    run that holds one of the labels is waited for, or this one would pass over the label and end the delete before that run has counted it, or given it up."""
    try:
        await tx.execute("/* pipeshub:graph.connector_delete_label_turn */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3 FOR UPDATE", org, _HANDLES, stash_id)
    except DbTimeout as e:
        raise _LabelsHeldError("another run of the delete holds the labels") from e
    if n := await (_remove_lone_people(tx, org, keys) if coll == PEOPLE else _remove_unlinked_labels(tx, org, coll, keys)):
        await tx.execute("""/* pipeshub:graph.connector_delete_label_count */ UPDATE graph.nodes SET doc = doc || jsonb_build_object('removed', coalesce((doc->>'removed')::int, 0) + $4::int)
            WHERE org_id = $1 AND coll = $2 AND id = $3""", org, _HANDLES, stash_id, n)


async def _remove_stashed_labels(run: Callable[..., Awaitable[Any]], org: str, connector_id: str, logger: logging.Logger) -> None:
    """The labels only this connector's records linked, and the people only it named, from the stash of its batches: once the records are gone and while the app is there, so a delete that
    stopped goes on here. A few hundred labels a transaction, none of them in the transaction that ends the delete. One that fails is tried again after the others; labels
    that cannot be removed are left, and do not keep the connector. Labels nobody looked at, since another run held them through every try, do: raises, and the stash keeps
    them for the call that finishes the delete."""
    rows = await run(lambda tx: tx.fetch("""/* pipeshub:graph.connector_delete_label_stash */ SELECT id, doc->>'kind' AS kind FROM graph.nodes
        WHERE org_id = $1 AND coll = $2 AND doc->>'connectorId' = $3 AND starts_with(doc->>'kind', 'label:') ORDER BY id""", org, _HANDLES, connector_id))
    targets: dict[str, set[str]] = {}
    failures: list[Exception] = []
    again: list[tuple[str, list[str], str, Exception]] = []      # what is still to remove, and what its last try failed with

    async def remove(coll: str, keys: list[str], stash_id: str) -> None:
        try:
            await run(lambda tx: _label_batch(tx, org, coll, keys, stash_id))
        except Exception as e:
            failures.append(e)
            again.append((coll, keys, stash_id, e))
    for row in rows:
        coll = row["kind"].removeprefix("label:")
        if coll != PEOPLE and coll not in TAXONOMY_EDGE_COLLECTIONS and coll not in extra_record_describing_nodes():      # stashed by a build that knows the collection
            continue
        if coll not in targets:
            targets[coll] = set() if coll == PEOPLE else await _merge_targets(run, org, coll)      # no person points at another
        doc = await run(lambda tx: tx.fetchval("/* pipeshub:graph.connector_delete_label_stash_row */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3",
                                               org, _HANDLES, row["id"]))      # noqa: B023
        keys = sorted(set(_doc(doc)["ids"]) - targets[coll]) if doc else []      # None: another run ended the delete
        for i in range(0, len(keys), _LABELS):
            if len(failures) < _LABEL_FAILURES:
                await remove(coll, keys[i:i + _LABELS], row["id"])
    while again and len(failures) < _LABEL_FAILURES:
        await remove(*again.pop(0)[:3])
    if again:
        if held := next((e for *_, e in again if isinstance(e, _LabelsHeldError)), None):
            raise held
        error_class.log_failure(logger, "graph.provider.step_failed", failures[-1], include_error_text=False, op="delete_connector_instance", step="unlinked_labels",
                                connector_id=connector_id, failures=len(failures))


async def _finish_connector(tx: Tx, org: str, connector_id: str) -> dict[str, Any] | None:
    """The last unit of a delete in batches: the source-account links, the app, the check that no record of the connector is left and the stash. What the answer names is
    read from the stash here, whatever run wrote it. None when the app is already gone (another run finished first)."""
    if not await tx.fetchrow("/* pipeshub:graph.connector_delete_app */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2 FOR UPDATE", org, connector_id):
        return None
    await tx.execute("/* pipeshub:graph.connector_delete_links */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'authenticatedAs' AND doc->>'connectorId' = $2", org, connector_id)
    await _remove_nodes(tx, org, "apps", [connector_id])
    if await records_after(tx, org, connector_id, "", 1):
        raise RuntimeError("nodes of the connector remain in records")
    names = await _stashed(tx, org, connector_id, ["virtualRecord", "recordGroup"])      # read last: a rival run's final batch is in it
    labels = {r["coll"]: int(r["n"]) for r in await tx.fetch("""/* pipeshub:graph.connector_delete_labels_removed */ SELECT substr(doc->>'kind', 7) AS coll, sum((doc->>'removed')::int) AS n
        FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>'connectorId' = $3 AND doc->>'removed' IS NOT NULL GROUP BY 1""", org, _HANDLES, connector_id)}
    await tx.execute("/* pipeshub:graph.connector_delete_stash_drop */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>'connectorId' = $3", org, _HANDLES, connector_id)
    return {"labels": labels, "virtual_record_ids": sorted(set(names.get("virtualRecord", ()))), "record_group_ids": sorted(set(names.get("recordGroup", ())))}


def _delete_unit(q: Callable[..., Awaitable[Any]], org: str, connector_id: str) -> Callable[..., Awaitable[Any]]:
    """``q`` for the units of a connector's delete. Every statement is planned for its own list of ids: from the sixth run on a prepared statement may keep a generic plan, and
    one that filters by such a list then compares every node with every id in turn. What a unit logged for kg about this connector alone is settled at its end."""
    async def run(fn: Callable[[Tx], Awaitable[Any]], transaction: str | None, **kwargs: Any) -> Any:      # noqa: ANN401
        async def unit(tx: Tx) -> Any:      # noqa: ANN401
            done = await fn(tx)
            await settle_removed(tx, org, connector_id)
            return done
        return await q(unit, transaction, custom_plan=True, **kwargs)
    return run


async def _delete_in_batches(q: Callable[..., Awaitable[Any]], org: str, connector_id: str, logger: logging.Logger) -> dict[str, Any]:
    """``delete_connector_instance`` without a caller's transaction; ``q(fn, None, write=True)`` runs ``fn`` in a transaction of its own.
    A failure raises ``_PartlyDeletedError``, which the caller answers as ``partial``: the connector is still there, closed to its users, and a call finishes it."""
    q = _delete_unit(q, org, connector_id)

    async def run(fn: Callable[[Tx], Awaitable[Any]]) -> Any:      # noqa: ANN401
        async def unit(tx: Tx) -> Any:      # noqa: ANN401
            await _purge_scope(tx, org, SCOPE_CONNECTOR, connector_id)
            return await fn(tx)
        return await q(unit, None, write=True)

    removed = {"records": 0, **dict.fromkeys(_NAMED_COLLS, 0)}
    typed = 0
    stashed: set[tuple[str, str]] = set()

    async def clear(coll: str) -> None:
        after: str | None = ""
        while after is not None:
            after, n = await run(lambda tx: _node_batch(tx, org, connector_id, coll, after, stash=True))      # noqa: B023
            removed[coll] += n
    try:
        app = await run(lambda tx: _close_connector(tx, org, connector_id))      # an earlier attempt may have removed the grants and some records already
        if app is None:
            return {"success": False, "error": f"Connector instance {connector_id} not found"}
        needs_vrids = not can_use_membership_cleanup(app)
        # Before the records: the kg worker takes the change log in order, and until it has taken the members' changes no connector of the org is read from kg.
        for coll in ("roles", "groups"):
            await clear(coll)
        for _ in range(3):      # a record written while this ran is taken by the next pass
            batches = 0
            last = ""
            while got := await run(lambda tx: _record_batch(tx, org, connector_id, last, needs_vrids=needs_vrids, stashed=stashed)):      # noqa: B023
                last = got.after
                removed["records"] += got.records
                typed += got.types
                stashed |= got.labels
                batches += 1
            if not batches:
                break
        for coll in _NAMED_COLLS:
            await clear(coll)
        await _remove_stashed_labels(run, org, connector_id, logger)
        done = await run(lambda tx: _finish_connector(tx, org, connector_id))
    except Exception as e:
        raise _PartlyDeletedError("the delete stopped part way") from e
    if done is None:      # another call finished it between this call's last batch and its own last unit
        return {"success": False, "error": f"Connector instance {connector_id} not found"}
    labels = done["labels"]
    return {"success": True, "deleted_records_count": removed["records"], "deleted_record_groups_count": removed["recordGroups"], "deleted_roles_count": removed["roles"],
            "deleted_groups_count": removed["groups"], "deleted_blocks_count": removed["blocks"], "deleted_isoftype_targets_count": typed, "cascade_retries": 0,
            "deleted_orphan_type_docs_count": 0, "deleted_orphan_taxonomy_count": sum(n for coll, n in labels.items() if coll in TAXONOMY_EDGE_COLLECTIONS),
            **{count: labels.get(coll, 0) for coll, (_, count) in extra_record_describing_nodes().items()}, "virtual_record_ids": done["virtual_record_ids"],
            "record_group_ids": done["record_group_ids"], "vector_membership_backfilled": bool(app.get("vectorMembershipBackfilled", False)),
            "vector_membership_backfill_exhausted": bool(app.get("vectorMembershipBackfillExhausted", False)), "connector_id": connector_id, "connector_name": app.get("type")}


class DeleteMixin(PgBase):
    async def _drows(self, sql: str, *args: Any, transaction: str | None = None, write: bool = False) -> list:  # noqa: ANN401
        return await self._q(lambda tx: tx.fetch(sql, *args), transaction, write=write)

    async def _direct_attachment_ids(self, record_id: str, org_id: str, transaction: str | None) -> list[str]:
        rows = await self._drows("""/* pipeshub:graph.records_direct_attachments */ SELECT DISTINCT e.to_id AS id FROM graph.edges e
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'records' AND a.id = e.to_id AND a.doc->>'orgId' = $3
            WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = $2 AND e.doc->>'relationshipType' = 'ATTACHMENT'""",
                                current_org_id(), record_id, org_id, transaction=transaction)
        return [r["id"] for r in rows]

    async def _attachments_to_delete(self, record_id: str, org_id: str, transaction: str | None) -> tuple[list[str], list[dict]]:
        """A record's direct ATTACHMENT children and their deleteRecord payloads, read before the delete (two reads for any number of them).

        Attachments already in the trash, from an earlier batch, go too: a restore refuses an item whose parent is in the trash, so with its mail
        gone for good one could never come back."""
        ids = await self._direct_attachment_ids(record_id, org_id, transaction)
        if not ids:
            return [], []
        rows = await self._drows("""/* pipeshub:graph.records_attachment_payload_docs */ SELECT r.doc AS rec, ty.doc AS typ FROM graph.nodes r LEFT JOIN LATERAL (SELECT t.doc, t.coll AS tcoll FROM graph.edges e JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
    WHERE e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_id = r.id LIMIT 1) ty ON true
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'virtualRecordId' IS NOT NULL""",
                                current_org_id(), ids, transaction=transaction)
        payloads = []
        for r in rows:
            rec = _doc(r["rec"])
            payload = await self._create_deleted_record_event_payload(rec, _doc(r["typ"]) if r["typ"] else None)
            if payload:
                payload["connectorName"], payload["origin"] = rec.get("connectorName"), rec.get("origin")
                payloads.append(payload)
        return ids, payloads

    async def _refuse_without_delete_role(self, record_id: str, record: dict, user_id: str, transaction: str | None) -> dict | None:
        """A refusal unless the user holds a deleting role on the record (granted to them or to a source account they are linked to in the record's connector, or to
        a group, role or team that still exists and that either holds a USER permission on, as the access check reads membership); a role that cannot be read refuses."""
        user = await self.get_user_by_user_id(user_id, org_id=current_org_id(), transaction=transaction)
        if not user:
            return {"success": False, "code": 404, "reason": f"User not found: {user_id}"}
        user_key = user.get("id") or user.get("_key")
        rows = await self._drows("""/* pipeshub:graph.delete_record_roles */ WITH pr(coll, id) AS (SELECT 'users'::text, $3::text
              UNION SELECT l.to_coll, l.to_id FROM graph.edges l
                JOIN graph.nodes s ON s.org_id = l.org_id AND s.coll = l.to_coll AND s.id = l.to_id AND coalesce(s.doc->>'state', '') <> 'withdrawn'
                WHERE l.org_id = $1 AND l.coll = 'authenticatedAs' AND l.from_coll = 'users' AND l.from_id = $3
                AND l.to_coll = 'sourceAccounts' AND l.doc->>'connectorId' = $4)
            SELECT p.doc->>'role' AS role FROM graph.edges p
            WHERE p.org_id = $1 AND p.coll = 'permission' AND p.to_coll = 'records' AND p.to_id = $2
              AND ((EXISTS (SELECT 1 FROM pr WHERE pr.coll = p.from_coll AND pr.id = p.from_id) AND p.doc->>'type' = 'USER')
                OR (p.from_coll IN ('groups', 'roles', 'teams') AND EXISTS (SELECT 1 FROM graph.edges b JOIN pr ON pr.coll = b.from_coll AND pr.id = b.from_id
                    WHERE b.org_id = $1 AND b.coll = 'permission' AND b.to_coll = p.from_coll AND b.to_id = p.from_id
                    AND b.doc->>'type' = 'USER')
                  AND EXISTS (SELECT 1 FROM graph.nodes g WHERE g.org_id = $1 AND g.coll = p.from_coll AND g.id = p.from_id)))""", current_org_id(), record_id, user_key, record.get("connectorId") or "", transaction=transaction)
        if not may_delete(record.get("connectorName", ""), {r["role"] for r in rows}):
            return {"success": False, "code": 403, "reason": "User lacks permission to delete this record"}
        return None

    async def delete_record(
        self,
        record_id: str,
        user_id: str,
        org_id: str,
        transaction: str | None = None,
        *,
        soft_delete: bool = False,
        delete_source: DeleteSource = DeleteSource.USER,
    ) -> dict:
        """Main entry point for record deletion. KB records require OWNER or WRITER."""
        current_org_id()      # resolved before the try: a missing org raises, it is not a failed delete
        try:
            # Get record to determine connector type
            record = await self.get_document(record_id, CollectionNames.RECORDS.value, transaction)
            # A record in another org is reported exactly like a missing one so IDs can't be probed.
            if not org_id or not record or record.get(_ORG_FIELD) != org_id:
                return {
                    "success": False,
                    "code": 404,
                    "reason": f"Record not found: {record_id}"
                }

            connector_name = record.get("connectorName", "")
            origin = record.get("origin", "")

            # KB records: require OWNER or WRITER (retired roles read as READER)
            is_kb_record = (
                origin == OriginTypes.UPLOAD.value
                or connector_name == Connectors.KNOWLEDGE_BASE.value
            )
            if is_kb_record:
                kb_context = await self._get_kb_context_for_record(record_id, transaction)
                if not kb_context:
                    return {
                        "success": False,
                        "code": 404,
                        "reason": f"Knowledge base context not found for record {record_id}",
                    }
                user = await self.get_user_by_user_id(user_id, org_id=org_id, transaction=transaction)
                if not user:
                    return {
                        "success": False,
                        "code": 404,
                        "reason": f"User not found: {user_id}",
                    }
                user_key = user.get("id") or user.get("_key")
                user_role = await self.get_user_kb_permission(
                    kb_context.get("kb_id"), user_key, transaction
                )
                if user_role not in ["OWNER", "WRITER"]:
                    return {
                        "success": False,
                        "code": 403,
                        "reason": "User lacks permission to delete records",
                    }
                # A folder goes with its contents; deleting only the folder would
                # strand them without a hierarchy parent.
                if soft_delete:
                    result = await self.soft_delete_records(
                        [record_id],
                        record.get("connectorId") or "",
                        delete_source=DeleteSource(delete_source).value,
                        batch_id=str(uuid.uuid4()),
                        deleted_by_user_id=user_key if DeleteSource(delete_source) is DeleteSource.USER else None,
                        transaction=transaction,
                    )
                    return soft_delete_request_result(record_id, record, result)
                cascade = await self.delete_records_recursive(
                    [record_id], record.get("connectorId"), transaction=transaction,
                )
                if not cascade.get("success") or not cascade.get("successfully_deleted"):
                    return {
                        "success": False,
                        "code": cascade.get("code", 500),
                        "reason": cascade.get("reason") or f"Record {record_id} could not be deleted",
                    }
                return {
                    "success": True,
                    "record_id": record_id,
                    "message": "Record deleted successfully",
                    "eventData": cascade.get("eventData"),
                    "connectorId": record.get("connectorId"),
                    "orgId": record.get(_ORG_FIELD),
                    "isKb": True,
                }

            # A user's request needs a deleting role; a connector's own delete (a sync removing what the source removed) is not a user's.
            if DeleteSource(delete_source) is DeleteSource.USER and (refusal := await self._refuse_without_delete_role(record_id, record, user_id, transaction)):
                return refusal

            if soft_delete:
                deleted_by = None
                if DeleteSource(delete_source) is DeleteSource.USER:
                    deleter = await self.get_user_by_user_id(user_id, org_id=org_id, transaction=transaction) or {}
                    deleted_by = deleter.get("id") or deleter.get("_key")
                # What the hard delete removes: the record and its direct attachments, as on
                # ArangoDB. One statement marks them all with one batch, so a restore of the
                # mail brings its attachments back with it.
                trash_ids = [record_id]
                if is_live_record(record):
                    trash_ids += await self._direct_attachment_ids(record_id, org_id, transaction)
                result = await self.soft_delete_records(
                    trash_ids,
                    record.get("connectorId") or "",
                    delete_source=DeleteSource(delete_source).value,
                    batch_id=str(uuid.uuid4()),
                    deleted_by_user_id=deleted_by,
                    follow=(),
                    transaction=transaction,
                )
                return soft_delete_request_result(record_id, record, result)

            # Get file record for event publishing before deletion
            file_record = None
            try:
                file_record = await self.get_document(record_id, CollectionNames.FILES.value, transaction)
            except Exception as e:
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.DEBUG,
                                        op="delete_record", step="file_record_read", record_id=record_id)

            # A mail's attachments go with it, as on ArangoDB: left behind, they stay
            # searchable with nothing left to clean up their vectors.
            attachment_ids, attachment_payloads = await self._attachments_to_delete(
                record_id, org_id, transaction
            )
            taxonomy_refs = await deleted_record_taxonomy_refs(self, [record], self.logger, transaction=transaction)

            # Create event payload for router to publish
            event_data = None
            try:
                payload = await self._create_deleted_record_event_payload(record, file_record)
                if payload:
                    connector_name = record.get("connectorName", "")
                    origin = record.get("origin", "")

                    # Set connector and origin info
                    if connector_name:
                        payload["connectorName"] = connector_name
                    if origin:
                        payload["origin"] = origin
                    if refs := taxonomy_refs.get(record_id):
                        payload["taxonomyRefs"] = refs

                    event_data = {
                        "eventType": "deleteRecord",
                        "topic": "record-events",
                        "payload": payload,
                        "payloads": [payload, *attachment_payloads],
                    }
            except Exception as e:
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                        op="delete_record", step="deletion_event_payload")
                event_data = None

            # The record and its blocks (joined by field, not by an edge, so the sweep misses them) go together or not at all.
            txn = transaction or await self.begin_transaction([], [])
            try:
                await self._delete_records_with_their_types([*attachment_ids, record_id], txn)
                await self.delete_blocks_for_records([*attachment_ids, record_id], transaction=txn)
            except BaseException:
                if txn != transaction:
                    await self.rollback_transaction(txn)
                raise
            if txn != transaction:
                await self.commit_transaction(txn)
            # Their children are left without a parent: the connector's scopes no longer describe its tree.
            if record.get("connectorId"):
                try:
                    await self.kh_scope_mark_changed(record["connectorId"])
                except Exception as e:
                    error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                            op="delete_record", step="kh_scope_mark_changed",
                                            connector_id=record["connectorId"])

            return {
                "success": True,
                "record_id": record_id,
                "message": "Record deleted successfully",
                "attachments_deleted": len(attachment_ids),
                "eventData": event_data,
                # Lets the caller invalidate the right cache entry without
                # re-reading the record it just deleted.
                "connectorId": record.get("connectorId"),
                "orgId": record.get(_ORG_FIELD),
                "isKb": is_kb_record,
            }

        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_record", record_id=record_id)
            return {
                "success": False,
                "code": 500,
                "reason": f"Record deletion failed: {e}"
            }

    async def delete_record_by_external_id(
        self,
        connector_id: str,
        external_id: str,
        user_id: str,
        transaction: str | None = None,
        *,
        soft_delete: bool = False,
    ) -> dict | None:
        """Delete a record by external ID; ``soft_delete`` trashes, as a CONNECTOR delete, what the hard delete removes."""
        current_org_id()      # resolved before the try: a missing org raises, it is not a failed delete
        try:
            record = await self.get_record_by_external_id(
                connector_id,
                external_id,
                transaction,
                visibility=RecordVisibility.LIVE if soft_delete else RecordVisibility.ALL,
            )
            if not record:
                self.logger.warning(f"Record {external_id} not found for connector {connector_id}")
                return None

            if soft_delete:
                return await self.delete_record(
                    record.id, user_id, record.org_id, transaction,
                    soft_delete=True, delete_source=DeleteSource.CONNECTOR,
                )
            result = await self.delete_record(record.id, user_id, record.org_id, transaction, delete_source=DeleteSource.CONNECTOR)
            # Raised, as on ArangoDB, so the caller's transaction rolls back.
            if not result.get("success"):
                raise Exception(f"Deletion failed: {result.get('reason', 'Unknown error')}")
            return result

        except Exception:
            raise

    async def collect_connector_entities(self, connector_id: str, transaction: str | None = None, *, include_virtual_record_ids: bool = False) -> dict:
        """The ids of a connector's records, record groups, roles and groups."""
        rows = await self._drows("""/* pipeshub:graph.records_collect_connector_entities */ SELECT coll, array_agg(id) AS ids,
              CASE WHEN coll = 'records' THEN array_agg(DISTINCT doc->>'virtualRecordId') FILTER (WHERE doc->>'virtualRecordId' IS NOT NULL) END AS vrids
            FROM graph.nodes WHERE org_id = $1 AND coll IN ('records', 'recordGroups', 'roles', 'groups') AND doc->>'connectorId' = $2 GROUP BY coll""",
                                current_org_id(), connector_id, transaction=transaction)
        by = {r["coll"]: r for r in rows}
        ids = {c: list(by[c]["ids"]) if c in by else [] for c in ("records", "recordGroups", "roles", "groups")}
        return {"record_keys": ids["records"], "record_ids": ids["records"],
                "virtual_record_ids": list(by["records"]["vrids"] or []) if include_virtual_record_ids and "records" in by else [],
                "record_group_keys": ids["recordGroups"], "role_keys": ids["roles"], "group_keys": ids["groups"],
                "all_node_ids": [f"records/{i}" for i in ids["records"]] + [f"recordGroups/{i}" for i in ids["recordGroups"]]
                                + [f"roles/{i}" for i in ids["roles"]] + [f"groups/{i}" for i in ids["groups"]] + [f"apps/{connector_id}"]}

    async def _delete_all_edges_for_nodes(self, transaction: str, node_ids: list[str], edge_collections: list[str]) -> tuple[int, list[str]]:
        """Delete the edges of the given collections around ``'<coll>/<key>'`` nodes: all or none. (count, collections that failed)."""
        org = current_org_id()
        if not node_ids or not edge_collections:
            return (0, [])
        try:
            n = await self._q(lambda tx: _sweep_edges(tx, org, list(edge_collections), node_ids), transaction or None, write=True)
            return (n, [])
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="_delete_all_edges_for_nodes")
            return (0, list(edge_collections))

    async def delete_edges_of_nodes(self, node_ids: list[str], edge_collections: list[str], *, transaction: str | None = None) -> tuple[int, list[str]]:
        """See :meth:`IGraphDBProvider.delete_edges_of_nodes`: all or none."""
        return await self._delete_all_edges_for_nodes(transaction or "", node_ids, edge_collections)

    async def delete_access_edges_of_missing_records(self, record_ids: list[str], *, transaction: str | None = None) -> int:
        """See :meth:`IGraphDBProvider.delete_access_edges_of_missing_records`."""
        org = current_org_id()
        if not record_ids:
            return 0
        args = (org, record_ids, list(RECORD_ACCESS_EDGE_COLLECTIONS))

        async def go(tx: Tx) -> int:
            # The rows first, in a statement of its own: a writer that is making a record and its grants commits before this goes on, and
            # the delete below then sees the record. In one statement the record would be looked for before that wait.
            # The rows go in the order the record delete locks them in (``_remove_records``).
            await tx.execute("""/* pipeshub:graph.lock_access_edges_of_missing_records */ SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($3::text[])
                AND ((from_id = ANY($2::text[]) AND from_coll = 'records') OR (to_id = ANY($2::text[]) AND to_coll = 'records'))
                ORDER BY coll, from_coll, from_id, to_coll, to_id, ekey FOR UPDATE""", *args)
            # from_id/to_id = ANY(the ids) bounds each read to its index range; ``gone`` only narrows it.
            return await tx.fetchval("""/* pipeshub:graph.delete_access_edges_of_missing_records */ WITH gone AS MATERIALIZED (
                  SELECT k.id FROM unnest($2::text[]) k(id) WHERE NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = k.id)),
                f AS (DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($3::text[]) AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])
                  AND e.from_id IN (SELECT id FROM gone) RETURNING 1),
                t AS (DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($3::text[]) AND e.to_coll = 'records' AND e.to_id = ANY($2::text[])
                  AND e.to_id IN (SELECT id FROM gone) RETURNING 1)
                SELECT (SELECT count(*) FROM f) + (SELECT count(*) FROM t)""", *args)
        return await self._q(go, transaction, write=True)

    async def delete_dangling_edges(self, *, after: list[str] | None, limit: int, older_than_ms: int, dry_run: bool) -> dict[str, Any]:
        """See :meth:`IGraphDBProvider.delete_dangling_edges`: the bound org's partition (``graph.edges`` has no foreign key), one statement per page
        in primary-key order; ``after`` is ``[collection, from_id, from_coll, to_id, to_coll, ekey]``."""
        org = current_org_id()

        async def go(tx: Tx) -> dict[str, Any]:
            cur = list(after) if after else [await tx.fetchval("/* pipeshub:graph.dangling_edges_first */ SELECT min(coll) FROM graph.edges WHERE org_id = $1", org),
                                             "", "", "", "", ""]
            if cur[0] is None:
                return {"examined": 0, "deleted": [], "next": None, "store_wide": False}
            rows = await tx.fetch("""/* pipeshub:graph.delete_dangling_edges */ WITH page AS (
                  SELECT e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey, e.doc FROM graph.edges e
                  WHERE e.org_id = $1 AND e.coll = $2 AND (e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey) > ($3, $4, $5, $6, $7)
                  ORDER BY e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey LIMIT $8),
                marked AS (SELECT p.*, ((NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = p.from_coll AND n.id = p.from_id)
                      OR NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = p.to_coll AND n.id = p.to_id))
                    AND coalesce(CASE WHEN jsonb_typeof(p.doc->'updatedAtTimestamp') = 'number' THEN (p.doc->>'updatedAtTimestamp')::numeric END,
                                 CASE WHEN jsonb_typeof(p.doc->'createdAtTimestamp') = 'number' THEN (p.doc->>'createdAtTimestamp')::numeric END, 0) <= $9) AS gone
                  FROM page p),
                d AS (DELETE FROM graph.edges e USING marked x WHERE x.gone AND NOT $10::bool AND e.org_id = $1 AND e.coll = $2 AND e.from_id = x.from_id
                  AND e.from_coll = x.from_coll AND e.to_id = x.to_id AND e.to_coll = x.to_coll AND e.ekey = x.ekey RETURNING 1)
                SELECT m.from_id, m.from_coll, m.to_id, m.to_coll, m.ekey, m.gone FROM marked m
                ORDER BY m.from_id, m.from_coll, m.to_id, m.to_coll, m.ekey""", org, *cur, limit, older_than_ms, dry_run)
            coll = cur[0]
            deleted = [f"{coll}:{r['from_coll']}/{r['from_id']}->{r['to_coll']}/{r['to_id']}" for r in rows if r["gone"]]
            if len(rows) >= limit:
                last = rows[-1]
                nxt = [coll, last["from_id"], last["from_coll"], last["to_id"], last["to_coll"], last["ekey"]]
            else:
                following = await tx.fetchval("/* pipeshub:graph.dangling_edges_next */ SELECT min(coll) FROM graph.edges WHERE org_id = $1 AND coll > $2", org, coll)
                nxt = [following, "", "", "", "", ""] if following else None
            return {"examined": len(rows), "deleted": deleted, "next": nxt, "store_wide": False}
        return await self._q(go, None, write=True)


    # ---- deleting a connector instance (or a collection) with everything it holds ---------------------------------------------------
    async def delete_connector_instance(self, connector_id: str, org_id: str, transaction: str | None = None) -> dict[str, Any]:
        """Deletes the connector (or collection) and everything of it: its records with their type documents and blocks, record groups, roles, user groups, sync
        points, stage states, the agent knowledge that names it, its authenticated-as links, the taxonomy nodes only its records linked, and the app with every
        edge around it. Nothing of another connector or org is touched. The answer names what the vector cleanup needs (virtual record ids only when the app
        cannot be cleaned by membership; the record group ids).

        In a caller's transaction it is all or nothing (a failure rolls back to a savepoint). Without one it runs in batches, each its own transaction, so a connector
        of millions of records holds no lock for long and no statement outlasts the limit: the grants on the app go first (nobody can open what is left), the app goes
        last, and a failure answers ``success: False`` with the connector still there for a retry to finish. The ids the cleanup needs are stashed in the transaction
        that removes what they name, so the retry's answer names everything the connector had."""
        org = current_org_id()
        if org_id != org:
            return {"success": False, "error": f"Connector instance {connector_id} not found"}
        try:
            if transaction is None:
                result = await _delete_in_batches(self._q, org, connector_id, self.logger)
            else:
                result = await self._q(lambda tx: _delete_connector_atomically(tx, org, connector_id, savepoint=True), transaction, write=True)
        except _PartlyDeletedError as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_connector_instance", connector_id=connector_id, partial=True)
            return {"success": False, "partial": True, "error_class": error_class.classify_error(e), "error": f"Failed to delete connector instance: {e.__cause__}"}
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_connector_instance", connector_id=connector_id)
            return {"success": False, "error": f"Failed to delete connector instance: {e}"}
        if result.get("success"):
            try:
                await self.kh_scope_forget(connector_id)
            except Exception as e:
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                        op="delete_connector_instance", step="kh_scope_drop", connector_id=connector_id)
        return result

    async def sweep_deleted_connector_writes(self, connector_id: str, record_group_ids: Sequence[str] = ()) -> tuple[int, int]:
        """See the interface. The code-link writer checks that both ends exist but does not lock them, and no foreign key ties an edge to its
        nodes, so a link whose statement still saw the block can commit after this pass removed the block and its edges: the links of
        ``record_group_ids`` are removed and counted too. Each batch commits on its own: the pass runs after the delete, outside any transaction."""
        org = current_org_id()
        groups = list(dict.fromkeys(g for g in record_group_ids if g))
        removed = left = 0
        for coll in _LATE_WRITE_COLLS:
            after: str | None = ""
            while after is not None:
                after, n = await self._q(lambda tx: _node_batch(tx, org, connector_id, coll, after, stash=False), None, write=True, custom_plan=True)      # noqa: B023
                removed += n
        while groups:
            n = await self._q(lambda tx: _remove_group_links_batch(tx, org, groups), None, write=True, custom_plan=True)
            removed += n
            if n < _CHUNK:
                break
        for coll in _LATE_WRITE_COLLS:
            after = ""
            while after is not None:
                ids, after = await self._q(lambda tx: _named_page(tx, org, coll, connector_id, after), None, custom_plan=True)      # noqa: B023
                left += len(ids)
        if groups:
            left += int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.late_write_links_left */ SELECT count(*) FROM graph.edges
                WHERE org_id = $1 AND coll = ANY($2::text[]) AND doc->>'recordGroupId' = ANY($3::text[])""", org, list(_LATE_LINK_COLLS), groups), None, custom_plan=True) or 0)
        return removed, left

    # ---- the orphan sweep ------------------------------------------------------------------------------------------------------------------------------

    async def delete_org_data_page(self, org_id: str, budget: int) -> int:
        """See the interface. The graph is partitioned by org, so every node of the bound org's partition goes, with every edge around it, the org
        node last; then the edges no node holds any more, and the record status rows that outlived their record. While nodes are left the answer counts
        nodes; once only stray edges are left it counts those edges, and then those rows, so it is 0 only when the partition is empty."""
        org = current_org_id()
        if not org_id or org_id != org:
            raise ValueError("delete_org_data_page erases the bound org only")
        orgs = CollectionNames.ORGS.value
        limit = max(1, int(budget))

        async def go(tx: Tx) -> int:
            await _purge_scope(tx, org, SCOPE_ORG, None)
            if (gone := await ingest_rows.erase_org_page(tx, org, limit)):     # the rows beside the graph, counted with its nodes
                return gone
            rows = await tx.fetch("""/* pipeshub:graph.org_erase_page */ SELECT coll, id FROM graph.nodes WHERE org_id = $1
                AND NOT (coll = $2 AND id = $1) ORDER BY coll, id LIMIT $3""", org, orgs, limit)
            if not rows:
                rows = await tx.fetch("/* pipeshub:graph.org_erase_org_node */ SELECT coll, id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $1", org, orgs)
            by_coll: dict[str, list[str]] = {}
            for r in rows:
                by_coll.setdefault(r["coll"], []).append(r["id"])
            removed = 0
            for coll, keys in by_coll.items():
                removed += int(await _remove_nodes(tx, org, coll, keys) or 0)
            if not removed:
                removed = int(await tx.fetchval("""/* pipeshub:graph.org_erase_edges */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1
                    AND (coll, from_id, from_coll, to_id, to_coll, ekey) IN (SELECT coll, from_id, from_coll, to_id, to_coll, ekey FROM graph.edges
                    WHERE org_id = $1 LIMIT $2) RETURNING 1) SELECT count(*) FROM d""", org, limit) or 0)
            if not removed:
                removed = await record_status.erase_page(tx, org, limit)
            if not removed:
                # the org is gone, and its vectors with it (org_purge): nothing is left for a reader of its rows to drop
                await tx.execute("/* pipeshub:graph.deletion_log_purge */ DELETE FROM graph.deletion_log WHERE org_id = $1", org)
            return removed
        return await self._q(go, None, write=True)

    async def read_deletion_log(self, org_id: str, *, since_ms: int, limit: int,
                                after_row: str | None = None) -> list[dict[str, Any]]:
        """See the interface: keyset on ``deletion_log_at`` (org_id, deleted_at, id); ``rowId`` is the row's identity."""
        org = current_org_id()
        if org_id != org:
            raise ValueError("read_deletion_log reads the bound org only")
        try:
            after = None if after_row is None else int(after_row)
        except ValueError:
            raise ValueError("read_deletion_log takes a rowId this store handed out") from None
        rows = await self._drows("""/* pipeshub:graph.deletion_log_read */ SELECT id, scope, coll, connector_id, node_id, deleted_at
            FROM graph.deletion_log WHERE org_id = $1 AND deleted_at >= $2 AND ($4::bigint IS NULL OR (deleted_at, id) > ($2, $4::bigint))
            ORDER BY deleted_at, id LIMIT $3""", org, int(since_ms), int(limit), after)
        return [{"orgId": org, "scope": r["scope"], "coll": r["coll"], "connectorId": r["connector_id"], "nodeId": r["node_id"],
                 "deletedAt": int(r["deleted_at"]), "rowId": str(r["id"])} for r in rows]

    async def log_scope_deletion(self, org_id: str, scope: str, connector_id: str | None = None,
                                 transaction: str | None = None) -> None:
        """See the interface. The row only: the per-node rows of the purge's own deletes are written by the trigger unless the purge
        runs through ``_purge_scope``."""
        org = current_org_id()
        if org_id != org:
            raise ValueError("log_scope_deletion writes the bound org only")
        if scope not in (SCOPE_CONNECTOR, SCOPE_ORG) or (scope == SCOPE_CONNECTOR and not connector_id):
            raise ValueError("log_scope_deletion takes a connector row with its connector, or an org row")
        if not attr_rev.ATTR_REV_WRITE:
            return
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.deletion_log_scope */ INSERT INTO graph.deletion_log
            (org_id, scope, connector_id, deleted_at) VALUES ($1, $2, $3, (extract(epoch FROM clock_timestamp()) * 1000)::bigint)""",
                                            org, scope, connector_id), transaction, write=True)

    async def trim_deletion_log(self, org_id: str, *, before_ms: int, limit: int) -> int:
        """See the interface: oldest first in the reader's order, through ``deletion_log_at``."""
        org = current_org_id()
        if org_id != org:
            raise ValueError("trim_deletion_log trims the bound org only")
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.deletion_log_trim */ WITH d AS (DELETE FROM graph.deletion_log
            WHERE org_id = $1 AND id IN (SELECT id FROM graph.deletion_log WHERE org_id = $1 AND deleted_at < $2 ORDER BY deleted_at, id LIMIT $3)
            RETURNING 1) SELECT count(*) FROM d""", org, int(before_ms), max(1, int(limit))), None, write=True) or 0)

    async def purge_deletion_log(self, org_id: str) -> int:
        """See the interface."""
        org = current_org_id()
        if org_id != org:
            raise ValueError("purge_deletion_log removes the bound org's rows only")
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.deletion_log_purge */ WITH d AS (DELETE FROM graph.deletion_log
            WHERE org_id = $1 RETURNING 1) SELECT count(*) FROM d""", org), None, write=True) or 0)

    async def count_org_nodes(self, org_id: str) -> int:
        """See the interface: the nodes left in the bound org's partition. Nodes and the custom sources' rows; the stray edges are
        ``delete_org_data_page``'s to remove, and it answers 0 only when none is left."""
        org = current_org_id()
        if not org_id or org_id != org:
            raise ValueError("count_org_nodes counts the bound org only")
        async def go(tx: Tx) -> int:
            nodes = await tx.fetchval("/* pipeshub:graph.org_nodes_left */ SELECT count(*) FROM graph.nodes WHERE org_id = $1", org)
            return int(nodes or 0) + await ingest_rows.count_org_rows(tx, org)
        return await self._q(go, None)
