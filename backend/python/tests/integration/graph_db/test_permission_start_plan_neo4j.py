"""Against a real Neo4j 5.26: the permission lookups seek their start node on its `id` index.

``get_users_with_permission_to_node`` and ``get_first_user_with_permission_to_node`` matched the start node with no
label, so the planner read every node in the graph on each call (an AllNodesScan: 2.5M db hits and about 1 s at 540k
nodes). The start now carries the label of the collection the caller names, and the statement's PROFILE pins a seek.
The answers stay the same: the holders of the node and of the nodes it inherits permissions from, without a withdrawn
account.
"""
from __future__ import annotations

import uuid

import pytest
from neo4j import AsyncGraphDatabase

from tests.integration.graph_db.test_people_filter_real_backends import (
    NEO4J_PASSWORD,
    _open_neo4j,
)
from tests.support import it_backends

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.timeout(300)]

# Other nodes in the graph, so a scan of every node would show in the db hits.
FILLER = 5_000
# The seek reads a few dozen db hits here; a scan reads several per node in the graph.
MAX_DB_HITS = 1_000


def _hits(plan: dict) -> int:
    return int(plan.get("dbHits") or 0) + sum(_hits(c) for c in plan.get("children") or [])


def _operators(plan: dict) -> list[str]:
    return [str(plan.get("operatorType") or "")] + [op for c in plan.get("children") or [] for op in _operators(c)]


async def _profile(statement: str, parameters: dict) -> tuple[int, list[str]]:
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            result = await session.run("PROFILE " + statement, parameters)
            _ = [r async for r in result]
            summary = await result.consume()
    finally:
        await driver.close()
    return _hits(summary.profile), _operators(summary.profile)


async def test_permission_holders_are_read_from_a_seek_of_the_start_node(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = await _open_neo4j(monkeypatch)
    q = provider.client.execute_query
    org = f"org-psp-{uuid.uuid4().hex[:8]}"
    i = {k: f"{k}-{org}" for k in ("rec", "folder", "grp", "u_rec", "u_folder", "u_grp", "gone")}
    try:
        await provider.ensure_schema()
        await q("""UNWIND range(1, $n) AS k CREATE (:Record {id: $org + '-fill-' + toString(k), orgId: $org})""",
                parameters={"n": FILLER, "org": org})
        await q("""
            CREATE (rec:Record {id: $i.rec, orgId: $org}), (folder:RecordGroup {id: $i.folder, orgId: $org}),
                   (grp:Group {id: $i.grp, orgId: $org}),
                   (u_rec:User {id: $i.u_rec, orgId: $org, email: 'rec@x.test'}),
                   (u_folder:User {id: $i.u_folder, orgId: $org, email: 'folder@x.test'}),
                   (u_grp:User {id: $i.u_grp, orgId: $org, email: 'grp@x.test'}),
                   (gone:SourceAccount {id: $i.gone, orgId: $org, state: 'withdrawn'}),
                   (rec)-[:INHERIT_PERMISSIONS]->(folder),
                   (u_rec)-[:PERMISSION]->(rec), (gone)-[:PERMISSION]->(rec),
                   (u_folder)-[:PERMISSION]->(folder), (u_grp)-[:PERMISSION]->(grp)
            """, parameters={"i": i, "org": org})
        await q("CALL db.awaitIndexes(300)")

        captured: list[tuple[str, dict]] = []

        async def spy(query: str, parameters: dict | None = None, **kw: object) -> list[dict]:
            captured.append((query, dict(parameters or {})))
            return await q(query, parameters=parameters, **kw)

        monkeypatch.setattr(provider.client, "execute_query", spy)
        holders = {
            "record": await provider.get_users_with_permission_to_node(i["rec"], "records", raise_on_error=True),
            "record by handle": await provider.get_users_with_permission_to_node(f"records/{i['rec']}", "records"),
            "record group": await provider.get_users_with_permission_to_node(i["folder"], "recordGroups"),
            "group": await provider.get_users_with_permission_to_node(i["grp"], "groups"),
        }
        first = await provider.get_first_user_with_permission_to_node(i["rec"], "records")
        monkeypatch.setattr(provider.client, "execute_query", q)

        got = {name: {u.id for u in users} for name, users in holders.items()}
        assert got == {
            "record": {i["u_rec"], i["u_folder"]},
            "record by handle": {i["u_rec"], i["u_folder"]},
            "record group": {i["u_folder"]},
            "group": {i["u_grp"]},
        }
        assert first is not None and first.id in {i["u_rec"], i["u_folder"]}
        assert len(captured) == 5
        for statement, parameters in captured:
            hits, operators = await _profile(statement, parameters)
            assert not [op for op in operators if "AllNodesScan" in op or "LabelScan" in op], operators
            assert hits <= MAX_DB_HITS, f"{hits} db hits (operators {operators})"
    finally:
        await q("MATCH (n) WHERE n.orgId = $org DETACH DELETE n", parameters={"org": org})
        await provider.disconnect()
