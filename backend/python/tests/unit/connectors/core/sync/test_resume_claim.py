"""A boot resume runs once per connector across processes.

A rolling deploy starts a second connector-service process minutes after the first, and each
resumed every connector: one S3 full sync at 18:28 and a second at 18:31, the "buckets skipped"
notice twice. Nothing else excludes two processes on the boot path.

The store here is a fake with the real store's semantics (one atomic step per call, a fencing
token, a clock a test moves). The same flows run against real Redis, and the real scripts, in
tests/integration/coordination/test_resume_claim_redis.py.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync.resume_claim import (
    _BACKPRESSURE_PAUSES as _REAL_BACKPRESSURE_PAUSES,  # before any test patches it
)
from app.connectors.core.sync.resume_claim import (
    _RIDE_OUT_MAX_SECONDS as _REAL_RIDE_OUT_MAX_SECONDS,
)
from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    Claim,
    Renewal,
    ResumeClaim,
    ResumeClaimStore,
    StartOutcome,
)
from app.connectors.core.sync.sync_coordinator import Admission, SyncLease
from app.connectors.core.sync.sync_dispatcher import SubmitResult
from app.connectors_main import resume_sync_services
from tests.support.log_capture import failure_line, logged_line
from tests.support.settle import settle

_LOG = logging.getLogger("test")
_REAL_SLEEP = asyncio.sleep  # before any test patches it


@contextlib.contextmanager
def _park_for(seconds: float):  # noqa: ANN202
    """How long connectors wait for a shut store, for the stores built inside the block."""
    real = ResumeClaimStore.__init__

    def init(self, *a, **k) -> None:
        real(self, *a, **k)
        self.park_max_seconds = seconds

    with patch.object(ResumeClaimStore, "__init__", init):
        yield


@pytest.fixture(autouse=True)
def _no_transient_pauses():  # noqa: ANN202
    """A connection error is asked again after pauses of about 3 s; tests that count errors do not wait for them."""
    with patch("app.connectors.core.sync.resume_claim._BACKPRESSURE_PAUSES", ()), patch(
        "app.connectors.core.sync.resume_claim._RIDE_OUT_MAX_SECONDS", 0.0
    ), patch("app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.02), _park_for(0.1):
        yield


def _no_warning(records: list[logging.LogRecord], *values: str) -> None:
    """No WARNING-or-above line says any of ``values`` (an empty capture is fine: the path may log nothing at all)."""
    hits = [r.getMessage() for r in records if r.levelno >= logging.WARNING and any(v in r.getMessage() for v in values)]
    assert not hits, hits


class FakeStore(ResumeClaimStore):
    """The key space every fake "process" shares; ``now`` is in seconds and moved by the test."""

    def __init__(self) -> None:
        super().__init__(_LOG, None, "")
        self.now = 1000.0
        self.lease: dict[str, tuple[str, float]] = {}
        self.done: dict[str, tuple[int, float]] = {}
        self.down = False
        self.blip = False  # the next renew cannot be answered
        self.lose_reply = False  # the next claim runs on the server but its reply never arrives
        self.deny_renew = 0  # the next N renews find the lease gone, whatever the clock says
        self.calls = 0
        self.closed = False
        self.calls_after_close = 0

    def _live(self, table: dict, key: str):  # noqa: ANN202
        entry = table.get(key)
        return entry if entry and entry[1] > self.now else None

    async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
        self.calls += 1
        if self.closed:
            self.calls_after_close += 1
        if self.down or self.tripped:
            self.tripped = True
            return Claim.ERROR
        marker = self._live(self.done, connector_id)
        if marker and owed_since_ms <= marker[0]:
            return Claim.DONE
        if self._live(self.lease, connector_id):
            self.held_marker[token] = marker[0] if marker else 0  # what the claim itself saw
            return Claim.HELD
        self.lease[connector_id] = (token, self.now + self.lease_seconds)
        if self.lose_reply:
            self.lose_reply = False
            return Claim.ERROR
        return Claim.ACQUIRED

    async def renew(self, connector_id: str, token: str, *, owed_since_ms: int | None = None) -> Renewal:
        if self.down or self.blip:
            self.blip = False
            return Renewal.ERROR
        if self.deny_renew:
            self.deny_renew -= 1
            return Renewal.GONE
        held = self._live(self.lease, connector_id)
        if not held or held[0] != token:
            return Renewal.GONE
        marker = self._live(self.done, connector_id)
        if owed_since_ms is not None and marker and owed_since_ms <= marker[0]:
            return Renewal.COVERED
        self.lease[connector_id] = (token, self.now + self.lease_seconds)
        return Renewal.OK

    async def finish(self, connector_id: str, token: str, *, started: bool) -> bool:
        held = self._live(self.lease, connector_id)
        if not held or held[0] != token:
            if started:  # the start happened whoever holds the lease now: its record is written, a peer's lease stays
                self.done[connector_id] = (int(self.now * 1000), self.now + self.window_seconds)
            return not held and started
        if started:
            self.done[connector_id] = (int(self.now * 1000), self.now + self.window_seconds)
        del self.lease[connector_id]
        return True

    async def done_marker(self, connector_id: str, *, strict: bool = False) -> int | None:
        if strict and getattr(self, 'marker_read_fails', False):
            raise ConnectionError('cannot read')
        marker = self._live(self.done, connector_id)
        return marker[0] if marker else None

    async def close(self) -> None:
        self.closed = True


def _claim(store: FakeStore | None) -> ResumeClaim:
    return ResumeClaim(_LOG, store)


async def _die(claim: ResumeClaim, handle) -> None:
    """The holder's process vanishes: its heartbeat stops and nothing is released."""
    await claim._stop(handle)


class TestTheClaim:
    async def test_two_processes_deciding_at_once_give_exactly_one_resume(self) -> None:
        store = FakeStore()
        (da, ha), (db, hb) = await asyncio.gather(_claim(store).decide("c1"), _claim(store).decide("c1"))
        assert sorted([da.value, db.value]) == ["acquired", "held"]
        for handle in (ha, hb):
            if handle:
                await _claim(store).finish(handle, StartOutcome.FAILED)

    async def test_a_process_booting_after_the_resume_started_skips_it(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await a.finish(handle, StartOutcome.STARTED)
        store.now += 180  # the observed gap between the two pods' syncs
        assert (await b.decide("c1"))[0] is Claim.DONE

    async def test_the_marker_lapses_with_the_window(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], StartOutcome.STARTED)
        store.now += store.window_seconds + 1
        assert (await b.decide("c1"))[0] is Claim.ACQUIRED

    @pytest.mark.parametrize("outcome", [StartOutcome.COVERED, StartOutcome.QUEUED, StartOutcome.FAILED])
    async def test_a_resume_that_did_not_start_leaves_no_marker(self, outcome: StartOutcome) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], outcome)
        assert (await b.decide("c1"))[0] is Claim.ACQUIRED

    async def test_nothing_to_start_still_counts_as_resumed(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], StartOutcome.NOT_REQUESTED)
        assert (await b.decide("c1"))[0] is Claim.DONE

    async def test_a_holder_that_dies_mid_resume_lets_a_peer_resume(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        assert (await b.decide("c1"))[0] is Claim.HELD
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        assert (await b.decide("c1"))[0] is Claim.ACQUIRED

    async def test_a_stalled_holder_cannot_overwrite_the_peer_that_took_over(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, stalled = await a.decide("c1")
        await _die(a, stalled)
        store.now += store.lease_seconds + 1  # the event loop was blocked past the lease
        _, mine = await b.decide("c1")
        assert await a.still_ours(stalled) is False  # the fence: it must not start anything
        await a.finish(stalled, StartOutcome.COVERED)  # nothing started, so its late finish writes nothing
        assert (await b.decide("c1"))[0] is Claim.HELD
        await b.finish(mine, StartOutcome.STARTED)
        assert (await a.decide("c1"))[0] is Claim.DONE

    async def test_a_holder_that_started_records_it_while_a_peer_holds_the_lease(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, mine = await a.decide("c1")
        await _die(a, mine)
        store.now += store.lease_seconds + 1
        _, theirs = await b.decide("c1")
        await a.finish(mine, StartOutcome.STARTED)  # its finish lands while the peer holds the lease
        assert "c1" in store.done and store.lease["c1"][0] == theirs.token
        await b.finish(theirs, StartOutcome.COVERED)
        assert (await b.decide("c1"))[0] is Claim.DONE

    async def test_an_interruption_after_the_marker_is_owed_again(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], StartOutcome.STARTED)
        marker = store.done["c1"][0]
        assert (await b.decide("c1", owed_since_ms=marker - 1))[0] is Claim.DONE  # a stale snapshot of what A served
        assert (await b.decide("c1", owed_since_ms=marker + 1))[0] is Claim.ACQUIRED  # killed after the marker

    async def test_a_webhook_connector_is_never_skipped_by_the_marker(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], StartOutcome.STARTED)
        assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.ACQUIRED

    async def test_connectors_do_not_share_a_claim(self) -> None:
        store = FakeStore()
        assert (await _claim(store).decide("c1"))[0] is Claim.ACQUIRED
        assert (await _claim(store).decide("c2"))[0] is Claim.ACQUIRED

    async def test_with_no_store_every_connector_resumes(self) -> None:
        assert await _claim(None).decide("c1") == (Claim.ERROR, None)


class TestAStoreThatCannotAnswerIsNotATakeover:
    """A renew that errors says nothing about who holds the lease. Treating it as "taken over" lost the resume."""

    async def test_one_failed_renew_at_the_fence_still_starts(self) -> None:
        store = FakeStore()
        a = _claim(store)
        _, handle = await a.decide("c1")
        store.blip = True
        assert await a.still_ours(handle) is True
        assert not handle.lost
        await a.finish(handle, StartOutcome.STARTED)

    async def test_a_gone_lease_does_fence(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        await b.decide("c1")
        assert await a.still_ours(handle) is False and handle.lost

    async def test_a_blip_in_the_heartbeat_does_not_latch_the_loss(self) -> None:
        store = FakeStore()
        a = _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.blip = True
        store.lease_seconds = 1
        answers: list[Renewal] = []
        two_answers = asyncio.Event()
        real_renew, real_sleep = store.renew, asyncio.sleep

        async def renew(*args, **kwargs) -> Renewal:
            answer = await real_renew(*args, **kwargs)
            answers.append(answer)
            if len(answers) >= 2:
                two_answers.set()
            return answer

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop), patch.object(store, "renew", renew):
            handle.heartbeat = asyncio.create_task(a._heartbeat(handle))
            await asyncio.wait_for(two_answers.wait(), 5)  # one pass hit the blip, the next saw the lease intact
            await _die(a, handle)
        assert answers[:2] == [Renewal.ERROR, Renewal.OK]
        assert not handle.lost

    async def test_the_waiter_keeps_watching_through_one_error(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        real = store.claim
        calls = 0

        async def flaky(*args, **kwargs):  # noqa: ANN202
            nonlocal calls
            calls += 1
            return Claim.ERROR if calls == 1 else await real(*args, **kwargs)

        resume = AsyncMock(return_value=StartOutcome.STARTED)
        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", AsyncMock()), patch.object(store, "claim", flaky):
            assert await b.wait_for_takeover("c1", resume) is True


class TestStoreDown:
    async def test_the_store_is_down_every_connector_resumes(self) -> None:
        store = FakeStore()
        store.down = True
        claim = _claim(store)
        results = [(await claim.decide(f"c{i}"))[0] for i in range(50)]
        assert set(results) == {Claim.ERROR}
        assert store.tripped

    async def test_one_timeout_does_not_end_the_store_but_three_in_a_row_do(self) -> None:
        client = MagicMock()
        outcomes = iter([ConnectionError(), "acquired", ConnectionError(), ConnectionError(), ConnectionError()])

        async def run_script(*_a, **_k):  # noqa: ANN202
            out = next(outcomes)
            if isinstance(out, Exception):
                raise out
            return out

        client.register_script = lambda _lua: run_script
        store = ResumeClaimStore(_LOG, client, "")
        assert await store.claim("c1", "t1", 0) is Claim.ERROR and not store.tripped
        assert await store.claim("c2", "t2", 0) is Claim.ACQUIRED  # the count of errors in a row starts over
        for _ in range(3):
            await store.claim("c3", "t3", 0)
        assert store.tripped
        assert await store.claim("c4", "t4", 0) is Claim.ERROR  # and nothing more is asked of the server
    async def test_an_unreachable_store_costs_one_timeout_not_one_per_connector(self) -> None:
        """Boot stays fast: the real store answers ERROR at once after its first failure."""
        client = MagicMock()
        calls = 0

        async def hang(*_a, **_k):  # noqa: ANN202
            nonlocal calls
            calls += 1
            await asyncio.sleep(60)

        client.register_script = lambda _lua: hang
        with patch("app.connectors.core.sync.resume_claim._REDIS_CALL_BACKSTOP_SECONDS", 0.05):
            store = ResumeClaimStore(_LOG, client, "")
            claim = _claim(store)
            results = [(await claim.decide(f"c{i}"))[0] for i in range(200)]
        assert set(results) == {Claim.ERROR}
        assert calls == 6  # each of the first three claims is asked twice; the other 197 never reach the server

    async def test_open_without_a_reachable_store_returns_none_once(self) -> None:
        from app.services.messaging.config import RedisConfig

        with patch(
            "app.services.redis.connection_provider_factory.get_prepared_redis_provider",
            AsyncMock(side_effect=ConnectionError("refused")),
        ):
            assert await ResumeClaimStore.open(MagicMock(), RedisConfig()) is None


class TestTheBreaker:
    """The store is shut after three failures in a row, and a stalled event loop is not a failure of the store."""

    async def test_a_blocked_event_loop_does_not_trip_a_healthy_store(self) -> None:
        """Calls in flight while the loop is blocked all expire together when it wakes, on a store that is fine."""
        import time as _time

        async def healthy(*_a, **_k):  # noqa: ANN202
            await asyncio.sleep(0.02)
            return "acquired"

        client = MagicMock()
        client.register_script = lambda _lua: healthy
        with patch("app.connectors.core.sync.resume_claim._REDIS_CALL_BACKSTOP_SECONDS", 0.5):
            store = ResumeClaimStore(_LOG, client, "")

            async def block() -> None:
                await asyncio.sleep(0.01)
                _time.sleep(1.2)  # one connector's blocking init

            blocker = asyncio.create_task(block())
            claims = await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(20)])
            await blocker
        assert set(claims) == {Claim.ACQUIRED}
        assert not store.tripped

    async def test_a_store_that_really_is_down_still_trips(self) -> None:
        async def down(*_a, **_k):  # noqa: ANN202
            raise ConnectionError("refused")

        client = MagicMock()
        client.register_script = lambda _lua: down
        store = ResumeClaimStore(_LOG, client, "")
        for i in range(3):
            assert await store.claim(f"c{i}", "t", 0) is Claim.ERROR
        assert store.tripped

    async def test_a_shut_store_stays_shut_for_the_rest_of_the_boot(self) -> None:
        """The log line promises "the rest of this boot resumes without it": nothing is asked of the server again,
        however much later, so no retry window is opened for a connector of this boot."""
        calls = 0

        async def flaky(*_a, **_k):  # noqa: ANN202
            nonlocal calls
            calls += 1
            if calls <= 3:
                raise ConnectionError("down")
            return "acquired"

        client = MagicMock()
        client.register_script = lambda _lua: flaky
        store = ResumeClaimStore(_LOG, client, "")
        for i in range(3):
            await store.claim(f"c{i}", "t", 0)
        assert store.tripped
        with patch("app.connectors.core.sync.resume_claim.time.monotonic", return_value=time.monotonic() + 3600):
            assert await store.claim("c9", "t", 0) is Claim.ERROR and store.tripped
        assert calls == 3

    async def test_the_trip_ends_the_retries_of_a_call_in_flight(self) -> None:
        """A call riding out a refused connection stops asking the moment another call shuts the store."""

        async def refused(*_a, **_k):  # noqa: ANN202
            raise ConnectionError("refused")

        client = MagicMock()
        client.register_script = lambda _lua: refused
        with patch("app.connectors.core.sync.resume_claim._RIDE_OUT_MAX_SECONDS", 30.0):
            store = ResumeClaimStore(_LOG, client, "")
            call = asyncio.create_task(store.claim("c1", "t", 0))
            await asyncio.sleep(0.3)
            assert not call.done(), "riding the outage out"
            store.tripped = True
            assert await settle(call) is Claim.ERROR  # ended by the trip: the ride-out is 30 s, the backstop 20

    async def test_one_event_that_fails_many_calls_in_flight_counts_once(self) -> None:
        """A failover or a reset connection fails every call in flight at once: that is one blip, not three in a row."""
        event = asyncio.Event()

        async def fail_together(*_a, **_k):  # noqa: ANN202
            await event.wait()
            raise ConnectionError("reset by peer")

        client = MagicMock()
        client.register_script = lambda _lua: fail_together
        store = ResumeClaimStore(_LOG, client, "")
        calls = [asyncio.create_task(store.claim(f"c{i}", "t", 0)) for i in range(12)]
        await asyncio.sleep(0.05)  # every call is in flight
        event.set()
        assert set(await asyncio.gather(*calls)) == {Claim.ERROR}
        assert not store.tripped
        assert store._errors == 1

    async def test_failures_that_follow_one_another_still_trip_after_a_burst(self) -> None:
        event = asyncio.Event()
        gate = {"open": False}

        async def down(*_a, **_k):  # noqa: ANN202
            if not gate["open"]:
                await event.wait()
            raise ConnectionError("refused")

        client = MagicMock()
        client.register_script = lambda _lua: down
        store = ResumeClaimStore(_LOG, client, "")
        burst = [asyncio.create_task(store.claim(f"c{i}", "t", 0)) for i in range(6)]
        await asyncio.sleep(0.05)
        event.set()
        await asyncio.gather(*burst)
        gate["open"] = True
        assert not store.tripped
        for i in range(2):  # calls made after the burst failed: the second and the third in a row
            await store.claim(f"d{i}", "t", 0)
        assert store.tripped


