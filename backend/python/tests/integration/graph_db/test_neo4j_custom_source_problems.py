"""The list of a source's problems on a real Neo4j."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import custom_source_problems_cases as cases
from tests.integration.graph_db.ingest_rows_contract import case_id
from tests.integration.graph_db.test_ingest_rows_neo4j import (  # noqa: F401 - the fixture
    harness,
)

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _records_as_written_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """The records are cut down to what the list reads."""
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_custom_source_problems(harness, case) -> None:  # noqa: F811
    await case(harness)


_FILL = """UNWIND range($first, $last) AS g CREATE (:Record {id: $source + '-' + toString(g), orgId: $org, connectorId: $source,
                                                  indexingStatus: 'COMPLETED', recordName: 'item', externalRecordId: toString(g)})"""
_EMPTY = "MATCH (n:Record {connectorId: $source}) WHERE n.id STARTS WITH $prefix WITH n LIMIT 10000 DETACH DELETE n RETURN count(*) AS gone"


async def test_a_page_of_a_big_source(harness) -> None:  # noqa: F811
    client, filled = harness.provider.client, []

    async def fill(org: str, source: str, n: int) -> None:
        filled.append(source)
        for first in range(1, n + 1, 10_000):  # one transaction per batch: a small server cannot hold them all in one
            await client.execute_query(_FILL, {"first": first, "last": min(first + 9_999, n), "source": source, "org": org})

    try:
        await cases.a_page_of_a_big_source_reads_its_problems_only(harness, fill, harness.rows_examined, bound=1500)
    finally:
        for source in filled:
            while (await client.execute_query(_EMPTY, {"source": source, "prefix": source + "-"}))[0]["gone"]:
                pass
