"""Against real servers (Neo4j 5.26, ArangoDB 3.12): record rows hold exactly what ``check_access`` admits on every
access path to a Collection, a group's grant included. Cases in ``record_rows_access_paths_support``; PostgreSQL in
``postgres/test_record_rows_access_paths_pg.py``. CI: backend-matrix (graph_db)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_access_paths_support as paths
from tests.integration.graph_db.record_rows_access_paths_support import (
    check_rows_on_access_path,
)
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("variant", paths.VARIANTS)
async def test_rows_hold_what_check_access_admits_on_every_access_path(store: GraphStore, variant: str) -> None:
    print(await check_rows_on_access_path(store, variant))
