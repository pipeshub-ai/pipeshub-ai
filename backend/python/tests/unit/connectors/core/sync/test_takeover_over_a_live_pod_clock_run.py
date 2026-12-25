"""The takeover path. A holder took the licence for an always-owed connector and died before it settled
(its licence lapsed). A peer's claim meets ``lapsed``; the row shows a LIVE run whose start is on a pod clock. A pod-clock start
never serves an always-owed resume (``_serves_the_resume``), and neither does it in the lapsed branch (``_start_visible``): the dead holder's
licence is not confirmed over it, and the catch-up is recorded on the run's row. Compared with a store-clock start that began before the boot."""
# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    ClaimResult,
    ResumeClaim,
    ResumeJob,
    StartOutcome,
)

LOG = logging.getLogger("takeover_unknown_start")
BOOT = 10_000_000


class Store:
    def __init__(self) -> None:
        self.boot_ms, self.clock_offset_ms, self.window_seconds, self.lease_seconds = BOOT, 0, 600, 2
        self.calls: list[str] = []

    async def wait_open(self):
        return None

    def now_ms(self):
        return BOOT + 60_000

    async def confirm(self, cid, token):
        self.calls.append("confirm")

    async def adopt(self, cid, old, new, owed):
        self.calls.append("adopt")
        return "adopted", BOOT

    async def finish(self, cid, token, *, started, stamp):
        self.calls.append(f"finish:{started}")

    async def renew(self, *a, **k):
        return None


@pytest.mark.parametrize("start", ["pod_clock", "store_clock_before_boot"])
def test_lapsed_licence_over_a_live_pod_clock_run_owes_the_catch_up(start) -> None:
    seen = SimpleNamespace(published=0, owed=0)
    row = rc.RowView(status="SYNCING", last_started_ms=BOOT - 120_000, updated_ms=BOOT + 50_000, start_unknown=(start == "pod_clock"),
                     started_raw_ms=BOOT - 120_000, leased=True)

    async def read_row():
        return row

    async def publish(token):
        seen.published += 1
        return StartOutcome.STARTED

    async def owe():
        seen.owed += 1
        return True

    async def never():
        raise AssertionError

    async def go():
        store = Store()
        claim = ResumeClaim(LOG, store)
        job = ResumeJob("c1", OWED_ALWAYS, read_row, publish, never, owe)
        waits = await claim._after_claim(job, "new-token", ClaimResult(kind="lapsed", stamp=BOOT - 1000, token="old-token"))
        await asyncio.sleep(0.05)
        return store.calls, waits

    calls, waits = asyncio.run(go())
    print(f"TAKEOVER start={start} calls={calls} published={seen.published} owed={seen.owed} waits={waits}")
    assert seen.owed == 1 or seen.published == 0 and seen.owed == 1, (
        f"the dead holder's licence was confirmed over a live run that began before the boot (or may have): no catch-up recorded: {calls}")
