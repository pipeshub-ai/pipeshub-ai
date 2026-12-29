"""``replaced_content_contract`` on PostgreSQL. Needs PG_CORE_URL, as the other PostgreSQL provider tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db import replaced_content_contract as contract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture
async def world(pg_provider: PostgresGraphProvider) -> AsyncIterator[contract.World]:
    world = contract.World(pg_provider)
    with for_org(world.org, job="replaced-content-test"):
        yield world
        await world.clean_up()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_replaced_content(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
