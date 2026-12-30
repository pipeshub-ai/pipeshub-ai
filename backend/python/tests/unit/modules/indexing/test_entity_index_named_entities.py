"""The entity index rebuild restores named-entity points, as it restores every
other projected entity, and sweeps the ones whose node is gone.

Without it a named entity's point returns after a "Clean up embeddings", a
model change or a collection dropped from outside only when a record that
mentions it is indexed again. The rebuild writes named-entity points only
while named-entity extraction is on, and turning it on runs the org pass
again so the points come back.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
from collections import Counter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import bound_org_id, current_org_id
from app.models.entities import EntityType, EntityTypeCategory
from app.modules.indexing.entity_index_rebuild import (
    MAX_ATTEMPTS,
    NAMED_SETTINGS_READS_PER_TICK,
    NAMED_SETTINGS_RECHECK_MS,
    ORG_PASS_VERSION,
    TAXONOMY_PAGE_SIZE,
    EntityIndexRebuilder,
    EntityIndexState,
    fingerprint_of,
)
from app.modules.indexing.entity_projection import project_taxonomy_nodes
from app.utils.logger import log_record_fields
from tests.support.embedding_config import config_service
from tests.support.entity_vector_db import recreate_lock_redis
from tests.support.log_capture import assert_text_free
from tests.unit.modules.indexing.test_entity_index_rebuild import (
    FP,
    NOW,
    ORG_MARKER,
    ORGS,
    FakeGraph,
    FakeLock,
    FakeStore,
    _done_org,
    _org,
    _point,
    _rebuilder,
    _run_until_idle,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.config.configuration_service import ConfigurationService

NAMED = CollectionNames.NAMED_ENTITIES.value
NAMED_MARKER = f"v{ORG_PASS_VERSION}n:{FP}"
PAGE = TAXONOMY_PAGE_SIZE * 2


@pytest.fixture(autouse=True)
def _recreate_lock() -> Iterator[None]:
    with recreate_lock_redis():
        yield


def _named_rebuilder(graph: FakeGraph, store: FakeStore, *, on: bool, page_size: int = PAGE) -> EntityIndexRebuilder:
    return _rebuilder(graph, store, page_size=page_size, named_entities_enabled=AsyncMock(return_value=on))


class _Graph(FakeGraph):
    """Records the refs of every membership read."""

    def __init__(self) -> None:
        super().__init__()
        self.membership_refs: list[dict[str, Any]] = []

    async def get_taxonomy_entity_membership(
        self, refs: list[dict[str, Any]], org_id: str, transaction: str | None = None,
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        self.membership_refs.extend(refs)
        return await super().get_taxonomy_entity_membership(refs, org_id, transaction)


def _named_world() -> _Graph:
    graph = _Graph()
    graph.sources[(NAMED, "org-1")] = [
        {"_key": "n-acme", "name": "Acme", "kind": "organization"},
        # Merged away: its mentions and its point belong to the survivor.
        {"_key": "n-old", "name": "Acme Holdings", "kind": "organization", "mergedInto": "n-acme"},
        # Personal data gets no point (VECTOR_KINDS).
        {"_key": "n-mail", "name": "ann@acme.example", "kind": "email"},
        {"_key": "n-ann", "name": "Ann Lee", "kind": "person"},
        # No live record mentions it any more.
        {"_key": "n-gone", "name": "Gone Ltd", "kind": "organization"},
    ]
    graph.membership[("named_entity", "n-acme")] = {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]}
    return graph


def _named(store: FakeStore) -> list:
    return [e for e in store.written() if e.entity_type is EntityType.NAMED_ENTITY]


def _named_pages(graph: FakeGraph) -> list[tuple]:
    return [call for call in graph.page_calls if call[0] == NAMED]


def _named_deletes(store: FakeStore) -> set[str]:
    return {i for org, kind, ids in store.deletes if kind == "named_entity" for i in ids}


async def test_the_org_pass_projects_named_entities_with_their_graph_membership() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True))

    # Named nodes are long-tailed, so their pages are full-size, not the taxonomy hub size.
    assert [call[3] for call in _named_pages(graph)] == [PAGE]
    (point,) = _named(store)
    assert (point.entity_id, point.name, point.kind, point.org_id) == ("n-acme", "Acme", "organization", "org-1")
    assert point.type_category is EntityTypeCategory.PREDEFINED
    assert point.connector_ids == ["c1", "c2"] and point.record_group_ids == ["g1"]
    # The graph is the source of membership: it replaces what the point holds.
    assert all(call["merge"] is False for call in store.upserts if any(
        e.entity_type is EntityType.NAMED_ENTITY for e in call["entities"]))
    assert ("org-1", "named_entity", ["n-gone"]) in store.deletes
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER


async def test_merged_and_personal_rows_lose_their_point_without_a_graph_read() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True))

    named_refs = {r["id"] for r in graph.membership_refs if r["type"] == "named_entity"}
    assert named_refs == {"n-acme", "n-gone"}
    assert ("org-1", "named_entity", ["n-ann", "n-mail", "n-old"]) in store.deletes


@pytest.mark.parametrize("dropped", [None, "n-old"], ids=["short-last-page", "full-last-page"])
async def test_the_named_phase_pages_on_and_ends_the_pass(dropped: str | None) -> None:
    """Five rows end on a short page; four end on a full one, then an empty one."""
    graph, store = _named_world(), FakeStore()
    graph.sources[(NAMED, "org-1")] = [r for r in graph.sources[(NAMED, "org-1")] if r["_key"] != dropped]
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=True, page_size=2))

    assert [call[2] for call in _named_pages(graph)] == [None, "n-ann", "n-mail"]
    assert [e.entity_id for e in _named(store)] == ["n-acme"]
    assert _named_deletes(store) == {"n-ann", "n-gone", "n-mail", "n-old"} - {dropped}
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER


# A constant, so the traceback's source line names it and only the error's message carries its text.
_STORE_ERROR_TEXT = "vector store down: point acme-secret-name"


class _DeleteFails(FakeStore):
    async def delete_entities(self, org_id: str, entity_type: str, entity_ids: list[str]) -> None:
        if entity_type == "named_entity" and "n-old" in entity_ids:
            raise RuntimeError(_STORE_ERROR_TEXT)
        await super().delete_entities(org_id, entity_type, entity_ids)


async def test_a_page_whose_lease_lapsed_deletes_no_pointless_point() -> None:
    class _Lapsed(Exception):
        pass

    async def lapsed() -> None:
        raise _Lapsed

    graph, store = AsyncMock(), FakeStore()
    rows = [{"_key": "n-old", "name": "Acme Holdings", "kind": "organization", "mergedInto": "n-acme"}]

    with pytest.raises(_Lapsed):
        await project_taxonomy_nodes(
            graph=graph, store=store, org_id="org-1", collection=NAMED, rows=rows,
            logger=logging.getLogger("entity-index-test"), before_write=lapsed,
        )

    assert store.deletes == []
    graph.get_taxonomy_entity_membership.assert_not_awaited()


async def test_a_failed_delete_of_pointless_rows_is_a_failure_and_the_rest_is_still_projected(caplog) -> None:
    graph, store = _named_world(), _DeleteFails()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    with caplog.at_level(logging.DEBUG):
        await _run_until_idle(_named_rebuilder(graph, store, on=True))

    # One line per failed attempt, without the store's error text (it can echo payload values).
    failures = [r for r in caplog.records if r.getMessage() == "entity_projection.named_cleanup_failed"]
    fields = [log_record_fields(r) for r in failures]
    assert [(f.get("org_id"), f.get("count")) for f in fields] == [("org-1", 3)] * MAX_ATTEMPTS
    assert_text_free(failures, _STORE_ERROR_TEXT)

    assert {e.entity_id for e in _named(store)} == {"n-acme"}
    assert ("org-1", "named_entity", ["n-gone"]) in store.deletes
    org = graph.docs[ORGS]["org-1"]
    # Retried from the start, then recorded as done with the evidence kept.
    assert org[EntityIndexState.STATE] == NAMED_MARKER and org[EntityIndexState.EXHAUSTED] is True
    assert org[EntityIndexState.ATTEMPTS] == MAX_ATTEMPTS and org[EntityIndexState.FAILURES] == 3


async def test_turning_named_entities_on_runs_a_finished_org_pass_again_and_off_once_more() -> None:
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()

    outcomes = await _run_until_idle(_named_rebuilder(graph, store, on=True))
    assert "taxonomy" in outcomes and _named_pages(graph)
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER
    assert await _named_rebuilder(graph, store, on=True).tick() == "idle"

    graph.page_calls.clear()
    outcomes = await _run_until_idle(_named_rebuilder(graph, store, on=False))
    assert "taxonomy" in outcomes and _named_pages(graph) == []
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER
    assert await _named_rebuilder(graph, store, on=False).tick() == "idle"


class _OrgSettings:
    """Each org's named-entities setting, answered for the org bound when it is read, as a per-org settings store does."""

    def __init__(self, *on: str) -> None:
        self.on = set(on)
        self.reads: list[str | None] = []

    async def __call__(self) -> bool:
        org = bound_org_id()
        self.reads.append(org)
        return org in self.on


