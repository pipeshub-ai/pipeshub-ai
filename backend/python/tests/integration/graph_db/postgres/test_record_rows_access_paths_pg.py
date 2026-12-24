"""PostgreSQL: record rows hold exactly what ``check_access`` admits on every access path to a Collection, a group's
grant included (``record_rows_access_paths_support``). CI: pg-runtime."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_access_paths_support as paths
from tests.integration.graph_db.postgres.title_pg_store import PgStore
from tests.integration.graph_db.record_rows_access_paths_support import (
    check_rows_on_access_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


@pytest.mark.parametrize("variant", paths.VARIANTS)
async def test_rows_hold_what_check_access_admits_on_every_access_path(store: PgStore, variant: str) -> None:
    print(await check_rows_on_access_path(store, variant))
