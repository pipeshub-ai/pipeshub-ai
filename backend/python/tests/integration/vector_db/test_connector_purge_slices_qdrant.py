"""Real Qdrant: a scroll of the collection keeps answering while a connector's points are purged.

Qdrant applies every update under the shard's update lock, and every scroll waits for that lock first. One filter-wide delete of a
connector's points held it for minutes on a 9.4M-point connector, so every read of the collection queued behind it. The purge now
deletes a slice of virtual records at a time, and a reader gets the lock between slices.

Requires a Qdrant server (docker compose -f tests/integration/compose/vector-db.yml up -d).
Run: pytest tests/integration/vector_db/test_connector_purge_slices_qdrant.py -m integration --timeout=600
As a bench: PURGE_BENCH_POINTS=1000000 with the same command, which prints the reader's latencies.
"""

import asyncio
import logging
import os
import time
import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.org_context import for_org
from app.modules.indexing.run import IndexingPipeline
from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.strategy import DeleteAction, DeleteContext, DeleteScope
from tests.integration.vector_db.helpers import (
    make_collection_config,
    make_dense,
    org_filter,
    strict_service,
)
from tests.support.vector_db import make_collection_registry
from tests.support.vrid_race_world import bind_leases

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

ORG = "org-purge-slices"
CONNECTOR = "conn-purged"
POINTS = int(os.environ.get("PURGE_BENCH_POINTS") or 60_000)
POINTS_PER_VRID = 100


@pytest.fixture
def qdrant(request: pytest.FixtureRequest) -> object:
    return strict_service(request, "qdrant")


def _points(start: int, count: int) -> list[VectorPoint]:
    return [
        VectorPoint(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"purge-slices/{i}")),
            dense_vector=make_dense([float(i % 7), float(i % 11), 1.0]),
            payload={
                "page_content": f"chunk {i}",
                "metadata": {"orgId": ORG, "virtualRecordId": f"vr-{i // POINTS_PER_VRID}", "blockId": f"b{i}"},
                "connectorIds": [CONNECTOR],
                "recordGroupIds": [],
            },
        )
        for i in range(start, start + count)
    ]


async def test_a_scroll_is_not_blocked_while_a_large_connector_is_purged(qdrant, monkeypatch) -> None:
    bind_leases(monkeypatch, "local")
    name = f"purge-slices-{uuid.uuid4().hex[:8]}"
    await qdrant.create_collection(name, make_collection_config())
    try:
        for field, schema in PAYLOAD_KEYWORD_INDEXES:
            await qdrant.create_index(name, field, schema)
        for start in range(0, POINTS, 2_000):
            await qdrant.upsert_points(name, _points(start, min(2_000, POINTS - start)))

        pipeline = IndexingPipeline(
            logger=logging.getLogger("purge.slices"),
            config_service=AsyncMock(),
            graph_provider=AsyncMock(),
            collection_registry=make_collection_registry(name),
            vector_db_service=qdrant,
        )
        pipeline.collection_registry.resolve_delete_scope = AsyncMock(return_value=DeleteScope(
            action=DeleteAction.FILTERED_DELETE, collection_names=[name], filter_field="connectorIds", filter_values=[CONNECTOR],
        ))
        released: list[str] = []
        pipeline._forget_virtual_record_mappings = AsyncMock(side_effect=lambda ids, **_: released.extend(ids) or [])

        latencies: list[float] = []
        stop = asyncio.Event()

        async def reader() -> None:
            # The janitor's shape: page through the collection by the org.
            offset = None
            while not stop.is_set():
                started = time.monotonic()
                page = await asyncio.wait_for(
                    qdrant.scroll(name, org_filter(ORG), limit=1_000, offset=offset, with_payload=["metadata.virtualRecordId"]),
                    timeout=600,
                )
                latencies.append(time.monotonic() - started)
                offset = page.next_offset
                await asyncio.sleep(0.01)

        reading = asyncio.ensure_future(reader())
        started = time.monotonic()
        try:
            with for_org(ORG, job="t"):
                result = await pipeline.purge_connector(DeleteContext(org_id=ORG, connector_id=CONNECTOR))
        finally:
            took = time.monotonic() - started
            stop.set()
            await reading

        print(
            f"\npurge of {POINTS} points: {took:.1f} s; reader scrolls {len(latencies)}, "
            f"max {max(latencies):.3f} s, p99 {sorted(latencies)[int(len(latencies) * 0.99)]:.3f} s"
        )
        assert result["success"] is True
        assert await qdrant.count_points(name, org_filter(ORG)) == 0
        assert sorted(set(released)) == sorted({f"vr-{i // POINTS_PER_VRID}" for i in range(POINTS)})
        assert len(latencies) >= 5, "the reader ran alongside the purge"
        # The control is the purge itself, timed in this run: one delete of every point holds the update lock for most of the purge, so a
        # reader that queued behind it waits a large part of the purge's time (11.1 s of 15.6 s at 1M points); slices leave it a small one.
        assert max(latencies) < took / 2, (max(latencies), took)
    finally:
        await qdrant.delete_collection(name)
