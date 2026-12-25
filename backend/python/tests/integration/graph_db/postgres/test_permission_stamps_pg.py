"""The stamp graph of PostgreSQL and "Check someone's access" over it, held to what the tests of the other stores expect (``tests/permissions``)."""
from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import for_org
from app.services.graph_db.postgres import permission_stamps
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.permissions.errors import ViewerScopesUnavailable
from tests.permissions import (
    test_explain,
    test_stamp_graph_stores,
    test_subtree_query_real_graph,
)
from tests.permissions.graph import Graph, Namespace, compile_world
from tests.support import plan_gate

from .test_conformance import PgLayer, _hex, _props

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from tests.permissions.model import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


class _HexNamespace(Namespace):
    """The namespace with the org id as this store holds it, so the shared tests bind and ask for that org."""

    def __init__(self, prefix: str) -> None:
        super().__init__(prefix)
        self.org = self.org_node = _hex(self.org)


class StampLayer(PgLayer):
    async def _ns(self, world: World) -> Namespace:
        await super()._ns(world)
        return _HexNamespace(self._prefix[world])

    def _compiled(self, world: World) -> Graph:
        graph = self.shape(compile_world(world, self._prefix[world]))
        return {**graph, "nodes": [{**n, "props": _props(n["props"])} for n in graph["nodes"]]}

    async def admitted(self, world: World, viewer: str, node_ids: list[str]) -> set[str]:
        ns = await self._ns(world)
        with for_org(ns.org, job="permission-conformance"):
            found = await self._check(ns.id(viewer), ns.org, node_ids=[ns.id(n) for n in node_ids])
        return {ns.local(n) for n in found.node_ids - found.placeholder_ids}


@pytest.fixture
async def stamp_layer(pg_provider, pg_db) -> AsyncIterator[StampLayer]:
    layer = StampLayer(pg_provider, pg_db)
    yield layer
    await layer.release(list(layer._prefix))


SHARED = [f for m in (test_stamp_graph_stores, test_explain, test_subtree_query_real_graph) for n, f in sorted(vars(m).items())
          if n.startswith("test_") and inspect.iscoroutinefunction(f) and "graph_layers" in inspect.signature(f).parameters]


@pytest.mark.parametrize("check", SHARED, ids=lambda f: f.__name__)
async def test_postgres_meets_what_the_other_stores_are_held_to(check: Callable[..., Any], stamp_layer: StampLayer, monkeypatch: pytest.MonkeyPatch) -> None:
    if check not in vars(test_explain).values():      # `explain` has to work with the stamp graph refused, as in production
        monkeypatch.setattr(stamp_layer._provider, "permission_stamp_graph", stamp_layer._provider.explain_graph)
    more = {"monkeypatch": monkeypatch} if "monkeypatch" in inspect.signature(check).parameters else {}
    await check([stamp_layer], **more)


async def test_every_read_is_by_key_and_a_subtree_deeper_than_the_limit_is_refused(pg_provider, pg_db) -> None:
    org = "ab12" * 6
    ids = [f"stamp-{i:03d}" for i in range(202)]
    with for_org(org, job="test"):
        await pg_provider.batch_upsert_nodes([{"id": i, "orgId": org, "connectorId": "c", "virtualRecordId": f"v-{i}"} for i in ids], "records")
        await pg_provider.batch_create_edges([{"from_id": a, "from_collection": "records", "to_id": b, "to_collection": "records", "relationshipType": "PARENT_CHILD"}
                                              for a, b in zip(ids, ids[1:])], "nodeRelations")
        try:
            graph = pg_provider.explain_graph()
            with pytest.raises(ViewerScopesUnavailable):
                await graph.subtree_vrids(org, ids[:1])
            assert await graph.subtree_vrids(org, ids[1:2]) == [f"v-{i}" for i in ids[1:]]

            async def plans(tx) -> list[Any]:
                async with seeks(tx):
                    return [await tx.fetchval("EXPLAIN (FORMAT JSON) " + sql, org, *args) for sql, args in (
                        (permission_stamps.NODES, (ids[:3],)), (permission_stamps.START, (ids[:3],)), (permission_stamps.LEVEL, (["records"], ids[:1])))]
            for plan in await pg_db.run(plans):
                assert plan_gate.violations(plan, {"nodes": r"\bid = ", "edges": r"\b(to_id|from_id) >= "}) == []
        finally:
            async def wipe(tx) -> None:
                await tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org)
                await tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
            await pg_db.run(wipe, write=True)


async def test_explain_reads_nothing_without_an_org(stamp_layer: StampLayer) -> None:
    graph = stamp_layer._provider.explain_graph()
    for read in (graph.nodes("a" * 24, frozenset({"r1"})), graph.app("a" * 24, "c1")):
        with pytest.raises(ViewerScopesUnavailable):
            await read
