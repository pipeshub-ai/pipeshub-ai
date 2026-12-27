"""A reindex asks the connector which records its saved sync filters leave out, and removes those instead of queueing them.

In every mode: a folder and its children, a record group, by status, both kinds of stage re-run, and the file-type
re-queue. The filters are read from the saved config for each batch, never the instance's own (empty in a process
that has not synced). A record the connector cannot place is neither queued nor removed. A connector that does not
check its filters is reindexed exactly as before, and its config is not read.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames, ProgressStatus
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    connector_sync_lock,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    _REINDEX_STAMP,
)
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
    SyncFilterCheck,
)
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    FolderIdScoped,
    ScopeRemoval,
)
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage, FullSyncSeen
from app.connectors.services.event_service import (
    EventService,
    _checks_filters_on_reindex,
)
from app.exceptions.graph_db_exceptions import GraphQueryError
from tests.unit.connectors.core.folder_id_world import (
    CONFIG_PATH,
    CONNECTOR_ID,
    ORG_ID,
    ScopedConnector,
    World,
    config_service,
    record,
    reindex_service,
    saved_config,
    serve_batches,
)

if TYPE_CHECKING:
    from collections.abc import Callable

QUEUED = ProgressStatus.QUEUED.value
MODES = ["folder", "record_group", "status", "stage_by_field", "stage_by_state", "requeue"]
APPLIED_PATH = f"/services/connectors/{CONNECTOR_ID}/folder_id_scope/folder_ids"


def _world() -> World:
    """k1 is in scope, x1 in the excluded folder x, u1 under a folder that is not stored (it cannot be placed)."""
    return World(
        record("top", folder=True), record("k", "top", folder=True), record("x", "top", folder=True),
        record("k1", "k", status=QUEUED), record("x1", "x", status=QUEUED), record("u1", "gone", status=QUEUED),
    )


def _batch(world: World) -> list:
    return [world.records[i] for i in ("rec-k1", "rec-x1", "rec-u1")]


async def _reindex(service: EventService, connector: object, mode: str) -> None:
    if mode == "requeue":
        await service._requeue_records(connector, CONNECTOR_ID, ORG_ID, ["rec-k1", "rec-x1", "rec-u1"])
        return
    await service._run_reindex(
        connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=ORG_ID,
        record_id="rec-top" if mode == "folder" else None,
        record_group_id="rg1" if mode == "record_group" else None,
        depth=-1 if mode in ("folder", "record_group") else 0, user_key=None,
        status_filters=[QUEUED],
        stages={"stage_by_field": ["classify"], "stage_by_state": ["entities"]}.get(mode),
    )


def _queued(service: EventService, connector: object, world: World, mode: str) -> list[str]:
    """Ids of the records the reindex handed on to be indexed again."""
    if mode == "requeue":
        handed = connector.requeue_records
    elif mode.startswith("stage"):
        handed = world.processor.reindex_existing_records
    else:
        handed = connector.reindex_records
    return [r.id for call in handed.await_args_list for r in call.args[0]]


def _reset(service: EventService) -> set[str]:
    """Ids whose indexing status the reindex reset."""
    return {i for call in service.graph_provider.update_indexing_status_for_record_ids.await_args_list for i in call.args[0]}


@pytest.mark.parametrize("mode", MODES)
async def test_records_outside_the_filters_are_removed_instead_of_reindexed(mode: str) -> None:
    """The connector is asked before any status is reset; out of scope is removed, unsure is left alone."""
    world = _world()
    config = config_service({CONFIG_PATH: saved_config("not_in", ["x"])})
    connector = ScopedConnector(world, config)
    service = reindex_service()
    serve_batches(service, mode, [_batch(world)])

    await _reindex(service, connector, mode)

    assert world.deleted == ["x1"]
    assert _queued(service, connector, world, mode) == ["rec-k1"]
    assert not _reset(service) & {"rec-x1", "rec-u1"}, "neither the removed nor the unsure record is reset"
    assert "rec-u1" in world.records, "a record that cannot be placed is not removed"


@pytest.mark.parametrize("mode", ["status", "stage_by_state"])
async def test_a_batch_left_empty_moves_on_to_the_next_one(mode: str) -> None:
    world = _world()
    extra = [record(f"x{i}", "x", status=QUEUED) for i in range(2, 101)]
    world.records.update({r.id: r for r in extra})
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    first = [world.records["rec-x1"], *extra]
    serve_batches(service, mode, [first, [world.records["rec-k1"]], []])

    await _reindex(service, connector, mode)

    assert len(world.deleted) == 100
    assert _queued(service, connector, world, mode) == ["rec-k1"]


async def test_reindex_reads_saved_filters() -> None:
    """The saved filters decide, read for each batch; the instance's own, empty or stale, play no part."""
    world = _world()
    keep = [record(f"k{i}", "k", status=QUEUED) for i in range(2, 101)]
    world.records.update({r.id: r for r in keep})
    config = config_service({CONFIG_PATH: saved_config("not_in", ["x"])})
    connector = ScopedConnector(world, config)
    # Stale: as if a sync here last ran with k excluded and nothing.
    connector.sync_filters = FilterCollection.from_dict({"folder_ids": {"operator": "not_in", "type": "list", "value": ["k"]}})
    service = reindex_service()
    serve_batches(service, "status", [[world.records["rec-x1"], *keep], [world.records["rec-k1"]]])

    async def first_batch_done(records: list) -> None:
        # Saved between two batches: the next batch reads it.
        config.stored[CONFIG_PATH] = saved_config("not_in", ["k"])

    connector.reindex_records.side_effect = first_batch_done

    await _reindex(service, connector, "status")

    assert world.deleted == ["x1", "k1"]
    assert _queued(service, connector, world, "status") == [r.id for r in keep]
    reads = [c for c in config.get_config.await_args_list if c.args == (CONFIG_PATH,)]
    assert len(reads) == 4, "each batch reads them to classify, then again before it removes"
    assert all(c.kwargs["raise_on_error"] is True and c.kwargs["use_cache"] is False for c in reads)


