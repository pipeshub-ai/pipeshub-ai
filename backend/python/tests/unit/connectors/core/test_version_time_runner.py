"""The version-time runner: at the end of every sync it reads the version times a connector still owes, within an
hourly budget per source credential, records the outcome only for the revision it read, and reports how many
are left and how long they will take."""

from __future__ import annotations

import asyncio

import fakeredis.aioredis
import pytest

from app.connectors.core.base.version_time import (
    DEMAND_CAP,
    VersionRead,
    note_version_time_demand,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.task_manager import SyncTaskManager
from app.connectors.core.sync.version_time_runner import run_version_times
from app.core.org_context import current_org_id, for_org, system
from app.models.source_dates import VersionTimeState, version_time_state

CONNECTOR = "conn-1"
HOUR_MS = 3_600_000
NOW_MS = 1_790_000_000_000
SAVED = 1_780_000_000_000


def _doc(key: str, rev: str = "r1", **extra: object) -> dict:
    return {
        "_key": key, "connectorId": CONNECTOR, "orgId": "org-1", "externalRevisionId": rev,
        "sourceLastModifiedTimestamp": int(key.split("-")[-1]) if key.split("-")[-1].isdigit() else 1,
        "createdAtTimestamp": 1, **extra,
    }


class FakeGraph:
    """The graph calls the runner makes, over in-memory documents."""

    def __init__(self, records: list[dict], app: dict | None = None) -> None:
        self.records = {r["_key"]: dict(r) for r in records}
        self.app = {"_key": CONNECTOR, **(app or {})}
        self.writes: list[str] = []
        self.before_write: dict[str, dict] = {}

    async def get_document(self, document_key: str, collection: str, transaction: object = None, *, raise_on_error: bool = False) -> dict | None:
        if collection == "apps":
            return dict(self.app)
        doc = self.records.get(document_key)
        return dict(doc) if doc else None

    async def update_node(self, key: str, collection: str, node_updates: dict, transaction=None) -> bool:
        assert collection == "apps"
        self.app.update(node_updates)
        return True

    async def page_records_for_version_time(self, connector_id: str, after_key: str | None, limit: int, transaction=None) -> list[dict]:
        keys = sorted(k for k, d in self.records.items() if d["connectorId"] == connector_id and (after_key is None or k > after_key))
        return [dict(self.records[k]) for k in keys[:limit]]

    async def get_version_time_pending_page(self, connector_id: str, limit: int, before=None, transaction=None) -> list[dict]:
        rows = [d for d in self.records.values() if d["connectorId"] == connector_id
                and d.get("sourceVersionPendingAt") is not None]
        rows.sort(key=lambda d: (d["sourceVersionPendingAt"], d["_key"]), reverse=True)
        if before is not None:
            rows = [d for d in rows if (d["sourceVersionPendingAt"], d["_key"]) < tuple(before)]
        return [dict(d) for d in rows[:limit]]

    async def count_version_time_pending(self, connector_id: str, transaction=None) -> int:
        return sum(1 for d in self.records.values() if d["connectorId"] == connector_id
                   and d.get("sourceVersionPendingAt") is not None)

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict, transaction: object = None, *,
                                          clock_at_most: object = None, unset: tuple = ()) -> bool:
        assert collection == "records"
        doc = self.records[key]
        if key in self.before_write:                      # another writer lands between the read and this write
            doc.update(self.before_write.pop(key))
        if any(doc.get(f) != v for f, v in expected.items()):
            return False
        for f in unset:
            doc.pop(f, None)
        doc.update({k: v for k, v in updates.items() if v is not None})
        for k, v in updates.items():
            if v is None:
                doc.pop(k, None)
        self.writes.append(key)
        return True


class FakeConnector:
    def __init__(self, answers: dict[str, VersionRead] | None = None, credential: str = "graph:t1:app1", default=None) -> None:
        self.answers = answers or {}
        self.credential = credential
        self.default = default or VersionRead(VersionTimeState.TIME, SAVED)
        self.asked: list[str] = []
        self.last_sync_summary: dict | None = None

    def version_time_budget_key(self) -> str:
        return self.credential

    async def read_version_time(self, record_doc: dict) -> VersionRead:
        self.asked.append(record_doc["_key"])
        return self.answers.get(record_doc["_key"], self.default)


@pytest.fixture
def redis() -> fakeredis.aioredis.FakeRedis:
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


def _pending(key: str, at: int, rev: str = "r1", **extra: object) -> dict:
    return _doc(key, rev, sourceVersionPendingAt=at, **extra)


async def _run(connector: object, graph: FakeGraph, redis: object, *, now_ms: int = NOW_MS) -> dict | None:
    return await run_version_times(connector, CONNECTOR, graph, redis=redis, now_ms=now_ms)


def _marked_done() -> dict:
    return {ConnectorStateKeys.VERSION_TIME_MARK_DONE: True}


async def test_a_connector_without_version_reads_is_left_alone(redis) -> None:
    graph = FakeGraph([_pending("a-1", 1)])
    assert await run_version_times(object(), CONNECTOR, graph, redis=redis, now_ms=NOW_MS) is None
    assert graph.writes == [] and "versionTimeMarkDone" not in graph.app


