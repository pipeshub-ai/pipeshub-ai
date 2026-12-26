"""Golden: the governor's limits are the same whether or not the read-only signal readers are attached.

The same scripted host, clock and downstream reports are replayed twice. The second run also reads every new signal each sample
(non-draining feedback totals, pool waits, the window's headroom, the lease, lead and vector write meters) and feeds them. The limit of every
pool after every sample must match the first run exactly.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from app.services.llm_gateway.embed_window import EmbedWindow
from app.services.llm_gateway.rate_bucket import Cost, RateLimits
from app.services.resource_governor import signals
from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)
from app.services.resource_governor.models import Pool

from .test_controller import ManualClock, ScriptedProbe, _hold_gate, _snap

# gigabytes of working set per sample: calm, a ramp, hard pressure, recovery
MEMORY = [0.5] * 6 + [1.0, 1.5, 2.0] + [3.7] + [0.5] * 12
# (sample index -> reports): a throttle, a timeout burst, an exhausted pool
REPORTS = {8: ("throttle", "embedding"), 13: ("timeout", "neo4j"), 14: ("timeout", "neo4j"), 15: ("timeout", "neo4j"), 18: ("pool", "redis")}


async def _replay(readers: bool) -> list[tuple[int, ...]]:
    lead, writes, lease = signals.RecordLeadMeter(), signals.VectorWriteStats(), signals.LeaseWaitMeter()
    signals.set_default_lead_meter(lead)
    signals.set_default_vector_write_stats(writes)
    feedback = DownstreamFeedback()
    set_default_downstream_feedback(feedback)
    clock = ManualClock()
    probe = ScriptedProbe([_snap(MEMORY[0])])
    governor = ResourceGovernor(
        logger=logging.getLogger("test.golden"), env_parse=8, env_index=24, probe=probe, sample_interval=1.0, jitter=0.0, clock=clock,
    )
    pools = (Pool.HEAVY_PARSE, Pool.LIGHT_PARSE, Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)
    gates = {p: governor.gate(p) for p in pools}
    window_clock = ManualClock()
    window = EmbedWindow(clock=window_clock, limits=lambda: RateLimits(rpm=600, tpm=1_000_000))
    trace: list[tuple[int, ...]] = []
    try:
        for i, gb in enumerate(MEMORY):
            probe._snapshots = [_snap(gb)]
            clock.now += 16.0
            holders = [
                asyncio.create_task(_hold_gate(gates[p])) for p in pools for _ in range(gates[p].limit + 3)
            ]
            await asyncio.sleep(0)
            report = REPORTS.get(i)
            if report is not None:
                {"throttle": feedback.report_throttle, "timeout": feedback.report_timeout, "pool": feedback.report_pool_exhausted}[report[0]](report[1])
            if readers:
                feedback.snapshot()
                feedback.report_pool_wait("neo4j", 0.5)
                window.note_admitted(1.0, Cost(1, 1000), bucket_wait_s=0.5)
                window_clock.now += 1.0
                window.tick()
                window.snapshot()
                lead.observe(40.0)
                lead.snapshot()
                writes.note_flush(500, 3.0 + i, ok=i % 7 != 0)
                writes.snapshot()
                lease.immediate("indexing")
                lease.snapshot()
            await governor._sample_once()
            trace.append(tuple(gates[p].limit for p in pools))
            for holder in holders:
                holder.cancel()
            for holder in holders:
                with contextlib.suppress(asyncio.CancelledError):
                    await holder
    finally:
        set_default_downstream_feedback(None)
        signals.set_default_lead_meter(None)
        signals.set_default_vector_write_stats(None)
    return trace


async def test_limits_are_identical_with_the_readers_attached() -> None:
    plain = await _replay(readers=False)
    read = await _replay(readers=True)
    assert plain == read
    flat = {limit for row in plain for limit in row}
    assert len(flat) > 3, "the scenario must actually move the limits, or the comparison proves nothing"
    assert any(a != b for a, b in zip(plain, plain[1:])), "limits never changed"
