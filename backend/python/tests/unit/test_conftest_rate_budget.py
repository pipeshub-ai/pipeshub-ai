"""A unit test takes connector rate-budget tokens without dialing Redis (tests/unit/conftest.py).

The process's budget lives in Redis and skips it for a while after it finds it down. That window is process state, so
the first call after it closed paid the reconnect in whichever later test made it: 7 s, past the 5 s an Outlook test
bounds a call by.
"""

import asyncio

import pytest

from app.services.rate_budget import budget


async def test_a_connector_call_takes_its_token_without_opening_a_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    dialed: list[object] = []

    async def open_connection(*args: object, **kwargs: object) -> None:
        dialed.append(args)
        raise OSError("no Redis in unit tests")

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    shared = budget.account_budget("org-1", "microsoft_outlook")

    assert shared is not None
    assert not isinstance(shared.budget, budget.RedisRateBudget)
    assert await shared.acquire() == 0.0
    await shared.pause(5)
    assert await shared.acquire() == 0.0
    assert dialed == []