def _two_orgs_world() -> _Graph:
    graph = _named_world()
    graph.docs[ORGS]["org-1"] = _done_org()
    graph.docs[ORGS]["org-2"] = _done_org("org-2")
    return graph


class _OrgPartitionedGraph(_Graph):
    """Reads an org's own document in the bound org, as the PostgreSQL store does: a system scope cannot read one."""

    async def get_document(self, key: str, collection: str, transaction: str | None = None,
                           *, raise_on_error: bool = False) -> dict | None:
        if collection == ORGS:
            assert current_org_id() == key
        return await super().get_document(key, collection, transaction, raise_on_error=raise_on_error)


async def test_mixed_settings_read_the_due_org_in_that_org() -> None:
    graph, store = _OrgPartitionedGraph(), FakeStore()
    graph.sources.update(_named_world().sources)
    graph.docs[ORGS]["org-1"] = _done_org()
    graph.docs[ORGS]["org-2"] = _done_org("org-2")

    outcomes = await _run_until_idle(_rebuilder(graph, store, page_size=PAGE, named_entities_enabled=_OrgSettings("org-1")))

    assert "taxonomy" in outcomes
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER


async def test_each_orgs_own_setting_decides_whether_its_pass_projects_named_entities() -> None:
    graph, store, settings = _two_orgs_world(), FakeStore(), _OrgSettings("org-1")

    await _run_until_idle(_rebuilder(graph, store, page_size=PAGE, named_entities_enabled=settings))

    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER
    assert graph.docs[ORGS]["org-2"][EntityIndexState.STATE] == ORG_MARKER
    assert [e.entity_id for e in _named(store)] == ["n-acme"]
    assert None not in settings.reads
    # Both orgs are done under their own setting: neither is picked again.
    assert await _rebuilder(graph, store, page_size=PAGE, named_entities_enabled=_OrgSettings("org-1")).tick() == "idle"