async def test_under_include_nothing_is_removed_until_a_sync_found_every_chosen_folder() -> None:
    """Nothing is removed while a chosen folder was not found, on reindex too: a chosen folder no sync has found (a
    mistyped ID) would put every record outside an In filter. Until a sync found them all and applied the filter,
    those records are neither reindexed nor removed."""
    world = _world()
    config = config_service({CONFIG_PATH: saved_config("in", ["k"])})
    connector = ScopedConnector(world, config)
    service = reindex_service()
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1"]

    config.stored[APPLIED_PATH] = {"applied": FolderIdScope(frozenset({"k"})).key()}
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == ["x1"]


async def test_saved_filters_that_exclude_nothing_reindex_every_record() -> None:
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config()}))
    connector.sync_filters = FilterCollection.from_dict({"folder_ids": {"operator": "not_in", "type": "list", "value": ["x"]}})
    service = reindex_service()
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1", "rec-x1", "rec-u1"]


@pytest.mark.parametrize("app_status", [AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value])
async def test_while_a_sync_runs_records_outside_are_left_to_it(app_status: str) -> None:
    """The sync may be writing the record where it now finds it, so no delete is tried."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service(app_status=app_status)
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1"]


async def test_filters_saved_again_after_the_check_remove_nothing() -> None:
    """An exclusion lifted while the batch was being classified: the record it covered is no longer outside."""
    world = _world()
    config = config_service({CONFIG_PATH: saved_config("not_in", ["x"])})
    connector = ScopedConnector(world, config)
    check = connector.records_outside_sync_filters

    async def lifted_during_check(records: list, sync_filters: FilterCollection) -> SyncFilterCheck:
        result = await check(records, sync_filters)
        config.stored[CONFIG_PATH] = saved_config("not_in", ["k"])
        return result

    connector.records_outside_sync_filters = lifted_during_check
    service = reindex_service()
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert "rec-x1" in world.records
    assert _queued(service, connector, world, "status") == ["rec-k1"]


async def test_a_record_with_something_still_under_it_is_kept_back() -> None:
    """Deleting the excluded folder first would re-point x1 at top, out of the folder that excludes it."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, "status", [[world.records["rec-x"], world.records["rec-k1"]]])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1"]


async def test_files_go_before_the_folder_they_are_in() -> None:
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, "status", [[world.records["rec-x"], world.records["rec-x1"]]])

    await _reindex(service, connector, "status")

    assert world.deleted == ["x1", "x"]


