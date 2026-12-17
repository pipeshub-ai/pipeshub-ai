"""Unit tests for consumer_concurrency — bridging, distributed leases,
gate-waiter tokens, and ceiling helpers."""

from __future__ import annotations

import asyncio
import itertools
import random
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging import consumer_concurrency as concurrency_module
from app.services.messaging.consumer_concurrency import (
    Admission,
    GateWaiters,
    GateWaiterToken,
    _normalize_operation,
    acquire_distributed_slot,
    acquire_index_slot,
    bridge_to_main_loop,
    clear_retry_tracking,
    dispatch_budget,
    dispatch_tier,
    effective_index_tier,
    get_gate_waiter_count,
    get_retry_count,
    increment_retry_and_check,
    index_ceiling,
    index_gates_saturated,
    index_lease_pool,
    log_distributed_error,
    parse_ceiling,
    parse_lease_pool,
    pending_task_ceiling,
    release_admission,
    release_distributed_slot,
    report_memory_incident_if_applicable,
)
from app.services.messaging.distributed_concurrency import DistributedLeaseSet
from app.services.messaging.lease import LeaseRenewer
from app.services.resource_governor.models import ParseTier, Pool
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.services.messaging.config import StreamMessage


def _make_host(
    running=True,
    main_loop=None,
    concurrency_manager=None,
    retry_manager=None,
    governor=None,
    parsing_semaphore=None,
    gate_waiters=0,
) -> SimpleNamespace:
    return SimpleNamespace(
        stage_admission=None,
        logger=MagicMock(),
        running=running,
        main_loop=main_loop,
        concurrency_manager=concurrency_manager,
        retry_manager=retry_manager,
        _distributed_log_times={},
        governor=governor,
        parsing_semaphore=parsing_semaphore,
        gate_waiters=_waiters(gate_waiters),
        _futures_lock=threading.Lock(),
    )


def _one_worker_governor(**ceilings) -> SimpleNamespace:
    """A governor stand-in for one worker process, whose share of the budget
    is the whole budget."""
    resolved = SimpleNamespace(**ceilings)
    return SimpleNamespace(
        ceilings=resolved,
        fleet_ceilings=resolved,
        heavy_parse_lease_limit=getattr(resolved, "heavy", None),
    )


def _waiters(count: int, tier: ParseTier = ParseTier.HEAVY) -> GateWaiters:
    waiters = GateWaiters()
    for _ in range(count):
        waiters.add(tier)
    return waiters


# ---------------------------------------------------------------------------
# _normalize_operation
# ---------------------------------------------------------------------------


class TestNormalizeOperation:
    def test_plain_operation(self) -> None:
        assert _normalize_operation("acquire:indexing") == "acquire:indexing"

    def test_record_operation_collapsed(self) -> None:
        assert _normalize_operation("acquire:record:abc-123") == "acquire:record"

    def test_nested_record_operation(self) -> None:
        assert _normalize_operation("release:record:some-id") == "release:record"


# ---------------------------------------------------------------------------
# bridge_to_main_loop
# ---------------------------------------------------------------------------


class TestBridgeToMainLoop:
    @pytest.mark.asyncio
    async def test_same_loop_direct_execution(self) -> None:
        host = _make_host(main_loop=asyncio.get_running_loop())

        async def coro() -> int:
            return 42

        result = await bridge_to_main_loop(host, coro())
        assert result == 42

    @pytest.mark.asyncio
    async def test_none_main_loop_direct_execution(self) -> None:
        host = _make_host(main_loop=None)

        async def coro() -> int:
            return 99

        result = await bridge_to_main_loop(host, coro())
        assert result == 99

    @pytest.mark.asyncio
    async def test_stopped_main_loop_raises(self) -> None:
        loop = MagicMock()
        loop.is_running.return_value = False
        host = _make_host(main_loop=loop)

        async def coro() -> int:
            return 1

        asyncio.get_running_loop()
        with patch("app.services.messaging.consumer_concurrency.asyncio.get_running_loop", return_value=MagicMock()):
            with pytest.raises(RuntimeError, match="not running"):
                await bridge_to_main_loop(host, coro())


