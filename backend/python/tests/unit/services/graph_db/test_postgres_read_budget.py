"""``record_filter_readable``'s read budget on PostgreSQL: proportional to the ceiling, with a floor so a narrow answer's few-record reach is not cut."""
from __future__ import annotations

import pytest

from app.services.graph_db.dated_scope import READ_BUDGET_FACTOR
from app.services.graph_db.postgres.record_filter import READ_BUDGET_FLOOR, read_budget


@pytest.mark.parametrize("ceiling", [0, 1, 2, 3, 10])
def test_a_small_ceiling_still_reads_a_few_records_past_the_answer(ceiling: int) -> None:
    assert read_budget(ceiling) == READ_BUDGET_FLOOR
    assert read_budget(ceiling) > READ_BUDGET_FACTOR * max(1, ceiling)


@pytest.mark.parametrize("ceiling", [READ_BUDGET_FLOOR, 50_000])
def test_a_large_ceiling_keeps_the_proportional_budget(ceiling: int) -> None:
    assert read_budget(ceiling) == READ_BUDGET_FACTOR * ceiling
