"""PostgreSQL: the record filter engine, under both drivers, equals an independent model and the deleted world, and
the search equals its deleted world, on the review's own worlds (cases in ``record_filter_review_support``)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_review_support as review
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.mark.parametrize("small", [False, True], ids=["default", "small_k"])
async def test_the_engine_equals_the_model_and_the_deleted_world(
    pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager], small: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review.setup_env(small, monkeypatch)
    problems, known, stats = await review.probe_store(PgStore(pg_provider, org_ctx), review.SEEDS, small, monkeypatch)
    print(f"postgres {stats} known differences: {len(known)}")
    assert stats["nonempty"] > 0
    assert not problems, f"{len(problems)} problems; first: {problems[:3]}"
