"""A duplicate attaching to a virtual record while the record it duplicates is deleted, trashed, or purged with its connector.

Each test pauses one side at the point where the window opens and runs the other into that window, then checks that no live COMPLETED
record is left pointing at a virtual record with no points or no stored content: the duplicate either kept the twin's vectors
and content, or indexes itself. Every test runs with the lease the indexing processes share and with the process-local
fallback. The repair of a record such a race left behind is in ``test_points_repair``.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.core.org_context import for_org
from app.modules.indexing import run as run_mod
from app.modules.indexing.vrid_guard import GuardedBatch
from app.modules.pipeline.duplicates import QueuedCopies
from app.services.vector_db.strategy import DeleteAction, DeleteContext, DeleteScope
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vrid_race_world import (
    COLL,
    CONN_X,
    CONN_Y,
    DUP,
    OWN,
    TWIN,
    V,
    World,
    bind_leases,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

WAIT_S = 5.0


@pytest.fixture(params=["distributed", "local"])
def lease_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    bind_leases(monkeypatch, request.param)
    return request.param


@pytest_asyncio.fixture
async def world(lease_mode: str, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(InMemoryVectorDBService())
    await w.seed()
    monkeypatch.setattr(run_mod, "_rewrite_or_delete_virtual_record", w.rewrite_or_delete)
    return w


async def _paused(world: World, gate: str, side: Awaitable[Any]) -> tuple[asyncio.Task, asyncio.Event]:
    """Start ``side`` and return once it waits at ``gate``, with the event that lets it go on."""
    reached, go = world.gates.arm(gate)
    task = asyncio.ensure_future(side)
    await asyncio.wait_for(reached.wait(), WAIT_S)
    return task, go


async def _still_waiting(task: asyncio.Task) -> None:
    await asyncio.sleep(0.2)
    assert not task.done(), "it waited for the virtual record's guard"


def _kept_the_twins_copy(world: World) -> None:
    dup = world.dup()
    assert dup["virtualRecordId"] == V and dup["indexingStatus"] == "COMPLETED"
    assert len(world.points_of(V)) == 3
    assert V in world.envelope and V in world.graph.mapping


def _indexes_itself(world: World, decision: Any) -> None:  # noqa: ANN401
    assert decision.skip_indexing is False
    assert world.dup()["virtualRecordId"] == OWN
    assert world.dup()["indexingStatus"] != "COMPLETED"


# ---------------------------------------------------------------- delete of the points


async def test_attach_during_a_points_delete_waits_and_then_indexes_itself(world: World) -> None:
    """The delete read no holder twice and is about to delete the points; the attach cannot write V in between."""
    selected = world.selected_twin()
    world.graph.records.pop(TWIN)  # the connector commits the graph delete, then publishes deleteRecord
    delete, go = await _paused(world, "points.delete", world.delete_twin())

    attach = asyncio.ensure_future(world.attach(selected))
    await _still_waiting(attach)
    assert world.dup()["virtualRecordId"] == OWN
    go.set()

    result, decision = await delete, await attach
    assert result["virtual_record_ids_deleted"] == 1
    assert world.points_of(V) == []
    _indexes_itself(world, decision)
    assert world.stranded() == []


@pytest.mark.parametrize("pause_at", ["dedup.reread", "dedup.vrid_written"])
async def test_attach_first_makes_the_delete_keep_points_and_content(world: World, pause_at: str) -> None:
    """The attach holds the guard from its re-read of the twin to its status write: the delete then sees it as a holder."""
    attach, go = await _paused(world, pause_at, world.attach())
    world.graph.records.pop(TWIN)

    delete = asyncio.ensure_future(world.delete_twin())
    await _still_waiting(delete)
    assert len(world.points_of(V)) == 3
    go.set()

    decision, result = await attach, await delete
    assert decision.skip_indexing is True
    assert result["virtual_record_ids_rewritten"] == 1 and result["virtual_record_ids_deleted"] == 0
    _kept_the_twins_copy(world)
    assert world.stranded() == []


async def test_without_the_guard_the_delete_strands_the_duplicate(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same race with the guards taken out: the harness reproduces the stranded copy."""

    @contextlib.asynccontextmanager
    async def no_guard(*_a: object, **_k: object):  # noqa: ANN202
        yield None

    @contextlib.asynccontextmanager
    async def no_batch_guard(_owner: str, org_id: str, ids: list[str]):  # noqa: ANN202
        yield GuardedBatch(org_id, list(ids), [], None, {})

    monkeypatch.setattr("app.events.events.guard_virtual_record", no_guard)
    monkeypatch.setattr(run_mod, "guard_virtual_record", no_guard)
    monkeypatch.setattr(run_mod, "guard_virtual_records", no_batch_guard)

    attach, go_attach = await _paused(world, "dedup.reread", world.attach())
    world.graph.records.pop(TWIN)
    delete, go_delete = await _paused(world, "points.delete", world.delete_twin())
    go_attach.set()
    assert (await attach).skip_indexing is True
    go_delete.set()
    await delete

    assert world.stranded() == [DUP]


