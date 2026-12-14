"""Saves of one agent at the same moment, on Neo4j and ArangoDB (`agent_saves_scenarios.py`).

Needs the same Neo4j / ArangoDB connection settings as the other real-store tests in this folder
(`tests/integration/real_graph.py`): skipped where no store is configured, failed where one is
configured and cannot be used.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.agent_saves_scenarios import (
    many_agents_saved_every_way,
    one_agent_saved_at_once,
    two_saves_of_one_agent,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
log = logging.getLogger("agent-concurrent-saves")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j" else connect_arango(log, "agent_saves_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    if (disconnect := getattr(provider, "disconnect", None)) is not None:
        await disconnect()


def _org() -> str:
    return uuid.uuid4().hex[:10].rjust(24, "0")


async def test_concurrent_saves_of_one_agent_all_answer_and_leave_one_whole_set(graph: IGraphDBProvider) -> None:
    await one_agent_saved_at_once(graph, _org())


async def test_two_saves_of_one_agent_at_once_both_succeed(graph: IGraphDBProvider) -> None:
    await two_saves_of_one_agent(graph, _org())


async def test_many_agents_saved_every_way_at_once_stay_whole_shared_and_readable(graph: IGraphDBProvider) -> None:
    await many_agents_saved_every_way(graph, _org())
