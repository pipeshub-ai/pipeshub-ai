"""Arango's knowledge-hub v3 page orders and resumes in Python, so the order must
be the merge comparator's (``kh_merge.SortKey``) exactly: the partition merge
re-uses each page's own sort keys and cursor boundaries. Whether the rows are
the right ones is tested against Neo4j's pages in
``tests/integration/graph_permissions/test_provider_v3_listing_parity.py``."""

import bisect
import random
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.handlers.kh_merge import key_for
from app.services.graph_db.arango.arango_http_provider import (
    ArangoHTTPProvider,
    _kh_v3_key,
    _kh_v3_ordered,
)


def _slim(seed: int, values: list) -> list[list]:
    rng = random.Random(seed)
    return [[f"records/r{rng.randrange(10_000):05d}-{i}", "record", rng.choice(values)] for i in range(300)]


VALUE_SETS = {
    "names": ["alpha", "Beta", "beta", "_x", "é", "zeta", "", None,
              "\uff5afull", "\U0001f600emoji", "\U00020000extb", "\ue000private"],
    "numbers": [0, 1, 5, 10, 10, 250, None],
}


@pytest.mark.parametrize("values", sorted(VALUE_SETS))
@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("seed", range(5))
def test_the_order_is_the_merge_comparators(values, descending, seed) -> None:
    slim = _slim(seed, VALUE_SETS[values])
    by_comparator = sorted(
        slim, key=lambda r: key_for({"id": r[0].split("/", 1)[1], "sortKey": r[2],
                                     "nullRank": 1 if r[2] is None else 0}, descending=descending),
    )
    assert [r[1] for r in _kh_v3_ordered(slim, descending=descending)] == [r[0] for r in by_comparator]


@pytest.mark.parametrize("descending", [False, True])
def test_resuming_by_bisection_is_filtering_by_the_comparator(descending) -> None:
    ordered = _kh_v3_ordered(_slim(7, VALUE_SETS["names"]), descending=descending)
    for row in ordered[::17]:
        boundary = _kh_v3_key(row, descending=descending)
        after = ordered[bisect.bisect_right(ordered, boundary, key=lambda r: _kh_v3_key(r, descending=descending)):]
        before = ordered[:bisect.bisect_left(ordered, boundary, key=lambda r: _kh_v3_key(r, descending=descending))]
        assert after == [r for r in ordered if boundary < _kh_v3_key(r, descending=descending)]
        assert before == [r for r in ordered if _kh_v3_key(r, descending=descending) < boundary]


@pytest.mark.asyncio
async def test_an_app_outside_the_gate_is_an_empty_page_without_a_query() -> None:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock()
    page = await provider.get_knowledge_hub_connector_page_v3(
        "app-2", "org-1", ["u"], ["app-1"], include_scope=True,
    )
    assert page["rows"] == [] and page["total"] == 0 and page["scope"] == {"admitted": False, "nodeId": "app-2"}
    provider.http_client.execute_aql.assert_not_awaited()


def test_no_arango_query_asks_for_the_plan_cache() -> None:
    """Storing some plans in Arango 3.12.4's plan cache crashes the server
    (SIGSEGV in SubqueryEndNode::estimateCost): the listing's slim query with the
    containers filter did, on its first request."""
    import pathlib

    backend = pathlib.Path(__file__).resolve().parents[4]
    source = (backend / "app/services/graph_db/arango/arango_http_provider.py").read_text(encoding="utf-8")
    assert "usePlanCache" not in source


@pytest.mark.asyncio
async def test_a_bounded_flatten_keeps_only_nodes_within_the_depth_whichever_arm_lists_them() -> None:
    """depth=2 from the App: the declared, seed and collection arms start elsewhere,
    so the bound on the region walk is not enough. A node two arms reach (r1) is kept
    once; one only a deep arm reaches (deep, s1, dg2) is dropped."""
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()

    async def walk(starts, step, bind, depth, transaction, within=None) -> list[str]:
        if step == "step_hier":
            if depth == 2:
                # m1: placed under the declared group dg, which the walk from the App does not enter.
                return ["recordGroups/g1", "records/r1", "recordGroups/dg", "records/m1"]
            return ["recordGroups/g1", "recordGroups/dg"]
        return ["recordGroups/g1", "records/r1"] if step == "step_app" else ["records/deep", "records/r1"]

    async def run(name, bind, transaction) -> list:
        return {
            "declared": ["recordGroups/dg"],
            "group_scope": [["recordGroups/dg", False], ["recordGroups/dg2", False]],
            "seeds": ["records/s1"],
        }[name]

    provider._kh_v3_walk = walk
    provider._kh_v3_run = run
    visible = await provider._kh_v3_flatten(
        {"handle": "apps/a1", "opens": True}, {"app_id": "a1", "granted": {}}, ["s1"], None, 2,
    )
    assert visible.nodes == ["recordGroups/g1", "records/r1", "recordGroups/dg"]
    assert visible.member_groups == ["recordGroups/dg"]
    assert visible.collection is True
    # Members are listed only when the hierarchy does not place them, so belonging
    # to a near group never admits a deep record.
    assert visible.unplaced_members_only is True
    # A placed record within the depth is listed if it belongs to any declared group.
    assert visible.placed == ["records/m1"]
    assert visible.placed_groups == ["recordGroups/dg", "recordGroups/dg2"]