# ---------------------------------------------------------------- release of the stored content


async def test_attach_during_the_content_release_waits_and_then_indexes_itself(world: World) -> None:
    """The release re-read no holder and is about to purge the envelope and drop the mapping row."""
    selected = world.selected_twin()
    world.graph.records.pop(TWIN)
    delete, go = await _paused(world, "release.checked", world.delete_twin())

    attach = asyncio.ensure_future(world.attach(selected))
    await _still_waiting(attach)
    go.set()

    await delete
    decision = await attach
    assert V not in world.envelope and V not in world.graph.mapping
    _indexes_itself(world, decision)
    assert world.stranded() == []


# ---------------------------------------------------------------- trash


async def test_attach_during_a_soft_delete_waits_and_then_indexes_itself(world: World) -> None:
    selected = world.selected_twin()
    world.graph.records[TWIN]["isDeleted"] = True  # trashed: committed before softDeleteRecords is published
    delete, go = await _paused(world, "points.delete", world.delete_twin(keep_mapping=True))

    attach = asyncio.ensure_future(world.attach(selected))
    await _still_waiting(attach)
    go.set()

    await delete
    decision = await attach
    assert world.points_of(V) == []
    assert V in world.envelope and V in world.graph.mapping, "a soft delete keeps both for the purge or a restore"
    _indexes_itself(world, decision)
    assert world.stranded() == []


async def test_attach_first_makes_the_soft_delete_keep_the_points(world: World) -> None:
    attach, go = await _paused(world, "dedup.vrid_written", world.attach())
    world.graph.records[TWIN]["isDeleted"] = True

    delete = asyncio.ensure_future(world.delete_twin(keep_mapping=True))
    await _still_waiting(delete)
    go.set()

    assert (await attach).skip_indexing is True
    result = await delete
    assert result["virtual_record_ids_rewritten"] == 1
    _kept_the_twins_copy(world)
    assert world.stranded() == []


async def test_a_copy_is_not_promoted_onto_a_twin_trashed_under_the_promotion(world: World) -> None:
    """The promotion read the twin as live; the twin is trashed and its points deleted before the promotion takes the guard."""
    dup = world.dup()
    dup.update({"indexingStatus": "QUEUED", "virtualRecordId": None})
    copies = QueuedCopies(world.graph, None, world.pipeline.logger)
    promote, go_promote = await _paused(world, "apps.read", copies.release([TWIN]))

    world.graph.records[TWIN]["isDeleted"] = True
    delete, go_delete = await _paused(world, "points.delete", world.delete_twin(keep_mapping=True))
    go_promote.set()
    await _still_waiting(promote)
    go_delete.set()
    await delete
    await promote

    assert world.points_of(V) == []
    assert dup["indexingStatus"] == "QUEUED" and dup["virtualRecordId"] is None
    assert world.stranded() == []


# ---------------------------------------------------------------- connector purge


def _purge_scope(world: World) -> None:
    world.pipeline.collection_registry.resolve_delete_scope = AsyncMock(return_value=DeleteScope(
        action=DeleteAction.FILTERED_DELETE, collection_names=[COLL], filter_field="connectorIds", filter_values=[CONN_X],
    ))


async def _delete_connector_x(world: World) -> dict[str, Any]:
    world.graph.apps[CONN_X]["status"] = "DELETING"
    world.graph.records.pop(TWIN, None)
    with for_org(world.dup()["orgId"], job="t"):
        return await world.pipeline.purge_connector(DeleteContext(org_id=world.dup()["orgId"], connector_id=CONN_X))


async def test_connector_purge_between_the_vrid_write_and_the_sync_aborts_the_attach(world: World) -> None:
    """Pass 1 deletes the points that carry only connector X, with no guard and no graph read; the attach finds them gone
    after its membership sync, undoes itself and indexes the record itself."""
    _purge_scope(world)
    attach, go = await _paused(world, "dedup.vrid_written", world.attach())

    await _delete_connector_x(world)
    assert world.points_of(V) == []
    assert V in world.graph.mapping, "the reclaim found V guarded by the attach and kept its row"
    go.set()

    _indexes_itself(world, await attach)
    assert world.stranded() == []


async def test_attach_before_the_connector_purge_keeps_the_points_for_the_other_connector(world: World) -> None:
    _purge_scope(world)
    assert (await world.attach()).skip_indexing is True

    await _delete_connector_x(world)

    assert [p.payload["connectorIds"] for p in world.points_of(V)] == [[CONN_Y]] * 3
    _kept_the_twins_copy(world)
    assert world.stranded() == []


async def test_a_twin_of_a_deleting_connector_is_not_reused(world: World) -> None:
    world.graph.apps[CONN_X]["status"] = "DELETING"

    decision = await world.attach()

    _indexes_itself(world, decision)
    assert len(world.points_of(V)) == 3
