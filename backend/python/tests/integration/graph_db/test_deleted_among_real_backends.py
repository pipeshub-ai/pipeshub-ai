"""``deleted_among`` (the ``deleted`` list of ``/chat/records/access``) on a real Neo4j and ArangoDB: only the caller's
organization's records, record groups and apps are considered, so an id that names another organization's node is
answered as an id that names nothing. The PostgreSQL provider runs it in ``postgres/test_deleted_among.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.api.routes.chatbot import deleted_among
from app.config.constants.arangodb import CollectionNames
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "deleted_among_it"
ORGS, APPS = CollectionNames.ORGS.value, CollectionNames.APPS.value
RECORDS, GROUPS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value

logger = logging.getLogger("deleted-among-it")

# Per organization: a live record, a deleted record, a record group and an app (the last switched off, which still names it),
# and a record and a group stored without an orgId (absent, and ""), which belong to the organization of their connector.
KINDS = ("live", "deleted", "group", "app", "orgless", "orgless-group")


class World:
    def __init__(self, graph: IGraphDBProvider, run: str) -> None:
        self.graph, self.run = graph, run
        self.mine, self.theirs = f"org-a-{run}", f"org-b-{run}"

    def id(self, org: str, kind: str) -> str:
        return f"{kind}-{'a' if org == self.mine else 'b'}-{self.run}"

    async def seed(self, org: str) -> None:
        now = 1
        app = self.id(org, "app")
        await self.graph.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "name": org, "isActive": True,
                                              "createdAtTimestamp": now, "updatedAtTimestamp": now}], ORGS)
        await self.graph.batch_upsert_nodes([{"_key": app, "name": app, "type": "DRIVE", "appGroup": "Google Workspace",
                                              "scope": "team", "isActive": False, "orgId": org, "createdAtTimestamp": now}], APPS)
        await self.graph.batch_create_edges([{"from_id": org, "from_collection": ORGS, "to_id": app, "to_collection": APPS,
                                              "createdAtTimestamp": now}], collection=CollectionNames.ORG_APP_RELATION.value)
        await self.graph.batch_upsert_nodes([
            {"_key": self.id(org, kind), "orgId": org, "recordName": kind, "externalRecordId": f"ext-{self.id(org, kind)}",
             "recordType": "FILE", "origin": "CONNECTOR", "connectorId": app, "createdAtTimestamp": now, "isDeleted": kind == "deleted"}
            for kind in ("live", "deleted")
        ], RECORDS)
        await self.graph.batch_upsert_nodes([{"_key": self.id(org, "orgless"), "recordName": "orgless",
                                              "externalRecordId": f"ext-{self.id(org, 'orgless')}", "recordType": "FILE",
                                              "origin": "CONNECTOR", "connectorId": app, "createdAtTimestamp": now,
                                              "isDeleted": False}], RECORDS)
        await self.graph.batch_upsert_nodes([
            {"_key": self.id(org, "group"), "orgId": org, "groupName": "g", "groupType": "DRIVE",
             "connectorName": "DRIVE", "connectorId": app, "createdAtTimestamp": now},
            {"_key": self.id(org, "orgless-group"), "orgId": "", "groupName": "g", "groupType": "DRIVE",
             "connectorName": "DRIVE", "connectorId": app, "createdAtTimestamp": now},
        ], GROUPS)

    async def remove(self) -> None:
        for org in (self.mine, self.theirs):
            for coll, kind in ((RECORDS, "live"), (RECORDS, "deleted"), (RECORDS, "orgless"), (GROUPS, "group"),
                               (GROUPS, "orgless-group"), (APPS, "app")):
                with contextlib.suppress(Exception):
                    await self.graph.delete_nodes_and_edges([self.id(org, kind)], coll)
            with contextlib.suppress(Exception):
                await self.graph.delete_nodes_and_edges([org], ORGS)


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        w = World(graph, uuid.uuid4().hex[:10])
        cleanup.push_async_callback(w.remove)
        await w.seed(w.mine)
        await w.seed(w.theirs)
        yield w


async def test_only_the_callers_nodes_are_said_apart(world: World) -> None:
    mine = {kind: world.id(world.mine, kind) for kind in KINDS}
    theirs = {kind: world.id(world.theirs, kind) for kind in KINDS}
    gone = f"gone-{world.run}"
    asked = [*mine.values(), *theirs.values(), gone]
    out = await deleted_among(world.graph, asked, world.mine)
    # The caller's deleted record and every id that names none of the caller's nodes; never the caller's live
    # record, record group or app (with or without an orgId), and the other organization's nodes read as no node at all.
    assert out == {mine["deleted"], *theirs.values(), gone}


async def test_the_other_organization_sees_its_own_nodes_the_same_way(world: World) -> None:
    mine = {kind: world.id(world.mine, kind) for kind in KINDS}
    theirs = {kind: world.id(world.theirs, kind) for kind in KINDS}
    out = await deleted_among(world.graph, [*mine.values(), *theirs.values()], world.theirs)
    assert out == {theirs["deleted"], *mine.values()}
