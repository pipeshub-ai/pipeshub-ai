"""How far the total of a listing that is counted in windows of its own reads on (``KhListingMixin._kh_tally``)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.graph_db.postgres import kh_listing


@pytest.mark.parametrize(("rows", "one_in", "whole", "total", "capped"), [
    (200_000, 1, False, 10_000, True),       # the cap is in sight: read on to it, past COUNT_S
    (200_000, 5, False, 5_800, True),        # still in sight, and the time is up first
    (200_000, 10, False, 750, True),         # out of sight: COUNT_S
    (25_000, 10, True, 2_500, False),        # few rows, counted to their end
])
async def test_a_count_reads_on_past_count_s_only_to_an_end_it_can_reach(monkeypatch: pytest.MonkeyPatch, rows: int, one_in: int, whole: bool, total: int, capped: bool) -> None:
    now = [0.0]
    monkeypatch.setattr(kh_listing, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def window(n: int, last: dict | None) -> list[dict]:
        at = last["at"] if last else 0
        read = min(n, rows - at)
        now[0] += read / 4_000      # rows a second
        return [{"kind": 3, "folder": False, "n": (at + read) // one_in - at // one_in, "window_rows": read, "at": at + read}]
    got, counts, over = await kh_listing.KhListingMixin._kh_tally(None, window, 500, None, [], 8.0, whole=whole)
    assert (got, over) == (pytest.approx(total, rel=0.05), capped) and sum(counts.values()) == got
    assert now[0] <= (8.0 if whole or one_in <= 5 else kh_listing.COUNT_S)


async def test_a_window_that_does_not_end_in_time_leaves_what_the_ones_before_it_counted() -> None:
    async def window(n: int, last: dict | None) -> list[dict]:
        if last:
            raise kh_listing.TooLong
        return [{"kind": 3, "folder": False, "n": 400, "window_rows": n}]
    assert await kh_listing.KhListingMixin._kh_tally(None, window, 500, None, [], 8.0, whole=True) == (400, {"record": 400}, True)
