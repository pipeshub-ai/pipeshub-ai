"""The boot resume claim on PostgreSQL state (``REDIS_MODE=postgres``): two ``PgState`` objects stand for two processes.

The same contract as tests/integration/coordination/test_resume_claim_redis.py: one resume per connector, a stalled holder is
fenced, a webhook connector is never skipped, and ``finish`` writes the marker before the lease goes, so a claimer that wins
the lease afterwards finds it."""

import asyncio
import logging
import time

import pytest

from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    Claim,
    PgResumeClaimStore,
    Renewal,
    ResumeClaim,
    StartOutcome,
)
from app.services.pg_runtime import RuntimeDb
from app.services.pg_state import PgState
from tests.integration.coordination.resume_harness import check_skewed_interruptions

_LOG = logging.getLogger("resume_claim_pg")


async def _lapsed(store: PgResumeClaimStore, uid: str) -> None:
    """Return once the connector's lease has expired, observed under the connector's lock, not slept for."""
    from app.connectors.core.sync.resume_claim import _PG_LEASE_LIVE
    from app.services.pg_state import LOCK_PREFIX

    lease, _ = store._pg_keys(uid)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        async with store._state.locked(store._lock_name(uid)) as tx:
            if not await tx.fetchval(_PG_LEASE_LIVE, LOCK_PREFIX + lease):
                return
        await asyncio.sleep(0.1)
    raise AssertionError("the lease did not expire")


@pytest.fixture
def two(runtime) -> tuple[PgResumeClaimStore, PgResumeClaimStore]:
    a, b = PgResumeClaimStore(_LOG, PgState(runtime)), PgResumeClaimStore(_LOG, PgState(RuntimeDb()))
    a.lease_seconds = b.lease_seconds = 2
    return a, b


async def test_one_process_wins_a_simultaneous_claim(two, uid) -> None:
    a, b = two
    results = await asyncio.gather(a.claim(uid, "a", 0), b.claim(uid, "b", 0))
    assert sorted(r.value for r in results) == ["acquired", "held"]


