"""The bounded walk down (``access._down`` with a cap) reads at most twice the nodes its cap leaves in each statement, so a
parent with a million children is never read whole: the record filter's reader walk keeps its memory bounded on a huge app.
The cap holds the new nodes, not the rows: a child reached over two edges is one node."""
from __future__ import annotations

from typing import Any

import pytest

from app.services.graph_db.postgres import access


class _Tx:
    """A parent with ``children`` children: each children statement returns them, up to the statement's LIMIT parameter."""

    def __init__(self, children: int, repeats: int = 1) -> None:
        self.children = children
        self.repeats = repeats
        self.rows_read = 0
        self.limits: list[int | None] = []

    async def fetchrow(self, *_: Any) -> tuple[str, ...]:  # noqa: ANN401
        return ("on",) * 5

    async def fetchval(self, *_: Any) -> None:  # noqa: ANN401
        return None

    async def fetch(self, sql: str, _org: str, _colls: list[str], ids: list[str], *rest: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        # The statement's LIMIT is its last parameter (NULL reads every row).
        assert sql.rstrip().endswith(f"LIMIT ${len(rest) + 3}"), sql
        self.limits.append(rest[-1])
        held = self.children * self.repeats if "app-1" in ids else 0
        n = held if rest[-1] is None else min(held, int(rest[-1]))
        self.rows_read += n
        return [{"from_coll": "apps", "from_id": "app-1", "to_coll": "records", "to_id": f"r{i % self.children}", "model": None, "cid": "app-1"}
                for i in range(n)]


@pytest.mark.parametrize("mode", ["open", "app"])
async def test_a_capped_walk_down_reads_at_most_twice_what_its_cap_leaves(mode: str) -> None:
    tx = _Tx(children=40)
    with pytest.raises(access.ReachOverflow):
        await access._down(tx, "org-1", [("apps", "app-1")], mode, [], "app-1", cap=5)
    assert tx.rows_read <= 12, f"read {tx.rows_read} rows for a cap of 5"


async def test_a_child_reached_over_two_edges_counts_once_against_the_cap() -> None:
    tx = _Tx(children=4, repeats=2)
    reached = await access._down(tx, "org-1", [("apps", "app-1")], "open", [], "app-1", cap=5)
    assert reached == {("records", f"r{i}") for i in range(4)}


async def test_a_walk_down_under_its_cap_reads_everything_and_answers() -> None:
    tx = _Tx(children=4)
    reached = await access._down(tx, "org-1", [("apps", "app-1")], "open", [], "app-1", cap=5)
    assert reached == {("records", f"r{i}") for i in range(4)}


async def test_an_uncapped_walk_down_has_no_limit() -> None:
    tx = _Tx(children=40)
    reached = await access._down(tx, "org-1", [("apps", "app-1")], "open", [], "app-1")
    assert len(reached) == 40
    assert tx.limits and all(limit is None for limit in tx.limits)
