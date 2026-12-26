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
    await store.release_run(KEY, run="9")
    state = await store.get(KEY)
    assert state is not None and state.final, "a completion gives up its reservation only; the spent budget stays"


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


async def test_a_hold_revives_a_spent_budget_only_for_its_episode_or_its_window(fleet) -> None:
    """The key was the problem in the episode the budget was spent in, and for the records the hold owes (it owes every
    job it capped, those that failed just before it opened included). Another record of the same content, which no hold owes,
    and another episode do not revive it; the ordinary TTL comes back on a revival."""
    store = PauseStore()
    client = fleet.client()
    # spent inside hold-1 by rec-a
    await store.put(KEY, PauseState(since_ms=1, charged=3, sends=3))
    await store.finalize(KEY, "hold-1", "rec-a")
    await store.finalize(KEY, "hold-2", "rec-z")  # a later refusal does not move the episode or the spender
    assert await store.new_epoch(KEY, "", max_epochs=1, record="rec-a") is ResetResult.NO_EPOCH_LEFT, "no episode: no revival"
    assert await store.new_epoch(KEY, "hold-2", max_epochs=1, record="rec-b") is ResetResult.NO_EPOCH_LEFT
    assert await store.new_epoch(KEY, "hold-1", max_epochs=1, record="rec-b") is ResetResult.RESET
    state = await store.get(KEY)
    assert state is not None and (state.charged, state.sends, state.epochs, state.final) == (0, 0, 1, False)
    assert 0 < await client.ttl(store._key(KEY)) <= PAUSE_TTL_SECONDS
    # spent by rec-a while the key was not held: the hold that later owes rec-a revives it, a hold that owes another record
    # of the same content does not
    await store.reset(KEY, attempt=1)
    await store.put(KEY, PauseState(since_ms=1, charged=3, sends=3))
    await store.finalize(KEY, "", "rec-a")
    assert await store.new_epoch(KEY, "hold-1", max_epochs=1, record="rec-b") is ResetResult.NO_EPOCH_LEFT
    state = await store.get(KEY)
    assert state is not None and (state.charged, state.sends, state.epochs, state.final) == (3, 3, 0, True)
    assert await store.new_epoch(KEY, "hold-1", max_epochs=1, record="rec-a") is ResetResult.RESET


async def test_a_verdict_reached_on_a_replaced_budget_finalizes_nothing(fleet) -> None:
    """The interleaving: worker A reads the content's budget and reaches a verdict on it; a user's forced reindex deletes the
    hash; another copy's first write creates a fresh one; only then does A finalize. A's verdict is about the old budget, so the
    fresh one stays unspent. (Before: ``_FINALIZE`` checked only that a hash existed.)"""
    store = PauseStore()
    first = await store.apply(KEY, attempt=1, sends=3, charged=3, trials=0, since_ms=1, ledger_at_since=0, run="a@1", fence="a")
    assert first is not None and first.gen
    await store.reset(KEY, attempt=1, run_prefix="a@")  # the reindex
    fresh = await store.apply(KEY, attempt=1, sends=1, charged=0, trials=0, since_ms=2, ledger_at_since=0, run="b@1", fence="b")
    assert fresh is not None and fresh.gen != first.gen, "a hash created again is a new generation"
    await store.finalize(KEY, "", "a", 2, gen=first.gen)  # worker A, late
    state = await store.get(KEY)
    assert state is not None and not state.final and state.sends == 1, "A's verdict did not land on the fresh budget"
    await store.finalize(KEY, "", "b", 2, gen=fresh.gen)
    state = await store.get(KEY)
    assert state is not None and state.final, "a verdict on the current generation does"
