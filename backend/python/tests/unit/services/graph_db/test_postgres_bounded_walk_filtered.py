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
        self.parents: dict[tuple[str, str], int] = {}
        for children in graph.values():
            for child in children:
                self.parents[child] = self.parents.get(child, 0) + 1

    async def fetchrow(self, *_: Any) -> tuple[str, ...]:  # noqa: ANN401
        return ("on",) * 5

    async def fetchval(self, *_: Any) -> None:  # noqa: ANN401
        return None

    async def fetch(self, sql: str, _org: str, colls: list[str], ids: list[str], *rest: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """The statement's LIMIT is its last parameter, or the one before the child key the page statements read after."""
        paged = "_page" in sql
        after = (rest[-2], rest[-1]) if paged else ("", "")
        limit = rest[-3] if paged else rest[-1]
        rows = [{"from_coll": c, "from_id": i, "to_coll": tc, "to_id": ti, "model": None, "cid": "app-1",
                 "shared": self.parents[(tc, ti)] > 1}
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
    assert tx.rows_read < 200, tx.rows_read      # every row that arrives at a node with two parents is charged to the bound of 20 rows; every path would read 3000+


async def test_a_walk_with_no_ceiling_of_its_own_is_not_cut_at_the_node_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader driver of a search with no kind index passes a ceiling of 10**12: more groups than the node bound must still complete."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 3)
    graph = {_g("S"): [_g(f"G{i}") for i in range(8)], **{_g(f"G{i}"): [_r(f"R{i}")] for i in range(8)}}
    others, kept = await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=10**12, keep=_keep_all)  # type: ignore[arg-type]
    assert len(others) == 8 and kept == {f"R{i}" for i in range(8)}


async def test_a_plain_tree_is_charged_nothing_whatever_its_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no work allowance at all, a tree (no node has two parents) is read whole, a wide dropped record (more than a page of children) included: no row is charged, and
    nothing about the ids or the process (a hash, a salt) can change that."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 0)
    graph = {_g("S"): [_g("A"), _g("B")], _g("A"): [_r(f"a{i}") for i in range(300)], _g("B"): [_r("F")], _r("F"): [_r(f"f{i}") for i in range(25)]}
    for i in range(300):
        graph[_r(f"a{i}")] = [_r(f"a{i}x")]
    tx = _Tx(graph)
    _others, kept = await access._down_kept(tx, "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    assert kept == set()
    assert tx.rows_read >= 300 + 25      # all of it was read


async def test_a_repeat_beside_fresh_siblings_is_charged_by_its_own_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped record R is under k groups; each group also holds 99 fresh leaves. The 20 rows of allowance are for the rows that arrive at R, however many fresh rows
    the same statements carry: k = 5 completes, k = 40 does not."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10_000)      # one page holds every statement
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 0, raising=False)

    def world(k: int) -> dict[tuple[str, str], list[tuple[str, str]]]:
        graph: dict[tuple[str, str], list[tuple[str, str]]] = {_g("S"): [_g(f"G{j}") for j in range(k)], _r("R"): [_r(f"r{i}") for i in range(9)]}
        for j in range(k):
            graph[_g(f"G{j}")] = [_r("R"), *[_r(f"G{j}-leaf{i}") for i in range(99)]]
        return graph

    async def run(k: int) -> None:
        monkeypatch.setattr(access, "WALK_WORK_FACTOR", 20 / 10_000)      # 20 rows
        await access._down_kept(_Tx(world(k)), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]

    await run(5)
    with pytest.raises(access.ReachOverflow):
        await run(40)


async def test_a_held_node_with_more_than_a_page_of_children_is_charged_when_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Group H (25 children, a page of 10) is first reached at the depth limit and again by a shorter path: its second read is a repeat, and its rows are charged."""
    monkeypatch.setattr(access, "MAX_HOPS", 3)
    monkeypatch.setattr(access, "_CHUNK", 1)
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 2)      # 20 rows

    def world(children: int) -> dict[tuple[str, str], list[tuple[str, str]]]:
        return {_g("S"): [_g("A"), _g("B")], _g("A"): [_g("A2")], _g("A2"): [_g("H")], _g("B"): [_g("H")], _g("H"): [_r(f"R{i}") for i in range(children)]}

    await access._down_kept(_Tx(world(5)), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    with pytest.raises(access.ReachOverflow):
        await access._down_kept(_Tx(world(25)), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]


async def test_a_dropped_record_with_a_second_parent_is_charged_for_each_read_of_its_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """S -> R and G1; G1 -> R and G2; G2 -> R: the record R (dropped by the filters, 25 single-parent leaves, a page of 10) is reached three times and its leaves are read
    three times. The arrivals are 3 charged rows; the two repeat reads of its 25 leaves are charged too, so the allowance of 20 rows is passed. R with one parent (a tree)
    is read whole with no allowance at all."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 2)
    leaves = [_r(f"leaf{i}") for i in range(25)]
    converging = {_g("S"): [_r("R"), _g("G1")], _g("G1"): [_r("R"), _g("G2")], _g("G2"): [_r("R")], _r("R"): leaves}
    with pytest.raises(access.ReachOverflow):
        await access._down_kept(_Tx(converging), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 0)
    tree = {_g("S"): [_r("R")], _r("R"): leaves}
    tx = _Tx(tree)
    await access._down_kept(tx, "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    assert tx.rows_read >= 26


async def test_the_whole_subtree_of_a_record_read_again_is_charged(monkeypatch: pytest.MonkeyPatch) -> None:
    """S -> R and G1; G1 -> R; R -> C (one parent) -> 25 leaves, all dropped. R is read twice, so C and its leaves are read twice: the repeat of C's 25 leaf rows passes the
    allowance of 20 rows. The first path reads them free."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 2)
    graph = {_g("S"): [_r("R"), _g("G1")], _g("G1"): [_r("R")], _r("R"): [_r("C")], _r("C"): [_r(f"leaf{i}") for i in range(25)]}
    with pytest.raises(access.ReachOverflow):
        await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
    tree = {_g("S"): [_r("R")], _r("R"): graph[_r("R")], _r("C"): graph[_r("C")]}
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 0)
    await access._down_kept(_Tx(tree), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]


@pytest.mark.parametrize("chunk", [1, 10_000])
async def test_a_repeat_is_charged_once_whatever_the_order_the_parents_are_read_in(monkeypatch: pytest.MonkeyPatch, chunk: int) -> None:
    """S -> ra and rz (dropped records); ra -> rz; rz -> K -> 15 leaves. rz is read twice, so K and its leaves are read twice: the true repeat is 1 + 15 rows beside the 2
    arrivals, 18 in all, under the allowance of 20 whether ra's subtree is read before S's read of rz or in the same statement."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 2)
    monkeypatch.setattr(access, "_CHUNK", chunk)
    graph = {_g("S"): [_r("ra"), _r("rz")], _r("ra"): [_r("rz")], _r("rz"): [_g("K")], _g("K"): [_r(f"leaf{i}") for i in range(15)]}
    await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]


@pytest.mark.parametrize("chunk", [1, 10_000])
async def test_the_first_read_of_a_record_below_an_earlier_parent_is_free_in_a_paged_chunk(monkeypatch: pytest.MonkeyPatch, chunk: int) -> None:
    """S -> a, b, c0..c7, z (11 children: a page of 10 is cut and the parents are read one at a time); a -> b and d0..d8; b -> z; z -> 70 single-parent leaves, all dropped.
    z is read first below a -> b, then by S's own read of it: the 70 leaves are charged once, 150 rows in all, under the allowance of 180, whatever the chunk (a mark set when
    the chunk began charged the first read of z's leaves as well: 220)."""
    monkeypatch.setattr(access, "WALK_NODE_BOUND", 10)
    monkeypatch.setattr(access, "WALK_WORK_FACTOR", 18)
    monkeypatch.setattr(access, "_CHUNK", chunk)
    graph = {_g("S"): [_r("a"), _r("b"), *[_r(f"c{i}") for i in range(8)], _r("z")], _r("a"): [_r("b"), *[_r(f"d{i}") for i in range(9)]], _r("b"): [_r("z")],
             _r("z"): [_r(f"leaf{i}") for i in range(70)]}
    await access._down_kept(_Tx(graph), "org-1", [_g("S")], "app", [], "app-1", cap=5, keep=_keep_none)  # type: ignore[arg-type]
