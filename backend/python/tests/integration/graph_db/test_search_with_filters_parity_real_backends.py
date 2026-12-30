"""Against real servers: ``search_with_filters`` answers every scope case exactly as it did before its scope
computation was factored out (``allowed_scope``). The goldens were recorded on the tree before that change. Cases in
``search_under_filters_support``; PostgreSQL in ``postgres/test_search_under_filters.py``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import search_under_filters_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.usefixtures("container_filter_on")
async def test_search_with_filters_golden_parity(store: GraphStore) -> None:
    await cases.check_search_with_filters_golden_parity(store)


@pytest.mark.usefixtures("container_filter_on")
async def test_the_engine_runs_only_under_people(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_the_engine_runs_only_under_people(store, monkeypatch)
