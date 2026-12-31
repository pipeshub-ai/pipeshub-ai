"""Erasing a deleted org from the graph, page by page: the generic sweep (``common/org_delete.py``) on a fake graph, and
the PostgreSQL partition fast path with the same contract (how many nodes a page removed; 0 once nothing of the org is
left; the count is nodes only). The real-store behaviour is in the cleanup contract (``tests/cleanup_contract``)."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db import attr_rev
from app.services.graph_db.common.org_delete import (
    count_org_nodes_generic,
    sweep_org_page,
)
from app.services.graph_db.conditions import holds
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
        self.forgotten: list[str] = []
        self.type_edges: dict[str, list[str]] = {}
        #: Other edges: (edge collection, "from collection/key", "to collection/key").
        self.edges: list[tuple[str, str, str]] = []
        self.scope_rows: list[tuple[str, str]] = []

    async def log_scope_deletion(self, org_id, scope, connector_id=None, transaction=None) -> None:
        self.scope_rows.append((org_id, scope))

    async def purge_deletion_log(self, org_id) -> int:
        self.scope_rows.append((org_id, "purged"))
        return 0

    async def list_node_collections(self) -> list[str]:
        return sorted(self.docs)

    async def get_org_apps(self, org_id, *, active_only=True, raise_on_error=False, **_kw) -> list[dict]:
        return [d for d in self.docs.get(APPS, []) if d.get("orgId") == org_id and not d.get("unlinked")]

    async def get_edges_to_node(self, node_id, collection, *, raise_on_error) -> list[dict]:
        assert collection == CollectionNames.ORG_APP_RELATION.value and raise_on_error
        return [{"from_id": src.partition("/")[2]} for edge, src, dst in self.edges if edge == collection and dst == node_id]

    async def get_nodes_by_filters(self, collection, filters, raise_on_error=False, **_kw) -> list[dict]:
        return [d for d in self.docs.get(collection, []) if all(d.get(k) == v for k, v in filters.items())]

    async def get_documents_paginated(self, collection, *, limit, filters, return_fields, raise_on_error, conditions=(),
                                      after_key=None, **_kw) -> list[dict]:
        assert raise_on_error and return_fields == ["_key"]
        rows = [d for d in self.docs.get(collection, []) if all(d.get(k) == v for k, v in filters.items())
                and all(holds(c, d) for c in conditions) and (after_key is None or d["_key"] > after_key)]
        return [{"_key": d["_key"]} for d in sorted(rows, key=lambda d: d["_key"])[:limit]]

    async def delete_nodes_and_edges(self, keys, collection) -> None:
        self.deleted.append((collection, list(keys)))
        self.docs[collection] = [d for d in self.docs.get(collection, []) if d["_key"] not in keys]
        ids = {f"{collection}/{k}" for k in keys}
        self.edges = [e for e in self.edges if e[1] not in ids and e[2] not in ids]
        if collection == RECORDS:
            for key in keys:
                for target in self.type_edges.pop(key, []):
                    coll, _, tkey = target.partition("/")
                    self.docs[coll] = [d for d in self.docs.get(coll, []) if d["_key"] != tkey]

    async def kh_scope_forget(self, connector_id) -> None:
        self.forgotten.append(connector_id)

    async def get_document(self, key, collection, raise_on_error=False) -> dict | None:
        return next((d for d in self.docs.get(collection, []) if d["_key"] == key), None)

    async def count_nodes_by_filters(self, collection, filters) -> int:
        return sum(all(d.get(k) == v for k, v in filters.items()) for d in self.docs.get(collection, []))

    async def edge_neighbors(self, collection, keys, *, match) -> dict[str, list[str]]:
        if match.collection == CollectionNames.IS_OF_TYPE.value:
            return {k: self.type_edges[k] for k in keys if k in self.type_edges}
        assert match.direction == "out"
        out: dict[str, list[str]] = {}
        for edge, src, dst in self.edges:
            coll, _, key = src.partition("/")
            if edge == match.collection and coll == collection and key in keys and dst.startswith(f"{match.other_collection}/"):
                out.setdefault(key, []).append(dst)
        return out

    async def delete_nodes_if(self, collection, keys, *, conditions=(), unless_edges=(), ignore_edges=()) -> list[str]:
        assert not conditions and not ignore_edges and [(e.collection, e.direction) for e in unless_edges] == [(None, "in")]
        held = {dst for _, _, dst in self.edges}
        gone = [k for k in keys if f"{collection}/{k}" not in held and any(d["_key"] == k for d in self.docs.get(collection, []))]
        self.deleted.append((collection, gone))
        self.docs[collection] = [d for d in self.docs.get(collection, []) if d["_key"] not in gone]
        ids = {f"{collection}/{k}" for k in gone}
        self.edges = [e for e in self.edges if e[1] not in ids and e[2] not in ids]
        return gone

    async def get_nodes_by_field_in(self, collection, field, values, return_fields=None, raise_on_error=False) -> list[dict]:
        return [d for d in self.docs.get(collection, []) if d.get(field) in values]


def _org_docs() -> dict[str, list[dict]]:
    return {
        RECORDS: [{"_key": f"r{i}", "orgId": "o1"} for i in range(3)] + [{"_key": "other", "orgId": "o2"}],
        CollectionNames.BLOCKS.value: [{"_key": "b1", "connectorId": "c1"}, {"_key": "b2", "connectorId": "c9"}],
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


@pytest.mark.asyncio
async def test_records_first_then_collections_then_apps_then_the_org_node() -> None:
    graph = FakeGraph(_org_docs())
    await _drain(graph, 1000)
    order = [c for c, _ in graph.deleted]
    assert order[0] == RECORDS
    assert order[-2:] == [APPS, ORGS]
    assert graph.docs[ORGS] == []
    assert graph.forgotten == ["c1"]
    assert graph.scope_rows[-1] == ("o1", "purged"), "the erase ends by removing the org's deletion log rows"
    assert set(graph.scope_rows[:-1]) == {("o1", "org")}, "every page writes the org's deletion log row first"
    # Another org's nodes are never touched.
    assert graph.docs[RECORDS] == [{"_key": "other", "orgId": "o2"}]
    assert graph.docs[APPS] == [{"_key": "c9", "orgId": "o2"}]
    assert graph.docs[CollectionNames.BLOCKS.value] == [{"_key": "b2", "connectorId": "c9"}]


@pytest.mark.asyncio
async def test_external_orgs_records_with_their_type_docs_and_unlinked_apps_go_and_the_count_sees_them() -> None:
    docs = _org_docs()
    docs[ORGS] = [{"_key": "o1"}, {"_key": "ext", "isExternal": True, "parentOrgId": "o1"}, {"_key": "o2"}]
    docs[RECORDS].append({"_key": "conn-only", "connectorId": "c1"})
    docs[CollectionNames.FILES.value] = [{"_key": "conn-only"}]
    docs[APPS].append({"_key": "c2", "orgId": "o1", "unlinked": True})
    docs[CollectionNames.BLOCKS.value].append({"_key": "b3", "connectorId": "c2"})
    graph = FakeGraph(docs)
    graph.type_edges = {"conn-only": [f"{CollectionNames.FILES.value}/conn-only"]}
    # records 3 + conn-only + its type doc, blocks b1 + b3, user, agent, apps c1 + c2, the external org, the org node
    assert await count_org_nodes_generic(graph, "o1") == 3 + 2 + 2 + 1 + 1 + 2 + 1 + 1
    await _drain(graph, 1000)
    assert graph.docs[ORGS] == [{"_key": "o2"}]
    assert graph.docs[CollectionNames.FILES.value] == []
    assert {d["_key"] for d in graph.docs[CollectionNames.BLOCKS.value]} == {"b2"}
    assert await count_org_nodes_generic(graph, "o1") == 0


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
    assert await count_org_nodes_generic(graph, "o1") == 3 + 1 + 1 + 1 + 1 + 1  # records, block, user, agent, app, org node
    await _drain(graph, 1000)
    assert await count_org_nodes_generic(graph, "o1") == 0


AGENTS = CollectionNames.AGENT_INSTANCES.value
TEMPLATES = CollectionNames.AGENT_TEMPLATES.value
KNOWLEDGE = CollectionNames.AGENT_KNOWLEDGE.value
TOOLSETS = CollectionNames.AGENT_TOOLSETS.value
TOOLS = CollectionNames.AGENT_TOOLS.value


def _agent_world() -> FakeGraph:
    """Agents and a template the org's user created with no org id, their parts, and another org's agent that shares
    one knowledge node."""
    docs = _org_docs()
    docs[CollectionNames.USERS.value] = [{"_key": "u1", "orgId": "o1", "userId": "uid1"}, {"_key": "u9", "orgId": "o2"}]
    docs[AGENTS] = [{"_key": "a1", "createdBy": "u1"}, {"_key": "a2", "createdBy": "u1"}, {"_key": "x9", "createdBy": "u9"}]
    docs[TEMPLATES] = [{"_key": "tp1", "createdBy": "uid1"}, {"_key": "tp9", "createdBy": "u9"}]
    docs[KNOWLEDGE] = [{"_key": "k1"}, {"_key": "k-shared"}]
    docs[TOOLSETS] = [{"_key": "t1"}]
    docs[TOOLS] = [{"_key": "tl1"}]
    graph = FakeGraph(docs)
    has_k, has_t = CollectionNames.AGENT_HAS_KNOWLEDGE.value, CollectionNames.AGENT_HAS_TOOLSET.value
    graph.edges = [
        (CollectionNames.PERMISSION.value, "users/u1", f"{AGENTS}/a1"),
        (has_k, f"{AGENTS}/a1", f"{KNOWLEDGE}/k1"),
        (has_t, f"{AGENTS}/a1", f"{TOOLSETS}/t1"),
        (CollectionNames.TOOLSET_HAS_TOOL.value, f"{TOOLSETS}/t1", f"{TOOLS}/tl1"),
        (has_k, f"{AGENTS}/a2", f"{KNOWLEDGE}/k-shared"),
        (has_k, f"{AGENTS}/x9", f"{KNOWLEDGE}/k-shared"),
    ]
    return graph


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [1000, 1])
async def test_agents_and_templates_the_org_users_created_go_with_their_own_parts(budget: int) -> None:
    graph = _agent_world()
    # records 3, block, user u1, app, org node; plus a1, a2, tp1 without org id
    assert await count_org_nodes_generic(graph, "o1") == 3 + 1 + 1 + 1 + 1 + 3
    await _drain(graph, budget)
    assert [d["_key"] for d in graph.docs[AGENTS]] == ["x9"]
    assert [d["_key"] for d in graph.docs[TEMPLATES]] == ["tp9"]
    assert [d["_key"] for d in graph.docs[KNOWLEDGE]] == ["k-shared"], "another org's agent still uses it"
    assert graph.docs[TOOLSETS] == [] and graph.docs[TOOLS] == []
    assert [d["_key"] for d in graph.docs[CollectionNames.USERS.value]] == ["u9"]
    assert await count_org_nodes_generic(graph, "o1") == 0


@pytest.mark.asyncio
async def test_creator_owned_agents_go_before_the_users_that_lead_to_them() -> None:
    graph = _agent_world()
    await _drain(graph, 1000)
    order = [c for c, keys in graph.deleted if keys]
    assert order.index(AGENTS) < order.index(CollectionNames.USERS.value)
    assert order.index(AGENTS) < order.index(RECORDS)


@pytest.mark.asyncio
async def test_no_org_id_is_refused() -> None:
    with pytest.raises(ValueError):
        await sweep_org_page(FakeGraph({}), "", 10)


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

    async def execute(self, sql: str, *args: object) -> None:
        self.sql.append(sql)

    async def fetchval(self, sql: str, *args: object) -> int | str:
        self.sql.append(sql)
        if "org_erase_edges" in sql:
            n = min(self.edges, args[1])
            self.edges -= n
            return n
        if "record_status_erase" in sql:  # the status rows that outlived their record: this org holds none
            return 0
        if "pipeshub:kernel.settings" in sql:  # a page reads the planner setting it puts back
            return "on"
        if "pipeshub:ingest." in sql:  # the custom sources' rows: this org holds none
            return 0
        assert "org_nodes_left" in sql
        return len(self.nodes)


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
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    tx = PgTx([(RECORDS, "r1"), (RECORDS, "r2"), (CollectionNames.BLOCKS.value, "b1"), (ORGS, "o1")], edges=3)
    p = _pg(tx, monkeypatch)
    with for_org("o1", job="t"):
        assert await p.count_org_nodes("o1") == 4
        assert await p.delete_org_data_page("o1", 2) == 2
        assert (ORGS, "o1") in tx.nodes
        assert any("deletion_log_scope" in q for q in tx.sql), "the page writes the org's deletion log row"
        assert await p.delete_org_data_page("o1", 2) == 1
        assert tx.nodes == [(ORGS, "o1")]
        assert await p.delete_org_data_page("o1", 2) == 1  # the org node
        assert await p.delete_org_data_page("o1", 2) == 2  # edges no node holds
        assert await p.delete_org_data_page("o1", 2) == 1
        assert not any("deletion_log_purge" in q for q in tx.sql)
        assert await p.delete_org_data_page("o1", 2) == 0
        assert "deletion_log_purge" in tx.sql[-1], "the erase ends by removing the org's deletion log rows"
        assert await p.count_org_nodes("o1") == 0


@pytest.mark.asyncio
async def test_pg_erases_only_the_bound_org(monkeypatch) -> None:
    p = _pg(PgTx([]), monkeypatch)
    with for_org("o2", job="t"), pytest.raises(ValueError):
        await p.delete_org_data_page("o1", 10)


@pytest.mark.asyncio
async def test_what_names_only_an_app_that_another_org_links_too_is_kept() -> None:
    class Graph(FakeGraph):
        async def get_org_apps(self, org_id: str, **_kw: object) -> list[dict]:
            linked = {dst.partition("/")[2] for edge, src, dst in self.edges if src == f"{ORGS}/{org_id}"}
            return [d for d in self.docs[APPS] if d["_key"] in linked and d.get("orgId") in (None, "", org_id)]

    blocks = CollectionNames.BLOCKS.value
    graph = Graph({
        APPS: [{"_key": "shared"}, {"_key": "own"}],
        blocks: [{"_key": "b1", "connectorId": "shared"}, {"_key": "b2", "connectorId": "own"}],
        RECORDS: [{"_key": "r1", "orgId": "o2", "connectorId": "shared"}, {"_key": "r2", "orgId": "o1", "connectorId": "shared"}],
    })
    link = CollectionNames.ORG_APP_RELATION.value
    graph.edges = [(link, f"{ORGS}/{org}", f"{APPS}/{app}") for org, app in (("o1", "shared"), ("o2", "shared"), ("o1", "own"))]

    assert await count_org_nodes_generic(graph, "o1") == 3
    # As the org purge does before its first page, for an app that no other org links.
    next(d for d in graph.docs[APPS] if d["_key"] == "own")["orgId"] = "o1"
    while await sweep_org_page(graph, "o1", 100):
        pass

    assert graph.docs[blocks] == [{"_key": "b1", "connectorId": "shared"}]
    assert [r["_key"] for r in graph.docs[RECORDS]] == ["r1"]
    assert graph.docs[APPS] == [{"_key": "shared"}]
    assert await count_org_nodes_generic(graph, "o1") == 0
