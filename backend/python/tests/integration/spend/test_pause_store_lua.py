"""The pause store's Lua scripts on the Redis the suite runs against (a real one in CI, fakeredis's Lua engine elsewhere)."""

import pytest

from app.modules.pipeline.pause_budget import PauseState
from app.modules.pipeline.pause_store import (
    PAUSE_TTL_SECONDS,
    SPENT_TTL_SECONDS,
    PauseStore,
    ResetResult,
)

pytestmark = pytest.mark.timeout(60)
KEY = "budget-under-test"


async def test_set_due_only_moves_later_and_never_creates_a_budget(fleet) -> None:
    """a stale write cannot shorten a backoff, and a missing budget is not created by a due time."""
    store = PauseStore()
    await store.set_due(KEY, 5_000)
    assert await store.get(KEY) is None
    await store.put(KEY, PauseState(since_ms=1))
    await store.set_due(KEY, 5_000)
    await store.set_due(KEY, 3_000)
    state = await store.get(KEY)
    assert state is not None and state.due_ms == 5_000
    await store.set_due(KEY, 9_000)
    state = await store.get(KEY)
    assert state is not None and state.due_ms == 9_000


async def test_a_new_epoch_is_bounded_once_per_episode_and_resets_the_counts(fleet) -> None:
    """the Lua enforces the epoch bound itself (the Python verdict is not the only guard)."""
    store = PauseStore()
    assert await store.new_epoch(KEY, "ep-1", max_epochs=1) is ResetResult.NO_BUDGET
    await store.put(KEY, PauseState(since_ms=1, charged=3, sends=3, trials=1, due_ms=77))
    assert await store.new_epoch(KEY, "ep-1", max_epochs=0) is ResetResult.NO_EPOCH_LEFT, "no epoch is allowed"
    assert await store.new_epoch(KEY, "ep-1", max_epochs=1) is ResetResult.RESET
    state = await store.get(KEY)
    assert state is not None and (state.charged, state.sends, state.trials, state.epochs, state.due_ms) == (0, 0, 0, 1, 0)
    assert await store.new_epoch(KEY, "ep-1", max_epochs=1) is ResetResult.ALREADY, "once per hold episode"
    assert await store.new_epoch(KEY, "ep-2", max_epochs=1) is ResetResult.NO_EPOCH_LEFT, "one epoch in all"


async def test_a_finalized_budget_keeps_its_long_ttl_and_later_writes_do_not_shorten_it(fleet) -> None:
    """the spent verdict outlives the ordinary 8-day TTL but is bounded (sliding: each refusal
    refreshes it), and a later commit or a stale-run reclaim does not put the short TTL back."""
    store = PauseStore()
    await store.put(KEY, PauseState(since_ms=1, sends=3))
    client = fleet.client()
    key = store._key(KEY)
    assert 0 < await client.ttl(key) <= PAUSE_TTL_SECONDS
    await store.finalize(KEY)
    ttl = await client.ttl(key)
    assert PAUSE_TTL_SECONDS < ttl <= SPENT_TTL_SECONDS, "kept for the spent horizon: longer than a live budget, not for ever"
    await store.apply(KEY, attempt=1, sends=0, charged=0, trials=0, since_ms=1, ledger_at_since=0, create=False)
    assert await client.ttl(key) > PAUSE_TTL_SECONDS
    await store.reserve(KEY, attempt=2, cap=3, now_ms=10, stale_ms=1, per_run=1)
    await store.reserve(KEY, attempt=3, cap=3, now_ms=10**9, stale_ms=1, per_run=1)  # reclaims attempt 2's stale reservation
    assert await client.ttl(key) > PAUSE_TTL_SECONDS
    await client.expire(key, 100)
    await store.finalize(KEY)  # a refused re-dispatch refreshes the horizon
    assert await client.ttl(key) > PAUSE_TTL_SECONDS
    assert await store.clear(KEY, attempt=9)
    assert await store.get(KEY) is None, "a completion still deletes it"


async def test_a_spent_budget_cannot_be_revived_by_an_epoch(fleet) -> None:
    """turning ``recoveryEpochs`` on after a revision ended FAILED must not give it a fresh 3; only a user's
    reindex (a reset) starts a spent budget over."""
    store = PauseStore()
    await store.put(KEY, PauseState(since_ms=1, charged=3, sends=3))
    await store.finalize(KEY)
    assert await store.new_epoch(KEY, "", max_epochs=1) is ResetResult.NO_EPOCH_LEFT
    state = await store.get(KEY)
    assert state is not None and (state.charged, state.sends, state.epochs) == (3, 3, 0), "nothing was reset"
    await store.reset(KEY, attempt=1)
    assert await store.get(KEY) is None


async def test_a_provider_holds_redrive_does_revive_a_spent_budget(fleet) -> None:
    """The one system revival: a hold names an episode, the key was the problem, and the budget gets its ordinary TTL back."""
    store = PauseStore()
    await store.put(KEY, PauseState(since_ms=1, charged=3, sends=3))
    await store.finalize(KEY)
    assert await store.new_epoch(KEY, "hold-1", max_epochs=1) is ResetResult.RESET
    state = await store.get(KEY)
    assert state is not None and (state.charged, state.sends, state.epochs, state.final) == (0, 0, 1, False)
    assert 0 < await fleet.client().ttl(store._key(KEY)) <= PAUSE_TTL_SECONDS
