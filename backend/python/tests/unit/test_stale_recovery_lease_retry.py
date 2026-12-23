"""The stale-record recovery loop runs although another holder of the recovery lease works on the same interval.

The loop used to sleep a whole interval after finding the lease held. A holder that starts a pass every interval was then met at the
same point of each of its passes, so stuck and stranded records were not repaired for as long as the two stayed in step.
"""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import indexing_main

INTERVAL = 60.0
HOUR = 3600.0


class Clock:
    """Time that only the recovery loop's own sleeps move."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []


class Leases:
    """The recovery lease, held by someone else whenever ``held(now)`` says so."""

    def __init__(self, clock: Clock, held) -> None:
        self.clock, self.held, self.granted = clock, held, []

    async def try_acquire(self, pool: str, owner: str, limit: int, seconds: float) -> bool:
        if pool == "recovery":
            if self.held(self.clock.now):
                return False
            self.granted.append(self.clock.now)
        return True

    async def renew(self, pool: str, owner: str, seconds: float) -> bool:
        return True

    async def release(self, pool: str, owner: str) -> None:
        return None


async def _run(monkeypatch: pytest.MonkeyPatch, held, *, until: float = HOUR) -> tuple[Leases, Clock, MagicMock]:
    monkeypatch.setenv("STALE_INDEXING_RECOVERY_INTERVAL_SECONDS", str(INTERVAL))
    monkeypatch.setenv("STALE_INDEXING_RECOVERY_STARTUP_GRACE_SECONDS", "0")
    monkeypatch.setattr(indexing_main, "run_membership_publisher", AsyncMock())
    clock = Clock()
    monkeypatch.setattr(indexing_main, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    leases = Leases(clock, held)
    consumer = MagicMock(spec=["concurrency_manager"])
    consumer.concurrency_manager = leases
    container = MagicMock()
    container.kafka_consumers = [("record", consumer, MagicMock(send_event=AsyncMock()))]
    logger = MagicMock(spec=logging.Logger)
    container.logger.return_value = logger
    graph = MagicMock()
    graph.get_all_orgs = AsyncMock(return_value=[])
    real_sleep, loop_task = asyncio.sleep, asyncio.current_task()

    async def sleep(seconds: float, *args: object) -> None:
        if asyncio.current_task() is not loop_task or seconds < 1.0:
            await real_sleep(seconds)  # the lease renewal and the pass's own yields
            return
        clock.sleeps.append(seconds)
        clock.now += seconds
        if clock.now >= until:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await indexing_main.run_stale_recovery_loop(container, graph)
    return leases, clock, logger


def _waits_said(logger: MagicMock) -> list[object]:
    return [c for c in logger.warning.call_args_list if "waited" in str(c.args[0])]


async def test_a_holder_on_the_same_interval_does_not_keep_recovery_out(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, _, logger = await _run(monkeypatch, lambda now: now % INTERVAL < 3)

    assert leases.granted[0] == indexing_main.RECOVERY_LEASE_RETRY_SECONDS
    assert len(leases.granted) >= HOUR / INTERVAL - 1
    assert _waits_said(logger) == []


async def test_a_free_lease_keeps_the_interval_between_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, clock, _ = await _run(monkeypatch, lambda now: False)

    assert set(clock.sleeps) == {INTERVAL} and len(leases.granted) == HOUR / INTERVAL


async def test_a_lease_never_given_up_is_said_once(monkeypatch: pytest.MonkeyPatch) -> None:
    leases, _, logger = await _run(monkeypatch, lambda now: True)

    [said] = _waits_said(logger)
    assert leases.granted == [] and said.args[1] == indexing_main.RECOVERY_LEASE_WAIT_NOTICE_SECONDS
