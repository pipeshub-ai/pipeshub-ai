"""Against real servers (Neo4j 5.26, ArangoDB 3.12): the deleted-record sweep takes no record group and no app the graph
holds for a deleted record. Cases in ``sweep_containers_support``; PostgreSQL in ``postgres/test_sweep_containers.py``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import sweep_containers_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Fixed node keys in one shared Neo4j and ArangoDB: one xdist group keeps them on one worker.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.xdist_group("graph_fixed_keys")]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


async def test_only_what_the_store_holds_as_nothing_goes(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_only_what_the_store_holds_as_nothing_goes(store, monkeypatch)
