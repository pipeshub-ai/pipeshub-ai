"""Against real servers (Neo4j 5.26, ArangoDB 3.12): record rows' time depends on what the viewer can read only (
``record_rows_hidden_volume_support``). PostgreSQL in ``postgres/test_record_rows_hidden_volume_pg.py``. CI: backend-matrix
(graph_db); ``RECORD_ROWS_HIDDEN_N`` sizes the crowd (default 100k)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.record_rows_hidden_volume_support import (
    OPEN,
    OPEN_REASON,
    check_hidden_volume,
)
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("shape", ["inherit_only", "restricted", "inherit_restricted"])
async def test_hidden_records_do_not_move_the_time_of_a_rows_answer(store: GraphStore, shape: str, request: pytest.FixtureRequest) -> None:
    if (store.kind, shape) in OPEN:
        request.applymarker(pytest.mark.xfail(reason=OPEN_REASON, strict=False))
    print(await check_hidden_volume(store.provider, store.kind, shape))
