"""The sweep that re-indexes COMPLETED records whose virtual record has no vector points left (as a delete that raced a
duplicate attach could leave them): nothing else notices such a record, so it stays listed but is never found by search.

The probe is the real ``IndexingPipeline`` over the in-memory vector store; the graph and the key-value store are dicts.
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.config.configuration_service import ConfigStoreUnavailable
from app.config.constants.arangodb import CollectionNames, EventTypes
from app.core.org_context import for_org
from app.modules.indexing import points_repair, vrid_guard
from app.modules.indexing import run as run_mod
from app.modules.indexing.points_repair import (
    RepairResult,
    RepairSettings,
    repair_completed_without_points,
    state_key,
)
from app.modules.indexing.run import IndexingPipeline
from app.modules.transformers.vectorstore import VectorStore
from app.services.principal_lifecycle.purge_results import org_requested_key
from app.services.vector_db.models import CollectionConfig, VectorPoint
from tests.support.config_double import bridge_cas_class
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.log_capture import logged_line
from tests.support.vector_db import make_collection_registry
from tests.support.vrid_race_world import DUP, TWIN, V, World, bind_leases

ORG = "org-1"
COLL = "records"
CONN, CONN_2 = "conn-a", "conn-b"
NOW = 10_000_000
HOUR_MS = 3_600_000


class Graph:
    def __init__(self, records: dict[str, dict[str, Any]] | None = None) -> None:
        self.records: dict[str, dict[str, Any]] = records if records is not None else {}
        self.apps: list[dict[str, Any]] = [{"_key": CONN, "status": "ACTIVE"}]
        self.pages: list[dict[str, Any]] = []
        self.cas: list[tuple[list[str], str, str]] = []
        self.org: dict[str, Any] | None = {"_key": ORG, "isActive": True}

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, raise_on_error: bool = False) -> list[dict[str, Any]]:
        return [dict(a) for a in self.apps]

    async def get_documents_paginated(
        self, collection: str, skip: int = 0, limit: int = 50, filters: dict[str, Any] | None = None,
        sort_field: str | None = None, after_key: str | None = None, **_k: object,
    ) -> list[dict[str, Any]]:
        assert collection == CollectionNames.RECORDS.value and sort_field == "_key"
        self.pages.append({"filters": dict(filters or {}), "after_key": after_key, "limit": limit})
        rows = sorted(
            (r for r in self.records.values() if all(r.get(k) == v for k, v in (filters or {}).items())),
            key=lambda r: r["_key"],
        )
        return [dict(r) for r in rows if after_key is None or r["_key"] > after_key][:limit]

    async def get_document(self, key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any] | None:
        if collection == CollectionNames.RECORDS.value:
            return dict(self.records[key]) if key in self.records else None
        if collection == CollectionNames.ORGS.value:
            return dict(self.org) if self.org is not None and key == ORG else None
        return None

    async def compare_and_set_indexing_status(self, record_ids: list[str], expected: str, new_status: str, **_k: object) -> list[str]:
        self.cas.append((list(record_ids), expected, new_status))
        done = []
        for key in record_ids:
            if self.records.get(key, {}).get("indexingStatus") == expected:
                self.records[key]["indexingStatus"] = new_status
                done.append(key)
        return done

    async def _create_reindex_event_payload(self, record: dict[str, Any], _file: object) -> dict[str, Any]:
        return {"recordId": record["_key"], "orgId": record.get("orgId")}


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class KV:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.refuse_writes = False

    async def get_config(self, key: str, default: Any = None, **_k: object) -> Any:  # noqa: ANN401
        return self.data.get(key, default)

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        if self.refuse_writes:  # the bridged update_config raises ConfigStoreUnavailable on it, as the real store does
            return False
        self.data[key] = value
        return True


def record(key: str, vrid: str, **over: Any) -> dict[str, Any]:  # noqa: ANN401
    row = {
        "_key": key, "orgId": ORG, "connectorId": CONN, "indexingStatus": "COMPLETED", "hasIndexedCopy": True,
        "virtualRecordId": vrid, "recordType": "WEBPAGE", "lastIndexTimestamp": NOW - HOUR_MS, "contentRev": "rev-1",
    }
    row.update(over)
    return row


class Sweep:
    def __init__(self, db: InMemoryVectorDBService) -> None:
        self.db = db
        self.graph = Graph()
        self.kv = KV()
        self.published: list[dict[str, Any]] = []
        self.rebuilding = False
        self.rebuild_checks = 0
        self.pipeline = IndexingPipeline(
            logger=logging.getLogger("repair"),
            config_service=AsyncMock(),
            graph_provider=self.graph,
            collection_registry=make_collection_registry(COLL),
            vector_db_service=db,
        )

    async def points(self, vrid: str, n: int = 2) -> None:
        await self.db.upsert_points(COLL, [
            VectorPoint(id=f"{vrid}-{i}", dense_vector=[1.0, 0.0], payload={"metadata": {"orgId": ORG, "virtualRecordId": vrid}})
            for i in range(n)
        ])

    async def publish(self, topic: str, event: dict[str, Any]) -> bool:
        self.published.append({"topic": topic, **event})
        return True

    async def _rebuild_running(self) -> bool:
        self.rebuild_checks += 1
        return self.rebuilding

    async def run(self, now: int = NOW, **settings: Any) -> RepairResult | None:  # noqa: ANN401
        base = {"grace_ms": 0, "interval_s": 3600.0}
        base.update(settings)
        with for_org(ORG, job="t"):
            return await repair_completed_without_points(
                org_id=ORG, graph_provider=self.graph, pipeline=self.pipeline, publish=self.publish,
                config_service=self.kv, logger=logging.getLogger("repair"), settings=RepairSettings(**base),
                rebuild_running=self._rebuild_running, now_ms=now,
            )

    def state(self) -> dict[str, Any]:
        return self.kv.data[state_key(ORG)]

    def published_keys(self) -> list[str]:
        return [e["payload"]["recordId"] for e in self.published]


@pytest.fixture(autouse=True)
def _fresh_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(points_repair, "_unsaved_reported", {})
    monkeypatch.setattr(VectorStore, "vrid_leases", None)


@pytest_asyncio.fixture
async def sweep() -> Sweep:
    db = InMemoryVectorDBService()
    await db.create_collection(COLL, CollectionConfig(embedding_size=2))
    return Sweep(db)


async def test_requeues_completed_record_without_points(sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = bind_leases(monkeypatch, "distributed")
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.graph.records["r2"] = record("r2", "v2")
    await sweep.points("v2")

    result = await sweep.run()

    assert result is not None and (result.scanned, result.missing, result.requeued) == (2, 1, 1)
    assert len(sweep.published) == 1
    event = sweep.published[0]
    assert event["topic"] == "record-events"
    assert event["eventType"] == EventTypes.NEW_RECORD.value
    assert event["payload"] == {"recordId": "r1", "orgId": ORG, "forceReindex": True, "refreshPaidOutputs": False}
    assert sweep.graph.cas == [(["r1"], "COMPLETED", "QUEUED")]
    assert sweep.graph.records["r1"]["indexingStatus"] == "QUEUED"
    assert sweep.state()["tried"] == {"r1": "rev-1"}
    assert "record:vrid:org-1:v1" in fake.acquired, "the re-probe and publish ran under the virtual record's guard"
    assert fake.owner == {}


async def test_dry_run_publishes_nothing(sweep: Sweep, caplog: pytest.LogCaptureFixture) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")

    with caplog.at_level(logging.INFO, logger="repair"):
        result = await sweep.run(mode="dry_run")

    assert result is not None and result.missing == 1 and result.requeued == 0
    assert sweep.published == [] and sweep.graph.cas == []
    assert sweep.graph.records["r1"]["indexingStatus"] == "COMPLETED"
    assert "points_repair.would_requeue: record r1" in caplog.text
    state = sweep.state()
    assert state["lastRunAt"] == NOW and state["connectorId"] == CONN and state["tried"] == {}


async def test_off_touches_nothing(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")

    assert await sweep.run(mode="off") is None

    assert sweep.graph.pages == [] and sweep.published == [] and sweep.kv.data == {}


async def test_unreadable_collection_counts_as_present(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.pipeline._mark_surviving_vrids = AsyncMock(side_effect=RuntimeError("collection unreadable"))

    result = await sweep.run()

    assert result is not None and result.missing == 0
    assert sweep.published == [] and sweep.graph.cas == []


async def test_a_collection_listing_that_fails_fails_the_pass(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.pipeline.collection_locator.all_collections = AsyncMock(side_effect=RuntimeError("manifest down"))

    with pytest.raises(RuntimeError):
        await sweep.run()

    assert sweep.published == []
    assert sweep.state()["lastRunAt"] == NOW, "the cursor is saved on a failure part-way too"


@pytest.mark.parametrize(("label", "over"), [
    ("indexed within the grace window", {"lastIndexTimestamp": NOW - 1_000}),
    ("never indexed at a known time", {"lastIndexTimestamp": None}),
    ("placeholder", {"isPlaceholder": True}),
    ("folder", {"mimeType": "application/vnd.folder"}),
    ("not a file", {"isFile": False}),
    ("mid-swap", {"pendingVirtualRecordId": "v-new"}),
    ("in the trash", {"isDeleted": True}),
    ("no indexed copy", {"hasIndexedCopy": False}),
    ("a repo's translation catalog, given no points", {
        "connectorName": "LOCAL REPOSITORY", "recordType": "FILE", "recordName": "django.po",
        "externalRecordId": "django/conf/locale/de/LC_MESSAGES/django.po"}),
])
async def test_skips_recent_placeholder_pending_and_deleting_connector(sweep: Sweep, label: str, over: dict[str, Any]) -> None:
    sweep.graph.records["r1"] = record("r1", "v1", **over)

    result = await sweep.run(grace_ms=60_000)

    assert result is not None and result.missing == 0, label
    assert sweep.published == [], label


async def test_a_deleting_connector_is_not_scanned(sweep: Sweep) -> None:
    sweep.graph.apps = [{"_key": CONN, "status": "DELETING"}, {"_key": CONN_2, "status": "ACTIVE"}]
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.graph.records["r2"] = record("r2", "v2", connectorId=CONN_2)

    await sweep.run()

    assert {p["filters"]["connectorId"] for p in sweep.graph.pages} == {CONN_2}
    assert sweep.published_keys() == ["r2"]


async def test_one_attempt_per_content_rev(sweep: Sweep, caplog: pytest.LogCaptureFixture) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    assert (await sweep.run()).requeued == 1
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"  # the re-index ran and again wrote no points

    with caplog.at_level(logging.WARNING, logger="repair"):
        second = await sweep.run(now=NOW + HOUR_MS)
        third = await sweep.run(now=NOW + 2 * HOUR_MS)  # each run reads its memory from the store, as after a restart

    assert (second.given_up, second.requeued) == (1, 0)
    assert (third.given_up, third.requeued) == (1, 0)
    assert sweep.published_keys() == ["r1"]
    # Reported once, one record's content: not an alert.
    logged_line(caplog.records, logging.WARNING, "points_repair.given_up: record r1")
    assert not [rec for rec in caplog.records if "points_repair.given_up: record r1" in rec.getMessage() and rec.levelno != logging.WARNING]
    assert sweep.state()["reported"] == {"r1": "rev-1"}

    sweep.graph.records["r1"]["contentRev"] = "rev-2"
    fourth = await sweep.run(now=NOW + 3 * HOUR_MS)
    assert fourth.requeued == 1 and sweep.published_keys() == ["r1", "r1"]
    assert sweep.state()["tried"] == {"r1": "rev-2"} and sweep.state()["reported"] == {}


async def test_a_record_that_got_its_points_back_is_forgotten(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run()
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"
    await sweep.points("v1")

    await sweep.run(now=NOW + HOUR_MS)

    assert sweep.state()["tried"] == {}, "a later loss of its points is a new case"


async def test_budget_and_cursor_resume(sweep: Sweep) -> None:
    for i in range(1, 6):
        sweep.graph.records[f"r{i}"] = record(f"r{i}", f"v{i}")

    first = await sweep.run(max_requeues=2)

    assert (first.requeued, first.skipped_budget) == (2, 3)
    assert sweep.published_keys() == ["r1", "r2"]
    assert sweep.state()["afterKey"] == "r2" and sweep.state()["connectorId"] == CONN

    second = await sweep.run(now=NOW + HOUR_MS, max_requeues=2)

    assert sweep.graph.pages[-1]["after_key"] == "r2"
    assert (second.requeued, second.skipped_budget) == (2, 1)
    assert sweep.published_keys() == ["r1", "r2", "r3", "r4"]


async def test_pages_bound_the_scan_and_the_cursor_wraps_around(sweep: Sweep) -> None:
    sweep.graph.apps = [{"_key": CONN, "status": "ACTIVE"}, {"_key": CONN_2, "status": "ACTIVE"}]
    for i in range(1, 4):
        sweep.graph.records[f"a{i}"] = record(f"a{i}", f"va{i}")
    sweep.graph.records["b1"] = record("b1", "vb1", connectorId=CONN_2)
    for key in ("va1", "va2", "va3", "vb1"):
        await sweep.points(key)

    first = await sweep.run(page_size=2, max_pages=1)
    assert first.scanned == 2 and sweep.state()["afterKey"] == "a2"

    await sweep.run(now=NOW + HOUR_MS, page_size=2, max_pages=2)
    assert [p["filters"]["connectorId"] for p in sweep.graph.pages[-2:]] == [CONN, CONN_2]
    assert sweep.state()["connectorId"] == CONN and sweep.state()["afterKey"] is None, "back to the first connector"


async def test_not_run_again_before_the_interval(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run(mode="dry_run")

    assert await sweep.run(now=NOW + 60_000) is None
    assert len(sweep.graph.pages) == 1


async def test_skipped_while_rebuild_running(sweep: Sweep, caplog: pytest.LogCaptureFixture) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.rebuilding = True

    with caplog.at_level(logging.INFO, logger="repair"):
        assert await sweep.run() is None

    assert sweep.graph.pages == [] and sweep.published == []
    assert "points repair skipped: rebuild in progress" in caplog.text


async def test_one_holder_per_vrid(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.graph.records["r2"] = record("r2", "v1")

    result = await sweep.run()

    assert result.requeued == 1 and result.probed_vrids == 1
    assert sweep.published_keys() == ["r1"]


async def test_points_back_by_the_time_the_guard_is_held_are_left_alone(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    real = sweep.pipeline.virtual_records_without_points
    calls = 0

    async def probe(vrids: list[str]) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            await sweep.points("v1")
        return await real(vrids)

    sweep.pipeline.virtual_records_without_points = probe

    result = await sweep.run()

    assert calls == 2 and result.requeued == 0
    assert sweep.published == [] and sweep.graph.cas == []


@pytest.mark.parametrize("label", ["deleted", "erase requested", "org node gone"])
async def test_a_deleted_or_erasing_org_is_left_alone_and_its_key_not_written(sweep: Sweep, label: str) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    if label == "deleted":
        sweep.graph.org = {"_key": ORG, "isActive": False}
    elif label == "erase requested":
        sweep.kv.data[org_requested_key(ORG)] = {"at": NOW}
    else:
        sweep.graph.org = None

    assert await sweep.run() is None
    assert state_key(ORG) not in sweep.kv.data
    assert sweep.published == [] and sweep.graph.cas == [] and sweep.graph.pages == []


async def test_a_deleted_org_is_skipped_before_the_rebuild_check(sweep: Sweep) -> None:
    # The rebuild check opens a key-value store connection; a deleted org must not cost one on every pass.
    sweep.graph.org = {"_key": ORG, "isActive": False}
    sweep.rebuilding = True

    assert await sweep.run() is None
    assert await sweep.run() is None
    assert sweep.rebuild_checks == 0


async def test_the_recovery_pass_skips_listed_deleted_orgs_without_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.indexing_main as indexing_main

    graph, kv = AsyncMock(), AsyncMock()
    container = type("Container", (), {"config_service": staticmethod(lambda: kv)})()
    calls: list[str] = []

    async def repair(*, org_id: str, **_k: object) -> RepairResult:
        calls.append(org_id)
        return RepairResult(requeued=1)

    rebuild_check = AsyncMock(return_value=False)
    monkeypatch.setattr(indexing_main, "repair_completed_without_points", repair)
    monkeypatch.setattr(indexing_main, "vector_rebuild_running", rebuild_check)

    requeued = await indexing_main._repair_records_without_points(
        app_container=container, graph_provider=graph, pipeline=AsyncMock(), producer=AsyncMock(),
        run_coordination=AsyncMock(), org_ids=["gone", ORG], deleted_orgs={"gone"}, logger=logging.getLogger("repair"),
    )

    assert calls == [ORG] and requeued == 1
    assert graph.mock_calls == [] and kv.mock_calls == [] and rebuild_check.await_count == 0


async def _pass_over(monkeypatch: pytest.MonkeyPatch, org_ids: list[str], rebuild_check: AsyncMock) -> list[str]:
    """One recovery pass in which every org is due and asks whether a rebuild is running; returns the orgs that failed."""
    import app.indexing_main as indexing_main

    container = type("Container", (), {"config_service": staticmethod(AsyncMock)})()
    failed: list[str] = []

    async def repair(*, rebuild_running: Any, **_k: object) -> RepairResult:  # noqa: ANN401
        await rebuild_running()
        return RepairResult()

    monkeypatch.setattr(indexing_main, "repair_completed_without_points", repair)
    monkeypatch.setattr(indexing_main, "vector_rebuild_running", rebuild_check)
    monkeypatch.setattr(indexing_main, "_org_pass_failed", lambda _l, _j, org_id, _e: failed.append(org_id))
    await indexing_main._repair_records_without_points(
        app_container=container, graph_provider=AsyncMock(), pipeline=AsyncMock(), producer=AsyncMock(),
        run_coordination=AsyncMock(), org_ids=org_ids, deleted_orgs=set(), logger=logging.getLogger("repair"),
    )
    return failed


async def test_the_recovery_pass_checks_for_a_rebuild_once_for_every_org(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each check builds a TLS cluster client; one per org exhausted the service's memory on an install with thousands of orgs.
    rebuild_check = AsyncMock(return_value=False)

    assert await _pass_over(monkeypatch, [f"org-{n}" for n in range(50)], rebuild_check) == []
    assert rebuild_check.await_count == 1


async def test_a_failed_rebuild_check_is_tried_again_for_the_next_org(monkeypatch: pytest.MonkeyPatch) -> None:
    rebuild_check = AsyncMock(side_effect=[ConnectionError("store down"), False])

    assert await _pass_over(monkeypatch, ["org-a", "org-b", "org-c"], rebuild_check) == ["org-a"]
    assert rebuild_check.await_count == 2


def test_the_default_interval_is_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POINTS_REPAIR_INTERVAL_SECONDS", raising=False)

    assert RepairSettings.from_env().interval_s == RepairSettings().interval_s == 86_400.0


async def test_a_record_changed_since_the_page_was_read_is_left_alone(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    real = sweep.graph.get_document

    async def changed(key: str, collection: str, *a: object, **k: object) -> dict[str, Any] | None:
        doc = await real(key, collection, *a, **k)
        return {**doc, "contentRev": "rev-2"} if doc else doc

    sweep.graph.get_document = changed

    result = await sweep.run()

    assert result.requeued == 0 and sweep.published == []


async def test_a_busy_guard_skips_the_record_for_this_pass(sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = bind_leases(monkeypatch, "distributed")
    fake.owner["record:vrid:org-1:v1"] = "an attach"
    monkeypatch.setattr(vrid_guard.messaging_env, "record_lease_wait_seconds", 0.05)
    sweep.graph.records["r1"] = record("r1", "v1")

    result = await sweep.run()

    assert result.requeued == 0 and sweep.published == []
    assert sweep.state()["tried"] == {}


async def test_a_failed_publish_raises_and_leaves_the_record_completed(sweep: Sweep) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    sweep.publish = AsyncMock(return_value=False)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await sweep.run()

    assert sweep.graph.records["r1"]["indexingStatus"] == "COMPLETED"
    assert sweep.state()["tried"] == {}


# ---------------------------------------------------------------- a record a race left behind


async def test_the_sweep_requeues_the_duplicate_an_unguarded_delete_stranded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delete as it ran before the guard: the duplicate is COMPLETED on a virtual record whose points the twin's
    delete removed. The sweep is what finds it again."""
    import asyncio

    from app.modules.indexing.vrid_guard import GuardedBatch

    bind_leases(monkeypatch, "local")

    @contextlib.asynccontextmanager
    async def no_guard(*_a: object, **_k: object):  # noqa: ANN202
        yield None

    @contextlib.asynccontextmanager
    async def no_batch_guard(_owner: str, org_id: str, ids: list[str]):  # noqa: ANN202
        yield GuardedBatch(org_id, list(ids), [], None, {})

    monkeypatch.setattr("app.events.events.guard_virtual_record", no_guard)
    monkeypatch.setattr(run_mod, "guard_virtual_record", no_guard)
    monkeypatch.setattr(run_mod, "guard_virtual_records", no_batch_guard)

    world = World(InMemoryVectorDBService())
    await world.seed()
    monkeypatch.setattr(run_mod, "_rewrite_or_delete_virtual_record", world.rewrite_or_delete)
    reached, go_attach = world.gates.arm("dedup.reread")
    attach = asyncio.ensure_future(world.attach())
    await asyncio.wait_for(reached.wait(), 5)
    world.graph.records.pop(TWIN)
    reached, go_delete = world.gates.arm("points.delete")
    delete = asyncio.ensure_future(world.delete_twin())
    await asyncio.wait_for(reached.wait(), 5)
    go_attach.set()
    await attach
    go_delete.set()
    await delete
    assert world.stranded() == [DUP]

    sweep = Sweep(world.db)
    sweep.pipeline = world.pipeline
    sweep.graph = Graph(world.graph.records)
    sweep.graph.apps = [{"_key": world.dup()["connectorId"], "status": "ACTIVE"}]
    result = await sweep.run(now=world.dup()["lastIndexTimestamp"] + 1)

    assert result.requeued == 1
    assert sweep.published_keys() == [DUP]
    assert sweep.published[0]["payload"]["forceReindex"] is True
    assert world.dup()["indexingStatus"] == "QUEUED" and world.dup()["virtualRecordId"] == V


