"""The bounded walk down that decides each record by the search's filters (``access._down_kept``): a node a shorter path reaches later is read again, and a walk whose
paths converge on records the filters drop reads a bounded number of rows."""
from __future__ import annotations

from typing import Any

import pytest

from app.services.graph_db.postgres import access


class _Tx:
    """A graph of ``{parent: [children]}`` (a node is ``(collection, id)``); each children statement returns the children of the parents it is asked for."""

    def __init__(self, graph: dict[tuple[str, str], list[tuple[str, str]]]) -> None:
        self.graph = graph
        self.rows_read = 0

    async def fetchrow(self, *_: Any) -> tuple[str, ...]:  # noqa: ANN401
        return ("on",) * 5

    async def fetchval(self, *_: Any) -> None:  # noqa: ANN401
        return None

    async def fetch(self, sql: str, _org: str, colls: list[str], ids: list[str], *rest: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """The statement's LIMIT is its last parameter, or the one before the child key the page statements read after."""
        paged = "_page" in sql
        after = (rest[-2], rest[-1]) if paged else ("", "")
        limit = rest[-3] if paged else rest[-1]
        rows = [{"from_coll": c, "from_id": i, "to_coll": tc, "to_id": ti, "model": None, "cid": "app-1"}
                for c, i in zip(colls, ids, strict=True) for tc, ti in sorted(self.graph.get((c, i), [])) if (tc, ti) > after][:limit]
        self.rows_read += len(rows)
        return rows


async def _keep_all(ids: set[str]) -> set[str]:
    return ids


async def _keep_none(_ids: set[str]) -> set[str]:
    return set()


def _g(i: str) -> tuple[str, str]:
    return ("recordGroups", i)


def _r(i: str) -> tuple[str, str]:
    return ("records", i)


async def test_a_node_reached_first_by_a_long_path_is_read_again_when_a_shorter_one_reaches_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the depth limit at 3: S -> A -> A2 -> H is H at the limit (its children are not read), and S -> B -> H reaches it sooner, so the record below it is read."""
    monkeypatch.setattr(access, "MAX_HOPS", 3)
    monkeypatch.setattr(access, "_CHUNK", 1)      # A is read to its end before B is
    graph = {_g("S"): [_g("A"), _g("B")], _g("A"): [_g("A2")], _g("A2"): [_g("H")], _g("B"): [_g("H")], _g("H"): [_r("R")]}
    _others, kept = await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=10, keep=_keep_all)  # type: ignore[arg-type]
    assert kept == {"R"}


async def test_a_walk_whose_paths_converge_on_dropped_records_reads_a_bounded_number_of_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Six layers of three records, each record the parent of the next layer's three: 3**6 paths over 18 records. The filters drop them all."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 2, raising=False)
    monkeypatch.setattr(access, "_CHUNK", 1)
    graph: dict[tuple[str, str], list[tuple[str, str]]] = {_g("S"): [_r(f"L0-{j}") for j in range(3)]}
    for layer in range(5):
        for j in range(3):
            graph[_r(f"L{layer}-{j}")] = [_r(f"L{layer + 1}-{k}") for k in range(3)]
    tx = _Tx(graph)
    with pytest.raises(access.ReachOverflow):
        await access._down_kept(tx, "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    assert tx.rows_read < 200, tx.rows_read      # the 18 records are read once (54 rows) and a repeat read is charged to the bound of 20 rows; every path would read 3000+


async def test_a_walk_with_no_ceiling_of_its_own_is_not_cut_at_the_node_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader driver of a search with no kind index passes a ceiling of 10**12: more groups than the node bound must still complete."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 3)
    graph = {_g("S"): [_g(f"G{i}") for i in range(8)], **{_g(f"G{i}"): [_r(f"R{i}")] for i in range(8)}}
    others, kept = await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=10**12, keep=_keep_all)  # type: ignore[arg-type]
    assert len(others) == 8 and kept == {f"R{i}" for i in range(8)}
