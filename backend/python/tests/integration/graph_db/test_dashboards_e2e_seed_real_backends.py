"""The tickets of the dashboards journeys on real servers (Neo4j, ArangoDB and PostgreSQL): deployment/e2e/seed_dashboards.py
writes and checks them here as it does on the harness lane's stack, and the tiles of its dashboard give each of its two
people the numbers it counted by itself. The journey in a browser then tests the page and the routes, and nothing that
could have been seen here.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_dashboards_e2e_seed_real_backends.py -m integration
  scripts/pg_graph_it_local.sh runs the PostgreSQL case on a throwaway server.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import types
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from app.modules.dashboards.evaluator import Asked, answer
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.viewer import Viewer

from app.config.constants.arangodb import CollectionNames as C
from app.core import org_context
from app.modules.dashboards import availability
from app.modules.dashboards.contract import check_draft
from app.modules.retrieval.record_query.role_carriers import (
    stop_role_carrier_backfills,
)
from app.utils import clock
from tests.integration.graph_db.test_record_query_real_backends import _cleanup
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.test_e2e_seed import seed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("dashboards-seed-it")


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def place(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    """A graph store and an organization of this test's own in it."""
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _, org = await stack.enter_async_context(connect_postgres(logger))
        else:
            org = f"org-ds-{uuid.uuid4().hex[:10]}"
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "dashboards_seed_it"))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            stack.push_async_callback(graph.disconnect)
        stack.push_async_callback(stop_role_carrier_backfills)
        monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", True)
        yield graph, org


async def test_each_reads_the_numbers_the_seed_counted(place: tuple[IGraphDBProvider, str]) -> None:
    store, org = place
    accounts = {who: f"{org}-account-{who}" for who in ("admin", "member")}
    services: Any = types.SimpleNamespace(config_service=served.config)

    async def shown(definition: dict[str, Any], who: str, zone: str = "UTC") -> dict[str, Any]:
        draft = check_draft(definition, issued=frozenset())
        out: dict[str, Any] = {}
        # As the page asks: a query that names a record or a project apart from the others.
        for places in (range(6), [6], [7], [8]):
            got = await answer(
                Asked(draft, tuple(places)),
                lambda: Viewer.of_request(org_id=org, user_id=accounts[who], connection_limit=None, graph=store,
                                          config_service=served.config(), zone=zone),
                Limits(served.Leases()), org_id=org, user_id=accounts[who], started=clock.monotonic())
            out |= {definition["tiles"][t["tile"]]["title"]: t for t in got.body["tiles"]}
        return out

    try:
        with org_context.for_org(org, job="test"):
            # What the platform has written by the time the lane seeds.
            await store.batch_upsert_nodes([{"id": org, "name": "E2E", "accountType": "enterprise", "isActive": True}], C.ORGS.value)
            await store.batch_upsert_nodes([
                {"id": f"{org}-{who}", "userId": account, "orgId": org, "email": f"{who}@{org}.test", "fullName": who, "isActive": True}
                for who, account in accounts.items()], C.USERS.value)

        async def alone(act: str) -> str:
            # A script starts with no context of any organization; what this test holds must not lend it one.
            return await asyncio.create_task(seed.run(act, services, store, org, accounts), context=contextvars.Context())

        said = json.loads(await alone("seed"))
        # Twice, as on a stack that is seeded again.
        assert json.loads(await alone("seed")) == said
        assert "30 tickets" in await alone("check")

        with org_context.for_org(org, job="test"):
            for who, want in said["expected"].items():
                got = await shown(said["definition"], who)
                assert got["All tickets"]["value"] == want["all"], who
                assert got["My overdue tickets"]["value"] == want["mine"], who
                assert got["Points"]["value"] == want["points"], who
                assert {g["key"]: g["count"] for g in got["By priority"]["groups"]} == want["byPriority"], who
                assert {g["key"]: g["count"] for g in got["Created"]["groups"]} == want["byMonth"], who
                assert sorted(r["title"] for r in got["What I have to do"]["rows"]) == want["myTitles"], who
                for title, count in (("Under one ticket", want["underOneTicket"]), ("In one project", want["inOneProject"]),
                                     ("In a project that never was", None)):
                    assert (got[title]["value"], got[title]["reason"]) == (count, None if count else "nothing_visible"), (who, title)
                if who == "admin":
                    assert said["hidden"] not in json.dumps(got)
    finally:
        with org_context.for_org(org, job="test"):
            await _cleanup(store, org)
