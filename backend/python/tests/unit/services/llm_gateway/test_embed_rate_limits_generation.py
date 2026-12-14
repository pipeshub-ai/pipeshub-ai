"""A refresh that began before a limit was applied again must not put its older answer back.

Each application of a key's limits (the query path applies them on every config read) replaces the one before it; a read that
was already in flight for the replaced application completes later and would otherwise write the limit it read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb


def _entry(rpm: int) -> dict[str, Any]:
    return {"provider": "openAI", "isDefault": True, "configuration": {"apiKey": "k", "model": "m", "rateLimit": {"requestsPerMinute": rpm}}}


@pytest.fixture(autouse=True)
def _isolated_refreshers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(er, "_REFRESHERS", {})
    monkeypatch.setattr(er, "_GENERATIONS", {})
    monkeypatch.setattr(er, "_ensure_periodic", lambda _registry: None)  # no periodic task: the test runs the refreshers itself


async def test_a_pending_refresh_of_a_replaced_application_does_not_restore_its_limit() -> None:
    registry = rb.LimitsRegistry()
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow_reader() -> dict[str, Any]:
        entered.set()
        await gate.wait()
        return _entry(100)  # what the store said when this read began

    async def current_reader() -> dict[str, Any]:
        return _entry(7)

    key = er.apply_embedding_limits(_entry(100), slow_reader, registry=registry)
    assert key is not None
    stale = asyncio.ensure_future(er._REFRESHERS[key]())
    await asyncio.wait_for(entered.wait(), 10)
    er.apply_embedding_limits(_entry(7), current_reader, registry=registry)  # a later application, while the read is in flight
    assert registry.get(key) == rb.RateLimits(rpm=7)
    gate.set()
    await asyncio.wait_for(stale, 10)
    assert registry.get(key) == rb.RateLimits(rpm=7), "the older read put its limit back"


async def test_a_refresh_with_no_later_application_still_applies() -> None:
    registry = rb.LimitsRegistry()

    async def reader() -> dict[str, Any]:
        return _entry(55)

    key = er.apply_embedding_limits(_entry(100), reader, registry=registry)
    assert key is not None
    await er._REFRESHERS[key]()
    assert registry.get(key) == rb.RateLimits(rpm=55)