async def test_finish_marks_the_window_and_a_later_claim_is_done(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    assert await a.finish(uid, "a", started=True) is True
    assert await b.claim(uid, "b", 0) is Claim.DONE
    assert await b.claim(uid, "b2", OWED_ALWAYS) is Claim.ACQUIRED  # a webhook connector is never skipped
    assert await b.finish(uid, "b2", started=False) is True


async def test_a_finish_that_did_not_start_leaves_no_marker(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    assert await a.finish(uid, "a", started=False) is True
    assert await b.claim(uid, "b", 0) is Claim.ACQUIRED


async def test_a_finish_after_the_lease_lapsed_writes_the_marker_unless_a_peer_holds_it(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    await _lapsed(a, uid)  # the lease lapses; nobody takes it
    assert await a.finish(uid, "a", started=True) is True
    assert await b.claim(uid, "b", 0) is Claim.DONE


async def test_a_stalled_holder_is_fenced(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    await _lapsed(a, uid)  # past the lease, no renewal
    assert await b.claim(uid, "b", 0) is Claim.ACQUIRED
    assert await a.renew(uid, "a") is Renewal.GONE
    assert await a.finish(uid, "a", started=False) is False  # it started nothing (the fence said no): no marker
    assert await b.claim(uid, "b3", 0) is Claim.HELD
    assert await b.finish(uid, "b", started=True) is True
    assert await a.claim(uid, "a2", 0) is Claim.DONE


async def test_a_claim_racing_a_finish_never_resumes_twice(two, uid) -> None:
    a, b = two
    starts = 0

    async def pod(store: PgResumeClaimStore, token: str, delay: float) -> None:
        nonlocal starts
        await asyncio.sleep(delay)
        if await store.claim(uid, token, 0) is Claim.ACQUIRED:
            starts += 1
            await store.finish(uid, token, started=True)

    for _ in range(1):
        await asyncio.gather(pod(a, "a", 0), pod(b, "b", 0.001), pod(a, "a2", 0.002))
    assert starts == 1


async def test_the_claim_protocol_over_the_postgres_store(two, uid) -> None:
    a, b = two
    ca, cb = ResumeClaim(_LOG, a), ResumeClaim(_LOG, b)
    decision, handle = await ca.decide(uid)
    assert decision is Claim.ACQUIRED
    assert (await cb.decide(uid))[0] is Claim.HELD
    await ca.finish(handle, StartOutcome.STARTED)
    assert (await cb.decide(uid))[0] is Claim.DONE


async def test_a_lapsed_finish_waits_for_the_connectors_lock_so_it_cannot_commit_between_a_claim_and_its_start(two, uid) -> None:
    """The lapsed-lease finish and a claim take the same per-connector lock: while one holds it the other waits."""
    a, _ = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    await _lapsed(a, uid)  # the lease lapses
    asked = asyncio.Event()
    real_locked = a._state.locked

    def locked(name, **kwargs):  # noqa: ANN202
        if name == a._lock_name(uid):
            asked.set()  # the finish has reached for this connector's lock, not another
        return real_locked(name, **kwargs)

    async with real_locked(a._lock_name(uid)):
        a._state.locked = locked  # type: ignore[method-assign]
        try:
            finish = asyncio.create_task(a.finish(uid, "a", started=True))
            await asyncio.wait_for(asked.wait(), 5)
            await asyncio.wait({finish}, timeout=0.5)  # it had the chance to run to its end
            assert not finish.done(), "the finish must wait for whoever holds the connector's lock"
        finally:
            a._state.locked = real_locked  # type: ignore[method-assign]
    assert await asyncio.wait_for(finish, 5) is True


async def test_the_lapsed_finish_writes_the_acquire_time_not_the_finish_time(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    acquired = a._acquired_at["a"]
    await _lapsed(a, uid)
    assert await a.finish(uid, "a", started=True) is True
    marker = await b.done_marker(uid)
    assert marker == acquired
    assert await b.claim(uid, "b", acquired + 1) is Claim.ACQUIRED, "an interruption after the start is still owed"


async def test_a_holder_that_started_records_it_while_a_peer_holds_the_lease(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    await _lapsed(a, uid)  # the lease lapses
    assert await b.claim(uid, "b", 0) is Claim.ACQUIRED
    assert await a.finish(uid, "a", started=True) is False  # not its lease: nothing taken from the peer
    assert await b.claim(uid, "c", 0) is Claim.DONE, "the start that happened is recorded"
    assert await b.renew(uid, "b") is Renewal.OK, "the peer's lease is untouched"


@pytest.mark.parametrize("skew_s", [-300, -40, -5, 0, 5, 40, 300])
async def test_a_pod_clock_off_from_the_graph_writers_never_duplicates_or_strands_a_resume(two, uid, skew_s: int) -> None:
    """The interruptions are stamped by a pod whose clock is ``skew_s`` seconds off, and the marker (stamped by the claim
    with the interruption it covers, the database's clock only when nothing is owed) must order correctly against them.
    The skew is injected where the claim reads time: the stamps handed to it, against the database's real clock. A claim
    that stamps ``clock_timestamp()`` instead of the interruption fails every case but the small ones."""
    a, b = two
    stores = iter([a, b])
    await check_skewed_interruptions(lambda: ResumeClaim(_LOG, next(stores)), uid, skew_s)


async def test_a_held_claim_returns_the_marker_it_saw_under_the_lock(two, uid) -> None:
    """A claim that finds the lease held answers with the marker it read in the same transaction, for the waiter that
    takes it as its baseline: a read after the claim could include a marker the holder wrote once this claim committed,
    and the waiter would then resume what the holder already resumed."""
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    assert await a.finish(uid, "a", started=True) is True
    marker = await a.done_marker(uid)
    assert marker
    assert await a.claim(uid, "a2", OWED_ALWAYS) is Claim.ACQUIRED  # an always-owed resume holds the lease now
    assert await b.claim(uid, "b", OWED_ALWAYS) is Claim.HELD
    assert b.held_marker["b"] == marker
    fresh = f"{uid}-fresh"
    assert await a.claim(fresh, "x", OWED_ALWAYS) is Claim.ACQUIRED
    assert await b.claim(fresh, "y", OWED_ALWAYS) is Claim.HELD
    assert b.held_marker["y"] == 0, "no marker: 0"


async def test_start_fences_beyond_the_pool_size_do_not_exhaust_it(monkeypatch, uid) -> None:
    """The fence holds the connector's lock on one pooled connection and extends the lease on that same connection:
    asking for more fences at once than the pool has connections must neither deadlock nor time out (a fence that took
    a second connection while holding the first waits on the pool, which the other fences are holding)."""
    from tests.integration.pg_runtime.conftest import URL

    if not URL:
        from tests.support.require_service import missing

        missing("PG_RUNTIME_TEST_URL is not set")
    size = 4
    monkeypatch.setenv("PG_CORE_URL", URL)
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_POOL_MAX", str(size))
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    store = PgResumeClaimStore(_LOG, PgState(RuntimeDb()))
    store.lease_seconds = 30
    ids = [f"{uid}-{n}" for n in range(size * 3)]
    for i in ids:
        assert await store.claim(i, f"t-{i}", 0) is Claim.ACQUIRED
    results = await asyncio.wait_for(
        asyncio.gather(*[store.renew(i, f"t-{i}", owed_since_ms=1) for i in ids]), 30
    )
    assert results == [Renewal.OK] * len(ids)
