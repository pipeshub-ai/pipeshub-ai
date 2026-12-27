"""``waiting_copies_contract`` on Neo4j and ArangoDB (PostgreSQL: ``postgres/test_waiting_copies_pg.py``)."""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import waiting_copies_contract as contract
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

logger = logging.getLogger("waiting-copies")


async def _neo4j_is_waited_on(provider: Neo4jProvider, _transaction: str) -> bool:
    rows = await provider.client.execute_query(
        "SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN count(*) AS n")
    return rows[0]["n"] > 0


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[contract.World]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
            is_waited_on = partial(_neo4j_is_waited_on, provider)
        else:
            provider = await connect_arango(logger, "waiting_copies_it")
            is_waited_on = None
    except Exception as exc:
        backend_unavailable(request.param, exc)
    world = contract.World(provider, is_waited_on)
    try:
        yield world
    finally:
        await world.clean_up()
        await provider.disconnect()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_waiting_copies(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