async def test_a_failed_removal_is_not_reindexed_and_the_rest_carry_on() -> None:
    world = _world()
    world.refuse_delete.add("rec-x1")
    world.records["rec-x2"] = record("x2", "x", status=QUEUED)
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, "status", [[world.records["rec-x1"], world.records["rec-x2"], world.records["rec-k1"]]])

    await _reindex(service, connector, "status")

    assert world.deleted == ["x2"]
    assert _queued(service, connector, world, "status") == ["rec-k1"]


class _Plain(BaseConnector):
    """A connector that does not check its filters on reindex."""


for _name in _Plain.__abstractmethods__:
    setattr(_Plain, _name, None)
_Plain.__abstractmethods__ = frozenset()


def _plain_connector(world: World) -> _Plain:
    connector = object.__new__(_Plain)
    connector.config_service = config_service(unreadable=True)
    connector.data_entities_processor = world.processor
    connector.reindex_records = AsyncMock()
    connector.requeue_records = AsyncMock()
    return connector


class _MockConnector(AsyncMock):
    """The AsyncMock connector the other reindex tests use; the re-queue reads REQUEUE_PARKED from the class."""

    REQUEUE_PARKED = False


def _mock_connector(world: World) -> _MockConnector:
    connector = _MockConnector()
    connector.config_service = config_service(unreadable=True)
    connector.data_entities_processor = world.processor
    return connector


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("make", [_plain_connector, _mock_connector], ids=["base_connector", "mock"])
async def test_connector_without_scope_unchanged(mode: str, make: Callable[[World], object]) -> None:
    """Every record is reindexed as before, nothing is removed, and the (unreadable) config is never read."""
    world = _world()
    connector = make(world)
    service = reindex_service()
    serve_batches(service, mode, [_batch(world)])

    await _reindex(service, connector, mode)

    assert not _checks_filters_on_reindex(connector)
    assert world.deleted == []
    assert _queued(service, connector, world, mode) == ["rec-k1", "rec-x1", "rec-u1"]
    connector.config_service.get_config.assert_not_awaited()
    world.processor.get_records_by_parent.assert_not_awaited()


async def test_the_default_check_says_nothing() -> None:
    world = _world()
    assert await BaseConnector.records_outside_sync_filters(_plain_connector(world), _batch(world), FilterCollection()) is None
    assert _checks_filters_on_reindex(ScopedConnector(world, config_service()))


async def test_nested_folders_outside_in_one_batch_all_go() -> None:
    """The reindex deletes as the sync's removal does: a folder another one in the batch empties goes too."""
    world = World(
        record("top", folder=True), record("x", "top", folder=True), record("x-sub", "x", folder=True),
        record("k1", "top", status=QUEUED),
    )
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, "status", [[world.records[i] for i in ("rec-x", "rec-x-sub", "rec-k1")]])

    await _reindex(service, connector, "status")

    assert world.deleted == ["x-sub", "x"]
    assert _queued(service, connector, world, "status") == ["rec-k1"]


async def test_the_in_process_sync_lock_alone_keeps_everything_back() -> None:
    """A sync of this process whose app doc still reads IDLE (its status write failed, say)."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service(app_status=AppStatus.IDLE.value)
    serve_batches(service, "status", [_batch(world)])
    lock = connector_sync_lock(CONNECTOR_ID)
    await lock.acquire()
    try:
        await _reindex(service, connector, "status")
    finally:
        lock.release()

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1"]


async def test_a_sync_started_after_the_check_keeps_everything_back() -> None:
    """The sync may move a record back into scope after the batch was classified: each delete is refused as the
    processor refuses a reindex's write once its stamp trips (test_reindex_sync_ordering)."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, "status", [_batch(world)])
    check = connector.records_outside_sync_filters
    sync_started = False

    async def sync_starts_during_check(records: list, sync_filters: FilterCollection) -> SyncFilterCheck:
        nonlocal sync_started
        result = await check(records, sync_filters)
        sync_started = True
        return result

    connector.records_outside_sync_filters = sync_starts_during_check
    delete = world.processor.on_record_deleted.side_effect

    async def fenced_delete(record_id: str) -> bool:
        stamp = _REINDEX_STAMP.get()
        if stamp is not None:
            await stamp.check(AsyncMock(lock_app_if_unchanged=AsyncMock(return_value=not sync_started)))
        return await delete(record_id)

    world.processor.on_record_deleted.side_effect = fenced_delete

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert "rec-x1" in world.records
    assert _queued(service, connector, world, "status") == ["rec-k1"]


