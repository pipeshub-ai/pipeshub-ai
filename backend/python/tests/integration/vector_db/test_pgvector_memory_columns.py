"""A memory point's owner and item (retrieval_0013) and said time (retrieval_0014) on pgvector: columns of its row, filtered, read back and deleted by them.

Run: KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> pytest tests/integration/vector_db/test_pgvector_memory_columns.py -m integration
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    VectorPoint,
)
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.errors import PgVectorError
from app.services.vector_db.pgvector.pgvector import PgVectorService
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
A = "a" * 24
DIM = 8


def mem(owner: str, item: str, i: int = 0) -> VectorPoint:
    return VectorPoint(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"memory/{owner}/{item}")), dense_vector=[1.0 if j == i % DIM else 0.0 for j in range(DIM)],
                       payload={"page_content": f"{owner} {item}", "metadata": {"orgId": A, "ownerId": owner, "itemId": item, "partitionKey": f"person:{owner}"}})


def flt(**must: object) -> FilterExpression:
    conds = [FieldCondition(key="metadata.orgId", value=A)]
    conds += [FieldCondition(key=f"metadata.{k}", values=v) if isinstance(v, list) else FieldCondition(key=f"metadata.{k}", value=v) for k, v in must.items()]
    return FilterExpression(must=conds)


@pytest.fixture
async def store(env) -> AsyncIterator[PgVectorService]:  # noqa: F811
    port = env.start_bouncer()
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
    svc.env = env
    await svc.create_collection("memory", CollectionConfig(embedding_size=DIM, enable_sparse=False, sparse_idf=False))
    yield svc
    await svc.disconnect()


async def columns(store: PgVectorService) -> list[tuple[str | None, str | None]]:
    conn = await store.env.admin()
    try:
        rows = await conn.fetch("SELECT owner_id, item_id FROM retrieval.points WHERE org_id = $1 ORDER BY owner_id, item_id", A)
    finally:
        await conn.close()
    return [(r["owner_id"], r["item_id"]) for r in rows]


async def test_owner_and_item_are_columns_and_filter_read_and_delete_by_them(store) -> None:
    await store.upsert_points("memory", [mem("u1", "i1", 1), mem("u1", "i2", 2), mem("u2", "i1", 3)])
    assert await columns(store) == [("u1", "i1"), ("u1", "i2"), ("u2", "i1")]

    page = await store.scroll("memory", flt(ownerId="u1"), 10, with_payload=["metadata.ownerId", "metadata.itemId"])
    assert sorted((p.payload["metadata"]["ownerId"], p.payload["metadata"]["itemId"]) for p in page.points) == [("u1", "i1"), ("u1", "i2")]
    assert await store.count_points("memory", flt(ownerId="u1", itemId=["i2", "i9"])) == 1

    hits = await store.query_nearest_points("memory", [HybridSearchRequest(dense_query=mem("x", "y", 2).dense_vector, limit=5, filter=flt(ownerId="u1"))])
    assert {h.payload["metadata"]["itemId"] for h in hits[0]} == {"i1", "i2"}                 # a vector search may filter on the promoted owner

    await store.delete_points("memory", flt(ownerId="u1", itemId="i1"))
    assert await columns(store) == [("u1", "i2"), ("u2", "i1")]
    await store.delete_points("memory", flt(ownerId="u2"))                                   # an owner's whole partition
    assert await columns(store) == [("u1", "i2")]


async def test_a_rewrite_that_moves_a_point_to_another_owner_moves_its_columns(store) -> None:
    p = mem("u1", "i1")
    await store.upsert_points("memory", [p])
    p.payload["metadata"].update(ownerId="u3", itemId="i7")
    await store.upsert_points("memory", [p])
    assert await columns(store) == [("u3", "i7")]


async def test_the_said_time_is_a_column_that_a_range_reads_and_a_rewrite_moves(store) -> None:
    """retrieval_0014: ``metadata.saidAt`` (an integer) is written to ``said_at``; anything else leaves it NULL and is outside every range."""
    points = [mem("u1", f"i{n}", n) for n in range(4)]
    for p, said in zip(points, (100, 200, 300, "300"), strict=True):
        p.payload["metadata"]["saidAt"] = said
    await store.upsert_points("memory", points)
    conn = await store.env.admin()
    try:
        assert [r["said_at"] for r in await conn.fetch("SELECT said_at FROM retrieval.points WHERE org_id = $1 ORDER BY item_id", A)] == [100, 200, 300, None]
    finally:
        await conn.close()
    period = await store.filter_collection(must={"metadata.orgId": A}, ranges={"metadata.saidAt": (200, 300)})
    page = await store.scroll("memory", period, 10, with_payload=["metadata.itemId"])
    assert [p.payload["metadata"]["itemId"] for p in page.points] == ["i1"]
    hits = await store.query_nearest_points("memory", [HybridSearchRequest(dense_query=mem("x", "y", 3).dense_vector, limit=5, filter=period)])
    assert [h.payload["metadata"]["itemId"] for h in hits[0]] == ["i1"]                   # a vector search filters on the column too
    points[1].payload["metadata"]["saidAt"] = 900
    await store.upsert_points("memory", [points[1]])
    assert await store.count_points("memory", period) == 0


async def test_a_range_finds_the_points_written_before_the_said_time_column(store) -> None:
    """A row an older build wrote has ``saidAt`` in its payload only: a range reads it there. No integer in the payload is outside."""
    points = [mem("u1", f"i{n}", n) for n in range(5)]
    for p, said in zip(points, (100, 200, 300, "250", None), strict=True):
        if said is not None:
            p.payload["metadata"]["saidAt"] = said
    await store.upsert_points("memory", points)
    conn = await store.env.admin()
    try:
        await conn.execute("UPDATE retrieval.points SET said_at = NULL WHERE org_id = $1", A)
    finally:
        await conn.close()
    await store.upsert_points("memory", [new := mem("u1", "i5", 5)])
    new.payload["metadata"]["saidAt"] = 299                                                # beside a row that has the column
    await store.upsert_points("memory", [new])
    period = await store.filter_collection(must={"metadata.orgId": A, "metadata.partitionKey": "person:u1"}, ranges={"metadata.saidAt": (200, 300)})
    page = await store.scroll("memory", period, 10, with_payload=["metadata.itemId"])
    assert sorted(p.payload["metadata"]["itemId"] for p in page.points) == ["i1", "i5"]
    hits = await store.query_nearest_points("memory", [HybridSearchRequest(dense_query=mem("x", "y", 3).dense_vector, limit=5, filter=period)])
    assert sorted(h.payload["metadata"]["itemId"] for h in hits[0]) == ["i1", "i5"]
    assert await store.count_points("memory", await store.filter_collection(must={"metadata.orgId": A}, ranges={"metadata.saidAt": (300, None)})) == 1


async def test_a_payload_replacement_keeps_the_said_time_the_column_holds(store) -> None:
    """An overwrite, or a merge that names the whole metadata object, keeps ``saidAt`` (and every other promoted key) in the
    payload: the column a range reads and the payload a hit returns never disagree."""
    p = mem("u1", "i1", 1)
    p.payload["metadata"]["saidAt"] = 200
    await store.upsert_points("memory", [p])
    period = await store.filter_collection(must={"metadata.orgId": A}, ranges={"metadata.saidAt": (200, 300)})
    await store.overwrite_payload("memory", {"only": 1}, flt(itemId="i1"))
    await store.set_payload("memory", {"metadata": {"note": "x"}}, flt(itemId="i1"))
    page = await store.scroll("memory", period, 10)
    [held] = page.points
    assert held.payload["only"] == 1
    assert held.payload["metadata"] == {"orgId": A, "ownerId": "u1", "itemId": "i1", "partitionKey": "person:u1", "saidAt": 200, "note": "x"}


async def test_the_memory_collection_is_created_only_with_the_jobs_credential(env) -> None:  # noqa: F811
    port = env.start_bouncer()
    s = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), placement="none"))
    try:
        with pytest.raises(PgVectorError, match="PGVECTOR_JOBS_DSN"):
            await s.create_collection("memory")
    finally:
        await s.disconnect()