class TestAClaimTheStoreCannotAnswer:
    """A claim error on a store that has not shut is not a licence to resume: a peer may hold the connector or have
    finished it. The claim is asked again until the store answers; only a store the breaker has shut resumes unclaimed."""

    @pytest.fixture
    def clock(self) -> Iterator[dict]:
        real_sleep = asyncio.sleep
        holder: dict = {}

        async def sleep(seconds: float) -> None:
            holder["store"].now += seconds
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", sleep), patch(
            "app.connectors.core.sync.resume_claim._clock", lambda: holder["store"].now
        ):
            yield holder

    def _store(self, clock: dict, down_for: float, trip_after: int = 0) -> FakeStore:
        class Flaky(FakeStore):
            errors = 0

            async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
                if self.now < self.back_at:
                    self.errors += 1
                    if trip_after and self.errors >= trip_after:
                        self.tripped = True
                    return Claim.ERROR
                return await super().claim(connector_id, token, owed_since_ms)

            async def done_marker(self, connector_id: str) -> int | None:
                return None if self.now < self.back_at else await super().done_marker(connector_id)

        store = Flaky()
        store.back_at = store.now + down_for
        clock["store"] = store
        return store

    @pytest.mark.parametrize("down_for", [5.0, 15.0])
    async def test_a_claim_that_errors_for_an_outage_is_asked_again_and_resumes_once(self, clock: dict, down_for: float) -> None:
        store = self._store(clock, down_for)
        a, b = _claim(store), _claim(store)
        # Pod b already holds the connector (it claimed before the outage began).
        store.lease["c1"] = ("b-token", store.now + 10_000)
        decision, handle = await a.decide("c1")
        assert decision is Claim.HELD and handle is None, "once the store answers, the peer's claim is honoured"
        assert not store.tripped
        _ = b

    async def test_a_claim_that_errors_until_the_breaker_shuts_resumes_unclaimed(self, clock: dict) -> None:
        store = self._store(clock, 10_000.0, trip_after=3)
        decision, handle = await _claim(store).decide("c1")
        assert decision is Claim.ERROR and handle is None and store.tripped
        assert store.errors == 3

    async def test_the_asking_is_bounded_when_the_store_neither_answers_nor_shuts(self, clock: dict) -> None:
        store = self._store(clock, 10_000.0)  # never trips
        decision, _ = await _claim(store).decide("c1")
        assert decision is Claim.UNRESOLVED, "no start without the claim while the store has not been given up on"
        assert store.now - 1000.0 <= 62  # wall-clock-ok: the fake store clock, moved by the test's sleeps, not the host's

    async def test_a_peers_finished_resume_found_after_the_outage_is_not_started_again(self, clock: dict) -> None:
        store = self._store(clock, 5.0)
        store.done["c1"] = (int(store.now * 1000) + 10_000, store.now + 10_000)
        assert (await _claim(store).decide("c1"))[0] is Claim.DONE