@pytest.mark.parametrize("doc", [None, {}], ids=["no-app-doc", "empty-app-doc"])
async def test_a_missing_app_doc_keeps_everything_back(doc: dict | None) -> None:
    """No app doc is no proof that no sync runs."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    service.graph_provider.get_document = AsyncMock(return_value=doc)
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert world.deleted == []
    assert _queued(service, connector, world, "status") == ["rec-k1"]


def _fail_at(where: str, service: EventService, connector: ScopedConnector) -> type[Exception]:
    if where == "placement":
        async def placement_fails(records: list) -> dict:
            raise ConnectionError("source unavailable")

        connector.folder_ancestry = placement_fails
        return ConnectionError
    if where == "saved-filters":
        connector.config_service = config_service(unreadable=True)
        return FilterSettingsUnavailableError
    service.graph_provider.get_document = AsyncMock(side_effect=GraphQueryError("graph down"))
    return GraphQueryError


@pytest.mark.parametrize("where", ["placement", "saved-filters", "app-read"])
@pytest.mark.parametrize("mode", MODES)
async def test_the_hook_failing_stops_the_reindex_with_nothing_removed_or_queued(mode: str, where: str) -> None:
    """The placement, the saved filters or the app doc failing stops the reindex before any status
    is reset; none is read as "nothing outside"."""
    world = _world()
    connector = ScopedConnector(world, config_service({CONFIG_PATH: saved_config("not_in", ["x"])}))
    service = reindex_service()
    serve_batches(service, mode, [_batch(world)])
    error = _fail_at(where, service, connector)

    with pytest.raises(error):
        await _reindex(service, connector, mode)

    assert world.deleted == []
    assert _queued(service, connector, world, mode) == []
    assert _reset(service) == set()


class _AfterBase(BaseConnector, FolderIdScoped):
    """A connector that lists the mixin after BaseConnector, whose own check checks nothing."""

    async def folder_ancestry(self, records: list) -> dict:
        return await self.world.ancestry(records)


async def _own_check(self: object, records: list, sync_filters: FilterCollection) -> SyncFilterCheck:
    return SyncFilterCheck(outside=frozenset(r.id for r in records))


class _OwnCheckAfterBase(BaseConnector, FolderIdScoped):
    # Assigned, not defined here, so a test can tell it from whatever replaced it after the class body.
    records_outside_sync_filters = _own_check


class _BeforeBase(FolderIdScoped, BaseConnector):
    async def folder_ancestry(self, records: list) -> dict:
        return await self.world.ancestry(records)


class _ForgetsTheRule(_AfterBase):
    """Its own coverage says complete and window-limited, and nothing about the folder filter."""

    def full_sync_coverage(self) -> FullSyncCoverage:
        return FullSyncCoverage(window_start_ms=1000)


for _cls in (_AfterBase, _OwnCheckAfterBase, _BeforeBase, _ForgetsTheRule):
    for _name in _cls.__abstractmethods__:
        setattr(_cls, _name, None)
    _cls.__abstractmethods__ = frozenset()


async def test_the_mixin_is_asked_whatever_the_order_of_the_bases() -> None:
    """Listed after BaseConnector the mixin's check still wins, so the reindex asks and removes."""
    world = _world()
    connector = object.__new__(_AfterBase)
    connector.__dict__.update(
        connector_id=CONNECTOR_ID, config_service=config_service({CONFIG_PATH: saved_config("not_in", ["x"])}),
        data_entities_processor=world.processor, logger=logging.getLogger("test.folder_scope"), world=world,
        reindex_records=AsyncMock(), requeue_records=AsyncMock(),
    )
    service = reindex_service()
    serve_batches(service, "status", [_batch(world)])

    await _reindex(service, connector, "status")

    assert _AfterBase.records_outside_sync_filters is FolderIdScoped.records_outside_sync_filters
    assert _checks_filters_on_reindex(connector)
    assert world.deleted == ["x1"]
    assert _queued(service, connector, world, "status") == ["rec-k1"]


def test_a_check_of_the_connectors_own_is_kept_in_either_order() -> None:
    class Before(FolderIdScoped, BaseConnector):
        records_outside_sync_filters = _own_check

    class Later(_AfterBase):
        pass

    assert _OwnCheckAfterBase.records_outside_sync_filters is _own_check
    assert Before.records_outside_sync_filters is _own_check
    assert Later.records_outside_sync_filters is FolderIdScoped.records_outside_sync_filters


