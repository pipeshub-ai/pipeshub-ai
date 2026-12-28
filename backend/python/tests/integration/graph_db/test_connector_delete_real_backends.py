"""A connector's delete on a real Neo4j and a real ArangoDB (the PostgreSQL case is in ``postgres/test_connector_delete_pg.py``).

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD (see ``tests/integration/real_graph.py``)."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.connector_delete_contract import CASES, DeletesOn
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("connector-delete-it")


@pytest.fixture(params=["neo4j", "arango"])
async def deletes(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DeletesOn]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "connector_delete_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield await DeletesOn(provider, monkeypatch).start()


@pytest.mark.parametrize("case", CASES)
async def test_a_connector_delete_on_the_store(deletes: DeletesOn, case: str) -> None:
    await CASES[case](deletes)