@contextmanager
def _main_loop_in_thread() -> Iterator[asyncio.AbstractEventLoop]:
    """A second running loop, standing in for the consumer's main loop."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    # bridge_to_main_loop checks is_running() before any await, and
    # thread.start() alone does not guarantee run_forever has begun.
    started = threading.Event()
    loop.call_soon_threadsafe(started.set)
    assert started.wait(5), "the stand-in main loop never started"
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


class TestBridgeDoesNotCancelTheMainLoopOperation:
    """A caller that stops waiting (record timeout, lease loss, shutdown)
    must not cancel the XACK/commit/requeue already in flight on the main
    loop: redis-py tears down a connection whose command was cancelled
    mid-read, and under a mass cancellation those teardowns were the pool
    storm."""

    @pytest.mark.asyncio
    async def test_timeout_leaves_the_operation_running_to_completion(self) -> None:
        with _main_loop_in_thread() as main_loop:
            host = _make_host(main_loop=main_loop)
            finished = threading.Event()
            cancelled = threading.Event()

            async def slow_ack() -> str:
                try:
                    await asyncio.sleep(0.2)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                finished.set()
                return "acked"

            with pytest.raises(asyncio.TimeoutError):
                await bridge_to_main_loop(host, slow_ack(), timeout=0.02)

            assert finished.wait(2.0), "the main-loop operation was not allowed to finish"
            assert not cancelled.is_set()

    @pytest.mark.asyncio
    async def test_caller_cancellation_leaves_the_operation_running(self) -> None:
        with _main_loop_in_thread() as main_loop:
            host = _make_host(main_loop=main_loop)
            finished = threading.Event()

            async def slow_ack() -> None:
                await asyncio.sleep(0.2)
                finished.set()

            task = asyncio.create_task(bridge_to_main_loop(host, slow_ack(), timeout=5.0))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert finished.wait(2.0)

    @pytest.mark.asyncio
    async def test_a_detached_failure_is_consumed_quietly(self) -> None:
        """Its outcome is retrieved so asyncio never logs an unretrieved
        exception for an operation whose caller has already moved on."""
        with _main_loop_in_thread() as main_loop:
            host = _make_host(main_loop=main_loop)
            raised = threading.Event()

            async def failing_ack() -> None:
                await asyncio.sleep(0.05)
                raised.set()
                raise ConnectionError("redis went away")

            with pytest.raises(asyncio.TimeoutError):
                await bridge_to_main_loop(host, failing_ack(), timeout=0.01)
            assert raised.wait(2.0)
            # Give the done-callback a turn on the main loop.
            done = threading.Event()
            main_loop.call_soon_threadsafe(done.set)
            assert done.wait(2.0)

    @pytest.mark.asyncio
    async def test_a_completed_result_is_still_returned(self) -> None:
        with _main_loop_in_thread() as main_loop:
            host = _make_host(main_loop=main_loop)

            async def quick() -> str:
                return "acked"

            assert await bridge_to_main_loop(host, quick(), timeout=5.0) == "acked"


# ---------------------------------------------------------------------------
# log_distributed_error
# ---------------------------------------------------------------------------


class TestLogDistributedError:
    def test_first_log(self) -> None:
        host = _make_host()
        log_distributed_error(host, "acquire:indexing", RuntimeError("fail"))
        host.logger.warning.assert_called_once()

    def test_throttled_within_30s(self) -> None:
        host = _make_host()
        host._distributed_log_times["acquire:indexing"] = float("inf")
        log_distributed_error(host, "acquire:indexing", RuntimeError("fail"))
        host.logger.warning.assert_not_called()

    def test_record_operation_collapsed(self) -> None:
        host = _make_host()
        log_distributed_error(host, "acquire:record:abc", RuntimeError("fail"))
        assert "acquire:record" in host._distributed_log_times


# ---------------------------------------------------------------------------
# acquire_distributed_slot
# ---------------------------------------------------------------------------


@contextmanager
def _lease_env(*, budget: int = 5, max_backoff: float = 0.04) -> Iterator[MagicMock]:
    """messaging_env stubbed for the lease-acquire path.

    Patched wholesale (the module reads properties off it), so every knob the
    backoff uses has to be a real number or min()/uniform() get a MagicMock.
    """
    with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
        env.concurrency_lease_seconds = 30
        env.concurrency_acquire_poll_seconds = 0.01
        env.concurrency_acquire_max_backoff_seconds = max_backoff
        env.concurrency_failure_budget = budget
        yield env


def _ticking(loop: asyncio.AbstractEventLoop) -> Callable[[], float]:
    """The loop clock the test controls, moving a microsecond at every read. On the loop clock alone a sleep shorter
    than the clock can resolve never moves it, and a deadline check left a sliver short would spin for ever."""
    reads = itertools.count()
    return lambda: loop.time() + next(reads) * 1e-6


class TestAcquireDistributedSlot:
    @pytest.mark.asyncio
    async def test_no_manager_returns_true(self) -> None:
        host = _make_host(concurrency_manager=None)
        result = await acquire_distributed_slot(host, "pool", "owner", 5)
        assert result is True

    @pytest.mark.asyncio
    async def test_acquired_on_first_try(self) -> None:
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=True)
        host = _make_host(concurrency_manager=manager, main_loop=asyncio.get_running_loop())

        result = await acquire_distributed_slot(host, "pool", "owner", 5)
        assert result is True

    @pytest.mark.asyncio
    async def test_not_running_returns_false(self) -> None:
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=False)
        host = _make_host(
            running=False,
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        result = await acquire_distributed_slot(host, "pool", "owner", 5)
        assert result is False

    @pytest.mark.asyncio
    async def test_deadline_expires(self) -> None:
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=False)
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        with _lease_env():
            result = await acquire_distributed_slot(host, "pool", "owner", 5, deadline_seconds=0.05)
        assert result is False

    @pytest.mark.asyncio
    async def test_backoff_never_outlives_the_callers_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The record lease waits 10s while the backoff grows to 5s, so an
        unclamped sleep would hold the outer index permit up to half again as
        long as the caller asked for — the convoy the deadline exists to
        prevent."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=False)
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        deadline = 0.08
        # A backoff cap far larger than the deadline: unclamped, the first
        # sleep alone overruns it many times over.
        # On a loop clock the test controls (the slot code's clock pointed at it), so the deadline is measured
        # exactly: "< 4 x deadline" on the wall clock also measured the runner.
        virtual_loop_time(monkeypatch)
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(concurrency_module, "time", SimpleNamespace(**{**vars(time), "monotonic": _ticking(loop)}))
        with _lease_env(max_backoff=2.0):
            start = loop.time()
            result = await acquire_distributed_slot(
                host, "record:r1", "owner", 1, deadline_seconds=deadline
            )
            elapsed = loop.time() - start

        assert result is False
        assert elapsed == pytest.approx(deadline, abs=1e-3), (
            f"gave the permit back after {elapsed:.3f}s for a {deadline}s deadline"
        )

    async def test_contention_backs_off_instead_of_hammering_redis(self) -> None:
        """The flat 0.5s poll is what made an outage self-sustaining: load on
        Redis scaled with the size of the queue waiting on it, so the busier
        the pipeline the harder it hit the thing it was waiting for. Backoff
        has to bound the attempts a single waiter makes over a window."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(return_value=False)
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        # base 0.01s growing to a 0.2s cap, mirroring the shipped 0.5s->5s
        # ratio. The window is counted on a clock the sleeps advance and the
        # jitter draws its mean: on the wall clock with real draws the count
        # is a random variable (13 was seen), and a slow host adds to it.
        now = 0.0
        ceilings: list[float] = []
        real_sleep = asyncio.sleep

        async def sleep(delay: float) -> None:
            nonlocal now
            now += delay
            await real_sleep(0)

        def mean_draw(low: float, high: float) -> float:
            ceilings.append(high)
            return (low + high) / 2

        with (
            _lease_env(max_backoff=0.2),
            patch("app.services.messaging.consumer_concurrency.time", SimpleNamespace(monotonic=lambda: now)),
            patch.object(asyncio, "sleep", sleep),
            patch.object(random, "uniform", mean_draw),
        ):
            result = await acquire_distributed_slot(
                host, "parsing:light", "owner", 5, deadline_seconds=0.5
            )
        assert result is False
        assert ceilings[:6] == pytest.approx([0.02, 0.04, 0.08, 0.16, 0.2, 0.2])
        # The old flat 0.01s poll would make ~50 attempts in this window.
        assert manager.try_acquire.await_count <= 12

    async def test_deadline_is_honoured_while_redis_is_failing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The error path must respect the caller's deadline too. It used to
        loop straight back to the top, so a record holding the outer index
        permit kept waiting on its 10s per-record lease for as long as the
        failure budget lasted — the case where giving the permit back and
        letting the message be retried matters most."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(side_effect=ConnectionError("redis down"))
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        # The slot code's clock and its back-off sleeps on one loop clock the test controls, so the deadline is
        # measured exactly: on the wall clock a busy runner's stall in this 0.05 s window could cross a 1 s bound.
        virtual_loop_time(monkeypatch)
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(concurrency_module, "time", SimpleNamespace(**{**vars(time), "monotonic": _ticking(loop)}))
        started = loop.time()
        with _lease_env(budget=1000, max_backoff=0.02):
            result = await acquire_distributed_slot(
                host, "record:abc", "owner", 1, deadline_seconds=0.05
            )
        elapsed = loop.time() - started

        assert result is False
        # Bounded by the deadline, not by the (deliberately huge) budget: the last sleep is clamped to what is left.
        assert elapsed == pytest.approx(0.05, abs=1e-3)
        assert manager.try_acquire.await_count < 1000

    async def test_capacity_lease_fails_open_once_the_budget_is_spent(self) -> None:
        """A capacity lease is a cluster-wide cap over node-local gates. If
        Redis is unreachable, continuing under the local gate over-admits
        across the fleet but keeps every node working — the same bounded
        degradation DISTRIBUTED_INDEXING_CONCURRENCY=false chooses on purpose.
        Blocking forever instead is what wedged production."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(side_effect=ConnectionError("redis down"))
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        with _lease_env(budget=3):
            result = await acquire_distributed_slot(host, "parsing:light", "owner", 5)
        assert result is True
        assert manager.try_acquire.await_count == 3

    async def test_record_lease_fails_closed_once_the_budget_is_spent(self) -> None:
        """The per-record lease is mutual exclusion, not capacity: failing it
        open would let two deliveries of the same record index concurrently.
        It refuses instead, leaving the message for a retry that can take the
        lease properly."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(side_effect=ConnectionError("redis down"))
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        with _lease_env(budget=3):
            result = await acquire_distributed_slot(host, "record:abc", "owner", 1)
        assert result is False

    async def test_a_recovered_redis_resets_the_failure_budget(self) -> None:
        """A blip must not accumulate toward the budget across an hour of
        healthy operation, or a long-lived consumer eventually fails open for
        no current reason."""
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(
            side_effect=[ConnectionError("blip"), False, False, True]
        )
        host = _make_host(
            concurrency_manager=manager,
            main_loop=asyncio.get_running_loop(),
        )
        with _lease_env(budget=2):
            result = await acquire_distributed_slot(host, "indexing", "owner", 5)
        assert result is True
        assert manager.try_acquire.await_count == 4


