"""Vector points whose virtual record no record holds and no mapping row names are deleted, per org, once seen twice a day apart."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core import org_context
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.janitor.settings import RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.tasks.orphan_vector_points import OrphanVectorPoints
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from tests.support.in_memory_vector_db import InMemoryVectorDBService

DAY = 24 * 3600 * 1000
T0 = 1_800_000_000_000
COLL = "records"


class _Graph:
    def __init__(self) -> None:
        self.live: set[str] = set()
        self.trashed: set[str] = set()
        self.mapping: set[str] = set()
        self.bound: list[str] = []
        self.orgs_with_records: set[str] = {"o1", "o2"}
        #: Taken by a record right after the page read that first finds it orphaned (a re-read sees it held).
        self.claim_after_read: str | None = None

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": "o1"}, {"_key": "o2"}]

    async def get_virtual_record_ids_in_use(self, vrids: list[str], *, visibility: RecordVisibility = RecordVisibility.LIVE) -> set[str]:
        self.bound.append(org_context.peek().org_id)
        held = self.trashed if visibility is RecordVisibility.DELETED else self.live
        found = {v for v in vrids if v in held}
        if visibility is RecordVisibility.LIVE and self.claim_after_read in vrids and len(vrids) > 1:
            self.live.add(self.claim_after_read)
        return found

    async def get_documents_paginated(self, collection: str, *, limit: int, filters: dict, **_: object) -> list[dict]:
        return [{"_key": "r"}] if filters.get("orgId") in self.orgs_with_records else []

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False) -> dict | None:
        return {"_key": key} if key in self.mapping else None


def _point(pid: str, org: str, vrid: str) -> VectorPoint:
    return VectorPoint(id=pid, payload={"metadata": {"orgId": org, "virtualRecordId": vrid}})


async def _db() -> InMemoryVectorDBService:
    db = InMemoryVectorDBService()
    db.collections[COLL] = {}
    db.collections["entities"] = {}
    points = [_point(f"{v}-{i}", org, v) for org, v in (("o1", "dead"), ("o1", "live"), ("o1", "trash"), ("o1", "mapped"), ("o2", "dead2")) for i in range(3)]
    await db.upsert_points(COLL, points)
    return db


def _ctx(
    db: InMemoryVectorDBService, graph: _Graph, cursor: dict, now: int, dry_run: bool, *,
    managed: list | None = None, strategy: object = None,
) -> JanitorContext:
    if managed is None:
        managed = [SimpleNamespace(name=COLL, collection_type="records"), SimpleNamespace(name="entities", collection_type="entities")]

    async def list_managed(**_: object) -> list:
        return managed

    container = MagicMock()
    container.collection_registry.return_value = SimpleNamespace(
        list_managed_collections=list_managed, strategy=strategy or SingleCollectionStrategy(),
    )
    container.vector_db_service.return_value = db
    return JanitorContext(
        app_container=container, graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor), attempts=AttemptLedger(TaskState(), now_ms=now), now_ms=now, logger=MagicMock(),
    )


async def _walk(
    task: OrphanVectorPoints, db: InMemoryVectorDBService, graph: _Graph, cursor: dict, now: int, *, dry_run: bool,
    **ctx: object,
) -> tuple[int, dict]:
    deleted = 0
    for _ in range(50):
        result = await task.run_batch(_ctx(db, graph, cursor, now, dry_run, **ctx))
        deleted += result.deleted
        cursor = result.cursor if result.cursor is not None else cursor
        if not result.more:
            return deleted, cursor
    raise AssertionError("did not finish")


def _vrids(db: InMemoryVectorDBService) -> set[str]:
    return {p.payload["metadata"]["virtualRecordId"] for p in db.collections[COLL].values()}


@pytest.fixture
def graph() -> _Graph:
    g = _Graph()
    g.live, g.trashed, g.mapping = {"live"}, {"trash"}, {"mapped"}
    return g


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORPHAN_POINTS_MIN_AGE_SECONDS", raising=False)


def test_it_is_a_dry_run_janitor_task() -> None:
    task = OrphanVectorPoints()
    assert isinstance(task, JanitorTask) and task.default_dry_run and task.name == "orphanVectorPoints"


@pytest.mark.asyncio
async def test_first_sighting_only_notes_suspects_then_a_day_later_deletes_only_orphans(graph: _Graph) -> None:
    db = await _db()
    task = OrphanVectorPoints(page_size=4)
    deleted, cursor = await _walk(task, db, graph, {}, T0, dry_run=False)
    assert deleted == 0 and _vrids(db) == {"dead", "live", "trash", "mapped", "dead2"}
    assert set(cursor["suspects"]) == {"o1/dead", "o2/dead2"}

    deleted, cursor = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=False)
    assert deleted == 2
    assert _vrids(db) == {"live", "trash", "mapped"}
    assert cursor["suspects"] == {}
    assert set(graph.bound) == {"o1", "o2"}, "each org's reads run inside for_org"

    assert (await _walk(task, db, graph, cursor, T0 + 2 * DAY, dry_run=False))[0] == 0


@pytest.mark.asyncio
async def test_dry_run_counts_and_deletes_nothing(graph: _Graph) -> None:
    db = await _db()
    task = OrphanVectorPoints()
    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=True)
    deleted, _ = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=True)
    assert deleted == 2
    assert _vrids(db) == {"dead", "live", "trash", "mapped", "dead2"}


@pytest.mark.asyncio
async def test_too_young_or_reclaimed_suspects_are_kept(graph: _Graph) -> None:
    db = await _db()
    task = OrphanVectorPoints()
    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=False)
    assert (await _walk(task, db, graph, cursor, T0 + DAY - 1, dry_run=False))[0] == 0

    graph.live.add("dead")  # a record took the virtual record again
    deleted, cursor = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=False)
    assert deleted == 1 and "dead" in _vrids(db) and "dead2" not in _vrids(db)
    assert "o1/dead" not in cursor["suspects"]


@pytest.mark.asyncio
async def test_more_orphans_than_the_suspect_cap_still_come_due(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.janitor.tasks import orphan_vector_points as module
    monkeypatch.setattr(module, "MAX_SUSPECTS", 2)
    db = InMemoryVectorDBService()
    db.collections[COLL] = {}
    await db.upsert_points(COLL, [_point(f"p{i}", "o1", f"v{i}") for i in range(4)])
    graph = _Graph()
    task = OrphanVectorPoints(page_size=1)
    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=False)
    deleted, cursor = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=False)
    assert deleted == 2, "the oldest suspects were evicted by newer ones"
    deleted, _ = await _walk(task, db, graph, cursor, T0 + 2 * DAY, dry_run=False)
    assert deleted == 2 and _vrids(db) == set()


@pytest.mark.asyncio
async def test_a_dry_run_counts_only_what_the_reread_still_finds_orphaned(graph: _Graph) -> None:
    db = await _db()
    task = OrphanVectorPoints()
    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=True)
    graph.claim_after_read = "dead"
    deleted, _ = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=True)
    assert deleted == 1, "a virtual record a record took meanwhile was counted"


@pytest.mark.asyncio
async def test_an_org_with_no_record_in_the_graph_keeps_its_points(graph: _Graph) -> None:
    db = await _db()
    graph.orgs_with_records = {"o2"}
    task = OrphanVectorPoints()
    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=False)
    deleted, _ = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=False)
    assert deleted == 1 and "dead" in _vrids(db) and "dead2" not in _vrids(db)


class _OwnCollectionPerOrg(SingleCollectionStrategy):
    """A layout that gives each org a records collection of its own, ``<org>_records``."""

    def collections_by_org(self, org_ids, collection_type, managed) -> dict[str, list[str]]:
        names = {m.name for m in managed if m.collection_type == collection_type.value}
        own = {f"{o}_records" for o in org_ids}
        shared = sorted(names - own)
        return {o: sorted({f"{o}_records"} & names) + shared for o in org_ids}


class _Scans:
    def __init__(self, db: InMemoryVectorDBService) -> None:
        self.calls: list[tuple[str, str | None]] = []
        real = db.scroll

        async def scroll(collection_name, scroll_filter, limit, offset=None, with_payload=None) -> object:
            self.calls.append((collection_name, org_context.peek().org_id))
            return await real(collection_name, scroll_filter, limit, offset, with_payload)

        db.scroll = scroll


async def _own_collections_db(orgs: list[str], *, legacy: bool = False) -> InMemoryVectorDBService:
    db = InMemoryVectorDBService()
    for org in orgs:
        db.collections[f"{org}_records"] = {}
        await db.upsert_points(f"{org}_records", [_point(f"{org}-dead-{i}", org, f"{org}-dead") for i in range(2)])
    if legacy:
        db.collections[COLL] = {}
        await db.upsert_points(COLL, [_point("old-0", orgs[0], "old")])
    return db


def _managed(orgs: list[str], *, legacy: bool = False) -> list:
    rows = [SimpleNamespace(name=f"{o}_records", collection_type="records") for o in orgs]
    return rows + ([SimpleNamespace(name=COLL, collection_type="records")] if legacy else [])


@pytest.mark.asyncio
async def test_collections_of_its_own_are_scanned_for_their_org_only() -> None:
    orgs = [f"o{i}" for i in range(1, 6)]
    graph = _Graph()
    graph.get_all_orgs = lambda **_: _async([{"_key": o} for o in orgs])
    graph.orgs_with_records = set(orgs)
    db = await _own_collections_db(orgs)
    scans = _Scans(db)
    task = OrphanVectorPoints()
    ctx = {"managed": _managed(orgs), "strategy": _OwnCollectionPerOrg()}

    _, cursor = await _walk(task, db, graph, {}, T0, dry_run=False, **ctx)
    assert sorted(scans.calls) == [(f"{o}_records", o) for o in orgs], "one scan per org, of its own collection"

    deleted, _ = await _walk(task, db, graph, cursor, T0 + DAY, dry_run=False, **ctx)
    assert deleted == len(orgs) and all(not db.collections[f"{o}_records"] for o in orgs)
    assert len(scans.calls) == 2 * len(orgs)


@pytest.mark.asyncio
async def test_a_collection_the_layout_does_not_name_is_still_scanned_for_every_org() -> None:
    orgs = ["o1", "o2"]
    graph = _Graph()
    db = await _own_collections_db(orgs, legacy=True)
    scans = _Scans(db)
    ctx = {"managed": _managed(orgs, legacy=True), "strategy": _OwnCollectionPerOrg()}
    _, cursor = await _walk(OrphanVectorPoints(), db, graph, {}, T0, dry_run=False, **ctx)
    assert sorted(scans.calls) == sorted([("o1_records", "o1"), (COLL, "o1"), ("o2_records", "o2"), (COLL, "o2")])
    await _walk(OrphanVectorPoints(), db, graph, cursor, T0 + DAY, dry_run=False, **ctx)
    assert not db.collections[COLL]


@pytest.mark.asyncio
async def test_shared_collections_are_scanned_for_every_org() -> None:
    graph = _Graph()
    graph.live, graph.trashed, graph.mapping = {"live"}, {"trash"}, {"mapped"}
    db = await _db()
    db.collections["records_b"] = {}
    scans = _Scans(db)
    managed = [SimpleNamespace(name=n, collection_type="records") for n in (COLL, "records_b")]
    await _walk(OrphanVectorPoints(), db, graph, {}, T0, dry_run=False, managed=managed)
    assert sorted(scans.calls) == sorted([(COLL, "o1"), ("records_b", "o1"), (COLL, "o2"), ("records_b", "o2")])


def test_the_default_layout_maps_every_org_to_every_records_collection() -> None:
    managed = [SimpleNamespace(name=n, collection_type=t) for n, t in (("b", "records"), ("a", "records"), ("e", "entities"))]
    assert SingleCollectionStrategy().collections_by_org(["o1", "o2"], CollectionType.RECORDS, managed) == {
        "o1": ["a", "b"], "o2": ["a", "b"],
    }


async def _async(value: object) -> object:
    return value