def _connector_of(cls: type, world: World) -> FolderIdScoped:
    connector = object.__new__(cls)
    connector.__dict__.update(
        connector_id=CONNECTOR_ID, config_service=config_service(), data_entities_processor=world.processor,
        logger=logging.getLogger("test.folder_scope"), world=world,
    )
    return connector


def _filter_world() -> World:
    return World(*(record(x, parent, folder=folder) for x, parent, folder in (
        ("top", None, True), ("a", "top", True), ("a1", "a", False), ("hr", "top", True), ("hr1", "hr", False),
        ("z", "top", True), ("z1", "z", False),
    )))


async def _full_sync_unlinks(connector: FolderIdScoped, world: World, written: set[str]) -> bool:
    """The platform's step after a full sync: whether it unlinks what the sync did not write."""
    seen = FullSyncSeen()
    for external_id in written:
        seen.add(CollectionNames.RECORDS.value, world.external(external_id).id)
    graph = AsyncMock()
    graph.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))
    try:
        await sync_runner._unlink_what_full_sync_missed(connector, CONNECTOR_ID, graph, logging.getLogger("test"), seen)
    finally:
        sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(CONNECTOR_ID)
    return graph.unlink_nodes_missed_by_full_sync.await_count > 0


@pytest.mark.parametrize("cls", [_AfterBase, _BeforeBase, _ForgetsTheRule],
                         ids=["after-base", "before-base", "own-coverage-forgets-the-rule"])
async def test_a_full_sync_with_a_typo_beside_a_found_folder_unlinks_nothing(cls: type) -> None:
    """While a chosen folder is missing nothing outside the folders found was written, so the platform must unlink
    nothing the run did not write: the mixin makes the coverage not complete itself, whatever the connector says."""
    world = _filter_world()
    connector = _connector_of(cls, world)
    s = connector.folder_scope(FilterCollection.from_dict(
        {"folder_ids": {"operator": "in", "type": "list", "value": ["a", "hr-typo"]}}
    )).locate({"a": Ancestry("a", ("top",))})
    assert await connector.remove_records_outside_folder_scope(s) == ScopeRemoval(held=True)

    coverage = connector.full_sync_coverage()

    assert coverage.complete is False
    assert coverage.window_start_ms == (1000 if cls is _ForgetsTheRule else None), "the rest of what it said stands"
    assert not await _full_sync_unlinks(connector, world, {"top", "a", "a1"})


@pytest.mark.parametrize("cls", [_AfterBase, _ForgetsTheRule], ids=["after-base", "own-coverage"])
async def test_once_every_chosen_folder_is_found_the_full_sync_unlinks_as_before(cls: type) -> None:
    world = _filter_world()
    connector = _connector_of(cls, world)
    s = connector.folder_scope(FilterCollection.from_dict(
        {"folder_ids": {"operator": "in", "type": "list", "value": ["a"]}}
    )).locate({"a": Ancestry("a", ("top",))})
    assert await connector.remove_records_outside_folder_scope(s) == ScopeRemoval(removed=4)

    assert connector.full_sync_coverage().complete is True
    assert await _full_sync_unlinks(connector, world, {"top", "a", "a1"})


@pytest.mark.parametrize("last", ["found-outside", "whole-pass"])
async def test_the_coverage_follows_the_last_scope_a_removal_was_given(last: str) -> None:
    """A run can call both removals: the scope given last decides, so a found-outside call with a chosen folder
    missing makes the coverage not complete, and one with every chosen folder found makes it complete again."""
    world = _filter_world()
    connector = _connector_of(_AfterBase, world)

    def include(*ids: str) -> FolderIdScope:
        return connector.folder_scope(FilterCollection.from_dict(
            {"folder_ids": {"operator": "in", "type": "list", "value": list(ids)}}
        )).locate({"a": Ancestry("a", ("top",))})

    held, full = include("a", "hr-typo"), include("a")
    if last == "found-outside":
        await connector.remove_records_outside_folder_scope(full)
        assert connector.full_sync_coverage().complete is True
        assert await connector.remove_records_found_outside(held, []) == ScopeRemoval()
        assert connector.full_sync_coverage().complete is False
        await connector.remove_records_found_outside(full, [])
    else:
        await connector.remove_records_found_outside(held, [])
        assert connector.full_sync_coverage().complete is False
        await connector.remove_records_outside_folder_scope(full)
    assert connector.full_sync_coverage().complete is True