async def test_a_report_whose_state_write_failed_is_not_repeated(sweep: Sweep, caplog: pytest.LogCaptureFixture) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run()
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"  # the re-index ran and again wrote no points

    with caplog.at_level(logging.WARNING, logger="repair"):
        sweep.kv.refuse_writes = True
        with pytest.raises(ConfigStoreUnavailable):
            await sweep.run(now=NOW + HOUR_MS)  # reported; its state write fails
        sweep.kv.refuse_writes = False
        await sweep.run(now=NOW + 2 * HOUR_MS)  # not reported again; this save lands

    assert len([r for r in caplog.records if "points_repair.given_up: record r1" in r.getMessage()]) == 1
    assert sweep.state()["reported"] == {"r1": "rev-1"}


async def test_a_pass_that_gives_up_on_many_records_alerts_once(sweep: Sweep, caplog: pytest.LogCaptureFixture) -> None:
    for n in range(3):
        sweep.graph.records[f"r{n}"] = record(f"r{n}", f"v{n}")
    await sweep.run(alert_given_up=3)
    for n in range(3):
        sweep.graph.records[f"r{n}"]["indexingStatus"] = "COMPLETED"  # every re-index wrote no points: a store loss

    with caplog.at_level(logging.WARNING, logger="repair"):
        first = await sweep.run(now=NOW + HOUR_MS, alert_given_up=3)
        await sweep.run(now=NOW + 2 * HOUR_MS, alert_given_up=3)

    assert first is not None and first.newly_given_up == 3
    surges = [r for r in caplog.records if r.getMessage().startswith("points_repair.given_up_surge")]
    assert [r.levelno for r in surges] == [logging.ERROR], "one alert for the pass that found them, none for the next"


