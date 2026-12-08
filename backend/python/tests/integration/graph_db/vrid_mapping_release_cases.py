"""Release of an abandoned virtual record, run on a real graph store (the same cases on Neo4j, ArangoDB and PostgreSQL).

The vector store and the blob storage are recording fakes: what is checked is what the graph keeps and removes. ``bind`` gives the
org scope a store needs around its calls (PostgreSQL files every read and write under the bound org).
"""
from __future__ import annotations

import statistics
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

import pytest

from app.services.vector_db import membership
from tests.support.vrid_release_world import MAPPING, RECORDS, World

Bind = Callable[[str], AbstractContextManager]
ORG = "a1b2c3d4e5f60718293a4b5c"


def _vrid() -> str:
    return f"release-it-{uuid.uuid4().hex[:12]}"


def unscoped(_org: str) -> AbstractContextManager:
    return nullcontext()


async def _row(world: World, bind: Bind, vrid: str, org: str = ORG) -> dict[str, Any] | None:
    with bind(org):
        return await world.graph.get_document(vrid, MAPPING)


async def _write_row(world: World, bind: Bind, vrid: str, org: str = ORG) -> None:
    with bind(org):
        await world.graph.batch_upsert_nodes([{"id": vrid, "orgId": org, "documentId": "doc-1"}], MAPPING)


def _trashed_record(key: str, vrid: str) -> dict[str, Any]:
    """A record in the trash that holds a copy, with every field the record schema asks for."""
    return {
        "id": key, "orgId": ORG, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
        "origin": "CONNECTOR", "connectorName": "WEB", "connectorId": f"conn-{ORG}", "version": 0,
        "virtualRecordId": vrid, "isDeleted": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }


async def an_abandoned_mapping_row_is_removed(provider: Any, bind: Bind) -> None:  # noqa: ANN401
    world = World(graph=provider)
    vrid = _vrid()
    await _write_row(world, bind, vrid)
    assert await _row(world, bind, vrid) is not None

    assert await world.pipeline.release_abandoned_virtual_record(ORG, vrid) == "deleted"

    assert await _row(world, bind, vrid) is None
    assert world.blobs.purges == [(ORG, vrid)]


async def removing_by_a_key_field_is_refused(provider: Any, bind: Bind) -> None:  # noqa: ANN401
    vrid = _vrid()
    with bind(ORG):
        await provider.batch_upsert_nodes([{"id": vrid, "orgId": ORG, "kind": vrid, "documentId": "doc-1"}], MAPPING)
        for field in ("_key", "_id", "id"):
            with pytest.raises(ValueError, match="delete_nodes"):
                await provider.remove_nodes_by_field(MAPPING, field, field_value=vrid)
        assert await provider.get_document(vrid, MAPPING) is not None
        # a field that is not a key still deletes
        assert await provider.remove_nodes_by_field(MAPPING, "kind", field_value=vrid) == 1
        assert await provider.get_document(vrid, MAPPING) is None


async def the_release_of_an_abandoned_copy_leaves_nothing(provider: Any, bind: Bind, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    held = World(graph=provider)
    held_vrid = _vrid()
    await _write_row(held, bind, held_vrid)
    with bind(ORG):
        await provider.batch_upsert_nodes([_trashed_record(f"rec-{held_vrid}", held_vrid)], RECORDS)
    # control: a record in the trash still holds the copy, so nothing of its stored content or its row goes
    await held.pipeline.release_abandoned_virtual_record(ORG, held_vrid)
    assert held.blobs.purges == []
    assert await _row(held, bind, held_vrid) is not None
    with bind(ORG):
        await provider.delete_nodes([f"rec-{held_vrid}"], RECORDS)

    timings: list[float] = []
    for _ in range(20):
        world = World(graph=provider)
        vrid = _vrid()
        started = time.perf_counter()
        outcome = await world.pipeline.release_abandoned_virtual_record(ORG, vrid)  # no row: the tombstone is its handle
        timings.append(time.perf_counter() - started)
        assert outcome == "deleted"
        assert world.vectors.deletes == 1 and world.blobs.purges == [(ORG, vrid)]
        assert await _row(world, bind, vrid) is None
    timings.sort()
    print(f"release_abandoned_virtual_record p50={statistics.median(timings) * 1000:.1f}ms p95={timings[int(len(timings) * 0.95) - 1] * 1000:.1f}ms n={len(timings)}")  # noqa: T201


async def a_failed_purge_leaves_a_tombstone(provider: Any, bind: Bind) -> None:  # noqa: ANN401
    world = World(graph=provider)
    world.blobs.fail = {1}
    vrid = _vrid()

    assert await world.pipeline.release_abandoned_virtual_record(ORG, vrid) == "content_pending"

    row = await _row(world, bind, vrid)
    assert row is not None and row.get("orgId") == ORG, "the tombstone is readable after the failed purge"
    # the sweep reads the tombstone's org, purges, and removes it
    with bind(ORG):
        assert await world.cleanup.release_virtual_records([vrid], org_id=ORG) == []
    assert await _row(world, bind, vrid) is None
    assert world.blobs.purges == [(ORG, vrid), (ORG, vrid)]


async def a_tombstone_written_under_one_org_is_absent_under_another(provider: Any, bind: Bind) -> None:  # noqa: ANN401
    world = World(graph=provider)
    vrid = _vrid()
    world.blobs.fail = {1}
    await world.pipeline.release_abandoned_virtual_record(ORG, vrid)

    assert await _row(world, bind, vrid, ORG) is not None
    assert await _row(world, bind, vrid, "ffffffffffffffffffffffff") is None
    with bind(ORG):
        await provider.delete_nodes([vrid], MAPPING)