async def test_outcomes_and_markers(redis) -> None:
    """time and none clear the marker and bind the outcome to the revision read; pending keeps the marker, and the
    record is not asked again in the same run."""
    graph = FakeGraph([_pending("t-3", 3), _pending("n-2", 2), _pending("p-1", 1)], app=_marked_done())
    connector = FakeConnector({
        "t-3": VersionRead(VersionTimeState.TIME, SAVED),
        "n-2": VersionRead(VersionTimeState.NONE, None),
        "p-1": VersionRead(VersionTimeState.PENDING, None),
    })
    await _run(connector, graph, redis)
    t, n, p = graph.records["t-3"], graph.records["n-2"], graph.records["p-1"]
    assert version_time_state(t) is VersionTimeState.TIME and t["sourceVersionTimestamp"] == SAVED
    assert version_time_state(n) is VersionTimeState.NONE and "sourceVersionPendingAt" not in n
    assert p["sourceVersionPendingAt"] == 1 and "sourceVersionRevisionId" not in p
    assert connector.asked == ["t-3", "n-2", "p-1"]


async def test_cas_skips_superseded(redis) -> None:
    """A revision that moved between the read and the write keeps its marker: the time read is for older content."""
    graph = FakeGraph([_pending("a-1", 1, rev="r1")], app=_marked_done())
    graph.before_write["a-1"] = {"externalRevisionId": "r2"}
    await _run(FakeConnector(), graph, redis)
    doc = graph.records["a-1"]
    assert "sourceVersionTimestamp" not in doc
    assert doc["sourceVersionPendingAt"] == 1
    assert version_time_state(doc) is VersionTimeState.PENDING


async def test_order_is_most_recently_changed_first(redis) -> None:
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 6)], app=_marked_done())
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert connector.asked == ["k-5", "k-4", "k-3", "k-2", "k-1"]


async def test_throttle_stops_credential(redis, monkeypatch) -> None:
    """The first throttle stops reads on that credential until the next hour; the records keep their markers."""
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 5)], app=_marked_done())
    connector = FakeConnector({"k-3": VersionRead(VersionTimeState.PENDING, None, throttled=True)})
    await _run(connector, graph, redis)
    assert connector.asked == ["k-4", "k-3"]
    assert all(graph.records[k].get("sourceVersionPendingAt") for k in ("k-3", "k-2", "k-1"))
    # The same hour: another instance on the same credential reads nothing.
    other = FakeConnector()
    await _run(other, graph, redis, now_ms=NOW_MS + 60_000)
    assert other.asked == []
    # The next hour resumes.
    await _run(other, graph, redis, now_ms=NOW_MS + HOUR_MS)
    assert other.asked == ["k-3", "k-2", "k-1"]


async def test_budget_per_credential(redis, monkeypatch) -> None:
    """Two instances on one credential share one hourly budget; another credential has its own."""
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "3")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 6)], app=_marked_done())
    first, second, third = FakeConnector(), FakeConnector(), FakeConnector(credential="graph:t2:app9")
    await _run(first, graph, redis)
    assert len(first.asked) == 3
    for k in ("k-1", "k-2"):
        graph.records[k]["sourceVersionPendingAt"] = int(k[-1])
    await _run(second, graph, redis)
    assert second.asked == []
    await _run(third, graph, redis)
    assert third.asked == ["k-2", "k-1"]


async def test_the_budget_rises_to_meet_the_target(redis, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "1")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "1")
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 49)], app=_marked_done())
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert len(connector.asked) == 2   # 48 pending over 24 hours


async def test_transient_failure_refilled(redis) -> None:
    """A read that failed on the way (an inline read, or a runner read) stays owed and is filled on a later run."""
    graph = FakeGraph([_pending("a-1", 1)], app=_marked_done())
    await _run(FakeConnector(default=VersionRead(VersionTimeState.PENDING, None)), graph, redis)
    assert version_time_state(graph.records["a-1"]) is VersionTimeState.PENDING
    await _run(FakeConnector(), graph, redis, now_ms=NOW_MS + 10)
    assert version_time_state(graph.records["a-1"]) is VersionTimeState.TIME


async def test_late_full_listing_records_filled(redis) -> None:
    """After the connector is drained once, records a later full listing writes as pending are still read."""
    graph = FakeGraph([_doc("old-1")])
    await _run(FakeConnector(), graph, redis)
    assert graph.app[ConnectorStateKeys.VERSION_TIME_BACKFILLED] is True
    graph.records["new-7"] = _pending("new-7", 7)
    connector = FakeConnector()
    await _run(connector, graph, redis, now_ms=NOW_MS + 10)
    assert connector.asked == ["new-7"]
    assert version_time_state(graph.records["new-7"]) is VersionTimeState.TIME


async def test_marking_scan(redis, monkeypatch) -> None:
    """Records from before the version time get a marker ordered by their source time; the scan resumes from its
    cursor; the connector reads as drained only once the scan is done and nothing is owed."""
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_PAGE_SIZE", 2)
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_RECORDS_PER_RUN", 2)
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "1")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    done = _doc("done-9", sourceVersionTimestamp=SAVED, sourceVersionRevisionId="r1")
    graph = FakeGraph([_doc("a-5"), _doc("b-3"), _doc("c-4"), done, _doc("d-0", createdAtTimestamp=77, sourceLastModifiedTimestamp=None)])
    await _run(FakeConnector(), graph, redis)
    # Both marked; the newest (a-5) is read in the same run, within the budget of one.
    assert version_time_state(graph.records["a-5"]) is VersionTimeState.TIME
    assert graph.records["b-3"]["sourceVersionPendingAt"] == 3
    assert graph.app[ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY] == "b-3"
    assert "sourceVersionPendingAt" not in graph.records["c-4"]
    assert not graph.app.get(ConnectorStateKeys.VERSION_TIME_BACKFILLED)
    for hour in range(1, 8):
        await _run(FakeConnector(), graph, redis, now_ms=NOW_MS + hour * HOUR_MS)
    assert "sourceVersionPendingAt" not in done and graph.records["done-9"]["sourceVersionTimestamp"] == SAVED
    assert graph.app[ConnectorStateKeys.VERSION_TIME_MARK_DONE] is True
    assert graph.app[ConnectorStateKeys.VERSION_TIME_BACKFILLED] is True
    assert all(version_time_state(d) is VersionTimeState.TIME for d in graph.records.values())


