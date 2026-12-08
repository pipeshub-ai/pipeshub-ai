"""An unscoped keyword search never reads a project's hidden collection, on every graph store.

A project's linked files collection is an App with ``isHidden``. Semantic search leaves it out
unless the turn names it; the keyword (grep) search resolves its unscoped connectors from
``get_org_apps``, so that read has to carry ``isHidden`` on every store for the grep to agree.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD); the PostgreSQL graph store runs the same checks from
``postgres/test_hidden_collection_grep_scope.py``.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import for_org
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.pattern_match import resolve_connector_ids_for_search
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "hidden_collection_grep_scope_it"
APPS = CollectionNames.APPS.value
ORGS = CollectionNames.ORGS.value
logger = logging.getLogger("hidden-collection-grep-scope-it")


async def check_hidden_collection_grep_scope(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    org = run.rjust(24, "0")
    kb = Connectors.KNOWLEDGE_BASE.value
    # key -> (type, extra fields)
    apps = {
        f"slack-{run}": (Connectors.SLACK.value, {}),
        f"kb-visible-{run}": (kb, {"isHidden": False}),
        f"kb-unflagged-{run}": (kb, {}),
        f"kb-project-{run}": (kb, {"isHidden": True}),
    }
    hidden = f"kb-project-{run}"
    try:
        with for_org(org, job="test"):
            await graph.batch_upsert_nodes([{
                "_key": org, "name": org, "accountType": "individual", "isActive": True, "createdAtTimestamp": 1,
            }], ORGS)
            await graph.batch_upsert_nodes([{
                "_key": key, "orgId": org, "name": f"Name {key}", "type": app_type, "appGroup": app_type,
                "scope": "team", "createdBy": f"creator-{run}", "isActive": True, "isConfigured": True,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **extra,
            } for key, (app_type, extra) in apps.items()], APPS)
            await graph.batch_create_edges([{
                "from_id": org, "from_collection": ORGS, "to_id": key, "to_collection": APPS, "createdAtTimestamp": 1,
            } for key in apps], collection=CollectionNames.ORG_APP_RELATION.value)

            unscoped = await resolve_connector_ids_for_search(graph, org, None)
            empty_pick = await resolve_connector_ids_for_search(graph, org, {"apps": [], "kb": []})
            project = await resolve_connector_ids_for_search(
                graph, org, {"apps": [], "kb": [hidden], "strictScope": True},
            )

        expected = {key for key in apps if key != hidden}
        assert set(unscoped) == expected
        assert set(empty_pick) == expected
        assert project == [hidden]
    finally:
        with contextlib.suppress(Exception), for_org(org, job="test"):
            if isinstance(graph, Neo4jProvider):
                await graph.client.execute_query(
                    "MATCH (n) WHERE n.id ENDS WITH $run DETACH DELETE n", parameters={"run": run},
                )
            else:
                await graph.delete_nodes_and_edges(list(apps), APPS)
                await graph.delete_nodes([org], ORGS)


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    if (disconnect := getattr(provider, "disconnect", None)) is not None:
        await disconnect()


async def test_an_unscoped_grep_never_reads_a_hidden_collection(graph: IGraphDBProvider) -> None:
    await check_hidden_collection_grep_scope(graph)