# ---------------------------------------------------------------------------
# release_distributed_slot
# ---------------------------------------------------------------------------


class TestReleaseDistributedSlot:
    @pytest.mark.asyncio
    async def test_no_manager_noop(self) -> None:
        host = _make_host(concurrency_manager=None)
        await release_distributed_slot(host, "pool", "owner")

    @pytest.mark.asyncio
    async def test_release_called(self) -> None:
        manager = AsyncMock()
        manager.release = AsyncMock()
        host = _make_host(concurrency_manager=manager, main_loop=asyncio.get_running_loop())
        await release_distributed_slot(host, "pool", "owner")
        manager.release.assert_called_once_with("pool", "owner")

    @pytest.mark.asyncio
    async def test_release_error_logged(self) -> None:
        manager = AsyncMock()
        manager.release = AsyncMock(side_effect=RuntimeError("redis down"))
        host = _make_host(concurrency_manager=manager, main_loop=asyncio.get_running_loop())
        await release_distributed_slot(host, "pool", "owner")
        host.logger.warning.assert_called()


# ---------------------------------------------------------------------------
# Retry helpers
# ---------------------------------------------------------------------------


class TestRetryHelpers:
    @pytest.mark.asyncio
    async def test_clear_retry_no_manager(self) -> None:
        host = _make_host(retry_manager=None)
        await clear_retry_tracking(host, "msg-1")

    @pytest.mark.asyncio
    async def test_clear_retry_calls_manager(self) -> None:
        rm = AsyncMock()
        rm.clear = AsyncMock()
        host = _make_host(retry_manager=rm, main_loop=asyncio.get_running_loop())
        await clear_retry_tracking(host, "msg-1")
        rm.clear.assert_called_once_with("msg-1")

    @pytest.mark.asyncio
    async def test_get_retry_count_no_manager(self) -> None:
        host = _make_host(retry_manager=None)
        count = await get_retry_count(host, "msg-1")
        assert count == 0

    @pytest.mark.asyncio
    async def test_get_retry_count_with_manager(self) -> None:
        rm = AsyncMock()
        rm.get_count = AsyncMock(return_value=3)
        host = _make_host(retry_manager=rm, main_loop=asyncio.get_running_loop())
        count = await get_retry_count(host, "msg-1")
        assert count == 3

    @pytest.mark.asyncio
    async def test_increment_retry_no_manager(self) -> None:
        host = _make_host(retry_manager=None)
        count, exhausted = await increment_retry_and_check(host, "msg-1")
        assert count == 0
        assert exhausted is False

    @pytest.mark.asyncio
    async def test_increment_retry_with_manager(self) -> None:
        rm = AsyncMock()
        rm.increment_and_check = AsyncMock(return_value=(2, True))
        host = _make_host(retry_manager=rm, main_loop=asyncio.get_running_loop())
        count, exhausted = await increment_retry_and_check(host, "msg-1")
        assert count == 2
        assert exhausted is True