async def test_the_marking_scan_orders_by_the_created_time_without_a_source_time(redis) -> None:
    graph = FakeGraph([_doc("d-0", createdAtTimestamp=77, sourceLastModifiedTimestamp=None)])
    await _run(FakeConnector(default=VersionRead(VersionTimeState.PENDING, None)), graph, redis)
    assert graph.records["d-0"]["sourceVersionPendingAt"] == 77


async def test_demand_lane_first(redis, monkeypatch) -> None:
    """A pending record someone opened is read before newer pending records; records that are not owed, or are another
    connector's, are dropped from the lane."""
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "2")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    records = [_pending(f"k-{i}", i) for i in range(1, 6)]
    graph = FakeGraph(records, app=_marked_done())
    await note_version_time_demand([graph.records["k-1"], _doc("k-x", sourceVersionTimestamp=SAVED)], redis=redis)
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert connector.asked == ["k-1", "k-5"]


async def test_the_demand_lane_is_capped_and_expires(redis) -> None:
    docs = [_pending(f"k-{i}", i) for i in range(DEMAND_CAP + 50)]
    await note_version_time_demand(docs, redis=redis)
    key = f"version_time:hot:{CONNECTOR}"
    assert await redis.scard(key) == DEMAND_CAP
    assert 0 < await redis.ttl(key)


async def test_the_demand_lane_takes_only_owed_records(redis) -> None:
    await note_version_time_demand([_doc("a-1"), _doc("b-2", sourceVersionTimestamp=SAVED, sourceVersionRevisionId="r1"), {"_key": "c"}], redis=redis)
    assert await redis.keys("version_time:hot:*") == []


async def test_a_demand_lane_outage_is_not_the_callers_failure() -> None:
    class Down:
        async def sadd(self, *a: object, **k: object) -> int:
            raise ConnectionError("redis down")
        scard = expire = sadd
    await note_version_time_demand([_pending("a-1", 1)], redis=Down())


