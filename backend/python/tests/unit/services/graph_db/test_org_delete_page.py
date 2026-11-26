"""Erasing a deleted org from the graph, page by page: the generic sweep every provider inherits, and the PostgreSQL and
Neo4j fast paths with the same contract (how many nodes a page removed; 0 once nothing of the org is left)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import NODE_COLLECTIONS
from app.services.graph_db.common import org_delete
from app.services.graph_db.common.org_delete import (
    ORG_SWEEP_COLLECTIONS,
    count_org_nodes_generic,
    sweep_org_page,
)
from app.services.graph_db.postgres import delete as pg_delete
from app.services.graph_db.postgres.provider import PostgresGraphProvider

ORGS = CollectionNames.ORGS.value
APPS = CollectionNames.APPS.value
RECORDS = CollectionNames.RECORDS.value


class FakeGraph:
    """Documents per collection; ``deleted`` is every (collection, keys) delete in order."""

    def __init__(self, docs: dict[str, list[dict]], org: str = "o1") -> None:
        self.docs = {c: list(rows) for c, rows in docs.items()}
        self.docs.setdefault(ORGS, [{"_key": org}])
        self.deleted: list[tuple[str, list[str]]] = []

    async def get_org_apps(self, org_id, *, active_only=True, raise_on_error=False, **_kw) -> list[dict]:
        return [d for d in self.docs.get(APPS, []) if d.get("orgId") == org_id]

    async def get_documents_paginated(self, collection, *, limit, filters, return_fields, raise_on_error, **_kw) -> list[dict]:
        assert raise_on_error and return_fields == ["_key"]
        rows = [d for d in self.docs.get(collection, []) if all(d.get(k) == v for k, v in filters.items())]
        return [{"_key": d["_key"]} for d in rows[:limit]]

    async def delete_nodes_and_edges(self, keys, collection) -> None:
        self.deleted.append((collection, list(keys)))
        self.docs[collection] = [d for d in self.docs.get(collection, []) if d["_key"] not in keys]

    async def get_document(self, key, collection, raise_on_error=False) -> dict | None:
        return next((d for d in self.docs.get(collection, []) if d["_key"] == key), None)

    async def count_nodes_by_filters(self, collection, filters) -> int:
        return sum(all(d.get(k) == v for k, v in filters.items()) for d in self.docs.get(collection, []))


def _org_docs() -> dict[str, list[dict]]:
    return {
        RECORDS: [{"_key": f"r{i}", "orgId": "o1"} for i in range(3)] + [{"_key": "other", "orgId": "o2"}],
        CollectionNames.BLOCKS.value: [{"_key": "b1", "connectorId": "c1"}],
        CollectionNames.USERS.value: [{"_key": "u1", "orgId": "o1"}],
        CollectionNames.AGENT_INSTANCES.value: [{"_key": "a1", "orgId": "o1"}],
        APPS: [{"_key": "c1", "orgId": "o1"}, {"_key": "c9", "orgId": "o2"}],
    }


async def _drain(graph: FakeGraph, budget: int) -> list[int]:
    pages = []
    while (n := await sweep_org_page(graph, "o1", budget)):
        pages.append(n)
        assert len(pages) < 50
    return pages


def test_the_sweep_covers_every_arango_vertex_collection() -> None:
    swept = {*ORG_SWEEP_COLLECTIONS, APPS, ORGS}
    assert [name for name, _ in NODE_COLLECTIONS if name not in swept] == []
    assert ORG_SWEEP_COLLECTIONS[0] == RECORDS


@pytest.mark.asyncio
async def test_records_first_then_collections_then_apps_then_the_org_node() -> None:
    graph = FakeGraph(_org_docs())
    await _drain(graph, 1000)
    order = [c for c, _ in graph.deleted]
    assert order[0] == RECORDS
    assert order[-2:] == [APPS, ORGS]
    assert graph.docs[ORGS] == []
    # Another org's nodes are never touched.
    assert graph.docs[RECORDS] == [{"_key": "other", "orgId": "o2"}]
    assert graph.docs[APPS] == [{"_key": "c9", "orgId": "o2"}]


@pytest.mark.asyncio
async def test_connector_scoped_nodes_without_org_id_go_with_their_connector() -> None:
    graph = FakeGraph(_org_docs())
    await _drain(graph, 1000)
    assert (CollectionNames.BLOCKS.value, ["b1"]) in graph.deleted
    assert graph.deleted.index((CollectionNames.BLOCKS.value, ["b1"])) < graph.deleted.index((APPS, ["c1"]))


@pytest.mark.asyncio
async def test_budget_respected_and_a_rerun_resumes() -> None:
    graph = FakeGraph(_org_docs())
    pages = await _drain(graph, 2)
    assert all(n <= 2 for n in pages)
    assert sum(pages) == 3 + 1 + 1 + 1 + 1 + 1  # records, block, user, agent, app, org node
    assert await sweep_org_page(graph, "o1", 2) == 0


@pytest.mark.asyncio
async def test_count_includes_the_org_node() -> None:
    graph = FakeGraph(_org_docs())
    assert await count_org_nodes_generic(graph, "o1") == 3 + 1 + 1 + 1 + 1
    await _drain(graph, 1000)
    assert await count_org_nodes_generic(graph, "o1") == 0


@pytest.mark.asyncio
async def test_no_org_id_is_refused() -> None:
    with pytest.raises(ValueError):
        await sweep_org_page(FakeGraph({}), "", 10)


def test_edition_collections_are_swept_before_the_apps(monkeypatch) -> None:
    monkeypatch.setattr(org_delete, "extra_node_collections", lambda: {"editionThings": ()})
    names = org_delete._collections()
    assert names[-2:] == ["editionThings", APPS]


# ---- PostgreSQL: the org's partition -----------------------------------------------------------------------------------


class PgTx:
    def __init__(self, nodes: list[tuple[str, str]], edges: int = 0) -> None:
        self.nodes = list(nodes)
        self.edges = edges
        self.sql: list[str] = []

    async def fetch(self, sql: str, *args: object) -> list[dict]:
        self.sql.append(sql)
        if "org_erase_page" in sql:
            org, orgs, limit = args
            assert (org, orgs) == ("o1", ORGS)
            rows = [n for n in self.nodes if n != (ORGS, "o1")][:limit]
        else:
            assert "org_erase_org_node" in sql
            rows = [n for n in self.nodes if n == (ORGS, "o1")]
        return [{"coll": c, "id": i} for c, i in rows]

    async def fetchval(self, sql: str, *args: object) -> int:
        self.sql.append(sql)
        if "org_erase_edges" in sql:
            n = min(self.edges, args[1])
            self.edges -= n
            return n
        if "org_nodes_left" in sql:
            return len(self.nodes)
        assert "org_edges_left" in sql
        return self.edges


def _pg(tx: PgTx, monkeypatch) -> PostgresGraphProvider:
    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())

    async def q(fn, transaction, *, write=False) -> object:
        assert transaction is None
        return await fn(tx)

    async def remove(_tx, org, coll, keys) -> int:
        assert org == "o1"
        tx.nodes = [n for n in tx.nodes if not (n[0] == coll and n[1] in keys)]
        return len(keys)

    p._q = q  # type: ignore[method-assign]
    monkeypatch.setattr(pg_delete, "_remove_nodes", remove)
    return p


@pytest.mark.asyncio
async def test_pg_erases_the_partition_org_node_last_then_stray_edges(monkeypatch) -> None:
    tx = PgTx([(RECORDS, "r1"), (RECORDS, "r2"), (CollectionNames.BLOCKS.value, "b1"), (ORGS, "o1")], edges=3)
    p = _pg(tx, monkeypatch)
    with for_org("o1", job="t"):
        assert await p.count_org_nodes("o1") == 4 + 3
        assert await p.delete_org_data_page("o1", 2) == 2
        assert (ORGS, "o1") in tx.nodes
        assert await p.delete_org_data_page("o1", 2) == 1
        assert tx.nodes == [(ORGS, "o1")]
        assert await p.delete_org_data_page("o1", 2) == 1  # the org node
        assert await p.delete_org_data_page("o1", 2) == 2  # edges no node holds
        assert await p.delete_org_data_page("o1", 2) == 1
        assert await p.delete_org_data_page("o1", 2) == 0
        assert await p.count_org_nodes("o1") == 0


@pytest.mark.asyncio
async def test_pg_erases_only_the_bound_org(monkeypatch) -> None:
    p = _pg(PgTx([]), monkeypatch)
    with for_org("o2", job="t"), pytest.raises(ValueError):
        await p.delete_org_data_page("o1", 10)


# ---- Neo4j: one label per statement --------------------------------------------------------------------------------------


def _neo4j(results: list[list[dict]]) -> Any:  # noqa: ANN401
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = logging.getLogger("t")
    p.client = MagicMock()
    p.client.execute_query = AsyncMock(side_effect=results)
    p._delete_records_with_their_types = AsyncMock()
    return p


@pytest.mark.asyncio
async def test_neo4j_deletes_records_with_their_types_first() -> None:
    p = _neo4j([[{"id": "r1"}, {"id": "r2"}]])
    assert await p.delete_org_data_page("o1", 2) == 2
    p._delete_records_with_their_types.assert_awaited_once_with(["r1", "r2"], None)
    sql, kw = p.client.execute_query.await_args.args[0], p.client.execute_query.await_args.kwargs
    assert "r.orgId = $org" in sql and kw["parameters"] == {"org": "o1", "n": 2}


@pytest.mark.asyncio
async def test_neo4j_sweeps_labels_by_org_and_connector_with_apps_last_then_the_org_node() -> None:
    labels = [{"label": "App"}, {"label": "Agent"}, {"label": "Organization"}, {"label": "User"}]
    p = _neo4j([
        [],                       # no records left
        [{"id": "c1"}],           # the org's apps
        labels,
        [{"removed": 0}],         # Agent
        [{"removed": 0}],         # User
        [{"removed": 0}],         # App
        [{"removed": 1}],         # the org node
    ])
    assert await p.delete_org_data_page("o1", 100) == 1
    calls = [c.args[0] for c in p.client.execute_query.await_args_list]
    assert "`Agent`" in calls[3] and "`User`" in calls[4] and "`App`" in calls[5]
    assert "n.orgId = $org OR n.connectorId IN $connector_ids" in calls[3] and "LIMIT $n" in calls[3]
    assert p.client.execute_query.await_args_list[3].kwargs["parameters"] == {"org": "o1", "connector_ids": ["c1"], "n": 100}
    assert calls[6].startswith("MATCH (o:Organization {id: $org}) DETACH DELETE o")