class TestAFinishDuringAnOutage:
    """A finish the store cannot answer says nothing about the lease: the heartbeat keeps it and the finish is asked
    again, so the marker is written once the store is back and no peer's waiter takes the connector over."""

    @pytest.fixture
    def clock(self) -> Iterator[dict]:
        """A fake clock: every sleep advances the store's time, the finish's deadline reads it."""
        real_sleep = asyncio.sleep
        holder: dict = {}

        async def sleep(seconds: float) -> None:
            holder["store"].now += seconds
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", sleep), patch(
            "app.connectors.core.sync.resume_claim._clock", lambda: holder["store"].now
        ):
            yield holder

    def _store(self, clock: dict, outage: float) -> FakeStore:
        class Outage(FakeStore):
            def __init__(self) -> None:
                super().__init__()
                self.lease_seconds = 20
                self.outage_until = self.now + outage
                self.finish_calls = 0

            @property
            def out(self) -> bool:
                return self.now < self.outage_until

            async def renew(self, connector_id: str, token: str) -> Renewal:
                return Renewal.ERROR if self.out else await super().renew(connector_id, token)

            async def finish(self, connector_id: str, token: str, *, started: bool) -> bool | None:
                self.finish_calls += 1
                return None if self.out else await super().finish(connector_id, token, started=started)

        store = Outage()
        clock["store"] = store
        return store

    @pytest.mark.parametrize("outage", [5.0, 15.0])
    async def test_a_finish_that_fails_for_an_outage_keeps_the_heartbeat_and_writes_the_marker(
        self, clock: dict, outage: float, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = self._store(clock, outage)
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        store.now += 1  # the outage begins just after the claim
        store.outage_until = store.now + outage
        with caplog.at_level(logging.WARNING, logger="test"):
            await claim.finish(handle, StartOutcome.STARTED)
            assert handle.heartbeat is not None, "the heartbeat keeps the lease while the finish is asked again"
            await claim.wait_finishers()
        assert store.finish_calls > 1, "asked again"
        assert "c1" in store.done and "c1" not in store.lease, "the marker is written and the lease given back"
        assert (await _claim(store).decide("c1"))[0] is Claim.DONE
        _no_warning(caplog.records, "no longer held")
        assert not handle.lost

    async def test_a_store_that_never_comes_back_ends_the_retries_and_says_so(
        self, clock: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = self._store(clock, 10_000.0)
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        with caplog.at_level(logging.ERROR, logger="test"):
            await claim.finish(handle, StartOutcome.STARTED)
            await claim.wait_finishers()
        assert handle.heartbeat is None and handle.finished
        logged_line(caplog.records, logging.ERROR, "did not answer the finish")
        # wall-clock-ok: the fake store clock, moved by the test's sleeps, not the host's
        assert store.now - 1000.0 <= 65, "bounded by two leases plus ten seconds (the fake clock also runs on the heartbeat)"

    async def test_the_caller_is_not_held_while_the_finish_is_asked_again(self, clock: dict) -> None:
        """The slot the caller holds is released as soon as the first ask has failed."""
        store = self._store(clock, 10_000.0)
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        await settle(claim.finish(handle, StartOutcome.STARTED))
        assert store.finish_calls == 1 and handle.heartbeat is not None
        store.tripped = True  # end the background retries
        await claim.wait_finishers()

    async def test_the_trip_ends_the_finish_retries_and_drops_the_heartbeat(
        self, clock: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = self._store(clock, 10_000.0)
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        await claim.finish(handle, StartOutcome.STARTED)
        calls_before = store.finish_calls
        store.tripped = True
        with caplog.at_level(logging.ERROR, logger="test"):
            await claim.wait_finishers()
        assert store.finish_calls <= calls_before + 1
        assert handle.heartbeat is None
        logged_line(caplog.records, logging.ERROR, "did not answer the finish")
        # wall-clock-ok: the fake store clock, moved by the test's sleeps, not the host's
        assert store.now - 1000.0 < 20, "ended at once, not after the deadline"

    async def test_a_finish_that_the_server_refuses_stops_at_once(self, clock: dict) -> None:
        store = self._store(clock, 0.0)
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        store.lease.pop("c1")  # the lease is no longer ours
        await claim.finish(handle, StartOutcome.STARTED)
        assert store.finish_calls == 1, "not held is an answer: no retries"
        assert handle.heartbeat is None


class TestAnOutageIsRiddenOut:
    """A failover resets every connection and refuses new ones for a couple of seconds. The calls in flight fail
    together and the ones made meanwhile are refused: that is one event, and each call asks again until it ends."""

    @pytest.fixture(autouse=True)
    def _no_transient_pauses(self):  # noqa: ANN202
        with patch("app.connectors.core.sync.resume_claim._RIDE_OUT_MAX_SECONDS", 0.6):
            yield

    async def test_calls_in_flight_during_an_outage_are_asked_again_and_the_store_stays_shut_of_trips(self) -> None:
        loop = asyncio.get_running_loop()
        back_at = loop.time() + 0.3  # the store is refusing until then
        calls = 0

        async def failover(*_a, **_k):  # noqa: ANN202
            nonlocal calls
            calls += 1
            if loop.time() < back_at:
                raise ConnectionError("Connection closed by server.")
            return "acquired"

        client = MagicMock()
        client.register_script = lambda _lua: failover
        store = ResumeClaimStore(_LOG, client, "")
        claims = await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(40)])
        assert set(claims) == {Claim.ACQUIRED}, "every call rode the outage out; none resumed unclaimed"
        assert not store.tripped and store._errors == 0
        assert calls > 40

    async def test_a_finish_that_ran_before_the_connection_dropped_is_not_reported_lost(self) -> None:
        """The finish ran and wrote its marker, the connection was reset before the reply: the second ask finds nothing
        of ours, and the marker says it was written."""
        calls = 0

        async def finish_script(*_a, **_k):  # noqa: ANN202
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("Connection closed by server.")
            return 0

        scripts = iter([AsyncMock(), AsyncMock(), finish_script])
        client = MagicMock()
        client.register_script = lambda _lua: next(scripts)
        client.get = AsyncMock(return_value=b"100")
        store = ResumeClaimStore(_LOG, client, "")
        assert await store.finish("c1", "t1", started=True) is True
        assert calls == 2

    async def test_a_store_that_stays_down_past_the_pauses_still_trips(self) -> None:
        async def down(*_a, **_k):  # noqa: ANN202
            raise ConnectionError("refused")

        client = MagicMock()
        client.register_script = lambda _lua: down
        store = ResumeClaimStore(_LOG, client, "")
        for i in range(3):
            assert await store.claim(f"c{i}", "t", 0) is Claim.ERROR
        assert store.tripped


class TestAClaimWhoseReplyWasLost:
    async def test_the_token_is_given_back_so_nobody_waits_a_lease_on_it(self) -> None:
        store = FakeStore()
        store.lose_reply = True
        a, b = _claim(store), _claim(store)
        decision, handle = await a.decide("c1")
        assert decision is Claim.ACQUIRED, "asked again at once, and the token of the lost reply was given back first"
        assert len(store.lease) == 1 and store.lease["c1"][0] == handle.token
        assert (await b.decide("c1"))[0] is Claim.HELD
        await a.finish(handle, StartOutcome.FAILED)


class TestTheFactoryEntryPoint:
    """``create_and_start_sync`` is the one entry point a start-up wrapper can gate; it must pass everything through."""

    async def test_it_passes_start_sync_and_the_rest_through(self) -> None:
        connector = MagicMock()
        with patch.object(
            ConnectorFactory, "start_sync_with_outcome", AsyncMock(return_value=(connector, StartOutcome.NOT_REQUESTED))
        ) as inner:
            assert await ConnectorFactory.create_and_start_sync(name="s3", connector_id="c1", start_sync=False) is connector
            assert await ConnectorFactory.create_and_start_sync(
                name="s3", connector_id="c1", start_sync=False, return_outcome=True
            ) == (connector, StartOutcome.NOT_REQUESTED)
        assert [c.kwargs["start_sync"] for c in inner.await_args_list] == [False, False]
        assert all("return_outcome" not in c.kwargs for c in inner.await_args_list)

    @staticmethod
    async def _start(before_start) -> tuple[MagicMock, StartOutcome, list]:
        coordinator = MagicMock()
        coordinator.begin = AsyncMock(return_value=(Admission.GRANTED, SyncLease("c1", "t", 1)))
        spawned: list = []

        async def spawn(lease, coro):  # noqa: ANN202
            spawned.append(lease)
            coro.close()
            return MagicMock()

        coordinator.spawn = spawn
        coordinator.end = AsyncMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        with patch.object(ConnectorFactory, "initialize_connector", AsyncMock(return_value=MagicMock())), patch(
            "app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator
        ), patch("app.connectors.core.factory.connector_factory.run_sync_task", lambda *a, **k: asyncio.sleep(0)):
            _, outcome = await ConnectorFactory.start_sync_with_outcome(
                name="s3", logger=_LOG, data_store_provider=MagicMock(), config_service=config_service,
                connector_id="c1", scope="team", created_by="u", before_start=before_start,
            )
        return coordinator, outcome, spawned

    async def test_a_start_whose_fence_says_no_starts_nothing(self) -> None:
        """The fence before the direct start: a holder that lost its lease while it initialised must not sync."""
        coordinator, outcome, spawned = await self._start(AsyncMock(return_value=False))
        assert outcome is StartOutcome.COVERED
        coordinator.begin.assert_not_awaited()
        assert spawned == []

    @pytest.mark.parametrize("failure", [RuntimeError("graph down"), False], ids=["raises", "returns-false"])
    async def test_a_connector_at_capacity_is_queued_only_if_the_queue_write_is_confirmed(self, failure) -> None:
        coordinator = MagicMock()
        coordinator.begin = AsyncMock(return_value=(Admission.AT_CAPACITY, None))
        graph = MagicMock()
        graph.update_node = AsyncMock(side_effect=failure) if isinstance(failure, Exception) else AsyncMock(return_value=failure)
        provider = MagicMock()
        provider.graph_provider = graph
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        with patch.object(ConnectorFactory, "initialize_connector", AsyncMock(return_value=MagicMock())), patch(
            "app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator
        ):
            _, outcome = await ConnectorFactory.start_sync_with_outcome(
                name="s3", logger=_LOG, data_store_provider=provider, config_service=config_service,
                connector_id="c1", scope="team", created_by="u",
            )
        assert outcome is StartOutcome.FAILED, "an unwritten queue mark is a failed start for the caller to queue"

    async def test_a_start_whose_fence_says_yes_starts(self) -> None:
        _, outcome, spawned = await self._start(AsyncMock(return_value=True))
        assert outcome is StartOutcome.STARTED and len(spawned) == 1


class TestTakeover:
    @pytest.fixture(autouse=True)
    def _no_sleep(self):  # noqa: ANN202
        real_sleep = asyncio.sleep

        async def hop(_seconds: float) -> None:
            await real_sleep(0)  # time does not pass, but every other task gets its turn

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop):
            yield

    async def test_the_waiter_resumes_when_the_holder_dies(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume) is True
        resume.assert_awaited_once()
        assert (await a.decide("c1"))[0] is Claim.DONE

    async def test_an_always_owed_waiter_is_not_stopped_by_a_marker_older_than_itself(self) -> None:
        """A peer's earlier marker must not read as "resumed while this waited": the holder that died after it still owes."""
        from app.connectors.core.sync.resume_claim import OWED_ALWAYS

        store = FakeStore()
        a, b, c = _claim(store), _claim(store), _claim(store)
        _, first = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await a.finish(first, StartOutcome.STARTED)  # an older completion marker
        store.now += 1
        _, handle = await b.decide("c1", owed_since_ms=OWED_ALWAYS)  # the next webhook claim; its holder dies
        assert handle is not None
        await _die(b, handle)
        store.now += store.lease_seconds + 1
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await c.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is True
        resume.assert_awaited_once()

    async def test_an_always_owed_waiter_still_honours_a_resume_made_while_it_waited(self) -> None:
        from app.connectors.core.sync.resume_claim import OWED_ALWAYS

        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        real = b.decide
        polls = 0

        async def decide(*args, **kwargs):  # noqa: ANN202
            nonlocal polls
            polls += 1
            if polls == 2:
                store.now += 1
                await a.finish(handle, StartOutcome.STARTED)
            return await real(*args, **kwargs)

        resume = AsyncMock()
        with patch.object(b, "decide", decide):
            assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is False
        resume.assert_not_awaited()

    async def test_an_always_owed_waiter_honours_a_marker_written_while_its_connector_was_being_built(self) -> None:
        """The baseline is the marker the decision that saw the holder saw: the holder finishing before the waiter
        starts (this process was still building its connector) is a resume made while it waited."""
        from app.connectors.core.sync.resume_claim import OWED_ALWAYS

        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.HELD  # b's decision sees the holder
        store.now += 1
        await a.finish(handle, StartOutcome.STARTED)  # the holder finishes while b builds its connector
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is False
        resume.assert_not_awaited()

    async def test_the_baseline_is_what_the_held_claim_saw_not_a_read_after_it(self) -> None:
        """A holder that finishes between the claim that saw it and the next read must not move the baseline past its
        own marker: the waiter would then wait for a newer marker that never comes and resume over it."""
        from app.connectors.core.sync.resume_claim import OWED_ALWAYS

        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, holder = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        real_claim = store.claim

        async def claim_then_peer_finishes(*args, **kwargs):  # noqa: ANN202
            outcome = await real_claim(*args, **kwargs)  # sees the holder, no marker yet
            store.now += 1
            await a.finish(holder, StartOutcome.STARTED)  # the holder's finish lands right after the claim
            return outcome

        with patch.object(store, "claim", claim_then_peer_finishes):
            assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.HELD
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is False
        resume.assert_not_awaited()

    async def test_a_baseline_that_cannot_be_read_never_lets_a_marker_skip_the_resume(self) -> None:
        from app.connectors.core.sync.resume_claim import OWED_ALWAYS

        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, first = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await a.finish(first, StartOutcome.STARTED)  # an old marker
        store.marker_read_fails = True
        store.now += 1
        _, holder = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.HELD  # its baseline read fails
        await _die(a, holder)
        store.now += store.lease_seconds + 1
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is True
        resume.assert_awaited_once()

    async def test_a_takeover_attempt_that_loses_its_own_lease_keeps_watching(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        calls = 0

        async def resume(fence) -> StartOutcome:
            nonlocal calls
            calls += 1
            if calls == 1:
                store.deny_renew = 1  # another taker has the lease when the fence asks
                assert await fence() is False
                store.lease.clear()  # that taker dies as well
                return StartOutcome.COVERED
            assert await fence() is True
            return StartOutcome.STARTED

        assert await b.wait_for_takeover("c1", resume) is True
        assert calls == 2

    async def test_a_takeover_holds_one_of_the_boot_admission_slots(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        b._admit = asyncio.Semaphore(1)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        inside = asyncio.Event()
        release = asyncio.Event()

        async def resume(_fence) -> StartOutcome:
            inside.set()
            await release.wait()
            return StartOutcome.STARTED

        task = asyncio.create_task(b.wait_for_takeover("c1", resume))
        await asyncio.wait_for(inside.wait(), 2)
        assert b._admit.locked(), "the takeover holds the slot while it claims and starts"
        release.set()
        assert await task is True

    async def test_the_waiter_stands_down_once_the_holder_finishes(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await a.finish(handle, StartOutcome.STARTED)
        resume = AsyncMock()
        assert await b.wait_for_takeover("c1", resume) is False
        resume.assert_not_awaited()

    async def test_the_waiter_keeps_waiting_while_the_holder_is_alive(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        polls = 0
        real = b.decide

        async def decide(*args, **kwargs):  # noqa: ANN202
            nonlocal polls
            polls += 1
            if polls == 5:  # long past two lease lifetimes of the old design, the holder finishes
                await a.finish(handle, StartOutcome.STARTED)
            return await real(*args, **kwargs)

        resume = AsyncMock()
        with patch.object(b, "decide", decide):
            assert await b.wait_for_takeover("c1", resume) is False
        assert polls == 5
        resume.assert_not_awaited()

    async def test_a_waiter_whose_start_failed_leaves_it_to_a_peer(self) -> None:
        store = FakeStore()
        b = _claim(store)
        assert await b.wait_for_takeover("c1", AsyncMock(return_value=StartOutcome.FAILED)) is False
        assert (await _claim(store).decide("c1"))[0] is Claim.ACQUIRED

    async def test_a_waiter_resumes_when_the_store_is_shut_for_the_boot(self) -> None:
        """Fail open, as every other store failure does: the holder may be dead, and nobody else is watching."""
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        await a.decide("c1")
        store.down = True
        settled: list = []

        async def settle(handle, outcome) -> None:
            settled.append((handle, outcome))

        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume, settle=settle) is True
        resume.assert_awaited_once()
        assert settled == [(None, StartOutcome.STARTED)]

    async def test_a_claim_right_after_store_trouble_gives_the_holder_time_to_write_its_marker(self) -> None:
        """The holder's lease may have lapsed only because the store was unreachable: its finish, once the store
        answers, writes the marker, and a claimer that took the lease in that gap would start the connector twice."""
        import time as _time

        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        store.now += store.lease_seconds + 1  # the lease lapsed during an outage
        store._last_error_at = _time.monotonic()  # the store failed a moment ago
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)
            if seconds == store.lease_seconds / 2:  # the holder's finish lands while the claimer waits
                store.lease["c1"] = (handle.token, store.now + store.lease_seconds)
                await a.finish(handle, StartOutcome.STARTED)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", sleep):
            decision, new_handle = await b.decide("c1")
        assert decision is Claim.DONE and new_handle is None
        assert store.lease_seconds / 2 in slept

    async def test_a_takeover_with_no_store_trouble_is_prompt(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume) is True
        resume.assert_awaited_once()

    async def test_a_failed_takeover_is_settled_as_failed(self) -> None:
        store = FakeStore()
        settled: list = []

        async def settle(handle, outcome) -> None:
            settled.append(outcome)
            await _claim(store).finish(handle, outcome)

        assert await _claim(store).wait_for_takeover("c1", AsyncMock(return_value=StartOutcome.FAILED), settle=settle) is False
        assert settled == [StartOutcome.FAILED]

    async def test_a_failed_takeover_releases_the_lease(self) -> None:
        store = FakeStore()
        with pytest.raises(RuntimeError):
            await _claim(store).wait_for_takeover("c1", AsyncMock(side_effect=RuntimeError("broker down")))
        assert (await _claim(store).decide("c1"))[0] is Claim.ACQUIRED


class _Pods:
    """Several connector-service processes booting against the same connectors."""

    def __init__(self, store: FakeStore | None, *, strategy: str = "SCHEDULED", admission: Admission = Admission.GRANTED) -> None:
        self.store = store
        self.strategy = strategy
        self.admission = admission
        self.unreadable_config = False
        self.orgs = 1
        self.results: list = []
        self.blocking_init = 0.0
        self.failing_org = ""
        self.live_inits = 0
        self.max_live_inits = 0
        self.init_delay = 0.0
        self.notices: list[str] = []
        self.runs: list[str] = []
        self.published: list[str] = []
        self.graph_writes: list[tuple] = []
        self.closing = False  # shutdown has begun
        self.current_app: dict | None = None  # what the graph holds now, when it differs from the listing the boot read

    async def _run_sync_task(self, connector, connector_id, *a, **k) -> None:
        self.runs.append(connector_id)
        self.notices.append(f"Buckets skipped: {connector_id}")

    async def boot(self, names: str | list[str], apps: list[dict], *, publish_result: SubmitResult = SubmitResult.ACCEPTED, patch_initialize: bool = True, takeovers: bool = False) -> list[dict]:
        """Start one process per name, all at once, each with its own claim and connector map.

        The patches wrap all of them: patching per process would let one's exit restore what another is using.
        """
        names = [names] if isinstance(names, str) else names
        data_store = MagicMock()
        graph = data_store.graph_provider
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": f"o{i}"} for i in range(1, self.orgs + 1)])
        async def org_apps(org_id: str) -> list[dict]:
            if org_id == self.failing_org:
                await asyncio.sleep(0.01)
                raise RuntimeError("graph read failed")
            # With several orgs each has its own connectors (a connector id belongs to one org).
            return apps if self.orgs == 1 else [{**a, "_key": f"{a['_key']}-{org_id}"} for a in apps]

        graph.get_org_apps = org_apps
        graph.get_users = AsyncMock(return_value=[{"id": "u1"}])
        if self.current_app is not None:
            graph.get_document = AsyncMock(return_value=self.current_app)
        graph.update_node = AsyncMock(side_effect=lambda *a, **k: self.graph_writes.append(a))
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": self.strategy}})
        if self.unreadable_config:
            # The first read (is it a webhook connector?) fails; the start path's own read, after it, works.
            reads: list[str] = []

            async def read(path, *a, **k):  # noqa: ANN202
                reads.append(path)
                if len(reads) == 1:
                    raise ConnectionError("config store unavailable")
                return {"sync": {"selectedStrategy": self.strategy}}

            config_service.get_config = AsyncMock(side_effect=read)
        containers = []
        for _ in names:
            container = MagicMock()
            container.logger = MagicMock(return_value=_LOG)
            container.connectors_map = {}
            container.resume_closing = self.closing
            containers.append(container)
        claims = iter([_claim(self.store) for _ in names])

        coordinator = MagicMock()
        coordinator.begin = AsyncMock(
            return_value=(self.admission, SyncLease("c1", "t", 1) if self.admission is Admission.GRANTED else None)
        )

        async def spawn(lease, coro):  # noqa: ANN202
            await coro
            return MagicMock()

        coordinator.spawn = spawn
        coordinator.end = AsyncMock()
        dispatcher = MagicMock()

        async def submit(spec):  # noqa: ANN202
            if publish_result is SubmitResult.ACCEPTED:
                self.published.append(spec.connector_id)
            return publish_result

        dispatcher.submit = submit

        import time as _time

        async def initialize(*_a, **_k):  # noqa: ANN202
            if self.blocking_init:
                _time.sleep(self.blocking_init)  # work left on the loop, as a vendor SDK call is
            if self.init_delay:
                self.live_inits += 1
                self.max_live_inits = max(self.max_live_inits, self.live_inits)
                await asyncio.sleep(self.init_delay)
                self.live_inits -= 1
            return MagicMock()

        init = patch.object(ConnectorFactory, "initialize_connector", initialize) if patch_initialize else contextlib.nullcontext()
        with patch(
            "app.connectors_main.scope_org_resources", AsyncMock(return_value=(config_service, data_store))
        ), init, patch(
            "app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator
        ), patch(
            "app.connectors.core.factory.connector_factory.run_sync_task", self._run_sync_task
        ), patch(
            "app.connectors_main.get_dispatcher", return_value=dispatcher
        ), patch(
            "app.connectors_main._make_resume_claim", AsyncMock(side_effect=lambda *a: next(claims))
        ), patch("app.connectors_main.sync_executor_enabled", return_value=False):
            with self._time_that_moves(takeovers):
                self.results = await asyncio.gather(*[resume_sync_services(c, data_store) for c in containers])
                if takeovers:
                    waiters = [t for t in asyncio.all_tasks() if (t.get_name() or "").startswith("resume_takeover_")]
                    await asyncio.wait_for(asyncio.gather(*waiters), 5)
        return [c.connectors_map for c in containers]

    def _time_that_moves(self, enabled: bool):  # noqa: ANN202
        """With takeover waiters, a sleep in the claim passes on the store's clock instead of on the wall clock."""
        if not enabled:
            return contextlib.nullcontext()
        real_sleep = asyncio.sleep

        async def hop(seconds: float) -> None:
            self.store.now += seconds
            await real_sleep(0)

        return patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop)


_APPS = [{"_key": "s3", "type": "S3"}, {"_key": "jira", "type": "Jira"}]


class TestBootResume:
    async def test_two_pods_booting_together_sync_each_connector_once_and_notify_once(self) -> None:
        pods = _Pods(FakeStore())
        map_a, map_b = await pods.boot(["a", "b"], _APPS)
        assert sorted(pods.runs) == ["jira", "s3"]
        assert sorted(pods.notices) == ["Buckets skipped: jira", "Buckets skipped: s3"]
        # The pod that did not resume still serves the connector from its own map.
        assert set(map_a) == set(map_b) == {"s3", "jira"}

    async def test_a_pod_rolled_in_after_the_first_finished_syncs_nothing_more(self) -> None:
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS)
        pods.store.now += 180
        (map_b,) = await pods.boot("b", _APPS)
        assert sorted(pods.runs) == ["jira", "s3"]
        assert len(pods.notices) == 2
        assert set(map_b) == {"s3", "jira"}

    async def test_without_a_store_every_pod_resumes(self) -> None:
        """What a rollout did before the claim; also what an unreachable store falls back to."""
        pods = _Pods(None)
        await pods.boot(["a", "b"], _APPS)
        assert sorted(pods.runs) == ["jira", "jira", "s3", "s3"]

    async def test_a_run_already_covering_the_connector_adds_no_run_and_no_flag(self) -> None:
        """A connector syncing on an old pod when a new one boots: nothing flagged, or that run repeats."""
        pods = _Pods(FakeStore(), admission=Admission.HELD_ELSEWHERE)
        await pods.boot("a", _APPS[:1])
        assert pods.runs == [] and pods.graph_writes == []
        assert not pods.store.done and not pods.store.lease

    async def test_a_connector_at_capacity_is_queued_not_marked(self) -> None:
        pods = _Pods(FakeStore(), admission=Admission.AT_CAPACITY)
        await pods.boot("a", _APPS[:1])
        assert pods.runs == [] and not pods.store.done
        assert pods.graph_writes and pods.graph_writes[0][2]["status"] == "QUEUED"  # the factory's own queueing, which the drain selects on

    async def test_a_failed_start_is_queued_for_the_drain_and_unmarked(self) -> None:
        pods = _Pods(FakeStore())
        apps = [{"_key": "s3", "type": "S3", ConnectorStateKeys.PENDING_FULL_SYNC: True,
                 ConnectorStateKeys.LAST_SYNC_FINISHED_AT: 5}]
        await pods.boot("a", apps, publish_result=SubmitResult.FAILED)
        assert not pods.store.done
        write = pods.graph_writes[-1][2]
        assert write["status"] == "QUEUED" and write[ConnectorStateKeys.PENDING_RESYNC] is True
        await pods.boot("b", apps)  # a peer may now resume it
        assert pods.published == ["s3"]

    async def test_a_connector_that_cannot_be_built_is_not_queued_or_marked(self) -> None:
        """Queuing it would have the drain re-publish an init that fails the same way, for ever."""
        pods = _Pods(FakeStore())
        with patch.object(ConnectorFactory, "initialize_connector", AsyncMock(side_effect=RuntimeError("bad credentials"))):
            await pods.boot("a", _APPS[:1], patch_initialize=False)
        assert pods.runs == [] and pods.graph_writes == []
        assert not pods.store.done and not pods.store.lease

    async def test_a_sweep_that_flags_a_live_run_resumes_it_again_documented_limit(self) -> None:
        """Without a liveness signal (OSS), a later pod's sweep stamps a still-running run as interrupted, and the
        marker no longer covers it. The claim still removes the duplicate for every run
        the sweep does not reset."""
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 180
        swept = {**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True,
                 ConnectorStateKeys.LAST_SYNC_FINISHED_AT: int(pods.store.now * 1000)}
        await pods.boot("b", [swept])
        assert pods.runs == ["s3", "s3"]

    async def test_a_flag_with_no_finish_time_is_owed_after_any_marker(self) -> None:
        """No interruption time to order against: fail towards a resume, never a skip."""
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 30
        await pods.boot("b", [{**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True}])
        assert pods.runs == ["s3", "s3"]

    async def test_a_takeover_whose_publish_failed_queues_the_connector_like_the_main_path(self) -> None:
        pods = _Pods(FakeStore())
        pods.store.lease["s3"] = ("ghost", pods.store.now + pods.store.lease_seconds)  # a holder that will die
        await pods.boot("b", _APPS[:1], publish_result=SubmitResult.FAILED, takeovers=True)
        write = pods.graph_writes[-1][2]
        assert write["status"] == "QUEUED" and write[ConnectorStateKeys.PENDING_RESYNC] is True
        assert not pods.store.done

    async def test_a_holder_fenced_off_its_resume_keeps_a_waiter_for_the_peer_that_took_over(self) -> None:
        """Zero-resume path: the stalled holder is fenced, the peer dies before it starts anything."""
        pods = _Pods(FakeStore())
        pods.store.deny_renew = 1  # the fence finds the lease gone
        await pods.boot("a", _APPS[:1], takeovers=True)
        assert pods.runs == []  # the fence stopped the direct start
        assert pods.published == ["s3"]  # and the waiter it kept resumed the connector instead
        assert "s3" in pods.store.done

    async def test_a_run_in_flight_that_the_dispatcher_reports_covers_the_resume(self) -> None:
        pods = _Pods(FakeStore())
        apps = [{"_key": "s3", "type": "S3", ConnectorStateKeys.PENDING_FULL_SYNC: True,
                 ConnectorStateKeys.LAST_SYNC_FINISHED_AT: 5}]
        await pods.boot("a", apps, publish_result=SubmitResult.DECLINED_RUNNING)
        assert pods.graph_writes == [] and not pods.store.done

    async def test_a_publish_the_dispatcher_refuses_is_not_recorded_as_resumed(self) -> None:
        pods = _Pods(FakeStore())
        apps = [{"_key": "s3", "type": "S3", ConnectorStateKeys.PENDING_FULL_SYNC: True,
                 ConnectorStateKeys.LAST_SYNC_FINISHED_AT: 5}]
        await pods.boot("a", apps, publish_result=SubmitResult.DECLINED_RUNNING)
        assert not pods.store.done
        await pods.boot("b", apps)
        assert pods.published == ["s3"] and "s3" in pods.store.done

    async def test_a_webhook_connector_is_resumed_by_a_pod_booting_after_the_first(self) -> None:
        pods = _Pods(FakeStore(), strategy="WEBHOOK")
        await pods.boot("a", _APPS[:1])
        pods.store.now += 180
        await pods.boot("b", _APPS[:1])
        assert pods.runs == ["s3", "s3"]

    async def test_a_connector_whose_config_cannot_be_read_is_resumed_as_a_webhook_connector(self) -> None:
        """An unreadable config may belong to a webhook connector, for which the boot resume is the only catch-up:
        it is owed always, so the peer's marker never skips it."""
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 180
        pods.unreadable_config = True
        await pods.boot("b", _APPS[:1])
        assert pods.runs == ["s3", "s3"]

    async def test_a_connector_interrupted_after_the_marker_is_resumed_again(self) -> None:
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 60
        interrupted = {**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True,
                       ConnectorStateKeys.LAST_SYNC_FINISHED_AT: int(pods.store.now * 1000)}
        await pods.boot("b", [interrupted])
        assert pods.runs == ["s3", "s3"]

    async def test_a_connector_interrupted_after_the_listing_was_read_is_resumed_over_a_marker(self) -> None:
        """The listing a pod resumes from is older than its claim: an interruption recorded in between is owed after the
        marker the claim then meets, so the pod rereads the connector before it accepts the marker."""
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 60
        pods.current_app = {**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True,
                            ConnectorStateKeys.LAST_SYNC_FINISHED_AT: int(pods.store.now * 1000)}
        await pods.boot("b", _APPS[:1])  # its listing shows nothing owed
        assert pods.runs == ["s3", "s3"]

    async def test_the_reread_decides_start_or_publish_as_the_first_listing_does(self) -> None:
        """A full sync owed in the record read after the claim goes to the event path, like one owed in the listing:
        started in this process it would sync incrementally and stay flagged."""
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 60
        pods.current_app = {**_APPS[0], ConnectorStateKeys.PENDING_FULL_SYNC: True, ConnectorStateKeys.PENDING_RESYNC: True,
                            ConnectorStateKeys.LAST_SYNC_FINISHED_AT: int(pods.store.now * 1000)}
        await pods.boot("b", _APPS[:1])  # its listing shows nothing owed
        assert pods.published == ["s3"], "published, not started here"
        assert pods.runs.count("s3") == 1, "only the first pod started it in-process"

    async def test_a_connector_whose_current_record_is_still_covered_keeps_the_marker_skip(self) -> None:
        pods = _Pods(FakeStore())
        await pods.boot("a", _APPS[:1])
        pods.store.now += 60
        pods.current_app = dict(_APPS[0])  # read again, nothing owed
        await pods.boot("b", _APPS[:1])
        assert pods.runs == ["s3"]

    async def test_a_takeover_whose_start_failed_wakes_the_drain_without_another_sync_ending(self) -> None:
        """The start-up drain ran before the waiter: a connector it queues later is released by a pass of its own."""
        pods = _Pods(FakeStore())
        pods.store.lease["s3"] = ("ghost", pods.store.now + pods.store.lease_seconds)  # a holder that will die
        drained = asyncio.Event()

        async def drain(*_a, **_k):  # noqa: ANN202
            drained.set()
            return ["s3"]

        with patch("app.connectors_main.drain_queued_syncs", drain):
            await pods.boot("b", _APPS[:1], publish_result=SubmitResult.FAILED, takeovers=True)
            await settle(drained.wait())  # the wake is a task of its own: it reaches the drain

    async def test_a_snapshot_still_flagged_after_the_peer_served_it_is_not_resumed_twice(self) -> None:
        pods = _Pods(FakeStore())
        flagged = {**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True,
                   ConnectorStateKeys.LAST_SYNC_FINISHED_AT: int(pods.store.now * 1000) - 5000}
        await pods.boot("a", [flagged])
        pods.store.now += 30
        await pods.boot("b", [flagged])  # read the row before A's run cleared the flag
        assert pods.runs == ["s3"]


