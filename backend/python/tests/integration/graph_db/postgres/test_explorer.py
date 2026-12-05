"""The data explorer's reads on the PostgreSQL graph provider, against a real database: counts stop at the cap, search pages and filters,
neighbours page in a stable order, nothing of another org shows, and a call without an org raises.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def orgs(pg_provider, pg_db, org_ctx) -> AsyncIterator[tuple[str, str]]:
    a, b = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    yield a, b
    for o in (a, b):
        with org_ctx(o):
            await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
            await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


def _edge(f: str, t: str, fc: str = "things", tc: str = "things", **kw: str) -> dict:
    return {"from_id": f, "from_collection": fc, "to_id": t, "to_collection": tc, **kw}


async def _seed(p, org_ctx, a: str, b: str) -> None:
    with org_ctx(a):
        await p.batch_upsert_nodes([{"_key": f"n{i:02d}", "name": f"Node {i}", "kind": "even" if i % 2 == 0 else "odd"} for i in range(12)],
                                   "things")
        await p.batch_upsert_nodes([{"_key": "hub", "name": "The Hub"}], "hubs")
        await p.batch_create_edges([_edge("hub", f"n{i:02d}", fc="hubs") for i in range(12)], "belongsTo")
        await p.batch_create_edges([_edge("n00", "n01"), _edge("n02", "n00")], "belongsTo")
        await p.batch_create_edges([_edge("n00", "ghost")], "belongsTo")       # a far node that does not exist
    with org_ctx(b):
        await p.batch_upsert_nodes([{"_key": "n00", "name": "Other org"}, {"_key": "secret", "name": "B only"}], "things")
        await p.batch_create_edges([_edge("n00", "secret")], "belongsTo")


async def test_counts_list_the_orgs_collections_and_stop_at_the_cap(pg_provider, orgs, org_ctx) -> None:
    a, b = orgs
    await _seed(pg_provider, org_ctx, a, b)
    with org_ctx(a):
        got = await pg_provider.explorer_collection_counts(a, cap=1000)
        assert got == {"nodes": {"hubs": 1, "things": 12}, "edges": {"belongsTo": 15}}
        capped = await pg_provider.explorer_collection_counts(a, cap=5)
        assert capped["nodes"]["things"] == 5 and capped["edges"]["belongsTo"] == 5


async def test_find_pages_in_id_order_and_filters(pg_provider, orgs, org_ctx) -> None:
    a, b = orgs
    await _seed(pg_provider, org_ctx, a, b)
    p = pg_provider
    with org_ctx(a):
        first = await p.explorer_find_nodes(a, "things", limit=5)
        assert [d["id"] for d in first] == ["n00", "n01", "n02", "n03", "n04"]
        nxt = await p.explorer_find_nodes(a, "things", limit=5, after="n04")
        assert [d["id"] for d in nxt] == ["n05", "n06", "n07", "n08", "n09"]
        assert [d["id"] for d in await p.explorer_find_nodes(a, "things", field="id", value="n03")] == ["n03"]
        assert len(await p.explorer_find_nodes(a, "things", field="kind", value="odd", limit=50)) == 6
        assert [d["id"] for d in await p.explorer_find_nodes(a, "things", field="name", op="prefix", value="Node 1")] == ["n01", "n10", "n11"]
        assert [d["id"] for d in await p.explorer_find_nodes(a, "things", field="name", op="contains", value="NODE 7")] == ["n07"]
        # LIKE wildcards in the value are text, not patterns
        assert await p.explorer_find_nodes(a, "things", field="name", op="contains", value="%") == []
        assert await p.explorer_find_nodes(a, "things", field="id", value="secret") == []      # another org's node
        with pytest.raises(ValueError, match="unknown op"):
            await p.explorer_find_nodes(a, "things", field="name", op="regex", value="x")


async def test_edge_counts_and_neighbours_page_and_stay_in_the_org(pg_provider, orgs, org_ctx) -> None:
    a, b = orgs
    await _seed(pg_provider, org_ctx, a, b)
    p = pg_provider
    with org_ctx(a):
        counts = await p.explorer_edge_counts(a, "things", "n00", cap=100)
        assert sorted((c["edgeCollection"], c["direction"], c["count"]) for c in counts) == [("belongsTo", "in", 2), ("belongsTo", "out", 2)]
        assert await p.explorer_edge_counts(a, "hubs", "hub", cap=4) == [{"edgeCollection": "belongsTo", "direction": "out", "count": 4}]

        page1 = await p.explorer_neighbours(a, "hubs", "hub", edge_collection="belongsTo", direction="out", limit=5)
        page2 = await p.explorer_neighbours(a, "hubs", "hub", edge_collection="belongsTo", direction="out", limit=5, after=page1[-1]["cursor"])
        page3 = await p.explorer_neighbours(a, "hubs", "hub", edge_collection="belongsTo", direction="out", limit=5, after=page2[-1]["cursor"])
        ids = [it["node"]["id"] for it in page1 + page2 + page3]
        assert ids == [f"n{i:02d}" for i in range(12)]
        first = page1[0]
        assert first["edge"]["from"] == "hubs/hub" and first["edge"]["to"] == "things/n00" and first["node"]["doc"]["name"] == "Node 0"

        incoming = await p.explorer_neighbours(a, "things", "n00", edge_collection="belongsTo", direction="in")
        assert sorted(it["edge"]["from"] for it in incoming) == ["hubs/hub", "things/n02"]
        out = await p.explorer_neighbours(a, "things", "n00", edge_collection="belongsTo", direction="out")
        assert {it["node"]["id"]: it["node"]["doc"] is None for it in out} == {"ghost": True, "n01": False}
    with org_ctx(b):
        # the same id in another org has its own edges only
        out_b = await p.explorer_neighbours(b, "things", "n00", edge_collection="belongsTo", direction="out")
        assert [it["node"]["id"] for it in out_b] == ["secret"]


async def test_a_read_without_an_org_raises(pg_provider) -> None:
    with pytest.raises(MissingOrgContext):
        await pg_provider.explorer_collection_counts("any", cap=10)
