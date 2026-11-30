"""QA-N1a-32: the chunk of the unreadable-caller list is derived from each store's own memory, not a fixed number."""

from __future__ import annotations

import pytest

from app.services.graph_db.common.chunk_budget import (
    ARANGO_BYTES_PER_KEY,
    MIN_CHUNK,
    POSTGRES_BYTES_PER_KEY,
    arango_budget_bytes,
    chunk_keys,
    postgres_budget_bytes,
)
from app.services.graph_db.common.uncalled_scan import DEFAULT_CHUNK

GIB = 1024**3


def test_the_chunk_is_the_budget_over_the_measured_cost_of_a_key() -> None:
    assert chunk_keys(100 * 1024 * 1024, ARANGO_BYTES_PER_KEY) == 100 * 1024 * 1024 // 131
    assert chunk_keys(64 * 1024 * 1024, POSTGRES_BYTES_PER_KEY) == 64 * 1024 * 1024 // 80


def test_a_bigger_server_gets_a_bigger_chunk_and_a_tiny_one_a_floor() -> None:
    sizes = [chunk_keys(arango_budget_bytes(m * GIB), ARANGO_BYTES_PER_KEY) for m in (2, 4, 16, 64)]
    assert sizes == sorted(sizes) and len(set(sizes)) == 4
    assert chunk_keys(arango_budget_bytes(1024), ARANGO_BYTES_PER_KEY) == MIN_CHUNK


@pytest.mark.parametrize("budget", [None, 0, -5])
def test_a_store_that_does_not_say_gets_the_fallback_not_a_guess(budget: int | None) -> None:
    assert chunk_keys(budget, ARANGO_BYTES_PER_KEY) == DEFAULT_CHUNK


@pytest.mark.parametrize(
    ("text", "want"),
    [("4MB", 4 * 1024**2), ("64MB", 64 * 1024**2), ("1GB", GIB), ("512kB", 512 * 1024), ("4096", 4096 * 1024), (None, None), ("lots", None), ("", None)],
)
def test_work_mem_is_read_in_bytes(text: str | None, want: int | None) -> None:
    assert postgres_budget_bytes(text) == want


def test_postgres_default_work_mem_gives_about_the_old_fixed_chunk() -> None:
    assert 40_000 < chunk_keys(postgres_budget_bytes("4MB"), POSTGRES_BYTES_PER_KEY) < 60_000
