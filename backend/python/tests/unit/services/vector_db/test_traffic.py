"""Vector store lanes: indexing cannot take the store's capacity from searches, and the store's health slows indexing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.db.errors import TooManyConnections
from app.services.resource_governor import policy as policy_mod
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)
from app.services.resource_governor.models import (
    Ceilings,
    ControllerState,
    Limits,
    Pool,
    PoolDemand,
    ResourceSnapshot,
)
from app.services.resource_governor.policy import SAMPLE_INTERVAL_SECONDS, next_limits
from app.services.vector_db import traffic
from app.services.vector_db.models import SearchFailureKind
from app.services.vector_db.search_retry import (
    VectorSearchUnavailableError,
    query_nearest_points_with_retry,
)
from app.services.vector_db.traffic import (
    VectorLane,
    govern_vector_traffic,
    lane_limit,
    lane_of,
    reset_vector_traffic,
)
from app.utils.logger import log_record_fields
from app.utils.loop_lag_monitor import LoopLagMonitor
from tests.support.loop_clock import holdable_loop_time
from tests.support.platform_event_capture import event_calls
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.asyncio


class _StoreTimeout(Exception):
    """What a provider's client raises when the store times out."""


class _StoreDown(Exception):
    """What a provider's client raises when the store cannot be reached."""


