"""Every delete or release of a virtual record's points, stored content or mapping row runs under the virtual record's guard,
and never without it: a busy guard defers the delete, a lease store that is down fails it (the event is retried)."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import EmbeddingDeletionError
from app.modules.indexing import run as run_mod
from app.modules.indexing import vrid_guard
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.transformers.vectorstore import VirtualRecordBusy
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vrid_race_world import COLL, DUP, ORG, TWIN, V, World, bind_leases

if TYPE_CHECKING:
    from tests.support.lease_fakes import OwnedLeases

W, Z = "vr-w", "vr-z"


def _key(vrid: str) -> str:
    return f"record:vrid:{ORG}:{vrid}"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> OwnedLeases:
    fake = bind_leases(monkeypatch, "distributed")
    assert fake is not None
    vrid_guard.messaging_env.record_lease_wait_seconds = 0.3
    return fake


@pytest_asyncio.fixture
async def world(fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(InMemoryVectorDBService())
    await w.seed()
    w.graph.records.pop(TWIN)
    w.graph.records.pop(DUP)
    await w.add_virtual_record(W)
    await w.add_virtual_record(Z)
    monkeypatch.setattr(run_mod, "_rewrite_or_delete_virtual_record", w.rewrite_or_delete)
    return w


def _gone(world: World, vrid: str) -> bool:
    return not world.points_of(vrid) and vrid not in world.graph.mapping and vrid not in world.envelope


def _intact(world: World, vrid: str) -> bool:
    return bool(world.points_of(vrid)) and vrid in world.graph.mapping and vrid in world.envelope


async def test_single_vrid_busy_raises_busy_not_embedding_error(world: World, fake: OwnedLeases) -> None:
    """``deleteRecord``: the delivery goes back without an attempt counted, and nothing is deleted meanwhile."""
    fake.owner[_key(V)] = "dedup:another"
    with pytest.raises(VirtualRecordBusy):
        await world.pipeline.bulk_delete_embeddings([V], org_id=ORG)
    assert _intact(world, V)


async def test_batch_busy_vrids_retried_singly_then_skipped(world: World, fake: OwnedLeases) -> None:
    fake.owner[_key(W)] = "dedup:stays"
    fake.owner[_key(Z)] = "dedup:finishes"

    async def z_finishes() -> None:
        await asyncio.sleep(0.1)
        del fake.owner[_key(Z)]

    finishing = asyncio.ensure_future(z_finishes())
    result = await world.pipeline.bulk_delete_embeddings([V, W, Z], org_id=ORG)
    await finishing

    assert result["success"] is True and result["virtual_record_ids_deleted"] == 2
    assert _gone(world, V) and _gone(world, Z)
    assert _intact(world, W), "still busy after the wait: its row stays for the orphan sweep"
    assert fake.owner == {_key(W): "dedup:stays"}


async def test_busy_vrids_share_one_wait(world: World, fake: OwnedLeases) -> None:
    """Retries of busy virtual records wait one record lease wait in all, not one each."""
    fake.owner[_key(W)] = "dedup:stays"
    fake.owner[_key(Z)] = "dedup:stays"
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await world.pipeline.bulk_delete_embeddings([V, W, Z], org_id=ORG)
    # wall-clock-ok: one shared wait is 0.3 s and two serial ones 0.6 s; the bound tells them apart
    assert loop.time() - started < 0.5, "two serial waits would take 0.6 s"
    assert result["success"] is True and result["virtual_record_ids_deleted"] == 1
    assert _intact(world, W) and _intact(world, Z)


async def test_lost_lease_before_delete_skips_that_vrid(world: World, fake: OwnedLeases) -> None:
    # Reads: V and W, then the confirming V and W. The lease on V lapses after them, before the delete.
    reached, go = world.gates.arm("holders.read.3")
    delete = asyncio.ensure_future(world.pipeline.bulk_delete_embeddings([V, W], org_id=ORG))
    await asyncio.wait_for(reached.wait(), 5)
    fake.owner[_key(V)] = "a newer run"
    go.set()
    result = await delete

    assert result["virtual_record_ids_deleted"] == 1
    assert _intact(world, V)
    assert _gone(world, W)


async def test_holder_appears_under_lease_rewrites_not_deletes(world: World) -> None:
    """A holder seen by the confirming read (it wrote its VRID before the delete took the guard, read lagging) is kept."""
    reached, go = world.gates.arm("holders.read.0")
    delete = asyncio.ensure_future(world.pipeline.bulk_delete_embeddings([V], org_id=ORG))
    await asyncio.wait_for(reached.wait(), 5)
    world.graph.records["late"] = {"_key": "late", "orgId": ORG, "virtualRecordId": V, "indexingStatus": "COMPLETED"}
    go.set()
    result = await delete

    assert result["virtual_record_ids_rewritten"] == 1 and result["virtual_record_ids_deleted"] == 0
    assert _intact(world, V)


async def test_soft_delete_keep_mapping_still_guarded(world: World, fake: OwnedLeases) -> None:
    fake.owner[_key(V)] = "dedup:another"
    with pytest.raises(VirtualRecordBusy):
        await world.pipeline.bulk_delete_embeddings([V], org_id=ORG, keep_mapping=True)
    assert _intact(world, V)

    del fake.owner[_key(V)]
    result = await world.pipeline.bulk_delete_embeddings([V], org_id=ORG, keep_mapping=True)
    assert result["virtual_record_ids_deleted"] == 1
    assert _key(V) in fake.acquired
    assert not world.points_of(V) and V in world.graph.mapping and V in world.envelope


async def test_a_lease_store_that_is_down_fails_the_delete_and_deletes_nothing(world: World, fake: OwnedLeases) -> None:
    fake.acquire_error = ConnectionError("lease store unreachable")
    with pytest.raises(EmbeddingDeletionError):
        await world.pipeline.bulk_delete_embeddings([V, W], org_id=ORG)
    assert _intact(world, V) and _intact(world, W)


async def test_rewrite_or_delete_takes_guard(world: World, fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    async def rewrite(*_a: Any, **_k: Any) -> str:  # noqa: ANN401
        seen.append(dict(fake.owner))
        return "deleted"

    monkeypatch.setattr(run_mod, "_rewrite_or_delete_virtual_record", rewrite)
    with for_org(ORG, job="test"):
        assert await world.pipeline.rewrite_or_delete_vector_membership(V) == "deleted"
        assert list(seen[0]) == [_key(V)] and seen[0][_key(V)].startswith("rewrite:")

        fake.owner[_key(V)] = "dedup:another"
        with pytest.raises(VirtualRecordBusy):
            await world.pipeline.rewrite_or_delete_vector_membership(V)
    assert len(seen) == 1


async def test_forget_mappings_takes_guard_reentrant(world: World, fake: OwnedLeases) -> None:
    fake.owner[_key(W)] = "dedup:another"
    failed = await world.pipeline._forget_virtual_record_mappings([V, W], org_id=ORG)
    assert failed == [W]
    assert V not in world.graph.mapping and V not in world.envelope
    assert W in world.graph.mapping and W in world.envelope

    fake.acquired.clear()
    async with guard_virtual_record("delete:outer", ORG, Z):
        assert await world.pipeline._forget_virtual_record_mappings([Z], org_id=ORG) == []
    assert fake.acquired == [_key(Z)], "the release nested in the delete's guard takes nothing again"
    assert Z not in world.graph.mapping


async def test_purge_reclaim_under_guard_busy_kept(world: World, fake: OwnedLeases) -> None:
    world.db.collections[COLL] = {k: p for k, p in world.db.collections[COLL].items() if k.startswith(f"{W}-")}
    fake.owner[_key(W)] = "dedup:another"
    fake.owner[_key(Z)] = "dedup:another"

    with for_org(ORG, job="t"):
        kept = await world.pipeline._reclaim_unpointed([COLL], [V, W, Z], ORG)

    assert sorted(kept) == [W, Z]
    assert V not in world.graph.mapping
    assert W in world.graph.mapping and Z in world.graph.mapping


async def test_purge_reclaim_confirms_its_leases_before_the_release(
    world: World, fake: OwnedLeases, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease that lapsed while the reclaim proved the points gone may now be a duplicate's attach: its content stays."""
    world.db.collections[COLL] = {}
    prove = world.pipeline._vrids_without_surviving_points

    async def prove_then_lapse(collections: Any, ids: Any) -> list[str]:  # noqa: ANN401
        found = await prove(collections, ids)
        fake.owner[_key(V)] = "dedup:attach"
        return found

    monkeypatch.setattr(world.pipeline, "_vrids_without_surviving_points", prove_then_lapse)
    with for_org(ORG, job="t"):
        kept = await world.pipeline._reclaim_unpointed([COLL], [V, W], ORG)

    assert kept == [V]
    assert V in world.graph.mapping and V in world.envelope
    assert W not in world.graph.mapping
