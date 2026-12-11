"""PostgreSQL: ``get_records_people_summary`` (the cases of ``records_people_summary_support``; Neo4j and ArangoDB in
``test_record_people_summary_real_backends.py``). Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext
from tests.integration.graph_db import records_people_summary_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


@pytest.mark.parametrize("case", cases.CASES)
async def test_records_people_summary(store: PgStore, case: str) -> None:
    await getattr(cases, f"check_{case}")(store)


async def test_a_call_without_an_org_fails_instead_of_answering_empty(store: PgStore) -> None:
    await store.load(cases.summary_world())
    with pytest.raises(MissingOrgContext):
        await store.provider.get_records_people_summary(
            [cases.MULTI], store.org(cases.ORG_A), author_edges=cases.AUTHOR, modifier_edges=cases.EDITOR)


async def test_another_orgs_id_reads_nothing(store: PgStore) -> None:
    await store.load(cases.summary_world())
    with store.scope(cases.ORG_A):
        got = await store.provider.get_records_people_summary(
            [cases.B_REC], store.org(cases.ORG_B), author_edges=cases.AUTHOR, modifier_edges=cases.EDITOR)
    assert got == {}