async def test_a_flipped_setting_reruns_only_that_orgs_pass_once_the_settings_are_read_again() -> None:
    graph, store, settings = _two_orgs_world(), FakeStore(), _OrgSettings()
    now = [NOW]
    rebuilder = EntityIndexRebuilder(
        logger=logging.getLogger("entity-index-test"), graph_provider=graph, store=store, lock=FakeLock(),
        page_size=PAGE, now_ms=lambda: now[0], extra_swept_collections={}, named_entities_enabled=settings,
    )
    assert await rebuilder.tick() == "idle"
    reads = len(settings.reads)

    settings.on.add("org-2")
    assert await rebuilder.tick() == "idle"
    assert len(settings.reads) == reads

    now[0] += NAMED_SETTINGS_RECHECK_MS
    assert "taxonomy" in await _run_until_idle(rebuilder)
    assert graph.docs[ORGS]["org-2"][EntityIndexState.STATE] == NAMED_MARKER
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER


def _config(get_config: AsyncMock) -> AsyncMock:
    config = AsyncMock()
    config.get_config = get_config
    return config


def _default_reader_rebuilder(graph: FakeGraph, store: FakeStore, config: AsyncMock) -> EntityIndexRebuilder:
    """With no reader injected: the Labs flag, read through the config service."""
    return EntityIndexRebuilder(
        logger=logging.getLogger("entity-index-test"), graph_provider=graph, store=store, lock=FakeLock(),
        page_size=PAGE, config_service=config, now_ms=lambda: NOW, extra_swept_collections={},
    )


