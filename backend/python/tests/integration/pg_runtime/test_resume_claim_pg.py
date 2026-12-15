"""The boot resume claim on PostgreSQL state (``REDIS_MODE=postgres``): two ``PgState`` objects stand for two processes.

The same contract as tests/integration/coordination/test_resume_claim_redis.py: one resume per connector, a stalled holder is
fenced, a webhook connector is never skipped, and ``finish`` writes the marker before the lease goes, so a claimer that wins
the lease afterwards finds it."""

import asyncio
import logging

import pytest

from app.connectors.core.sync.resume_claim import OWED_ALWAYS, Claim, PgResumeClaimStore, Renewal, ResumeClaim, StartOutcome
from app.services.pg_runtime import RuntimeDb
from app.services.pg_state import PgState

_LOG = logging.getLogger("resume_claim_pg")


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
    await asyncio.sleep(2.5)  # the lease lapses; nobody takes it
    assert await a.finish(uid, "a", started=True) is True
    assert await b.claim(uid, "b", 0) is Claim.DONE


async def test_a_stalled_holder_is_fenced(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    await asyncio.sleep(2.5)  # past the lease, no renewal
    assert await b.claim(uid, "b", 0) is Claim.ACQUIRED
    assert await a.renew(uid, "a") is Renewal.GONE
    assert await a.finish(uid, "a", started=True) is False  # writes no marker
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
    await asyncio.sleep(2.5)  # the lease lapses
    async with a._state.locked(a._lock_name(uid)):
        finish = asyncio.create_task(a.finish(uid, "a", started=True))
        await asyncio.sleep(0.5)
        assert not finish.done(), "the finish must wait for whoever holds the connector's lock"
    assert await asyncio.wait_for(finish, 5) is True


async def test_the_lapsed_finish_writes_the_acquire_time_not_the_finish_time(two, uid) -> None:
    a, b = two
    assert await a.claim(uid, "a", 0) is Claim.ACQUIRED
    acquired = a._acquired_at["a"]
    await asyncio.sleep(2.5)
    assert await a.finish(uid, "a", started=True) is True
    marker = await b.done_marker(uid)
    assert marker == acquired
    assert await b.claim(uid, "b", acquired + 1) is Claim.ACQUIRED, "an interruption after the start is still owed"
