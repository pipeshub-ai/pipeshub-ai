"""PostgreSQL: record rows' time depends on what the viewer can read only (
``record_rows_hidden_volume_support``). CI: pg-runtime."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.record_rows_hidden_volume_support import (
    OPEN,
    OPEN_REASON,
    check_hidden_volume,
)

if TYPE_CHECKING:
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.mark.parametrize("shape", ["inherit_only", "restricted", "inherit_restricted"])
async def test_hidden_records_do_not_move_the_time_of_a_rows_answer(
    pg_service_provider: PostgresGraphProvider, shape: str, request: pytest.FixtureRequest,
) -> None:
    if ("postgres", shape) in OPEN:
        request.applymarker(pytest.mark.xfail(reason=OPEN_REASON, strict=False))
    print(await check_hidden_volume(pg_service_provider, "postgres", shape))