async def test_a_flag_read_that_fails_fails_the_tick_and_changes_no_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage of the settings store is not "off": reading it as off would
    change the marker and rerun every org pass."""
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()
    rebuilder = _default_reader_rebuilder(graph, store, _config(AsyncMock(side_effect=ConnectionError("kv down"))))

    with pytest.raises(ConnectionError):
        await rebuilder.tick()

    assert graph.updates == []
    assert graph.page_calls == []


async def test_by_default_the_labs_flag_turns_the_named_phase_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _done_org()
    flags = {"featureFlags": {"ENABLE_NAMED_ENTITY_EXTRACTION": True}}

    await _run_until_idle(_default_reader_rebuilder(graph, store, _config(AsyncMock(return_value=flags))))

    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == NAMED_MARKER
    assert [e.entity_id for e in _named(store)] == ["n-acme"]


async def test_with_named_entities_off_the_rebuild_writes_no_named_entity_point() -> None:
    """Guard: holds on main too. A finished org stays finished and nothing reads the named-entity nodes."""
    graph, store = _named_world(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.SWEPT_AT: NOW})

    await _run_until_idle(_named_rebuilder(graph, store, on=False, page_size=10))
    assert graph.docs[ORGS]["org-1"][EntityIndexState.STATE] == ORG_MARKER
    assert await _named_rebuilder(graph, store, on=False, page_size=10).tick() == "idle"

    assert NAMED not in [call[0] for call in graph.page_calls]
    assert _named(store) == []


def test_the_named_marker_keeps_its_fingerprint() -> None:
    assert fingerprint_of(f"v{ORG_PASS_VERSION}n@s3fa9c21b7d0:{FP}") == FP
    assert fingerprint_of(NAMED_MARKER) == FP


async def test_the_sweep_removes_named_entity_points_whose_node_is_gone_merged_or_another_orgs() -> None:
    """Whatever the flag: removing a point never shows anyone anything."""
    graph, store = FakeGraph(), FakeStore()
    graph.docs[ORGS]["org-1"] = _org(**{EntityIndexState.STATE: ORG_MARKER})
    graph.nodes[NAMED] = {
        "n-live": {"orgId": "org-1"},
        "n-merged": {"orgId": "org-1", "mergedInto": "n-live"},
        "n-other": {"orgId": "org-2"},
    }
    store.points = [_point("named_entity", k) for k in ("n-live", "n-merged", "n-other", "n-gone")]

    assert await _named_rebuilder(graph, store, on=False).tick() == "sweep"

    assert "named_entity" in store.page_calls[0][1]
    assert store.deletes == [("org-1", "named_entity", ["n-gone", "n-merged", "n-other"])]


class _FeedWorld:
    """Orgs whose named-entities setting is a key of their own (``/<org>/named``), read in that org through a
    configuration service whose change feed delivers: every write and heartbeat is announced to its listeners, as
    Redis Pub/Sub does. Store reads and graph calls are counted and can each take ``latency_s``."""

    def __init__(self, n_orgs: int, on: set[str], *, latency_s: float = 0.0, done: bool = True) -> None:
        self.config: ConfigurationService = config_service()
        self.store_reads: Counter[str] = Counter()
        self.graph_calls: Counter[str] = Counter()
        self.latency_s = latency_s
        self.now = [NOW]
        store = self.config.store
        real_get_key = store.get_key

        async def get_key(key: str, **kwargs: object) -> object:
            self.store_reads[key] += 1
            if latency_s:
                await asyncio.sleep(latency_s)
            return await real_get_key(key, **kwargs)

        async def publish_change(key: str) -> None:
            self.config._invalidation_callback(key)

        store.get_key = get_key  # type: ignore[method-assign]
        store.publish_change = publish_change  # type: ignore[method-assign]
        self.graph = _named_world()
        for i in range(n_orgs):
            key = f"org-{i:05d}"
            marker = NAMED_MARKER if key in on else ORG_MARKER
            self.graph.docs[ORGS][key] = _done_org(key, **{EntityIndexState.STATE: marker}) if done else _org(key)
            if key in on:
                store.store[f"/{key}/named"] = _key_data(True)
        for name in ("get_all_orgs", "get_entity_index_candidate", "get_document"):
            self._count(name)

    def _count(self, name: str) -> None:
        real = getattr(self.graph, name)

        async def counted(*args: object, **kwargs: object) -> object:
            self.graph_calls[name] += 1
            if self.latency_s:
                await asyncio.sleep(self.latency_s)
            return await real(*args, **kwargs)

        setattr(self.graph, name, counted)

    async def named(self) -> bool:
        return bool(await self.config.get_config(f"/{bound_org_id()}/named", default=False, raise_on_error=True))

    def rebuilder(
        self, store: FakeStore | None = None, named: Callable[[], Awaitable[bool]] | None = None,
    ) -> EntityIndexRebuilder:
        return EntityIndexRebuilder(
            logger=logging.getLogger("entity-index-test"), graph_provider=self.graph, store=store or FakeStore(),
            lock=FakeLock(), page_size=PAGE, config_service=self.config, now_ms=lambda: self.now[0],
            extra_swept_collections={}, named_entities_enabled=named or self.named,
        )

    def settings_reads(self) -> int:
        return sum(n for key, n in self.store_reads.items() if key.endswith("/named"))


def _key_data(value: object) -> object:
    from app.config.providers.in_memory_store import KeyData

    return KeyData(value)


@contextlib.contextmanager
def _no_collection() -> Iterator[None]:
    """A full collection of a 10,000-org test world takes about half a second on its own: not the tick's cost."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


