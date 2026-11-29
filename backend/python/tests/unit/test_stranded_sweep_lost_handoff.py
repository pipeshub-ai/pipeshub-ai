"""The stranded-record sweep also recovers a lost stage hand-off (the duplicate-copy enrichment).

An indexed record (``indexingStatus`` COMPLETED) whose classification is still QUEUED (or deferred to first use) and whose revision
the stage runtime never recorded was left by an indexer that stopped between the indexed write and the hand-off. Only running the
record again dispatches its stages, and the copies attached to it only wait. The sweep ages it from its indexed write, backs it off
and gates it on its connector exactly as the records it already walks, with no count cap, a re-send count that restarts when the
record is indexed again, and a walk made once per threshold per organisation.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

import app.indexing_main as indexing_main
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.indexing_main import _republish_stranded_records
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable

LIVE, OFF = "drive-live", "drive-off"
HOUR_MS = 3600 * 1000


class FakeGraph:
    def __init__(self) -> None:
        self.apps = {LIVE: {"isActive": True}, OFF: {"isActive": False}}
        self.records: dict[str, dict[str, Any]] = {}
        self.record_reads: list[dict] = []
        self.waiting_reads: list[tuple] = []

    async def get_org_apps(self, org_id, *, active_only=True, **_kw) -> list[dict]:
        return [{"_key": k, **a} for k, a in self.apps.items() if a.get("isActive") or not active_only]

    async def get_document(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        if collection == CollectionNames.APPS.value:
            app = self.apps.get(key)
            return dict(app) if app else None
        doc = self.records.get(key)
        return dict(doc) if doc else None

    async def get_documents_paginated(self, collection, skip=0, limit=50, filters=None, sort_field=None, transaction=None, *,
                                      raise_on_error=False, after_key=None, **_kw) -> list[dict]:
        assert skip == 0, "a job that walks a set other writers change pages by keyset"
        await asyncio.sleep(0)  # a real read yields: concurrent sweeps all scan before any of them sends
        assert after_key is None or sort_field == "_key"
        if collection != CollectionNames.RECORDS.value:
            return []
        self.record_reads.append(dict(filters or {}))
        rows = [dict(d) for d in self.records.values()
                if all(d.get(f) == v for f, v in (filters or {}).items()) and (after_key is None or d["_key"] > after_key)]
        rows.sort(key=lambda d: d["_key"])
        return rows[:limit]

    async def get_extraction_waiting_page(self, org_id, kind, after_key, limit) -> list[dict]:
        await asyncio.sleep(0)
        self.waiting_reads.append((org_id, kind, after_key))
        assert kind in ("queued", "deferred")
        rows = [dict(d) for d in self.records.values()
                if d.get("orgId") == org_id and d.get("indexingStatus") == "COMPLETED" and (after_key is None or d["_key"] > after_key)
                and ((kind == "queued" and d.get("extractionStatus") == "QUEUED")
                     or (kind == "deferred" and d.get("extractionStatus") == "NOT_STARTED" and d.get("extractionDeferred") is True))]
        rows.sort(key=lambda d: d["_key"])
        return rows[:limit]

    async def update_node(self, key, collection, updates, transaction=None) -> bool:
        self.records[key].update(updates)
        return True


class Producer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_event(self, topic, event_type, payload, key=None) -> bool:
        await asyncio.sleep(0)
        self.sent.append((topic, key))
        return True


class Leases:
    """One holder per pool, like the distributed lease manager."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    async def try_acquire(self, pool, owner, units, seconds) -> bool:
        # A sweep that scanned the record before another one sent it gets the lease only afterwards (the lease frees in between).
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        for _ in range(100):
            if pool not in self.held:
                self.held.add(pool)
                return True
            await asyncio.sleep(0)
        return False

    async def release(self, pool, owner) -> None:
        self.held.discard(pool)


class Ingress:
    """``StageIngress.handoff_lost`` with a set of revisions the runtime recorded."""

    def __init__(self) -> None:
        self.recorded: set[str] = set()
        self.asked = 0

    async def handoff_lost(self, record) -> bool:
        self.asked += 1
        if record.get("indexingStatus") != ProgressStatus.COMPLETED.value:
            return False
        deferred = record.get("extractionStatus") == ProgressStatus.NOT_STARTED.value and record.get("extractionDeferred") is True
        if record.get("extractionStatus") != ProgressStatus.QUEUED.value and not deferred:
            return False
        return record.get("contentRev") not in self.recorded