async def test_eta_in_sync_summary(redis, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "2")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 100)], app=_marked_done())
    summary = await _run(FakeConnector(), graph, redis)
    # Times and time ranges are epoch ms: 97 owed at 2 reads an hour is 48.5 hours.
    assert summary == {"pending": 97, "readsLastHour": 2, "etaMs": 97 * 3_600_000 // 2}


async def test_a_graph_failure_never_fails_the_sync(redis) -> None:
    class Broken(FakeGraph):
        async def get_version_time_pending_page(self, *a: object, **k: object) -> list[dict]:
            raise RuntimeError("graph down")
    graph = Broken([_pending("a-1", 1)], app=_marked_done())
    assert await _run(FakeConnector(), graph, redis) is None


async def test_a_reader_that_raises_is_pending(redis) -> None:
    class Raising(FakeConnector):
        async def read_version_time(self, record_doc: dict) -> VersionRead:
            raise ValueError("parse error")
    graph = FakeGraph([_pending("a-1", 1)], app=_marked_done())
    await _run(Raising(), graph, redis)
    assert graph.records["a-1"]["sourceVersionPendingAt"] == 1


async def test_a_record_in_the_trash_is_not_read_and_loses_its_marker(redis) -> None:
    graph = FakeGraph([_pending("t-2", 2, isDeleted=True), _pending("a-1", 1)], app=_marked_done())
    connector = FakeConnector()
    summary = await _run(connector, graph, redis)
    assert connector.asked == ["a-1"]
    assert "sourceVersionPendingAt" not in graph.records["t-2"]
    assert summary["pending"] == 0


async def test_an_older_writers_revision_change_is_found_and_read(redis, monkeypatch) -> None:
    """After the connector drained, an older image moves a record's revision and leaves its pair (no marker): the
    rolling scan marks it, and a run reads it, without the record being written again."""
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_PAGE_SIZE", 2)
    graph = FakeGraph([_doc(f"k-{i}") for i in range(1, 6)])
    await _run(FakeConnector(), graph, redis)
    assert graph.app[ConnectorStateKeys.VERSION_TIME_BACKFILLED] is True
    graph.records["k-3"]["externalRevisionId"] = "r9"            # the older image's write: no pair, no marker
    assert version_time_state(graph.records["k-3"]) is VersionTimeState.PENDING
    connector = FakeConnector()
    for hour in range(1, 4):
        await _run(connector, graph, redis, now_ms=NOW_MS + hour * HOUR_MS)
    assert connector.asked == ["k-3"]
    assert version_time_state(graph.records["k-3"]) is VersionTimeState.TIME
    assert graph.records["k-3"]["sourceVersionRevisionId"] == "r9"


async def test_a_record_restored_from_the_trash_is_read_again(redis, monkeypatch) -> None:
    """A trashed record loses its marker without a read; restored, the rolling scan marks it and a run reads it."""
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_PAGE_SIZE", 2)
    graph = FakeGraph([_pending("t-2", 2, isDeleted=True), _doc("a-1", sourceVersionTimestamp=SAVED, sourceVersionRevisionId="r1")],
                      app=_marked_done())
    await _run(FakeConnector(), graph, redis)
    assert "sourceVersionPendingAt" not in graph.records["t-2"]
    graph.records["t-2"]["isDeleted"] = False                      # restored as it was, with no pair and no marker
    connector = FakeConnector()
    for hour in range(1, 4):
        await _run(connector, graph, redis, now_ms=NOW_MS + hour * HOUR_MS)
    assert connector.asked == ["t-2"]
    assert version_time_state(graph.records["t-2"]) is VersionTimeState.TIME


async def test_the_rolling_scan_reads_a_bounded_slice_per_run(redis, monkeypatch) -> None:
    """After the first full pass, each run scans at most MARK_RECORDS_PER_RUN records and resumes where it stopped."""
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_PAGE_SIZE", 2)
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_RECORDS_PER_RUN", 2)
    graph = FakeGraph([_doc(f"k-{i}", sourceVersionTimestamp=SAVED, sourceVersionRevisionId="r1") for i in range(1, 6)],
                      app=_marked_done())
    pages: list[str | None] = []
    real = graph.page_records_for_version_time

    async def spy(connector_id: str, after_key: str | None, limit: int, transaction: object = None) -> list[dict]:
        pages.append(after_key)
        return await real(connector_id, after_key, limit, transaction)

    graph.page_records_for_version_time = spy
    await _run(FakeConnector(), graph, redis)
    await _run(FakeConnector(), graph, redis, now_ms=NOW_MS + HOUR_MS)
    assert pages[:2] == [None, "k-2"]


async def test_a_deleted_connectors_demand_lane_goes_with_it(redis) -> None:
    from app.connectors.core.base.version_time import drop_version_time_demand

    await note_version_time_demand([_pending("a-1", 1), {**_pending("b-1", 1), "connectorId": "other"}], redis=redis)
    await drop_version_time_demand([CONNECTOR], redis=redis)
    assert await redis.exists(f"version_time:hot:{CONNECTOR}") == 0
    assert await redis.smembers("version_time:hot:other") == {"b-1"}


async def test_dropping_a_lane_never_raises() -> None:
    from app.connectors.core.base.version_time import drop_version_time_demand

    class Down:
        async def delete(self, *a: object) -> int:
            raise ConnectionError("redis down")
    assert await drop_version_time_demand(["c"], redis=Down()) is False


async def test_the_connector_delete_drops_its_lane(monkeypatch) -> None:
    """The step that removes what a connector kept for itself also removes its demand lane."""
    from unittest.mock import AsyncMock, MagicMock

    from app.connectors.services import storage_release

    dropped = AsyncMock(return_value=True)
    monkeypatch.setattr(storage_release, "drop_version_time_demand", dropped)
    monkeypatch.setattr(storage_release, "_revoke_vendor_grants", AsyncMock())
    monkeypatch.setattr(storage_release, "delete_all_connections", AsyncMock(return_value=True))
    monkeypatch.setattr(storage_release, "delete_config_confirmed", AsyncMock(return_value=True))
    config = MagicMock()
    config.list_keys_in_directory = AsyncMock(return_value=[])
    assert await storage_release.delete_connector_credentials(MagicMock(), config, "conn-9") is True
    dropped.assert_awaited_once_with(["conn-9"])


# --- review round: failures found against real stores and limits ------------------------------------------------------


class _IdKeyedGraph(FakeGraph):
    """Reads a document as ArangoDB's provider answers ``get_document``: under ``id``, with no ``_key``."""

    async def get_document(self, document_key: str, collection: str, transaction: object = None, *, raise_on_error: bool = False) -> dict | None:
        doc = await super().get_document(document_key, collection, transaction, raise_on_error=raise_on_error)
        if doc is None or collection == "apps":
            return doc
        return {("id" if k == "_key" else k): v for k, v in doc.items()}


async def test_the_demand_lane_reads_a_document_keyed_by_id(redis, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "1")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    graph = _IdKeyedGraph([_pending("k-1", 1), _pending("k-2", 2)], app=_marked_done())
    await note_version_time_demand([graph.records["k-1"]], redis=redis)
    connector = FakeConnector()
    summary = await _run(connector, graph, redis)
    assert summary is not None
    assert connector.asked == ["k-1"]
    assert version_time_state(graph.records["k-1"]) is VersionTimeState.TIME


async def test_a_read_that_never_answers_is_pending_and_does_not_hold_the_run(redis, monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.READ_TIMEOUT_S", 0.05)

    class Hangs(FakeConnector):
        async def read_version_time(self, record_doc: dict) -> VersionRead:
            self.asked.append(record_doc["_key"])
            if record_doc["_key"] == "k-2":
                await asyncio.Event().wait()
            return VersionRead(VersionTimeState.TIME, SAVED)

    graph = FakeGraph([_pending("k-1", 1), _pending("k-2", 2)], app=_marked_done())
    connector = Hangs()
    await asyncio.wait_for(_run(connector, graph, redis), timeout=5)
    assert connector.asked == ["k-2", "k-1"]
    assert graph.records["k-2"]["sourceVersionPendingAt"] == 2
    assert version_time_state(graph.records["k-1"]) is VersionTimeState.TIME


async def test_a_lost_lease_stops_the_run_before_its_next_read(redis) -> None:
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 6)], app=_marked_done())
    connector = FakeConnector()
    stop_after = [2]

    def should_stop() -> bool:
        return len(connector.asked) >= stop_after[0]

    from app.connectors.core.sync.version_time_runner import run_version_times as run

    await run(connector, CONNECTOR, graph, redis=redis, now_ms=NOW_MS, should_stop=should_stop)
    assert connector.asked == ["k-5", "k-4"]


