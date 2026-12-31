# ruff: noqa: ANN401
"""Finishing a record's copies on the three graph stores: the delivery that promotes them does a bounded part, the recovery
sweep the rest, and neither leaves a copy out, gives one to another organisation or goes over the copies of earlier promotions.

Runs in backend-matrix on both graph jobs and, its PostgreSQL cases, in pg-runtime. MANY_COPIES sets the number of copies."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.modules.indexing import duplicate_reconcile
from app.modules.indexing.duplicate_reconcile import (
    DuplicateReconciler,
    retry_pending_duplicate_reconciles,
)
from app.modules.pipeline import duplicates
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    DUPLICATE_RECONCILE_PENDING_FIELD,
)
from app.services.messaging.kafka.handlers import record as record_module
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.record_handler import make_record_handler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

RECORDS, TOPICS, EDGES = CollectionNames.RECORDS.value, CollectionNames.TOPICS.value, CollectionNames.BELONGS_TO_TOPIC.value
COPIES = int(os.environ.get("MANY_COPIES", "40"))
logger = logging.getLogger("many-copies-it")


class World:
    def __init__(self, graph: Any, org: str) -> None:
        self.graph, self.org, self.vrid, self.md5 = graph, org, f"vr-{org}", f"md5-{org}"
        self.copied: list[str] = []
        self.copy_s = 0.0
        copy = graph.copy_document_relationships

        async def slow_copy(source: str, target: str, **kwargs: Any) -> bool:
            await asyncio.sleep(self.copy_s)
            self.copied.append(target)
            return await copy(source, target, **kwargs)

        self.view = MagicMock(wraps=graph)
        self.view.copy_document_relationships = slow_copy

    def key(self, name: str) -> str:
        return f"{name}-{self.org}"

    async def put(self, *names: str, org: str | None = None, **fields: Any) -> None:
        rows = [{
            "id": self.key(name), "orgId": org or self.org, "recordName": name, "externalRecordId": self.key(name), "recordType": "FILE",
            "origin": "CONNECTOR", "connectorName": "WEB", "connectorId": f"conn-{self.org}", "version": 0, "isDeleted": False,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "md5Checksum": self.md5, "sizeInBytes": 10, **fields,
        } for name in names]
        assert await self.graph.batch_upsert_nodes(rows, collection=RECORDS)

    async def indexed(self, *names: str, **fields: Any) -> None:
        await self.put(*names, indexingStatus="COMPLETED", extractionStatus="COMPLETED", virtualRecordId=self.vrid, contentRev="rev-1", **fields)

    async def get(self, name: str) -> dict[str, Any]:
        return await self.graph.get_document(self.key(name), RECORDS)

    async def with_topic(self) -> set[str]:
        """The records linked to the twin's topic, by name."""
        found = set()
        for name in [f"copy-{n:04}" for n in range(COPIES)] + ["foreign"]:
            for row in await self.graph.get_taxonomy_entities_for_record(self.key(name)):
                if row.get("entityId") == self.key("topic"):
                    found.add(name)
        return found

    def handler(self) -> Any:
        handler = make_record_handler()
        handler.logger = logger
        handler._entities_owed = AsyncMock(return_value=False)
        handler.event_processor.graph_provider = self.view
        handler.event_processor.sync_vector_membership = AsyncMock()
        handler.event_processor.sink_orchestrator = MagicMock(sync_entities_for_duplicate=AsyncMock(return_value=True))
        return handler

    async def release(self) -> float:
        started = time.monotonic()
        with for_org(self.org, job="many-copies-test"):
            await self.handler()._release_queued_copies(self.key("twin"))
        return time.monotonic() - started

    async def sweep(self, passes: int) -> None:
        handler, now = self.handler(), int(time.time() * 1000)
        rows = [{**await self.get("twin"), "_key": self.key("twin")}]
        # This record only: another test's may be due in the same store. What the store itself lists is asserted by the caller.
        self.view.get_records_pending_duplicate_reconcile = AsyncMock(return_value=rows)
        await retry_pending_duplicate_reconciles(
            graph_provider=self.view, logger=logger, page_size=10, now_ms=lambda: now + 2 * DUPLICATE_RECONCILE_GRACE_MS + passes * 60_000,
            reconciler=DuplicateReconciler(
                graph_provider=self.view, sink=handler.event_processor.sink_orchestrator,
                sync_vector_membership=handler.event_processor.sync_vector_membership, logger=logger,
            ),
        )


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setattr(duplicates, "copy_is_of", AsyncMock(return_value=True))
    monkeypatch.setattr(duplicates, "notify_record_indexed", AsyncMock())
    monkeypatch.setattr(duplicate_reconcile, "_unfinished", {})
    async with contextlib.AsyncExitStack() as cleanup:
        if request.param == "postgres":
            graph, _db, org = await cleanup.enter_async_context(connect_postgres(logger))
        else:
            org = f"org-{uuid.uuid4().hex[:10]}"
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "many_copies_it"))
                await graph.ensure_pipeline_schema()
            except Exception as exc:
                backend_unavailable(request.param, exc)
            cleanup.push_async_callback(graph.disconnect)
        world = World(graph, org)
        await graph.batch_upsert_nodes([{"id": world.key("topic"), "name": "T", "orgId": org}], collection=TOPICS)
        await world.indexed("twin")
        await graph.batch_create_edges([{
            "from_id": world.key("twin"), "from_collection": RECORDS, "to_id": world.key("topic"), "to_collection": TOPICS, "createdAtTimestamp": 1,
        }], collection=EDGES)
        try:
            yield world
        finally:
            if request.param != "postgres":
                names = ["twin", "foreign", *(f"copy-{n:04}" for n in range(COPIES))]
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges([world.key(n) for n in names], RECORDS)
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges([world.key("topic")], TOPICS)