class _FakeStore:
    """The parts of ``IVectorDBService`` the lanes touch, with calls that can be held open."""

    def __init__(self, name: str = "qdrant") -> None:
        self.name = name
        self.release = asyncio.Event()
        self.in_flight = 0
        self.peak = 0
        self.hold = False
        self.error: BaseException | None = None
        self.clock: list[float] | None = None
        self.takes = 0.0
        # Seconds the store takes to answer, waited on the loop's clock.
        self.answers_after = 0.0

    def get_service_name(self) -> str:
        return self.name

    def transient_search_error(self, error: BaseException) -> SearchFailureKind | None:
        if isinstance(error, _StoreTimeout):
            return SearchFailureKind.TIMEOUT
        if isinstance(error, _StoreDown):
            return SearchFailureKind.UNAVAILABLE
        return None

    async def _run(self) -> str:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if self.hold:
                await self.release.wait()
            if self.answers_after:
                await asyncio.sleep(self.answers_after)
            if self.clock is not None:
                self.clock[0] += self.takes
            if self.error is not None:
                raise self.error
            return "ok"
        finally:
            self.in_flight -= 1

    async def query_nearest_points(self, collection_name: str, requests: list[Any]) -> Any:  # noqa: ANN401
        return await self._run()

    async def upsert_points(self, collection_name: str, points: list[Any]) -> Any:  # noqa: ANN401
        return await self._run()

    async def create_collection(self, collection_name: str) -> Any:  # noqa: ANN401
        return await self._run()

    async def scroll_all(self, collection_name: str) -> list[str]:
        # A provider method that calls its own methods, as stray sweeps and membership resyncs do.
        return [await self.query_nearest_points(collection_name, []) for _ in range(3)]

    async def health_check(self) -> str:
        return await self._run()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[DownstreamFeedback]:
    for name in (traffic.SEARCH_CONCURRENCY_ENV, traffic.INDEXING_CONCURRENCY_ENV, traffic.SLOW_CALL_ENV,
                 "INDEXING_UVICORN_WORKERS"):
        monkeypatch.delenv(name, raising=False)
    reset_vector_traffic()
    feedback = DownstreamFeedback()
    set_default_downstream_feedback(feedback)
    yield feedback
    set_default_downstream_feedback(None)
    reset_vector_traffic()


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class TestLimits:
    async def test_defaults_and_worker_share(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert lane_limit(VectorLane.SEARCH) == traffic.DEFAULT_SEARCH_CONCURRENCY
        assert lane_limit(VectorLane.INDEXING) == traffic.DEFAULT_INDEXING_CONCURRENCY
        monkeypatch.setenv("INDEXING_UVICORN_WORKERS", "4")
        assert lane_limit(VectorLane.INDEXING) == traffic.DEFAULT_INDEXING_CONCURRENCY // 4
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "2")
        assert lane_limit(VectorLane.INDEXING) == 1

    @pytest.mark.parametrize("raw", ["0"])
    async def test_zero_removes_the_limit(self, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, raw)
        monkeypatch.setenv(traffic.SEARCH_CONCURRENCY_ENV, raw)
        assert lane_limit(VectorLane.INDEXING) is None
        assert lane_limit(VectorLane.SEARCH) is None

    @pytest.mark.parametrize("raw", ["many", "-3"])
    async def test_an_unusable_value_keeps_the_default(self, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
        monkeypatch.setenv(traffic.SEARCH_CONCURRENCY_ENV, raw)
        assert lane_limit(VectorLane.SEARCH) == traffic.DEFAULT_SEARCH_CONCURRENCY

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "1e309"])
    async def test_a_non_finite_slow_call_threshold_keeps_the_default(self, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
        """NaN passed `< 0` and turned the slow-call signal off: every comparison with it is false."""
        monkeypatch.setenv(traffic.SLOW_CALL_ENV, raw)
        assert traffic._env_number(traffic.SLOW_CALL_ENV, traffic.DEFAULT_SLOW_CALL_SECONDS, cast=float) \
            == traffic.DEFAULT_SLOW_CALL_SECONDS

    async def test_the_indexing_lane_bounds_calls_in_flight_across_stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "2")
        stores = [_FakeStore(), _FakeStore()]
        for store in stores:
            store.hold = True
            govern_vector_traffic(store, VectorLane.INDEXING)
        calls = [asyncio.create_task(stores[i % 2].upsert_points("records", [])) for i in range(6)]
        await _settle()
        assert sum(store.in_flight for store in stores) == 2
        for store in stores:
            store.release.set()
        assert await asyncio.gather(*calls) == ["ok"] * 6

    async def test_a_cancelled_waiter_gives_its_place_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.hold = True
        first = asyncio.create_task(store.upsert_points("records", []))
        waiting = asyncio.create_task(store.upsert_points("records", []))
        await _settle()
        waiting.cancel()
        await _settle()
        store.release.set()
        assert await first == "ok"
        store.hold = False
        assert await settle(store.upsert_points("records", [])) == "ok"

    async def test_the_calls_waiting_for_a_permit_can_be_read_by_work_that_can_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        assert traffic.lane_waiting(VectorLane.INDEXING) == 0
        store.hold = True
        calls = [asyncio.create_task(store.upsert_points("records", [])) for _ in range(3)]
        await _settle()
        assert traffic.lane_waiting(VectorLane.INDEXING) == 2          # one holds the permit, two wait for it
        assert traffic.lane_waiting(VectorLane.SEARCH) == 0
        store.release.set()
        assert await asyncio.gather(*calls) == ["ok"] * 3
        assert traffic.lane_waiting(VectorLane.INDEXING) == 0

    async def test_a_store_calling_its_own_methods_does_not_wait_on_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        assert await settle(store.scroll_all("records")) == ["ok"] * 3

    async def test_a_probe_answers_while_the_lane_is_full(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.hold = True
        busy = asyncio.create_task(store.upsert_points("records", []))
        await _settle()
        store.hold = False
        assert await settle(store.health_check()) == "ok"
        store.release.set()
        await busy

    async def test_searches_are_not_held_by_a_saturated_indexing_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        indexing = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        search = govern_vector_traffic(_FakeStore(), VectorLane.SEARCH)
        indexing.hold = True
        backlog = [asyncio.create_task(indexing.upsert_points("records", [])) for _ in range(20)]
        await _settle()
        assert indexing.in_flight == 1

        assert await settle(search.query_nearest_points("records", [])) == "ok"

        indexing.release.set()
        await asyncio.gather(*backlog)

    async def test_the_lane_is_remembered_for_the_retry(self) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        assert lane_of(store) is VectorLane.INDEXING
        assert lane_of(govern_vector_traffic(_FakeStore(), None)) is None


class TestLaneGauges:
    async def test_the_gauges_show_a_full_lane_and_its_queue_then_drain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.hold = True
        with event_calls("vector_traffic.lane.measured", "lane", "in_use", "waiting") as measured, \
                event_calls("vector_traffic.lane.limited", "lane", "limit") as limit:
            first = asyncio.create_task(store.upsert_points("records", []))
            queued = asyncio.create_task(store.upsert_points("records", []))
            await _settle()
            limit.assert_called_once_with("indexing", 1)
            measured.assert_called_with("indexing", 1, 1)
            store.release.set()
            assert await asyncio.gather(first, queued) == ["ok", "ok"]
            measured.assert_called_with("indexing", 0, 0)


class TestHealthSignal:
    async def test_a_transient_timeout_is_reported_as_a_timeout(self, _fresh: DownstreamFeedback) -> None:
        store = govern_vector_traffic(_FakeStore("opensearch"), VectorLane.INDEXING)
        store.error = _StoreTimeout()
        with pytest.raises(_StoreTimeout):
            await store.query_nearest_points("records", [])
        assert _fresh.drain().timeouts == {"opensearch": 1}

    @pytest.mark.parametrize("error", [_StoreDown(), ConnectionResetError()])
    async def test_an_unreachable_store_is_reported_unavailable(
        self, _fresh: DownstreamFeedback, error: BaseException,
    ) -> None:
        store = govern_vector_traffic(_FakeStore("redis"), VectorLane.INDEXING)
        store.error = error
        with pytest.raises(type(error)):
            await store.upsert_points("records", [])
        assert _fresh.drain().unavailable == {"redis": 1}

    async def test_a_full_postgres_is_an_exhausted_pool(self, _fresh: DownstreamFeedback) -> None:
        store = govern_vector_traffic(_FakeStore("pgvector"), VectorLane.SEARCH)
        store.error = TooManyConnections()
        with pytest.raises(TooManyConnections):
            await store.query_nearest_points("records", [])
        assert _fresh.drain().pool_exhaustions == {"pgvector": 1}

    async def test_an_error_that_says_nothing_about_load_is_not_reported(self, _fresh: DownstreamFeedback) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.error = ValueError("bad filter")
        with pytest.raises(ValueError):
            await store.query_nearest_points("records", [])
        assert _fresh.drain().is_empty

    async def test_a_nested_failure_is_reported_once(self, _fresh: DownstreamFeedback) -> None:
        store = govern_vector_traffic(_FakeStore(), None)
        store.error = _StoreTimeout()
        with pytest.raises(_StoreTimeout):
            await store.scroll_all("records")
        assert _fresh.drain().timeouts == {"qdrant": 1}

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        now = [0.0]
        monkeypatch.setattr(traffic, "time", SimpleNamespace(monotonic=lambda: now[0]))
        return now

    async def test_a_slow_answer_counts_as_a_timeout(self, _fresh: DownstreamFeedback, clock: list[float]) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.clock, store.takes = clock, traffic.DEFAULT_SLOW_CALL_SECONDS + 1
        assert await store.query_nearest_points("records", []) == "ok"
        store.takes = 0.5
        await store.query_nearest_points("records", [])
        assert _fresh.drain().timeouts == {"qdrant": 1}

    async def test_a_call_cancelled_after_running_slow_counts(self, _fresh: DownstreamFeedback, clock: list[float]) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.SEARCH)
        store.hold = True
        call = asyncio.create_task(store.query_nearest_points("records", []))
        await _settle()
        clock[0] += traffic.DEFAULT_SLOW_CALL_SECONDS + 1
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert _fresh.drain().timeouts == {"qdrant": 1}

    async def test_an_upsert_is_allowed_the_threshold_per_batch(
        self, _fresh: DownstreamFeedback, clock: list[float],
    ) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.clock, store.takes = clock, 2.5 * traffic.DEFAULT_SLOW_CALL_SECONDS
        await store.upsert_points("records", [object()] * (3 * traffic.UPSERT_SLOW_BATCH_POINTS))
        assert _fresh.drain().is_empty
        await store.upsert_points("records", [object()] * traffic.UPSERT_SLOW_BATCH_POINTS)
        assert _fresh.drain().timeouts == {"qdrant": 1}

    async def test_an_index_build_reports_no_slowness(self, _fresh: DownstreamFeedback, clock: list[float]) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.clock, store.takes = clock, 10 * traffic.DEFAULT_SLOW_CALL_SECONDS
        await store.create_collection("records")
        assert _fresh.drain().is_empty

    async def test_the_wait_for_a_permit_is_not_store_time(
        self, _fresh: DownstreamFeedback, clock: list[float], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(traffic.INDEXING_CONCURRENCY_ENV, "1")
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.hold = True
        first = asyncio.create_task(store.query_nearest_points("records", []))
        queued = asyncio.create_task(store.query_nearest_points("records", []))
        await _settle()
        # Both calls answer at once; only the one that held the permit through the long stretch was slow.
        clock[0] += traffic.DEFAULT_SLOW_CALL_SECONDS + 1
        store.release.set()
        await asyncio.gather(first, queued)
        assert _fresh.drain().timeouts == {"qdrant": 1}


_EXCUSED = "vector_traffic.slow_call_excused"


@contextlib.contextmanager
def _monitored_loop(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[float], None]]:
    """The running loop with a lag monitor, on one clock shared with traffic; yields ``hold(seconds)``."""
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(traffic, "time", SimpleNamespace(monotonic=loop.time))
    monitor = LoopLagMonitor(logging.getLogger(__name__), "worker", warn_after=100, stack_after=None, clock=loop.time)
    monitor.start()
    try:
        yield hold
    finally:
        monitor.stop()


