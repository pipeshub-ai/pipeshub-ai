"""The set of Cypher texts PipesHub can send is closed and small.

Neo4j keeps parser cache entries per distinct statement text for the life of the process and has no bound for them, so a value
written into a statement's text (an offset, an id, a literal, an unclamped depth) is a leak. Checks:
1. static (tests/support/query_vocabulary.py): a value inside quotes, after SKIP/LIMIT/OFFSET, in a path length that is not clamped,
   or an expression that names a value, fails the build. A fragment from a closed set (a label, an index hint, text a ``_cypher_*``
   helper builds) that is not listed yet is reported as a warning: the listing is a review record, and requiring it fails every
   pull request that adds a label, depending on which lands first.
2. dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same texts; the depth-taking
   statements send one text for every depth above the ceiling.
3. the clamp helper itself.
"""

from __future__ import annotations

import contextlib
import warnings
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.common.query_shape import MAX_HOPS, clamp_hops
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import query_vocabulary

if TYPE_CHECKING:
    from pathlib import Path


def test_no_value_is_interpolated_into_cypher_text() -> None:
    found = query_vocabulary.violations()
    assert not found, (
        "A value is written into Cypher text, which adds a parser cache entry per distinct value. Pass it as a parameter; a path "
        "length goes through clamp_hops; a fragment or identifier from a closed set is listed with `python -m "
        "tests.support.query_vocabulary --regenerate` after review:\n" + "\n".join(found)
    )


def test_fragments_not_yet_in_the_listing_are_reported_not_failed() -> None:
    unreviewed = query_vocabulary.unreviewed()
    if unreviewed:
        warnings.warn("Cypher fragments not in tests/support/query_vocabulary.json (review, then --regenerate):\n" + "\n".join(unreviewed), stacklevel=1)


@pytest.mark.parametrize(
    ("expr", "before", "kind"),
    [
        ("user_id", "WHERE n.id = ", "hard"),  # a value that is not quoted and not paged is still a value
        ("email", "AND u.email = ", "hard"),
        ("page_size", "MATCH (n) RETURN n, ", "hard"),
        ("limit", "LIMIT ", "hard"),
        ("label", "MATCH (n:", "soft"),
        ("filters.user_id", "MATCH (n) WHERE n.id = ", "hard"),  # the attribute names a value
        ("self.label", "MATCH (n:", "soft"),
        ("' AND r.orgId = $org_id' if org_filtered else ''", "MATCH (r) WHERE r.x = 1", "soft"),  # one of two texts
        ("' AND r.id = ' + user_id", "MATCH (r) WHERE r.x = 1", "hard"),
        ("hint", "MATCH (n) USING INDEX ", "soft"),
        ("_cypher_waiting_state('n', status)", "SET ", "soft"),
        ("NEO4J_LABEL", "MATCH (n:", None),  # a constant
        ("name", "WHERE n.k = '", "hard"),  # quoted, whatever it is called
    ],
)
def test_the_classes_of_interpolation(expr: str, before: str, kind: str | None) -> None:
    src = f'def f(label, hint, status, user_id, email, page_size, limit, name):\n    return f"{before}{{{expr}}}"\n'
    import ast
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "q.py"
        path.write_text(src)
        names = (query_vocabulary.FILES, query_vocabulary.ROOT)
        try:
            query_vocabulary.FILES, query_vocabulary.ROOT = ["q.py"], Path(d)
            hard, soft = query_vocabulary.violations(), query_vocabulary.unreviewed()
        finally:
            query_vocabulary.FILES, query_vocabulary.ROOT = names
    assert ast.parse(src)
    assert (bool(hard), bool(soft)) == {"hard": (True, False), "soft": (False, True), None: (False, False)}[kind]


def test_the_listing_has_no_stale_entries() -> None:
    """A listed expression that no longer exists in the source is reported: the list is a review record, not a pile (a warning:
    another pull request may remove the code a listed entry was for)."""
    present = {(n, fn, e) for n in query_vocabulary.FILES for _l, fn, e, _b, _a, _f in query_vocabulary.interpolations(query_vocabulary.ROOT / n)}
    stale = [(n, fn, e) for n, fns in query_vocabulary.listing().items() for fn, exprs in fns.items() for e in exprs if (n, fn, e) not in present]
    if stale:
        warnings.warn(f"stale entries in tests/support/query_vocabulary.json: {stale[:10]}", stacklevel=1)


@pytest.mark.xfail(strict=True, reason="open: get_records_by_status is being rewritten elsewhere")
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

    async def run(query: str, *args: Any, **kwargs: Any) -> list:  # noqa: ANN401
        texts.add(query)
        return []

    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=run)
    for depth in [-1, 100, 101, 1000, 10**6, 10**9]:
        ids = {"connector_id": "c", "org_id": "o", "depth": depth}
        first = "record_group_id" if method == "get_records_by_record_group" else "parent_record_id"
        try:
            await getattr(provider, method)(**{first: "x"}, **ids)
        except Exception as exc:
            errors.add(repr(exc)[:200])
    assert len(texts) == 1, f"{errors} {len(texts)} texts for 6 depths that all mean the ceiling: the depth reaches the text unclamped"


def _client(texts: set[str]) -> MagicMock:
    async def run(query: str, *args: Any, **kwargs: Any) -> list:  # noqa: ANN401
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
    """Dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same statement texts.
    A value written into the text (an id, a list, a limit) makes a new text, and a new parser-cache entry, per value."""
    sets: list[set[str]] = []
    for value in (1, 7, 40):
        texts: set[str] = set()
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.client = _client(texts)
        with contextlib.suppress(Exception):
            await CALLS[name](provider, value)
        sets.append(texts)
    assert sets[0], f"{name} sent no statement: the call is not reaching the client seam"
    assert sets[0] == sets[1] == sets[2], f"{name}: the text changes with the values"


@pytest.mark.parametrize(
    ("body", "clamped"),
    [
        ("depth = clamp_hops(depth)", True),
        ("depth = clamp_hops(depth)\n    depth += extra", False),  # a later write can make the bound anything
        ("depth: int = clamp_hops(depth)", True),
        ("depth = clamp_hops(depth)\n    depth: int = depth + extra", False),
        ("depth = 3", True),
    ],
)
def test_every_write_to_a_path_bound_must_be_bounded(body: str, clamped: bool, tmp_path: Path) -> None:
    src = f'def f(depth, extra):\n    {body}\n    return f"MATCH (a)-[*1..{{depth}}]->(b) RETURN b"\n'
    (tmp_path / "q.py").write_text(src)
    names = (query_vocabulary.FILES, query_vocabulary.ROOT)
    try:
        query_vocabulary.FILES, query_vocabulary.ROOT = ["q.py"], tmp_path
        found = query_vocabulary.violations()
    finally:
        query_vocabulary.FILES, query_vocabulary.ROOT = names
    assert (not found) is clamped, found
