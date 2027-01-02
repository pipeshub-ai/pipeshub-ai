"""Against real servers: ``get_connector_accounts`` maps a person to their accounts on one connector and an account back
to its person, on Neo4j 5.26 and ArangoDB 3.12. The cases are in ``connector_accounts_support``; the PostgreSQL provider
runs them in ``postgres/test_connector_accounts.py``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_connector_accounts_real_backends.py -m integration
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db import connector_accounts_support as cases
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "connector_accounts_it"
logger = logging.getLogger("connector-accounts-it")


@pytest.fixture(params=["neo4j", "arango"])
async def seeded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, cases.World]]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                          else connect_arango(logger, ARANGO_DB))
    except Exception as exc:  # reported as a skip or a failure by backend_unavailable
        backend_unavailable(request.param, exc)
    world = cases.World.new()
    await cases.seed(provider, world)
    try:
        yield provider, world
    finally:
        for collection, keys in cases.node_keys(world).items():
            await provider.delete_nodes_and_edges(keys, collection)


async def test_a_person_maps_to_their_accounts_and_an_account_back(seeded: tuple[Any, cases.World]) -> None:
    await cases.check_both_directions(*seeded)


async def test_another_org_reads_nothing(seeded: tuple[Any, cases.World]) -> None:
    await cases.check_another_org_reads_nothing(*seeded)
