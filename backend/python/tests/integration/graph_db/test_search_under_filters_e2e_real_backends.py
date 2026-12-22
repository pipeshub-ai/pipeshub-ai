"""Against real servers: search, keyword grep and title matches end to end through ``ops.search.execute_search``
(Neo4j 5.26, ArangoDB 3.12). Cases in ``search_e2e_support``; PostgreSQL in ``postgres/test_search_under_filters.py``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import search_e2e_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.fixture
def harness(store: GraphStore, monkeypatch: pytest.MonkeyPatch, tmp_path) -> cases.Harness:
    return cases.Harness(store, cases.e2e_world(), str(tmp_path), monkeypatch)


@pytest.mark.parametrize("case", cases.CASES)
async def test_search_under_filters_e2e(harness: cases.Harness, case: str) -> None:
    await getattr(cases, f"check_{case}")(harness)


async def test_titles_honour_caller_bound(store: GraphStore) -> None:
    await cases.check_titles_honour_caller_bound(store)