# ---------------------------------------------------------------------------
# Ceiling helpers
# ---------------------------------------------------------------------------


class TestCeilings:
    def test_index_ceiling_with_governor(self, monkeypatch) -> None:
        monkeypatch.setenv("INDEXING_SPLIT_LEASE_POOLS", "true")
        gov = _one_worker_governor(index=10, index_heavy=4, index_light=6)
        host = _make_host(governor=gov)
        assert index_ceiling(host, ParseTier.HEAVY) == 4
        assert index_ceiling(host, ParseTier.LIGHT) == 6

    def test_index_ceiling_defaults_to_heavy_for_an_unknown_tier(self, monkeypatch) -> None:
        """classify() resolves anything it does not recognise to HEAVY, and
        the ceiling lookup has to agree — an unclassifiable record must draw
        on the smaller budget, never the one sized for fast records."""
        monkeypatch.setenv("INDEXING_SPLIT_LEASE_POOLS", "true")
        gov = _one_worker_governor(index=10, index_heavy=4, index_light=6)
        host = _make_host(governor=gov)
        assert index_ceiling(host, None) == 4

    def test_index_ceiling_without_governor(self) -> None:
        host = _make_host(governor=None)
        with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
            env.max_concurrent_indexing = 4
            assert index_ceiling(host) == 4

    def test_parse_ceiling_heavy_with_governor(self) -> None:
        gov = _one_worker_governor(heavy=8, light=20)
        host = _make_host(governor=gov)
        assert parse_ceiling(host, ParseTier.HEAVY) == 8

    def test_parse_ceiling_light_with_governor(self) -> None:
        gov = _one_worker_governor(heavy=8, light=20)
        host = _make_host(governor=gov)
        assert parse_ceiling(host, ParseTier.LIGHT) == 20

    def test_parse_ceiling_none_tier_defaults_heavy(self) -> None:
        gov = _one_worker_governor(heavy=8, light=20)
        host = _make_host(governor=gov)
        assert parse_ceiling(host, None) == 8

    def test_parse_ceiling_without_governor(self) -> None:
        host = _make_host(governor=None)
        with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
            env.max_concurrent_parsing = 6
            assert parse_ceiling(host) == 6


class TestParseLeasePool:
    def test_light_pool(self) -> None:
        assert parse_lease_pool(ParseTier.LIGHT) == "parsing:light"

    def test_heavy_pool(self) -> None:
        assert parse_lease_pool(ParseTier.HEAVY) == "parsing"

    def test_none_defaults_heavy(self) -> None:
        assert parse_lease_pool(None) == "parsing"



class TestIndexLeasePoolSplitFlag:
    """The cluster-wide lease pool for light records is split only once
    INDEXING_SPLIT_LEASE_POOLS is on, because a previous-build replica admits
    every record into the shared ``indexing`` pool at the full budget. While
    both builds run, a separate light pool is additive and the fleet can
    exceed MAX_CONCURRENT_INDEXING by ``index_light``."""

    def _gov(self) -> None:
        return _one_worker_governor(index=10, index_heavy=4, index_light=6)

    def test_off_by_default_light_shares_the_legacy_pool_and_budget(self) -> None:
        host = _make_host(governor=self._gov())

        assert index_lease_pool(ParseTier.LIGHT) == "indexing"
        assert index_lease_pool(ParseTier.HEAVY) == "indexing"
        # Both tiers must send the *total*, matching what a previous-build
        # replica sends for the same pool — the Lua script enforces whichever
        # limit the caller passes, so a smaller one here would shrink the
        # shared pool for everybody.
        assert index_ceiling(host, ParseTier.LIGHT) == 10
        assert index_ceiling(host, ParseTier.HEAVY) == 10

    def test_on_light_takes_its_own_pool_and_tier_budget(self, monkeypatch) -> None:
        monkeypatch.setenv("INDEXING_SPLIT_LEASE_POOLS", "true")
        host = _make_host(governor=self._gov())

        assert index_lease_pool(ParseTier.LIGHT) == "indexing:light"
        assert index_lease_pool(ParseTier.HEAVY) == "indexing"
        assert index_ceiling(host, ParseTier.LIGHT) == 6
        assert index_ceiling(host, ParseTier.HEAVY) == 4

    def test_heavy_keeps_the_legacy_pool_name_in_both_modes(self, monkeypatch) -> None:
        """Renaming the heavy pool would split it from previous-build
        replicas too, doubling the cluster-wide cap during any rollout."""
        assert index_lease_pool(None) == "indexing"
        monkeypatch.setenv("INDEXING_SPLIT_LEASE_POOLS", "true")
        assert index_lease_pool(None) == "indexing"


# ---------------------------------------------------------------------------
# GateWaiterToken
# ---------------------------------------------------------------------------