async def test_an_empty_or_missing_revision_is_settled_once_and_never_read(redis, monkeypatch) -> None:
    """Such a record can never be bound to a revision: it is not read, its marker goes once, and the rolling scan does
    not mark it again; the connector then reads as drained."""
    monkeypatch.setattr("app.connectors.core.sync.version_time_runner.MARK_PAGE_SIZE", 2)
    graph = FakeGraph([_pending("e-1", 1, rev=""), _pending("e-2", 2, rev=None), _pending("ok-3", 3)], app=_marked_done())
    connector = FakeConnector()
    for hour in range(4):
        await _run(connector, graph, redis, now_ms=NOW_MS + hour * HOUR_MS)
    assert connector.asked == ["ok-3"]
    assert "sourceVersionPendingAt" not in graph.records["e-1"] and "sourceVersionPendingAt" not in graph.records["e-2"]
    assert graph.app[ConnectorStateKeys.VERSION_TIME_BACKFILLED] is True


async def test_the_connector_reads_as_drained_only_when_nothing_is_owed(redis, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "1")
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", "100000")
    graph = FakeGraph([_pending("k-1", 1), _pending("k-2", 2)], app=_marked_done())
    await _run(FakeConnector(), graph, redis)
    assert not graph.app.get(ConnectorStateKeys.VERSION_TIME_BACKFILLED)
    await _run(FakeConnector(), graph, redis, now_ms=NOW_MS + HOUR_MS)
    assert graph.app[ConnectorStateKeys.VERSION_TIME_BACKFILLED] is True


async def test_a_budget_of_zero_stops_reads(redis, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", "0")
    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 50)], app=_marked_done())
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert connector.asked == []


def test_without_a_stated_ceiling_the_default_cap_holds(monkeypatch) -> None:
    from app.connectors.core.sync.version_time_runner import (
        DEFAULT_MAX_READS_PER_HOUR,
        reads_per_hour,
    )

    monkeypatch.delenv("CONNECTOR_VERSION_TIME_READS_PER_HOUR", raising=False)
    monkeypatch.delenv("CONNECTOR_VERSION_TIME_TARGET_DAYS", raising=False)
    assert reads_per_hour(100_000_000) == DEFAULT_MAX_READS_PER_HOUR
    assert reads_per_hour(100_000_000, ceiling=1_000) == 1_000
    assert reads_per_hour(10) == 5_000


async def test_the_rolling_scan_never_writes_a_record_without_a_revision(redis) -> None:
    """No read could be bound to an empty or missing revision, so the scan leaves such a record unwritten: no marker set
    and then cleared on every pass (a whole bucket of such records would be written twice a pass)."""
    graph = FakeGraph([_doc("e-1", ""), _doc("e-2", None), _doc("ok-3")])
    connector = FakeConnector()
    for hour in range(2):
        await _run(connector, graph, redis, now_ms=NOW_MS + hour * HOUR_MS)
    assert "e-1" not in graph.writes and "e-2" not in graph.writes
    assert connector.asked == ["ok-3"]


@pytest.mark.parametrize("why", ["should_stop", "deadline"])
async def test_a_stopped_run_takes_no_lane_entry_and_marks_nothing(redis, monkeypatch, why: str) -> None:
    """The stop and the time bound hold before the demand lane is taken and before each marking page, not only before reads."""
    from app.connectors.core.sync import version_time_runner as vtr

    graph = FakeGraph([_doc("old-1"), _pending("k-2", 2)])
    await note_version_time_demand([graph.records["k-2"]], redis=redis)
    kwargs: dict = {}
    if why == "should_stop":
        kwargs["should_stop"] = lambda: True
    else:
        monkeypatch.setattr(vtr, "RUN_TIME_LIMIT_S", -1.0)
    connector = FakeConnector()
    await vtr.run_version_times(connector, CONNECTOR, graph, redis=redis, now_ms=NOW_MS, **kwargs)
    assert connector.asked == [] and graph.writes == []
    assert "sourceVersionPendingAt" not in graph.records["old-1"]
    assert ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY not in graph.app and not graph.app.get(ConnectorStateKeys.VERSION_TIME_MARK_DONE)
    assert await redis.smembers(f"version_time:hot:{CONNECTOR}") == {"k-2"}


async def test_ids_taken_from_the_lane_go_back_when_the_run_stops_while_fetching(redis) -> None:
    """A stop that comes while the lane's ids are being fetched ends the fetch there: the ids not yet fetched go back to the
    lane (with its expiry), nothing is read, and the next run takes them first."""
    keys = [f"k-{i}" for i in range(1, 7)]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await note_version_time_demand([graph.records[k] for k in keys], redis=redis)
    fetched: list[str] = []
    real = graph.get_document

    async def counting(document_key: str, collection: str, *a: object, **k: object) -> dict | None:
        if collection == "records":
            fetched.append(document_key)
        return await real(document_key, collection, *a, **k)

    graph.get_document = counting
    connector = FakeConnector()
    await run_version_times(connector, CONNECTOR, graph, redis=redis, now_ms=NOW_MS, should_stop=lambda: len(fetched) >= 2)
    assert len(fetched) == 2 and connector.asked == []
    lane = f"version_time:hot:{CONNECTOR}"
    assert await redis.smembers(lane) == set(keys)   # fetched or not, none was read
    assert 0 < await redis.ttl(lane) <= 7 * 24 * 3600


