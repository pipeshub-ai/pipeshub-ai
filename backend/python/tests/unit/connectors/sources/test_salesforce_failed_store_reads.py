"""A lookup in our own store that fails says nothing about Salesforce. No file is closed or left open by it for good, no
deleted record stays, and nothing that is done once counts as done.

On Neo4j and ArangoDB such a lookup answers with nothing unless the caller asks for the error, and so does the one for edges
on PostgreSQL. The steps and the entities processor are real; Salesforce and the store are in memory.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce import (
    connector,
    deletions,
    file_links,
    sight,
)
from app.ee.permission_sync import salesforce as permissions
from tests.support.trash_store import LIVE, TrashStore
from tests.unit.connectors.sources import test_salesforce_field_security as fields
from tests.unit.connectors.sources.test_salesforce_files_follow_their_record import (
    ACME,
    CASE,
    FILES,
    TestLeftBehindByAnEarlierVersion,
    _World,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    NOTES,
    TASK,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from app.sources.client.salesforce.salesforce import SalesforceResponse

# The lookups whose answer is empty when they fail, on one store or more, unless they are told to raise.
QUIET = ("get_nodes_by_field_in", "get_edges_from_node")


class _Outage:
    """The store fails from the ``first`` lookup of ``QUIET`` on, for ``many`` of them, counted while ``on``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, first: int, many: int = 1, *, only: str = "") -> None:
        self.first, self.many, self.seen, self.failed, self.on = first, many, 0, 0, True
        for name in QUIET:
            if only in name:
                monkeypatch.setattr(TrashStore, name, self._failing(getattr(TrashStore, name)))

    def _failing(self, lookup: Callable[..., Any]) -> Callable[..., Any]:
        async def answer(store: TrashStore, *args: object, raise_on_error: bool = False, **kwargs: object) -> list[dict[str, Any]]:
            if self.on:
                self.seen += 1
                if self.first <= self.seen < self.first + self.many:
                    self.failed += 1
                    if raise_on_error:
                        raise ConnectionError("the store went away")
                    return []
            return await lookup(store, *args, raise_on_error=raise_on_error, **kwargs)
        return answer


async def _sync_through(world: _World, outage: _Outage) -> None:
    """A normal sync that Salesforce lets see no file, with the outage in it."""
    world.org.refused = {FILES}
    with contextlib.suppress(ConnectionError, IncompleteSyncError):      # of the store, or of the files
        await world.connector.run_sync()
    outage.on = False
    world.org.refused = set()


@pytest.fixture
async def world() -> _World:
    world = _World()
    await world.sync()
    return world


@pytest.mark.parametrize("files_were_read", [True, False], ids=["files read before", "files refused since the last full sync"])
async def test_a_file_is_never_open_nor_left_closed_whichever_lookup_fails_while_its_deal_moves(
    monkeypatch: pytest.MonkeyPatch, files_were_read: bool,
) -> None:
    """The deal gets an account. Its file was in "Unlinked Deals", which everybody reads."""
    lookups = 0
    while True:
        world = _World()
        await world.sync()
        if not files_were_read:
            points = world.trash.graph.sync_points
            points.pop(next(key for key in points if key.endswith("/files")))
        world.put_under(ACME, "Opportunity", DEAL)
        with monkeypatch.context() as m:
            outage = _Outage(m, lookups + 1)
            await _sync_through(world, outage)
            if not outage.failed:
                break
        lookups += 1

        group, above = world.placed(world.item)
        assert above in ({DEAL}, {world.files_group}), f"lookup {lookups} failed: open to all who read {group}"
        await world.sync_without(FILES)
        assert world.placed(world.item) == (ACME, {DEAL}), f"lookup {lookups} failed, and the next sync did not put it right"
    assert lookups > 5


