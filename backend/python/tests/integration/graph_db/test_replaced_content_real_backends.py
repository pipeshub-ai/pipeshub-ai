"""``replaced_content_contract`` on Neo4j and ArangoDB (PostgreSQL: ``postgres/test_replaced_content_pg.py``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import replaced_content_contract as contract
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

logger = logging.getLogger("replaced-content")


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[contract.World]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
        else:
            provider = await connect_arango(logger, "replaced_content_it")
    except Exception as exc:
        backend_unavailable(request.param, exc)
    world = contract.World(provider)
    try:
        yield world
    finally:
        await world.clean_up()
        await provider.disconnect()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_replaced_content(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