async def _backlog(after: float, hold: Callable[[float], None], seconds: float) -> None:
    """A task that wakes after *after* seconds and holds the loop for *seconds*, as work queued behind a freeze does."""
    await asyncio.sleep(after)
    hold(seconds)


def _excused(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [log_record_fields(r) for r in caplog.records if r.getMessage() == _EXCUSED]


class TestLoopHoldIsNotStoreTime:
    """A call can only resume once its loop is free: a hold by other work is this process's stall, not the store's."""

    async def test_a_quick_answer_held_up_by_the_loop_is_not_a_slow_store(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            store.answers_after = 2.0
            # Ticks at 0.5 and 1.0; the 9 s hold leaves the tick due at 1.5 and the answer (2.0) both overdue, and the
            # monitor's comes first.
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await store.query_nearest_points("records", [])
        assert _fresh.drain().is_empty
        [line] = _excused(caplog)
        assert line["service"] == "qdrant"
        assert line["op"] == "query_nearest_points"
        assert line["duration_ms"] == 10100
        assert line["loop_held_ms"] == 8600
        assert line["threshold_ms"] == 10000

    async def test_a_call_resumed_before_the_monitor_saw_the_hold_is_still_excused(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            # The answer (1.2) is due before the monitor's tick (1.5): the call resumes while the hold is still only
            # the monitor's overdue tick, not a recorded one.
            store.answers_after = 1.2
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await store.query_nearest_points("records", [])
        assert _fresh.drain().is_empty
        [line] = _excused(caplog)
        assert (line["duration_ms"], line["loop_held_ms"]) == (10100, 8600)

    async def test_a_really_slow_store_counts_on_a_held_loop(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            store.answers_after = traffic.DEFAULT_SLOW_CALL_SECONDS + 1
            await store.query_nearest_points("records", [])
            assert _fresh.drain().timeouts == {"qdrant": 1}
            # An 11.2 s answer held 3 s more by the loop: 14.1 s, of which 2.6 s are the hold the monitor saw.
            store.answers_after = 11.2
            loop = asyncio.get_running_loop()
            loop.call_later(11.1, hold, 3.0)
            await store.query_nearest_points("records", [])
        assert _fresh.drain().timeouts == {"qdrant": 1}
        assert _excused(caplog) == []

    async def test_a_quick_answer_held_up_by_a_freeze_and_its_backlog_is_not_a_slow_store(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            woken = [asyncio.create_task(_backlog(after, hold, 0.3)) for after in (1.6, 1.7)]
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            store.answers_after = 2.0
            # The 9 s freeze leaves the monitor's tick (1.5), two sleepers (1.6, 1.7) and the answer (2.0) overdue:
            # the monitor closes the freeze, then the sleepers hold the loop 0.6 s more before the call resumes.
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await store.query_nearest_points("records", [])
            await asyncio.gather(*woken)
        assert _fresh.drain().is_empty
        [line] = _excused(caplog)
        assert (line["duration_ms"], line["loop_held_ms"]) == (10700, 8700)

    async def test_a_freeze_early_in_a_slow_call_does_not_excuse_it(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            woken = [asyncio.create_task(_backlog(after, hold, 0.3)) for after in (1.6, 1.7)]
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            # The freeze and its backlog are over by 10.7 s; the loop is on time until the store answers at 13 s.
            store.answers_after = 13.0
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await store.query_nearest_points("records", [])
            await asyncio.gather(*woken)
        assert _fresh.drain().timeouts == {"qdrant": 1}
        assert _excused(caplog) == []

    async def test_a_hold_long_before_the_answer_does_not_excuse_a_slow_store(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            # Held 1.1 s -> 10.1 s, then free for the last 1.9 s before the store answers at 12 s.
            store.answers_after = 12.0
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await store.query_nearest_points("records", [])
        assert _fresh.drain().timeouts == {"qdrant": 1}
        assert _excused(caplog) == []

    async def test_a_hold_in_the_middle_of_a_slow_call_does_not_excuse_it(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            store.answers_after = 13.0
            asyncio.get_running_loop().call_later(4.0, hold, 4.0)
            await store.query_nearest_points("records", [])
        assert _fresh.drain().timeouts == {"qdrant": 1}
        assert _excused(caplog) == []

    async def test_a_loop_that_is_often_a_little_late_does_not_hide_a_slow_store(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """0.4 s held on every tick adds up to more than the slack an 11 s call has; only one of them delayed it."""
        with _monitored_loop(monkeypatch) as hold:
            loop = asyncio.get_running_loop()
            handle: list[asyncio.TimerHandle] = []

            def busy() -> None:
                hold(0.4)
                handle[:] = [loop.call_later(0.5, busy)]

            handle.append(loop.call_later(0.25, busy))
            store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
            store.answers_after = traffic.DEFAULT_SLOW_CALL_SECONDS + 1
            try:
                await store.query_nearest_points("records", [])
            finally:
                handle[0].cancel()
        assert _fresh.drain().timeouts == {"qdrant": 1}

    async def test_a_call_cancelled_during_a_loop_hold_is_not_a_slow_store(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=traffic.__name__)
        with _monitored_loop(monkeypatch) as hold:
            store = govern_vector_traffic(_FakeStore(), VectorLane.SEARCH)
            store.hold = True
            call = asyncio.create_task(store.query_nearest_points("records", []))
            asyncio.get_running_loop().call_later(1.1, hold, 9.0)
            await asyncio.sleep(2.0)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert _fresh.drain().is_empty
        [line] = _excused(caplog)
        assert line["loop_held_ms"] == 8600


class TestIndexingAdmissionFollowsTheStore:
    """The store's reports, drained by the governor, narrow the index pools and let them grow back."""

    @staticmethod
    def _snapshot() -> ResourceSnapshot:
        return ResourceSnapshot(
            cpu_quota=16.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
            mem_limit_bytes=64 * 1024 ** 3, mem_working_set_bytes=8 * 1024 ** 3,
            mem_working_set_raw_bytes=None, mem_baseline_bytes=None, source="test",
        )

    @staticmethod
    def _step(limits: Limits, state: ControllerState, now: float, feedback: DownstreamFeedback) -> tuple[Limits, ControllerState]:
        demand = {p: PoolDemand(permit_seconds=32 * SAMPLE_INTERVAL_SECONDS, blocked_acquires=3, completions=32) for p in Pool}
        return next_limits(
            limits, TestIndexingAdmissionFollowsTheStore._snapshot(),
            Ceilings(heavy=8, light=32, index_heavy=32, index_light=64), state, demand, now=now,
            feedback=feedback.drain(),
        )

    async def test_a_degraded_store_narrows_indexing_and_a_quiet_one_lets_it_grow_back(
        self, _fresh: DownstreamFeedback, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        now = [0.0]
        monkeypatch.setattr(traffic, "time", SimpleNamespace(monotonic=lambda: now[0]))
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        limits = Limits(values={Pool.HEAVY_PARSE: 4, Pool.LIGHT_PARSE: 16, Pool.INDEX_HEAVY: 32, Pool.INDEX_LIGHT: 64})

        # A disk-bound store: searches answer, but slowly.
        store.clock, store.takes = now, traffic.DEFAULT_SLOW_CALL_SECONDS + 5
        for _ in range(3):
            await store.query_nearest_points("entities", [])
        limits, state = self._step(limits, ControllerState.initial(), 0.0, _fresh)
        assert limits.get(Pool.INDEX_HEAVY) == 24
        assert limits.get(Pool.INDEX_LIGHT) == 48

        # Then it stops answering.
        store.error = _StoreDown()
        with pytest.raises(_StoreDown):
            await store.upsert_points("records", [])
        limits, state = self._step(limits, state, SAMPLE_INTERVAL_SECONDS, _fresh)
        assert limits.get(Pool.INDEX_HEAVY) == 12
        assert limits.get(Pool.INDEX_LIGHT) == 24

        # Healthy again: held for the cooldown and the clean samples, then growth resumes from where it was.
        store.error, store.takes = None, 0.1
        t = SAMPLE_INTERVAL_SECONDS + policy_mod.INCIDENT_COOLDOWN_SECONDS + 1.0
        seen: list[int] = []
        for i in range(4):
            await store.query_nearest_points("entities", [])
            limits, state = self._step(limits, state, t + i * SAMPLE_INTERVAL_SECONDS, _fresh)
            seen.append(limits.get(Pool.INDEX_HEAVY))
        assert seen[: policy_mod.DOWNSTREAM_GROW_CONFIRM_SAMPLES] == [12] * policy_mod.DOWNSTREAM_GROW_CONFIRM_SAMPLES
        assert 12 < seen[-1] <= 32


class TestIndexingSearchRetry:
    @pytest.fixture(autouse=True)
    def _no_backoff(self) -> Iterator[None]:
        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            yield

    async def test_a_timed_out_indexing_search_is_not_retried(self) -> None:
        store = govern_vector_traffic(_FakeStore(), VectorLane.INDEXING)
        store.error = _StoreTimeout()
        calls = 0
        original = store.query_nearest_points

        async def counted(**kwargs: Any) -> Any:  # noqa: ANN401
            nonlocal calls
            calls += 1
            return await original(**kwargs)

        store.query_nearest_points = counted
        with pytest.raises(VectorSearchUnavailableError):
            await query_nearest_points_with_retry(store, "entities", [], logger=logging.getLogger("t"))
        assert calls == 1

    async def test_a_dropped_connection_in_indexing_and_a_search_timeout_are_still_retried(self) -> None:
        for lane, error in ((VectorLane.INDEXING, _StoreDown()), (VectorLane.SEARCH, _StoreTimeout())):
            store = govern_vector_traffic(_FakeStore(), lane)
            outcomes = iter([error, None])
            original = store.query_nearest_points

            async def flaky(_store: _FakeStore = store, _outcomes: Any = outcomes, _original: Any = original, **kwargs: Any) -> Any:  # noqa: ANN401
                _store.error = next(_outcomes)
                return await _original(**kwargs)

            store.query_nearest_points = flaky
            assert await query_nearest_points_with_retry(store, "records", [], logger=logging.getLogger("t")) == "ok"