async def test_a_file_that_is_indexed_again_keeps_its_readers(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    file = await world.trash.processor.get_record_by_external_id(world.connector.connector_id, world.item)
    before = world.placed(world.item)
    asks = world.connector._takes_access_from_record

    async def asked(record_id: str) -> bool:
        with monkeypatch.context() as m:
            _Outage(m, 1, only="edges")
            return await asks(record_id)

    monkeypatch.setattr(world.connector, "_takes_access_from_record", asked)
    with pytest.raises(ConnectionError):
        await world.connector.reindex_records([file])

    assert world.placed(world.item) == before == ("UNASSIGNED-DEAL", {DEAL})


async def test_the_one_look_at_what_an_earlier_version_left_open_is_not_done_until_it_saw_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """No sync owes these files: the earlier version did not note them, and Salesforce has nothing new about them."""
    world = _World()
    await TestLeftBehindByAnEarlierVersion.staged(world, monkeypatch)
    for key, point in world.trash.graph.sync_points.items():
        if key.endswith("/owed_parent_backfill"):
            point.clear()
    with monkeypatch.context() as m:
        await _sync_through(world, _Outage(m, 1, only="nodes"))

    await world.sync_without(FILES)

    assert world.placed(world.item) == (ACME, {DEAL})


async def test_what_was_deleted_in_salesforce_goes_with_the_next_sync(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Salesforce's delete log is read from the last sync on, so a deletion stands in it for one sync only. With the trash
    switched off, a file whose record went alone would be handed to all who read the record's group."""
    world.trash.processor.config_service.get_config.return_value = {"featureFlags": {"ENABLE_SOFT_DELETE": False}}
    world.org.set_deleted(DEAL, deleted=True)
    world.org.set_deleted(f"{NOTES}-{TASK}", deleted=True)
    now, whole_log, asks = connector.get_epoch_timestamp_in_ms, world.org.s_object_get_deleted, deletions.SalesforceDeletions._records_by
    failed: list[str] = []
    first_asked_from: dict[str, str] = {}
    synced: list[int] = []

    async def log(sobject_api_name: str, version: str, start: str, end: str) -> SalesforceResponse:
        answer = await whole_log(sobject_api_name, version, start, end)
        if answer.data and first_asked_from.setdefault(sobject_api_name, start) != start:
            answer.data["deletedRecords"] = []
        return answer

    async def stored(self: deletions.SalesforceDeletions, *, field: str, values: list[str]) -> list[dict[str, Any]]:
        if field in failed:
            return await asks(self, field=field, values=values)
        failed.append(field)
        with monkeypatch.context() as m:
            _Outage(m, 1)
            return await asks(self, field=field, values=values)

    monkeypatch.setattr(connector, "get_epoch_timestamp_in_ms", lambda: now() + len(synced) * 3_600_000)
    monkeypatch.setattr(world.org, "s_object_get_deleted", log)
    monkeypatch.setattr(deletions.SalesforceDeletions, "_records_by", stored)
    for hour in range(4):
        synced.append(hour)
        with contextlib.suppress(ConnectionError):
            await world.connector.run_sync()
        assert world.trash.row(world.item) is None or world.trash.inherits_from(world.item) == {DEAL}
    assert failed == ["externalParentId", "externalRecordId"]

    assert [world.trash.row(i) for i in (DEAL, world.item, TASK, world.task_file)] == [None] * 4
    assert world.where(CASE, world.case_file) == [LIVE] * 2


@pytest.mark.parametrize(("field", "gone"), [
    ("OpportunityLineItem.UnitPrice", lambda w: all("unitPrices" not in e for e in w.line_items())),
    ("Task.Status", lambda w: w.stored(TASK).get("status") is None),
], ids=["the prices of a deal", "a task"])
async def test_a_field_hidden_now_goes_though_the_store_was_away_for_a_while(
    monkeypatch: pytest.MonkeyPatch, field: str, gone: Callable[[fields._World], bool],
) -> None:
    """A step that finds nothing stored has nothing to write again, and must not say it did."""
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", fields._linked, raising=False)
    first = 1
    while True:
        world = fields._World()
        await world.sync()
        assert not gone(world)
        world.org.hide(field)
        with monkeypatch.context() as m:
            outage = _Outage(m, first, many=6)
            with contextlib.suppress(ConnectionError):
                await world.connector.run_sync()
            outage.on = False
        if not outage.failed:
            break
        await world.sync()
        assert gone(world), f"the store was away from lookup {first} on"
        first += 3
    assert first > 6


@pytest.mark.parametrize("module", [connector, deletions, file_links, permissions, sight], ids=lambda m: m.__name__.rpartition(".")[2])
def test_every_lookup_that_can_fail_quietly_is_told_to_raise(module: ModuleType) -> None:
    quiet = {*QUIET, "get_edges_to_node", "get_edges_from_node_with_target_name", "get_nodes_by_filters", "get_all_app_users"}
    lookups = [
        call for call in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in quiet
    ]
    assert lookups
    assert [
        f"{call.func.attr}, line {call.lineno}" for call in lookups
        if not any(k.arg == "raise_on_error" and getattr(k.value, "value", None) is True for k in call.keywords)
    ] == []
