"""A unit test's vendor calls draw on a rate budget that reaches no Redis (tests/unit/conftest.py).

The shared budget is one per process and, by default, a token bucket in the configured Redis. In CI no Redis answers,
so the first call after each 30 s skip window paid the connection's retries, inside whichever test came next: an
Outlook test that waits 5 s for a preview timed out. Where a Redis does answer, every worker and run shares its bucket.
"""

import pytest

from app.services.rate_budget import (
    BudgetLimits,
    RateAccount,
    RatePriority,
    RedisRateBudget,
    budget,
    shared_budget,
)


async def test_every_call_a_unit_test_makes_gets_its_token_at_once_without_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(budget, "get_redis_provider", lambda: asked.append("redis") or pytest.fail("reached Redis"))
    shared = shared_budget()

    waits = [await shared.take(RateAccount("org-1", "microsoft"), BudgetLimits(rate=0.01, burst=1), RatePriority.SYNC)
             for _ in range(3)]

    assert not isinstance(shared, RedisRateBudget)
    assert waits == [0.0, 0.0, 0.0]
    assert asked == []
