"""``delete_edges_by_source_keys(older_than=...)`` on PostgreSQL: the cut-off that keeps a lapsed build owner from
deleting what a newer build wrote. Same contract as Neo4j and ArangoDB (tests/integration/graph_db/test_code_graph_bounded_build_real_backends.py).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none, and PG_ADMIN_URL (the lock-wait test watches pg_stat_activity).
"""
from __future__ import annotations

import asyncio
import logging
import os

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.kg.guard import current_writer

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration

FILTERS = {"source": "code_graph"}


def _edge(to: str, written: int, build: str) -> dict:
    return {"from_id": "b1", "from_collection": "blocks", "to_id": to, "to_collection": "blocks", "relationshipType": "CALLS",
            "source": "code_graph", "buildId": build, "createdAtTimestamp": written, "updatedAtTimestamp": written}


async def _seed(p: OrgBound) -> None:
    await p.batch_upsert_nodes([{"_key": k, "recordId": "r1", "name": k} for k in ("b1", "b2", "b3", "b4")], "blocks")
    await p.batch_upsert_node_relations([_edge("b2", 100, "old"), _edge("b3", 200, "old"), _edge("b4", 300, "new")])


def _provider(pg_db: object) -> OrgBound:
    return OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), new_org())


async def _targets(p: OrgBound) -> list[str]:
    return sorted(n["key"] for n in await p.get_neighbors_by_relationship_types("b1", "blocks", ["CALLS"], "outbound"))


async def test_older_than_deletes_only_edges_last_written_before_the_cut_off(pg_db) -> None:
    p = _provider(pg_db)
    await _seed(p)
    assert await p.delete_edges_by_source_keys(["blocks/b1"], "nodeRelations", FILTERS, older_than={"updatedAtTimestamp": 100}) == 0
    assert await p.delete_edges_by_source_keys(["blocks/b1"], "nodeRelations", FILTERS, older_than={"updatedAtTimestamp": 250}) == 2
    assert await _targets(p) == ["b4"], "the edge written at 300 survives a delete that began at 250"


async def test_older_than_combines_with_exclude_the_way_the_final_pass_uses_it(pg_db) -> None:
    p = _provider(pg_db)
    await _seed(p)
    removed = await p.delete_edges_by_source_keys(
        ["blocks/b1"], "nodeRelations", FILTERS, exclude={"buildId": "new"}, older_than={"updatedAtTimestamp": 250})
    assert removed == 2 and await _targets(p) == ["b4"]
    # a lapsed owner: its own build id, started before the new owner's edges were written
    await p.batch_upsert_node_relations([_edge("b2", 400, "newest")])
    assert await p.delete_edges_by_source_keys(
        ["blocks/b1"], "nodeRelations", FILTERS, exclude={"buildId": "lapsed"}, older_than={"updatedAtTimestamp": 350}) == 1
    assert await _targets(p) == ["b2"], "only the edge written at 400 is left, and the lapsed owner could not remove it"


async def test_an_edge_without_the_field_counts_as_old(pg_db) -> None:
    p = _provider(pg_db)
    await p.batch_upsert_nodes([{"_key": "b1"}, {"_key": "b9"}], "blocks")
    bare = {k: v for k, v in _edge("b9", 1, "x").items() if k not in ("updatedAtTimestamp", "createdAtTimestamp")}
    await p.batch_upsert_node_relations([bare])
    assert await p.delete_edges_by_source_keys(["blocks/b1"], "nodeRelations", FILTERS, older_than={"updatedAtTimestamp": 5}) == 1