async def _settled(world: _FeedWorld, rebuilder: EntityIndexRebuilder) -> None:
    """Past the first window, so the heartbeat published then has come back: the feed is known to deliver."""
    await _run_until_idle(rebuilder)
    world.now[0] += NAMED_SETTINGS_RECHECK_MS
    await _run_until_idle(rebuilder)


async def test_with_a_live_change_feed_a_flip_is_read_on_the_next_tick_and_no_other_setting_is_read() -> None:
    world = _FeedWorld(3, set())
    rebuilder = world.rebuilder()
    await _settled(world, rebuilder)
    world.store_reads.clear()

    for _ in range(3):  # windows pass: no setting is read again while nothing is announced
        world.now[0] += NAMED_SETTINGS_RECHECK_MS
        assert await rebuilder.tick() == "idle"
    assert world.settings_reads() == 0

    await world.config.set_config("/org-00001/named", True)
    assert await rebuilder.tick() == "taxonomy"
    assert world.settings_reads() == 1
    await _run_until_idle(rebuilder)
    assert world.graph.docs[ORGS]["org-00001"][EntityIndexState.STATE] == NAMED_MARKER
    assert {world.graph.docs[ORGS][k][EntityIndexState.STATE] for k in ("org-00000", "org-00002")} == {ORG_MARKER}
    assert world.settings_reads() == 1


async def test_while_the_feed_is_not_shown_to_deliver_every_setting_is_read_again_each_window() -> None:
    world = _FeedWorld(3, set())
    world.config.store.publish_change = AsyncMock()  # type: ignore[method-assign]  # nothing is delivered
    rebuilder = world.rebuilder()
    await _settled(world, rebuilder)

    world.config.store.store["/org-00002/named"] = _key_data(True)  # changed with no announcement
    world.now[0] += NAMED_SETTINGS_RECHECK_MS
    assert "taxonomy" in await _run_until_idle(rebuilder)
    assert world.graph.docs[ORGS]["org-00002"][EntityIndexState.STATE] == NAMED_MARKER