class TestOnlyGrantedLeasesAreRecorded:
    """A capacity lease fails *open*: once the failure budget is spent,
    acquire returns True and the record proceeds under the node-local gate
    alone. It holds no Redis lease at that point, and must not be recorded as
    holding one — the renewer would get 0 back for it the moment Redis
    recovered and mark the owner lost, aborting a record that was processing
    perfectly well under its real leases. Because every in-flight record fails
    open together, that would abort the whole batch at once, at exactly the
    moment Redis had just come back."""

    def _host(self, side_effect=None, return_value=None) -> None:
        manager = AsyncMock()
        manager.try_acquire = AsyncMock(side_effect=side_effect, return_value=return_value)
        return _make_host(
            concurrency_manager=manager, main_loop=asyncio.get_running_loop()
        )

    def _leases(self) -> None:
        renewer = LeaseRenewer(
            MagicMock(), AsyncMock(), lease_seconds=30, interval_seconds=1
        )
        return DistributedLeaseSet(renewer=renewer), renewer

    @pytest.mark.parametrize("pool", ["indexing", "indexing:light", "parsing", "parsing:light"])
    @pytest.mark.asyncio
    async def test_a_failed_open_capacity_lease_is_not_recorded(self, pool) -> None:
        host = self._host(side_effect=ConnectionError("redis down"))
        leases, renewer = self._leases()

        with _lease_env(budget=3):
            admitted = await acquire_distributed_slot(
                host, pool, "w1", 4, leases=leases
            )

        assert admitted is True, "capacity leases fail open so the node keeps working"
        assert leases.snapshot() == []
        assert renewer._handles.get("w1") is None

    @pytest.mark.parametrize("pool", ["indexing", "parsing:light"])
    @pytest.mark.asyncio
    async def test_a_record_survives_redis_recovering_after_a_failed_open_lease(
        self, pool
    ) -> None:
        """The regression: fail open on a capacity pool, then let Redis come
        back and renew. The owner must not be marked lost."""
        host = self._host(side_effect=ConnectionError("redis down"))
        leases, renewer = self._leases()
        with _lease_env(budget=3):
            await acquire_distributed_slot(host, pool, "w1", 4, leases=leases)

        # Redis is back: the real per-record lease is granted and recorded.
        host.concurrency_manager.try_acquire = AsyncMock(return_value=True)
        with _lease_env(budget=3):
            await acquire_distributed_slot(host, "record:r1", "w1", 1, leases=leases)
        handle = renewer.register("w1")

        renewer._manager.renew_many = AsyncMock(
            return_value={("record:r1", "w1"): True}
        )
        await renewer._renew_once()

        assert renewer._manager.renew_many.await_args.args[0] == [("record:r1", "w1")]
        assert not handle.lost.is_set(), (
            "a lease Redis never granted was renewed and lost the record"
        )

    @pytest.mark.asyncio
    async def test_a_granted_lease_is_recorded(self) -> None:
        host = self._host(return_value=True)
        leases, renewer = self._leases()

        with _lease_env():
            assert await acquire_distributed_slot(
                host, "indexing", "w1", 4, leases=leases
            ) is True

        assert leases.snapshot() == [("indexing", "w1")]
        assert renewer._handles["w1"].pools == {"indexing"}

    @pytest.mark.asyncio
    async def test_a_denied_exclusivity_lease_is_not_recorded(self) -> None:
        """record:<id> fails closed, so a denial is a denial — nothing to
        record, and the caller gives the permit back."""
        host = self._host(side_effect=ConnectionError("redis down"))
        leases, _ = self._leases()

        with _lease_env(budget=3):
            admitted = await acquire_distributed_slot(
                host, "record:r1", "w1", 1, leases=leases
            )

        assert admitted is False
        assert leases.snapshot() == []


class TestEffectiveIndexTier:
    """When MAX_CONCURRENT_INDEXING is too small to split — a total of 1
    cannot be two tiers each floored at 1 — resolve_ceilings collapses light
    to zero and everything routes to heavy. The gate, the lease limit and the
    lease pool name all have to agree, or the cap is not actually enforced:
    AdmissionGate admits into an empty pool regardless of its limit, and the
    distributed lease rejects a limit below 1 outright."""

    def _host(self, index_light: int) -> None:
        return _make_host(
            governor=_one_worker_governor(
                index=1 + index_light, index_heavy=1, index_light=index_light
            )
        )

    def test_light_collapses_to_heavy_when_it_has_no_budget(self) -> None:
        host = self._host(index_light=0)
        assert effective_index_tier(host, ParseTier.LIGHT) is ParseTier.HEAVY
        assert effective_index_tier(host, ParseTier.HEAVY) is ParseTier.HEAVY
        assert effective_index_tier(host, None) is ParseTier.HEAVY

    def test_light_is_left_alone_when_it_has_a_budget(self) -> None:
        host = self._host(index_light=6)
        assert effective_index_tier(host, ParseTier.LIGHT) is ParseTier.LIGHT
        assert effective_index_tier(host, ParseTier.HEAVY) is ParseTier.HEAVY

    def test_unknown_tier_resolves_to_heavy(self) -> None:
        """classify() resolves anything it does not recognise to HEAVY, and
        this has to agree — an unclassifiable record draws on the smaller
        budget, never the one sized for fast records."""
        assert effective_index_tier(self._host(6), None) is ParseTier.HEAVY

    def test_without_a_governor_the_tier_is_unchanged(self) -> None:
        host = _make_host(governor=None)
        assert effective_index_tier(host, ParseTier.LIGHT) is ParseTier.LIGHT

    def test_it_is_idempotent(self) -> None:
        """Consumers resolve once at the top of a message and pass the result
        down, so re-resolving must not shift the answer again."""
        host = self._host(index_light=0)
        once = effective_index_tier(host, ParseTier.LIGHT)
        assert effective_index_tier(host, once) is once

    def test_a_collapsed_light_tier_never_asks_for_a_zero_lease_limit(self) -> None:
        """try_acquire rejects a limit below 1, and acquire_distributed_slot
        cannot tell that ValueError from a Redis failure — it would back off
        through the failure budget on every single light record."""
        host = self._host(index_light=0)
        assert index_ceiling(host, ParseTier.LIGHT) >= 1


