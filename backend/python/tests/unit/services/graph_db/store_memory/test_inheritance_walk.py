"""the level-by-level walk (``common/inheritance_walk.py``) against a plain breadth-first oracle, under writers."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.graph_db.common.inheritance_walk import (
    Node,
    Read,
    StatementTooLarge,
    WalkBounds,
    walk_inheritance,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


class Graph:
    """parents[child] = {parent, ...}; matched = nodes that are results."""

    def __init__(self, edges: set[tuple[str, str]], matched: set[str]) -> None:
        self.edges, self.matched = set(edges), set(matched)
        self.statements: list[tuple[str, int]] = []  # ("nodes"|"children", rows returned)
        self.expanded = 0
        self.before_children = lambda: None

    def children_of(self, parents: Sequence[str]) -> list[str]:
        return sorted(c for c, p in self.edges for q in parents if p == q)  # a child under two parents comes twice

    def degree(self, node: str) -> int:
        return sum(1 for _c, q in self.edges if q == node)

    def read_of(self, nodes: list[str]) -> Read:
        """A leaf is its result alone (if it is one); a node with children is carried with its id and degree."""
        read = Read(count=len(nodes), last=nodes[-1] if nodes else "")
        for n in nodes:
            if self.degree(n):
                read.inner.append(Node(n, n in self.matched, self.degree(n), (n,)))
            elif n in self.matched:
                read.leaves.append((n,))
        return read

    async def read_nodes(self, ids: Sequence[str]) -> Read:
        self.statements.append(("nodes", len(ids)))
        return self.read_of(list(ids))

    async def read_children(self, ids: Sequence[str], after: str, page: int | None) -> Read:
        self.before_children()
        rows = [c for c in self.children_of(ids) if c > after]
        out = rows if page is None else rows[:page]
        self.expanded += len(self.children_of(ids))  # what the store walks to answer: every child of the parents, each read
        self.statements.append(("children", len(out)))
        return self.read_of(out)


def oracle(edges: set[tuple[str, str]], seeds: list[str], matched: set[str], depth: int) -> set[str]:
    seen, level = set(seeds), list(seeds)
    for _ in range(depth):
        level = [c for c, p in edges if p in level and c not in seen]
        seen.update(level)
    return seen & matched


names = st.integers(0, 40).map(lambda i: f"n{i:02d}")


@settings(max_examples=200, deadline=None)
@given(
    st.sets(st.tuples(names, names).filter(lambda e: e[0] != e[1]), max_size=60),
    st.sets(names, max_size=15),
    st.sets(names, min_size=1, max_size=5),
    st.integers(0, 8),
    st.integers(1, 5),
    st.integers(1, 6),
)
async def test_the_walk_equals_a_breadth_first_oracle_for_any_bounds(edges, matched, seeds, depth, chunk, page) -> None:
    g = Graph(edges, matched)
    got = await walk_inheritance(sorted(seeds), g.read_nodes, g.read_children, depth=depth, bounds=WalkBounds(chunk, page))
    inner = [p[0] for p in got if g.degree(p[0])]
    assert len(inner) == len(set(inner)), "a node with children comes once"
    assert {p[0] for p in got} == oracle(edges, sorted(seeds), matched, depth)


async def test_cycles_and_diamonds_end_and_visit_each_node_once() -> None:
    edges = {("b", "a"), ("c", "a"), ("d", "b"), ("d", "c"), ("a", "d")}  # a diamond closed into a cycle
    g = Graph(edges, {"a", "b", "c", "d"})
    got = await walk_inheritance(["a"], g.read_nodes, g.read_children, depth=50)
    assert sorted(p[0] for p in got) == ["a", "b", "c", "d"]


async def test_every_statement_is_bounded_by_the_declared_bounds() -> None:
    edges = {(f"c{i:04d}", "root") for i in range(1000)} | {(f"s{i:03d}", f"c{i:04d}") for i in range(300)}
    g = Graph(edges, {n for e in edges for n in e})
    bounds = WalkBounds(frontier_chunk=7, child_page=50)
    got = await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=50, bounds=bounds)
    assert len(got) == 1301
    assert max(rows for kind, rows in g.statements if kind == "children") <= 50
    assert len([s for s in g.statements if s[0] == "children"]) >= 1000 // 50  # a flat 1000-child parent was read in pages


async def test_every_child_is_read_once_unless_its_parent_has_more_than_a_page() -> None:
    edges = {(f"c{i:03d}", f"p{j}") for j in range(20) for i in range(j * 10, j * 10 + 10)}  # 20 parents of 10 children
    edges |= {(f"h{i:04d}", "hub") for i in range(130)} | {("p0", "root"), ("hub", "root")} | {(f"p{j}", "root") for j in range(20)}
    g = Graph(edges, {n for e in edges for n in e})
    await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=2, bounds=WalkBounds(frontier_chunk=7, child_page=60))
    reads = [s for s in g.statements if s[0] == "children"]
    # the 20 small parents are packed 6 to a statement (60 children) and read once; the hub (130 > 60) in three pages
    assert sum(rows for _, rows in reads) == 200 + 130 + 21  # every child once (+ the root's 21 children)
    assert g.expanded <= 200 + 21 + 3 * 130


async def test_a_paged_parent_is_read_in_pages_of_its_own_size_and_packed_parents_keep_the_child_page() -> None:
    edges = {(f"h{i:04d}", "hub") for i in range(130)} | {(f"c{i:03d}", f"p{j}") for j in range(3) for i in range(j * 20, j * 20 + 20)}
    edges |= {("hub", "root")} | {(f"p{j}", "root") for j in range(3)}
    g = Graph(edges, {n for e in edges for n in e})
    got = await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=2,
                                 bounds=WalkBounds(frontier_chunk=7, child_page=60, paged_page=25))
    assert len(got) == 1 + 4 + 130 + 60
    reads = [rows for kind, rows in g.statements if kind == "children"]
    assert reads.count(25) == 5 and 5 in reads  # the hub (130 > 60) in pages of 25: 5 full and one of 5
    assert 60 in reads  # the three parents of 20 still packed up to the child page, in one statement


async def test_without_its_own_page_a_paged_parent_is_read_in_child_pages() -> None:
    edges = {(f"h{i:04d}", "hub") for i in range(130)} | {("hub", "root")}
    g = Graph(edges, {n for e in edges for n in e})
    await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=2, bounds=WalkBounds(frontier_chunk=7, child_page=60))
    assert [rows for kind, rows in g.statements if kind == "children"][1:] == [60, 60, 10]


async def test_a_parent_with_no_children_is_not_read() -> None:
    g = Graph({("a", "root")}, {"root", "a"})
    await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=5)
    assert len([s for s in g.statements if s[0] == "children"]) == 1  # root's children; the leaf below has none to read


async def test_the_depth_limit_is_the_old_variable_length_bound() -> None:
    edges = {(f"n{i + 1}", f"n{i}") for i in range(10)}
    g = Graph(edges, {f"n{i}" for i in range(11)})
    got = await walk_inheritance(["n0"], g.read_nodes, g.read_children, depth=4)
    assert {p[0] for p in got} == {f"n{i}" for i in range(5)}


@pytest.mark.parametrize("bounds", [WalkBounds(0, 1), WalkBounds(1, 0), WalkBounds(1, 1, 0)])
async def test_bounds_must_be_positive(bounds: WalkBounds) -> None:
    g = Graph(set(), set())
    with pytest.raises(ValueError, match="positive"):
        await walk_inheritance(["a"], g.read_nodes, g.read_children, depth=1, bounds=bounds)


# a mover and a re-granter act between the statements of one walk (read-committed: each statement sees the latest commit).
# The guarantee is today's: a record whose way down from a seed is untouched by the writers is returned, and nothing is returned
# that was never below a seed. A record that is moved while the walk is between its old and its new parent may be missed, as it
# may be by the single read-committed statement the walk replaced; ``check_access`` decides every hit, so no over-admit follows.
def ancestors(edges: set[tuple[str, str]], node: str) -> set[str]:
    out, stack = set(), [node]
    while stack:
        cur = stack.pop()
        for c, p in edges:
            if c == cur and p not in out:
                out.add(p)
                stack.append(p)
    return out


async def test_records_the_writers_never_touch_are_returned_and_nothing_is_invented() -> None:
    rnd = random.Random(11)
    for trial in range(60):
        nodes = [f"n{i:02d}" for i in range(30)]
        before = {(nodes[i], nodes[rnd.randrange(0, i)]) for i in range(1, 30)}  # a tree rooted at n00
        g = Graph(set(before), set(nodes))
        movers = rnd.sample(nodes[1:], 4)
        moves = iter([(m, rnd.choice([n for n in nodes if n != m])) for m in movers for _ in range(3)])

        def churn(g: Graph = g, moves=moves) -> None:
            nxt = next(moves, None)
            if nxt:
                g.edges = {e for e in g.edges if e[0] != nxt[0]} | {nxt}

        g.before_children = churn
        got = {p[0] for p in await walk_inheritance(["n00"], g.read_nodes, g.read_children, depth=50, bounds=WalkBounds(2, 3))}
        after = set(g.edges)
        untouched = {
            n for n in nodes
            if n not in movers and not ({*movers} & (ancestors(before, n) | ancestors(after, n)))
            and "n00" in (ancestors(before, n) | {n}) and "n00" in (ancestors(after, n) | {n})
        }
        assert untouched <= got, f"trial {trial}: lost {sorted(untouched - got)}"
        assert got <= oracle(before, ["n00"], set(nodes), 50) | oracle(after, ["n00"], set(nodes), 50) | {"n00"}, "nothing invented"


class Refusing(Graph):
    """A store that refuses a statement returning more than ``cap`` children, as its per-transaction cap does."""

    def __init__(self, edges: set[tuple[str, str]], matched: set[str], cap: int) -> None:
        super().__init__(edges, matched)
        self.cap, self.refused = cap, 0

    async def read_children(self, ids: Sequence[str], after: str, page: int | None) -> Read:
        wanted = len([c for c in self.children_of(ids) if c > after])
        if min(wanted, page if page is not None else wanted) > self.cap:
            self.refused += 1
            raise StatementTooLarge
        return await super().read_children(ids, after, page)


async def test_a_statement_the_store_refuses_is_read_in_smaller_ones_with_the_same_answer() -> None:
    edges = {(f"c{i:04d}", "root") for i in range(300)} | {(f"x{i:04d}", f"c{i:04d}") for i in range(0, 300, 7)}
    matched = {n for e in edges for n in e}
    sure = Graph(edges, matched)
    want = await walk_inheritance(["root"], sure.read_nodes, sure.read_children, depth=5, bounds=WalkBounds(10, 1000))
    g = Refusing(edges, matched, cap=40)  # the page it is told (1000) is far above what it takes
    got = await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=5, bounds=WalkBounds(10, 1000))
    assert g.refused > 0
    assert {p[0] for p in got} == {p[0] for p in want}


async def test_a_single_child_the_store_refuses_is_an_error_not_a_loop() -> None:
    g = Refusing({("a", "root"), ("b", "root")}, {"a", "b"}, cap=0)
    with pytest.raises(StatementTooLarge):
        await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=2)


class StuckCursor(Graph):
    """A store whose page cursor is inclusive (``>=``): every page after the first begins where the last one ended."""

    async def read_children(self, ids: Sequence[str], after: str, page: int | None) -> Read:
        rows = [c for c in self.children_of(ids) if c >= after]
        out = rows if page is None else rows[:page]
        return self.read_of(out)


async def test_a_page_cursor_that_does_not_advance_fails_instead_of_looping() -> None:
    g = StuckCursor({(f"c{i}", "root") for i in range(5)}, {f"c{i}" for i in range(5)} | {"root"})
    with pytest.raises(RuntimeError, match="did not advance"):
        await walk_inheritance(["root"], g.read_nodes, g.read_children, depth=2, bounds=WalkBounds(frontier_chunk=1, child_page=1))


async def test_every_packed_statement_holds_at_most_a_page_of_children() -> None:
    """The declared bound is enforced by the packing, not left to the store's refusal."""
    edges = {(f"c{i:03d}", f"p{j}") for j in range(30) for i in range(j * 4, j * 4 + 4)} | {(f"p{j}", "root") for j in range(30)}
    g = Graph(edges, {n for e in edges for n in e})
    sizes: list[int] = []
    inner = g.read_children

    async def watching(ids: Sequence[str], after: str, page: int | None) -> Read:
        if page is None:
            sizes.append(sum(g.degree(i) for i in ids))
        return await inner(ids, after, page)

    await walk_inheritance(["root"], g.read_nodes, watching, depth=3, bounds=WalkBounds(frontier_chunk=50, child_page=10))
    assert sizes and max(sizes) <= 10
    assert len(sizes) > 1  # packed into several statements