async def test_a_stub_no_walk_reaches_is_a_way_in_only_where_the_check_admits_it() -> None:
    """`_kh_v3_open_stubs`: of the unreached stub children of the parents, those the batch check admits as the start of a browse; none
    without parents or without an access (a flatten has none)."""
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider._kh_v3_run = AsyncMock(return_value=["records/s1", "records/s2"])
    provider._kh_v3_admitted = AsyncMock(return_value=frozenset({"s2"}))
    ctx = {"granted": {"d": True}}
    found = await provider._kh_v3_open_stubs(["recordGroups/d"], "A", "org", ctx, {"access": 1}, None)
    assert found == ["records/s2"]
    assert sorted(provider._kh_v3_admitted.await_args.args[0]) == ["s1", "s2"]
    assert provider._kh_v3_run.await_args_list[0].args[1]["kh_after"] == ""
    assert await provider._kh_v3_open_stubs([], "A", "org", ctx, {"access": 1}, None) == []
    assert await provider._kh_v3_open_stubs(["recordGroups/d"], "A", "org", ctx, None, None) == []
    provider._kh_v3_run = AsyncMock(return_value=[])
    provider._kh_v3_admitted = AsyncMock(return_value=frozenset())
    assert await provider._kh_v3_open_stubs(["recordGroups/d"], "A", "org", ctx, {"access": 1}, None) == []


@pytest.mark.parametrize("stubs", [0, 1, 6, 7, 8, 20])
async def test_a_folder_with_many_placeholder_children_is_read_and_asked_about_a_window_at_a_time(stubs, monkeypatch) -> None:
    """`_kh_v3_open_stubs` has no fixed cap: it reads the stub children by key a window (`_KH_UNDECIDED_WINDOW_MAX`) at a time and asks the
    check about each window, so no statement or check call holds more than a window however many placeholder children there are, and the
    admitted ones of every window are returned, in order, none twice."""
    monkeypatch.setattr(ArangoHTTPProvider, "_KH_OPEN_STUBS_WINDOW", 4)
    keys = [f"s{i:03d}" for i in range(stubs)]
    asked: list[list[str]] = []

    async def run(name, bind, *_a, **_k) -> list[str]:
        if name == "open_stubs_decided":  # the traversals, on the window the first statement cut
            return list(bind["kh_page"])
        assert name == "open_stubs" and bind["kh_n"] == 4
        return [f"records/{k}" for k in keys if k > bind["kh_after"]][:bind["kh_n"]]

    async def admitted(ids, **_k) -> frozenset[str]:
        asked.append(list(ids))
        return frozenset(k for k in ids if int(k[1:]) % 2 == 0)

    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider._kh_v3_run, provider._kh_v3_admitted = run, admitted
    found = await provider._kh_v3_open_stubs(["recordGroups/d"], "A", "org", {"granted": {}}, {"access": 1}, None)
    assert found == [f"records/{k}" for k in keys if int(k[1:]) % 2 == 0]
    assert all(len(a) <= 4 for a in asked) and [k for a in asked for k in a] == keys


@pytest.mark.parametrize("window", [4, 50])
async def test_paging_the_stubs_runs_the_traversal_checks_once_per_stub_not_once_per_stub_per_page(window, monkeypatch) -> None:
    """The traversals (hidden groups, the stub's reach) are asked of the stubs of the window the key cut gave, so over S stubs they are asked of S
    in all: linear in S. A statement that ran them on every stub past the cursor before cutting the window asked ~S^2 / (2 x window)."""
    monkeypatch.setattr(ArangoHTTPProvider, "_KH_OPEN_STUBS_WINDOW", window)
    async def cost_of(stubs: int) -> tuple[int, int]:
        keys = [f"s{i:05d}" for i in range(stubs)]
        traversals = statements = 0

        async def run(name, bind, *_a, **_k) -> list[str]:
            nonlocal traversals, statements
            statements += 1
            if name == "open_stubs_decided":
                traversals += len(bind["kh_page"])  # one traversal evaluation per stub handed to it
                return list(bind["kh_page"])
            assert name == "open_stubs"
            return [f"records/{k}" for k in keys if k > bind["kh_after"]][:bind["kh_n"]]

        async def admitted(ids, **_k) -> frozenset[str]:
            return frozenset(ids)

        provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
        provider._kh_v3_run, provider._kh_v3_admitted = run, admitted
        found = await provider._kh_v3_open_stubs(["recordGroups/d"], "A", "org", {"granted": {}}, {"access": 1}, None)
        assert found == [f"records/{k}" for k in keys]
        return traversals, statements

    cost = {stubs: await cost_of(stubs) for stubs in (window * 4, window * 16)}
    (small, small_n), (large, large_n) = cost[window * 4], cost[window * 16]
    assert (small, large) == (window * 4, window * 16), cost  # each stub once
    assert large_n <= 2 * (16 + 1) and large_n <= 4.5 * small_n, cost  # the statements grow with the pages, not with the pages squared