async def test_a_delete_that_waited_on_a_lock_does_not_remove_the_edge_a_newer_owner_committed_meanwhile(pg_db) -> None:
    """The cut-off is read again once the row's lock is won. A newer owner holds the edge's row (it is rewriting it with a higher generation);
    the lapsed owner's final delete waits on that lock, then must see the new generation and keep the edge. A cut-off planned as an anti-join
    over the bounds is not read again after the wait, and removed it."""
    p = _provider(pg_db)
    await p.batch_upsert_nodes([{"_key": "b1"}, {"_key": "b2"}], "blocks")
    await p.batch_upsert_node_relations([{**_edge("b2", 100, "earlier"), "buildGeneration": 4}])
    holding, release = asyncio.Event(), asyncio.Event()

    async def newer_owner() -> None:
        async def rewrite(tx: object) -> None:
            await tx.execute(  # type: ignore[attr-defined]
                "UPDATE graph.edges SET doc = doc || '{\"buildGeneration\": 6, \"buildId\": \"newer\"}'::jsonb WHERE from_id = 'b1'")
            holding.set()
            await release.wait()
        # The newer owner's write is its edge upsert, held open: named as that provider method, so the kg write guard (strict in CI)
        # sees a registered writer and not a statement from outside the provider.
        token = current_writer.set(("batch_upsert_node_relations",))
        try:
            with bind(OrgContext(p.org, None, "job", "job:test", "t")):
                await p._p._q(rewrite, None, write=True)
        finally:
            current_writer.reset(token)

    writer = asyncio.create_task(newer_owner())
    delete: asyncio.Task | None = None
    try:
        await asyncio.wait_for(holding.wait(), 30)
        delete = asyncio.create_task(p.delete_edges_by_source_keys(
            ["blocks/b1"], "nodeRelations", FILTERS, exclude={"buildId": "lapsed"}, older_than={"buildGeneration": 5}))
        await asyncio.wait_for(_waits_on_a_lock(), 30)      # the delete has reached the row the newer owner holds
        assert not delete.done(), "the delete should be waiting on the newer owner's lock"
        release.set()
        await writer
        assert await asyncio.wait_for(delete, 30) == 0, "the lapsed owner's pass removed the edge the newer owner committed"
        assert await _targets(p) == ["b2"]
    finally:
        release.set()                  # a failed assertion must not leave the writer holding its connection for the fixture's teardown
        pending = [t for t in (writer, delete) if t is not None]
        for t in pending:
            if not t.done():
                t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_an_older_keep_newer_upsert_that_waited_on_a_lock_does_not_replace_the_edge_a_newer_owner_committed(pg_db) -> None:
    """The upsert side of the same window: ``ON CONFLICT ... DO UPDATE ... WHERE`` is read again on the row once its lock is won."""
    p = _provider(pg_db)
    await p.batch_upsert_nodes([{"_key": "b1"}, {"_key": "b2"}], "blocks")
    await p.batch_upsert_node_relations([{**_edge("b2", 100, "earlier"), "buildGeneration": 4}])
    holding, release = asyncio.Event(), asyncio.Event()

    async def newer_owner() -> None:
        async def rewrite(tx: object) -> None:
            await tx.execute(  # type: ignore[attr-defined]
                "UPDATE graph.edges SET doc = doc || '{\"buildGeneration\": 6, \"buildId\": \"newer\"}'::jsonb WHERE from_id = 'b1'")
            holding.set()
            await release.wait()
        # The newer owner's write is its edge upsert, held open: named as that provider method, so the kg write guard (strict in CI)
        # sees a registered writer and not a statement from outside the provider.
        token = current_writer.set(("batch_upsert_node_relations",))
        try:
            with bind(OrgContext(p.org, None, "job", "job:test", "t")):
                await p._p._q(rewrite, None, write=True)
        finally:
            current_writer.reset(token)

    writer = asyncio.create_task(newer_owner())
    upsert: asyncio.Task | None = None
    try:
        await asyncio.wait_for(holding.wait(), 30)
        upsert = asyncio.create_task(p.batch_upsert_node_relations(
            [{**_edge("b2", 200, "lapsed"), "buildGeneration": 5}], keep_newer=True))
        await asyncio.wait_for(_waits_on_a_lock("batch_upsert_node_relations"), 30)
        assert not upsert.done(), "the upsert should be waiting on the newer owner's lock"
        release.set()
        await writer
        await asyncio.wait_for(upsert, 30)
        assert await _generation_of_b1(p) == (6, "newer"), "the older owner's upsert replaced the newer owner's edge"
    finally:
        release.set()
        pending = [t for t in (writer, upsert) if t is not None]
        for t in pending:
            if not t.done():
                t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _generation_of_b1(p: OrgBound) -> tuple[int, str]:
    admin = await __import__("asyncpg").connect(os.environ["PG_ADMIN_URL"])
    try:
        row = await admin.fetchrow("SELECT doc FROM graph.edges WHERE from_id = 'b1' AND org_id = $1", p.org)
    finally:
        await admin.close()
    import json
    doc = json.loads(row["doc"]) if isinstance(row["doc"], str) else row["doc"]
    return int(doc["buildGeneration"]), doc["buildId"]


async def _waits_on_a_lock(statement: str = "delete_edges_by_source_keys") -> None:
    """Returns once a delete of the code edges is waiting for a database lock (polled, up to the caller's timeout). Reads
    ``pg_stat_activity`` as the admin role: the service roles may not see other sessions' queries."""
    import asyncpg
    probe = ("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' "
             f"AND query LIKE '%pipeshub:graph.{statement}%'")
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        while not await admin.fetchval(probe):  # noqa: ASYNC110 -- polling another session's state: there is no event to wait on
            await asyncio.sleep(0.05)
    finally:
        await admin.close()
