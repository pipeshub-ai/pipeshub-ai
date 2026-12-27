"""Retention keeps a stream at a bounded length while it is acked faster than one XTRIM call can remove.

Four streams acked at 5,000/s and 3 x 3,000/s on real Redis, the retention loop at a 5 s interval (so each stream gains more
per interval than one capped call removes), for 60 s. The gate (see tests/support/retention_load.py): after the first pass
every sample stays within rate x interval x 1.5 + 2,000, the last windows are no higher than the first, and no XTRIM held
Redis for 50 ms. The same run with the retention loop switched off must break the gate (it shows the gate can fail); and the
gate must hold with a task blocking the event loop 20 ms a turn over the production stream count (22 streams, 2 groups each).
"""
from __future__ import annotations

import asyncio
import os

import pytest
from redis.asyncio import Redis

from tests.support import it_backends
from tests.support.retention_load import Scenario, run, violations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(240)]

RATES = [5000, 3000, 3000, 3000]


async def _endpoint() -> tuple[str, int]:
    host = it_backends.endpoint("REDIS_IT_HOST")
    port = int(os.environ.get("REDIS_IT_PORT", "6389"))
    probe = Redis(host=host, port=port)
    try:
        await asyncio.wait_for(probe.ping(), timeout=10.0)
    except Exception as e:
        it_backends.unavailable("REDIS_IT_HOST", e)
    finally:
        await probe.aclose()
    return host, port


async def test_the_streams_stay_bounded_at_the_gate_rate() -> None:
    host, port = await _endpoint()
    scenario = Scenario(rates=RATES, seconds=60, interval=5.0)
    result = await run(host, port, scenario)
    assert violations(result, scenario) == []


async def test_the_same_load_breaks_the_gate_without_the_retention_loop() -> None:
    host, port = await _endpoint()
    scenario = Scenario(rates=RATES, seconds=30, interval=5.0, retention_enabled=False)
    assert violations(await run(host, port, scenario), scenario)


async def test_the_streams_stay_bounded_with_a_busy_event_loop_and_the_production_stream_count() -> None:
    host, port = await _endpoint()
    scenario = Scenario(rates=RATES, idle_streams=18, seconds=60, interval=5.0, busy_ms=20.0)
    assert violations(await run(host, port, scenario), scenario) == []
