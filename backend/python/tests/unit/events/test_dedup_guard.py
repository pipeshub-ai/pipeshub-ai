"""A duplicate attaches to a finished twin only under the virtual record's guard, after reading the twin again, and only while
the virtual record still has points; a twin of a connector being deleted is never reused."""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.events.events import AttachAborted
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vrid_race_world import (
    COLL,
    CONN_X,
    DUP,
    OWN,
    TWIN,
    V,
    World,
    bind_leases,
)

if TYPE_CHECKING:
    from tests.support.lease_fakes import OwnedLeases

KEY = f"record:vrid:org-1:{V}"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> OwnedLeases:
    fake = bind_leases(monkeypatch, "distributed")
    assert fake is not None
    return fake


@pytest_asyncio.fixture
async def world(fake: OwnedLeases) -> World:
    w = World(InMemoryVectorDBService())
    await w.seed()
    return w


def _no_vrid_write(world: World) -> None:
    assert world.dup()["virtualRecordId"] == OWN
    assert world.dup()["indexingStatus"] != ProgressStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_twin_of_deleting_connector_is_not_reused() -> None:
    """Before any reuse or wait: a twin whose connector is being deleted is about to lose its points and content."""
    from tests.unit.events.test_events import _make_event_processor

    md5 = hashlib.md5(b"x").hexdigest()
    for status in (ProgressStatus.COMPLETED.value, ProgressStatus.IN_PROGRESS.value):
        ep, _, _, gp = _make_event_processor()
        gp.find_duplicate_records.return_value = [{
            "_key": "twin", "orgId": "org-1", "connectorId": CONN_X, "virtualRecordId": V, "md5Checksum": md5,
            "indexingStatus": status, "extractionStatus": ProgressStatus.COMPLETED.value,
        }]

        async def get_document(key: str, collection: str, **_k: object) -> dict[str, Any] | None:
            return {"_key": key, "status": "DELETING"} if collection == CollectionNames.APPS.value else None

        gp.get_document = AsyncMock(side_effect=get_document)
        ep.update_record_fields = AsyncMock(return_value=True)
        doc = {"_key": "r1", "orgId": "org-1", "virtualRecordId": OWN, "md5Checksum": md5, "recordType": "FILE", "sizeInBytes": 10}

        decision = await ep._check_duplicate_by_md5(b"x", doc)

        assert any(c.args[:2] == (CONN_X, CollectionNames.APPS.value) for c in gp.get_document.await_args_list)
        assert decision.skip_indexing is False and decision.virtual_record_id is None
        written = [c.args[1] for c in ep.update_record_fields.await_args_list]
        assert not any("virtualRecordId" in f or f.get("indexingStatus") == ProgressStatus.QUEUED.value for f in written)


@pytest.mark.asyncio
async def test_twin_gone_on_reread_under_lease(world: World) -> None:
    selected = world.selected_twin()
    world.graph.records.pop(TWIN)

    decision = await world.attach(selected)

    assert decision.skip_indexing is False
    _no_vrid_write(world)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["trashed", "other-vrid", "not-finished"])
async def test_a_twin_that_changed_since_it_was_selected_is_not_reused(world: World, change: str) -> None:
    selected = world.selected_twin()
    world.graph.records[TWIN].update({
        "trashed": {"isDeleted": True},
        "other-vrid": {"virtualRecordId": "vr-new"},
        "not-finished": {"indexingStatus": ProgressStatus.IN_PROGRESS.value},
    }[change])

    decision = await world.attach(selected)

    assert decision.skip_indexing is False
    _no_vrid_write(world)


@pytest.mark.asyncio
@pytest.mark.parametrize(("dup_vrid", "rebuild"), [(OWN, False), (V, True)])
async def test_zero_points_before_attach_indexes_itself(world: World, dup_vrid: str, rebuild: bool) -> None:
    """A twin whose points are gone is not copied: ``rebuild_shared_vrid`` only when this record already names V."""
    world.db.collections[COLL].clear()
    world.dup()["virtualRecordId"] = dup_vrid

    decision = await world.attach()

    assert decision.skip_indexing is False
    assert decision.rebuild_shared_vrid is rebuild
    assert world.dup()["virtualRecordId"] == dup_vrid
    assert world.dup()["indexingStatus"] != ProgressStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_points_vanish_after_membership_sync_aborts_and_restores(world: World) -> None:
    """Only a connector purge deletes points without the guard; the check after the sync catches it."""
    restored: list[str] = []
    real_restore = world.ep._restore_identity_after_failed_attach

    async def purge_then_sync(_vrid: str) -> None:
        world.db.collections[COLL].clear()

    async def restore(key: str, prior: dict[str, Any], vrid: str | None) -> None:
        restored.append(key)
        await real_restore(key, prior, vrid)

    raised: list[type[BaseException]] = []
    real_attach = world.ep._attach_to_finished_twin

    async def attach(*a: Any, **k: Any) -> None:  # noqa: ANN401
        try:
            await real_attach(*a, **k)
        except Exception as e:
            raised.append(type(e))
            raise

    world.ep.sync_vector_membership = purge_then_sync
    world.ep._restore_identity_after_failed_attach = restore
    world.ep._attach_to_finished_twin = attach

    decision = await world.attach()

    assert raised == [AttachAborted]
    assert decision.skip_indexing is False
    assert restored == [DUP]
    _no_vrid_write(world)


@pytest.mark.asyncio
async def test_attach_runs_inside_lease(world: World, fake: OwnedLeases) -> None:
    """The guard is taken before the twin is read again and released after the status write."""
    events: list[tuple[str, bool]] = []
    real_get, real_update = world.graph.get_document, world.ep.update_record_fields

    async def get_document(key: str, collection: str, *a: object, **k: object) -> dict[str, Any] | None:
        if key == TWIN:
            events.append(("twin read", KEY in fake.owner))
        return await real_get(key, collection, *a, **k)

    async def update_record_fields(doc: dict[str, Any], fields: dict[str, Any], **k: object) -> bool:
        events.append(("status write" if "indexingStatus" in fields else "vrid write", KEY in fake.owner))
        return await real_update(doc, fields, **k)

    world.graph.get_document = get_document  # type: ignore[method-assign]
    world.ep.update_record_fields = update_record_fields

    decision = await world.attach()

    assert decision.skip_indexing is True
    assert events[0] == ("twin read", True)
    assert ("vrid write", True) in events
    assert all(inside for _, inside in events)
    assert fake.owner == {}
    assert world.dup()["virtualRecordId"] == V and world.dup()["indexingStatus"] == ProgressStatus.COMPLETED.value


@pytest.mark.asyncio
async def test_count_points_error_raises_not_attach(world: World) -> None:
    world.db.count_points = AsyncMock(side_effect=RuntimeError("vector store unreachable"))  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await world.attach()

    _no_vrid_write(world)


@pytest.mark.asyncio
async def test_a_store_without_count_is_probed_by_scroll(world: World) -> None:
    world.db.count_points = AsyncMock(side_effect=NotImplementedError)  # type: ignore[method-assign]

    assert (await world.attach()).skip_indexing is True

    world.db.collections[COLL].clear()
    world.dup().update({"virtualRecordId": OWN, "indexingStatus": ProgressStatus.IN_PROGRESS.value})
    assert (await world.attach()).skip_indexing is False
