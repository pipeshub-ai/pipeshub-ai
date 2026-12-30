"""A code-file path prefix is read within its connector and record group on Neo4j and ArangoDB (CG05): a None filter matches a row without
the field, and the scoped read answers the scope's files by seeking the scope's index (path last) instead of walking the organisation's
files under the prefix.

The same checks for PostgreSQL are in postgres/test_codegraph.py. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_provider import (
    _CODE_FILE_PREFIX_SEEK_FIELDS,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
LOG = logging.getLogger("code-prefix-scope-real-backends")
FILES = CollectionNames.CODE_FILES.value
FOREIGN = 3000          # another connector's files of the same org, all sorting before this connector's


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, IGraphDBProvider]]:
    try:
        g = await (connect_neo4j(LOG, monkeypatch) if request.param == "neo4j" else connect_arango(LOG, "code_prefix_scope_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    try:
        # connect_* skips the schema on a store that has its constraints already (one set up by an older build): the plans read here need the scope's indexes.
        if request.param == "neo4j":
            for statement in (q for q in g._generate_performance_indexes() if "code_file_org_connector" in q):
                await g.client.execute_query(statement)
            await g.client.execute_query("CALL db.awaitIndexes(300)")
        else:
            for fields in _CODE_FILE_PREFIX_SEEK_FIELDS.values():
                await g.http_client.ensure_persistent_index(FILES, fields)
        yield request.param, g
    finally:
        with contextlib.suppress(Exception):
            await g.disconnect()


async def _write(kind: str, g: IGraphDBProvider, rows: list[dict]) -> None:
    if kind == "neo4j":
        await g.client.execute_query("UNWIND $rows AS r CREATE (c:Codefiles) SET c = r", {"rows": rows})
    else:
        await g.http_client.execute_aql("FOR r IN @rows INSERT MERGE(r, {_key: r.id}) INTO @@c", {"rows": rows, "@c": FILES})


async def _drop(kind: str, g: IGraphDBProvider, org: str) -> None:
    if kind == "neo4j":
        await g.client.execute_query("MATCH (c:Codefiles) WHERE c.orgId = $org CALL (c) { DELETE c } IN TRANSACTIONS OF 5000 ROWS", {"org": org})
    else:
        await g.http_client.execute_aql("FOR c IN @@c FILTER c.orgId == @org REMOVE c IN @@c", {"org": org, "@c": FILES})


@contextlib.asynccontextmanager
async def _world(kind: str, g: IGraphDBProvider) -> AsyncIterator[str]:
    """``FOREIGN`` files of connector ``o`` at ``aaa/``, three of ``c`` at ``src/`` (two in group ``g1``, one in ``g2``), one without the scope."""
    org = f"org-cpx-{uuid.uuid4().hex[:10]}"
    rows = [{"id": f"{org}-o{i}", "orgId": org, "filePath": f"aaa/{i:05d}.py", "connectorId": "o", "recordGroupId": "go"} for i in range(FOREIGN)]
    rows += [{"id": f"{org}-c{i}", "orgId": org, "filePath": f"src/{i}.py", "connectorId": "c", "recordGroupId": "g1" if i < 2 else "g2"} for i in range(3)]
    rows += [{"id": f"{org}-u", "orgId": org, "filePath": "src/u.py"}]
    await _write(kind, g, rows)
    try:
        yield org
    finally:
        await _drop(kind, g, org)


async def _keys(g: IGraphDBProvider, org: str, filters: dict, limit: int = 10, prefix: str = "") -> set[str]:
    with for_org(org, job="code-prefix-scope-test"):
        rows = await g.get_nodes_by_field_prefix(FILES, "filePath", prefix, filters={"orgId": org, **filters}, limit=limit,
                                                 raise_on_error=True, return_fields=["_key", "filePath"])
    return {r["_key"].removeprefix(f"{org}-") for r in rows}


async def test_a_prefix_scan_with_a_null_filter_reads_rows_without_the_field(store) -> None:
    kind, g = store
    async with _world(kind, g) as org:
        assert await _keys(g, org, {"connectorId": None}, prefix="src/") == {"u"}
        assert await _keys(g, org, {"connectorId": "c"}, prefix="src/") == {"c0", "c1", "c2"}       # a value still leaves the unscoped row out


def _db_hits(plan: dict) -> int:
    return int(plan.get("args", {}).get("DbHits", 0)) + sum(_db_hits(child) for child in plan.get("children", []))


async def test_the_scoped_prefix_scan_seeks_the_scope_index(store, monkeypatch) -> None:
    """The statement the provider sends for a scoped prefix reads the scope's entries, not the organisation's ``FOREIGN`` files under the prefix.
    (The answer alone would not show the fix: the store applied the connector before the limit already, so the rows read are what is checked.)"""
    kind, g = store
    sent: list[tuple[str, dict]] = []
    async with _world(kind, g) as org:
        if kind == "neo4j":
            run = g.client.execute_query

            async def spy(query: str, parameters: dict | None = None, **kw: object) -> list[dict]:
                sent.append((query, parameters))
                return await run(query, parameters=parameters, **kw)
            monkeypatch.setattr(g.client, "execute_query", spy)
            for scope in ({"connectorId": "c"}, {"connectorId": "c", "recordGroupId": "g1"}):
                sent.clear()
                assert await _keys(g, org, scope, limit=20000) == ({"c0", "c1"} if "recordGroupId" in scope else {"c0", "c1", "c2"})
                query, params = sent[-1]
                assert "USING INDEX SEEK" in query, query
                monkeypatch.setattr(g.client, "execute_query", run)
                from neo4j import AsyncGraphDatabase

                from tests.integration.real_graph import NEO4J_PASSWORD
                from tests.support import it_backends
                driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
                try:
                    async with driver.session() as session:
                        result = await session.run("PROFILE " + query, params)
                        _ = [r async for r in result]
                        plan = (await result.consume()).profile
                finally:
                    await driver.close()
                monkeypatch.setattr(g.client, "execute_query", spy)
                assert _db_hits(plan) < 100, (scope, _db_hits(plan), plan)      # the org-wide range is FOREIGN entries and more
        else:
            run = g.http_client.execute_aql

            async def spy(query: str, bind_vars: dict | None = None, **kw: object) -> list[dict]:
                sent.append((query, bind_vars))
                return await run(query, bind_vars=bind_vars, **kw)
            monkeypatch.setattr(g.http_client, "execute_aql", spy)
            for scope, fields in (({"connectorId": "c"}, ["orgId", "connectorId", "filePath"]),
                                  ({"connectorId": "c", "recordGroupId": "g1"}, ["orgId", "connectorId", "recordGroupId", "filePath"])):
                sent.clear()
                assert await _keys(g, org, scope, limit=20000) == ({"c0", "c1"} if "recordGroupId" in scope else {"c0", "c1", "c2"})
                query, bind = sent[-1]
                assert "indexHint" in query, query
                import aiohttp

                from tests.integration.real_graph import ARANGO_PASSWORD
                from tests.support import it_backends
                url = it_backends.endpoint("ARANGO_IT_URL").rstrip("/")
                async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", ARANGO_PASSWORD)) as http, http.post(
                        f"{url}/_db/code_prefix_scope_it/_api/explain", json={"query": query, "bindVars": bind}) as resp:
                    nodes = (await resp.json())["plan"]["nodes"]
                used = [ix["fields"] for n in nodes if n["type"] == "IndexNode" for ix in n["indexes"]]
                assert used == [fields], (scope, used)
