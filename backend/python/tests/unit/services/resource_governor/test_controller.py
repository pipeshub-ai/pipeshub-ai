from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import httpx
import pytest

from app.services.docling.client import DoclingClient, DoclingUnavailableError
from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    get_default_downstream_feedback,
    set_default_downstream_feedback,
)
from app.services.resource_governor.models import Pool, ResourceSnapshot
from app.services.resource_governor.policy import (
    HEAVY_START_INTERVAL_SECONDS,
    MEM_HARD,
    MEM_SOFT,
    YIELD_GROW_CONFIRM_SAMPLES,
    floor_for,
    pressure_floor,
    start_rate_limiter_params,
)
from app.services.resource_governor.yield_signal import YieldState
from tests.support.service_tokens import SecretsConfig


class ScriptedProbe:
    """Replays a fixed sequence of snapshots, one per call, holding the
    last one once exhausted."""

    def __init__(self, snapshots: list[ResourceSnapshot]) -> None:
        self._snapshots = snapshots
        self._index = 0

    def snapshot(self) -> ResourceSnapshot:
        snap = self._snapshots[min(self._index, len(self._snapshots) - 1)]
        self._index += 1
        return snap


def _snap(
    mem_pressure_working_set_gb: float,
    mem_limit_gb: float = 4.0,
    cpu_utilisation: float = 0.1,
    cpu_quota: float = 8.0,
) -> ResourceSnapshot:
    return ResourceSnapshot(
        cpu_quota=cpu_quota,
        cpu_utilisation=cpu_utilisation,
        cpu_throttled_ratio=0.0,
        cpu_pressure=0.0,
        mem_limit_bytes=int(mem_limit_gb * 1024 ** 3),
        mem_working_set_bytes=int(mem_pressure_working_set_gb * 1024 ** 3),
        source="scripted",
    )


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def _hold_gate(gate) -> None:
    async with gate.slot(timeout=5.0):
        await asyncio.sleep(3600)  # always cancelled well before this fires


