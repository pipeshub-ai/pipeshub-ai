"""Sixteen grant writers on one connector at once all commit and leave the grants of the same batches run one at a time: Neo4j, ArangoDB.

Each writer is a sync batch that takes the connector's grant lock (``common.grant_locks``, ``grant_writers_support``). On ArangoDB a lock held
by another transaction was refused at once and the whole batch ran again on its retry schedule: 7 of 16 batches of 50 records ran out of
attempts. A batch that began before the last holder committed also took the lock and wrote from its old snapshot (a grant made twice).
With structure tracking on and off. Also: writers whose first write replaces a record that already has grants, and replacers of one
record with ORG grants only (no grant the reaper counts). The PostgreSQL twin is ``postgres/test_grant_writers_one_connector_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from tests.integration.graph_db import grant_writers_support as gw
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

ARANGO_DB = "grant_writers_it"
WRITERS = 16
RECORDS_EACH = 50
logger = logging.getLogger("grant-writers-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


@pytest.mark.parametrize("tracking", [True, False], ids=["tracking-on", "tracking-off"])
async def test_sixteen_grant_writers_on_one_connector_all_commit_with_the_serial_grants(
    graph: Any, tracking: bool, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    if not tracking:
        monkeypatch.setattr(graph_data_store, "scope_fields_enabled", lambda: False)
    serial = await gw.run(graph, WRITERS, RECORDS_EACH, concurrent=False)
    together = await gw.run(graph, WRITERS, RECORDS_EACH, concurrent=True)
    assert serial.failures == []
    assert together.failures == [], f"{len(together.failures)} of {WRITERS} writers failed: {together.failures[:2]}"
    assert together.comparable() == serial.comparable()
    assert together.replaced_by_one_writer(), together.grants[together.world.replaced]


async def _together(graph: Any, w: gw.World, blocks: list) -> list[BaseException]:  # noqa: ANN401
    store = GraphDataStore(logger, graph)

    async def one(block: Any) -> None:  # noqa: ANN401
        with for_org(w.org, job="grant-writers"):
            await store.execute_in_transaction(block)
    return [d for d in await asyncio.gather(*(one(b) for b in blocks), return_exceptions=True) if isinstance(d, BaseException)]


async def test_writers_whose_first_write_replaces_a_granted_record_all_commit(graph: Any) -> None:  # noqa: ANN401
    """Every writer first replaces the grants of one record that already has some (a re-sync of a shared node), then grants its own
    records. Before the replace took its lock first, its delete met the edges another writer held and the batch ran out of attempts."""
    w = await gw.seed(graph, WRITERS, 2)
    rec = f"{w.conn}-pre"
    pair = {k: sorted({w.users[k % 5], w.users[(k + 2) % 5]}) for k in range(WRITERS)}

    def block(k: int) -> Any:  # noqa: ANN401
        async def run(tx: Any) -> None:  # noqa: ANN401
            await tx.replace_edges_to(rec, gw.R, [gw._grant(u, rec) for u in pair[k]], gw.P)
            for key in gw._records_of(w, k):
                await tx.batch_upsert_nodes([gw._record(key, 1, w)], gw.R)
                await tx.replace_edges_to(key, gw.R, [gw._grant(w.users[k % 5], key)], gw.P)
            await asyncio.sleep(0.2)      # a batch's length
        return run
    try:
        with for_org(w.org, job="grant-writers"):
            await graph.batch_upsert_nodes([gw._record(rec, 900, w)], gw.R)
            await graph.batch_create_edges([gw._grant(u, rec) for u in w.users[:3]], gw.P)
        failures = await _together(graph, w, [block(k) for k in range(WRITERS)])
        assert failures == [], f"{len(failures)} of {WRITERS} writers failed: {failures[:2]}"
        with for_org(w.org, job="grant-writers"):
            got = sorted(gw._holder(e) for e in await graph.get_edges_to_node(f"{gw.R}/{rec}", gw.P, raise_on_error=True))
        assert got in pair.values()
    finally:
        with for_org(w.org, job="grant-writers"):
            await graph.delete_edges_to(rec, gw.R, gw.P)
            await graph.delete_nodes([rec], gw.R)
        await gw.remove(graph, w)


@pytest.mark.parametrize("sets", [("org", "user"), ("org", "org")])
async def test_org_grant_replacers_take_turns(graph: Any, sets: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """Two writers replace the grants of one empty record at once, one or both with an ORG grant only (a grant the reaper does not count).
    With structure tracking off nothing else orders them; each must leave one writer's set, never both, never the ORG grant twice."""
    monkeypatch.setattr(graph_data_store, "scope_fields_enabled", lambda: False)
    w = await gw.seed(graph, 2, 1)
    rec = f"{w.conn}-empty"
    grants = {"org": [{**gw._grant(w.org, rec), "from_collection": "organizations", "type": "ORG"}], "user": [gw._grant(w.users[0], rec)]}

    def block(kind: str) -> Any:  # noqa: ANN401
        async def run(tx: Any) -> None:  # noqa: ANN401
            await tx.replace_edges_to(rec, gw.R, grants[kind], gw.P)
            await asyncio.sleep(0.05)
        return run
    try:
        with for_org(w.org, job="grant-writers"):
            await graph.batch_upsert_nodes([gw._record(rec, 900, w)], gw.R)
        for _ in range(5):
            failures = await _together(graph, w, [block(sets[0]), block(sets[1])])
            assert failures == []
            with for_org(w.org, job="grant-writers"):
                got = sorted(gw._holder(e) for e in await graph.get_edges_to_node(f"{gw.R}/{rec}", gw.P, raise_on_error=True))
            assert got in ([w.org], [w.users[0]]), got
    finally:
        with for_org(w.org, job="grant-writers"):
            await graph.delete_edges_to(rec, gw.R, gw.P)
            await graph.delete_nodes([rec], gw.R)
        await gw.remove(graph, w)


async def test_writers_of_a_connector_with_no_app_document_leave_the_serial_grants(graph: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """The connector's app document is gone while its records and grants stay: the writers lock the org's document instead, never nothing."""
    if "neo4j" in type(graph).__module__:
        pytest.skip("not applicable on neo4j: a relationship write locks its nodes there")
    # structure tracking writes the app's document, so with tracking on a batch of a connector with none is refused anyway
    monkeypatch.setattr(graph_data_store, "scope_fields_enabled", lambda: False)
    seed = gw.seed

    async def seed_without_app(provider: Any, writers: int, records_each: int) -> gw.World:  # noqa: ANN401
        w = await seed(provider, writers, records_each)
        await provider.http_client.execute_aql("FOR d IN apps FILTER d._key == @k REMOVE d IN apps", {"k": w.conn})
        return w
    monkeypatch.setattr(gw, "seed", seed_without_app)
    serial = await gw.run(graph, WRITERS, 10, concurrent=False)
    together = await gw.run(graph, WRITERS, 10, concurrent=True)
    assert serial.failures == [] and together.failures == [], together.failures[:2]
    assert together.comparable() == serial.comparable()
    assert together.replaced_by_one_writer(), together.grants[together.world.replaced]
