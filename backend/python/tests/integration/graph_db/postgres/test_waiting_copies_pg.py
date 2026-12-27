"""``waiting_copies_contract`` on PostgreSQL. Needs PG_CORE_URL, as the other PostgreSQL provider tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db import waiting_copies_contract as contract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.core.db import KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture
async def world(pg_provider: PostgresGraphProvider, pg_db: KernelDB) -> AsyncIterator[contract.World]:
    async def is_waited_on(transaction: str) -> bool:
        holder = await pg_provider._q(lambda tx: tx.fetchval("SELECT pg_backend_pid()"), transaction)
        return await pg_db.run(lambda tx: tx.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))", holder)) > 0

    world = contract.World(pg_provider, is_waited_on)
    with for_org(world.org, job="waiting-copies-test"):
        yield world
        await world.clean_up()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_waiting_copies(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
