"""``replaced_upload_contract`` on PostgreSQL. Needs PG_CORE_URL, as the other PostgreSQL provider tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.db import DeadlockDetected
from tests.integration.graph_db import replaced_upload_contract as contract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture
async def world(pg_provider: PostgresGraphProvider) -> AsyncIterator[contract.World]:
    async with contract.world_on(pg_provider, lambda: DeadlockDetected("deadlock detected")) as world:
        yield world


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_replaced_upload(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
