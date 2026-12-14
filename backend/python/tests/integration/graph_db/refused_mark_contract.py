"""The refused mark every graph store must hold: one ``syncPoints`` document with id ``membership-refused-mark``, written with
``batch_upsert_nodes`` and read by key with ``get_document(..., raise_on_error=True)``.

An absent mark reads None; a write stores a fresh value and a second one replaces it (one document); a sync point beside it and a
connector's sync-point delete neither disturb it nor trip over it. Call it with a provider whose every call runs in one org
(``OrgBound``); PostgreSQL keeps the mark per org, Neo4j and ArangoDB one for the fleet, and both read their own back."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from app.services.vector_db import membership_seq as seq

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

SYNC_POINTS = "syncPoints"


async def assert_the_refused_mark_contract(provider: IGraphDBProvider, org: str, *, fresh: bool = True) -> None:
    seq.set_refused_mark_writer(provider)
    if fresh:
        assert await seq.refused_mark() is None, "a store with no mark must read None"
    first = await seq.write_refused_mark()
    assert first, "the first write did not land"
    assert await seq.refused_mark() == first
    second = await seq.write_refused_mark()
    assert second and second != first, "a second write must replace the value"
    assert await seq.refused_mark() == second
    doc = await provider.get_document(seq.REFUSED_MARK_ID, SYNC_POINTS, raise_on_error=True)
    assert doc is not None and doc.get("mark") == second

    # beside a connector's sync points: not listed as one, not deleted with them, not in the way of a write
    connector = f"mark-{uuid.uuid4().hex[:8]}"
    key = f"{org}/{connector}/a"
    await provider.upsert_sync_point(key, {"orgId": org, "connectorId": connector, "syncPointKey": key, "cursor": "c"}, SYNC_POINTS)
    listed = await provider.list_sync_points(org, SYNC_POINTS, limit=100)
    assert key in {d.get("syncPointKey") for d in listed}
    assert all(d.get("syncPointKey") for d in listed), "the mark was listed as a sync point"
    deleted, ok = await provider.delete_sync_points_by_connector_id(connector)
    assert ok and deleted == 1, (deleted, ok)
    assert await seq.refused_mark() == second, "a connector's delete took the mark with it"


READ_P95_BUDGET_MS = 2.0
SEED_PAGE = 5_000


async def refused_mark_read_p95_ms(provider: IGraphDBProvider, org: str, *, sync_points: int = 100_000, reads: int = 400) -> float:
    """p95 (ms) of ``seq.refused_mark()`` with ``sync_points`` other sync points in the collection: the read is by key, so it does not
    grow with them (a scan of ``syncPointKey`` took 18-21 ms at 100k on PostgreSQL)."""
    import time

    seq.set_refused_mark_writer(provider)
    for start in range(0, sync_points, SEED_PAGE):
        page = [
            {"id": f"{org}-seed-{i}", "orgId": org, "connectorId": "seed", "syncPointKey": f"{org}/seed/{i}", "cursor": "c"}
            for i in range(start, min(start + SEED_PAGE, sync_points))
        ]
        assert await provider.batch_upsert_nodes(page, SYNC_POINTS) is not False
    assert await seq.write_refused_mark()
    for _ in range(20):  # warm the connection and the plan
        await seq.refused_mark()
    took: list[float] = []
    for _ in range(reads):
        t0 = time.perf_counter()
        assert await seq.refused_mark() is not None
        took.append((time.perf_counter() - t0) * 1000)
    took.sort()
    return took[int(len(took) * 0.95) - 1]
