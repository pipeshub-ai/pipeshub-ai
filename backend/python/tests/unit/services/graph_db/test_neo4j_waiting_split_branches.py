"""Neo4j's due and deferral seeks are two bounded branches, each an equality prefix plus one range on the index.

A single ``clock > c OR (clock = c AND id > k)`` is a filter: the seek starts at the clock's lower bound and rereads every row of the cursor's clock, so a page deep into
many rows of one clock costs the rows already consumed. Branch one starts at ``(clock, id)``; branch two starts after the clock.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.services.graph_db.neo4j import neo4j_provider as m
from app.services.graph_db.neo4j.neo4j_provider import (
    Neo4jProvider,
    waiting_split_query,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("kind", ["due", "deferral"])
@pytest.mark.parametrize("hinted", [True, False])
def test_each_branch_has_no_or_and_one_range_on_the_index(kind: str, hinted: bool) -> None:
    clock = m._SPLIT_SEEKS[kind][4]
    at = waiting_split_query(kind, hinted=hinted, branch="at_clock")
    after = waiting_split_query(kind, hinted=hinted, branch="after_clock")
    for text in (at, after):
        assert " OR " not in text, "an OR is a filter: the seek could not start at the cursor"
        assert ("USING INDEX SEEK" in text) is hinted
    assert f"{clock} = $clock" in at and "r.id > $after" in at and f"{clock} > $clock" not in at
    assert "$bound" not in at, "a range beside the equality makes the seek read the whole range when the clocks are floats"
    assert f"{clock} > $clock" in after and f"{clock} <= $bound" in after and "r.id > $after" not in after


def test_a_page_of_a_due_or_deferral_read_needs_its_branch() -> None:
    with pytest.raises(ValueError, match="by branch"):
        waiting_split_query("due", hinted=True)


def _provider(rows_by_call: list[list[dict]]) -> tuple[Neo4jProvider, AsyncMock]:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider._execute_hinted = AsyncMock(side_effect=lambda *a, **k: rows_by_call.pop(0))
    provider._neo4j_to_arango_node = lambda row, _c: {"_key": row["id"], "queuedAtTimestamp": row.get("queuedAtTimestamp"), **row}
    return provider, provider._execute_hinted


def _row(key: str, clock: float) -> dict:
    return {"r": {"id": key, "queuedAtTimestamp": clock}}


async def test_the_second_branch_fills_what_the_first_leaves_and_the_order_is_kept() -> None:
    provider, execute = _provider([[_row("a", 5), _row("b", 5)], [_row("c", 7), _row("d", 8)]])
    page = await provider.get_waiting_split_page("org-1", "due", "QUEUED", "c1", 100.0, (5.0, "0"), 4)
    assert [d["_key"] for d in page] == ["a", "b", "c", "d"] and page.last_clock == 8
    assert [call.args[0].count("= $clock") for call in execute.await_args_list] == [1, 0], "branch one at the clock, then the rest after it"
    assert execute.await_args_list[1].args[2]["limit"] == 2, "the second branch reads only what the page still needs"


async def test_a_full_first_branch_does_not_read_the_second() -> None:
    provider, execute = _provider([[_row("a", 5), _row("b", 5)]])
    page = await provider.get_waiting_split_page("org-1", "due", "QUEUED", "c1", 100.0, (5.0, "0"), 2)
    assert len(page) == 2 and execute.await_count == 1


async def test_nothing_is_read_after_a_cursor_at_the_bound() -> None:
    provider, execute = _provider([[_row("a", 100)]])
    await provider.get_waiting_split_page("org-1", "due", "QUEUED", "c1", 100.0, (100.0, "0"), 5)
    assert execute.await_count == 1, "no row lies after the bound's own clock within the bound"


async def test_an_upload_is_one_read() -> None:
    provider, execute = _provider([[]])
    await provider.get_waiting_split_page("org-1", "upload", "NOT_STARTED", "c1", 0.0, None, 5)
    assert execute.await_count == 1


async def test_nothing_is_read_for_a_cursor_past_the_bound() -> None:
    """The first branch has no bound of its own, so a cursor past the bound must not read it (nothing at that clock is due)."""
    provider, execute = _provider([])
    page = await provider.get_waiting_split_page("org-1", "due", "QUEUED", "c1", 100.0, (101.5, "0"), 5)
    assert len(page) == 0 and execute.await_count == 0
