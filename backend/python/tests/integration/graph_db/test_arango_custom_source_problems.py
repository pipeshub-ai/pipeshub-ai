"""The list of a source's problems on a real ArangoDB."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import custom_source_problems_cases as cases
from tests.integration.graph_db.ingest_rows_contract import case_id
from tests.integration.graph_db.test_ingest_rows_arango import (  # noqa: F401 - the fixture
    harness,
)

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _records_as_written_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """The records are cut down to what the list reads."""
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_custom_source_problems(harness, case) -> None:  # noqa: F811
    await case(harness)


_FILL = """FOR g IN 1..@n INSERT {_key: CONCAT(@source, '-', g), orgId: @org, connectorId: @source, indexingStatus: 'COMPLETED',
    recordName: 'item', externalRecordId: TO_STRING(g), recordType: 'FILE', origin: 'CONNECTOR', createdAtTimestamp: 1} INTO records"""
_EMPTY = "FOR r IN records FILTER r.connectorId == @source AND STARTS_WITH(r._key, @prefix) REMOVE r IN records"


async def test_a_page_of_a_big_source(harness) -> None:  # noqa: F811
    client, filled = harness.provider.http_client, []

    async def fill(org: str, source: str, n: int) -> None:
        filled.append(source)
        await client.execute_aql(_FILL, {"n": n, "source": source, "org": org})

    try:
        await cases.a_page_of_a_big_source_reads_its_problems_only(harness, fill, harness.rows_examined, bound=1500)
    finally:
        for source in filled:
            await client.execute_aql(_EMPTY, {"source": source, "prefix": source + "-"})
