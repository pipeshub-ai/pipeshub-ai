"""A custom source after a restore from backup, on PostgreSQL."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.postgres.ingest_rows import PostgresIngestRows
from tests.integration.graph_db import source_restore_cases as cases
from tests.integration.graph_db.ingest_rows_contract import Harness, case_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
async def harness(pg_provider: PostgresGraphProvider) -> AsyncIterator[Harness]:
    h = Harness(pg_provider, PostgresIngestRows(pg_provider), [])
    try:
        yield h
    finally:
        await h.clean_up()


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_source_restore(harness: Harness, monkeypatch: pytest.MonkeyPatch, case) -> None:
    await case(harness, monkeypatch)
