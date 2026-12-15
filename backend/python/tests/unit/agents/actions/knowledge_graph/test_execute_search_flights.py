"""``execute_search`` owns one ``ScopeFlights`` per call: a scope computation still running when the call returns or
raises is cancelled, and no call reuses another's flights."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from app.agents.actions.knowledge_graph.ops import search as search_ops
from app.modules.retrieval.allowed_scope import Scope, ScopeFlights, frozen_scope


async def _leave_a_flight_running(flights: ScopeFlights) -> asyncio.Task:
    """A scope computation whose only waiter has gone, as when the search stops waiting early."""
    started = asyncio.Event()

    async def compute() -> Scope:
        started.set()
        await asyncio.sleep(3600)
        return frozen_scope()

    waiter = asyncio.ensure_future(flights.get("people", compute))
    await started.wait()
    waiter.cancel()
    return flights._flights["people"]


async def test_a_flight_left_running_is_cancelled_when_the_call_returns() -> None:
    left: list[asyncio.Task] = []

    async def search(_state: Any, _query: Any, _sources: Any, flights: ScopeFlights, **_kw: Any) -> str:  # noqa: ANN401
        left.append(await _leave_a_flight_running(flights))
        return "results"

    with patch.object(search_ops, "_search_with_flights", search):
        assert await search_ops.execute_search({}, "q") == "results"
    assert left[0].cancelled()


async def test_a_flight_left_running_is_cancelled_when_the_call_raises() -> None:
    left: list[asyncio.Task] = []

    async def search(_state: Any, _query: Any, _sources: Any, flights: ScopeFlights, **_kw: Any) -> str:  # noqa: ANN401
        left.append(await _leave_a_flight_running(flights))
        raise RuntimeError("search failed")

    with patch.object(search_ops, "_search_with_flights", search), pytest.raises(RuntimeError):
        await search_ops.execute_search({}, "q")
    assert left[0].cancelled()


async def test_each_call_gets_flights_of_its_own() -> None:
    seen: list[ScopeFlights] = []

    async def search(_state: Any, _query: Any, _sources: Any, flights: ScopeFlights, **_kw: Any) -> str:  # noqa: ANN401
        seen.append(flights)
        return "results"

    with patch.object(search_ops, "_search_with_flights", search):
        await search_ops.execute_search({}, "q")
        await search_ops.execute_search({}, "q")
    assert len(seen) == 2 and seen[0] is not seen[1]
