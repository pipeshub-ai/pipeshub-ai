"""Access-read timeout parity against real Neo4j 5.26 and ArangoDB 3.12 servers.

Needs Neo4j and/or ArangoDB running with ``NEO4J_IT_URI`` / ``ARANGO_IT_URL``
(skips an unconfigured backend unless ``PXH_REQUIRE_BACKENDS`` is set).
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
    TS,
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
from tests.integration.graph_permissions.loaders import EDGE_TARGETS, NODE_TARGETS
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "access_read_timeout_it"
logger = logging.getLogger("access-read-timeout-it")


class _TimeoutWorld:
    def __init__(self, graph: Any, run: str) -> None:  # noqa: ANN401
        self.graph = graph
        self.run = run
        self.org_id = f"{ORG}-{run}"
        self.user_key = self.sid("u")
        self.user_id = self.sid("uid-u")
        self.app_id = self.sid("app")
        self.rg_id = self.sid("rg")
        self.rec_id = self.sid("rec")
        self.vrid = self.sid("vr")

        self.nodes = [
            _node("Organization", self.org_id, with_org=False, name="Acme", accountType="enterprise", isActive=True),
            _node("User", self.user_key, email=f"{run}@example.com", fullName="U", userId=self.user_id),
            app(
                self.app_id,
                "Drive",
                connector=DRIVE,
                app_group="G",
                vectorMembershipBackfilled=True,
                permissionModel="RECORD_LEVEL",
            ),
            rg(self.rg_id, "Root", group_type="DRIVE", connector=DRIVE, connectorId=self.app_id),
            rec(
                self.rec_id,
                "Runbook",
                connector_id=self.app_id,
                virtualRecordId=self.vrid,
                recordGroupId=self.rg_id,
                indexingStatus="COMPLETED",
                webUrl="https://drive.example/r1",
                updatedAtTimestamp=TS,
            ),
        ]
        # Replace NODE ORG_NODE with self.org_id in props
        for n in self.nodes:
            if n["kind"] != "Organization":
                n["props"]["orgId"] = self.org_id

        self.edges = [
            bt(self.user_key, self.org_id, entity_type="ORGANIZATION"),
            user_app(self.user_key, self.app_id),
            perm(self.user_key, self.app_id, role="READER"),
            perm(self.user_key, self.rg_id, role="READER"),
            nr(self.rg_id, self.rec_id),
            ip(self.rec_id, self.rg_id),
            bt(self.rec_id, self.rg_id),
        ]
        # Ensure Organization edge props use plain self.org_id
        self.edges = [
            {**e, "props": {**e["props"], "createdAtTimestamp": TS}}
            for e in self.edges
        ]

    def sid(self, prefix: str) -> str:
        return f"art-{self.run}-{prefix}"

    async def seed(self) -> None:
        kind_of = {n["id"]: n["kind"] for n in self.nodes}
        for kind, collection in NODE_TARGETS.items():
            rows = [dict(n["props"]) for n in self.nodes if n["kind"] == kind]
            if rows:
                assert await self.graph.batch_upsert_nodes(rows, collection=collection)
        for edge_type, collection in EDGE_TARGETS.items():
            rows = [
                {
                    "from_id": e["from"],
                    "from_collection": NODE_TARGETS[kind_of[e["from"]]],
                    "to_id": e["to"],
                    "to_collection": NODE_TARGETS[kind_of[e["to"]]],
                    **e["props"],
                }
                for e in self.edges
                if e["type"] == edge_type
            ]
            if rows:
                assert await self.graph.batch_create_edges(rows, collection=collection)

    async def remove(self) -> None:
        ids = [n["id"] for n in self.nodes]
        if hasattr(self.graph, "client"):
            await self.graph.client.execute_query(
                "MATCH (n) WHERE n.id IN $ids DETACH DELETE n",
                parameters={"ids": ids},
            )
            return
        for collection in NODE_TARGETS.values():
            await self.graph.http_client.execute_aql(
                f"FOR d IN {collection} FILTER d._key IN @ids REMOVE d IN {collection}",
                {"ids": ids},
            )
        for collection in EDGE_TARGETS.values():
            await self.graph.http_client.execute_aql(
                f"FOR e IN {collection} FILTER PARSE_IDENTIFIER(e._from).key IN @ids "
                f"OR PARSE_IDENTIFIER(e._to).key IN @ids REMOVE e IN {collection}",
                {"ids": ids},
            )


@pytest.fixture(params=["neo4j", "arango"])
async def seeded_world(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_TimeoutWorld]:
    async with contextlib.AsyncExitStack() as stack:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch)
                if request.param == "neo4j"
                else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(provider, "disconnect", None)) is not None:
            stack.push_async_callback(disconnect)
        world = _TimeoutWorld(provider, uuid.uuid4().hex[:8])
        stack.push_async_callback(world.remove)
        await world.seed()
        yield world


@pytest.mark.asyncio
async def test_access_reads_honor_positive_and_zero_timeout_real_backends(
    seeded_world: _TimeoutWorld,
) -> None:
    from app.core.org_context import for_org

    w = seeded_world
    g = w.graph

    with for_org(w.org_id, job="t"):
        ctx_none = await g.get_entity_access_context(w.user_id, w.org_id)
        ctx_timed = await g.get_entity_access_context(w.user_id, w.org_id, timeout=5.0)
        assert ctx_none is not None and ctx_timed is not None
        assert ctx_timed["user_key"] == ctx_none["user_key"] == w.user_key
        assert ctx_timed["apps"] == ctx_none["apps"]
        assert set(ctx_timed["record_group_ids"]) == set(ctx_none["record_group_ids"])
        assert w.rg_id in ctx_timed["record_group_ids"]

        kh_none = await g.get_knowledge_hub_access_context_v2(w.user_key, w.org_id)
        kh_timed = await g.get_knowledge_hub_access_context_v2(w.user_key, w.org_id, timeout=5.0)
        assert set(kh_timed["grantee_ids"]) == set(kh_none["grantee_ids"])
        assert set(kh_timed["gated_app_ids"]) == set(kh_none["gated_app_ids"])
        assert kh_timed.keys() == kh_none.keys()
        assert w.app_id in kh_timed["gated_app_ids"]

        gated_none = await g.get_gated_apps(w.user_key, w.org_id)
        gated_timed = await g.get_gated_apps(w.user_key, w.org_id, timeout=5.0)
        assert [d.get("id") or d.get("_key") for d in gated_timed] == [
            d.get("id") or d.get("_key") for d in gated_none
        ]

        cont_none = await g.get_accessible_containers(w.user_id, w.org_id)
        cont_timed = await g.get_accessible_containers(w.user_id, w.org_id, timeout=5.0)
        assert cont_none.fallback_reason is None
        assert cont_timed == cont_none
        assert w.app_id in cont_timed.app_ids

        vrid_none = await g.get_accessible_virtual_record_ids(
            w.user_id, w.org_id, raise_on_error=True,
        )
        vrid_timed = await g.get_accessible_virtual_record_ids(
            w.user_id, w.org_id, raise_on_error=True, timeout=5.0,
        )
        assert vrid_timed == vrid_none == {w.vrid: w.rec_id}

        with pytest.raises(TimeoutError):
            await g.get_entity_access_context(w.user_id, w.org_id, timeout=0)
        with pytest.raises(TimeoutError):
            await g.get_knowledge_hub_access_context_v2(w.user_key, w.org_id, timeout=0)
        with pytest.raises(TimeoutError):
            await g.get_gated_apps(w.user_key, w.org_id, timeout=0)
        with pytest.raises(TimeoutError):
            await g.get_accessible_virtual_record_ids(
                w.user_id, w.org_id, raise_on_error=True, timeout=0,
            )
        expired = await g.get_accessible_containers(w.user_id, w.org_id, timeout=0)
        assert expired.fallback_reason == "query_failed"
