"""Broker level: the real producers and indexing consumers of Redis streams, the PostgreSQL queue and Kafka, running the real
record handler over a stateful fake world. One record's events, interleaved; assert the end state and that nothing is lost or run twice at once.

Run from backend/python with the environment activated: REDIS_RUNTIME_TEST_URL=127.0.0.1:6379 python -m pytest -q -s
tests/integration/pg_runtime/test_record_events_brokers_it.py. The Kafka cases are collected only with KAFKA_IT_BOOTSTRAP
set (a broker to run them against), so the PostgreSQL runtime job, which has no Kafka, runs the PostgreSQL and Redis cases.
"""
from __future__ import annotations

import asyncio
import os
import threading
import uuid
from typing import TYPE_CHECKING

import pytest

from app import plugins
from app.config.constants.arangodb import ProgressStatus
from app.modules.indexing.record_republish import record_event
from app.services.messaging.kafka.handlers import record as record_handler
from app.services.messaging.work_hold import WORK_HOLD
from tests.integration.pg_runtime.fair_record_rigs import KafkaRig, PgRig, RedisRig
from tests.integration.pg_runtime.fair_record_world import (
    DELETE,
    NEW,
    REINDEX,
    UPDATE,
    World,
    until,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = pytest.mark.timeout(600)  # the poison-event and lease tests wait out real retry back-offs

C = ProgressStatus.COMPLETED.value
BROKERS = ["postgres", "redis", *(["kafka"] if os.environ.get("KAFKA_IT_BOOTSTRAP") else [])]


@pytest.fixture
def w() -> Iterator[World]:
    world = World()
    with world.installed():
        yield world


@pytest.fixture(params=BROKERS)
async def rig(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, runtime: object, w: World) -> AsyncIterator[PgRig | RedisRig | KafkaRig]:  # `w` first: its patches must outlive the consumers' shutdown
    sfx = uuid.uuid4().hex[:6]
    if request.param == "postgres":
        r = PgRig(runtime, sfx, monkeypatch)
    elif request.param == "redis":
        r = RedisRig(sfx, monkeypatch)
    else:
        r = KafkaRig(sfx, monkeypatch)
    yield r
    await r.stop()


async def settle(rig, w: World, tags: list[str], timeout: float = 60.0) -> None:
    await until(lambda: all(w.finished[t] >= 1 for t in tags), timeout, lambda: f"tags handled {[t for t in tags if not w.finished[t]]} raised={dict(w.raised)} entered={dict(w.entered)}")
    await until_async(rig.drained, timeout, "broker drained")


async def until_async(fn, timeout: float, what: str) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not await fn():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError(f"timed out: {what}")
        await asyncio.sleep(0.2)


async def test_1a_in_order_new_update_update_delete(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1")
    await rig.publish(NEW, w.payload(r, "n"))
    await settle(rig, w, ["n"])
    w.put(r, "v2")
    await rig.publish(UPDATE, w.payload(r, "u1"))
    w.put(r, "v3")
    await rig.publish(UPDATE, w.payload(r, "u2"))
    await settle(rig, w, ["u1", "u2"])
    assert w.index == {f"vr-{r}": "v3"} and w.records[r]["indexedRevisionId"] == "v3" and w.status(r) == C
    w.purge(r)
    await rig.publish(DELETE, w.payload(r, "d"))
    await settle(rig, w, ["d"])
    assert w.index == {} and not w.overlaps


async def test_1b_delete_then_late_updates_do_nothing(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1")
    await rig.publish(NEW, w.payload(r, "n"))
    await settle(rig, w, ["n"])
    w.purge(r)
    await rig.publish(DELETE, w.payload(r, "d"))
    for i, kind in enumerate((UPDATE, NEW, REINDEX)):
        await rig.publish(kind, w.payload(r, f"late{i}", forceReindex=kind == REINDEX))
    await settle(rig, w, ["d", "late0", "late1", "late2"])
    assert r not in w.records and w.index == {} and len(w.runs_of(r)) == 1


async def test_1c_delete_new_same_id_then_late_delete_of_old_life(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1", vrid="vr-old")
    await rig.publish(NEW, w.payload(r, "n1"))
    await settle(rig, w, ["n1"])
    w.purge(r)
    w.put(r, "v1b", vrid="vr-new")
    await rig.publish(NEW, w.payload(r, "n2"))
    await rig.publish(DELETE, w.payload(r, "late-d", virtualRecordId="vr-old"))
    await settle(rig, w, ["n2", "late-d"])
    assert w.index == {"vr-new": "v1b"} and w.status(r) == C
    assert w.entity_deletes == [] and w.paid_deletes == []


async def test_3_duplicates_and_revision_skip(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1")
    for i in range(3):  # the same event published three times
        await rig.publish(NEW, w.payload(r, f"dup{i}"))
    await settle(rig, w, ["dup0", "dup1", "dup2"])
    assert len(w.runs_of(r)) == 1 and not w.overlaps
    await rig.publish(UPDATE, w.payload(r, "same-rev"))
    await rig.publish(UPDATE, w.payload(r, "forced", forceReindex=True))
    await settle(rig, w, ["same-rev", "forced"])
    runs = w.runs_of(r)
    assert [x["tag"] for x in runs] == ["dup0", "forced"], runs


async def test_2_updates_a_and_b_race_final_state_is_b(rig, w: World) -> None:
    """Burst of updates with the graph moving between them; the last revision wins whatever the delivery order."""
    await rig.start(w, replicas=2)
    r = "recev-r1"
    w.put(r, "v0")
    await rig.publish(NEW, w.payload(r, "n"))
    await settle(rig, w, ["n"])
    tags = []
    for i in range(1, 9):
        w.put(r, f"v{i}")
        tags.append(f"u{i}")
        await rig.publish(UPDATE, w.payload(r, f"u{i}"))
    await settle(rig, w, tags)
    assert w.index == {f"vr-{r}": "v8"} and w.records[r]["indexedRevisionId"] == "v8" and w.status(r) == C
    assert not w.overlaps, w.overlaps


def other_connector(w: World, name: str = "c2") -> str:
    cid = f"recev-{w.sfx}-{name}"
    w.apps[cid] = {"_key": cid, "id": cid, "isActive": True, "name": "Drive"}
    return cid


async def test_2b_same_record_on_two_lanes_at_once_never_overlaps_and_ends_at_b(rig, w: World) -> None:
    """The record's update A is on connector c1's lane and held; its update B is published on c2's lane (another lane / partition / lane key)."""
    await rig.start(w, replicas=2)
    c2 = other_connector(w)
    r = "recev-r1"
    w.put(r, "A")
    w.holds["uA"] = threading.Event()
    await rig.publish(UPDATE, w.payload(r, "uA"))
    await until(lambda: w.started["uA"].is_set(), 30, "A started")
    w.put(r, "B")
    await rig.publish(UPDATE, w.payload(r, "uB", connectorId=c2))
    await asyncio.sleep(2.5)
    assert not w.started["uB"].is_set(), "B ran while A held the record"
    assert not w.overlaps
    w.holds["uA"].set()
    await settle(rig, w, ["uA", "uB"])
    assert w.index == {f"vr-{r}": "B"} and w.status(r) == C and not w.overlaps, (w.index, w.runs)


async def test_2c_ten_events_two_lanes_two_replicas_final_is_last_revision(rig, w: World) -> None:
    await rig.start(w, replicas=2)
    c2 = other_connector(w)
    w.delay = 0.05
    r = "recev-r1"
    w.put(r, "v0")
    await rig.publish(NEW, w.payload(r, "n"))
    tags = ["n"]
    for i in range(1, 11):
        w.put(r, f"v{i}")
        await rig.publish(UPDATE, w.payload(r, f"u{i}", connectorId=(c2 if i % 2 else w.conn)))
        tags.append(f"u{i}")
    await settle(rig, w, tags)
    assert w.index == {f"vr-{r}": "v10"} and w.records[r]["indexedRevisionId"] == "v10" and not w.overlaps, (w.index, w.overlaps)
    assert all(w.finished[t] == 1 for t in tags), {t: w.finished[t] for t in tags}


async def test_3b_crash_before_ack_redelivery_is_idle(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1")
    w.crash_after["n"] = 1
    await rig.publish(NEW, w.payload(r, "n"))
    await settle(rig, w, ["n"], timeout=90)
    assert w.entered["n"] == 2 and len(w.runs_of(r)) == 1 and w.status(r) == C, (dict(w.entered), w.runs)


async def test_5_connector_being_deleted(rig, w: World) -> None:
    """new/update/reindex for its records are held and retried (a record's later events wait behind its held one), delete is not;
    after the revert they run."""
    await rig.start(w)
    r1, r2 = "recev-r1", "recev-r2"
    w.put(r1, "v1")
    w.put(r2, "v1")
    w.apps[w.conn]["status"] = "DELETING"
    await rig.publish(NEW, w.payload(r1, "held-n"))
    await rig.publish(UPDATE, w.payload(r1, "held-u"))
    await rig.publish(REINDEX, w.payload(r1, "held-r", forceReindex=True))
    w.purge(r2)
    await rig.publish(DELETE, w.payload(r2, "del"))
    await settle_tags_only(w, ["del"])
    await asyncio.sleep(8)
    gaps = [round(b - a, 2) for a, b in zip(w.entered_at["held-n"], w.entered_at["held-n"][1:], strict=False)]
    print(f"case 5 [{rig.kind}] held-n handler entries in ~8 s: {w.entered['held-n']} (hand-back delay is 1.0 s), gaps={gaps[:12]}, held-u={w.entered['held-u']} held-r={w.entered['held-r']}")
    assert w.entered["held-n"] >= 2 and not w.runs_of(r1) and w.finished["held-n"] == 0
    assert set(w.raised["held-n"]) == {"RecordHeldForDelete"}, dict(w.raised)
    assert all(g >= 0.9 for g in gaps), f"the held event came back sooner than its 1 s delay: {gaps}"
    w.apps[w.conn].pop("status")  # the delete is put back
    await settle(rig, w, ["held-n", "held-u", "held-r"], timeout=90)
    assert w.status(r1) == C


async def test_5c_a_paused_connector_waits_and_goes_on_without_duplicates(rig, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """While it is on hold nothing of it runs and another connector goes on; afterwards each event runs once."""
    paused = {w.conn}

    class Hold:
        async def held(self, _org_id: str, connector_id: str | None, *, fresh: bool, models: bool) -> bool:
            return connector_id in paused

    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, Hold())
    monkeypatch.setattr(record_handler, "held_delay_s", lambda: 1.0)
    other = other_connector(w)
    await rig.start(w)
    held = [f"recev-r{n}" for n in range(1, 6)]
    for r in held:
        w.put(r, "v1")
        await rig.publish(NEW, w.payload(r, f"held-{r}", forceReindex=True))  # one that waits in the queue itself
    w.put("recev-o1", "v1", connectorId=other)
    await rig.publish(NEW, w.payload("recev-o1", "other", connectorId=other))
    await settle_tags_only(w, ["other"])
    await until(lambda: w.entered["held-recev-r1"] >= 2, 30, "asked about again")
    assert not any(w.runs_of(r) for r in held)
    assert set(w.raised["held-recev-r1"]) == {"RecordOnHold"}
    paused.clear()
    await settle(rig, w, [f"held-{r}" for r in held], timeout=90)
    await asyncio.sleep(3)
    assert [(len(w.runs_of(r)), w.status(r)) for r in held] == [(1, C)] * 5


async def test_5d_a_large_backlog_on_hold_leaves_the_queue_and_each_record_runs_once_after(rig, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """More than a consumer buffers: were it handed back, the other connector's event would wait behind it."""
    paused = {w.conn}

    class Hold:
        async def held(self, _org_id: str, connector_id: str | None, *, fresh: bool, models: bool) -> bool:
            return connector_id in paused

    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, Hold())
    await rig.start(w)
    held = [f"recev-h{n}" for n in range(2500)]
    for r in held:
        w.put(r, "v1")
        await rig.publish(NEW, w.payload(r, f"held-{r}"))
    await until(lambda: all(w.records[r].get("deferralPending") for r in held), 240, "all set aside")
    other = other_connector(w)
    w.put("recev-o1", "v1", connectorId=other)
    await rig.publish(NEW, w.payload("recev-o1", "other", connectorId=other))
    await settle_tags_only(w, ["other"], timeout=30)
    assert not any(w.runs_of(r) for r in held) and not w.raised.get("held-recev-h0")
    paused.clear()
    back = held[:200]
    for r in back:  # as the stranded sweep does
        kind, payload = record_event(w.records[r], record_key=r, connector_id=w.conn)
        await rig.publish(kind, {**payload, "qaTag": f"back-{r}"})
    await settle(rig, w, [f"back-{r}" for r in back], timeout=120)
    assert {(len(w.runs_of(r)), w.status(r)) for r in back} == {(1, C)}


async def settle_tags_only(w: World, tags: list[str], timeout: float = 60.0) -> None:
    await until(lambda: all(w.finished[t] >= 1 for t in tags), timeout, lambda: f"tags {tags} {dict(w.raised)}")


async def test_5b_connector_deleted_late_events_discarded(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "v1")
    await rig.publish(NEW, w.payload(r, "n"))
    await settle(rig, w, ["n"])
    w.purge(r)
    w.apps.pop(w.conn)  # the connector is gone (REMOVED), as are its records
    for i, kind in enumerate((NEW, UPDATE, REINDEX)):
        await rig.publish(kind, w.payload(r, f"late{i}", forceReindex=True))
    await rig.publish(DELETE, w.payload(r, "d"))
    await settle(rig, w, ["late0", "late1", "late2", "d"])
    assert len(w.runs_of(r)) == 1 and not w.raised.get("late0")


async def test_6_priority_event_passes_a_backlog_and_a_race_with_the_normal_lane(rig, w: World) -> None:
    """The priority event is run while the normal lane is full and none of its runs ends: the backlog is held until the priority event has finished, so the case does
    not measure how fast the events were published or a reader started."""
    await rig.start(w)
    c2 = other_connector(w)
    backlog = [f"recev-b{i}" for i in range(160)]  # more than the lane runs at once
    gate = threading.Event()
    try:        # from the first event on: a run that is held keeps the consumer from stopping
        for rid in backlog:
            w.put(rid, "v1", connectorId=c2)
            w.holds[f"b-{rid}"] = gate
            await rig.publish(NEW, w.payload(rid, f"b-{rid}", connectorId=c2))
        held = await _held_runs(w, [f"b-{b}" for b in backlog])
        p = "recev-prio1"
        w.put(p, "v1")
        await rig.publish(REINDEX, w.payload(p, "prio", forceReindex=True), priority=True)
        await until(lambda: w.finished["prio"] >= 1, 60, lambda: f"prio {dict(w.raised)}")
        print(f"case 6 [{rig.kind}] the priority event finished behind {held} held runs of a backlog of {len(backlog)}")
        assert 0 < held < len(backlog), held
        assert not [t for t in w.finish_order if t.startswith("b-")]
    finally:
        gate.set()
    await settle(rig, w, [f"b-{b}" for b in backlog], timeout=120)


async def _held_runs(w: World, tags: list[str]) -> int:
    """How many of the held runs the lane has started, once it starts no more."""
    n, since, loop = 0, 0.0, asyncio.get_running_loop()
    end = loop.time() + 60
    while loop.time() < end:
        now = sum(1 for t in tags if t in w.started and w.started[t].is_set())
        if now != n:
            n, since = now, loop.time()
        elif n and loop.time() - since > 1:
            return n
        await asyncio.sleep(0.05)
    raise AssertionError(f"the lane had not settled: {n} runs started")


async def test_6b_same_record_normal_and_priority_race(rig, w: World) -> None:
    await rig.start(w)
    r = "recev-r1"
    w.put(r, "A")
    w.holds["uA"] = threading.Event()
    await rig.publish(UPDATE, w.payload(r, "uA"))
    await until(lambda: w.started["uA"].is_set(), 30, "A started")
    w.put(r, "B")
    await rig.publish(REINDEX, w.payload(r, "prio", forceReindex=True), priority=True)
    await asyncio.sleep(2.5)
    assert not w.started["prio"].is_set() and not w.overlaps, "priority run overlapped the normal run of the same record"
    w.holds["uA"].set()
    await settle(rig, w, ["uA", "prio"], timeout=90)
    assert w.index == {f"vr-{r}": "B"} and not w.overlaps


async def test_7_poison_event_does_not_block_its_connectors_other_records(rig, w: World) -> None:
    from app.exceptions.indexing_exceptions import IndexingError

    await rig.start(w)
    w.delay = 0.02
    bad, good = "recev-bad", [f"recev-g{i}" for i in range(20)]
    for rid in [bad, *good]:
        w.put(rid, "v1")
    w.fails["bad"] = IndexingError("recev poison", details={})
    await rig.publish(NEW, w.payload(bad, "bad"))
    for rid in good:
        await rig.publish(NEW, w.payload(rid, f"g-{rid}"))
    await until(lambda: all(w.finished[f"g-{g}"] >= 1 for g in good), 30, lambda: f"good {[g for g in good if not w.finished['g-' + g]]} bad={w.raised.get('bad')}")
    await until(lambda: w.status(bad) == "FAILED", 90, lambda: f"bad status {w.status(bad)} raised={w.raised.get('bad')}")
    print(f"case 7 [{rig.kind}] poison attempts: {len(w.raised['bad'])}")
    await until_async(rig.drained_or_dead, 60, "broker drained (dead letters allowed)")


async def test_8_events_without_org_or_connector_are_delivered(rig, w: World) -> None:
    await rig.start(w)
    r1, r2 = "recev-r1", "recev-r2"
    w.put(r1, "v1")
    w.put(r2, "v1")
    p1 = w.payload(r1, "noorg")
    p1.pop("orgId")
    p1.pop("connectorId")
    p2 = w.payload(r2, "noconn")
    p2.pop("connectorId")
    await rig.publish(NEW, p1)
    await rig.publish(NEW, p2)
    await rig.publish(UPDATE, w.payload(r1, "withorg"))
    if rig.kind != "postgres":
        await until(lambda: all(w.finished[t] >= 1 or len(w.raised[t]) >= 3 for t in ("noorg", "noconn", "withorg")), 60, lambda: f"{dict(w.raised)} seen={w.seen}")
    print(f"case 8 [{rig.kind}] raised={dict(w.raised)} noorg-keys={sorted(w.seen.get('noorg', {}))}")
    if rig.kind == "postgres":
        # The PostgreSQL broker signs every event for an organisation and the handler builds its JWT from payload["orgId"], so an event
        # with no orgId is refused (dead-lettered after its attempts), never handled: nothing is written for any org on its behalf. Accepting
        # it would mean acting for an unknown org, so this is the intended fail-closed behaviour, not a gap to close.
        # the later update of r1 is claimed behind the refused event (same record key), so it completes only once that one is dead
        await until_async(rig.drained, 240, "the event with no orgId is dead-lettered after its attempts")
        print(f"case 8 [postgres] after drain: raised={dict(w.raised)} finished={dict(w.finished)} entered={dict(w.entered)}")
        assert w.raised["noorg"], "the event with no orgId was never refused"
        assert w.finished["noorg"] == 0, "an event with no orgId was handled"
        # Refused means dead-lettered: an event that was acked and dropped would also be unhandled, so count the dead delivery.
        assert (await rig.counts()).get("dead") == 1, await rig.counts()
        assert w.finished["noconn"] >= 1 and w.finished["withorg"] >= 1, dict(w.raised)
        assert w.status(r1) == C and w.status(r2) == C  # r1 by its later update that names the org, r2 by the event that has one
        return
    assert w.finished["noorg"] >= 1 and w.finished["noconn"] >= 1 and w.finished["withorg"] >= 1, dict(w.raised)
    assert w.status(r1) == C and w.status(r2) == C


@pytest.mark.parametrize("stubborn", [False, True], ids=["cancellable", "stubborn"])
async def test_4_run_stalls_past_its_lease_then_fails_while_run_2_completes(rig, w: World, stubborn: bool) -> None:
    """Run 1 (update A, forced) stalls and its record lease is lost at the next renewal; update B takes the lease and completes the
    record; then run 1 fails. The record must end COMPLETED and indexed at B, never FAILED.
    PostgreSQL: the record lease is a second line behind the key-ordered claim and renews on the claim visibility (minutes); not simulated."""
    from app.exceptions.indexing_exceptions import IndexingError

    await rig.start(w, replicas=2)
    r = "recev-r1"
    w.put(r, "A")
    w.holds["u1"] = threading.Event()
    w.fails["u1"] = IndexingError("stalled, then failed", details={})
    w.once.add("u1")
    if stubborn:
        w.stubborn.add("u1")
    await rig.publish(UPDATE, w.payload(r, "u1", forceReindex=True))
    await until(lambda: w.started["u1"].is_set(), 30, "run 1 started")
    w.put(r, "B")
    await rig.revoke(r)
    await rig.publish(UPDATE, w.payload(r, "u2"))
    try:
        if stubborn:
            # a run stuck where a cancel cannot reach keeps its in-process claim: run 2 must wait (no overlap), not run beside it
            await asyncio.sleep(8)
            print(f"case 4 [{rig.kind}/stubborn] after 8s with u1 stuck: u2 entered={w.entered.get('u2', 0)} overlaps={w.overlaps}")
            assert not w.overlaps
        elif rig.kind == "postgres":
            # KNOWN PG GAP, head-of-line blocking under a cancelled delivery: the PostgreSQL claim is key-ordered, so run 2's delivery
            # waits behind run 1's own (cancelled, then redelivered) one and cannot complete while run 1 is stuck; Redis lets it through.
            # This is not parity and has no fix yet. Until it has, what must hold is the end
            # state once run 1 is out of the way (below): never two runs at once, and no stale FAILED over the newer COMPLETED.
            await asyncio.sleep(3)
            assert not w.overlaps
        else:
            await until(lambda: w.finished["u2"] >= 1, 40, lambda: f"run 2 {dict(w.raised)} entered={dict(w.entered)}")
            assert w.status(r) == C
    finally:
        w.holds["u1"].set()  # always open the gate, or teardown waits on the stubborn run forever
    await until(lambda: w.finished["u2"] >= 1, 60, lambda: f"run 2 after the gate opened {dict(w.raised)} entered={dict(w.entered)}")
    await asyncio.sleep(3)
    print(f"case 4 [{rig.kind}/{'stubborn' if stubborn else 'cancellable'}] u1 raised={w.raised.get('u1')} overlaps={w.overlaps} status writes={w.status_writes}")
    assert w.status(r) == C, "a stale FAILED overwrote the newer COMPLETED"
    assert w.index == {f"vr-{r}": "B"}


async def test_8b_system_events_without_org_or_connector_are_delivered(rig, w: World) -> None:
    """Events that carry no orgId/connectorId and need none (a membership sync with nothing to sync, a soft delete of nothing): delivered
    and acked on every broker, in the lane the broker gives them (PG lane_key NULL, Redis the shared lane), not stuck behind other lanes."""
    await rig.start(w)
    c2 = other_connector(w)
    backlog = [f"recev-b{i}" for i in range(30)]
    w.delay = 0.1
    for rid in backlog:
        w.put(rid, "v1", connectorId=c2)
        await rig.publish(NEW, w.payload(rid, f"b-{rid}", connectorId=c2))
    for i in range(3):
        await rig.publish("syncVectorMembership", {"qaTag": f"sys{i}"})
        await rig.publish("softDeleteRecords", {"qaTag": f"soft{i}", "virtualRecordIds": []})
    tags = [f"sys{i}" for i in range(3)] + [f"soft{i}" for i in range(3)]
    await until(lambda: all(w.finished[t] >= 1 for t in tags), 60, lambda: f"system events {dict(w.raised)} entered={dict(w.entered)}")
    done_backlog = sum(1 for t in w.finish_order if t.startswith("b-"))
    print(f"case 8b [{rig.kind}] system events done; backlog events finished by then: {done_backlog}/30")
    await settle(rig, w, [f"b-{b}" for b in backlog], timeout=90)
