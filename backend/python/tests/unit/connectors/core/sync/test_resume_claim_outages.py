"""The boot resume claim through a store outage: the PostgreSQL ride-out and lanes, and waits that count from the answer.

Each case fails on the code before the change that these tests came with (the PostgreSQL store had no ride-out and no lanes,
and every wait for a shut store ended a fixed time after the trip).
"""
from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    Claim,
    PgResumeClaimStore,
    Renewal,
    ResumeClaim,
    ResumeClaimStore,
    ResumeHandle,
    StartOutcome,
)
from app.core.db.errors import (
    CommitOutcomeUnknown,
    ConnectionLost,
    LockTimeout,
    TooManyConnections,
)
from tests.support.settle import settle

_LOG = logging.getLogger("test_outages")


class _Tx:
    """A transaction of the claim's own statements: every lease is won, nothing is marked."""

    async def get(self, _key: str) -> None:
        return None

    async def fetchval(self, *_a: object) -> int:
        return 1

    async def execute(self, *_a: object) -> None:
        return None

    async def lock_renew(self, *_a: object) -> bool:
        return True


class _State:
    """A ``PgState`` whose connections fail with ``error`` while ``failing`` is set, and answer after ``work`` seconds."""

    def __init__(self, error: Exception | None = None, work: float = 0.0) -> None:
        self.error, self.work = error, work
        self.attempts = 0
        self.back_after: int | None = None  # the attempt after which the server answers
        self.in_flight = 0
        self.peak = 0

    def _maybe_back(self) -> None:
        if self.back_after is not None and self.attempts > self.back_after:
            self.error = None

    def locked(self, *_a: object, **_k: object) -> _Locked:
        return _Locked(self)

    async def lock_renew(self, *_a: object) -> bool:
        self.attempts += 1
        self._maybe_back()
        if self.error is not None:
            raise self.error
        return True


class _Locked:
    def __init__(self, state: _State) -> None:
        self.state = state

    async def __aenter__(self) -> _Tx:
        st = self.state
        st.attempts += 1
        st._maybe_back()
        st.in_flight += 1
        st.peak = max(st.peak, st.in_flight)
        if st.error is not None:
            st.in_flight -= 1
            raise st.error
        await asyncio.sleep(st.work)
        return _Tx()

    async def __aexit__(self, *_exc: object) -> None:
        self.state.in_flight -= 1


def _pg(state: _State, monkeypatch: pytest.MonkeyPatch, pool: int | None = None) -> PgResumeClaimStore:
    if pool is None:
        monkeypatch.delenv("PG_POOL_MAX", raising=False)
    else:
        monkeypatch.setenv("PG_POOL_MAX", str(pool))
    store = PgResumeClaimStore(_LOG, state)
    store.lease_seconds = 5
    return store