async def test_an_unsaved_report_does_not_hide_a_newer_revision_another_replica_tried(
    sweep: Sweep, caplog: pytest.LogCaptureFixture,
) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run()
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"
    sweep.kv.refuse_writes = True
    with pytest.raises(ConfigStoreUnavailable):
        await sweep.run(now=NOW + HOUR_MS)  # this replica reports rev-1; its state write fails
    sweep.kv.refuse_writes = False

    # Meanwhile another replica, holding the lease, requeued the record's new revision and saved that it tried it.
    sweep.graph.records["r1"]["contentRev"] = "rev-2"
    sweep.kv.data[state_key(ORG)] = {**sweep.state(), "tried": {"r1": "rev-2"}, "reported": {}}

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="repair"):
        again = await sweep.run(now=NOW + 2 * HOUR_MS)  # rev-2 also indexed to no points

    assert again.newly_given_up == 1
    logged_line(caplog.records, logging.WARNING, "points_repair.given_up: record r1")
    assert sweep.state()["reported"] == {"r1": "rev-2"}


async def test_an_unsaved_report_does_not_replace_a_stored_one_for_a_newer_revision(
    sweep: Sweep, caplog: pytest.LogCaptureFixture,
) -> None:
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run()
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"
    sweep.kv.refuse_writes = True
    with pytest.raises(ConfigStoreUnavailable):
        await sweep.run(now=NOW + HOUR_MS)  # this replica reports rev-1; its state write fails
    sweep.kv.refuse_writes = False

    # Meanwhile another replica tried rev-2, found it still without points, reported it and saved that.
    sweep.graph.records["r1"]["contentRev"] = "rev-2"
    sweep.kv.data[state_key(ORG)] = {**sweep.state(), "tried": {"r1": "rev-2"}, "reported": {"r1": "rev-2"}}

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="repair"):
        again = await sweep.run(now=NOW + 2 * HOUR_MS)

    assert again.newly_given_up == 0
    assert not [r for r in caplog.records if "points_repair.given_up" in r.getMessage()]
    assert sweep.state()["reported"] == {"r1": "rev-2"}