async def test_a_new_org_whose_setting_differs_is_read_once_and_holds_back_no_other_due_org() -> None:
    graph, store = _named_world(), FakeStore()
    for key in ("org-1", "org-2", "org-3"):
        graph.docs[ORGS][key] = _done_org(key)
    settings = _OrgSettings("org-0")
    rebuilder = _rebuilder(graph, store, page_size=PAGE, named_entities_enabled=settings)
    assert await rebuilder.tick() == "idle"

    graph.docs[ORGS]["org-0"] = _org("org-0")  # created since the orgs were listed, sorting first
    graph.docs[ORGS]["org-3"].pop(EntityIndexState.STATE)  # due again
    await _run_until_idle(rebuilder)

    assert graph.docs[ORGS]["org-0"][EntityIndexState.STATE] == NAMED_MARKER
    assert graph.docs[ORGS]["org-3"][EntityIndexState.STATE] == ORG_MARKER
    assert settings.reads.count("org-0") == 1


@pytest.mark.timeout(240)  # the mixed case takes 57-60 s on the slower CI runners, right at the job's 60 s limit
@pytest.mark.parametrize("mixed", [True, False])
async def test_ten_thousand_orgs_cost_no_setting_reads_and_a_few_graph_calls_a_tick_once_settled(mixed: bool) -> None:
    """Counted, not timed (a busy host makes any wall-clock bound flaky). Before: every org's setting read one after
    another each minute (a 46 s tick at 10,000 orgs at 1 ms a read) and, with mixed settings, every org listed on
    every tick."""
    n = 10_000
    on = {f"org-{i:05d}" for i in range(0, n, 3)} if mixed else set()
    world = _FeedWorld(n, on)
    rebuilder = world.rebuilder()
    await _settled(world, rebuilder)
    world.store_reads.clear()
    world.graph_calls.clear()

    most_graph_calls = 0
    with _no_collection():
        for _ in range(60):  # two minutes of busy-interval ticks
            world.now[0] += 2000
            calls_before = sum(world.graph_calls.values())
            assert await rebuilder.tick() == "idle"
            most_graph_calls = max(most_graph_calls, sum(world.graph_calls.values()) - calls_before)
    assert most_graph_calls <= 4  # a few queries a tick (the org list once a window), never one per org
    assert world.settings_reads() == 0
    assert world.graph_calls["get_all_orgs"] <= 2  # once a window

    flipped = ["org-00001", "org-00002", "org-00004"]
    for key in flipped:
        await world.config.set_config(f"/{key}/named", key not in on)
    await _run_until_idle(rebuilder)
    assert world.settings_reads() == len(flipped)


async def test_without_a_feed_ten_thousand_orgs_are_read_once_a_window_a_bounded_number_a_tick() -> None:
    n = 10_000
    world = _FeedWorld(n, set())
    world.config.store.publish_change = AsyncMock()  # type: ignore[method-assign]  # a store that notifies no one
    rebuilder = world.rebuilder()

    outcomes, most_reads = Counter(), 0
    with _no_collection():
        for _ in range(90):  # three minutes of busy-interval ticks, the first start included
            world.now[0] += 2000
            reads_before = world.settings_reads()
            outcomes[await rebuilder.tick()] += 1
            most_reads = max(most_reads, world.settings_reads() - reads_before)
    assert most_reads == 500  # the bound itself: a start reads 10,000 settings over 20 ticks, not in one
    assert world.settings_reads() <= 4 * n  # once at the start, then once a window
    assert outcomes["settings"] >= n // 500

    world.config.store.store["/org-00001/named"] = _key_data(True)  # changed with no announcement
    for _ in range(45):  # within a window and the ticks that read it
        world.now[0] += 2000
        await rebuilder.tick()
    assert world.graph.docs[ORGS]["org-00001"][EntityIndexState.STATE] == NAMED_MARKER


