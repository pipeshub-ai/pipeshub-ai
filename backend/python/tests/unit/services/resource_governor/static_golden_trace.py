"""Records the resource governor's limits over a scripted 30-minute run, so a later build can be held to them exactly.

The replay uses only what the governor offered before adaptive record concurrency existed (constructor, ``gate``, ``_sample_once``),
so it runs unchanged on that tree. ``fixtures/record_static_golden.json`` was produced by

    PYTHONPATH=<tree at the base commit>/backend/python:<this repo>/backend/python \
        python -m tests.unit.services.resource_governor.static_golden_trace <output.json> <base commit>

on a checkout of that base commit (``GOVERNOR_MEMORY_RESERVATION=off``: the reservation did not exist there). Inputs are fully determined by
``SCENARIOS``; ``inputs_digest`` pins them, so editing the script cannot silently change what the fixture means.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
import sys
from pathlib import Path

from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)
from app.services.resource_governor.models import Pool, ResourceSnapshot

FIXTURE = Path(__file__).parent / "fixtures" / "record_static_golden.json"
GIB = 2**30
SAMPLES = 120  # thirty minutes at a fifteen second sample
STEP_SECONDS = 15.0
POOLS = (Pool.HEAVY_PARSE, Pool.LIGHT_PARSE, Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)
# (name, MAX_CONCURRENT_PARSING, MAX_CONCURRENT_INDEXING, worker processes, memory limit GiB, cpu quota, seed)
SCENARIOS = (
    ("defaults", None, None, 1, 8.0, 8.0, 11),
    ("explicit-knob", 8, 24, 1, 4.0, 8.0, 12),
    ("knob-one", None, 1, 1, 4.0, 4.0, 13),
    ("knob-three-two-workers", None, 3, 2, 8.0, 8.0, 14),
    ("two-cpus", None, None, 1, 64.0, 2.0, 20),  # 6 x cpus is under the lowest total: the lower clamp binds
    ("twenty-four-cpus", None, None, 1, 256.0, 24.0, 20),  # 6 x cpus is over the highest total: the upper clamp binds
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Probe:
    def __init__(self) -> None:
        self.snapshot_now: ResourceSnapshot | None = None

    def snapshot(self) -> ResourceSnapshot:
        assert self.snapshot_now is not None
        return self.snapshot_now


def _snap(working_set_gb: float, limit_gb: float, cpu_quota: float, cpu_util: float) -> ResourceSnapshot:
    return ResourceSnapshot(
        cpu_quota=cpu_quota, cpu_utilisation=cpu_util, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
        mem_limit_bytes=int(limit_gb * GIB), mem_working_set_bytes=int(working_set_gb * GIB), source="golden",
    )


def script(seed: int, limit_gb: float) -> list[dict]:
    """The inputs of every sample: working set, cpu, how full each pool's demand is, and what downstream reported."""
    rng = random.Random(seed)
    steps: list[dict] = []
    level = 0.15 * limit_gb
    for i in range(SAMPLES):
        phase = i // 20  # six phases: calm, ramp, pulse, calm, ramp, pulse
        if phase % 3 == 1:
            level += rng.uniform(0.0, 0.05) * limit_gb
        elif phase % 3 == 2:
            level = rng.choice((0.2, 0.45, 0.78, 0.84)) * limit_gb
        else:
            level = max(0.1 * limit_gb, level * rng.uniform(0.9, 1.0))
        report = None
        if rng.random() < 0.12:
            report = (rng.choice(("throttle", "timeout", "pool", "unavailable")), rng.choice(("embedding", "neo4j", "redis", "qdrant")))
        steps.append({
            "ws": round(min(level, 0.97 * limit_gb), 4),
            "cpu": round(rng.uniform(0.05, 0.95), 3),
            "fill": {p.value: rng.choice((0, 0, 1, 3, 3, 9)) for p in POOLS},
            "report": report,
        })
    return steps


def inputs_digest() -> str:
    blob = json.dumps(
        [(s[:3], s[3:6], [script(s[6], s[4])]) for s in SCENARIOS] + [SAMPLES, STEP_SECONDS], sort_keys=True,
    ).encode()
    return hashlib.sha256(blob).hexdigest()


async def _hold(gate) -> None:
    async with gate.slot(timeout=5.0):
        await asyncio.sleep(3600)  # always cancelled well before this fires


async def replay(name: str, env_parse, env_index, workers: int, limit_gb: float, cpu_quota: float, seed: int, make_governor=None) -> list[list[int]]:
    """The four pool limits after every sample of one scenario."""
    feedback = DownstreamFeedback()
    set_default_downstream_feedback(feedback)
    clock, probe = _Clock(), _Probe()
    steps = script(seed, limit_gb)
    probe.snapshot_now = _snap(steps[0]["ws"], limit_gb, cpu_quota, steps[0]["cpu"])
    build = make_governor or ResourceGovernor
    governor = build(
        logger=logging.getLogger(f"golden.{name}"), env_parse=env_parse, env_index=env_index, worker_count=workers, probe=probe,
        sample_interval=STEP_SECONDS, jitter=0.0, clock=clock,
    )
    gates = {p: governor.gate(p) for p in POOLS}
    trace: list[list[int]] = []
    try:
        for step in steps:
            probe.snapshot_now = _snap(step["ws"], limit_gb, cpu_quota, step["cpu"])
            clock.now += STEP_SECONDS
            holders = [
                asyncio.create_task(_hold(gates[p])) for p in POOLS for _ in range(gates[p].limit + 2 if step["fill"][p.value] >= 9 else min(gates[p].limit + 2, step["fill"][p.value]))  # 9 = a backlog: the pool is full and acquires wait
            ]
            await asyncio.sleep(0)
            if step["report"] is not None:
                kind, service = step["report"]
                {"throttle": feedback.report_throttle, "timeout": feedback.report_timeout,
                 "pool": feedback.report_pool_exhausted, "unavailable": feedback.report_unavailable}[kind](service)
            await governor._sample_once()
            trace.append([gates[p].limit for p in POOLS])
            for h in holders:
                h.cancel()
            for h in holders:
                with contextlib.suppress(asyncio.CancelledError):
                    await h
    finally:
        set_default_downstream_feedback(None)
        governor.close()
    return trace


def record(base_commit: str) -> dict:
    os.environ["GOVERNOR_MEMORY_RESERVATION"] = "off"
    out = {"base_commit": base_commit, "samples": SAMPLES, "pools": [p.value for p in POOLS], "inputs_digest": inputs_digest(), "scenarios": {}}
    for s in SCENARIOS:
        out["scenarios"][s[0]] = asyncio.run(replay(*s))
    return out


if __name__ == "__main__":
    destination, commit = Path(sys.argv[1]), sys.argv[2]
    destination.write_text(json.dumps(record(commit), indent=1) + "\n")
