"""Generation 2 of the mails rule on a real PostgreSQL graph. Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from tests.support.mail_state_world import run_scenario

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = pytest.mark.integration


@pytest.fixture
def strict(monkeypatch: pytest.MonkeyPatch) -> None:
    # After the folder's conftest, which switches validation off for the provider contract tests.
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")


@pytest.mark.asyncio
async def test_both_generations_write_the_same_mails_and_the_bounds_hold(
    pg_provider: PostgresGraphProvider, pg_db, org_ctx: Callable[[str], AbstractContextManager], strict: None,
) -> None:
    org = uuid.uuid4().hex[:24]
    with org_ctx(org):
        try:
            await run_scenario(pg_provider, org)
        finally:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
