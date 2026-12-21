"""An app that opens every record (APP_LEVEL), read whole on a real Neo4j and ArangoDB, admits a non-member the walk down the hierarchy from
the app reaches as one set (``_app_reach``) and asks ``check_access`` of every other non-member: the answer equals the check record by
record, before and after an edge is removed and a record deleted, and the records the walk reaches are never handed to the check. World and
expectations: ``app_level_reach_support.py``; PostgreSQL: ``postgres/test_app_level_reach_set_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import logging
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