_SHARED = "/shared/settings"


def _shared_key_reader(
    world: _FeedWorld, fail_once: set[str] | None = None,
) -> tuple[Callable[[], Awaitable[bool]], list[str]]:
    """Each org's setting is read from one key every org shares, as the platform settings document is, and then its
    own. Returns the reader and the orgs it read, in order; an org in ``fail_once`` fails its next read."""
    orgs_read: list[str] = []

    async def named() -> bool:
        org = bound_org_id()
        shared = await world.config.get_config(_SHARED, default=False, raise_on_error=True)
        if fail_once and org in fail_once:
            fail_once.discard(org)
            raise ConnectionError("store unavailable")
        orgs_read.append(org)
        return bool(shared) or await world.named()

    return named, orgs_read


async def test_one_announced_key_every_org_read_is_read_a_bounded_number_of_orgs_a_tick() -> None:
    n = 2 * NAMED_SETTINGS_READS_PER_TICK + 200
    world = _FeedWorld(n, set())
    named, orgs_read = _shared_key_reader(world)
    rebuilder = world.rebuilder(named=named)
    await _settled(world, rebuilder)
    orgs_read.clear()

    await world.config.set_config(_SHARED, True)  # announced once; every org read it
    per_tick = []
    for _ in range(4):
        before = len(orgs_read)
        await rebuilder.tick()
        per_tick.append(len(orgs_read) - before)

    assert per_tick == [NAMED_SETTINGS_READS_PER_TICK, NAMED_SETTINGS_READS_PER_TICK, 200, 0]
    assert sorted(orgs_read) == sorted(world.graph.docs[ORGS])  # every org got the new value, each once


async def test_an_org_read_before_it_was_listed_still_gets_a_change_announced_meanwhile() -> None:
    """An org created since the orgs were listed is read when it comes up as due; a change announced for it before the
    next listing must not be dropped, or the listing finds its setting already read and keeps the old one."""
    world = _FeedWorld(3, set())
    rebuilder = world.rebuilder()
    await _settled(world, rebuilder)
    world.graph.docs[ORGS]["org-00003"] = _org("org-00003")
    await _run_until_idle(rebuilder)
    assert world.graph.docs[ORGS]["org-00003"][EntityIndexState.STATE] == ORG_MARKER

    await world.config.set_config("/org-00003/named", True)
    await _run_until_idle(rebuilder)
    world.now[0] += NAMED_SETTINGS_RECHECK_MS  # the next listing
    await _run_until_idle(rebuilder)

    assert world.graph.docs[ORGS]["org-00003"][EntityIndexState.STATE] == NAMED_MARKER


async def test_a_failed_read_of_an_announced_org_reads_only_that_org_again() -> None:
    world = _FeedWorld(3, set())
    fail_once: set[str] = set()
    named, orgs_read = _shared_key_reader(world, fail_once)
    rebuilder = world.rebuilder(named=named)
    await _settled(world, rebuilder)
    orgs_read.clear()

    fail_once.add("org-00001")
    await world.config.set_config(_SHARED, True)
    with pytest.raises(ConnectionError):
        await rebuilder.tick()
    assert sorted(orgs_read) == ["org-00000", "org-00002"]
    orgs_read.clear()

    await rebuilder.tick()
    assert orgs_read == ["org-00001"]


