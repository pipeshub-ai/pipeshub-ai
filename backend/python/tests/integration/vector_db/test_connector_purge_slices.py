"""A connector's vector purge on every real vector store: it deletes the connector's own points a slice at a time and a reader of the collection
is not blocked for the purge.

One delete of every point of a connector held Qdrant's shard update lock for minutes, and every read of the collection waited behind it. The
purge now deletes at most 100 virtual records and, unless one record alone holds more, ``PURGE_SLICE_MAX_POINTS`` points at a time, and
releases each slice's mapping rows as it goes. It reads the store only through ``filter_collection``, ``scroll``, ``count_points``,
``delete_points`` and ``set_payload``, so the same case runs on each store: one record over the point cap, enough records for several full
slices, and records shared with another connector that must survive with the purged connector removed from them.

Qdrant, OpenSearch and Redis: the service fixtures of ``conftest.py`` (``backend-matrix.yml`` runs each under ``-k <store>``). pgvector:
the throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), as the other pgvector suites use.
As a bench: ``PURGE_BENCH_POINTS=1000000`` (points of the many small records) with ``-s`` prints the reader's waits.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.modules.indexing import run as run_mod
from app.modules.indexing.run import IndexingPipeline
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    PAYLOAD_KEYWORD_INDEXES,
)
from app.services.vector_db.models import CollectionConfig, DistanceMetric, VectorPoint
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import (
    DeleteAction,
    DeleteContext,
    DeleteScope,
    RecordContext,
)
from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.integration.vector_db.helpers import DIM, org_filter, strict_service
from tests.support.vector_db import make_collection_registry, make_config_service
from tests.support.vrid_race_world import bind_leases

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

CONNECTOR, OTHER = "conn-purged", "conn-kept"
MODEL = "stub:hash:8"
SMALL_POINTS = int(os.environ.get("PURGE_BENCH_POINTS") or 25_000)   # 250 records of 100 points: three slices of up to 100 records
PER_SMALL = 100
BIG_POINTS = run_mod.PURGE_SLICE_MAX_POINTS + 5_000                  # one record over the point cap: a slice of its own
SHARED, PER_SHARED = 20, 10


class _Shared(SingleCollectionStrategy):
    def __init__(self, name: str) -> None:
        self._name = name

    def resolve_write_collection(self, ctx: RecordContext) -> str:
        return self._name


async def _outside_org(coro: Any) -> Any:  # noqa: ANN401
    """Catalog writes (a collection made or dropped) run outside every org, as the jobs role does them."""
    return await asyncio.create_task(coro, context=contextvars.Context())


def _point(org: str, vrid: str, i: int, connectors: list[str]) -> VectorPoint:
    return VectorPoint(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"purge-slices/{org}/{vrid}/{i}")),
        dense_vector=[1.0 if j == i % DIM else 0.0 for j in range(DIM)],
        payload={
            "page_content": f"chunk {i}",
            "metadata": {"orgId": org, "virtualRecordId": vrid, "blockId": f"{vrid}-{i}", "embeddingModel": MODEL},
            "connectorIds": connectors,
            "recordGroupIds": [],
        },
    )


def _world(org: str) -> dict[str, tuple[int, list[str]]]:
    """Each virtual record's point count and owners."""
    world = {"vr-big": (BIG_POINTS, [CONNECTOR])}
    world |= {f"vr-{i:05d}": (PER_SMALL, [CONNECTOR]) for i in range(SMALL_POINTS // PER_SMALL)}
    world |= {f"vr-shared-{i:03d}": (PER_SHARED, [CONNECTOR, OTHER]) for i in range(SHARED)}
    return world


class _PurgeSlicesContract:
    store: str

    async def _count(self, svc: IVectorDBService, name: str, org: str, **must: object) -> int:
        return await svc.count_points(name, await svc.filter_collection(must={"orgId": org, **must}))

    async def test_a_connector_is_purged_in_slices_on_a_real_store(
        self, vector_service: IVectorDBService, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bind_leases(monkeypatch, "local")
        org = uuid.uuid4().hex[:24]
        tag = f"ps_{uuid.uuid4().hex[:8]}"
        registry = CollectionRegistry(
            vector_db_service=vector_service, strategy=_Shared(tag),
            collection_config_factory=lambda size: CollectionConfig(embedding_size=size, distance_metric=DistanceMetric.COSINE),
            manifest_store=CollectionManifestStore(make_config_service(), MagicMock()), logger=logging.getLogger("purge.slices"),
        )
        name = await _outside_org(registry.ensure_collection(RecordContext(org_id=org, embedding_model=MODEL), DIM))
        try:
            with for_org(org, job="test.purge_slices"):
                await self._run(vector_service, name, org)
        finally:
            await _outside_org(vector_service.delete_collection(name))

    async def _run(self, svc: IVectorDBService, name: str, org: str) -> None:
        for field, schema in PAYLOAD_KEYWORD_INDEXES:
            await svc.create_index(name, field, schema)
        world = _world(org)
        points = [_point(org, vrid, i, owners) for vrid, (n, owners) in world.items() for i in range(n)]
        for start in range(0, len(points), 2_000):
            await svc.upsert_points(name, points[start:start + 2_000])
        await svc.make_searchable(name)   # OpenSearch publishes writes to a search at its next refresh
        before = {vrid: await self._count(svc, name, org, virtualRecordId=[vrid]) for vrid in world}
        assert before == {vrid: n for vrid, (n, _) in world.items()}, "the store did not take every point"

        pipeline = IndexingPipeline(
            logger=logging.getLogger("purge.slices"), config_service=AsyncMock(), graph_provider=AsyncMock(),
            collection_registry=make_collection_registry(name), vector_db_service=svc,
        )
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(return_value=DeleteScope(
            action=DeleteAction.FILTERED_DELETE, collection_names=[name], filter_field=CONNECTOR_IDS_FIELD, filter_values=[CONNECTOR],
        ))
        released: list[str] = []
        pipeline._forget_virtual_record_mappings = AsyncMock(side_effect=lambda ids, **_: released.extend(ids) or [])
        sliced: list[list[str]] = []
        slice_spans: list[tuple[float, float]] = []
        delete = svc.delete_points

        async def recording_delete(collection_name: str, filter: Any, refresh: bool = False) -> None:  # noqa: A002, ANN401
            ids = next((c.values for c in filter.must if c.key.endswith("virtualRecordId") and c.values), None)
            if ids is not None:
                sliced.append(list(ids))
            start = time.monotonic()
            await delete(collection_name=collection_name, filter=filter, refresh=refresh)
            if ids is not None:
                slice_spans.append((start, time.monotonic()))

        scrolls: list[tuple[float, float]] = []
        stop = asyncio.Event()

        async def reader() -> None:
            # The janitor's shape: page through the collection by the org, from the top again at the end.
            offset = None
            while not stop.is_set():
                began = time.monotonic()
                page = await svc.scroll(name, org_filter(org), limit=1_000, offset=offset, with_payload=["metadata.virtualRecordId"])
                scrolls.append((began, time.monotonic()))
                offset = page.next_offset
                await asyncio.sleep(0.01)

        svc.delete_points = recording_delete  # type: ignore[method-assign]
        reading = asyncio.ensure_future(reader())
        began = time.monotonic()
        try:
            result = await pipeline.purge_connector(DeleteContext(org_id=org, connector_id=CONNECTOR))
        finally:
            took = time.monotonic() - began
            stop.set()
            await reading
            svc.delete_points = delete  # type: ignore[method-assign]

        latencies = [end - start for start, end in scrolls]
        longest_slice = max((end - start for start, end in slice_spans), default=0.0)
        # The most slice deletes that ran whole inside one scroll: a reader let in between slices waits through at most one.
        held_across = max((sum(s >= start and e <= end for s, e in slice_spans) for start, end in scrolls), default=0)
        print(  # the bench's output
            f"\n{self.store}: purge of {sum(n for n, o in world.values() if o == [CONNECTOR])} points in {took:.1f} s, {len(sliced)} slices "
            f"(longest delete {longest_slice:.3f} s); reader scrolls {len(latencies)}, max {max(latencies):.3f} s, "
            f"slices inside one scroll {held_across}"
        )
        exclusive = {vrid for vrid, (_, owners) in world.items() if owners == [CONNECTOR]}
        shared = set(world) - exclusive
        assert result["success"] is True
        # (a) every exclusive point is gone, and (e) no point was skipped: each record's count went to zero or stayed whole.
        after = {vrid: await self._count(svc, name, org, virtualRecordId=[vrid]) for vrid in world}
        assert {v: after[v] for v in exclusive} == dict.fromkeys(exclusive, 0)
        assert {v: after[v] for v in shared} == {v: before[v] for v in shared}, "a shared point was deleted"
        # (b) the shared points survive without the purged connector.
        assert await self._count(svc, name, org, **{CONNECTOR_IDS_FIELD: CONNECTOR}) == 0
        assert await self._count(svc, name, org, **{CONNECTOR_IDS_FIELD: OTHER}) == SHARED * PER_SHARED
        # (c) every exclusive record's mapping row is released, once, and no shared one is.
        assert sorted(released) == sorted(exclusive), (len(released), len(set(released)), len(exclusive))
        # Each record was sliced once; the slices hold at most 100 records, and the one over the point cap went alone.
        flat = [v for s in sliced for v in s]
        assert len(flat) == len(set(flat)) and set(flat) == exclusive
        assert all(len(s) <= run_mod.QDRANT_BULK_DELETE_BATCH_SIZE for s in sliced)
        assert ["vr-big"] in sliced
        assert max(len(s) for s in sliced) == run_mod.QDRANT_BULK_DELETE_BATCH_SIZE, "no slice reached the 100-record bound"
        # (d) A reader waits behind the one slice in flight, not behind the purge. One delete of every point holds Qdrant's update lock for
        # most of the purge (11.1 s of 15.6 s at 1M points), so a reader queued behind it waits most of the purge; slices let it in between.
        # No scroll may span two whole slice deletes: that reader was held across slices. The longest wait also stays under the longest
        # slice's delete plus half of the rest of the purge (vr-big alone is about half the purge), which one delete of every point fails.
        assert len(latencies) >= 5, "the reader ran alongside the purge"
        assert held_across <= 1, ("a scroll waited through several slices", held_across, len(slice_spans))
        assert max(latencies) - longest_slice < (took - longest_slice) / 2, (max(latencies), longest_slice, took)


@pytest.mark.asyncio(loop_scope="module")      # the store fixtures are module-scoped
class TestQdrant(_PurgeSlicesContract):
    store = "qdrant"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "qdrant")


@pytest.mark.asyncio(loop_scope="module")
class TestOpenSearch(_PurgeSlicesContract):
    store = "opensearch"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "opensearch")


@pytest.mark.asyncio(loop_scope="module")
class TestRedis(_PurgeSlicesContract):
    store = "redis"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "redis")


class TestPgVector(_PurgeSlicesContract):
    store = "pgvector"

    @pytest.fixture
    async def vector_service(self, env) -> AsyncIterator[IVectorDBService]:  # noqa: F811
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        port = env.start_bouncer()
        svc = await PgVectorService.create(
            PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"),
        )
        yield svc
        await svc.disconnect()