LANE = f"version_time:hot:{CONNECTOR}"


async def _noted(redis, graph: FakeGraph, keys: list[str]) -> None:
    await note_version_time_demand([graph.records[k] for k in keys], redis=redis)


async def test_lane_ids_not_read_go_back_when_the_budget_is_spent(redis) -> None:
    """Another instance spent the credential's hour: nothing is read, and every id taken from the lane goes back."""
    from app.connectors.core.sync.version_time_runner import _Budget

    keys = ["k-1", "k-2", "k-3"]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await _noted(redis, graph, keys)
    await redis.set(_Budget(redis, "graph:t1:app1", NOW_MS).count_key, 5_000)
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert connector.asked == []
    assert await redis.smembers(LANE) == set(keys)


async def test_lane_ids_not_finished_go_back_after_a_throttle(redis) -> None:
    """The first read is throttled: it and the ids after it are not finished, so all go back; nothing else is read."""
    keys = ["k-1", "k-2", "k-3"]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await _noted(redis, graph, keys)
    connector = FakeConnector(answers={"k-1": VersionRead(VersionTimeState.PENDING, throttled=True)})
    await _run(connector, graph, redis)
    assert connector.asked == ["k-1"]
    assert await redis.smembers(LANE) == set(keys)


async def test_lane_ids_read_stay_out_and_the_rest_go_back_after_a_stop(redis) -> None:
    keys = ["k-1", "k-2", "k-3"]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await _noted(redis, graph, keys)
    connector = FakeConnector()
    await run_version_times(connector, CONNECTOR, graph, redis=redis, now_ms=NOW_MS, should_stop=lambda: len(connector.asked) >= 1)
    assert connector.asked == ["k-1"]
    assert await redis.smembers(LANE) == {"k-2", "k-3"}


class _StoreDown(Exception):
    pass


@pytest.mark.parametrize("failure", [_StoreDown, asyncio.CancelledError], ids=["fetch-fails", "cancelled"])
async def test_lane_ids_go_back_when_fetching_them_fails_or_is_cancelled(redis, failure: type[BaseException]) -> None:
    """The ids are taken from the lane before they are fetched: a graph failure or a cancel during the fetch puts every one back,
    the one being fetched and the ones not fetched yet."""
    keys = ["k-1", "k-2", "k-3"]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await _noted(redis, graph, keys)
    real = graph.get_document

    async def failing(document_key: str, collection: str, *a: object, **k: object) -> dict | None:
        if collection == "records" and document_key == "k-2":
            raise failure()
        return await real(document_key, collection, *a, **k)

    graph.get_document = failing
    connector = FakeConnector()
    if failure is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await _run(connector, graph, redis)
    else:
        assert await _run(connector, graph, redis) is None
    assert connector.asked == []
    assert await redis.smembers(LANE) == set(keys)


async def test_a_lane_id_whose_outcome_write_is_refused_keeps_its_place(redis) -> None:
    """The record moved to a new revision while it was read: the outcome is not stored, the record still owes a read, and its id
    goes back to the lane rather than waiting behind newer markers. The record read and stored leaves the lane."""
    keys = ["k-1", "k-2"]
    graph = FakeGraph([_pending(k, i) for i, k in enumerate(keys, 1)], app=_marked_done())
    await _noted(redis, graph, keys)
    graph.before_write["k-1"] = {"externalRevisionId": "r2"}
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert set(connector.asked) == {"k-1", "k-2"}
    assert "sourceVersionPendingAt" in graph.records["k-1"] and "sourceVersionPendingAt" not in graph.records["k-2"]
    assert await redis.smembers(LANE) == {"k-1"}


async def test_a_lane_id_whose_marker_clear_is_refused_keeps_its_place(redis) -> None:
    """A record with no revision to bind a read to has its marker cleared without a read; when another writer marks it again
    first, the clear is refused and the id stays in the lane for the next run to judge."""
    graph = FakeGraph([_pending("k-1", 1, rev=None)], app=_marked_done())
    await redis.sadd(LANE, "k-1")
    graph.before_write["k-1"] = {"sourceVersionPendingAt": 7}
    await _run(FakeConnector(), graph, redis)
    assert graph.records["k-1"]["sourceVersionPendingAt"] == 7
    assert await redis.smembers(LANE) == {"k-1"}


async def test_the_marking_scan_stops_between_records(redis, monkeypatch) -> None:
    """A stop during a marking page ends it at the record it reached; the cursor resumes after the last record handled."""
    graph = FakeGraph([_doc(f"old-{i}") for i in range(1, 6)])
    marked: list[str] = []
    real = graph.update_node_fields_if_match

    async def counting(key: str, *a: object, **k: object) -> bool:
        marked.append(key)
        return await real(key, *a, **k)

    graph.update_node_fields_if_match = counting
    await run_version_times(FakeConnector(), CONNECTOR, graph, redis=redis, now_ms=NOW_MS, should_stop=lambda: len(marked) >= 2)
    assert marked == ["old-1", "old-2"]
    assert graph.app[ConnectorStateKeys.VERSION_TIME_MARK_AFTER_KEY] == "old-2"


