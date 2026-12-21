"""A knowledge base in ``exclude_app_ids`` gives none of its records to search, on Neo4j and ArangoDB, as on PostgreSQL.

The user holds a READER grant on three knowledge bases: one directly, one through a team, and a third directly. The first two
are excluded. Every read of the records the user may search leaves their records out, even when the search names them, and
still returns the third: the map of ids, the copies, the record filter's read, and on Neo4j the read through the per-knowledge
base cache. With nothing excluded all three are returned.

PostgreSQL pins the same rule in ``postgres/test_grants_records.py`` (``test_the_scope_filters_narrow_and_never_widen``).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.services.cache.interface import NoopAccessibleRecordsCache
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

C = CollectionNames


class _PassThroughCache(NoopAccessibleRecordsCache):
    """An enabled cache that stores nothing, so the provider takes its cached path and every read reaches the store."""

    @property
    def enabled(self) -> bool:
        return True


def _edge(src: str, src_coll: str, dst: str, dst_coll: str, now: int, **extra: object) -> dict:
    return {"from_id": src, "from_collection": src_coll, "to_id": dst, "to_collection": dst_coll,
            "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}


async def build(graph: object, org_id: str, cleanup: contextlib.AsyncExitStack) -> dict:
    """Three knowledge bases with one indexed upload each, and a user who reads them (directly, through a team, directly)."""
    run, now = uuid.uuid4().hex[:8], get_epoch_timestamp_in_ms()
    kbs = {name: f"kb-{name}-{run}" for name in ("direct", "team", "kept")}
    docs = {name: f"doc-{name}-{run}" for name in kbs}
    vrids = {name: f"vr-{name}-{run}" for name in kbs}
    user_key, uid, team = f"u-{run}", f"uid-{run}", f"team-{run}"

    async def remove() -> None:
        for keys, collection in ((list(kbs.values()), C.APPS.value), (list(docs.values()), C.RECORDS.value), ([team], C.TEAMS.value),
                                 ([user_key], C.USERS.value), ([org_id], C.ORGS.value)):
            with contextlib.suppress(Exception):
                await graph.delete_nodes_and_edges(keys, collection)
    cleanup.push_async_callback(remove)

    assert await graph.batch_upsert_nodes(
        [{"id": org_id, "accountType": "individual", "isActive": True, "name": "kb exclusion"}], collection=C.ORGS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": user_key, "userId": uid, "orgId": org_id, "email": f"{uid}@example.com", "fullName": "reader", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=C.USERS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": kb, "orgId": org_id, "name": kb, "type": Connectors.KNOWLEDGE_BASE.value, "appGroup": "Local Storage",
          "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now} for kb in kbs.values()],
        collection=C.APPS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": team, "name": f"team {run}", "orgId": org_id, "createdBy": user_key,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=C.TEAMS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": docs[n], "orgId": org_id, "recordName": "doc.txt", "externalRecordId": f"ext-{docs[n]}", "recordType": "FILE",
          "origin": "UPLOAD", "connectorId": kbs[n], "connectorName": Connectors.KNOWLEDGE_BASE.value, "mimeType": "text/plain",
          "virtualRecordId": vrids[n], "indexingStatus": "COMPLETED", "isDeleted": False, "createdAtTimestamp": now,
          "updatedAtTimestamp": now} for n in kbs], collection=C.RECORDS.value)
    assert await graph.batch_create_edges(
        [_edge(user_key, C.USERS.value, org_id, C.ORGS.value, now, entityType="ORGANIZATION"),
         *(_edge(docs[n], C.RECORDS.value, kbs[n], C.APPS.value, now, entityType="KB") for n in kbs)],
        collection=C.BELONGS_TO.value)
    assert await graph.batch_create_edges([
        _edge(user_key, C.USERS.value, kbs["direct"], C.APPS.value, now, type="USER", role="READER"),
        _edge(user_key, C.USERS.value, team, C.TEAMS.value, now, type="USER", role="READER"),
        _edge(team, C.TEAMS.value, kbs["team"], C.APPS.value, now, type="TEAM"),
        _edge(user_key, C.USERS.value, kbs["kept"], C.APPS.value, now, type="USER", role="READER"),
    ], collection=C.PERMISSION.value)
    return {"graph": graph, "org": org_id, "uid": uid, "kbs": kbs, "docs": docs, "vrids": vrids}


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict]:
    from tests.integration.graph_db.postgres.pg_support import OrgBound
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    log = logging.getLogger("kb-excluded-apps-it")
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j" else connect_arango(log, "kb_excluded_apps_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        org = f"org-kbx-{uuid.uuid4().hex[:10]}"
        w = await build(OrgBound(graph, org), org, cleanup)
        yield {**w, "provider": graph}


def _off(w: dict) -> frozenset[str]:
    return frozenset({w["kbs"]["direct"], w["kbs"]["team"]})


@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped", "named"])
async def test_an_excluded_knowledge_base_gives_no_records(world: dict, scoped: bool) -> None:
    g, docs, vrids, kbs = world["graph"], world["docs"], world["vrids"], world["kbs"]
    filters = {"kb": list(kbs.values())} if scoped else None
    kept = {vrids["kept"]: docs["kept"]}
    # With nothing excluded the user reads all three, so what the exclusion leaves out is its doing.
    assert await g.get_accessible_virtual_record_ids(world["uid"], world["org"], filters, raise_on_error=True) == {
        vrids[n]: docs[n] for n in docs}
    assert await g.get_accessible_virtual_record_ids(
        world["uid"], world["org"], filters, raise_on_error=True, exclude_app_ids=_off(world)) == kept
    copies = await g.get_accessible_virtual_record_copies(world["uid"], world["org"], filters, exclude_app_ids=_off(world))
    assert {v: tuple(r) for v, r in copies.items()} == {vrids["kept"]: (docs["kept"],)}


async def test_the_record_filter_leaves_an_excluded_knowledge_base_out(world: dict) -> None:
    g, vrids, kbs = world["graph"], world["vrids"], world["kbs"]
    got = await g.record_filter_readable(world["uid"], world["org"], connector_ids=list(kbs.values()), filters=None,
                                         time_range=None, exclude_app_ids=_off(world), ceiling=100)
    assert got == ([vrids["kept"]], True)


# Only the Neo4j provider reads knowledge bases through the accessible-records cache.
@pytest.mark.parametrize("world", ["neo4j"], indirect=True)
@pytest.mark.parametrize("scoped", [False, True], ids=["unscoped", "named"])
async def test_the_cached_read_leaves_an_excluded_knowledge_base_out(world: dict, scoped: bool) -> None:
    world["provider"].accessible_records_cache = _PassThroughCache()
    g, docs, vrids, kbs = world["graph"], world["docs"], world["vrids"], world["kbs"]
    filters = {"kb": list(kbs.values())} if scoped else None
    assert await g.get_accessible_virtual_record_ids(
        world["uid"], world["org"], filters, raise_on_error=True, exclude_app_ids=_off(world)) == {vrids["kept"]: docs["kept"]}
