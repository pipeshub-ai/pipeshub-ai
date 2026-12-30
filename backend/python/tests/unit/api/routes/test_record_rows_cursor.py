"""Record rows' keyset cursor: every row once in the asked order, later pages without totals, a malformed or
foreign cursor refused, a forged one only moving the start among the caller's own rows, and a record revoked between
pages gone from the next one. Nothing is cached: each page is recomputed for whoever presents the cursor."""

from __future__ import annotations

import functools
import random

import pytest

from app.modules.record_rows.engine import RowsInvalid, RowsRequest, encode_cursor
from app.modules.record_rows.ext import NO_ROWS_EXT
from tests.permissions.gen.proptest import random_world
from tests.support.record_rows_checks import all_pages, ask, oracle_docs
from tests.support.record_rows_world import RowsGraph

WORLD = random_world(random.Random(0))
USER = "u2"


def _key(d: dict, column: str) -> object:
    field = {"updatedAt": "sourceLastModifiedTimestamp"}.get(column, column)
    return d.get(field)


def _ordered(docs: list[dict], column: str, *, desc: bool) -> list[str]:
    def cmp(a: dict, b: dict) -> int:
        va, vb = _key(a, column), _key(b, column)
        if (va is None) != (vb is None):
            return 1 if va is None else -1
        if va != vb:
            return (-1 if va < vb else 1) * (-1 if desc else 1)
        return (a["_key"] > b["_key"]) - (a["_key"] < b["_key"])
    return [d["_key"] for d in sorted(docs, key=functools.cmp_to_key(cmp))]


@pytest.mark.parametrize(("column", "order"), [("updatedAt", "desc"), ("recordName", "asc"), ("sizeInBytes", "desc"), ("mimeType", "asc")])
async def test_full_paging_returns_every_row_once_in_order(column: str, order: str) -> None:
    graph = RowsGraph(WORLD)
    body = {"sort": {"column": column, "order": order}, "limit": 2, "groupBy": ["connector"]}
    pages = await all_pages(graph, USER, body)
    got = [r["recordId"] for p in pages for r in p["rows"]]
    want = _ordered(list(oracle_docs(graph, USER, body).values()), column, desc=order == "desc")
    assert len(want) > 2 and got == want
    assert "total" in pages[0] and all("total" not in p and "groups" not in p and "groupsTruncated" not in p for p in pages[1:])
    assert pages[-1]["nextCursor"] is None


async def test_a_malformed_or_foreign_cursor_is_refused() -> None:
    graph = RowsGraph(WORLD)
    first = await ask(graph, USER, {"limit": 1})
    for cursor in ("x", "e30", first["nextCursor"] + "!!", 7):
        with pytest.raises(RowsInvalid):
            RowsRequest.parse({"limit": 1, "cursor": cursor}, NO_ROWS_EXT)
    with pytest.raises(RowsInvalid):  # issued for another sort
        RowsRequest.parse({"limit": 1, "cursor": first["nextCursor"], "sort": {"column": "recordName", "order": "asc"}}, NO_ROWS_EXT)


async def test_a_forged_cursor_only_moves_the_start_among_the_callers_own_rows() -> None:
    graph = RowsGraph(WORLD)
    full = [r["recordId"] for p in await all_pages(graph, USER, {"limit": 200, "sort": {"column": "recordName", "order": "asc"}})
            for r in p["rows"]]
    hidden = sorted(set(graph.records) - set(full))
    assert hidden, "the world must hold records the caller cannot read"
    # a cursor naming a record the caller cannot read, by name and id: the page starts after that place, among readable rows
    target = hidden[0]
    forged = encode_cursor("recordName", graph.records[target]["recordName"], target, desc=False)
    page = await ask(graph, USER, {"limit": 200, "sort": {"column": "recordName", "order": "asc"}, "cursor": forged})
    got = [r["recordId"] for r in page["rows"]]
    assert set(got) <= set(full)
    assert got == [r for r in full if (graph.records[r]["recordName"], r) > (graph.records[target]["recordName"], target)]
    assert "total" not in page and "groups" not in page


async def test_a_record_revoked_between_pages_is_not_on_the_next_page() -> None:
    graph = RowsGraph(WORLD)
    body = {"limit": 2, "sort": {"column": "recordName", "order": "asc"}}
    full = [r["recordId"] for p in await all_pages(graph, USER, body) for r in p["rows"]]
    first = await ask(graph, USER, body)
    later = full[2:]
    assert later, "needs a second page"
    graph.revoked.add(later[0])
    rest = []
    cursor = first["nextCursor"]
    while cursor:
        page = await ask(graph, USER, {**body, "cursor": cursor})
        rest += [r["recordId"] for r in page["rows"]]
        cursor = page["nextCursor"]
    assert rest == [r for r in later if r != later[0]]
