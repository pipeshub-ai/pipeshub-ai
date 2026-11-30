"""QA-N1a-26 / QA-N1a-39: the set of Cypher texts PipesHub can send is closed and small.

Neo4j keeps parser cache entries per distinct statement text for the life of the process and has no bound for them, so a value
written into a statement's text (an offset, an id, a literal, an unclamped depth) is a leak. Checks:
1. static (tests/support/query_vocabulary.py): EVERY interpolation in every query-looking f-string of the graph store modules is a
   constant, a clamped path length, or listed in query_vocabulary.json (a reviewed fragment, label or parameter reference). A value
   inside quotes, after SKIP/LIMIT/OFFSET, or in a path length that is not clamped is a violation whatever its name.
2. dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same texts; the depth-taking
   statements send one text for every depth above the ceiling.
3. the clamp helper itself.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.common.query_shape import MAX_HOPS, clamp_hops
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import query_vocabulary


def test_no_value_is_interpolated_into_cypher_text() -> None:
    found = query_vocabulary.violations()
    assert not found, (
        "A value is written into Cypher text, which adds a parser cache entry per distinct value. Pass it as a parameter; a path "
        "length goes through clamp_hops; a fragment or identifier from a closed set is listed with `python -m "
        "tests.support.query_vocabulary --regenerate` after review:\n" + "\n".join(found)
    )


def test_the_listing_has_no_stale_entries() -> None:
    """A listed expression that no longer exists in the source must go: the list is a review record, not a pile."""
    present = {(n, fn, e) for n in query_vocabulary.FILES for _l, fn, e, _b, _a, _f in query_vocabulary.interpolations(query_vocabulary.ROOT / n)}
    stale = [(n, fn, e) for n, fns in query_vocabulary.listing().items() for fn, exprs in fns.items() for e in exprs if (n, fn, e) not in present]
    assert not stale, stale[:10]


@pytest.mark.xfail(strict=True, reason="open for the graph-hot-queries work, which rewrites get_records_by_status")
def test_get_records_by_status_pages_with_parameters() -> None:
    open_sites = [
        (line, fn)
        for line, fn, _e, before, _a, _f in query_vocabulary.interpolations(query_vocabulary.ROOT / "neo4j/neo4j_provider.py")
        if fn in query_vocabulary.OPEN_FOR_NQ and query_vocabulary.PAGING.search(before)
    ]
    assert not open_sites, open_sites


def test_clamp_hops_has_a_closed_range() -> None:
    assert {clamp_hops(n) for n in range(-5, 5000)} == set(range(0, MAX_HOPS + 1))
    assert {clamp_hops(n, floor=1) for n in range(-5, 5000)} == set(range(1, MAX_HOPS + 1))
    assert clamp_hops(7, ceiling=3) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_records_by_record_group", "get_records_by_parent_record"])
async def test_depth_statements_have_a_bounded_number_of_texts(method: str) -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    texts: set[str] = set()
    errors: set[str] = set()

    async def run(query, *args, **kwargs):  # noqa: ANN001
        texts.add(query)
        return []

    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=run)
    for depth in [-1, 100, 101, 1000, 10**6, 10**9]:
        ids = dict(connector_id="c", org_id="o", depth=depth)
        first = "record_group_id" if method == "get_records_by_record_group" else "parent_record_id"
        try:
            await getattr(provider, method)(**{first: "x"}, **ids)
        except Exception as exc:  # noqa: BLE001 - only the texts sent matter here
            errors.add(repr(exc)[:200])
    assert len(texts) == 1, f"{errors} {len(texts)} texts for 6 depths that all mean the ceiling: the depth reaches the text unclamped"


def _client(texts: set[str]) -> MagicMock:
    async def run(query, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        texts.add(query)
        return []

    client = MagicMock()
    client.execute_query = AsyncMock(side_effect=run)
    return client


CALLS = {
    "get_nodes_by_field_in": lambda p, v: p.get_nodes_by_field_in("records", "externalRecordId", [f"ext-{v}-{i}" for i in range(v + 1)]),
    "get_users_by_emails": lambda p, v: p.get_users_by_emails([f"user{v}-{i}@example.com" for i in range(v + 1)], org_id=f"org-{v}"),
    "get_records_by_record_ids": lambda p, v: p.get_records_by_record_ids([f"id-{v}-{i}" for i in range(v + 1)], f"org-{v}"),
    "filter_linked_record_ids": lambda p, v: p.filter_linked_record_ids([f"id-{v}-{i}" for i in range(v + 1)]),
    "get_nodes_by_filters": lambda p, v: p.get_nodes_by_filters("records", {"orgId": f"org-{v}", "connectorId": f"c-{v}"}),
    "find_uncalled_blocks": lambda p, v: p.find_uncalled_blocks(
        f"org-{v}", f"c-{v}", [f"r-{v}-{i}" for i in range(v + 1)], ["function"], ["CALLS"], 10 + v,
        uncounted_caller_records=[f"u-{v}-{i}" for i in range(3 * v + 1)], after_key=f"k{v}"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CALLS))
async def test_the_statement_text_does_not_depend_on_the_values_it_is_asked_about(name: str) -> None:
    """QA-N1a-26, dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same statement texts.
    A value written into the text (an id, a list, a limit) makes a new text, and a new parser-cache entry, per value."""
    sets: list[set[str]] = []
    for value in (1, 7, 40):
        texts: set[str] = set()
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.client = _client(texts)
        try:
            await CALLS[name](provider, value)
        except Exception:  # noqa: BLE001, S110 - only the texts sent matter here
            pass
        sets.append(texts)
    assert sets[0], f"{name} sent no statement: the call is not reaching the client seam"
    assert sets[0] == sets[1] == sets[2], f"{name}: the text changes with the values"