class TestIndexGatesSaturated:
    """Backpressure used to count only tasks *queued* for admission, and a
    task stopped counting the moment it was admitted. With both index pools
    full and nothing queued behind them — the steady state while a batch of
    slow records is in flight — the waiter count reads zero while the node
    cannot start a single further record, and the consumer keeps claiming
    messages that then sit in its PEL or hold a Kafka partition."""

    def _host(self, heavy: tuple[int, int], light: tuple[int, int]) -> None:
        """(in_use, limit) per pool, as plain stand-ins for the real gates."""
        gates = {
            Pool.INDEX_HEAVY: SimpleNamespace(in_use=heavy[0], limit=heavy[1]),
            Pool.INDEX_LIGHT: SimpleNamespace(in_use=light[0], limit=light[1]),
        }
        return _make_host(governor=SimpleNamespace(gate=lambda p: gates[p]))

    def test_both_pools_full_is_saturated(self) -> None:
        assert index_gates_saturated(self._host(heavy=(4, 4), light=(6, 6))) is True

    def test_room_in_either_pool_is_not_saturated(self) -> None:
        """The check is ``all``, not ``any``, on purpose: a full heavy pool
        must not stop the node reading records the light pool can still
        start — that is the head-of-line blocking the tier split removes."""
        assert index_gates_saturated(self._host(heavy=(4, 4), light=(0, 6))) is False
        assert index_gates_saturated(self._host(heavy=(0, 4), light=(6, 6))) is False

    def test_idle_is_not_saturated(self) -> None:
        assert index_gates_saturated(self._host(heavy=(0, 4), light=(0, 6))) is False

    def test_over_limit_counts_as_saturated(self) -> None:
        """AdmissionGate's deadlock guard admits an oversized request alone,
        so in_use can legitimately exceed limit."""
        assert index_gates_saturated(self._host(heavy=(5, 4), light=(6, 6))) is True

    def test_without_a_governor_it_reports_false(self) -> None:
        """One static semaphore, no per-pool occupancy to read — the waiter
        count stays the only signal, exactly as before the governor."""
        assert index_gates_saturated(_make_host(governor=None)) is False


class TestAdmissionRelease:
    @pytest.mark.asyncio
    async def test_release_is_idempotent(self) -> None:
        """The handler drops this permit on INDEXING_COMPLETE, well before the
        wrapper's ``finally`` runs. A second release would hand back a permit
        the gate never issued, letting one more record in than the limit."""
        released = []
        admission = Admission(
            tier=ParseTier.HEAVY, _release=lambda: released.append(1)
        )

        assert release_admission(admission) is True
        assert release_admission(admission) is False
        assert released == [1]

    def test_releasing_nothing_is_a_no_op(self) -> None:
        assert release_admission(None) is False

    @pytest.mark.asyncio
    async def test_legacy_semaphore_path_releases_what_it_took(self) -> None:
        semaphore = asyncio.Semaphore(1)
        host = _make_host(governor=None)
        host.indexing_semaphore = semaphore

        admission = await acquire_index_slot(host, ParseTier.LIGHT)
        assert semaphore.locked()
        assert release_admission(admission) is True
        assert not semaphore.locked()


class TestGateWaiterToken:
    def test_init_increments(self) -> None:
        host = _make_host(gate_waiters=0)
        GateWaiterToken(host, ParseTier.LIGHT)
        assert host.gate_waiters.count() == 1
        assert host.gate_waiters.count(ParseTier.LIGHT) == 1
        assert host.gate_waiters.count(ParseTier.HEAVY) == 0

    def test_admit_decrements(self) -> None:
        host = _make_host(gate_waiters=0)
        token = GateWaiterToken(host, ParseTier.HEAVY)
        assert host.gate_waiters.count(ParseTier.HEAVY) == 1
        token.admit()
        assert host.gate_waiters.count() == 0

    def test_admit_idempotent(self) -> None:
        host = _make_host(gate_waiters=0)
        token = GateWaiterToken(host, ParseTier.HEAVY)
        token.admit()
        token.admit()
        assert host.gate_waiters.count() == 0

    def test_release_without_admit(self) -> None:
        host = _make_host(gate_waiters=0)
        token = GateWaiterToken(host, ParseTier.LIGHT)
        assert host.gate_waiters.count() == 1
        token.release()
        assert host.gate_waiters.count() == 0

    def test_release_after_admit_noop(self) -> None:
        host = _make_host(gate_waiters=0)
        token = GateWaiterToken(host, ParseTier.LIGHT)
        token.admit()
        assert host.gate_waiters.count() == 0
        token.release()
        assert host.gate_waiters.count() == 0

    def test_release_idempotent(self) -> None:
        host = _make_host(gate_waiters=0)
        token = GateWaiterToken(host, ParseTier.LIGHT)
        token.release()
        token.release()
        assert host.gate_waiters.count() == 0

    def test_token_remembers_its_tier(self) -> None:
        host = _make_host(gate_waiters=0)
        assert GateWaiterToken(host, ParseTier.LIGHT).tier is ParseTier.LIGHT

    def test_get_gate_waiter_count(self) -> None:
        host = _make_host(gate_waiters=5)
        assert get_gate_waiter_count(host) == 5
        assert get_gate_waiter_count(host, ParseTier.HEAVY) == 5
        assert get_gate_waiter_count(host, ParseTier.LIGHT) == 0