class _PubSubLink:
    """One Redis Pub/Sub channel: a connection gets what is published while it is subscribed, and ``drop()`` cuts it,
    as a lost connection does; what is published until the subscriber reconnects reaches no one."""

    def __init__(self) -> None:
        self.live: asyncio.Queue[object] | None = None
        self.connections = 0

    def client(self) -> SimpleNamespace:
        return SimpleNamespace(pubsub=self._pubsub, aclose=AsyncMock())

    def _pubsub(self) -> SimpleNamespace:
        queue: asyncio.Queue[object] = asyncio.Queue()

        async def subscribe(_channel: str) -> None:
            self.live = queue
            self.connections += 1
            queue.put_nowait({"type": "subscribe", "data": 1})

        async def listen() -> Any:  # noqa: ANN401
            while True:
                event = await queue.get()
                if isinstance(event, Exception):
                    raise event
                yield event

        return SimpleNamespace(subscribe=subscribe, listen=listen, unsubscribe=AsyncMock(), close=AsyncMock())

    async def publish(self, key: str) -> None:
        if self.live is not None:
            self.live.put_nowait({"type": "message", "data": key.encode()})

    def drop(self) -> None:
        queue, self.live = self.live, None
        assert queue is not None
        queue.put_nowait(ConnectionError("connection lost"))


async def _until(condition: Any, seconds: float = 2.0) -> bool:  # noqa: ANN401
    for _ in range(int(seconds / 0.005)):
        if condition():
            return True
        await asyncio.sleep(0.005)
    return condition()


async def test_a_flip_lost_while_redis_pubsub_reconnects_is_read_again_by_the_cache_and_the_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config.providers.redis import redis_store
    from app.config.providers.redis.redis_store import RedisDistributedKeyValueStore

    monkeypatch.setattr(redis_store, "RETRY_BASE_DELAY", 0.01)
    world = _FeedWorld(3, {"org-00001"})
    link = _PubSubLink()
    world.config.store.publish_change = link.publish  # type: ignore[method-assign]
    redis = RedisDistributedKeyValueStore(
        serializer=str.encode, deserializer=bytes.decode, host="localhost", port=6379, password=None, db=0,
        key_prefix="t:",
    )
    redis._provider = SimpleNamespace(create_pubsub_client=link.client)
    announced: list[str] = []
    world.config.add_change_listener(announced.append)
    listening = await redis.subscribe_cache_invalidation(world.config._invalidation_callback)
    try:
        assert await _until(lambda: link.live is not None)
        rebuilder = world.rebuilder()
        for _ in range(3):  # three windows: the heartbeat of each is delivered before the next
            await _run_until_idle(rebuilder)
            await asyncio.sleep(0.02)
            world.now[0] += NAMED_SETTINGS_RECHECK_MS
        await _run_until_idle(rebuilder)
        assert await _until(rebuilder._feed_live)
        assert "__CLEAR_ALL__" not in announced  # subscribing the first time is not a resync
        assert world.config.cached_at("/org-00001/named") is not None

        link.drop()
        world.config.store.store["/org-00001/named"] = _key_data(False)
        await world.config.store.publish_change("/org-00001/named")  # lost: no connection is subscribed
        assert await _until(lambda: "__CLEAR_ALL__" in announced)
        assert link.connections == 2

        assert world.config.cached_at("/org-00001/named") is None
        world.store_reads.clear()
        world.now[0] += 2000
        await _run_until_idle(rebuilder)
        assert world.store_reads["/org-00001/named"] >= 1
        assert world.graph.docs[ORGS]["org-00001"][EntityIndexState.STATE] == ORG_MARKER
    finally:
        redis._is_closing = True
        listening.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listening


@pytest.mark.parametrize(("collection", "written"), [
    (CollectionNames.PEOPLE.value, {"p-zed"}),
    (CollectionNames.USERS.value, {"p-zed", "p-address"}),
])
async def test_only_a_member_gets_a_point_named_by_address(collection: str, written: set[str]) -> None:
    graph, store = AsyncMock(), AsyncMock()
    graph.get_taxonomy_entity_membership.return_value = {
        ("person", i): {"connectorIds": ["c1"]} for i in ("p-zed", "p-address")
    }
    store.upsert_entities_batch.return_value = SimpleNamespace(failed=0)
    rows = [{"_key": "p-zed", "name": "Zed"}, {"_key": "p-address", "name": "zed@else.com"}]

    await project_taxonomy_nodes(graph=graph, store=store, org_id="org-1", collection=collection, rows=rows,
                                 logger=logging.getLogger("entity-index-test"))

    assert {e.entity_id for e in store.upsert_entities_batch.await_args.args[0]} == written
