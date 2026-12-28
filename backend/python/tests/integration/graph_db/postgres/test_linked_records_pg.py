"""``get_linked_records`` against a real PostgreSQL graph. Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from tests.support.linked_records_world import run_scenario

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_records_linked_both_ways_come_back_once_per_relation_type(
    pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]
) -> None:
    org = uuid.uuid4().hex[:24]
    with org_ctx(org):
        await run_scenario(pg_provider, org)
