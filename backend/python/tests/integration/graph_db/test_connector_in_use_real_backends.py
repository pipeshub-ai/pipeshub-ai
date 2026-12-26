"""Which agents hold up the delete of a connector, on a real Neo4j and ArangoDB (``connector_in_use_support``). PostgreSQL runs the
same check in ``postgres/test_connector_in_use.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import logging

import pytest

from tests.integration.graph_db.connector_in_use_support import check
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "connector_in_use_it"
logger = logging.getLogger("connector-in-use-it")


@pytest.mark.parametrize("backend", ["neo4j", "arango"])
async def test_agents_whose_keeper_can_use_the_connector_hold_up_its_delete(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        graph = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(backend, exc)
    try:
        await check(graph, without_owner_counts=False)
    finally:
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            await disconnect()