@pytest.fixture
def ride_out(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """The production ride-out (the module's tests turn it off), with short pauses."""
    monkeypatch.setattr(rc, "_RIDE_OUT_MAX_SECONDS", 20.0)
    real_sleep = asyncio.sleep

    async def quick(seconds: float) -> None:
        await real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(rc.asyncio, "sleep", quick)


class TestPostgresRideOut:
    @pytest.mark.parametrize("op", ["claim", "renew", "renew_fence", "finish"])
    async def test_a_reset_connection_is_asked_again_until_the_server_is_back(
        self, monkeypatch: pytest.MonkeyPatch, ride_out: None, op: str
    ) -> None:
        import asyncpg

        state = _State(error=asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"))
        store = _pg(state, monkeypatch)

        state.back_after = 6  # the failover is over after this many attempts
        if op == "claim":
            assert await store.claim("c1", "t", 0) is Claim.ACQUIRED
        elif op == "renew":
            assert await store.renew("c1", "t") is Renewal.OK
        elif op == "renew_fence":
            assert await store.renew("c1", "t", owed_since_ms=1) is Renewal.OK
        else:
            assert await store.finish("c1", "t", started=False) is True
        assert state.attempts >= 6, "asked again, not given up on"
        assert not store.tripped and store._errors == 0, "a ride-out is not an error of the store"

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionRefusedError("refused"),
            ConnectionResetError("reset"),
            OSError("unreachable"),
            ConnectionLost("cannot connect", retry_safe=True),  # what the runtime raises for a lost or refused connection
            CommitOutcomeUnknown("connection lost after COMMIT was sent"),
        ],
    )
    async def test_refused_and_reset_connections_count_as_a_failover(
        self, monkeypatch: pytest.MonkeyPatch, ride_out: None, error: Exception
    ) -> None:
        state = _State(error=error)
        store = _pg(state, monkeypatch)
        task = asyncio.create_task(store.claim("c1", "t", 0))
        await settle(asyncio.sleep(0.05))
        assert not task.done(), "still being asked again"
        state.error = None
        assert await task is Claim.ACQUIRED

    async def test_a_server_that_is_down_for_the_whole_ride_out_shuts_the_store_at_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = _State(error=ConnectionRefusedError("refused"))
        store = _pg(state, monkeypatch)
        store.lease_seconds = 1  # the ride-out is the lease, up to 20 s
        monkeypatch.setattr(rc, "_RIDE_OUT_MAX_SECONDS", 0.3)
        assert await store.claim("c1", "t", 0) is Claim.ERROR
        assert store.tripped, "refused for the whole ride-out with no answer: the store is down, not blipping"
        await store.close()

    async def test_an_error_the_server_answers_with_is_not_asked_again(self, monkeypatch: pytest.MonkeyPatch, ride_out: None) -> None:
        state = _State(error=RuntimeError("syntax error at or near"))
        store = _pg(state, monkeypatch)
        assert await store.claim("c1", "t", 0) is Claim.ERROR
        assert state.attempts == 1
        await store.close()

    async def test_a_wait_for_the_connectors_lock_that_ran_out_is_contention_not_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A peer's claim of the same connector is still in its transaction (seconds, on a slow server): asked again after
        a pause, and never counted towards the breaker."""
        monkeypatch.setattr(rc, "_BACKPRESSURE_PAUSES", (0.0, 0.0, 0.0))
        state = _State(error=LockTimeout("canceling statement due to lock timeout"))
        state.back_after = 2
        store = _pg(state, monkeypatch)
        assert await store.claim("c1", "t", 0) is Claim.ACQUIRED
        assert state.attempts >= 3 and store._errors == 0 and not store.tripped
        await store.close()

    async def test_a_full_server_is_not_asked_again(self, monkeypatch: pytest.MonkeyPatch, ride_out: None) -> None:
        state = _State(error=TooManyConnections())  # every attempt forks a backend on a server that is already full
        store = _pg(state, monkeypatch)
        assert await store.claim("c1", "t", 0) is Claim.ERROR
        assert state.attempts == 1
        await store.close()

    async def test_a_timeout_is_not_a_failover(self, monkeypatch: pytest.MonkeyPatch, ride_out: None) -> None:
        state = _State(error=TimeoutError())  # (a TimeoutError is an OSError: it must not be asked again for 20 s)
        store = _pg(state, monkeypatch)
        assert await store.claim("c1", "t", 0) is Claim.ERROR
        assert state.attempts == 1
        await store.close()


class TestPostgresLanes:
    @pytest.mark.parametrize("pool", [2, 4, 10, 20, 100])
    def test_the_lanes_never_hold_more_operations_than_the_pool_has_connections(
        self, monkeypatch: pytest.MonkeyPatch, pool: int
    ) -> None:
        store = _pg(_State(), monkeypatch, pool=pool)
        total = store._slots._value + store._priority_slots._value
        assert total == pool and store._priority_slots._value >= 1 and store._slots._value >= 1

    async def test_operations_wait_for_a_lane_instead_of_for_a_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = _State(work=0.05)
        store = _pg(state, monkeypatch, pool=4)
        await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(12)])
        assert state.peak <= 3, "claims use the normal lane: 3 of the pool's 4 connections"

    async def test_the_wait_for_a_lane_is_not_part_of_the_calls_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pool of 2 (1 lane): five claims of 0.15 s each take 0.75 s in all, under a budget of 0.4 s per call. Counted from
        the moment it was asked, the fourth would have timed out (and read as a dead server); counted from the moment it
        runs, none does."""
        monkeypatch.setattr(rc, "_PG_CALL_SECONDS", 0.4)
        state = _State(work=0.15)
        store = _pg(state, monkeypatch, pool=2)
        results = await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(5)])
        assert results == [Claim.ACQUIRED] * 5
        assert not store.tripped and store._errors == 0
        await store.close()

    async def test_a_renew_is_not_held_up_by_a_queue_of_claims(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = _State(work=0.2)
        store = _pg(state, monkeypatch, pool=4)
        claims = [asyncio.create_task(store.claim(f"c{i}", f"t{i}", 0)) for i in range(9)]
        await asyncio.sleep(0.05)
        assert await store.renew("held", "t") is Renewal.OK
        assert not all(c.done() for c in claims), "the renew was answered while the claims were still queued: its own lane"
        await asyncio.gather(*claims)
        await store.close()

    async def test_a_server_slower_than_the_old_budget_is_not_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert rc._PG_CALL_SECONDS > rc._CALL_SECONDS, "a slow healthy server is not a dead one"


class TestWaitsCountFromTheAnswer:
    @staticmethod
    def _store() -> ResumeClaimStore:
        client = MagicMock()
        client.register_script = lambda _lua: AsyncMock()
        client.set = AsyncMock(side_effect=ConnectionError("down"))
        return ResumeClaimStore(_LOG, client, "")

    async def test_a_finish_asked_again_is_not_given_up_on_because_the_outage_was_long(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The finish's budget for asking again is for a store that answers: an outage as long as the store is waited for
        never uses it up. Before, its deadline ran from the first failure, so a finish queued behind a 60 s outage gave up
        on its marker and a peer's takeover started the connector again."""
        now = {"t": 1000.0}
        monkeypatch.setattr(rc, "_clock", lambda: now["t"])
        store = self._store()
        claim = ResumeClaim(_LOG, store)
        handle = ResumeHandle("c1", "tok")
        calls: list[float] = []

        async def finish(*_a: object, **_k: object) -> bool | None:
            calls.append(now["t"])
            return True if not store.tripped else None

        store.finish = finish  # type: ignore[method-assign]
        store._park()
        with caplog.at_level(logging.ERROR, logger="test_outages"):
            await claim.finish(handle, StartOutcome.STARTED)
            await settle(asyncio.sleep(0.6))  # the first retry is waiting for the store
            now["t"] += 10_000  # the outage outlasts every budget there is for asking
            store._tripped = False
            assert store._recovered is not None
            store._recovered.set()  # the probe saw the store answer
            assert await claim.wait_finishers(5) == 0
        assert len(calls) >= 2 and calls[-1] > 1000.0 + 9_999, "asked again after the answer"
        assert handle.finished
        assert not [r for r in caplog.records if "did not answer the finish" in r.getMessage()]
        await store.close()

    async def test_a_fence_that_gets_one_more_blip_after_the_outage_is_asked_again_not_deferred(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fence's budget for asking again counts from the answer too: a blip right after a long outage (the store
        answering the probe, then one renew that times out) must not read as "the lease could not be confirmed"."""
        now = {"t": 1000.0}
        monkeypatch.setattr(rc, "_clock", lambda: now["t"])
        store = self._store()
        claim = ResumeClaim(_LOG, store)
        handle = ResumeHandle("c1", "tok", owed_since_ms=5)
        replies = iter([Renewal.ERROR, Renewal.ERROR, Renewal.OK])

        async def renew(*_a: object, **_k: object) -> Renewal:
            reply = next(replies)
            if reply is Renewal.ERROR and not store.tripped and now["t"] < 1100:
                store._park()  # the first failure shuts the store
            return reply

        store.renew = renew  # type: ignore[method-assign]
        task = asyncio.create_task(claim.still_ours(handle))
        await settle(asyncio.sleep(0.05))
        assert not task.done(), "parked"
        now["t"] += 10_000
        store._tripped = False
        assert store._recovered is not None
        store._recovered.set()
        assert await asyncio.wait_for(task, 5) is True
        assert not handle.lost
        await store.close()

    async def test_the_second_of_two_outages_is_parked_again_and_ends_when_the_store_answers(self) -> None:
        store = self._store()
        store.park_max_seconds = 60
        store._park()
        store._tripped = False
        store.recoveries = 1  # it answered once already
        store._park()
        assert store.tripped and not store.gave_up, "not given up on because it came back once"
        await store.close()

    async def test_a_store_down_for_the_whole_wait_sends_the_parked_on_unclaimed(self) -> None:
        store = self._store()
        store.park_max_seconds = 0.1
        with patch.object(rc, "_PROBE_EVERY_SECONDS", 0.02):
            store._park()
            assert await asyncio.wait_for(store.wait_recovered(), 3) is False
        assert store.gave_up
        await store.close()


class TestATakeoverWithNoSnapshotOfTheHolder:
    async def test_it_reads_no_marker_before_it_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A marker read at the start of the wait is a read after the claim that decided to wait (a holder that finishes in
        between is in it). With no snapshot from a claim that saw the holder, nothing is read and nothing skips the resume
        until a claim finds the holder holding."""
        events: list[str] = []
        store = ResumeClaimStore(_LOG, None, "")
        store.lease_seconds = 4
        claim = ResumeClaim(_LOG, store)

        async def done_marker(_cid: str, *, strict: bool = False) -> int | None:
            events.append("read")
            return None

        real_sleep = asyncio.sleep

        async def sleep(seconds: float) -> None:
            events.append("sleep")
            await real_sleep(0)

        async def decide(*_a: object, **_k: object) -> tuple[Claim, None]:
            events.append("claim")
            return Claim.DONE, None

        store.done_marker = done_marker  # type: ignore[method-assign]
        monkeypatch.setattr(claim, "decide", decide)
        monkeypatch.setattr(rc.asyncio, "sleep", sleep)
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await claim.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is False
        assert events[0] == "sleep", events
        assert events[:3] == ["sleep", "read", "claim"]


class TestEachOutageIsItsOwn:
    """What a store that answers and fails again, or answers with one blip, may not carry over from the outage before."""

    @staticmethod
    def _flaky_store(answers: dict) -> ResumeClaimStore:
        client = MagicMock()
        client.register_script = lambda _lua: AsyncMock()

        async def probe(*_a: object, **_k: object) -> bool:
            if not answers["up"]:
                raise ConnectionError("down")
            return True

        client.set = probe
        return ResumeClaimStore(_LOG, client, "")

    async def test_the_wait_is_counted_from_each_trip_not_from_the_first_of_the_boot(self) -> None:
        answers = {"up": False}
        store = self._flaky_store(answers)
        store.park_max_seconds = 1.0
        with patch.object(rc, "_PROBE_EVERY_SECONDS", 0.02):
            store._park()
            answers["up"] = True
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
            await asyncio.sleep(1.2)  # longer than the whole wait: a deadline kept from the first trip is over by now
            answers["up"] = False
            store._park()
            await asyncio.sleep(0.3)
            assert store.tripped and not store.gave_up, "the second outage has its own wait"
            answers["up"] = True
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
        await store.close()

    async def test_a_store_that_answers_has_its_error_count_cleared(self) -> None:
        """One failure after an answer is the first of three, not the third: the count the outage left is gone."""
        answers = {"up": False}
        store = self._flaky_store(answers)
        with patch.object(rc, "_PROBE_EVERY_SECONDS", 0.02):
            for i in range(3):
                store._trip("claim", ConnectionError(f"down {i}"), started=time.monotonic() + i)
            assert store.tripped
            answers["up"] = True
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
        assert not store.tripped and store._errors == 0
        store._trip("claim", ConnectionError("one blip"), started=time.monotonic() + 10)
        assert not store.tripped, "a single error after an answer must not shut the store again"
        await store.close()

    async def test_the_budget_for_asking_a_claim_again_counts_from_the_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A claim parked for longer than the budget for asking again is still asked again when the store answers with one
        blip, not handed back as UNRESOLVED (nothing started, the connector left to a waiter)."""
        now = {"t": 1000.0}
        monkeypatch.setattr(rc, "_clock", lambda: now["t"])
        monkeypatch.setattr(rc, "_REASK_PAUSES", (0.0,))
        store = self._flaky_store({"up": True})
        claim = ResumeClaim(_LOG, store)
        replies = iter([Claim.ERROR, Claim.ACQUIRED])

        async def claim_once(*_a: object, **_k: object) -> Claim:
            return next(replies)

        async def nothing(*_a: object, **_k: object) -> None:
            return None

        store.claim = claim_once  # type: ignore[method-assign]
        store.finish = nothing  # type: ignore[method-assign]
        store.done_marker = nothing  # type: ignore[method-assign]
        store._park()
        task = asyncio.create_task(claim.decide("c1"))
        await settle(asyncio.sleep(0.05))
        assert not task.done(), "parked"
        now["t"] += 10_000  # far past the budget for asking again
        store._tripped = False
        assert store._recovered is not None
        store._recovered.set()
        outcome, handle = await asyncio.wait_for(task, 5)
        assert outcome is Claim.ACQUIRED and handle is not None
        if handle.heartbeat is not None:
            handle.heartbeat.cancel()
        await store.close()
