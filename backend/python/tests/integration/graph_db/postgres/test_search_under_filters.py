"""PostgreSQL: the ``search_with_filters`` golden parity and search, grep and titles end to end. The same cases as
``tests/integration/graph_db/test_search_with_filters_parity_real_backends.py`` and
``test_search_under_filters_e2e_real_backends.py``. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import attached_file_support as attached_file
from tests.integration.graph_db import search_e2e_support as search_e2e
from tests.integration.graph_db import search_under_filters_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


@pytest.mark.usefixtures("container_filter_on")
async def test_search_with_filters_golden_parity(store: PgStore) -> None:
    await cases.check_search_with_filters_golden_parity(store)


@pytest.mark.usefixtures("container_filter_on")
async def test_the_engine_runs_only_under_people(store: PgStore, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_the_engine_runs_only_under_people(store, monkeypatch)


@pytest.fixture
def harness(store: PgStore, monkeypatch: pytest.MonkeyPatch, tmp_path) -> search_e2e.Harness:
    return search_e2e.Harness(store, search_e2e.e2e_world(), str(tmp_path), monkeypatch)


@pytest.mark.parametrize("case", search_e2e.CASES)
async def test_search_under_filters_e2e(harness: search_e2e.Harness, case: str) -> None:
    await getattr(search_e2e, f"check_{case}")(harness)


@pytest.mark.parametrize("loop", attached_file.LOOPS)
@pytest.mark.usefixtures("container_filter_on")
async def test_an_attached_file_does_not_change_what_a_turn_reads(harness: search_e2e.Harness, loop: str) -> None:
    await attached_file.check_an_attached_file_does_not_change_what_is_read(harness, loop)


async def test_titles_honour_caller_bound(store: PgStore) -> None:
    await search_e2e.check_titles_honour_caller_bound(store)