class TestExplicitIndexCapReporting:
    """An operator-set MAX_CONCURRENT_INDEXING that the per-tier split cannot
    express exactly must say so, not deviate in silence."""

    def _governor(self, caplog: pytest.LogCaptureFixture, env_index: int) -> ResourceGovernor:
        with caplog.at_level(logging.WARNING, logger="test.index_cap"):
            return ResourceGovernor(
                logger=logging.getLogger("test.index_cap"),
                probe=ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5)]),
                sample_interval=1.0,
                clock=ManualClock(),
                env_index=env_index,
            )

    def test_a_total_of_one_is_honoured_exactly_by_collapsing_the_split(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The cap is a hard aggregate: one record in flight means one, not
        one per tier. Two tiers each floored at 1 cannot express that, so the
        light tier collapses to zero and everything routes to heavy."""
        governor = self._governor(caplog, 1)

        assert governor.ceilings.index == 1
        assert governor.ceilings.index_heavy == 1
        assert governor.ceilings.index_light == 0
        assert "leaves no room to split the in-flight budget by tier" in caplog.text

    def test_a_total_the_split_can_express_keeps_both_tiers_and_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        governor = self._governor(caplog, 2)

        assert governor.ceilings.index == 2
        assert governor.ceilings.index_light > 0
        assert "MAX_CONCURRENT_INDEXING" not in caplog.text


@pytest.mark.asyncio
class TestWorkerMemoryShare:
    async def test_each_worker_samples_against_its_share_of_free_memory(self) -> None:
        """7 GiB free holds four heavy parses. A lone process may keep its
        warm-start two; each of eight workers gets an eighth of it, which is
        less than one parse, and drops to the floor of one."""
        def governor(workers: int) -> ResourceGovernor:
            return ResourceGovernor(
                logger=logging.getLogger("test.worker_share"),
                probe=ScriptedProbe([
                    _snap(mem_pressure_working_set_gb=13.0, mem_limit_gb=20.0, cpu_quota=32.0)
                ]),
                sample_interval=1.0,
                clock=ManualClock(),
                worker_count=workers,
            )

        alone, one_of_eight = governor(1), governor(8)
        assert alone.limit(Pool.HEAVY_PARSE) == one_of_eight.limit(Pool.HEAVY_PARSE) == 2
        await alone._sample_once()
        await one_of_eight._sample_once()
        assert alone.limit(Pool.HEAVY_PARSE) == 2
        assert one_of_eight.limit(Pool.HEAVY_PARSE) == 1


@pytest.mark.asyncio
class TestResourceGovernorController:
    async def test_shrink_then_ramp_with_hysteresis(self) -> None:
        """Drives ``_sample_once`` directly (rather than the background
        ``run()`` loop) so the test controls exactly when each sample
        happens, with no real-time sleeping or scheduling races."""
        clock = ManualClock()
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            probe=probe,
            sample_interval=1.0,
            clock=clock,
        )
        # LIGHT_PARSE has no start-rate limiter (plan section 4, "Light
        # parses are never rate-limited"), which keeps this test's demand
        # accounting simple: every holder that fits under the limit is
        # admitted immediately, and the rest count as blocked_acquires.
        # env_parse/env_index are left as None (derived) so the ceiling
        # comes from the CPU quota, leaving room above the warm-start floor
        # for the ramp to demonstrate.
        gate = governor.gate(Pool.LIGHT_PARSE)
        light_floor = floor_for(Pool.LIGHT_PARSE, governor.ceilings.light)
        assert gate.limit == light_floor
        assert light_floor < governor.ceilings.light

        # Hard pressure -> halve (already at floor, stays clamped at floor).
        probe._snapshots = [_snap(mem_pressure_working_set_gb=3.6)]  # 0.9 of 4GiB
        clock.now += 1.0
        await governor._sample_once()
        assert gate.limit == light_floor

        # Healthy again, with proven demand each interval -> ramps up by
        # exactly one permit per sample once past the confirm window. Clear
        # the incident cooldown from the hard-pressure sample above first
        # (growth is deliberately frozen for INCIDENT_COOLDOWN_SECONDS).
        probe._snapshots = [_snap(mem_pressure_working_set_gb=0.5)]
        clock.now += 61.0
        for _ in range(6):
            holders = [
                asyncio.create_task(_hold_gate(gate))
                for _ in range(governor.ceilings.light + 4)
            ]
            await asyncio.sleep(0)  # let holders that fit actually acquire
            clock.now += 1.0
            await governor._sample_once()
            for holder in holders:
                holder.cancel()
            for holder in holders:
                with contextlib.suppress(asyncio.CancelledError):
                    await holder

        assert gate.limit > light_floor

    async def test_report_memory_incident_halves_immediately_without_waiting_for_sample(self) -> None:
        clock = ManualClock()
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            env_parse=8,
            env_index=24,
            probe=probe,
            sample_interval=100.0,  # long enough that the sample loop can't be what caused the halving
            jitter=0.0,
            clock=clock,
        )
        heavy_gate = governor.gate(Pool.HEAVY_PARSE)

        # Grow heavy_parse's limit directly via the registry to simulate an
        # earlier ramp-up, so halving is observable.
        governor._registry.set(Pool.HEAVY_PARSE, 8)
        before_heavy = heavy_gate.limit

        governor.report_memory_incident("synthetic OOM-adjacent event")

        assert heavy_gate.limit == max(
            floor_for(Pool.HEAVY_PARSE, governor.ceilings.heavy), before_heavy // 2
        )

    async def test_start_rate_limiters_scale_with_a_high_ceiling(self) -> None:
        """Regression guard: a large resolved ceiling must raise how fast
        HEAVY_PARSE admits new work, not leave it throttled at the fixed
        ~0.5/s default forever (the root cause of "5-10 docs at a time
        regardless of MAX_CONCURRENT_*"). Driven by a CPU-rich host rather
        than by MAX_CONCURRENT_PARSING, which can only cap the CPU-derived
        ceiling, never raise it."""
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5, cpu_quota=64.0)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            probe=probe,
        )
        heavy_gate = governor.gate(Pool.HEAVY_PARSE)

        expected_heavy_interval, expected_heavy_capacity = start_rate_limiter_params(
            governor.ceilings.heavy
        )

        assert heavy_gate._rate_limiter._interval == expected_heavy_interval
        assert heavy_gate._rate_limiter._capacity == expected_heavy_capacity
        # Sustained rate must be well above the old fixed default now.
        assert 1.0 / heavy_gate._rate_limiter._interval > 1.0 / HEAVY_START_INTERVAL_SECONDS

    async def test_start_rate_limiters_keep_conservative_default_for_small_derived_ceiling(self) -> None:
        """Small/derived ceilings (no explicit env) must not regress — the
        burst smoother stays at its original conservative rate."""
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5, cpu_utilisation=0.1)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            probe=probe,
        )
        heavy_gate = governor.gate(Pool.HEAVY_PARSE)
        assert heavy_gate._rate_limiter._interval == HEAVY_START_INTERVAL_SECONDS

    async def test_rate_limited_acquires_are_tracked_and_reset_by_drain_demand(self) -> None:
        """Denials purely from the start-rate limiter must be counted
        separately from ordinary capacity-blocked acquires, and reset each
        interval (like the other PoolDemand accumulators)."""
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=0.5)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            probe=probe,
        )
        gate = governor.gate(Pool.HEAVY_PARSE)
        # Exhaust the rate limiter's burst capacity, then force a denial
        # that has nothing to do with the concurrency limit (limit is high).
        governor._registry.set(Pool.HEAVY_PARSE, 100)
        while gate._rate_limiter.try_consume():
            pass
        assert gate._try_admit(1) is None

        demand = gate.drain_demand()
        assert demand.rate_limited_acquires >= 1

        # A second drain with no further denials reports zero.
        demand_again = gate.drain_demand()
        assert demand_again.rate_limited_acquires == 0

    async def test_stats_shape(self) -> None:
        probe = ScriptedProbe([_snap(mem_pressure_working_set_gb=1.0)])
        governor = ResourceGovernor(
            logger=logging.getLogger("test.governor"),
            env_parse=4,
            env_index=8,
            probe=probe,
        )
        stats = governor.stats()

        assert set(stats.keys()) == {
            "probe_source", "cpu_quota", "cpu_utilisation", "cpu_pressure",
            "cpu_throttled_ratio", "mem_pressure", "mem_limit_bytes",
            "mem_usable_bytes", "mem_working_set_raw_bytes", "mem_baseline_bytes",
            "worker_count", "ceilings", "fleet_ceilings", "limits", "in_use", "demand",
            "downstream_feedback", "lanes",
            "mem_pressure_raw",
            "record_memory", "download_ahead", "admission", "records",
        }
        assert set(stats["limits"].keys()) == {pool.value for pool in Pool}
        assert set(stats["ceilings"].keys()) == {
            "heavy_parse", "light_parse", "index", "index_heavy", "index_light",
        }
        # "index" stays in the payload as the total operators reason about
        # (and what MAX_CONCURRENT_INDEXING caps); the per-tier figures say
        # which budget a record can actually draw on.
        assert stats["ceilings"]["index"] == (
            stats["ceilings"]["index_heavy"] + stats["ceilings"]["index_light"]
        )
        assert set(stats["demand"][Pool.HEAVY_PARSE.value].keys()) == {
            "utilisation", "blocked_acquires", "completions", "rate_limited_acquires",
        }


class TestControllerConstants:
    def test_mem_soft_below_mem_hard(self) -> None:
        assert MEM_SOFT < MEM_HARD


class TestDownstreamFeedbackWiring:
    """The controller drains the downstream accumulator every sample, hands
    it to the policy, and reports it on the health payload."""

    def _governor(self, feedback: DownstreamFeedback, clock: ManualClock) -> ResourceGovernor:
        return ResourceGovernor(
            logger=logging.getLogger("test.downstream"),
            probe=ScriptedProbe([_snap(1.0)]),
            feedback=feedback,
            clock=clock,
        )

    @pytest.mark.asyncio
    async def test_a_sample_drains_the_window_and_shrinks_the_index_pools(self) -> None:
        feedback = DownstreamFeedback()
        clock = ManualClock()
        governor = self._governor(feedback, clock)
        before_heavy = governor.limit(Pool.INDEX_HEAVY)
        before_light = governor.limit(Pool.INDEX_LIGHT)
        heavy_floor = pressure_floor(Pool.INDEX_HEAVY, governor.ceilings.index_heavy)

        feedback.report_pool_exhausted("neo4j")
        feedback.report_timeout("ParsingService")
        clock.now = 100.0
        await governor._sample_once()

        assert governor.limit(Pool.INDEX_HEAVY) == max(heavy_floor, before_heavy // 2)
        assert governor.limit(Pool.INDEX_LIGHT) <= before_light
        assert governor.limit(Pool.HEAVY_PARSE) >= floor_for(Pool.HEAVY_PARSE, governor.ceilings.heavy)
        assert governor.stats()["downstream_feedback"] == {
            "throttles": {},
            "timeouts": {"ParsingService": 1},
            "pool_exhaustions": {"neo4j": 1},
            "unavailable": {},
        }
        assert feedback.drain().is_empty, "the sample must consume the window"

    @pytest.mark.asyncio
    async def test_a_clean_sample_reports_an_empty_window(self) -> None:
        feedback = DownstreamFeedback()
        governor = self._governor(feedback, ManualClock())
        await governor._sample_once()
        assert governor.stats()["downstream_feedback"] == {
            "throttles": {}, "timeouts": {}, "pool_exhaustions": {}, "unavailable": {},
        }

    @pytest.mark.asyncio
    async def test_a_docling_outage_shrinks_only_the_heavy_index_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The real client's exhausted retries reach the governor; only the pool whose records call Docling is braked."""
        monkeypatch.delenv("PARSE_ADMISSION", raising=False)  # classes mode would build the shared Docling engine

        class RefusingDocling(DoclingClient):
            def _make_client(self) -> httpx.AsyncClient:
                def refuse(request: httpx.Request) -> httpx.Response:
                    raise httpx.ConnectError("connection refused", request=request)

                return httpx.AsyncClient(transport=httpx.MockTransport(refuse))

        feedback = DownstreamFeedback()
        set_default_downstream_feedback(feedback)  # where BaseServiceClient reports
        try:
            governor = ResourceGovernor(
                logger=logging.getLogger("test.downstream"),
                probe=ScriptedProbe([_snap(8.0, mem_limit_gb=64.0, cpu_quota=16.0)]),
                feedback=feedback,
                clock=ManualClock(),
            )
            heavy, light = governor.limit(Pool.INDEX_HEAVY), governor.limit(Pool.INDEX_LIGHT)
            docling = RefusingDocling(service_url="http://docling.invalid:8081", retry_delay=0.0, config_service=SecretsConfig())
            with pytest.raises(DoclingUnavailableError):
                await docling.parse_pdf("report.pdf", b"%PDF-1.7")
            await governor._sample_once()
        finally:
            set_default_downstream_feedback(None)

        assert governor.stats()["downstream_feedback"]["unavailable"] == {"DoclingService": 1}
        assert governor.limit(Pool.INDEX_HEAVY) == max(pressure_floor(Pool.INDEX_HEAVY, governor.ceilings.index_heavy), heavy // 2)
        assert governor.limit(Pool.INDEX_LIGHT) == light
        assert light // 2 >= pressure_floor(Pool.INDEX_LIGHT, governor.ceilings.index_light)  # a halving would show

    def test_limit_reads_the_live_registry(self) -> None:
        governor = self._governor(DownstreamFeedback(), ManualClock())
        assert governor.limit(Pool.INDEX_HEAVY) == governor._registry.get(Pool.INDEX_HEAVY)
        governor._registry.set(Pool.INDEX_HEAVY, 3)
        assert governor.limit(Pool.INDEX_HEAVY) == 3

    def test_the_default_accumulator_is_used_when_none_is_given(self) -> None:
        set_default_downstream_feedback(None)
        try:
            governor = ResourceGovernor(
                logger=logging.getLogger("test.downstream"), probe=ScriptedProbe([_snap(1.0)]),
            )
            assert governor._feedback is get_default_downstream_feedback()
        finally:
            set_default_downstream_feedback(None)


@pytest.mark.asyncio
class TestLaneBudgetWiring:
    """PARSE_LANES=on: the governor owns the lane budget and feeds it (T52)."""

    @pytest.fixture(autouse=True)
    def _domain(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARSE_LANES", "on")
        monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr("app.services.resource_governor.controller.effective_cpu_count", lambda: 16)

    def _governor(self, working_set_gb: float = 1.0) -> ResourceGovernor:
        return ResourceGovernor(
            logger=logging.getLogger("test.lanes"),
            probe=ScriptedProbe([_snap(mem_pressure_working_set_gb=working_set_gb, mem_limit_gb=32, cpu_quota=16.0)]),
            env_parse=16,
        )

    async def test_off_builds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARSE_LANES", "off")
        governor = self._governor()
        assert governor.lanes is None
        assert governor.stats()["lanes"]["mode"] == "off"

    async def test_incident_writes_the_domain_ledger(self) -> None:
        first, second = self._governor(), self._governor()
        try:
            assert first.lanes is not None and second.lanes is not None
            lanes = first.lanes.plan.lanes
            assert lanes > 1 and second.lanes.cap() == lanes
            first.report_memory_incident("a parse worker died")
            deadline = time.monotonic() + 5  # the other process's view of the ledger is cached for a moment
            while second.lanes.cap() == lanes and time.monotonic() < deadline:
                time.sleep(0.05)
            assert second.lanes.cap() == max(1, lanes // 2)
        finally:
            first.close()
            second.close()

    async def test_sampler_applies_the_brake_step(self, monkeypatch: pytest.MonkeyPatch) -> None:
        governor = self._governor(working_set_gb=31.0)  # raw pressure far over the soft limit
        try:
            assert governor.lanes is not None
            calls: list[tuple[str, float | None]] = []
            real = governor.lanes.brake_step

            def spy(pressure: float | None = None) -> int | None:
                import threading

                calls.append((threading.current_thread().name, pressure))
                return real(pressure)

            monkeypatch.setattr(governor.lanes, "brake_step", spy)
            before = governor.lanes.cap()
            await governor._sample_once()
            assert calls and calls[0][1] is not None and calls[0][1] > MEM_SOFT
            assert calls[0][0] != "MainThread"  # off the event loop
            assert governor.lanes.cap() < before
        finally:
            governor.close()

    async def test_lanes_block_has_pool_gauges(self) -> None:
        governor = self._governor()
        try:
            block = governor.stats()["lanes"]
            assert block["mode"] == "on" and block["slots"] == "shared"
            assert {"limit", "cap", "resident_limit", "standby", "run_in_use_domain", "resident_domain",
                    "live_processes", "waiting", "wait_seconds_p95", "ledger", "pool", "explicit_private",
                    "interactive_pool", "unleased"} <= set(block)
            assert block["pool"] is None  # no pool has been built in this process
        finally:
            governor.close()

    async def test_close_closes_the_budget(self) -> None:
        governor = self._governor()
        budget = governor.lanes
        governor.close()
        assert governor.lanes is None
        with pytest.raises(Exception, match="closed"):
            budget.try_acquire()  # type: ignore[union-attr]


class FakeYieldSignal:
    def __init__(self, active: bool = True, *, fail: bool = False) -> None:
        self.state = YieldState(active=active, since=0.0 if active else None)
        self.fail = fail
        self.acks: list[tuple[int, bool]] = []
        self.closed = False

    def read_state(self) -> YieldState:
        if self.fail:
            raise OSError("unreadable")
        return self.state

    def ack(self, pid: int, now: float | None = None, *, at_floor: bool) -> bool:
        self.acks.append((pid, at_floor))
        return True

    def close(self) -> None:
        self.closed = True


class TestSandboxYield:
    """The code sandbox's yield signal read once per sample."""

    def _governor(self, signal: FakeYieldSignal, clock: ManualClock) -> ResourceGovernor:
        return ResourceGovernor(
            logger=logging.getLogger("test.yield"),
            probe=ScriptedProbe([_snap(mem_pressure_working_set_gb=4.0, mem_limit_gb=32.0, cpu_quota=8.0)]),
            feedback=DownstreamFeedback(),
            sample_interval=15.0,
            clock=clock,
            yield_signal=signal,  # type: ignore[arg-type]
        )

    async def test_an_active_signal_shrinks_and_acks_with_this_pid(self) -> None:
        import os

        clock = ManualClock()
        signal = FakeYieldSignal()
        governor = self._governor(signal, clock)
        before = {pool: governor.limit(pool) for pool in Pool}
        await governor._sample_once()
        assert governor.limit(Pool.INDEX_HEAVY) < before[Pool.INDEX_HEAVY]
        assert governor.limit(Pool.HEAVY_PARSE) == max(
            pressure_floor(Pool.HEAVY_PARSE, governor.ceiling(Pool.HEAVY_PARSE)), before[Pool.HEAVY_PARSE] - 1,
        )
        assert signal.acks == [(os.getpid(), False)]
        stats = governor.stats()["yield_to_sandboxes"]
        assert stats["active"] and stats["holdoff_samples"] == 4

    async def test_the_ack_says_at_floor_once_every_yielding_pool_is(self) -> None:
        clock = ManualClock()
        signal = FakeYieldSignal()
        governor = self._governor(signal, clock)
        for _ in range(30):
            clock.now += 15.0
            await governor._sample_once()
        for pool in (Pool.HEAVY_PARSE, Pool.INDEX_HEAVY, Pool.INDEX_LIGHT):
            assert governor.limit(pool) == pressure_floor(pool, governor.ceiling(pool))
        assert signal.acks[-1][1] is True

    async def test_an_unreadable_signal_is_off_and_logged_once(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = ManualClock()
        signal = FakeYieldSignal(fail=True)
        governor = self._governor(signal, clock)
        before = governor.limit(Pool.INDEX_HEAVY)
        with caplog.at_level(logging.WARNING, logger="test.yield"):
            await governor._sample_once()
            await governor._sample_once()
        assert governor.limit(Pool.INDEX_HEAVY) >= before
        assert signal.acks == []
        assert caplog.text.count("yield signal cannot be read") == 1

    async def test_an_inactive_signal_is_not_acked(self) -> None:
        signal = FakeYieldSignal(active=False)
        governor = self._governor(signal, ManualClock())
        await governor._sample_once()
        assert signal.acks == []
        assert governor.stats()["yield_to_sandboxes"]["active"] is False

    async def test_state_changes_are_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        signal = FakeYieldSignal()
        governor = self._governor(signal, ManualClock())
        with caplog.at_level(logging.INFO, logger="test.yield"):
            await governor._sample_once()
            signal.state = YieldState()
            await governor._sample_once()
        assert "slowing indexing" in caplog.text
        assert "growth resumes after 60 s" in caplog.text
        assert "heavy parse after" not in caplog.text
        assert "yield=on" in caplog.text

    async def test_a_yield_soon_after_release_logs_the_longer_heavy_parse_holdoff(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        clock = ManualClock()
        signal = FakeYieldSignal()
        governor = self._governor(signal, clock)

        async def sample(active: bool) -> None:
            signal.state = YieldState(active=active, since=0.0 if active else None)
            await governor._sample_once()
            clock.now += 15.0

        with caplog.at_level(logging.INFO, logger="test.yield"):
            await sample(True)
            for _ in range(YIELD_GROW_CONFIRM_SAMPLES + 1):
                await sample(False)
            await sample(True)
            await sample(False)
        assert "growth resumes after 60 s, heavy parse after 120 s" in caplog.text
        assert governor.stats()["yield_to_sandboxes"]["holdoff_samples"] == 2 * YIELD_GROW_CONFIRM_SAMPLES - 1

    def test_without_a_signal_stats_have_no_yield_block(self) -> None:
        governor = ResourceGovernor(
            logger=logging.getLogger("test.yield"),
            probe=ScriptedProbe([_snap(mem_pressure_working_set_gb=1.0)]),
            clock=ManualClock(),
        )
        assert "yield_to_sandboxes" not in governor.stats()

    def test_close_closes_the_signal(self) -> None:
        signal = FakeYieldSignal()
        governor = self._governor(signal, ManualClock())
        governor.close()
        assert signal.closed
