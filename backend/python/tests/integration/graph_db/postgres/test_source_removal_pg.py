"""Removing a custom source and erasing an org on PostgreSQL."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.postgres.ingest_rows import PostgresIngestRows
from tests.integration.graph_db import source_removal_cases as cases
from tests.integration.graph_db.ingest_rows_contract import Harness, case_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

TABLES = {"ledger": "ingest_ledger", "details": "ingest_details", "sessions": "ingest_sessions",
          "uploads": "ingest_uploads", "waiting": "ingest_waiting"}


class PgHarness(Harness):
    async def left(self, org: str, connector: str) -> dict[str, int]:
        with self.scope(org):
            return {
                name: await self.provider._q(lambda tx, table=table: tx.fetchval(
                    f"SELECT count(*) FROM ingest.{table} WHERE org_id = $1 AND connector_id = $2", org, connector), None)
                for name, table in TABLES.items()
            }


@pytest.fixture
async def world(pg_provider: PostgresGraphProvider) -> AsyncIterator[cases.World]:
    h = PgHarness(pg_provider, PostgresIngestRows(pg_provider), [])
    try:
        yield cases.World(h)
    finally:
        await h.clean_up()


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_source_removal(world: cases.World, case) -> None:
    await case(world)
