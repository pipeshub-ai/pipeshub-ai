"""Against a real Neo4j 5.26: ``get_connector_stats`` finds a connector's groups without passing its records.

Records and nested groups hang from a group by the same relationship. A walk down from the App to find the groups
therefore read every record, and the count then read them again. The groups are now found by ``connectorId`` and walked
up to the App: the PROFILE pins that the walk's rows follow the groups, not the records. The counts stay the same: a
nested group counts, a group cut off from the App does not, a record in two groups counts once.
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

RECORDS_PER_GROUP = 1_000
# Four groups, each at most two hops below the App; a walk down passes the 3,000 records.
MAX_WALK_ROWS = 50


def _walks(plan: dict) -> list[int]:
    """The rows of every variable-length expand of the plan."""
    own = [int(plan.get("rows") or 0)] if "VarLengthExpand" in str(plan.get("operatorType") or "") else []
    return own + [rows for c in plan.get("children") or [] for rows in _walks(c)]


async def _profile(statement: str, parameters: dict) -> dict:
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            result = await session.run("PROFILE " + statement, parameters)
            _ = [r async for r in result]
            return (await result.consume()).profile
    finally:
        await driver.close()


async def test_the_groups_are_found_without_reading_the_records(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = await _open_neo4j(monkeypatch)
    q = provider.client.execute_query
    org = f"org-csp-{uuid.uuid4().hex[:8]}"
    app = f"app-{org}"
    try:
        await provider.ensure_schema()
        await q("""
            CREATE (app:App {id: $app, orgId: $org, type: 'Drive'}),
                   (top:RecordGroup {id: 'top-' + $org, orgId: $org, connectorId: $app}),
                   (nested:RecordGroup {id: 'nested-' + $org, orgId: $org, connectorId: $app}),
                   (cut:RecordGroup {id: 'cut-' + $org, orgId: $org, connectorId: $app}),
                   (stub:RecordGroup {id: 'stub-' + $org, connectorId: $app}),
                   (top)-[:BELONGS_TO]->(app), (nested)-[:BELONGS_TO]->(top), (stub)-[:BELONGS_TO]->(app)
            """, parameters={"app": app, "org": org})
        for group in ("top", "nested", "cut"):
            await q("""
                MATCH (g:RecordGroup {id: $g + '-' + $org})
                UNWIND range(1, $n) AS k
                CREATE (:Record {id: $g + '-' + $org + '-' + toString(k), orgId: $org, connectorId: $app,
                                 recordType: 'FILE', indexingStatus: 'COMPLETED', mimeType: 'text/plain'})
                       -[:BELONGS_TO]->(g)
                """, parameters={"g": group, "org": org, "app": app, "n": RECORDS_PER_GROUP})
        # In two groups, one of them without an orgId, as a sync creates it from a record.
        await q("""
            MATCH (r:Record {id: 'top-' + $org + '-1'}), (stub:RecordGroup {id: 'stub-' + $org})
            CREATE (r)-[:BELONGS_TO]->(stub)
            CREATE (:Record {id: 'stub-' + $org + '-1', orgId: $org, connectorId: $app, recordType: 'FILE',
                             indexingStatus: 'COMPLETED', mimeType: 'text/plain'})-[:BELONGS_TO]->(stub)
            """, parameters={"org": org, "app": app})
        await q("CALL db.awaitIndexes(300)")

        captured: list[tuple[str, dict]] = []

        async def spy(query: str, parameters: dict | None = None, **kw: object) -> list[dict]:
            captured.append((query, dict(parameters or {})))
            return await q(query, parameters=parameters, **kw)

        monkeypatch.setattr(provider.client, "execute_query", spy)
        result = await provider.get_connector_stats(org, app, include_entities=False)
        monkeypatch.setattr(provider.client, "execute_query", q)

        assert result["success"], result
        assert result["data"]["stats"]["total"] == 2 * RECORDS_PER_GROUP + 1
        statement, parameters = next((s, p) for s, p in captured if "(r:Record)" in s)
        walks = _walks(await _profile(statement, parameters))
        assert walks, "the plan must hold the walk between the groups and the App"
        assert sum(walks) <= MAX_WALK_ROWS, f"the walk passed {walks} rows for four groups"
    finally:
        await q("MATCH (n) WHERE n.orgId = $org OR n.id = 'stub-' + $org DETACH DELETE n", parameters={"org": org})
        await provider.disconnect()