class TestGateWaiters:
    def test_counts_per_tier_and_in_total(self) -> None:
        waiters = GateWaiters()
        waiters.add(ParseTier.HEAVY)
        waiters.add(ParseTier.HEAVY)
        waiters.add(ParseTier.LIGHT)
        assert waiters.count(ParseTier.HEAVY) == 2
        assert waiters.count(ParseTier.LIGHT) == 1
        assert waiters.count() == 3
        assert waiters.snapshot() == {ParseTier.HEAVY: 2, ParseTier.LIGHT: 1}

    def test_remove_is_per_tier(self) -> None:
        waiters = GateWaiters()
        waiters.add(ParseTier.HEAVY)
        waiters.add(ParseTier.LIGHT)
        waiters.remove(ParseTier.HEAVY)
        assert waiters.snapshot() == {ParseTier.HEAVY: 0, ParseTier.LIGHT: 1}

    def test_reset_forgets_everything(self) -> None:
        waiters = _waiters(4)
        waiters.add(ParseTier.LIGHT)
        waiters.reset()
        assert waiters.count() == 0

    def test_snapshot_is_a_copy(self) -> None:
        waiters = _waiters(1)
        snapshot = waiters.snapshot()
        snapshot[ParseTier.HEAVY] = 99
        assert waiters.count(ParseTier.HEAVY) == 1

    def test_thread_safe_under_concurrent_tokens(self) -> None:
        waiters = GateWaiters()
        host = SimpleNamespace(gate_waiters=waiters)
        rounds = 2000

        def churn(tier: ParseTier) -> None:
            for i in range(rounds):
                token = GateWaiterToken(host, tier)
                if i % 2:
                    token.admit()
                else:
                    token.release()

        threads = [
            threading.Thread(target=churn, args=(tier,))
            for tier in (ParseTier.HEAVY, ParseTier.LIGHT, ParseTier.HEAVY)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert waiters.snapshot() == {ParseTier.HEAVY: 0, ParseTier.LIGHT: 0}


# ---------------------------------------------------------------------------
# pending_task_ceiling
# ---------------------------------------------------------------------------


class TestPendingTaskCeiling:
    def test_explicit_env_var(self) -> None:
        host = _make_host()
        with patch.dict("os.environ", {"MAX_PENDING_INDEXING_TASKS": "50"}):
            with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
                env.max_pending_indexing_tasks = 50
                assert pending_task_ceiling(host) == 50

    def test_governor_derived(self) -> None:
        limits = {Pool.INDEX_HEAVY: 2, Pool.INDEX_LIGHT: 3}
        gov = SimpleNamespace(
            ceilings=SimpleNamespace(index=5, index_heavy=2, index_light=3, heavy=3),
            limit=limits.__getitem__,
        )
        host = _make_host(governor=gov)
        with patch.dict("os.environ", {}, clear=True):
            result = pending_task_ceiling(host)
        # current index limits 5 * 2 read-ahead = 10, raised to the 64 floor.
        assert result == 64

    def test_governor_derived_follows_current_limits_not_ceilings(self) -> None:
        limits = {Pool.INDEX_HEAVY: 40, Pool.INDEX_LIGHT: 20}
        gov = SimpleNamespace(
            ceilings=SimpleNamespace(index=400, index_heavy=200, index_light=200, heavy=3),
            limit=limits.__getitem__,
        )
        host = _make_host(governor=gov)
        with patch.dict("os.environ", {}, clear=True):
            assert pending_task_ceiling(host) == 120

    def test_default_from_env(self) -> None:
        host = _make_host(governor=None)
        with patch.dict("os.environ", {}, clear=True):
            with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
                env.max_pending_indexing_tasks = 32
                assert pending_task_ceiling(host) == 32


# ---------------------------------------------------------------------------
# Admission / release_admission
# ---------------------------------------------------------------------------


class TestParsingAdmissionCost:
    def test_release_calls_callback(self) -> None:
        callback = MagicMock()
        admission = Admission(cost=3, _release=callback)
        release_admission(admission)
        callback.assert_called_once()

    def test_release_none_noop(self) -> None:
        release_admission(None)


# ---------------------------------------------------------------------------
# report_memory_incident_if_applicable
# ---------------------------------------------------------------------------


class TestReportMemoryIncident:
    def test_no_governor_noop(self) -> None:
        host = _make_host(governor=None)
        report_memory_incident_if_applicable(host, "msg-1", MemoryError())

    def test_non_memory_error_noop(self) -> None:
        gov = MagicMock()
        host = _make_host(governor=gov)
        report_memory_incident_if_applicable(host, "msg-1", RuntimeError("boom"))
        gov.report_memory_incident.assert_not_called()

    def test_memory_error_reported(self) -> None:
        gov = MagicMock()
        host = _make_host(governor=gov)
        report_memory_incident_if_applicable(host, "msg-1", MemoryError())
        gov.report_memory_incident.assert_called_once()
        assert "msg-1" in gov.report_memory_incident.call_args[0][0]


# ---------------------------------------------------------------------------
# dispatch_tier / dispatch_budget
# ---------------------------------------------------------------------------


def _governor(
    *, heavy_limit: int, light_limit: int, index_light_ceiling: int = 16
) -> SimpleNamespace:
    limits = {Pool.INDEX_HEAVY: heavy_limit, Pool.INDEX_LIGHT: light_limit}
    return SimpleNamespace(
        ceilings=SimpleNamespace(
            index=8 + index_light_ceiling,
            index_heavy=8,
            index_light=index_light_ceiling,
            heavy=4,
        ),
        limit=limits.__getitem__,
    )


def _message(**payload) -> StreamMessage:
    from app.services.messaging.config import StreamMessage

    return StreamMessage(eventType="newRecord", payload=payload)


class TestDispatchTier:
    def test_heavy_extension_is_heavy(self) -> None:
        host = _make_host()
        assert dispatch_tier(host, _message(extension="pdf")) is ParseTier.HEAVY

    def test_blocks_payload_is_light(self) -> None:
        host = _make_host()
        assert (
            dispatch_tier(host, _message(mimeType="application/blocks"))
            is ParseTier.LIGHT
        )

    def test_unknown_and_missing_resolve_to_heavy(self) -> None:
        host = _make_host()
        assert dispatch_tier(host, _message()) is ParseTier.HEAVY
        assert dispatch_tier(host, _message(extension=None, mimeType=None)) is ParseTier.HEAVY
        assert dispatch_tier(host, None) is ParseTier.HEAVY

    def test_collapsed_light_budget_routes_light_records_to_heavy(self) -> None:
        host = _make_host(governor=_governor(heavy_limit=1, light_limit=0, index_light_ceiling=0))
        assert dispatch_tier(host, _message(extension="txt")) is ParseTier.HEAVY

    def test_agrees_with_effective_index_tier(self) -> None:
        """The token, the dispatcher and the wrapper must all land on the
        same pool; this is the one function they share."""
        from app.services.resource_governor import classify

        host = _make_host(governor=_governor(heavy_limit=4, light_limit=8))
        for ext, mime in [("pdf", ""), ("txt", ""), ("", "application/blocks"), ("", "")]:
            assert dispatch_tier(host, _message(extension=ext, mimeType=mime)) is (
                effective_index_tier(host, classify(ext, mime))
            )


class TestDispatchBudget:
    def _host(self, *, heavy_waiters=0, light_waiters=0, **governor_kwargs) -> SimpleNamespace:
        host = _make_host(governor=_governor(**governor_kwargs) if governor_kwargs else None)
        for _ in range(heavy_waiters):
            host.gate_waiters.add(ParseTier.HEAVY)
        for _ in range(light_waiters):
            host.gate_waiters.add(ParseTier.LIGHT)
        return host

    def test_heavy_is_held_to_its_own_gate_depth_light_to_the_rest(self) -> None:
        host = self._host(heavy_limit=4, light_limit=8)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert budget.total_ceiling == pending_task_ceiling(host) == 64
        assert budget.tiers[ParseTier.HEAVY].ceiling == 4   # one queued task per permit
        assert budget.tiers[ParseTier.LIGHT].ceiling == 60  # the total less heavy's

    def test_heavy_ceiling_has_a_floor_when_the_pool_is_braked(self) -> None:
        host = self._host(heavy_limit=1, light_limit=8)
        with patch.dict("os.environ", {}, clear=True):
            assert dispatch_budget(host).tiers[ParseTier.HEAVY].ceiling == 2

    def test_heavy_ceiling_follows_the_current_limit(self) -> None:
        host = self._host(heavy_limit=20, light_limit=8)
        with patch.dict("os.environ", {}, clear=True):
            assert dispatch_budget(host).tiers[ParseTier.HEAVY].ceiling == 20

    def test_heavy_at_ceiling_still_allows_light(self) -> None:
        """The bug: heavy waiters used to fill the shared number and stop
        light dispatch with the light pool idle."""
        host = self._host(heavy_limit=4, light_limit=8, heavy_waiters=4)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert not budget.allows(ParseTier.HEAVY)
        assert budget.allows(ParseTier.LIGHT)
        assert not budget.blocked
        assert budget.remaining == 60

    def test_light_at_ceiling_still_allows_heavy(self) -> None:
        """The bug: light waiters parked behind slow source downloads used to
        fill the whole total and stop heavy dispatch with the heavy pool idle."""
        host = self._host(heavy_limit=4, light_limit=8, light_waiters=60)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert not budget.allows(ParseTier.LIGHT)
        assert budget.allows(ParseTier.HEAVY)
        assert not budget.blocked
        assert budget.remaining == 4

    def test_total_bounds_every_tier(self) -> None:
        host = self._host(heavy_limit=4, light_limit=8, heavy_waiters=4, light_waiters=60)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert budget.total_waiters == 64
        assert not budget.allows(ParseTier.LIGHT)
        assert not budget.allows(ParseTier.HEAVY)
        assert budget.blocked
        assert budget.remaining == 0

    def test_explicit_env_cap_is_the_total_and_bounds_the_tiers(self) -> None:
        host = self._host(heavy_limit=20, light_limit=8)
        with patch.dict("os.environ", {"MAX_PENDING_INDEXING_TASKS": "20"}):
            with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
                env.max_pending_indexing_tasks = 20
                budget = dispatch_budget(host)
        assert budget.total_ceiling == 20
        assert budget.tiers[ParseTier.HEAVY].ceiling == 20  # 40 derived, capped
        assert budget.tiers[ParseTier.LIGHT].ceiling == 20

    def test_collapsed_light_tier_is_absent_and_heavy_gets_the_total(self) -> None:
        host = self._host(heavy_limit=1, light_limit=0, index_light_ceiling=0)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert set(budget.tiers) == {ParseTier.HEAVY}
        assert budget.tiers[ParseTier.HEAVY].ceiling == budget.total_ceiling
        assert not budget.allows(ParseTier.LIGHT)

    def test_without_a_governor_every_tier_is_the_total(self) -> None:
        host = self._host()
        with patch.dict("os.environ", {}, clear=True):
            with patch("app.services.messaging.consumer_concurrency.messaging_env") as env:
                env.max_pending_indexing_tasks = 28
                budget = dispatch_budget(host)
        assert budget.total_ceiling == 28
        assert {b.ceiling for b in budget.tiers.values()} == {28}

    def test_untiered_budget_collapses_to_the_total(self) -> None:
        host = self._host(heavy_limit=4, light_limit=8, heavy_waiters=8)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host, tiered=False)
        assert budget.tiers[ParseTier.HEAVY].ceiling == 64
        assert budget.allows(ParseTier.HEAVY)

    def test_describe_and_as_dict_name_every_tier(self) -> None:
        host = self._host(heavy_limit=4, light_limit=8, heavy_waiters=3, light_waiters=2)
        with patch.dict("os.environ", {}, clear=True):
            budget = dispatch_budget(host)
        assert budget.describe() == "heavy 3/4, light 2/60, total 5/64"
        payload = budget.as_dict()
        assert payload["total"] == {"waiters": 5, "ceiling": 64}
        assert payload["tiers"]["heavy"] == {"waiters": 3, "ceiling": 4, "allows": True}
        assert payload["blocked"] is False


