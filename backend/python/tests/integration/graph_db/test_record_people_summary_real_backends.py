"""Against real servers: ``get_records_people_summary`` on Neo4j 5.26 and ArangoDB 3.12 (cases in
``records_people_summary_support``; PostgreSQL in ``postgres/test_record_people_summary.py``).

  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_record_people_summary_real_backends.py -m integration
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import records_people_summary_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("case", cases.CASES)
async def test_records_people_summary(store: GraphStore, case: str) -> None:
    await getattr(cases, f"check_{case}")(store)
