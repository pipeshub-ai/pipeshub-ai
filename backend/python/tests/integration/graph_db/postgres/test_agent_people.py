"""PostgreSQL: the knowledge tools' ``people`` argument answers the same with every record the reader cannot read
deleted. The same cases as ``tests/integration/graph_db/test_agent_people_real_backends.py``. Needs a migrated
database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import agent_people_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


async def test_agent_people_answer_ignores_records_the_reader_cannot_read(store: PgStore) -> None:
    await cases.check_answer_ignores_records_the_reader_cannot_read(store)


async def test_agent_ambiguous_reply_names_only_reachable_people(store: PgStore) -> None:
    await cases.check_ambiguous_reply_names_only_reachable_people(store)


async def test_agent_people_no_bound_decides_who_is_shown(store: PgStore) -> None:
    await cases.check_no_bound_decides_who_is_shown(store)


async def test_agent_search_tool_answer_ignores_records_the_reader_cannot_read(
    store: PgStore, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await cases.check_tool_answer_ignores_records_the_reader_cannot_read(store, str(tmp_path), monkeypatch)


async def test_agent_people_no_bound_decides_who_is_shown_on_behalf(store: PgStore) -> None:
    await cases.check_no_bound_decides_who_is_shown_on_behalf(store)


async def test_agent_people_more_hidden_namesakes_than_any_ceiling(store: PgStore) -> None:
    await cases.check_more_hidden_namesakes_than_any_ceiling(store)


async def test_people_linked_to_records_is_the_join_of_the_given_records(store: PgStore) -> None:
    await cases.check_people_linked_to_records(store)


@pytest.mark.parametrize("tool", [
    "search_timeline",
    "summarize",
    "navigate",
])
async def test_agent_other_tools_ignore_records_the_reader_cannot_read(
    store: PgStore, tmp_path, monkeypatch: pytest.MonkeyPatch, tool: str,
) -> None:
    await cases.check_other_tools_ignore_records_the_reader_cannot_read(store, str(tmp_path), monkeypatch, tool)


async def test_agent_people_missing_token_user_never_depends_on_the_count(store: PgStore) -> None:
    await cases.check_missing_token_user_never_depends_on_the_count(store)



async def test_people_linked_to_records_never_follows_another_orgs_record(store: PgStore) -> None:
    await cases.check_join_never_follows_another_orgs_record(store)


# R3-1: the vrid is decided by its smallest readable copy (the integration core's rule); red on a tree without it.
async def test_agent_people_twin_vrid_lookup_ignores_the_unreadable_copy(store: PgStore) -> None:
    await cases.check_twin_vrid_people_lookup_ignores_the_unreadable_copy(store)


async def test_agent_people_twin_vrid_search_answer_ignores_the_unreadable_copy(store: PgStore) -> None:
    await cases.check_twin_vrid_search_answer_ignores_the_unreadable_copy(store)
