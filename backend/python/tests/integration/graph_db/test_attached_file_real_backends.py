"""Against real servers (Neo4j 5.26, ArangoDB 3.12): a question with a file attached reads what it reads without the file.
Cases in ``attached_file_support``; PostgreSQL in ``postgres/test_search_under_filters.py``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import attached_file_support as cases
from tests.integration.graph_db.search_e2e_support import Harness, e2e_world
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("loop", cases.LOOPS)
@pytest.mark.usefixtures("container_filter_on")
async def test_an_attached_file_does_not_change_what_a_turn_reads(
    store: GraphStore, loop: str, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    await cases.check_an_attached_file_does_not_change_what_is_read(Harness(store, e2e_world(), str(tmp_path), monkeypatch), loop)


@pytest.mark.parametrize("loop", cases.LOOPS)
@pytest.mark.usefixtures("container_filter_off")
async def test_nor_on_the_record_id_route(store: GraphStore, loop: str, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    await cases.check_an_attached_file_does_not_change_what_is_read(Harness(store, e2e_world(), str(tmp_path), monkeypatch), loop)