class TestSlowStore:
    """A store that answers, slowly, must not stretch the boot with the number of orgs and connectors."""

    async def test_orgs_are_resumed_concurrently_up_to_a_bound(self) -> None:
        from app.connectors_main import RESUME_ORG_CONCURRENCY

        pods = _Pods(FakeStore())
        pods.orgs, pods.init_delay = RESUME_ORG_CONCURRENCY * 3, 0.05
        await pods.boot("a", [{"_key": "s3", "type": "S3"}])
        assert 1 < pods.max_live_inits <= RESUME_ORG_CONCURRENCY

    async def test_one_orgs_failure_neither_closes_the_store_under_the_others_nor_duplicates_them(self) -> None:
        store = FakeStore()
        pods = _Pods(store)
        pods.orgs, pods.failing_org = 12, "o1"
        await pods.boot(["a", "b"], _APPS)
        assert pods.results == [False, False]  # the failure is reported, after the other orgs finished
        assert store.calls_after_close == 0, "no claim reached the store after it was closed"
        assert len(pods.runs) == len(set(pods.runs)) == 11 * len(_APPS), "the other orgs resumed once each"


    async def test_calls_in_flight_are_capped_below_the_client_pool(self) -> None:
        """However many orgs and connectors ask at once, the store sees a bounded number of calls at a time."""
        from app.connectors.core.sync import resume_claim as module

        live = peak = 0

        async def script(**_k):  # noqa: ANN202
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1
            return "acquired"

        client = MagicMock()
        client.register_script = lambda _lua: script
        store = ResumeClaimStore(_LOG, client, "")
        claims = await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(300)])
        assert set(claims) == {Claim.ACQUIRED}
        assert peak <= module._MAX_CALLS_IN_FLIGHT < 100  # the provider's pool
        assert peak > 1

    async def test_a_client_with_no_free_connection_waits_and_asks_again(self) -> None:
        """Backpressure is this process asking too much at once: wait and ask again, never resume without the claim."""
        from app.connectors.core.sync import resume_claim as module

        failures = 3

        async def script(**_k):  # noqa: ANN202
            nonlocal failures
            if failures:
                failures -= 1
                raise ConnectionError("No connection available.")
            return "acquired"

        client = MagicMock()
        client.register_script = lambda _lua: script
        store = ResumeClaimStore(_LOG, client, "")
        with patch.object(module, "_BACKPRESSURE_PAUSES", (0.0, 0.0, 0.0, 0.0)):
            assert await store.claim("c", "t", 0) is Claim.ACQUIRED
        assert not store.tripped

    async def test_backpressure_that_does_not_clear_is_counted_as_an_error(self) -> None:
        from app.connectors.core.sync import resume_claim as module

        async def script(**_k):  # noqa: ANN202
            raise ConnectionError("No connection available.")

        client = MagicMock()
        client.register_script = lambda _lua: script
        store = ResumeClaimStore(_LOG, client, "")
        with patch.object(module, "_BACKPRESSURE_PAUSES", (0.0, 0.0)):
            results = [await store.claim(f"c{i}", f"t{i}", 0) for i in range(3)]
        assert results == [Claim.ERROR] * 3
        assert store.tripped

    async def test_a_failed_claim_still_honours_a_peers_finished_resume(self) -> None:
        """Where the store answers, an error on the claim does not turn a peer's finished resume into a second one."""

        class FlakyClaim(FakeStore):
            fail = 0

            async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
                if self.fail:
                    self.fail -= 1
                    return Claim.ERROR
                return await super().claim(connector_id, token, owed_since_ms)

        store = FlakyClaim()
        a, b = _claim(store), _claim(store)
        await a.finish((await a.decide("c1"))[1], StartOutcome.STARTED)
        store.fail = 1
        assert (await b.decide("c1"))[0] is Claim.DONE
        store.fail = 1
        assert (await b.decide("c2"))[0] is Claim.ACQUIRED  # nothing finished there: asked again, and it answers

    def test_the_production_bounds_are_pinned(self) -> None:
        """The tests above shrink or read these values; this pins the real ones, so a change to them is a decision.

        Claims in flight (32) and the lane for renews and finishes (16) stay under the client's pool of 100, and the
        connectors in the claim-to-marker span (32) cannot queue more claims than the claim lane takes; a client
        with no free connection is asked again for about 3 s before it counts as an error."""
        from app.connectors.core.sync import resume_claim as module

        assert module._MAX_CONNECTORS_IN_FLIGHT == 32
        assert module._MAX_CALLS_IN_FLIGHT == 32
        assert module._PRIORITY_CALLS_IN_FLIGHT == 16
        assert module._MAX_CALLS_IN_FLIGHT + module._PRIORITY_CALLS_IN_FLIGHT < 100
        assert _REAL_RIDE_OUT_MAX_SECONDS >= 20.0, "an outage up to the lease (capped at 20 s) is ridden out"
        assert len(_REAL_BACKPRESSURE_PAUSES) >= 4 and 3.0 <= sum(_REAL_BACKPRESSURE_PAUSES) <= 6.0

    async def test_connectors_in_the_claim_to_marker_span_are_bounded(self) -> None:
        """So the queue of store calls, and the leases held, stay short however many connectors a process has."""

        live = peak = 0

        async def step(claim: ResumeClaim) -> None:
            nonlocal live, peak
            async with claim.admission():
                live += 1
                peak = max(peak, live)
                await asyncio.sleep(0.005)
                live -= 1

        claim = _claim(FakeStore())
        await asyncio.gather(*[step(claim) for _ in range(200)])
        assert 1 < peak <= 32, "the bound is 32 connectors per process"
        live = peak = 0
        no_store = _claim(None)
        await asyncio.gather(*[step(no_store) for _ in range(200)])
        assert peak == 200  # no store, no claim, nothing to bound

    async def test_the_lease_is_kept_alive_until_the_marker_is_written(self) -> None:
        release = asyncio.Event()

        class SlowFinish(FakeStore):
            async def finish(self, connector_id: str, token: str, *, started: bool) -> bool:
                await release.wait()
                return await super().finish(connector_id, token, started=started)

        store = SlowFinish()
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        finishing = asyncio.create_task(claim.finish(handle, StartOutcome.STARTED))
        await asyncio.sleep(0.05)
        assert handle.heartbeat is not None and not handle.heartbeat.done(), "heartbeat still running while finish waits"
        release.set()
        await finishing
        assert handle.heartbeat is None

    async def test_a_renew_that_lands_during_the_finish_is_not_a_lost_lease(self, caplog: pytest.LogCaptureFixture) -> None:
        """The finish deleted the lease but has not returned: a renew now finds it gone, and that is the finish's own doing."""
        release = asyncio.Event()
        real_sleep = asyncio.sleep

        class SlowFinish(FakeStore):
            async def finish(self, connector_id: str, token: str, *, started: bool) -> bool:
                done = await super().finish(connector_id, token, started=started)
                await release.wait()
                return done

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        store = SlowFinish()
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop), caplog.at_level(logging.WARNING, logger="test"):
            finishing = asyncio.create_task(claim.finish(handle, StartOutcome.STARTED))
            for _ in range(20):
                await real_sleep(0)  # the heartbeat renews while the finish is pending
            release.set()
            await finishing
        assert not handle.lost
        _no_warning(caplog.records, "lost", "no longer held")

    async def test_a_lease_that_really_went_during_the_finish_is_reported_lost(self, caplog: pytest.LogCaptureFixture) -> None:
        release = asyncio.Event()
        real_sleep = asyncio.sleep

        class Lapsed(FakeStore):
            async def finish(self, connector_id: str, token: str, *, started: bool) -> bool:
                self.lease.pop(connector_id, None)  # a peer took it, or it lapsed
                await release.wait()
                return False

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        store = Lapsed()
        claim = _claim(store)
        _, handle = await claim.decide("c1")
        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop), caplog.at_level(logging.WARNING, logger="test"):
            finishing = asyncio.create_task(claim.finish(handle, StartOutcome.STARTED))
            for _ in range(20):
                await real_sleep(0)
            release.set()
            await finishing
        assert handle.lost
        logged_line(caplog.records, logging.WARNING, "no longer held")

    async def test_renew_and_finish_do_not_queue_behind_claim_traffic(self) -> None:
        """A deep queue of claims must not keep a holder from renewing or finishing (its lease would lapse behind it)."""
        gate = asyncio.Event()

        async def claim_script(**_k):  # noqa: ANN202
            await gate.wait()
            return "acquired"

        async def renew_script(**_k):  # noqa: ANN202
            return 1

        async def finish_script(**_k):  # noqa: ANN202
            return 1

        scripts = iter([claim_script, renew_script, finish_script])
        client = MagicMock()
        client.register_script = lambda _lua: next(scripts)
        store = ResumeClaimStore(_LOG, client, "")
        queued = [asyncio.create_task(store.claim(f"c{i}", f"t{i}", 0)) for i in range(120)]
        await asyncio.sleep(0.05)  # every claim slot is taken and the rest wait
        assert await settle(store.renew("x", "t")) is Renewal.OK
        assert await settle(store.finish("x", "t", started=True)) is True
        gate.set()
        await asyncio.gather(*queued)

    async def test_a_slow_marker_check_is_not_a_store_error(self) -> None:
        from redis.exceptions import TimeoutError as RedisTimeoutError

        async def script(**_k):  # noqa: ANN202
            if not hasattr(script, "n"):
                script.n = 1
                raise RedisTimeoutError("lost")
            return 0

        client = MagicMock()
        client.register_script = lambda _lua: script
        client.get = AsyncMock(side_effect=RedisTimeoutError("slow"))
        store = ResumeClaimStore(_LOG, client, "")
        # cannot confirm: unknown (asked again), neither reported as finished nor as lost, and not a store error
        assert await store.finish("c", "t", started=True) is None
        assert store._errors == 0