async def test_a_throttle_seen_by_another_instance_stops_this_one(redis) -> None:
    """Instances on one credential share its stop: a stop set while this run reads ends it before its next read."""
    from app.connectors.core.sync.version_time_runner import _Budget

    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 5)], app=_marked_done())
    stop_key = _Budget(redis, "graph:t1:app1", NOW_MS).stop_key

    class StopsAfterFirst(FakeConnector):
        async def read_version_time(self, record_doc: dict) -> VersionRead:
            await redis.set(stop_key, "1")      # another instance on this credential was throttled meanwhile
            return await super().read_version_time(record_doc)

    connector = StopsAfterFirst()
    await _run(connector, graph, redis)
    assert len(connector.asked) == 1


async def test_a_stop_during_the_budget_call_starts_no_read_and_spends_nothing(redis) -> None:
    from app.connectors.core.sync.version_time_runner import _Budget

    graph = FakeGraph([_pending("k-1", 1)], app=_marked_done())
    stopped = {"now": False}
    real_take = _Budget.take

    async def take_then_stop(self: _Budget, limit: int) -> bool:
        ok = await real_take(self, limit)
        stopped["now"] = True                  # the lease is lost while the budget call was awaited
        return ok

    connector = FakeConnector()
    import unittest.mock as um

    with um.patch.object(_Budget, "take", take_then_stop):
        await run_version_times(connector, CONNECTOR, graph, redis=redis, now_ms=NOW_MS, should_stop=lambda: stopped["now"])
    assert connector.asked == []
    assert int(await redis.get(_Budget(redis, "graph:t1:app1", NOW_MS).count_key) or 0) == 0


async def test_a_run_that_crosses_the_hour_spends_the_new_hours_budget(redis, monkeypatch) -> None:
    from app.connectors.core.sync import version_time_runner as vtr

    graph = FakeGraph([_pending(f"k-{i}", i) for i in range(1, 3)], app=_marked_done())
    clock = {"t": 1000.0}
    monkeypatch.setattr(vtr.time, "monotonic", lambda: clock["t"])

    class LongRead(FakeConnector):
        async def read_version_time(self, record_doc: dict) -> VersionRead:
            clock["t"] += 3600                 # the first read ends in the next hour
            return await super().read_version_time(record_doc)

    monkeypatch.setattr(vtr, "RUN_TIME_LIMIT_S", 10_000.0)
    await _run(LongRead(), graph, redis)
    budget = vtr._Budget(redis, "graph:t1:app1", NOW_MS)
    later = vtr._Budget(redis, "graph:t1:app1", NOW_MS + HOUR_MS)
    assert int(await redis.get(budget.count_key)) == 1 and int(await redis.get(later.count_key)) == 1


async def test_lane_and_budget_keys_carry_the_redis_namespace(redis) -> None:
    from app.connectors.core.base.version_time import drop_version_time_demand
    from app.connectors.core.sync.version_time_runner import _Budget

    graph = FakeGraph([_pending("k-1", 1)], app=_marked_done())
    await note_version_time_demand([graph.records["k-1"]], redis=redis, namespace="ns")
    assert await redis.smembers(f"ns:{LANE}") == {"k-1"} and not await redis.exists(LANE)
    connector = FakeConnector()
    await run_version_times(connector, CONNECTOR, graph, redis=redis, namespace="ns", now_ms=NOW_MS)
    assert connector.asked == ["k-1"]
    assert await redis.exists(f"ns:{_Budget(redis, 'graph:t1:app1', NOW_MS).count_key}")
    await note_version_time_demand([{**graph.records["k-1"], "sourceVersionPendingAt": 9}], redis=redis, namespace="ns")
    await drop_version_time_demand([CONNECTOR], redis=redis, namespace="ns")
    assert not await redis.exists(f"ns:{LANE}")


class _ExpireFails(fakeredis.aioredis.FakeRedis):
    """A Redis whose separate EXPIRE call fails (a dropped connection between two commands)."""

    async def expire(self, *a: object, **k: object) -> bool:
        raise ConnectionError("lost between the two commands")


