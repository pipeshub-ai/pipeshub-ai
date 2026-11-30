"""Is ``max_edge_generation`` index-backed, and what does it cost on a large repo? (G-43 QA-G43-23 follow-up)

Loads N code-graph edges of one repo and N of other repos into a real store, then times the statement ``begin()`` runs after a
sync reset, and prints the store's plan for it.

    python -m tests.perf.code_graph_build.explain_max_generation neo4j  bolt://127.0.0.1:48771 [--edges 400000] [--index]
    python -m tests.perf.code_graph_build.explain_max_generation arango http://127.0.0.1:48772 [--edges 400000]
    python -m tests.perf.code_graph_build.explain_max_generation postgres postgresql://postgres@127.0.0.1:48773/g43fix_ci [--index]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from unittest.mock import MagicMock

ORG, GROUP = "0123456789abcdef01234567", "repo-big"
SOURCE = "code_graph"


async def neo4j(url: str, n: int, index: bool) -> dict:
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    os.environ.update(NEO4J_URI=url, NEO4J_USERNAME="neo4j", NEO4J_PASSWORD="ensure-it-pass", NEO4J_DATABASE="neo4j")
    provider = Neo4jProvider(logging.getLogger("probe"), MagicMock())
    await provider.connect()
    run = provider.client.execute_query
    await run("MATCH ()-[r:RECORD_LINK]->() WHERE r.orgId = $o DELETE r", parameters={"o": ORG})
    await run("UNWIND range(0, 1999) AS i MERGE (:Block {id: 'probe-' + i})")
    for start in range(0, 2 * n, 50_000):
        await run("""MATCH (b:Block) WHERE b.id STARTS WITH 'probe-' WITH collect(b) AS ns
                     UNWIND range($s, $e) AS i WITH ns[i % 2000] AS a, ns[(i * 7 + 1) % 2000] AS b, i
                     CREATE (a)-[:RECORD_LINK {source: $src, orgId: $o, recordGroupId: CASE WHEN i % 2 = 0 THEN $g ELSE 'other-' + (i % 50) END,
                                               buildGeneration: i % 100, relationshipType: 'CALLS', constraintName: 'c' + i}]->(b)""",
                  parameters={"s": start, "e": min(start + 49_999, 2 * n - 1), "src": SOURCE, "o": ORG, "g": GROUP})
    if index:
        await run("CREATE INDEX code_link_group IF NOT EXISTS FOR ()-[r:RECORD_LINK]-() ON (r.recordGroupId)")
        await run("CALL db.awaitIndexes(300)")
    query = ("MATCH ()-[rel:RECORD_LINK]->() WHERE rel.source = $source AND rel.orgId = $o AND rel.recordGroupId = $g "
             "RETURN max(coalesce(rel.buildGeneration, 0)) AS generation")
    params = {"source": SOURCE, "o": ORG, "g": GROUP}
    t0 = time.perf_counter()
    rows = await run(query, parameters=params)
    took = time.perf_counter() - t0
    return {"store": "neo4j", "edges": 2 * n, "seconds": round(took, 3), "result": rows[0], "index": index,
            "plan": await _neo4j_plan(provider, query, params)}


async def _neo4j_plan(provider, query: str, params: dict) -> list[str]:  # noqa: ANN001
    driver = getattr(provider.client, "client", None) or getattr(provider.client, "driver", None)
    async with driver.session() as session:
        result = await session.run("EXPLAIN " + query, params)
        summary = await result.consume()
    out: list[str] = []

    def walk(plan: dict, depth: int = 0) -> None:
        out.append("  " * depth + plan["operatorType"])
        for child in plan.get("children", []):
            walk(child, depth + 1)
    walk(summary.plan)
    return out


async def arango(url: str, n: int, index: bool) -> dict:  # noqa: ARG001
    import aiohttp
    auth = aiohttp.BasicAuth("root", "ensure-it-pass")
    base = url.rstrip("/") + "/_db/_system"
    async with aiohttp.ClientSession(auth=auth) as http:
        async def post(path: str, body: dict) -> dict:
            async with http.post(base + path, json=body) as r:
                return await r.json()
        await post("/_api/collection", {"name": "recordRelations", "type": 3})
        await post("/_api/index?collection=recordRelations", {"type": "persistent", "fields": ["recordGroupId"], "sparse": True})
        for start in range(0, 2 * n, 100_000):
            await post("/_api/cursor", {"query": """FOR i IN @s..@e INSERT {_from: CONCAT('blocks/p', i % 2000), _to: CONCAT('blocks/p', (i * 7 + 1) % 2000),
                source: @src, orgId: @o, recordGroupId: (i % 2 == 0 ? @g : CONCAT('other-', i % 50)), buildGeneration: i % 100, relationshipType: 'CALLS',
                constraintName: CONCAT('c', i)} INTO recordRelations OPTIONS {ignoreErrors: true}""",
                                        "bindVars": {"s": start, "e": min(start + 99_999, 2 * n - 1), "src": SOURCE, "o": ORG, "g": GROUP}})
        query = """FOR edge IN recordRelations FILTER edge.source == @s AND edge.orgId == @o AND edge.recordGroupId == @g
                   COLLECT AGGREGATE top = MAX(edge.buildGeneration || 0) RETURN top"""
        binds = {"s": SOURCE, "o": ORG, "g": GROUP}
        t0 = time.perf_counter()
        rows = await post("/_api/cursor", {"query": query, "bindVars": binds})
        took = time.perf_counter() - t0
        plan = await post("/_api/explain", {"query": query, "bindVars": binds})
        nodes = [f"{x['type']}" + (f" index={x.get('indexes', [{}])[0].get('fields')}" if x["type"] == "IndexNode" else "")
                 for x in plan["plan"]["nodes"]]
    return {"store": "arango", "edges": 2 * n, "seconds": round(took, 3), "result": rows.get("result"), "plan": nodes}


async def postgres(url: str, n: int, index: bool) -> dict:
    import psycopg
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("DELETE FROM graph.edges WHERE org_id = %s", (ORG,))
        c.execute("ALTER TABLE graph.edges DISABLE TRIGGER USER")
        c.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT %s::text, 'nodeRelations', 'blocks', 'p' || (i %% 2000), 'blocks', 'p' || ((i * 7 + 1) %% 2000), 'c' || i,
                   jsonb_build_object('source', %s::text, 'orgId', %s::text, 'recordGroupId', CASE WHEN i %% 2 = 0 THEN %s::text ELSE 'other-' || (i %% 50) END,
                                      'buildGeneration', i %% 100, 'relationshipType', 'CALLS')
            FROM generate_series(0, %s::int) i""", (ORG, SOURCE, ORG, GROUP, 2 * n - 1))
        if index:
            c.execute("CREATE INDEX IF NOT EXISTS edges_by_group ON graph.edges (org_id, coll, (doc->>'recordGroupId')) WHERE doc ? 'buildGeneration'")
        c.execute("ANALYZE graph.edges")
        query = """SELECT coalesce(max((e.doc->>'buildGeneration')::numeric), 0)::bigint FROM graph.edges e
                   WHERE e.org_id = %s AND e.coll = ANY(%s) AND e.doc->>'recordGroupId' = %s AND e.doc->>'source' = %s"""
        args = (ORG, ["nodeRelations", "recordLinks"], GROUP, SOURCE)
        t0 = time.perf_counter()
        row = c.execute(query, args).fetchone()
        took = time.perf_counter() - t0
        plan = [r[0] for r in c.execute("EXPLAIN (ANALYZE, BUFFERS) " + query, args).fetchall()]
    return {"store": "postgres", "edges": 2 * n, "seconds": round(took, 3), "result": row[0], "index": index, "plan": plan}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("store", choices=["neo4j", "arango", "postgres"])
    ap.add_argument("url")
    ap.add_argument("--edges", type=int, default=400_000, help="edges of the repo (as many again belong to other repos)")
    ap.add_argument("--index", action="store_true")
    a = ap.parse_args()
    out = asyncio.run({"neo4j": neo4j, "arango": arango, "postgres": postgres}[a.store](a.url, a.edges, a.index))
    print("EXPLAIN " + json.dumps(out))


if __name__ == "__main__":
    main()