class TestFinishAfterALostReply:
    """The finish ran on the server, its reply was lost, and the retry-once found nothing of ours."""

    def _store(self, replies: list, *, marker: bool) -> ResumeClaimStore:
        from redis.exceptions import TimeoutError as RedisTimeoutError

        async def script(**_k):  # noqa: ANN202
            reply = replies.pop(0)
            if reply == "timeout":
                raise RedisTimeoutError("reply lost")
            return reply

        client = MagicMock()
        client.register_script = lambda _lua: script
        client.get = AsyncMock(return_value=b"100" if marker else None)
        return ResumeClaimStore(_LOG, client, "")

    async def test_with_the_marker_in_place_it_is_success(self) -> None:
        assert await self._store(["timeout", 0], marker=True).finish("c", "t", started=True) is True

    async def test_without_the_marker_it_is_a_lost_claim(self) -> None:
        assert await self._store(["timeout", 0], marker=False).finish("c", "t", started=True) is False

    async def test_a_resume_that_started_nothing_has_no_marker_to_check(self) -> None:
        assert await self._store(["timeout", 0], marker=False).finish("c", "t", started=False) is True

    async def test_a_marker_older_than_the_claim_is_not_this_finish(self) -> None:
        """An old marker (a peer's earlier resume) does not confirm a finish whose first ask may never have run."""
        store = self._store(["timeout", 0], marker=True)
        store._acquired_at["t"] = 500  # acquired at 500; the marker in place says 100
        assert await store.finish("c", "t", started=True) is False

    async def test_a_marker_written_at_the_acquire_time_confirms_it(self) -> None:
        store = self._store(["timeout", 0], marker=True)
        store._acquired_at["t"] = 100
        assert await store.finish("c", "t", started=True) is True

    async def test_a_finish_that_never_timed_out_and_found_no_lease_is_still_a_lost_claim(self) -> None:
        assert await self._store([0], marker=True).finish("c", "t", started=True) is False