async def test_a_lane_entry_never_outlives_the_lanes_expiry() -> None:
    """Membership and expiry are written as one: no lane is left without its TTL, whether noted or given back."""
    redis = _ExpireFails(decode_responses=True)
    graph = FakeGraph([_pending("k-1", 1), _pending("k-2", 2)], app=_marked_done())
    await note_version_time_demand([graph.records["k-1"]], redis=redis)
    assert await redis.smembers(LANE) == {"k-1"} and 0 < await redis.ttl(LANE) <= 7 * 24 * 3600
    await redis.delete(LANE)
    await note_version_time_demand([graph.records["k-2"]], redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.connectors.core.sync.version_time_runner import _restore_demand

    await _restore_demand(redis, LANE, {"k-2"})
    assert await redis.smembers(LANE) == {"k-2"} and 0 < await redis.ttl(LANE) <= 7 * 24 * 3600


async def test_a_record_restored_before_its_marker_is_cleared_keeps_it(redis) -> None:
    """The page saw the record in the trash; it is restored (with its marker, as the restore leaves it) before the clear lands:
    the clear is refused, so the record is still read and not dropped from the reads until a rolling scan marks it again."""
    graph = FakeGraph([_pending("t-1", 1, isDeleted=True)], app=_marked_done())
    graph.before_write["t-1"] = {"isDeleted": False}
    await _run(FakeConnector(), graph, redis)
    assert graph.records["t-1"].get("sourceVersionPendingAt") == 1


async def test_a_record_given_a_revision_before_its_marker_is_cleared_keeps_it(redis) -> None:
    graph = FakeGraph([_pending("n-1", 1, rev="")], app=_marked_done())
    graph.before_write["n-1"] = {"externalRevisionId": "r2"}
    connector = FakeConnector()
    await _run(connector, graph, redis)
    assert graph.records["n-1"].get("sourceVersionPendingAt") == 1
    assert connector.asked == []


async def test_a_throttle_stored_during_the_budget_call_starts_no_read(redis) -> None:
    """Another instance is throttled while this one takes its read: the stop is seen before the read starts, and the read
    taken is given back."""
    import unittest.mock as um

    from app.connectors.core.sync.version_time_runner import _Budget

    graph = FakeGraph([_pending("k-1", 1)], app=_marked_done())
    real_take = _Budget.take

    async def take_then_throttle(self: _Budget, limit: int) -> str | None:
        key = await real_take(self, limit)
        await redis.set(self.stop_key, "1")
        return key

    connector = FakeConnector()
    with um.patch.object(_Budget, "take", take_then_throttle):
        await _run(connector, graph, redis)
    assert connector.asked == []
    assert int(await redis.get(_Budget(redis, "graph:t1:app1", NOW_MS).count_key) or 0) == 0


async def test_a_read_is_cut_at_the_end_of_the_run(redis, monkeypatch) -> None:
    """A read started just before RUN_TIME_LIMIT_S waits only what is left of the run, not the whole per-read limit; the
    record stays owed and keeps its place in the lane."""
    from app.connectors.core.sync import version_time_runner as vtr

    monkeypatch.setattr(vtr, "RUN_TIME_LIMIT_S", 0.2)
    graph = FakeGraph([_pending("k-1", 1)], app=_marked_done())
    await note_version_time_demand([graph.records["k-1"]], redis=redis)

    class Hangs(FakeConnector):
        async def read_version_time(self, record_doc: dict) -> VersionRead:
            self.asked.append(record_doc["_key"])
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    connector = Hangs()
    await asyncio.wait_for(_run(connector, graph, redis), 5)
    assert connector.asked == ["k-1"]
    assert graph.records["k-1"]["sourceVersionPendingAt"] == 1
    assert await redis.smembers(LANE) == {"k-1"}


class _Hangs(fakeredis.aioredis.FakeRedis):
    """A Redis that takes the call and never answers."""

    def register_script(self, script: str):  # noqa: ANN202
        async def call(*_a: object, **_k: object) -> object:
            await asyncio.Event().wait()

        return call


async def test_a_demand_note_waits_only_a_moment_on_a_redis_that_does_not_answer(monkeypatch) -> None:
    """The note sits beside the record details and a chat answer: a Redis that does not answer costs that request at most
    DEMAND_NOTE_TIMEOUT_S, and the notes after it skip Redis for a while instead of each waiting again."""
    from app.connectors.core.base import version_time as vt

    monkeypatch.setattr(vt, "DEMAND_NOTE_TIMEOUT_S", 0.05, raising=False)
    graph = FakeGraph([_pending("k-1", 1)], app=_marked_done())
    await asyncio.wait_for(note_version_time_demand([graph.records["k-1"]], redis=_Hangs(decode_responses=True)), 2)

    hanging = _Hangs(decode_responses=True)
    asked: list[int] = []

    def client() -> tuple[object, str]:
        asked.append(1)
        return hanging, ""

    monkeypatch.setattr(vt, "_note_redis", client, raising=False)
    monkeypatch.setattr(vt, "_redis", client)
    monkeypatch.setattr(vt, "_note_outage", [], raising=False)
    for _ in range(3):
        await asyncio.wait_for(note_version_time_demand([graph.records["k-1"]]), 2)
    assert asked == [1]


class OrgGraph(FakeGraph):
    """Names the bound org at each read of the connector's records, as the PostgreSQL store does: with none bound, or a system scope, it raises."""

    def __init__(self, records: list[dict], app: dict | None = None) -> None:
        super().__init__(records, app)
        self.read_for: list[tuple[str, str]] = []

    async def page_records_for_version_time(self, *a: object, **k: object) -> list[dict]:
        self.read_for.append(("scan", current_org_id()))
        return await super().page_records_for_version_time(*a, **k)

    async def get_version_time_pending_page(self, *a: object, **k: object) -> list[dict]:
        self.read_for.append(("page", current_org_id()))
        return await super().get_version_time_pending_page(*a, **k)

    async def count_version_time_pending(self, *a: object, **k: object) -> int:
        self.read_for.append(("count", current_org_id()))
        return await super().count_version_time_pending(*a, **k)


async def test_a_run_started_as_a_sync_task_reads_for_the_org_that_started_it(redis) -> None:
    graph = OrgGraph([_pending("a-1", 1)])
    with for_org("org-1", job="test.sync"):
        task = await SyncTaskManager().start_if_idle(CONNECTOR, _run(FakeConnector(), graph, redis))
    assert task is not None
    out = await task      # after the scope that started it has ended
    assert out is not None and out["pending"] == 0
    assert {read for read, _ in graph.read_for} == {"scan", "page", "count"} and {org for _, org in graph.read_for} == {"org-1"}


async def test_a_run_with_no_org_reads_nothing_and_answers_nothing(redis) -> None:
    connector, graph = FakeConnector(), OrgGraph([_pending("a-1", 1)])
    assert await _run(connector, graph, redis) is None
    with system("test.no-org"):
        assert await _run(connector, graph, redis) is None
    assert graph.read_for == [] and connector.asked == [] and graph.writes == []
