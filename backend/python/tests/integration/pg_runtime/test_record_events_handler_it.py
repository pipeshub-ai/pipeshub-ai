"""Handler level: the END STATE of one record under interleavings of its events (real RecordEventHandler, fake world).

Run from backend/python with the environment activated: python -m pytest -q tests/integration/pg_runtime/test_record_events_handler_it.py
"""
from __future__ import annotations

import asyncio
import random
import threading
import time
from typing import TYPE_CHECKING

import pytest

from app import plugins
from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.models.entities import FileRecord, RecordType
from app.modules.indexing.rate_limit_deferral import deferral_due
from app.services.messaging.work_hold import WORK_HOLD
from tests.integration.pg_runtime.fair_record_world import (
    DELETE,
    NEW,
    REINDEX,
    UPDATE,
    World,
    until,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

C = ProgressStatus.COMPLETED.value
F = ProgressStatus.FAILED.value


@pytest.fixture
def w() -> Iterator[World]:
    world = World()
    with world.installed():
        yield world


async def test_1a_new_update_update_delete_in_order(w: World) -> None:
    w.put("recev-r1", "v1")
    assert await w.call(NEW, w.payload("recev-r1", "n")) == "ok"
    w.put("recev-r1", "v2")
    assert await w.call(UPDATE, w.payload("recev-r1", "u1")) == "ok"
    w.put("recev-r1", "v3")
    assert await w.call(UPDATE, w.payload("recev-r1", "u2")) == "ok"
    assert w.index == {"vr-recev-r1": "v3"} and w.records["recev-r1"]["indexedRevisionId"] == "v3"
    vr = w.records["recev-r1"]["virtualRecordId"]
    w.purge("recev-r1")
    assert await w.call(DELETE, w.payload("recev-r1", "d")) == "ok"
    assert w.index == {} and ("recev-org", "recev-r1") in w.entity_deletes and "recev-r1" in w.paid_deletes, vr


async def test_1b_delete_then_late_update_does_not_resurrect(w: World) -> None:
    w.put("recev-r1", "v1")
    await w.call(NEW, w.payload("recev-r1", "n"))
    w.purge("recev-r1")
    await w.call(DELETE, w.payload("recev-r1", "d"))
    n = len(w.runs)
    for kind, tag in ((UPDATE, "late-u"), (NEW, "late-n"), (REINDEX, "late-r")):
        assert await w.call(kind, w.payload("recev-r1", tag, forceReindex=kind == REINDEX)) == "ok"
    assert len(w.runs) == n and "recev-r1" not in w.records and w.index == {}


async def test_1c_delete_new_same_id_then_late_delete_keeps_new_life(w: World) -> None:
    w.put("recev-r1", "v1", vrid="vr-old")
    await w.call(NEW, w.payload("recev-r1", "n1"))
    w.purge("recev-r1")
    # the id is pushed again, a new life with its own virtualRecordId
    w.put("recev-r1", "v1b", vrid="vr-new")
    assert await w.call(NEW, w.payload("recev-r1", "n2")) == "ok"
    assert w.index == {"vr-old": "v1", "vr-new": "v1b"}
    # the late deleteRecord of the old life
    assert await w.call(DELETE, w.payload("recev-r1", "late-d", virtualRecordId="vr-old")) == "ok"
    assert w.index == {"vr-new": "v1b"}, "the old life's vectors go, the new life's stay"
    assert w.status("recev-r1") == C
    assert w.entity_deletes == [] and w.paid_deletes == [], "id-keyed data of the live record must be kept"


async def test_1d_late_delete_of_old_life_while_new_life_not_yet_indexed(w: World) -> None:
    w.put("recev-r1", "v1", vrid="vr-old")
    await w.call(NEW, w.payload("recev-r1", "n1"))
    w.purge("recev-r1")
    w.put("recev-r1", "v1b", vrid="vr-new")  # queued, not yet indexed
    assert await w.call(DELETE, w.payload("recev-r1", "late-d", virtualRecordId="vr-old")) == "ok"
    assert w.entity_deletes == [] and w.paid_deletes == []
    assert await w.call(NEW, w.payload("recev-r1", "n2")) == "ok"
    assert w.index == {"vr-new": "v1b"} and w.status("recev-r1") == C


async def test_3a_duplicate_delivery_after_completion_is_idle(w: World) -> None:
    w.put("recev-r1", "v1")
    p = w.payload("recev-r1", "n")
    await w.call(NEW, p)
    await w.call(NEW, p)  # redelivery after a crash before the ack
    await w.call(NEW, p)
    assert len(w.runs_of("recev-r1")) == 1


async def test_3b_update_with_indexed_revision_skipped_force_not_skipped(w: World) -> None:
    w.put("recev-r1", "v1")
    await w.call(NEW, w.payload("recev-r1", "n"))
    status_writes = len(w.status_writes)
    assert await w.call(UPDATE, w.payload("recev-r1", "u-same")) == "ok"
    assert len(w.runs_of("recev-r1")) == 1 and len(w.status_writes) == status_writes, "skipped: no new run, no status write"
    assert w.records["recev-r1"]["indexingStatus"] == C
    assert await w.call(UPDATE, w.payload("recev-r1", "u-force", forceReindex=True)) == "ok"
    assert len(w.runs_of("recev-r1")) == 2 and w.runs_of("recev-r1")[1]["force"]
    # a reindex event without force is skipped too (an indexed record), with force it runs
    assert await w.call(REINDEX, w.payload("recev-r1", "r")) == "ok"
    assert len(w.runs_of("recev-r1")) == 2
    assert await w.call(REINDEX, w.payload("recev-r1", "r-force", forceReindex=True)) == "ok"
    assert len(w.runs_of("recev-r1")) == 3


async def test_3c_late_update_a_after_b_indexed_is_skipped_and_state_stays_b(w: World) -> None:
    w.put("recev-r1", "A")
    pa = w.payload("recev-r1", "uA")
    w.put("recev-r1", "B")
    pb = w.payload("recev-r1", "uB")
    assert await w.call(UPDATE, pb) == "ok"
    assert await w.call(UPDATE, pa) == "ok"  # A arrives after B: the graph holds B, B is indexed
    assert w.index == {"vr-recev-r1": "B"} and len(w.runs_of("recev-r1")) == 1


async def test_3d_non_revision_tracked_connector_is_not_skipped(w: World) -> None:
    """A connector outside REVISION_TRACKS_CONTENT: every update runs (baseline behaviour)."""
    w.put("recev-r1", "v1", connectorName="SLACK")
    await w.call(NEW, w.payload("recev-r1", "n", connectorName="SLACK"))
    await w.call(UPDATE, w.payload("recev-r1", "u", connectorName="SLACK"))
    assert len(w.runs_of("recev-r1")) == 2


async def test_2_two_updates_race_never_run_at_once_per_handler_is_not_a_lease(w: World) -> None:
    """The handler itself takes no lease (the consumer does): two concurrent calls DO overlap here. Documents that the lease is the
    consumers' job; the broker tests (test_record_events_brokers) assert it per broker."""
    w.put("recev-r1", "A")
    await w.call(NEW, w.payload("recev-r1", "n"))
    w.put("recev-r1", "B")
    w.holds["uA"] = threading.Event()
    ta = asyncio.create_task(w.call(UPDATE, w.payload("recev-r1", "uA")))
    await until(lambda: w.started["uA"].is_set())
    tb = asyncio.create_task(w.call(UPDATE, w.payload("recev-r1", "uB")))
    await tb
    w.holds["uA"].set()
    await ta
    assert w.overlaps  # expected without a lease


async def test_4_stale_failed_is_refused_when_newer_run_completed(w: World) -> None:
    w.put("recev-r1", "A")
    w.holds["u1"] = threading.Event()

    w.fails["u1"] = RuntimeError("stalled then failed")
    t1 = asyncio.create_task(w.call(UPDATE, w.payload("recev-r1", "u1", forceReindex=True), final=True))
    await until(lambda: w.started["u1"].is_set())
    w.put("recev-r1", "B")
    assert await w.call(UPDATE, w.payload("recev-r1", "u2")) == "ok"  # run 2 completes the record while run 1 stalls
    assert w.status("recev-r1") == C
    w.holds["u1"].set()
    await t1
    assert w.status("recev-r1") == C, "stale FAILED must be refused"
    assert w.index == {"vr-recev-r1": "B"}


async def test_4_failed_is_written_when_an_earlier_completion_has_a_later_clock(w: World) -> None:
    """An earlier run completed the record on a pod whose clock is ahead of this one's: nothing completed the record during
    this run, so its genuine failure is written. The guard compares the stamp this run saw, not the two pods' clocks."""
    w.put("recev-r1", "A", lastIndexTimestamp=int(time.time() * 1000) + 60_000)
    w.fails["u1"] = RuntimeError("a genuine failure")
    assert await w.call(UPDATE, w.payload("recev-r1", "u1", forceReindex=True), final=True) != "ok"
    assert w.status("recev-r1") == F


async def test_4b_opposite_order_failed_then_completed(w: World) -> None:
    w.put("recev-r1", "A")
    w.fails["u1"] = RuntimeError("fails first")
    assert await w.call(UPDATE, w.payload("recev-r1", "u1", forceReindex=True), final=True) != "ok"
    assert w.status("recev-r1") == F
    w.put("recev-r1", "B")
    assert await w.call(UPDATE, w.payload("recev-r1", "u2")) == "ok"
    assert w.status("recev-r1") == C


async def test_4c_window_between_read_and_write(w: World) -> None:
    """Run 2's COMPLETED write may land between FAILED's read and FAILED's write (graph latency L). The FAILED write is
    conditional on the record not having completed since the failing run began, so it never overwrites COMPLETED."""
    L = 0.05
    outcomes = {"refused": 0, "overwritten": 0}
    rng = random.Random(7)
    for _trial in range(40):
        world = World()
        with world.installed():
            world.graph_latency = L
            rid = "recev-r1"
            world.put(rid, "A")
            world.holds["u1"] = threading.Event()
            world.fails["u1"] = RuntimeError("late failure")
            t1 = asyncio.create_task(world.call(UPDATE, world.payload(rid, "u1", forceReindex=True), final=True))
            await until(lambda world=world: world.started["u1"].is_set())
            world.put(rid, "B")
            world.holds["u2"] = threading.Event()
            t2 = asyncio.create_task(world.call(UPDATE, world.payload(rid, "u2")))
            await until(lambda world=world: world.started["u2"].is_set())
            # run 1 fails now; run 2 completes at a random offset around it
            offset = rng.uniform(-0.12, 0.12)
            if offset < 0:
                world.holds["u2"].set()
                await asyncio.sleep(-offset)
                world.holds["u1"].set()
            else:
                world.holds["u1"].set()
                await asyncio.sleep(offset)
                world.holds["u2"].set()
            await asyncio.gather(t1, t2)
            outcomes["refused" if world.status(rid) == C else "overwritten"] += 1
    print("case 4c window", L, outcomes)
    assert outcomes == {"refused": 40, "overwritten": 0}, outcomes


async def test_5_held_events_and_delete_events_while_connector_deleting(w: World) -> None:
    w.put("recev-r1", "v1")
    await w.call(NEW, w.payload("recev-r1", "n"))
    w.put("recev-r1", "v2")
    w.apps[w.conn]["status"] = "DELETING"
    n = len(w.runs)
    assert await w.call(UPDATE, w.payload("recev-r1", "u")) == "RecordHeldForDelete"
    assert await w.call(NEW, w.payload("recev-r1", "n2")) == "RecordHeldForDelete"
    assert await w.call(REINDEX, w.payload("recev-r1", "r", forceReindex=True)) == "RecordHeldForDelete"
    assert len(w.runs) == n
    # the delete is not held
    w.purge("recev-r1")
    assert await w.call(DELETE, w.payload("recev-r1", "d")) == "ok"
    assert w.index == {}
    # delete was reverted: the held event is indexed as it would have been
    w.put("recev-r2", "v1")
    w.apps[w.conn]["status"] = "DELETING"
    assert await w.call(UPDATE, w.payload("recev-r2", "x")) == "RecordHeldForDelete"
    w.apps[w.conn].pop("status")
    assert await w.call(UPDATE, w.payload("recev-r2", "x")) == "ok" and w.status("recev-r2") == C


async def test_5b_replay_and_idle_events_also_held_while_deleting(w: World) -> None:
    w.put("recev-r1", "v1")
    await w.call(NEW, w.payload("recev-r1", "n"))
    w.apps[w.conn]["status"] = "DELETING"
    assert await w.call(NEW, w.payload("recev-r1", "dup")) == "RecordHeldForDelete"  # idle path held too


async def test_5c_a_record_on_hold_waits_with_nothing_written_and_runs_after(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    on_hold = {w.conn}

    class Hold:
        async def held(self, _org_id: str, connector_id: str | None, *, fresh: bool, models: bool) -> bool:
            return connector_id in on_hold

    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, Hold())
    w.put("recev-r1", "v1")
    before = dict(w.records["recev-r1"])
    # A re-send would not carry what this event asks for, so the event itself waits.
    for asks in ("forceReindex", "refreshPaidOutputs", "vectorDbOnly", "parseNow", "firstUse", "aFlagOfALaterRelease"):
        assert await w.call(REINDEX, w.payload("recev-r1", asks, isFile=True, **{asks: True})) == "RecordOnHold", asks
    assert await w.call(REINDEX, w.payload("recev-r1", "stages", stages=["classify"])) == "RecordOnHold"
    assert w.runs == [] and w.records["recev-r1"] == before
    # An ordinary one, as a connector sends it, leaves the queue: its record waits for the sweep, with no sign of a refusing source.
    file = FileRecord(
        id="recev-r1", org_id=before["orgId"], record_name="recev-r1.txt", record_type=RecordType.FILE, external_record_id="e1", version=0,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=w.conn, mime_type="text/plain", extension="txt",
        is_file=True,
    )
    sent = {**file.to_kafka_record(), "runSyncId": "s1", "recordEvents": True, "qaTag": "sent"}
    assert sent["isFile"] is True
    assert await w.call(NEW, sent) == "ok"
    aside = w.records["recev-r1"]
    assert w.runs == [] and aside["indexingStatus"] == "QUEUED" and aside["deferralPending"] is True
    assert aside["rateLimitedSince"] is None and deferral_due(aside, aside["retryNotBefore"]) is True
    on_hold.clear()
    assert await w.call(NEW, w.payload("recev-r1", "n")) == "ok" and w.status("recev-r1") == C
    on_hold.add(w.conn)
    w.purge("recev-r1")
    assert await w.call(DELETE, w.payload("recev-r1", "d")) == "ok" and w.index == {}  # a delete never waits