class TestCancellation:
    async def test_the_store_is_closed_when_the_boot_pass_is_cancelled(self) -> None:
        store = FakeStore()
        pods = _Pods(store)
        pods.orgs, pods.init_delay = 4, 5.0
        task = asyncio.create_task(pods.boot("a", _APPS[:1]))
        await asyncio.sleep(0.3)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert store.closed


class TestStoreSetup:
    async def test_the_postgres_health_check_has_a_budget_of_its_own(self) -> None:
        from app.connectors.core.sync import resume_claim as module

        assert module._PG_HEALTH_CHECK_SECONDS <= 3.0  # a state read has no wire timeout under it

        async def hang(_key: str) -> None:
            await asyncio.sleep(60)

        state = MagicMock()
        state.get_flag = hang
        with patch("app.services.pg_state.PgState", return_value=state), patch.object(
            module, "_PG_HEALTH_CHECK_SECONDS", 0.05
        ), patch.object(module, "_HEALTH_CHECK_SECONDS", 60.0):
            with pytest.raises(TimeoutError):  # ended by its own 0.05 s budget, not the 60 s Redis one
                await module.PgResumeClaimStore.open(_LOG)

    async def test_the_redis_client_is_built_with_two_second_socket_and_connect_timeouts(self) -> None:
        """An unreachable host (a dropped SYN) is found by the connect timeout; pin it so it is not widened by accident."""
        from app.services.messaging.config import RedisConfig

        seen = []
        client = MagicMock()
        client.ping = AsyncMock(return_value=True)
        client.aclose = AsyncMock()
        provider = MagicMock()
        provider.key_namespace = ""
        provider.create_client = lambda options: seen.append(options) or client
        with patch(
            "app.services.redis.connection_provider_factory.get_prepared_redis_provider", AsyncMock(return_value=provider)
        ), patch("app.services.redis.connection_provider_factory.default_redis_mode", return_value="standalone"), patch(
            "app.services.redis.connection_provider_factory.uses_pg_state", return_value=False
        ):
            store = await ResumeClaimStore.open(_LOG, RedisConfig())
        assert store is not None
        assert seen[0].socket_timeout_seconds == 2.0
        assert seen[0].socket_connect_timeout_seconds == 2.0


class TestParkedConnectors:
    """A shut store does not send the connectors that wait on it off unclaimed: they are parked, one probe asks the
    store, and they carry on with the claim if it answers within the grace."""

    @staticmethod
    def _store(down_for: float, *, until: asyncio.Event | None = None):  # noqa: ANN205
        """Down for ``down_for`` seconds, and while ``until`` (when given) is not set."""
        loop_start = time.monotonic()

        def down() -> bool:
            return time.monotonic() - loop_start < down_for or (until is not None and not until.is_set())

        async def script(*_a, **_k):  # noqa: ANN202
            if down():
                raise ConnectionError("refused")
            return "acquired"

        async def ping(*_a, **_k):  # noqa: ANN202
            if down():
                raise ConnectionError("refused")
            return True

        client = MagicMock()
        client.register_script = lambda _lua: script
        client.set = ping  # the probe is a write
        return ResumeClaimStore(_LOG, client, "")

    async def test_a_store_that_answers_within_the_grace_lets_the_parked_carry_on_with_the_claim(self) -> None:
        with _park_for(3.0):
            store = self._store(down_for=0.3)
            store.lease_seconds = 0.2  # a claim right after trouble waits half a lease once
            claim = ResumeClaim(_LOG, store)
            results = await asyncio.gather(*[claim.decide(f"c{i}") for i in range(6)])
            assert all(outcome is Claim.ACQUIRED for outcome, _ in results), [o for o, _ in results]
            assert not store.tripped
            for _, handle in results:
                handle.heartbeat.cancel()
            await store.close()

    async def test_trouble_is_counted_from_the_moment_the_store_answers_again(self) -> None:
        """The last failed call is one trip ago by then: a claim that takes a lease lapsed during the outage in the
        lease's length after the answer must still be given back, or it starts what its holder already started."""
        with _park_for(3.0), patch(
            "app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.02
        ):
            store = self._store(down_for=0.3)
            store.lease_seconds = 5
            for i in range(3):
                await store.claim(f"c{i}", "t", 0)
            store._last_error_at = time.monotonic() - 100  # the last failed call, long before the park ends
            assert not store.had_trouble_within(store.lease_seconds)
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
            assert store.had_trouble_within(store.lease_seconds)
            await store.close()

    async def test_a_store_silent_for_the_whole_grace_sends_them_on_unclaimed_and_says_so_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with _park_for(0.3), caplog.at_level(
            logging.WARNING, logger="test"
        ):
            store = self._store(down_for=60)
            claim = ResumeClaim(_LOG, store)
            results = await asyncio.gather(*[claim.decide(f"c{i}") for i in range(6)])
            assert all(outcome is Claim.ERROR for outcome, _ in results)
            assert store.gave_up
            logged_line(caplog.records, logging.WARNING, "no answer for")  # exactly one such line
            await store.close()

    async def test_a_parked_connector_holds_no_admission_slot(self) -> None:
        with _park_for(2.0), patch(
            "app.connectors.core.sync.resume_claim._MAX_CONNECTORS_IN_FLIGHT", 1
        ):
            second_entered = asyncio.Event()  # the store stays down until the second connector is in admission
            store = self._store(down_for=0.0, until=second_entered)
            store.lease_seconds = 0.2  # a claim right after the store answers waits half a lease once
            claim = ResumeClaim(_LOG, store)
            claim._admit = asyncio.Semaphore(1)
            order: list[str] = []

            async def one(name: str) -> None:
                async with claim.admission():
                    await claim.decide(name)
                    order.append(name)

            store._park()  # shut already: both go to the park, the second must be able to enter while the first waits
            entered = asyncio.Event()

            async def probe_second() -> None:
                async with claim.admission():
                    entered.set()
                    second_entered.set()
                    await claim.decide("b")

            first = asyncio.create_task(one("a"))
            second = asyncio.create_task(probe_second())
            await settle(entered.wait())
            await asyncio.gather(first, second)
            await store.close()

    async def test_a_finish_asked_while_parked_writes_its_marker_after_the_store_answers(self) -> None:
        with _park_for(3.0):
            store = self._store(down_for=0.0)
            claim = ResumeClaim(_LOG, store)
            _, handle = await claim.decide("c1")
            answers = {"up": False}

            async def finish(*_a, **_k):  # noqa: ANN202
                return True if answers["up"] else None

            store.finish = finish  # type: ignore[method-assign]
            store._park()
            handle_done = asyncio.create_task(claim.finish(handle, StartOutcome.STARTED))
            await settle(handle_done)  # returns at once: the retries run in the background
            answers["up"] = True
            store._tripped = False
            store._recovered.set()  # the probe saw the store
            assert await claim.wait_finishers(3) == 0
            assert handle.finished and handle.heartbeat is None
            await store.close()