def _twin(key: str, indexed_ms: int, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    doc = {
        "_key": key, "id": key, "orgId": "org-1", "recordName": f"{key}.txt", "connectorId": LIVE, "connectorName": "GOOGLE_DRIVE",
        "origin": "CONNECTOR", "recordType": "FILE", "version": 0, "virtualRecordId": f"vr-{key}", "contentRev": f"rev-{key}",
        "indexingStatus": "COMPLETED", "extractionStatus": "QUEUED", "lastIndexTimestamp": indexed_ms, "updatedAtTimestamp": 1,
    }
    doc.update(fields)
    return doc


@pytest.fixture(autouse=True)
def _fresh_walk_clock() -> None:
    indexing_main._handoff_walks.clear()


async def _sweep(
    graph: FakeGraph, producer: Producer, ingress: Ingress | None, *, leases: Leases | None = None, after: float = 3600, org: str = "org-1",
    store: indexing_main.HandoffWalkStore | None = None, budget: float | None = None, ledger: indexing_main.HandoffPassBudget | None = None,
) -> int:
    async def run_coordination(coro: Awaitable[object]) -> object:
        return await coro

    with patch.dict(os.environ, {"STRANDED_RECORD_REPUBLISH_AFTER_SECONDS": str(after)}):
        return await _republish_stranded_records(
            graph_provider=graph, logger=logging.getLogger("handoff-sweep-test"), producer=producer,
            run_coordination=run_coordination, concurrency_manager=leases, page_size=100, org_id=org,
            handoff_lost=ingress.handoff_lost if ingress else None, handoff_walk_store=store, handoff_budget_seconds=budget, handoff_pass=ledger,
        )


def _old() -> int:
    return get_epoch_timestamp_in_ms() - 2 * HOUR_MS


async def test_an_indexed_record_whose_handoff_was_lost_is_sent_again_with_no_copy_needed() -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["t"] = _twin("t", _old())

    assert await _sweep(graph, producer, ingress) == 1

    assert producer.sent == [("record-events", "t")]
    assert graph.records["t"]["republishCount"] == 1 and graph.records["t"]["lastRepublishedAt"]


async def test_a_twin_deferred_to_first_use_is_recovered_too() -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["d"] = _twin("d", _old(), extractionStatus="NOT_STARTED", extractionDeferred=True)
    assert await _sweep(graph, producer, ingress) == 1
    assert [key for _, key in producer.sent] == ["d"]


@pytest.mark.parametrize(
    "fields",
    [
        {"connectorId": OFF},  # a connector that is off is never sent to (the handler would park the indexed twin)
        {"extractionStatus": "COMPLETED"},
        {"extractionStatus": "NOT_STARTED"},  # final unless the indexed write deferred it
        {"indexingStatus": "IN_PROGRESS"},
        {"orgId": "org-2"},
    ],
    ids=["connector-off", "classified", "not-started-not-deferred", "not-indexed", "other-org"],
)
async def test_what_is_not_a_lost_handoff_is_left_alone(fields: dict[str, Any]) -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["t"] = _twin("t", _old(), **fields)
    assert await _sweep(graph, producer, ingress) == 0
    assert producer.sent == []


async def test_a_recorded_handoff_a_young_record_and_a_sweep_without_the_check_send_nothing() -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["recorded"] = _twin("recorded", _old())
    ingress.recorded.add("rev-recorded")
    graph.records["young"] = _twin("young", get_epoch_timestamp_in_ms() - 60_000)
    assert await _sweep(graph, producer, ingress) == 0
    graph.records["recorded"]["indexingStatus"] = "COMPLETED"
    assert await _sweep(graph, producer, None) == 0, "no stage runtime: no walk"
    assert producer.sent == []


async def test_the_wait_doubles_with_no_cap_on_the_count_and_a_send_is_never_refused_for_having_made_many() -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    now = get_epoch_timestamp_in_ms()
    graph.records["t"] = _twin("t", now - 100 * 24 * HOUR_MS, republishCount=40, lastRepublishedAt=now - 25 * HOUR_MS)
    assert await _sweep(graph, producer, ingress) == 1, "after 40 sends the wait is the 24 h cap, and it has passed"
    indexing_main._handoff_walks.clear()
    assert await _sweep(graph, producer, ingress) == 0, "the next one is a day away"
    assert graph.records["t"]["republishCount"] == 41


async def test_the_resend_count_restarts_when_the_record_is_indexed_again() -> None:
    """sends made while it waited to be indexed are another wait's."""
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    now = get_epoch_timestamp_in_ms()
    graph.records["t"] = _twin("t", now - 2 * HOUR_MS, republishCount=9, lastRepublishedAt=now - 5 * HOUR_MS)
    assert await _sweep(graph, producer, ingress) == 1
    assert graph.records["t"]["republishCount"] == 1


async def test_the_walk_is_made_once_per_threshold_per_organisation_and_pages_by_keyset() -> None:
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    for i in range(5):
        graph.records[f"t{i}"] = _twin(f"t{i}", _old())
    await _sweep(graph, producer, ingress)
    assert [(kind, after) for _org, kind, after in graph.waiting_reads][:1] == [("queued", None)] and {k for _o, k, _a in graph.waiting_reads} == {"queued", "deferred"}
    before = len(graph.waiting_reads)
    await _sweep(graph, producer, ingress)
    assert len(graph.waiting_reads) == before, "not read again within the threshold"


async def test_each_organisation_has_its_own_walk_clock() -> None:
    """the first organisation's walk does not stand for the second's."""
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["a"] = _twin("a", _old())
    graph.records["b"] = _twin("b", _old(), orgId="org-2")
    await _sweep(graph, producer, ingress)
    await _sweep(graph, producer, ingress, org="org-2")
    assert {org for org, _k, _a in graph.waiting_reads} == {"org-1", "org-2"}
    assert sorted(key for _t, key in producer.sent) == ["a", "b"]


class Clock:
    """The walk's clock: page reads and stage-state reads advance it by what they would cost."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(indexing_main, "_walk_clock", clock)
    return clock


PAGE_S, READ_S = 1.0, 0.04  # a page of 100 costs 1 s, a stage-state read 40 ms: 5 s a page with its reads


class TimedGraph(FakeGraph):
    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock

    async def get_extraction_waiting_page(self, org_id, kind, after_key, limit) -> list[dict]:
        self.clock.now += PAGE_S
        return await super().get_extraction_waiting_page(org_id, kind, after_key, limit)


class TimedIngress(Ingress):
    def __init__(self, clock: Clock, read_s: float = READ_S) -> None:
        super().__init__()
        self.clock, self.read_s = clock, read_s

    async def handoff_lost(self, record) -> bool:
        self.clock.now += self.read_s
        return await super().handoff_lost(record)


async def test_the_walk_spends_the_time_it_is_given_measured_as_it_goes(clock: Clock) -> None:
    """no record count: the pass stops at the page boundary where its measured time passes the budget."""
    graph, producer, ingress = TimedGraph(clock), Producer(), TimedIngress(clock)
    for i in range(250):
        graph.records[f"t{i:03d}"] = _twin(f"t{i:03d}", _old())
        ingress.recorded.add(f"rev-t{i:03d}")  # the hand-offs are all recorded: nothing is sent, the cost is the reads
    store = indexing_main._MemoryWalkStore({})
    asked = []
    for _ in range(4):
        clock.now = 0.0
        await _sweep(graph, producer, ingress, store=store, budget=9.5)
        asked.append((ingress.asked, clock.now))
    # 5 s a page: the budget of 9.5 s is passed in the second page (10 s), the third pass finishes the 50 left
    assert [a for a, _t in asked] == [200, 250, 250, 250]
    assert asked[0][1] <= 9.5 + 5.0, "a pass overruns its budget by at most one page"


async def test_a_pass_always_reads_one_page_whatever_its_budget(clock: Clock) -> None:
    graph, producer, ingress = TimedGraph(clock), Producer(), TimedIngress(clock)
    for i in range(250):
        graph.records[f"t{i:03d}"] = _twin(f"t{i:03d}", _old())
        ingress.recorded.add(f"rev-t{i:03d}")
    store = indexing_main._MemoryWalkStore({})
    for expected in (100, 200, 250):
        await _sweep(graph, producer, ingress, store=store, budget=0.0)
        assert ingress.asked == expected


class SyntheticGraph(FakeGraph):
    """A set of waiting records that is never held in memory. Time is the fake clock's, so the size only has to be a few passes long: 30,000 records
are two passes at a 15 s budget, and the real time the test takes is the cost of building them, which must not depend on the runner."""

    TOTAL = 30_000

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock

    async def get_extraction_waiting_page(self, org_id, kind, after_key, limit) -> list[dict]:
        self.clock.now += 0.005  # a page is 3-13 ms on the three stores (measured)
        if kind != "queued":
            return []
        first = 0 if after_key is None else int(after_key[1:]) + 1
        return [_twin(f"t{i:06d}", _old()) for i in range(first, min(first + limit, self.TOTAL))]


async def test_a_large_set_is_covered_in_passes_each_within_its_budget(clock: Clock) -> None:
    """30,000 waiting records (the cost per page is virtual time, so it scales to any size) and a budget of a quarter of a 60 s interval: each pass stays within it (plus one page), the cycle takes
    the passes the measured speed implies, and no record is asked twice."""
    graph, producer = SyntheticGraph(clock), Producer()
    ingress = TimedIngress(clock, read_s=0.0005)  # a stage-state read of half a millisecond
    ingress.recorded = _Everything()
    store = indexing_main._MemoryWalkStore({})
    passes, worst = 0, 0.0
    while True:
        clock.now = 0.0
        await _sweep(graph, producer, ingress, store=store, budget=15.0)
        passes += 1
        worst = max(worst, clock.now)
        if (await store.load("org-1")).finished_at is not None:
            break
        assert passes < 100
    per_page = 0.005 + 100 * 0.0005
    assert ingress.asked == SyntheticGraph.TOTAL
    assert worst <= 15.0 + per_page
    assert passes == -(-SyntheticGraph.TOTAL // (100 * (int(15.0 // per_page) + 1))), passes
    assert producer.sent == []


class _Everything:
    """Every revision is recorded."""

    def add(self, _rev: str) -> None: ...

    def __contains__(self, _rev: object) -> bool:
        return True


async def test_the_walks_place_is_the_clusters_not_the_process(clock: Clock) -> None:
    """pod A stops partway; pod B (no memory of it) takes the next pass from the stored place and reads each record once."""
    graph, producer = TimedGraph(clock), Producer()
    shared = indexing_main._MemoryWalkStore({})  # stands for the cluster's key-value store
    for i in range(250):
        graph.records[f"t{i:03d}"] = _twin(f"t{i:03d}", _old())
    pod_a, pod_b = TimedIngress(clock), TimedIngress(clock)
    pod_a.recorded = pod_b.recorded = _Everything()  # type: ignore[assignment]
    await _sweep(graph, producer, pod_a, store=shared, budget=0.0)
    await _sweep(graph, producer, pod_b, store=shared, budget=0.0)
    await _sweep(graph, producer, pod_b, store=shared, budget=0.0)
    assert (pod_a.asked, pod_b.asked) == (100, 150)


class FakeConfig:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}
        self.fail = False

    async def get_config(self, key, default=None, use_cache=False, **_kw) -> object:
        if self.fail:
            raise ConnectionError("store down")
        return self.values.get(key, default)

    async def set_config(self, key, value, **_kw) -> bool:
        if self.fail:
            raise ConnectionError("store down")
        self.values[key] = value
        return True


async def test_the_config_store_keeps_the_place_and_loses_only_the_place_when_it_fails(caplog: pytest.LogCaptureFixture) -> None:
    config = FakeConfig()
    store = indexing_main.ConfigWalkStore(config, logging.getLogger("walk-store-test"))
    assert (await store.load("org-1")) == indexing_main._HandoffWalk()
    await store.save("org-1", indexing_main._HandoffWalk(kind=1, after_key="t0042", finished_at=None))
    assert (await store.load("org-1")) == indexing_main._HandoffWalk(kind=1, after_key="t0042")
    assert (await store.load("org-2")) == indexing_main._HandoffWalk(), "per organisation"
    config.values[indexing_main.ConfigWalkStore.PREFIX + "org-1"] = {"kind": "x", "afterKey": 5}
    assert (await store.load("org-1")) == indexing_main._HandoffWalk(), "a value it cannot read is a fresh cycle"
    config.fail = True
    assert (await store.load("org-1")) == indexing_main._HandoffWalk()
    await store.save("org-1", indexing_main._HandoffWalk(kind=1))  # does not raise


async def test_a_record_that_cannot_be_checked_does_not_end_the_walk(caplog: pytest.LogCaptureFixture) -> None:
    """one unreadable stage state is logged, and the records after it are still recovered."""
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["a"] = _twin("a", _old())
    graph.records["b"] = _twin("b", _old())
    real = ingress.handoff_lost

    async def flaky(record) -> bool:
        if record["_key"] == "a":
            raise ValueError("a stage state that does not validate")
        return await real(record)

    ingress.handoff_lost = flaky  # type: ignore[method-assign]
    assert await _sweep(graph, producer, ingress) == 1
    assert [key for _t, key in producer.sent] == ["b"]


async def test_a_copy_with_a_stale_deferral_flag_only_waits() -> None:
    """a record that was deferred and later became a copy owes its enrichment and is settled with its twin."""
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    graph.records["twin"] = _twin("twin", _old())
    graph.records["copy"] = _twin("copy", _old(), extractionStatus="NOT_STARTED", extractionDeferred=True, classifyOwed=True)
    await _sweep(graph, producer, ingress)
    assert [key for _t, key in producer.sent] == ["twin"]


async def test_the_back_off_of_the_walk_holds_past_the_age_gate() -> None:
    """re-sent 3 times, a record waits 8 h from its last send, not just the hour of the age gate."""
    graph, producer, ingress = FakeGraph(), Producer(), Ingress()
    now = get_epoch_timestamp_in_ms()
    graph.records["t"] = _twin("t", now - 30 * HOUR_MS, republishCount=3, lastRepublishedAt=now - 2 * HOUR_MS)
    assert await _sweep(graph, producer, ingress) == 0
    assert graph.records["t"]["republishCount"] == 3


async def test_a_handoff_recorded_between_the_scan_and_the_lease_is_not_sent() -> None:
    """."""
    graph, producer, ingress, leases = FakeGraph(), Producer(), Ingress(), Leases()
    graph.records["t"] = _twin("t", _old())
    real = leases.try_acquire

    async def acquire(pool, owner, units, seconds) -> bool:
        ingress.recorded.add("rev-t")  # the indexer's hand-off lands while the sweep waited for the lease
        return await real(pool, owner, units, seconds)

    leases.try_acquire = acquire  # type: ignore[method-assign]
    assert await _sweep(graph, producer, ingress, leases=leases) == 0
    assert producer.sent == []


@pytest.mark.parametrize("callers", [2, 16])
async def test_concurrent_sweeps_send_a_lost_handoff_once(callers: int) -> None:
    graph, producer, ingress, leases = FakeGraph(), Producer(), Ingress(), Leases()
    graph.records["t"] = _twin("t", _old())
    # each pod has its own walk store here: none sees another's place
    sent = await asyncio.gather(*(_sweep(graph, producer, ingress, leases=leases, store=indexing_main._MemoryWalkStore({})) for _ in range(callers)))
    assert sum(sent) == 1 and len(producer.sent) == 1
    assert graph.records["t"]["republishCount"] == 1


class OrgGraph(TimedGraph):
    """Pages cost PAGE_S; every organisation holds ``per_org`` waiting records of its own."""

    def __init__(self, clock: Clock, orgs: dict[str, int]) -> None:
        super().__init__(clock)
        self.orgs = orgs

    async def get_extraction_waiting_page(self, org_id, kind, after_key, limit) -> list[dict]:
        self.clock.now += PAGE_S + READ_S * 0
        self.waiting_reads.append((org_id, kind, after_key))
        if kind != "queued":
            return []
        first = 0 if after_key is None else int(after_key[1:]) + 1
        return [_twin(f"t{i:04d}", _old(), orgId=org_id, contentRev=f"rev-{org_id}-{i}") for i in range(first, min(first + limit, self.orgs.get(org_id, 0)))]


async def _pass_over(graph: OrgGraph, ingress: Ingress, store, names: list[str], total: float, clock: Clock) -> tuple[list[str], float]:
    """What the recovery pass does: plan the walk, take the organisations in the order it gives, walk each."""
    ledger = await indexing_main.HandoffPassBudget.plan(
        store, names, after_seconds=3600, now_ms=get_epoch_timestamp_in_ms(), total_seconds=total
    )
    clock.now = 0.0
    walked = []
    for org in ledger.order(names):
        before = len(graph.waiting_reads)
        await _sweep(graph, Producer(), ingress, org=org, store=store, ledger=ledger)
        if len(graph.waiting_reads) > before:
            walked.append(org)
    return walked, clock.now


async def test_one_busy_organisation_among_forty_gets_the_whole_share(clock: Clock) -> None:
    """the 39 idle organisations return their slice; the one with work spends the pass's share, not a fortieth of it."""
    names = [f"org-{i}" for i in range(40)]
    graph, ingress = OrgGraph(clock, {"org-17": 5000}), TimedIngress(clock, read_s=0.0)
    ingress.recorded = _Everything()
    store = indexing_main._MemoryWalkStore({})
    now = float(get_epoch_timestamp_in_ms())
    for org in names:
        if org != "org-17":
            await store.save(org, indexing_main._HandoffWalk(finished_at=now))  # finished a minute ago: idle
    ledger = await indexing_main.HandoffPassBudget.plan(store, names, after_seconds=3600, now_ms=now, total_seconds=15.0)
    assert ledger.queue == ["org-17"] and ledger.grant("org-17") == 15.0 and ledger.grant("org-3") is None
    walked, spent = await _pass_over(graph, ingress, store, names, 15.0, clock)
    assert walked == ["org-17"]
    assert 15.0 <= spent <= 15.0 + PAGE_S, "it used the pass's share (15 s of 1 s pages), not a fortieth of it"


async def test_forty_busy_organisations_cost_the_share_and_each_is_reached_in_turn(clock: Clock) -> None:
    """when the one-page floor would overrun, the pass stops at its share (not one page per organisation), and the
    organisations it did not reach go first in the next pass."""
    names = [f"org-{i}" for i in range(40)]
    graph, ingress = OrgGraph(clock, dict.fromkeys(names, 5000)), TimedIngress(clock, read_s=0.0)
    ingress.recorded = _Everything()
    store = indexing_main._MemoryWalkStore({})
    reached: list[str] = []
    for _ in range(4):
        walked, spent = await _pass_over(graph, ingress, store, names, 3.0, clock)
        assert spent <= 3.0 + PAGE_S, f"{spent}: a pass costs its share plus one page, not 40 pages"
        assert 1 <= len(walked) < 40
        reached += walked
    assert len(set(reached)) == len(reached) == 12, "no organisation is read twice before the others have been reached"
    for _ in range(10):
        walked, _spent = await _pass_over(graph, ingress, store, names, 3.0, clock)
        reached += walked
    assert set(names) <= set(reached), "every organisation is reached within ceil(40 / pages per pass) passes"


async def test_an_organisation_that_finishes_early_leaves_its_time_to_the_rest(clock: Clock) -> None:
    _graph, ingress = OrgGraph(clock, {"org-a": 100, "org-b": 5000}), TimedIngress(clock, read_s=0.0)
    ingress.recorded = _Everything()
    store = indexing_main._MemoryWalkStore({})
    ledger = await indexing_main.HandoffPassBudget.plan(store, ["org-a", "org-b"], after_seconds=3600, now_ms=0.0, total_seconds=10.0)
    assert ledger.grant("org-a") == 5.0
    ledger.done("org-a", 1.0)  # org-a needed one second of its five
    assert ledger.grant("org-b") == 9.0


class RecordingConfig(FakeConfig):
    def __init__(self) -> None:
        super().__init__()
        self.get_kwargs: list[dict] = []
        self.set_kwargs: list[dict] = []

    async def get_config(self, key, default=None, use_cache=False, **kw) -> object:
        self.get_kwargs.append(kw)
        return await super().get_config(key, default, use_cache, **kw)

    async def set_config(self, key, value, **kw) -> bool:
        self.set_kwargs.append(kw)
        return await super().set_config(key, value)


async def test_the_walks_place_does_not_enter_the_config_cache() -> None:
    """one key per organisation is the many-keys case ``keep_in_cache=False`` is for."""
    config = RecordingConfig()
    store = indexing_main.ConfigWalkStore(config, logging.getLogger("walk-store-test"))
    await store.save("org-1", indexing_main._HandoffWalk(kind=1, after_key="k"))
    await store.load("org-1")
    assert config.set_kwargs == [{"keep_in_cache": False}] and config.get_kwargs == [{"keep_in_cache": False}]
