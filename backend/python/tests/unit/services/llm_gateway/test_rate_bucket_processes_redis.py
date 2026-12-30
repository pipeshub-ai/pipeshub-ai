"""Four OS processes share one bucket on a real Redis: the shared state, not process memory, holds the rate."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

from tests.support.spend_world import require_spend_redis

PYTHON_ROOT = Path(__file__).resolve().parents[4]


async def _run(url: str, namespace: str, pk: str, members: list[str], seconds: float, start: float) -> list[float]:
    env = {**os.environ, "PYTHONPATH": str(PYTHON_ROOT)}
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tests.support.rate_bucket_worker", url, namespace, pk, m, str(seconds), str(start),
            stdout=asyncio.subprocess.PIPE, cwd=str(PYTHON_ROOT), env=env,
        )
        for m in members
    ]
    sends: list[float] = []
    for p in procs:
        out, _ = await p.communicate()
        assert p.returncode == 0
        sends += json.loads(out.decode().strip().splitlines()[-1])
    return sorted(sends)


def _worst_window(sends: list[float], width_s: float) -> int:
    """The most sends inside any window of ``width_s`` seconds."""
    worst, lo = 0, 0
    for hi, t in enumerate(sends):
        while t - sends[lo] > width_s:
            lo += 1
        worst = max(worst, hi - lo + 1)
    return worst


@pytest.mark.timeout(120)
async def test_four_processes_share_one_bucket() -> None:
    """4 processes x 2 workers at 600 RPM (8.5/s) for 20 s: sends in the run <= r x (W + B), at least 80% of r x W (the runner is shared
    with other tests, so process start-up eats part of the window), and no 10 s window holds more than r x (10 + B)."""
    url = require_spend_redis()
    seconds, rate = 20.0, 600 * 0.85 / 60
    start = time.time() + 6
    sends = await _run(url, f"t{uuid.uuid4().hex[:8]}", "p4", [f"proc{i}" for i in range(4)], seconds, start)
    inside = [t for t in sends if t <= start + seconds]
    assert len(inside) <= rate * (seconds + 1.0) + 2, len(inside)
    assert len(inside) >= 0.80 * rate * seconds, len(inside)
    assert _worst_window(inside, 10.0) <= rate * (10.0 + 1.0), _worst_window(inside, 10.0)


@pytest.mark.timeout(120)
async def test_negative_unshared_buckets_exceed_the_limit() -> None:
    """control: the same four processes on four separate buckets send about four times the limit (the check can fail)."""
    url = require_spend_redis()
    seconds, rate = 20.0, 600 * 0.85 / 60
    start = time.time() + 3
    runs = await asyncio.gather(*(_run(url, f"t{uuid.uuid4().hex[:8]}", f"sep{i}", [f"proc{i}"], seconds, start) for i in range(4)))
    assert sum(len([t for t in r if t <= start + seconds]) for r in runs) > rate * (seconds + 1.0) + 2


pytestmark = pytest.mark.asyncio