class TestTheClaimsOwnTasks:
    async def test_a_task_of_the_claim_has_no_org_of_its_caller_and_its_error_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from app.connectors.core.sync.resume_claim import _spawn
        from app.core.org_context import current_org_id, for_org

        seen: list = []
        detail = "-".join(["ended", "badly"])  # the text of the error: not in the source line a stack shows

        async def boom() -> None:
            try:
                seen.append(current_org_id())
            except Exception:
                seen.append(None)
            raise RuntimeError(detail)

        with for_org("org-a", job="resume_sync"), caplog.at_level(logging.ERROR, logger="test"):
            task = _spawn(boom(), "resume_probe_test", _LOG)
        await asyncio.wait([task])
        await asyncio.sleep(0)
        assert seen == [None], "the caller's org is not carried into a task that outlives the call"
        fields = failure_line(caplog.records, "resume_claim.task_failed", "internal", logging.ERROR, detail)
        assert fields["resume_task"] == "resume_probe_test"


class TestParkingIsBounded:
    @staticmethod
    def _down_store(probe):  # noqa: ANN205
        async def script(*_a, **_k):  # noqa: ANN202
            raise ConnectionError("refused")

        client = MagicMock()
        client.register_script = lambda _lua: script
        client.set = probe
        return ResumeClaimStore(_LOG, client, "")

    async def test_a_probe_that_hangs_cannot_reopen_the_store_after_the_deadline(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        cancelled = False

        async def hanging_probe(*_a, **_k):  # noqa: ANN202
            nonlocal cancelled
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return True

        with _park_for(0.2), patch(
            "app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.05
        ):
            store = self._down_store(hanging_probe)
            for i in range(3):
                await store.claim(f"c{i}", "t", 0)
            assert await asyncio.wait_for(store.wait_recovered(), 3) is False
            assert entered.is_set(), "a probe was in flight when the deadline passed"
            assert cancelled, "the deadline cancels the probe in flight"
            assert store.gave_up and store.tripped

    async def test_the_probe_is_a_write_so_a_server_that_only_answers_ping_is_not_back(self) -> None:
        async def refuses_writes(*_a, **_k):  # noqa: ANN202
            raise RuntimeError("READONLY You can't write against a read only replica.")

        with _park_for(0.3), patch(
            "app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.05
        ):
            store = self._down_store(refuses_writes)
            store._client.ping = AsyncMock(return_value=True)
            for i in range(3):
                await store.claim(f"c{i}", "t", 0)
            assert await asyncio.wait_for(store.wait_recovered(), 3) is False

    async def test_a_store_that_answers_and_fails_again_is_waited_for_again(self) -> None:
        """Two outages seconds apart are two waits, each in full: a store that came back once and failed again is not
        given up on (everything parked then started a second time on a flapping store)."""
        with _park_for(5.0), patch("app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.02):
            store = self._down_store(AsyncMock(return_value=True))
            for i in range(3):
                await store.claim(f"c{i}", "t", 0)
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
            for i in range(3):
                await store.claim(f"d{i}", "t", 0)
            assert store.tripped and not store.gave_up, "the second outage is parked, not given up on"
            assert await asyncio.wait_for(store.wait_recovered(), 3) is True
            assert store.recoveries == 2

    async def test_each_outage_is_waited_for_up_to_the_configured_wait(self) -> None:
        with _park_for(0.15), patch("app.connectors.core.sync.resume_claim._PROBE_EVERY_SECONDS", 0.02):
            store = self._down_store(AsyncMock(side_effect=ConnectionError("refused")))
            for i in range(3):
                await store.claim(f"c{i}", "t", 0)
            assert await asyncio.wait_for(store.wait_recovered(), 3) is False
            assert store.gave_up


class TestTheCoverageOfAMarker:
    async def test_the_claim_keeps_the_acquire_time_the_server_gave(self) -> None:
        async def claim_script(*_a, **_k):  # noqa: ANN202
            return [b"acquired", b"123456"]

        client = MagicMock()
        client.register_script = lambda _lua: claim_script
        store = ResumeClaimStore(_LOG, client, "")
        assert await store.claim("c1", "tok", 0) is Claim.ACQUIRED
        assert store._acquired_at["tok"] == 123456

    async def test_the_finish_passes_that_time_so_a_lapsed_lease_marker_does_not_cover_later_interruptions(self) -> None:
        seen: list = []

        async def finish_script(*, keys, args):  # noqa: ANN202
            seen.append(args)
            return 1

        scripts = iter([AsyncMock(), AsyncMock(), finish_script])
        client = MagicMock()
        client.register_script = lambda _lua: next(scripts)
        store = ResumeClaimStore(_LOG, client, "")
        store._acquired_at["tok"] = 777
        assert await store.finish("c1", "tok", started=True) is True
        assert seen[0][3] == 777


class TestPostgresFinishKeepsTheAcquireTimeUntilCommit:
    async def test_a_commit_that_fails_leaves_the_time_for_the_finish_asked_again(self) -> None:
        from app.connectors.core.sync.resume_claim import PgResumeClaimStore

        class Tx:
            async def fetchval(self, *_a):  # noqa: ANN202
                return 0  # no lease held, none live: the lapsed-lease branch

            async def execute(self, *_a):  # noqa: ANN202
                return None

        class Locked:
            async def __aenter__(self):  # noqa: ANN204
                return Tx()

            async def __aexit__(self, *_exc):  # noqa: ANN204
                raise ConnectionError("commit failed")

        state = MagicMock()
        state.locked = lambda *_a, **_k: Locked()
        store = PgResumeClaimStore(_LOG, state)
        store._acquired_at["tok"] = 100
        assert await store.finish("c1", "tok", started=True) is None
        assert store._acquired_at.get("tok") == 100, "the retry writes the original acquire time, not a later one"


class TestReviewFixes:
    """Cases the review of the boot resume found: each fails on the code before the fix."""

    @pytest.fixture(autouse=True)
    def _no_sleep(self):  # noqa: ANN202
        real_sleep = asyncio.sleep

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop):
            yield

    async def test_an_unreadable_baseline_is_read_again_while_the_holder_still_holds(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, first = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await a.finish(first, StartOutcome.STARTED)  # an old marker
        store.marker_read_fails = True
        store.now += 1
        _, holder = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.HELD  # its baseline read fails
        store.marker_read_fails = False  # the store answers again
        real = b.decide
        polls = 0

        async def decide(*args, **kwargs):  # noqa: ANN202
            nonlocal polls
            polls += 1
            if polls == 2:
                store.now += 1
                await a.finish(holder, StartOutcome.STARTED)  # the holder's resume is made while b waits
            return await real(*args, **kwargs)

        resume = AsyncMock(return_value=StartOutcome.STARTED)
        with patch.object(b, "decide", decide):
            assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is False
        resume.assert_not_awaited()

    async def test_a_baseline_that_stays_unreadable_keeps_the_always_owed_fallback(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, holder = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        store.marker_read_fails = True
        assert (await b.decide("c1", owed_since_ms=OWED_ALWAYS))[0] is Claim.HELD
        await _die(a, holder)
        store.now += store.lease_seconds + 1
        resume = AsyncMock(return_value=StartOutcome.STARTED)
        assert await b.wait_for_takeover("c1", resume, owed_since_ms=OWED_ALWAYS) is True
        resume.assert_awaited_once()

    async def test_a_webhook_holder_that_finishes_during_the_recovery_grace_is_not_resumed_over(self) -> None:
        """B takes a lapsed lease after the store recovered and gives it back to let A write its marker. A's marker, made in
        that wait, is a resume of this connector: B's retry must honour it though the connector is always owed."""
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await _die(a, handle)
        store.now += store.lease_seconds + 1  # A's lease lapsed while the store was unreachable
        real_sleep_calls = 0

        async def grace(_seconds: float) -> None:
            nonlocal real_sleep_calls
            real_sleep_calls += 1
            if real_sleep_calls == 1:
                store.now += 1
                await a.finish(handle, StartOutcome.STARTED)  # A's queued finish lands

        with patch.object(store, "had_trouble_within", lambda _s: True), patch(
            "app.connectors.core.sync.resume_claim.asyncio.sleep", grace
        ):
            outcome, _ = await b.decide("c1", owed_since_ms=OWED_ALWAYS)
        assert outcome is Claim.DONE

    async def test_a_webhook_holder_that_never_finishes_is_still_resumed_after_the_grace(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await _die(a, handle)
        store.now += store.lease_seconds + 1
        with patch.object(store, "had_trouble_within", lambda _s: True):
            outcome, taken = await b.decide("c1", owed_since_ms=OWED_ALWAYS)
        assert outcome is Claim.ACQUIRED and taken is not None
        await _die(b, taken)

    async def test_a_renewal_the_store_cannot_answer_does_not_admit_a_start_while_a_peer_may_hold_the_lease(self) -> None:
        store = FakeStore()
        a = _claim(store)
        _, handle = await a.decide("c1")
        clock = {"t": 0.0}

        async def never_answers(*_a, **_k):  # noqa: ANN202
            clock["t"] += 10.0
            return Renewal.ERROR

        with patch.object(store, "renew", never_answers), patch(
            "app.connectors.core.sync.resume_claim._clock", lambda: clock["t"]
        ):
            assert await a.still_ours(handle) is False
        assert handle.lost, "the caller keeps a takeover waiter for it"
        await _die(a, handle)

    async def test_a_renewal_that_is_unanswered_once_is_asked_again_and_starts(self) -> None:
        store = FakeStore()
        a = _claim(store)
        _, handle = await a.decide("c1")
        real = store.renew
        asked = 0

        async def once_then_ok(*args, **kwargs):  # noqa: ANN202
            nonlocal asked
            asked += 1
            return Renewal.ERROR if asked == 1 else await real(*args, **kwargs)

        with patch.object(store, "renew", once_then_ok):
            assert await a.still_ours(handle) is True
        assert asked == 2 and not handle.lost
        await _die(a, handle)

    async def test_a_store_given_up_on_lets_the_fence_through_unclaimed(self) -> None:
        store = FakeStore()
        a = _claim(store)
        _, handle = await a.decide("c1")
        store.tripped = True  # given up on for this boot
        assert await a.still_ours(handle) is True
        await _die(a, handle)

    async def test_a_finish_asked_again_keeps_the_connectors_admission_slot_until_it_concludes(self) -> None:
        store = FakeStore()
        claim = _claim(store)
        claim._admit = asyncio.Semaphore(1)
        finish_up = asyncio.Event()

        async def finish(*_a, **_k):  # noqa: ANN202
            return True if finish_up.is_set() else None

        store.finish = finish  # type: ignore[method-assign]
        async with claim.admission():
            _, handle = await claim.decide("c1")
            await claim.finish(handle, StartOutcome.STARTED)  # the store did not answer: asked again in the background
        assert claim._admit.locked(), "the step is over but its marker is not written: the slot goes with the finisher"
        finish_up.set()
        assert await claim.wait_finishers(5) == 0
        assert not claim._admit.locked(), "released once the finisher concluded"

    async def test_a_confirmed_finish_releases_the_slot_with_the_step(self) -> None:
        store = FakeStore()
        claim = _claim(store)
        claim._admit = asyncio.Semaphore(1)
        async with claim.admission():
            _, handle = await claim.decide("c1")
            await claim.finish(handle, StartOutcome.STARTED)
        assert not claim._admit.locked()

    async def test_the_claim_stamps_the_interruption_it_covers_not_a_clock(self) -> None:
        """The script is sent only the token, the lease and the interruption: the stamp is that interruption (or, with none,
        the store's own time inside the script), so no process clock reaches it."""
        sent: list[list] = []

        def register(_lua: str):  # noqa: ANN202
            async def script(*, keys: list[str], args: list):  # noqa: ANN202
                sent.append(args)
                return ["acquired", str(args[2])]

            return script

        client = MagicMock()
        client.register_script = register
        store = ResumeClaimStore(_LOG, client, "")
        assert await store.claim("c1", "tok", 7) is Claim.ACQUIRED
        assert sent == [["tok", store.lease_seconds * 1000, 7]]
        assert store._acquired_at["tok"] == 7


class TestFactoryStartThatRaises:
    @staticmethod
    async def _start(*, begin_raises: bool = False, **kw) -> tuple[object, StartOutcome, MagicMock]:
        coordinator = MagicMock()
        coordinator.begin = (
            AsyncMock(side_effect=ConnectionError("store down"))
            if begin_raises
            else AsyncMock(return_value=(Admission.GRANTED, SyncLease("c1", "t", 1)))
        )
        coordinator.spawn = AsyncMock(side_effect=RuntimeError("spawn broke"))
        coordinator.end = AsyncMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        connector = MagicMock()
        with patch.object(ConnectorFactory, "initialize_connector", AsyncMock(return_value=connector)), patch(
            "app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator
        ), patch("app.connectors.core.factory.connector_factory.run_sync_task", lambda *a, **k: asyncio.sleep(0)):
            got, outcome = await ConnectorFactory.start_sync_with_outcome(
                name="s3", logger=_LOG, data_store_provider=MagicMock(), config_service=config_service,
                connector_id="c1", scope="team", created_by="u", **kw,
            )
        return got is connector, outcome, coordinator

    async def test_the_outcome_aware_path_keeps_the_built_connector(self) -> None:
        kept, outcome, coordinator = await self._start(keep_connector_on_error=True)
        assert kept and outcome is StartOutcome.FAILED
        coordinator.end.assert_awaited_once()

    async def test_a_connector_only_caller_still_gets_none(self) -> None:
        kept, outcome, _ = await self._start()
        assert not kept and outcome is StartOutcome.FAILED

    async def test_create_and_start_sync_asks_for_the_connector_only_with_return_outcome(self) -> None:
        with patch.object(ConnectorFactory, "start_sync_with_outcome", AsyncMock(return_value=(None, StartOutcome.FAILED))) as inner:
            await ConnectorFactory.create_and_start_sync(name="s3", connector_id="c1")
            await ConnectorFactory.create_and_start_sync(name="s3", connector_id="c1", return_outcome=True)
        assert [c.kwargs["keep_connector_on_error"] for c in inner.await_args_list] == [False, True]

    async def test_an_admission_that_raises_keeps_the_connector_only_for_the_outcome_aware_path(self) -> None:
        kept, outcome, _ = await self._start(begin_raises=True, keep_connector_on_error=True)
        assert kept and outcome is StartOutcome.FAILED
        kept, outcome, _ = await self._start(begin_raises=True)
        assert not kept and outcome is StartOutcome.FAILED, "a caller that wants only the connector gets none, as before"


class TestStartupFailuresAreLoggedByClass:
    """A failure at boot is one event with its class, and the text of the error (which can carry what a store or a
    vendor sent) is not written."""

    async def test_a_publish_that_raises_logs_one_text_free_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors_main import _publish_startup_resync

        dispatcher = MagicMock()
        dispatcher.submit = AsyncMock(side_effect=RuntimeError("secret-token-123"))
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        with caplog.at_level(logging.INFO, logger="test"), patch("app.connectors_main.get_dispatcher", return_value=dispatcher):
            outcome = await _publish_startup_resync(
                MagicMock(), config_service, _LOG, connector_name="s3", connector_id="c1", org_id="o1"
            )
        assert outcome is StartOutcome.FAILED
        fields = failure_line(caplog.records, "resume_claim.publish_failed", "internal", logging.ERROR, "secret-token-123")
        assert fields["connector_id"] == "c1"

    async def test_a_queue_write_that_raises_logs_one_text_free_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors_main import _settle_claim

        graph = MagicMock()
        graph.update_node = AsyncMock(side_effect=RuntimeError("secret-token-123"))
        with caplog.at_level(logging.INFO, logger="test"):
            await _settle_claim(_claim(None), None, StartOutcome.FAILED, graph, "c1", _LOG)
        failure_line(caplog.records, "resume_claim.queue_failed_start", "internal", logging.ERROR, "secret-token-123")

    async def test_an_org_that_failed_to_resume_logs_one_text_free_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        pods = _Pods(FakeStore())
        pods.failing_org = "o1"
        with caplog.at_level(logging.INFO, logger="test"):
            await pods.boot("a", _APPS[:1])
        failure_line(caplog.records, "resume_sync.org_failed", "internal", logging.ERROR)

    async def test_a_wake_that_is_declined_is_asked_again_while_the_connector_is_owed(self) -> None:
        from app.connectors_main import _wake_queued_start

        graph = MagicMock()
        graph.get_document = AsyncMock(side_effect=[{"status": "QUEUED"}, {"status": "QUEUED"}, {"status": "SYNCING"}])
        drain = AsyncMock(return_value=["c1"])  # published, which is not started: a busy consumer queues it again
        with patch("app.connectors_main.drain_queued_syncs", drain), patch("app.connectors_main.asyncio.sleep", AsyncMock()):
            await _wake_queued_start(graph, _LOG, "c1", "o1")
        assert drain.await_count == 3, "asked again while still queued, and stopped once it left the queue"


class TestBootRoundTwo:
    @pytest.fixture(autouse=True)
    def _no_sleep(self):  # noqa: ANN202
        real_sleep = asyncio.sleep

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop):
            yield

    async def test_a_failed_start_with_no_connector_is_still_queued(self) -> None:
        pods = _Pods(FakeStore())
        with patch.object(ConnectorFactory, "create_and_start_sync", AsyncMock(return_value=(None, StartOutcome.FAILED))):
            await pods.boot("a", _APPS[:1], patch_initialize=False)
        write = pods.graph_writes[-1][2]
        assert write["status"] == "QUEUED" and write[ConnectorStateKeys.PENDING_RESYNC] is True
        assert not pods.store.done

    async def test_a_connector_that_was_never_built_is_left_alone(self) -> None:
        pods = _Pods(FakeStore())
        with patch.object(ConnectorFactory, "create_and_start_sync", AsyncMock(return_value=(None, StartOutcome.NOT_BUILT))):
            await pods.boot("a", _APPS[:1], patch_initialize=False)
        assert pods.graph_writes == [] and not pods.store.done

    async def test_a_claim_the_store_never_settles_starts_nothing_and_keeps_watching(self) -> None:
        class Unsettled(FakeStore):
            async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
                return Claim.ERROR  # answers, badly, for ever: the breaker is never given a third error to count

        pods = _Pods(Unsettled())
        with patch("app.connectors.core.sync.resume_claim._REASK_MAX_SECONDS", 0.0):
            await pods.boot("a", _APPS[:1])
            assert pods.runs == [], "no start without the claim while the store has not been given up on"
            waiters = [t for t in asyncio.all_tasks() if (t.get_name() or "").startswith("resume_takeover_")]
            assert waiters, "the connector keeps a waiter"
            for task in waiters:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


class TestRoundTwo:
    @pytest.fixture(autouse=True)
    def _no_sleep(self):  # noqa: ANN202
        real_sleep = asyncio.sleep

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop):
            yield

    async def test_a_marker_written_since_the_lease_was_won_covers_the_start(self) -> None:
        """A slow holder records its resume after a peer won the lapsed lease: the peer's fence finds it and starts nothing."""
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, slow = await a.decide("c1", owed_since_ms=1)
        await _die(a, slow)
        store.now += store.lease_seconds + 1
        outcome, handle = await b.decide("c1", owed_since_ms=1)
        assert outcome is Claim.ACQUIRED and handle is not None
        await a.finish(slow, StartOutcome.STARTED)  # the slow holder's marker lands, the peer's lease stays
        assert await b.still_ours(handle) is False
        assert not handle.lost, "covered, not taken over: no waiter is kept for it"
        await _die(b, handle)

    async def test_a_marker_never_covers_an_always_owed_start(self) -> None:
        store = FakeStore()
        a, b = _claim(store), _claim(store)
        _, slow = await a.decide("c1", owed_since_ms=OWED_ALWAYS)
        await _die(a, slow)
        store.now += store.lease_seconds + 1
        _, handle = await b.decide("c1", owed_since_ms=OWED_ALWAYS)
        await a.finish(slow, StartOutcome.STARTED)
        assert await b.still_ours(handle) is True
        await _die(b, handle)

    def test_a_window_shorter_than_the_lease_is_raised_to_it(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setenv("CONNECTOR_RESUME_WINDOW_SECONDS", "1")
        monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "120")
        with caplog.at_level(logging.WARNING, logger="test"):
            store = FakeStore()
        assert store.window_seconds == 120
        logged_line(caplog.records, logging.WARNING, "CONNECTOR_RESUME_WINDOW_SECONDS")

    async def test_a_cancelled_parked_connector_does_not_release_a_slot_it_does_not_own(self) -> None:
        store = FakeStore()
        claim = _claim(store)
        claim._admit = asyncio.Semaphore(1)
        store._park()  # shut: a decision parks and gives its slot back
        parked_in = asyncio.Event()

        async def first() -> None:
            async with claim.admission():
                parked_in.set()
                await claim.decide("c1")

        holding, leave = asyncio.Event(), asyncio.Event()

        async def second() -> None:
            async with claim.admission():
                holding.set()
                await leave.wait()

        t1 = asyncio.create_task(first())
        await asyncio.wait_for(parked_in.wait(), 2)
        for _ in range(20):
            await asyncio.sleep(0)  # t1 is parked, its slot is free
        t2 = asyncio.create_task(second())
        await asyncio.wait_for(holding.wait(), 2)  # t2 took it
        t1.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t1
        leave.set()
        await t2
        assert t1.cancelled()
        assert claim._admit._value == 1, "the semaphore is back at its limit, not above it"
        await store.close()

    async def test_the_wait_does_not_dispatch_after_its_deadline(self) -> None:
        store = FakeStore()
        store.wait_max_seconds = 1
        a, b = _claim(store), _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)
            store.now += store.lease_seconds + 1  # the holder dies while the waiter sleeps
            await _REAL_SLEEP(min(seconds, 1.0) + 0.2)  # and the sleep ends after the wait's budget

        resume = AsyncMock(return_value=StartOutcome.STARTED)
        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", sleep):
            assert await b.wait_for_takeover("c1", resume) is False
        resume.assert_not_awaited()
        assert slept[0] <= 1.0, "a sleep never outlasts what is left of the wait"


class TestRoundThree:
    @pytest.fixture(autouse=True)
    def _no_sleep(self):  # noqa: ANN202
        real_sleep = asyncio.sleep

        async def hop(_seconds: float) -> None:
            await real_sleep(0)

        with patch("app.connectors.core.sync.resume_claim.asyncio.sleep", hop):
            yield

    async def test_no_queued_start_wake_is_spawned_once_shutdown_has_begun(self) -> None:
        pods = _Pods(FakeStore())
        pods.store.lease["s3"] = ("ghost", pods.store.now + pods.store.lease_seconds)
        pods.closing = True
        with patch("app.connectors_main.drain_queued_syncs", AsyncMock(return_value=[])) as drain:
            await pods.boot("b", _APPS[:1], publish_result=SubmitResult.FAILED, takeovers=True)
            for _ in range(50):
                await asyncio.sleep(0)
        drain.assert_not_awaited()

    async def test_a_takeover_reads_the_current_manual_intent(self) -> None:
        pods = _Pods(FakeStore(), strategy="MANUAL")
        pods.store.lease["s3"] = ("ghost", pods.store.now + pods.store.lease_seconds)
        pods.current_app = {**_APPS[0], ConnectorStateKeys.PENDING_FULL_SYNC: True, ConnectorStateKeys.PENDING_RESYNC: True}
        await pods.boot("b", _APPS[:1], takeovers=True)  # the listing shows nothing owed
        assert pods.published == ["s3"], "a full sync the restart cut short is resumed though the listing predates it"

    async def test_a_connector_no_longer_flagged_when_the_claim_is_won_is_not_started(self) -> None:
        """An interruption recorded between the claim and the holder's run is served by that run, which clears the flag."""
        pods = _Pods(FakeStore())
        pods.current_app = dict(_APPS[0])  # nothing owed now
        flagged = {**_APPS[0], ConnectorStateKeys.PENDING_RESYNC: True, ConnectorStateKeys.LAST_SYNC_FINISHED_AT: 5_000}
        await pods.boot("a", [flagged])
        assert pods.runs == [] and not pods.store.lease, "nothing started, and the claim was given back"

    async def test_a_renewal_whose_reply_is_older_than_the_lease_does_not_admit_a_start(self) -> None:
        store = FakeStore()
        store.lease_seconds = 1
        a = _claim(store)
        _, handle = await a.decide("c1")
        await _die(a, handle)
        clock = {"t": 0.0}
        calls = 0

        async def slow_ok(*_a, **_k) -> Renewal:
            nonlocal calls
            calls += 1
            clock["t"] += 1.5  # the reply came back after the lease ran out
            return Renewal.OK

        with patch.object(store, "renew", slow_ok), patch("app.connectors.core.sync.resume_claim._clock", lambda: clock["t"]):
            assert await a.still_ours(handle) is False
        assert handle.lost and calls >= 1