class TestSlotPoolLimitOnPostgres:
    def test_postgres_record_consumer_gets_its_own_indexing_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The PostgreSQL consumer has no governor; a planner asking for its slot limit gets the
        # MAX_CONCURRENT_INDEXING it runs at, not an AttributeError on every claim.
        from logging import getLogger

        from app.services.messaging.config import RedisStreamsConfig
        from app.services.messaging.postgres.consumer import PgMessagingConsumer

        monkeypatch.setenv("MAX_CONCURRENT_INDEXING", "5")
        consumer = PgMessagingConsumer(getLogger(__name__), RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True)

        assert concurrency_module.slot_pool_limit(consumer, "index") == 5
        assert concurrency_module.slot_pool_limit(consumer, Pool.INDEX_HEAVY.value) == consumer._concurrency()


def test_a_lost_lease_hands_the_record_back_without_an_attempt() -> None:
    """A renewal that missed its window (a stalled process) is not the record's failure."""
    from types import SimpleNamespace

    from app.services.messaging import consumer_concurrency as cc

    err = cc.lease_guard_error(SimpleNamespace(reason="Lost distributed record:r1 concurrency lease"))
    assert isinstance(err, cc.RequeueWithoutAttempt)
    assert isinstance(err, RuntimeError)
    assert err.counts_toward_backstop and not err.pauses_consumer
    assert str(err) == "Lost distributed record:r1 concurrency lease"
    assert str(cc.lease_guard_error(None)) == "Distributed concurrency lease guard stopped"
