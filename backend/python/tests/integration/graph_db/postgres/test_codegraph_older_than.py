"""``delete_edges_by_source_keys(older_than=...)`` on PostgreSQL (G-43): the cut-off that keeps a lapsed build owner from
deleting what a newer build wrote. Same contract as Neo4j and ArangoDB (tests/integration/graph_db/test_code_graph_bounded_build_real_backends.py).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging

import pytest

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
