"""A mail thread on a real PostgreSQL graph. Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from tests.support.mail_thread_world import run_scenario

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_a_reply_finds_the_stored_mail_it_answers_and_the_thread_is_read_in_order(
    pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]
) -> None:
    org = uuid.uuid4().hex[:24]
    with org_ctx(org):
        await run_scenario(pg_provider, org)