async def test_a_stub_the_check_opens_is_listed_only_where_the_check_admits_a_real_child_below_it() -> None:
    """the stubs `_kh_v3_open_stubs` adds are candidates, not rows: the page keeps one only where the check admits a child of its frontier,
    as for a stub the walk reaches (the over-admit guard). The slim statement flags every stub row for that question (`kh_probe`), whichever way
    it came, and the page drops the stub the check refuses a child of and keeps the one it admits one of."""
    from app.services.graph_db.arango.arango_http_provider import _Visible
    from app.services.graph_db.interface.graph_db_provider import AccessCheck

    statement = ArangoHTTPProvider._kh_v3_slim_aql((), "name", stubs=True, browse=True)
    assert "LET kh_probe = NOT kh_way\n" in statement, "a stub row is asked about its frontier whichever way it became a candidate"
    assert "kh_open_stubs" not in statement.split("LET kh_probe = ", 1)[1].split("\n", 1)[0]

    for admitted, listed in (({"c1"}, ["records/s"]), (set(), [])):
        provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
        provider.logger = MagicMock()
        provider.http_client = MagicMock()
        provider.http_client.execute_aql = AsyncMock(return_value=[["records/s", "record", "s", True]])
        provider._kh_v3_run = AsyncMock(return_value=[])
        provider._kh_v3_open_stubs = AsyncMock(return_value=["records/s"])
        provider._kh_v3_frontiers = AsyncMock(return_value={"records/s": ["c1"]})
        provider.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset(admitted)))
        page = await provider._kh_v3_page_rows(
            _Visible(nodes=[]), "app1", "org1", limit=10, sort_field="name", sort_dir="asc", after=None, direction="next", filters={},
            lists_placeholders=True, exact_arrows=True, row_ctx={"granted": {}, "kh_scope": {}, "kh_seed_scope": {}, "kh_from_app": True, "kh_seeded": []},
            transaction=None, access={"grantee_ids": []}, start_handle="recordGroups/d")
        assert provider.http_client.execute_aql.await_args.kwargs["bind_vars"]["kh_open_stubs"] == ["records/s"]
        assert page["total"] == len(listed) and provider._kh_v3_frontiers.await_args.args[0] == ["records/s"]


async def test_a_page_whose_start_has_no_stub_child_asks_nothing_about_open_stubs() -> None:
    """Cost: `start_has_stubs=False` (the flag the start's own statement returns) leaves `_kh_v3_open_stubs` unasked; a frontier whose nodes
    flag no unreached stub child is read once, and one whose nodes flag some is read again with the stubs the check opens."""
    from app.services.graph_db.arango.arango_http_provider import _Visible

    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(return_value=[["records/a", "record", "a", False]])
    provider._kh_v3_run = AsyncMock(return_value=[])
    provider._kh_v3_open_stubs = AsyncMock(return_value=[])
    await provider._kh_v3_page_rows(
        _Visible(nodes=["records/a"]), "app1", "org1", limit=10, sort_field="name", sort_dir="asc", after=None, direction="next", filters={},
        lists_placeholders=True, exact_arrows=True, row_ctx={"granted": {}, "kh_scope": {}, "kh_seed_scope": {}, "kh_from_app": True, "kh_seeded": []},
        transaction=None, access={"grantee_ids": []}, start_handle="recordGroups/d", start_has_stubs=False)
    assert provider._kh_v3_open_stubs.await_count == 0
    assert provider.http_client.execute_aql.await_args.kwargs["bind_vars"]["kh_open_stubs"] == []

    ctx = {"granted": {}, "kh_scope": {}, "kh_seed_scope": {}}
    provider._kh_v3_run = AsyncMock(return_value=[{"h": "records/a", "kids": ["k"], "stubs": False}, {"h": "records/b", "kids": [], "stubs": False}])
    assert await provider._kh_v3_frontiers(["records/a", "records/b"], "app1", "org1", ctx, None, access={"x": 1}) == {"records/a": ["k"], "records/b": []}
    assert provider._kh_v3_run.await_count == 1 and provider._kh_v3_open_stubs.await_count == 0

    reads = [[{"h": "records/a", "kids": [], "stubs": True}, {"h": "records/b", "kids": ["k"], "stubs": False}], [{"h": "records/a", "kids": ["s1"], "stubs": True}]]
    provider._kh_v3_run = AsyncMock(side_effect=reads)
    provider._kh_v3_open_stubs = AsyncMock(return_value=["records/s"])
    assert await provider._kh_v3_frontiers(["records/a", "records/b"], "app1", "org1", ctx, None, access={"x": 1}) == {"records/a": ["s1"], "records/b": ["k"]}
    assert provider._kh_v3_open_stubs.await_args.args[0] == ["records/a"]
    assert provider._kh_v3_run.await_args_list[1].args[1]["kh_page"] == ["records/a"] and provider._kh_v3_run.await_args_list[1].args[1]["kh_open"] == {"s": True}
