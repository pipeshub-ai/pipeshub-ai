"""PostgreSQL: the deleted-record sweep takes no record group and no app the graph holds for a deleted record. The same
case as ``tests/integration/graph_db/test_sweep_containers_real_backends.py``. Needs a migrated database: PG_CORE_URL,
PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import sweep_containers_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


async def test_only_what_the_store_holds_as_nothing_goes(store: PgStore, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_only_what_the_store_holds_as_nothing_goes(store, monkeypatch)