def _names(count: int, start: int = 0) -> list[str]:
    return [f"copy-{n:04}" for n in range(start, count)]


async def test_many_waiting_copies_are_finished_by_the_delivery_and_the_sweep(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.put(*_names(COPIES), indexingStatus="QUEUED", extractionStatus="NOT_STARTED")
    world.copy_s = 0.02
    slice_s = COPIES * world.copy_s / 5
    for module in (record_module, duplicate_reconcile):
        monkeypatch.setattr(module, "RECONCILE_SLICE_S", slice_s)
    monkeypatch.setattr(duplicate_reconcile, "RECONCILE_PASS_S", slice_s)

    took = await world.release()

    twin = await world.get("twin")
    assert twin["indexingStatus"] == "COMPLETED" and twin[DUPLICATE_RECONCILE_PENDING_FIELD] is True
    assert 0 < len(world.copied) < COPIES
    for name in _names(COPIES):
        copy = await world.get(name)
        assert (copy["indexingStatus"], copy["virtualRecordId"]) == ("COMPLETED", world.vrid)
    with for_org(world.org, job="many-copies-test"):
        far = int(time.time() * 1000) + 2 * DUPLICATE_RECONCILE_GRACE_MS
        due = await world.graph.get_records_pending_duplicate_reconcile(due_before_ms=far, limit=10_000)
    assert world.key("twin") in {row["_key"] for row in due}
    inline = len(world.copied)

    await world.sweep(1)
    assert (await world.get("twin"))[DUPLICATE_RECONCILE_PENDING_FIELD] is True  # one pass is one slice
    # A copy already passed and one still ahead are deleted meanwhile.
    gone = {_names(COPIES)[0], _names(COPIES)[-1]}
    await world.graph.delete_nodes_and_edges([world.key(n) for n in gone], RECORDS)
    passes = 1
    while (await world.get("twin"))[DUPLICATE_RECONCILE_PENDING_FIELD]:
        passes += 1
        assert passes < 60
        await world.sweep(passes)

    assert await world.with_topic() == set(_names(COPIES)) - gone
    swept = world.copied[inline:]
    assert len(swept) == len(set(swept)) == COPIES - 1  # each once: a pass goes on where the last one stopped
    logger.warning("release %.2f s (%d copies), %d sweep passes for %d copies", took, inline, passes, COPIES)


async def test_a_promotion_reconciles_its_own_copy_and_none_of_another_organisation(world: World) -> None:
    await world.indexed(*_names(COPIES - 1))
    await world.put(_names(COPIES)[-1], indexingStatus="QUEUED", extractionStatus="NOT_STARTED")
    if type(world.graph).__name__ != "OrgBound":  # PostgreSQL's provider writes the bound organisation's rows only
        await world.indexed("foreign", org=f"other-{world.org}")

    await world.release()

    assert world.copied == [world.key(_names(COPIES)[-1])]
    assert (await world.get("twin"))[DUPLICATE_RECONCILE_PENDING_FIELD] is False
    assert await world.with_topic() == {_names(COPIES)[-1]}

    # A full walk (an earlier one did not finish) gives the others theirs, and the foreign record nothing.
    await world.graph.update_node(world.key("twin"), RECORDS, {DUPLICATE_RECONCILE_PENDING_FIELD: True})
    await world.release()
    assert await world.with_topic() == set(_names(COPIES))


async def test_two_workers_and_the_sweep_at_once_leave_no_copy_out(world: World) -> None:
    await world.put(*_names(COPIES), indexingStatus="QUEUED", extractionStatus="NOT_STARTED")
    await asyncio.gather(world.release(), world.release())
    passes = 0
    while (await world.get("twin")).get(DUPLICATE_RECONCILE_PENDING_FIELD):
        passes += 1
        assert passes < 60
        await asyncio.gather(world.sweep(passes), world.release())
    assert await world.with_topic() == set(_names(COPIES))
