"""Saves of one agent at the same moment, on the PostgreSQL graph (`../agent_saves_scenarios.py`).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.agent_saves_scenarios import (
    many_agents_saved_every_way,
    one_agent_saved_at_once,
    two_saves_of_one_agent,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.core.db import KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
async def org(pg_db: KernelDB, org_ctx) -> AsyncIterator[str]:
    made = uuid.uuid4().hex[:10].rjust(24, "0")
    yield made
    with org_ctx(made):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", made), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", made), write=True)


@pytest.mark.parametrize("scenario", [one_agent_saved_at_once, two_saves_of_one_agent, many_agents_saved_every_way],
                         ids=["one-agent-eight-saves", "two-tabs", "many-agents-every-way"])
async def test_concurrent_agent_saves(
    scenario: Callable[[PostgresGraphProvider, str], Awaitable[None]], pg_provider: PostgresGraphProvider, org: str,
) -> None:
    await scenario(pg_provider, org)
