"""An app that opens every record (APP_LEVEL), read whole on a real Neo4j and ArangoDB, admits a non-member the walk down the hierarchy from
the app reaches as one set (``_app_reach``) and asks ``check_access`` of every other non-member: the answer equals the check record by
record, before and after an edge is removed and a record deleted, and the records the walk reaches are never handed to the check. World and
expectations: ``app_level_reach_support.py``; PostgreSQL: ``postgres/test_app_level_reach_set_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.arango import arango_http_provider
from app.services.graph_db.neo4j import neo4j_provider
from tests.integration.real_graph import (
    ARANGO_PASSWORD,
    NEO4J_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.permissions.graph import Namespace
from tests.permissions.layers import (
    GraphCheckLayer,
    arango_layer,
    neo4j_layer,
    world_org,
)
from tests.support import it_backends

from .app_level_reach_support import DELETED_AT_SOURCE, VIEWER, findings, records, world

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "app_level_reach_it"
logger = logging.getLogger("app-level-reach-it")


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, GraphCheckLayer]]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
            layer = neo4j_layer(provider, {"uri": it_backends.endpoint("NEO4J_IT_URI"), "username": "neo4j", "password": NEO4J_PASSWORD,
                                           "database": "neo4j"})
        else:
            provider = await connect_arango(logger, ARANGO_DB)
            layer = arango_layer(provider, {"url": it_backends.endpoint("ARANGO_IT_URL"), "username": "root", "password": ARANGO_PASSWORD,
                                            "db": ARANGO_DB})
    except Exception as exc:
        backend_unavailable(request.param, exc)
    # every non-member is enough to read the hierarchy as a set: the world is small
    monkeypatch.setattr(neo4j_provider if request.param == "neo4j" else arango_http_provider, "_APP_REACH_MIN", 1)
    try:
        yield provider, layer
    finally:
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            await disconnect()


async def test_a_whole_read_admits_what_the_walk_from_the_app_reaches_and_asks_the_rest(store: tuple[Any, GraphCheckLayer]) -> None:
    provider, layer = store
    w = world()
    await layer.preload([w])
    ns = Namespace(layer._prefix[w])
    found: list[str] = []
    try:
        assert await provider.update_node(ns.id(DELETED_AT_SOURCE), "recordGroups", {"isDeletedAtSource": True})
        for changed in (False, True):
            if changed:
                assert await provider.delete_edge(ns.id("S"), "recordGroups", ns.id("rev"), "records", "nodeRelations")
                assert await provider.update_node(ns.id("gone"), "records", {"isDeleted": True})
            handed: list[str] = []
            real = provider.check_access

            async def counted(*a: Any, real: Any = real, handed: list[str] = handed, **k: Any) -> Any:  # noqa: ANN401
                handed.extend(ns.local(i) for i in k.get("node_ids") or ())
                return await real(*a, **k)

            provider.check_access = counted
            try:
                with world_org(ns):
                    ids = await provider.get_accessible_virtual_record_ids(ns.id(VIEWER), ns.org, raise_on_error=True)
                    copies = await provider.get_accessible_virtual_record_copies(ns.id(VIEWER), ns.org)
            finally:
                del provider.check_access
            admitted = await layer.admitted(w, VIEWER, records(w))
            for read, got in (("ids", ids), ("copies", {v: rs[0] for v, rs in copies.items()})):
                local = {ns.local(v): ns.local(r) for v, r in got.items()}
                found += [f"{'after' if changed else 'before'} the change, {read}: {f}" for f in findings(local, admitted, handed, changed=changed)]
        assert not found, "\n".join(found)
    finally:
        await layer.release([w])


async def test_a_record_moved_after_the_set_is_read_is_not_admitted_by_it(store: tuple[Any, GraphCheckLayer], monkeypatch: pytest.MonkeyPatch) -> None:
    """The set is read from the parents on the page and the walk from the App, in other statements. ``rev`` is moved from under S (which the
    walk reaches) to under Z (which it does not) right after the walk is read and before anything is admitted: it must not be admitted by the
    set, and check_access, asked about it, denies it."""
    provider, layer = store
    w = world()
    await layer.preload([w])
    ns = Namespace(layer._prefix[w])
    moved: list[bool] = []
    edge = next(e for e in layer._compiled(w)["edges"] if e["type"] == "NODE_RELATION" and e["from"] == ns.id("S") and e["to"] == ns.id("rev"))

    async def move() -> None:
        if not moved:
            assert await provider.delete_edge(ns.id("S"), "recordGroups", ns.id("rev"), "records", "nodeRelations")
            assert await provider.batch_create_edges([{"from_id": ns.id("Z"), "from_collection": "recordGroups", "to_id": ns.id("rev"),
                                                      "to_collection": "records", **edge["props"]}], "nodeRelations")
            moved.append(True)

    if hasattr(provider, "client"):      # Neo4j: the walk from the App is read through walk_inheritance
        real_walk = neo4j_provider.walk_inheritance

        async def walk_then_move(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            walked = await real_walk(*a, **k)
            await move()
            return walked
        monkeypatch.setattr(neo4j_provider, "walk_inheritance", walk_then_move)
    else:
        real_reach = provider._app_reach

        async def reach_then_move(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            reach = await real_reach(*a, **k)
            await move()
            return reach
        monkeypatch.setattr(provider, "_app_reach", reach_then_move)
    handed: list[str] = []
    real = provider.check_access

    async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        handed.extend(ns.local(i) for i in k.get("node_ids") or ())
        return await real(*a, **k)

    monkeypatch.setattr(provider, "check_access", counted)
    try:
        with world_org(ns):
            ids = await provider.get_accessible_virtual_record_ids(ns.id(VIEWER), ns.org, raise_on_error=True)
        monkeypatch.setattr(provider, "check_access", real)
        assert moved == [True]
        assert "rev" not in {ns.local(r) for r in ids.values()}
        assert "rev" in handed and "rev" not in await layer.admitted(w, VIEWER, ["rev"])
        assert {"inS", "f", "att"} <= {ns.local(r) for r in ids.values()}      # the set still admits what the walk reaches now
    finally:
        await layer.release([w])


@pytest.mark.parametrize("store", ["neo4j"], indirect=True)  # ArangoDB sends AQL: nothing of the ids read exists there
async def test_the_read_of_an_app_sends_no_id_function_and_pages_as_before(store: tuple[Any, GraphCheckLayer]) -> None:
    """The walk from the App and the pages of its records stay on the statements they were written with: no ``id()``, which the connector walk's
    ids read uses (a paged parent there). Pages of three, so the App's four hierarchy children are paged."""
    from app.services.graph_db.common.inheritance_walk import WalkBounds

    provider, layer = store
    w = world()
    await layer.preload([w])
    ns = Namespace(layer._prefix[w])
    sent: list[str] = []
    run = provider.client.execute_query

    async def spy(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        sent.append(query)
        return await run(query, *a, **k)

    provider.client.execute_query = spy
    provider._enumeration_bounds = WalkBounds(frontier_chunk=1000, child_page=3)
    try:
        with world_org(ns):
            ids = await provider.get_accessible_virtual_record_ids(ns.id(VIEWER), ns.org, raise_on_error=True)
        admitted = await layer.admitted(w, VIEWER, records(w))
        local = {ns.local(v): ns.local(r) for v, r in ids.items()}
        assert local == {f"v-{r}": r for r in admitted}  # what check_access admits, whichever way the records were asked
    finally:
        del provider.client.execute_query
        vars(provider).pop("_enumeration_bounds", None)
        await layer.release([w])
    uses_id = re.compile(r"(?<![A-Za-z])id\(")
    assert uses_id.search(neo4j_provider._CYPHER_WALK_CHILD_IDS) and uses_id.search(neo4j_provider._CYPHER_WALK_BY_ID), "the check cannot see id()"
    assert [q for q in sent if "LIMIT $page" in q and "$after" in q], "no page of the app's records or of the walk from the app was read"
    assert not [q for q in sent if uses_id.search(q)], "a statement of the App's read uses id()"
