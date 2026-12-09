"""The blocks all of whose callers are unreadable, counted chunk by chunk: equal to the plain definition for any chunking."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.graph_db.common.uncalled_scan import Candidate, find_uncalled

if TYPE_CHECKING:
    from collections.abc import Sequence


class Store:
    def __init__(self, callers: dict[str, list[str]]) -> None:
        self.callers = callers  # block key -> caller record keys (an edge each; a key may repeat)
        self.statements: list[int] = []  # keys carried by each counting statement

    async def read_candidates(self, after: str | None, n: int) -> list[Candidate]:
        keys = sorted(k for k in self.callers if after is None or k > after)[:n]
        return [Candidate(k, {"_key": k}, len(self.callers[k])) for k in keys]

    async def count_callers(self, keys: Sequence[str], chunk: Sequence[str]) -> dict[str, int]:
        self.statements.append(len(chunk))
        wanted = set(chunk)
        return {k: sum(1 for c in self.callers[k] if c in wanted) for k in keys}


def plain(callers: dict[str, list[str]], uncounted: set[str], after: str | None, limit: int) -> list[str]:
    return [k for k in sorted(callers) if (after is None or k > after) and all(c in uncounted for c in callers[k])][:limit]


records = st.integers(0, 30).map(lambda i: f"r{i:02d}")


@settings(max_examples=300, deadline=None)
@given(
    st.dictionaries(st.integers(0, 25).map(lambda i: f"b{i:02d}"), st.lists(records, max_size=5), max_size=20),
    st.lists(records, max_size=30),
    st.one_of(st.none(), st.integers(0, 25).map(lambda i: f"b{i:02d}")),
    st.integers(1, 6),
    st.integers(1, 7),
)
async def test_counting_in_chunks_equals_the_plain_definition(callers, uncounted, after, limit, chunk) -> None:
    store = Store(callers)
    got = await find_uncalled(store.read_candidates, store.count_callers, uncounted, limit=limit, after=after, chunk=chunk)
    assert [d["_key"] for d in got] == plain(callers, set(uncounted), after, limit)
    assert all(size <= chunk for size in store.statements)


async def test_a_block_called_from_two_chunks_is_uncalled_only_when_both_callers_are_in_the_list() -> None:
    """The case intersecting each chunk's answer gets wrong: callers a (chunk 1) and b (chunk 2), both unreadable."""
    store = Store({"blk": ["a", "b"]})
    assert [d["_key"] for d in await find_uncalled(store.read_candidates, store.count_callers, ["a", "b"], limit=5, after=None, chunk=1)] == ["blk"]
    assert await find_uncalled(store.read_candidates, store.count_callers, ["a", "zzz"], limit=5, after=None, chunk=1) == []


async def test_two_million_keys_are_carried_in_bounded_statements() -> None:
    store = Store({"blk": ["secret-0"], "other": ["reader"]})
    keys = [f"secret-{i}" for i in range(2_000_000)]
    got = await find_uncalled(store.read_candidates, store.count_callers, keys, limit=5, after=None, chunk=50_000)
    assert [d["_key"] for d in got] == ["blk"]
    assert max(store.statements) <= 50_000 and len(store.statements) >= 1


@pytest.mark.parametrize(("limit", "chunk"), [(0, 1), (1, 0)])
async def test_bounds_must_be_positive(limit: int, chunk: int) -> None:
    store = Store({})
    with pytest.raises(ValueError, match="positive"):
        await find_uncalled(store.read_candidates, store.count_callers, [], limit=limit, after=None, chunk=chunk)