async def test_a_save_keeps_the_reports_an_overlapping_pass_saved(sweep: Sweep) -> None:
    # Without a concurrency manager two passes can overlap: the one saving last must not drop the other's reports.
    sweep.kv.data[state_key(ORG)] = {
        "tried": {"r1": "rev-1", "r2": "rev-1", "r3": "rev-1"}, "reported": {"r2": "rev-1", "r3": "rev-0"},
    }
    await points_repair._save(
        sweep.kv, ORG, CONN, None, NOW, {"r1": "rev-1", "r2": "rev-1", "r3": "rev-1"}, {"r1": "rev-1"},
    )
    # r3's stored marker named an older revision than the one tried, so it no longer counts.
    assert sweep.state()["reported"] == {"r1": "rev-1", "r2": "rev-1"}


async def test_a_pass_that_fails_after_its_give_ups_still_alerts(
    sweep: Sweep, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for n in range(3):
        sweep.graph.records[f"r{n}"] = record(f"r{n}", f"v{n}")
    await sweep.run(alert_given_up=2)
    for n in range(3):
        sweep.graph.records[f"r{n}"]["indexingStatus"] = "COMPLETED"
    read = sweep.graph.get_documents_paginated

    async def second_page_fails(*a: object, **k: object) -> list[dict[str, Any]]:
        if k.get("after_key"):
            raise ConnectionError("graph down")
        return await read(*a, **k)

    monkeypatch.setattr(sweep.graph, "get_documents_paginated", second_page_fails)
    with caplog.at_level(logging.WARNING, logger="repair"), pytest.raises(ConnectionError):
        await sweep.run(now=NOW + HOUR_MS, alert_given_up=2, page_size=2)

    # The two give-ups on the first page are saved as reported, so this pass is the only one that can alert on them.
    logged_line(caplog.records, logging.ERROR, "points_repair.given_up_surge")
    assert sorted(sweep.state()["reported"]) == ["r0", "r1"]


async def test_a_report_evicted_from_tried_by_a_failed_write_is_not_repeated(
    sweep: Sweep, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(points_repair, "TRIED_CAP", 1)
    sweep.graph.records["r1"] = record("r1", "v1")
    await sweep.run()
    sweep.graph.records["r1"]["indexingStatus"] = "COMPLETED"
    sweep.graph.records["r2"] = record("r2", "v2")

    with caplog.at_level(logging.WARNING, logger="repair"):
        sweep.kv.refuse_writes = True
        with pytest.raises(ConfigStoreUnavailable):
            await sweep.run(now=NOW + HOUR_MS)  # reports r1, then requeuing r2 evicts r1 from tried; the write fails
        sweep.kv.refuse_writes = False
        await sweep.run(now=NOW + 2 * HOUR_MS)  # the stored tried map still holds r1 at the revision reported

    assert len([r for r in caplog.records if "points_repair.given_up: record r1" in r.getMessage()]) == 1
