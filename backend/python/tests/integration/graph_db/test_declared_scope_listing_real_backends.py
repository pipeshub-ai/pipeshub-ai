"""The search listing names what check_access's declared arm admits, on a real Neo4j and a real ArangoDB.

check_access admits a record that belongs to a group at or below a live RECORD_GROUP_LEVEL group of its connector when the user is
granted that group or the walk from the App reaches it, whether or not an inheritance edge leads to the record. The listing
(``get_accessible_virtual_record_ids``, ``get_accessible_virtual_record_copies``, ``record_filter_readable``), which record rows and
search take their candidates from, walked only inheritance edges, so such a record was never a candidate and both left it out.

The world: u passes the gate of a record-level Drive app. ``dec`` is a declared group granted to u, with ``sub`` below it; ``reach`` is
a declared group nobody is granted that the walk from the App reaches (it is OPEN and inherits from the App). ``r-in`` belongs to
``dec``, ``r-under`` to ``sub`` and ``r-reach`` to ``reach``, all RESTRICTED and inheriting from nothing: only the declared arm admits
them. ``r-out`` belongs to an ordinary group; ``r-gone`` to a group below a deleted one under ``dec``: the check refuses both. Same
cases as ``postgres/test_declared_scope_listing.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_permissions.fixture_graph import (
    DRIVE,
    ORG,
    _node,
    app,
    bt,
    ip,
    nr,
    perm,
    rec,
    rg,
    user_app,
)
from tests.integration.graph_permissions.loaders import (
    EDGE_TARGETS,
    NODE_TARGETS,
    arango_shape,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "declared_scope_listing_it"
logger = logging.getLogger("declared-scope-listing-it")

APP = "ds-app"
ADMITTED = ("r-in", "r-under", "r-reach")
REFUSED = ("r-out", "r-gone")


def _graph() -> tuple[list, list]:
    group = {"group_type": "DRIVE", "connector": DRIVE, "connectorId": APP}
    declared = {**group, "permissionModel": "RECORD_GROUP_LEVEL"}
    nodes = [
        _node("User", "u", email="u@example.com", fullName="U", userId="u-uid"),
        app(APP, "Drive", connector=DRIVE, app_group="G"),
        rg("dec", "Declared, granted", rule="RESTRICTED", **declared),
        rg("sub", "Below the declaration", rule="RESTRICTED", **group),
        rg("gone", "Deleted, below the declaration", rule="RESTRICTED", isDeleted=True, **group),
        rg("past-gone", "Below the deleted group", rule="RESTRICTED", **group),
        rg("reach", "Declared, reached from the App", **declared),
        rg("plain", "Ordinary group", rule="RESTRICTED", **group),
        *(rec(r, r, connector_id=APP, rule="RESTRICTED", indexingStatus="COMPLETED", virtualRecordId=f"v-{r}")
          for r in (*ADMITTED, *REFUSED)),
    ]
    edges = [
        user_app("u", APP), perm("u", "dec"),
        nr(APP, "dec"), nr("dec", "sub"), nr("dec", "gone"), nr("gone", "past-gone"),
        nr(APP, "reach"), ip("reach", APP), nr(APP, "plain"),
        bt("dec", APP), bt("reach", APP), bt("plain", APP),
        bt("r-in", "dec"), bt("r-under", "sub"), bt("r-reach", "reach"), bt("r-out", "plain"), bt("r-gone", "past-gone"),
        nr("dec", "r-in"), nr("sub", "r-under"), nr("reach", "r-reach"), nr("plain", "r-out"), nr("past-gone", "r-gone"),
    ]
    return nodes, edges


class _World:
    """The seeded graph; every id, virtual record id and the org carry a per-run suffix, so runs and other tests do not meet."""

    def __init__(self, graph: Any, run: str, backend: str) -> None:  # noqa: ANN401
        self.graph, self.run, self.org = graph, run, f"{ORG}-{run}"
        # ArangoDB removes a deleted group rather than flagging it, and its schema has no isDeleted: the group and its edges are left out
        # there, so the record below it is still one no arm reaches.
        self.nodes, self.edges = arango_shape(*_graph()) if backend == "arango" else _graph()

    def sid(self, node_id: str) -> str:
        return f"{node_id}-{self.run}"

    def plain(self, node_id: str) -> str:
        return node_id.removesuffix(f"-{self.run}")

    async def seed(self) -> None:
        kind_of = {n["id"]: n["kind"] for n in self.nodes}
        renamed = ("userId", "connectorId", "virtualRecordId")
        for kind, collection in NODE_TARGETS.items():
            rows = [{**n["props"], "id": self.sid(n["id"]), **({"orgId": self.org} if "orgId" in n["props"] else {}),
                     **{k: self.sid(n["props"][k]) for k in renamed if n["props"].get(k)}}
                    for n in self.nodes if n["kind"] == kind]
            if rows:
                assert await self.graph.batch_upsert_nodes(rows, collection=collection)
        for edge_type, collection in EDGE_TARGETS.items():
            rows = [{"from_id": self.sid(e["from"]), "from_collection": NODE_TARGETS[kind_of[e["from"]]],
                     "to_id": self.sid(e["to"]), "to_collection": NODE_TARGETS[kind_of[e["to"]]], **e["props"]}
                    for e in self.edges if e["type"] == edge_type]
            if rows:
                assert await self.graph.batch_create_edges(rows, collection=collection)

    async def remove(self) -> None:
        ids = [self.sid(n["id"]) for n in self.nodes]
        if hasattr(self.graph, "client"):
            await self.graph.client.execute_query("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", parameters={"ids": ids})
            return
        for collection in NODE_TARGETS.values():
            await self.graph.http_client.execute_aql(
                f"FOR d IN {collection} FILTER d._key IN @ids REMOVE d IN {collection}", {"ids": ids})
        for collection in EDGE_TARGETS.values():
            await self.graph.http_client.execute_aql(
                f"FOR e IN {collection} FILTER PARSE_IDENTIFIER(e._from).key IN @ids "
                f"OR PARSE_IDENTIFIER(e._to).key IN @ids REMOVE e IN {collection}", {"ids": ids})


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                          else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    async with contextlib.AsyncExitStack() as cleanup:
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        w = _World(provider, uuid.uuid4().hex[:10], request.param)
        cleanup.push_async_callback(w.remove)
        await w.seed()
        yield w


async def test_the_check_admits_these_records_by_the_declared_arm_alone(world: _World) -> None:
    w = world
    checked = await w.graph.check_access(w.sid("u"), w.org, node_ids=[w.sid(r) for r in (*ADMITTED, *REFUSED)])
    assert {w.plain(i) for i in checked.node_ids} == set(ADMITTED)


async def test_the_listing_names_every_record_the_declared_arm_admits(world: _World) -> None:
    w, g = world, world.graph
    vrid = {r: w.sid(f"v-{r}") for r in (*ADMITTED, *REFUSED)}
    for filters in (None, {"apps": [w.sid(APP)]}):
        listed = await g.get_accessible_virtual_record_ids(w.sid("u-uid"), w.org, filters, raise_on_error=True)
        assert {w.plain(v): w.plain(r) for v, r in listed.items()} == {f"v-{r}": r for r in ADMITTED}, filters
        copies = await g.get_accessible_virtual_record_copies(w.sid("u-uid"), w.org, filters)
        assert {w.plain(v): {w.plain(r) for r in rs} for v, rs in copies.items()} == {f"v-{r}": {r} for r in ADMITTED}, filters
    pinned = await g.get_accessible_virtual_record_ids(
        w.sid("u-uid"), w.org, raise_on_error=True, virtual_record_ids=list(vrid.values()))
    assert {w.plain(r) for r in pinned.values()} == set(ADMITTED)


async def test_the_bounded_listing_names_them_and_stays_complete(world: _World) -> None:
    w = world
    vrids, complete = await w.graph.record_filter_readable(
        w.sid("u-uid"), w.org, connector_ids=[w.sid(APP)], filters=None, time_range=None, ceiling=50)
    assert complete
    assert {w.plain(v) for v in vrids} == {f"v-{r}" for r in ADMITTED}
