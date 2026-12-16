"""``/chat/records/access`` and ``deleted_among`` on a real Neo4j and ArangoDB over seeded two-organization worlds: the
answer for the caller is the same before and after every node of the other organization is deleted, and each of the
caller's nodes is answered by the rule (an id names one of the caller's nodes, or it is gone).

Each world gives every asked id one kind of the caller's node (or none) and one of the other organization's (or none,
in another collection, as ids are unique per collection on these stores). The caller's kinds cover nodes stored with
and without an orgId, a group with no connector, a group in a connector the caller holds no orgAppRelation edge to, a
group in the other organization's connector, and an app linked to the caller but stamped with the other organization.
The seeds are fixed, so a failure reproduces.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import random
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes.chatbot import check_viewer_record_access, deleted_among
from app.config.constants.arangodb import CollectionNames
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

ARANGO_DB = "deleted_among_worlds_it"
ORGS, APPS = CollectionNames.ORGS.value, CollectionNames.APPS.value
RECORDS, GROUPS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
logger = logging.getLogger("deleted-among-worlds-it")

RECORD_KINDS = {"rec_live", "rec_del", "rec_orgless", "rec_orgless_del", "rec_empty"}
GROUP_KINDS = {"group", "group_orgless", "group_empty", "group_noconn", "group_edgelessconn", "group_otherconn", "group_strayconn"}
APP_KINDS = {"app", "app_inactive", "app_noedge", "app_stray"}
MINE = sorted(RECORD_KINDS | GROUP_KINDS | APP_KINDS | {"none"})
THEIRS = ["none", "rec_live", "rec_del", "rec_orgless", "rec_orgless_del", "rec_empty", "group", "group_orgless",
          "group_empty", "app", "app_inactive"]
# The caller's kinds answered as deleted: a deleted record, and every id that names none of the caller's nodes. A node
# with no orgId is the caller's only through a connector the caller holds by its orgAppRelation edge, and an app is the
# caller's by that edge unless its orgId names another organization.
GONE = {"none", "rec_del", "rec_orgless_del", "group_noconn", "group_edgelessconn", "group_otherconn", "group_strayconn",
        "app_noedge", "app_stray"}
SEEDS = (7101, 7102, 7103)
IDS_PER_WORLD = 45


def collection(kind: str) -> str | None:
    return RECORDS if kind in RECORD_KINDS else GROUPS if kind in GROUP_KINDS else APPS if kind in APP_KINDS else None


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


class World:
    def __init__(self, graph: IGraphDBProvider) -> None:
        run = uuid.uuid4().hex[:8]
        self.graph, self.run = graph, run
        self.mine, self.theirs = f"org-a-{run}", f"org-b-{run}"
        self.conn_mine, self.conn_theirs = f"conn-a-{run}", f"conn-b-{run}"
        self.edgeless, self.stray = f"edgeless-a-{run}", f"stray-a-{run}"
        self.created: list[tuple[str, str]] = []

    async def org(self, org: str) -> None:
        await self.graph.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "name": org, "isActive": True,
                                              "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], ORGS)

    async def app(self, key: str, org: str, *, edge_from: str | None, active: bool = True) -> None:
        await self.graph.batch_upsert_nodes([{"_key": key, "name": key, "type": "DRIVE", "appGroup": "Google Workspace",
                                              "scope": "team", "isActive": active, "orgId": org, "createdAtTimestamp": 1}], APPS)
        if edge_from is not None:
            await self.graph.batch_create_edges([{"from_id": edge_from, "from_collection": ORGS, "to_id": key,
                                                  "to_collection": APPS, "createdAtTimestamp": 1}],
                                                collection=CollectionNames.ORG_APP_RELATION.value)
        self.created.append((APPS, key))

    async def node(self, key: str, kind: str, org: str, connector: str) -> None:
        coll = collection(kind)
        if coll == RECORDS:
            doc: dict[str, Any] = {"_key": key, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
                                   "origin": "CONNECTOR", "connectorId": connector, "createdAtTimestamp": 1,
                                   "isDeleted": kind in ("rec_del", "rec_orgless_del"), "webUrl": f"https://worlds.example.test/{key}"}
            if kind in ("rec_live", "rec_del"):
                doc["orgId"] = org
            elif kind == "rec_empty":
                doc["orgId"] = ""
            await self.graph.batch_upsert_nodes([doc], RECORDS)
        elif coll == GROUPS:
            doc = {"_key": key, "groupName": "g", "groupType": "DRIVE", "connectorName": "DRIVE", "createdAtTimestamp": 1,
                   "connectorId": {"group_edgelessconn": self.edgeless, "group_otherconn": self.conn_theirs,
                                   "group_strayconn": self.stray}.get(kind, connector)}
            if kind == "group":
                doc["orgId"] = org
            elif kind == "group_empty":
                doc["orgId"] = ""
            elif kind == "group_noconn":
                doc.pop("connectorId")
            await self.graph.batch_upsert_nodes([doc], GROUPS)
        elif coll == APPS:
            if kind == "app_stray":
                # Linked to this organization by an edge, but stamped with the other one.
                await self.app(key, self.theirs, edge_from=org, active=True)
            else:
                await self.app(key, org, edge_from=None if kind == "app_noedge" else org, active=kind != "app_inactive")
            return
        self.created.append((coll, key))

    async def remove(self) -> None:
        for coll, key in self.created:
            with contextlib.suppress(Exception):
                await self.graph.delete_nodes_and_edges([key], coll)
        for org in (self.mine, self.theirs):
            with contextlib.suppress(Exception):
                await self.graph.delete_nodes_and_edges([org], ORGS)


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            g = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(g, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield g


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_answer_is_the_same_with_the_other_organizations_nodes_deleted(graph: IGraphDBProvider, seed: int) -> None:
    rnd = random.Random(seed)
    w = World(graph)
    try:
        await w.org(w.mine)
        await w.org(w.theirs)
        await w.app(w.conn_mine, w.mine, edge_from=w.mine, active=False)
        await w.app(w.conn_theirs, w.theirs, edge_from=w.theirs)
        await w.app(w.edgeless, w.mine, edge_from=None)
        await w.app(w.stray, w.theirs, edge_from=w.mine)
        mine: dict[str, str] = {}
        theirs: dict[str, str] = {}
        for i in range(IDS_PER_WORLD):
            key = f"w{seed}-{i}-{w.run}"
            mine[key] = rnd.choice(MINE)
            theirs[key] = rnd.choice([k for k in THEIRS if k == "none" or collection(k) != collection(mine[key])])
        for key in mine:
            if mine[key] != "none":
                await w.node(key, mine[key], w.mine, w.conn_mine)
            if theirs[key] != "none":
                await w.node(key, theirs[key], w.theirs, w.conn_theirs)
        ids = list(mine)
        body = {"recordIds": ids, "webUrls": [f"https://worlds.example.test/{k}" for k in ids]}
        claims = {"orgId": w.mine, "userId": f"viewer-{w.run}"}

        async def ask() -> tuple[dict[str, Any], set[str]]:
            out = await check_viewer_record_access(_request(body), graph, claims)
            out.pop("validUntil")
            return out, await deleted_among(graph, ids, w.mine)

        shared, deleted_shared = await ask()
        assert deleted_shared == {k for k in ids if mine[k] in GONE}
        for key in ids:
            if theirs[key] != "none":
                await graph.delete_nodes_and_edges([key], collection(theirs[key]))
        await graph.delete_nodes_and_edges([w.conn_theirs], APPS)
        alone, deleted_alone = await ask()
        assert shared == alone
        assert deleted_shared == deleted_alone
    finally:
        await w.remove()


@pytest.mark.parametrize("org_id", ["", None], ids=["empty", "missing"])
async def test_no_organization_excuses_nothing(graph: IGraphDBProvider, org_id: str | None) -> None:
    w = World(graph)
    try:
        await w.org(w.theirs)
        await w.app(w.conn_theirs, w.theirs, edge_from=w.theirs)
        await w.node(f"g-empty-{w.run}", "group_empty", w.theirs, w.conn_theirs)
        await w.node(f"g-none-{w.run}", "group_orgless", w.theirs, w.conn_theirs)
        asked = [f"g-empty-{w.run}", f"g-none-{w.run}", f"nothing-{w.run}"]
        assert await deleted_among(graph, asked, org_id) == set()  # type: ignore[arg-type]
        assert await graph.get_org_apps(org_id, active_only=False, raise_on_error=True) == []  # type: ignore[arg-type]
        # A filter on a blank start vertex is an error on ArangoDB, so these shapes need the provider's own check.
        assert await graph.get_org_apps(org_id, active_only=True, raise_on_error=True) == []  # type: ignore[arg-type]
        assert await graph.get_org_apps(org_id, active_only=False, app_ids=["x"], raise_on_error=True) == []  # type: ignore[arg-type]
    finally:
        await w.remove()
