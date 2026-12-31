"""A global name search reads the matching nodes, not the whole connector.

The listing used to build every visible node of the connector (a walk of the
whole tree, 512k nodes on one benchmark connector, 8 s and 250 MB of
transaction memory per page) and apply the name last. These pin the shape that
replaced it on both stores: the names are matched first, and only the matches
are checked for visibility. That the rows are the same is proven on real
stores in tests/integration/graph_permissions/test_kh_name_search_first.py.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

APP = "app1"
ORG = "org1"


def _neo4j(candidates: list[str]) -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()

    async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None,
                      **_kwargs: object) -> list[dict]:
        if "AS kh_name_matches" in query:
            return [{"ids": candidates[: parameters["kh_cap"]]}]
        return [{"rows": [], "total": 0, "nRecord": 0, "nFolder": 0, "nGroup": 0}]

    provider.client.execute_query = AsyncMock(side_effect=execute)
    provider._kh_listing_state_ready = AsyncMock(return_value=True)
    provider._kh_scope_mode = AsyncMock(return_value="off")
    return provider


async def _statements(provider: Neo4jProvider, filters: dict | None, **overrides) -> list[tuple[str, dict]]:
    kwargs = {"flatten": True, "filters": filters, "name_parents": False}
    kwargs.update(overrides)
    await provider.get_knowledge_hub_connector_page_v3(APP, ORG, ["uk1"], [APP], ["g1"], **kwargs)
    return [(c.args[0], c.kwargs.get("parameters") or {}) for c in provider.client.execute_query.await_args_list]


def _listing(statements: list[tuple[str, dict]]) -> tuple[str, dict]:
    return next((q, p) for q, p in statements if "$kh_limit" in q or "kh_limit" in str(p.get("kh_lists", "")))


@pytest.mark.asyncio
async def test_neo4j_the_full_listing_finds_its_seeds_from_the_grants_not_from_every_node() -> None:
    """The seeds are among the viewer's grants: read from the connector, each of its nodes was read and compared."""
    query, params = _listing(await _statements(_neo4j([]), None))
    seeds = query[query.index("AS belowDeclared"):query.index("AS seeds")]
    assert params["kh_lists"]["grantedIds"] == ["g1"]
    assert "UNWIND $kh_lists.grantedIds AS kh_gid" in seeds and "MATCH (sd:Record|RecordGroup {id: kh_gid})" in seeds
    assert "MATCH (sd:Record|RecordGroup)" not in seeds and "sd.connectorId = app.id" in seeds


@pytest.mark.asyncio
async def test_neo4j_a_flat_page_reads_the_reach_of_its_rows_a_level_at_a_time() -> None:
    provider = _neo4j([])
    provider.client.execute_query.side_effect = None
    provider.client.execute_query.return_value = [{"rows": [{"id": "r1"}], "total": 1, "nRecord": 1, "nFolder": 0, "nGroup": 0, "ids": [], "found": []}]
    arrows = next(q for q, _ in await _statements(provider, None) if "AS kh_row_from_app" in q and "AS has" in q)
    assert "coalesce(app IN reduce(kh_wo = {f: [node], s: []}" in arrows and "(kh_ot) WHERE kh_ot = app" not in arrows


@pytest.mark.asyncio
async def test_neo4j_a_name_search_matches_names_before_it_lists() -> None:
    provider = _neo4j(["r1", "r2"])
    statements = await _statements(provider, {"search_query": "Shipping"})

    match, params = statements[0]
    assert "AS kh_name_matches" in match
    assert "CONTAINS $kh_lists.kh_search" in match and params["kh_lists"]["kh_search"] == "shipping"
    assert "$org_id" in match and params["org_id"] == ORG

    listing, listing_params = _listing(statements)
    # The matches are the listing's only nodes: no walk down the whole connector.
    assert "AS regionA" not in listing
    assert "collect(DISTINCT na)" not in listing
    assert "UNWIND $kh_lists.kh_candidates" in listing
    assert listing_params["kh_lists"]["kh_candidates"] == ["r1", "r2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("short", "long"), [
    ("ship", "shipping manifest 2024"),
    ("a.md", "shipping manifest 2024.markdown"),
], ids=["words", "file-name"])
async def test_neo4j_a_search_of_another_length_plans_nothing_again(short: str, long: str) -> None:
    """The store keeps a plan per size class of a top-level string, so the text searched for is never sent as one."""
    provider = _neo4j(["r1"])
    first = await _statements(provider, {"search_query": short})
    assert any("EXPLAIN " in q for q, _ in first)
    both = await _statements(provider, {"search_query": long})
    again = both[len(first):]
    assert again and not any("EXPLAIN " in q for q, _ in again)
    assert {q for q, _ in again} <= {q for q, _ in first}
    for _, params in both:
        assert not {"kh_search", "kh_stem", "kh_ext"} & params.keys()
    listing, params = _listing(again)
    assert "CONTAINS $kh_lists.kh_search" in listing
    assert params["kh_lists"]["kh_search"] == long.replace(".", " ")


@pytest.mark.asyncio
async def test_neo4j_each_match_is_placed_by_walking_up_to_the_app() -> None:
    listing, _ = _listing(await _statements(_neo4j(["r1"]), {"search_query": "x"}))
    # The walk from a match ends at the App, which the pattern leaves unbound:
    # bound, the planner can start from the App and search its whole tree.
    assert "<-[" in listing and "WHERE kh_wta = app" in listing
    assert "(app)\n" not in listing


@pytest.mark.asyncio
async def test_neo4j_a_depth_bounded_name_search_takes_the_walk_that_applies_the_bound() -> None:
    statements = await _statements(_neo4j(["r1"]), {"search_query": "x"}, max_depth=2)
    assert not any("AS kh_name_matches" in q for q, _ in statements)
    listing = _listing(statements)[0]
    assert "AS regionA" in listing and "[kh_x IN allNodes WHERE kh_x IN within] AS allNodes" in listing


@pytest.mark.asyncio
async def test_neo4j_a_name_search_deeper_than_50_takes_the_walk_of_that_depth() -> None:
    statements = await _statements(_neo4j(["r1"]), {"search_query": "x"}, max_depth=60)
    assert not any("AS kh_name_matches" in q for q, _ in statements)
    assert "{1,60}" in _listing(statements)[0]


@pytest.mark.asyncio
async def test_neo4j_without_a_name_the_listing_walks_the_connector() -> None:
    statements = await _statements(_neo4j(["r1"]), None)
    assert not any("AS kh_name_matches" in q for q, _ in statements)
    assert "AS regionA" in _listing(statements)[0]


@pytest.mark.asyncio
async def test_neo4j_too_many_matches_fall_back_to_the_full_listing(monkeypatch) -> None:
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MAX", 2)
    statements = await _statements(_neo4j(["r1", "r2", "r3"]), {"search_query": "x"})
    assert any("AS kh_name_matches" in q for q, _ in statements)
    assert "AS regionA" in _listing(statements)[0]


@pytest.mark.asyncio
async def test_neo4j_no_match_lists_nothing_without_walking() -> None:
    statements = await _statements(_neo4j([]), {"search_query": "x"})
    listing, params = _listing(statements)
    assert "AS regionA" not in listing
    assert params["kh_lists"]["kh_candidates"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"flatten": False},
    {"start_id": "g1", "start_type": "recordGroup"},
])
async def test_neo4j_browsing_is_unchanged(overrides, monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake answers the legacy browse statement; split is the default (docs/knowledge-hub-browse.md).
    monkeypatch.setenv("KH_BROWSE_MODE", "legacy")
    provider = _neo4j(["r1"])
    provider._kh_v3_connector_and_size = AsyncMock(return_value=(APP, 0))
    provider._kh_v3_chain_tops = AsyncMock(return_value={})
    provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], []))
    statements = await _statements(provider, {"search_query": "x"}, **overrides)
    assert not any("AS kh_name_matches" in q for q, _ in statements)


@pytest.mark.asyncio
async def test_neo4j_the_matches_are_read_once_for_concurrent_pages() -> None:
    """The global search runs one page per connector at once; the names are
    matched across the org, so the pages share one read of them."""
    import asyncio

    provider = _neo4j(["r1"])
    await asyncio.gather(*(
        provider.get_knowledge_hub_connector_page_v3(
            app, ORG, ["uk1"], [APP, "app2"], flatten=True, grants_by_connector={APP: [], "app2": []},
            filters={"search_query": "x"}, name_parents=False, user_key=None,
        ) for app in (APP, "app2")
    ))
    sent = [c.args[0] for c in provider.client.execute_query.await_args_list if "AS kh_name_matches" in c.args[0]]
    assert ["EXPLAIN " in q for q in sent] == [True, False]  # planned once, then read once


async def _folder_statements(
    below: int, candidates: list[str], filters: dict | None, monkeypatch: pytest.MonkeyPatch, **overrides,
) -> list[tuple[str, dict]]:
    """The statements of a flat listing inside group ``g1``, which holds ``below`` nodes."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 100)
    provider = _neo4j(candidates)
    provider._kh_v3_connector_and_size = AsyncMock(return_value=(APP, 0))
    provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], []))
    answer = provider.client.execute_query.side_effect

    async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, **kwargs: object) -> list[dict]:
        if "RETURN count(*) AS below" in query:
            return [{"below": min(below, parameters["kh_cap"])}]
        return await answer(query, parameters, txn_id, **kwargs)

    provider.client.execute_query = AsyncMock(side_effect=execute)
    return await _statements(provider, filters, start_id="g1", start_type="recordGroup", **overrides)


@pytest.mark.asyncio
@pytest.mark.parametrize("max_depth", [50, 2])
async def test_neo4j_a_name_search_in_a_large_folder_walks_up_from_the_matches(max_depth, monkeypatch) -> None:
    statements = await _folder_statements(100, ["r1", "r2"], {"search_query": "Shipping"}, monkeypatch, max_depth=max_depth)
    match, params = next((q, p) for q, p in statements if "AS kh_name_matches" in q)
    # Only this connector's names: nothing below the folder is listed under another's rules.
    assert "kh_c.connectorId = $app_id" in match and params["app_id"] == APP
    listing, listing_params = _listing(statements)
    assert listing_params["kh_lists"]["kh_candidates"] == ["r1", "r2"]
    assert "UNWIND $kh_lists.kh_candidates" in listing
    # No walk down from the folder; each walk up stops at it, within the depth asked for.
    assert "collect(DISTINCT na)" not in listing
    assert "AND ca <> start" in listing
    assert f"{{1,{max_depth}}} (kh_top) WHERE kh_top = start" in listing
    # What makes the folder large is counted no deeper than the listing goes.
    assert f"{{1,{max_depth}}} (kh_b)" in next(q for q, _ in statements if "AS below" in q)


@pytest.mark.asyncio
async def test_neo4j_a_name_search_in_a_small_folder_walks_down_it(monkeypatch) -> None:
    statements = await _folder_statements(99, ["r1"], {"search_query": "x"}, monkeypatch)
    assert not any("AS kh_name_matches" in q for q, _ in statements)
    assert "collect(DISTINCT na)" in _listing(statements)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("below", "walks_up"), [(119, False), (120, True)])
async def test_neo4j_a_folder_holding_few_nodes_for_each_match_is_walked_down(below, walks_up, monkeypatch) -> None:
    """A match costs a walk up wherever it lies in the connector, so a common word is not worth it in a folder barely over the minimum."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_BELOW_PER_MATCH", 60)
    statements = await _folder_statements(below, ["r1", "r2"], {"search_query": "x"}, monkeypatch)
    assert ("collect(DISTINCT na)" not in _listing(statements)[0]) is walks_up


@pytest.mark.asyncio
async def test_neo4j_a_folder_listed_without_a_name_is_not_counted(monkeypatch) -> None:
    statements = await _folder_statements(100, ["r1"], None, monkeypatch)
    assert not any("AS below" in q or "AS kh_name_matches" in q for q, _ in statements)
    assert "collect(DISTINCT na)" in _listing(statements)[0]


@pytest.mark.asyncio
async def test_neo4j_too_many_matches_in_a_folder_fall_back_to_the_walk_down(monkeypatch) -> None:
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MAX", 1)
    statements = await _folder_statements(100, ["r1", "r2"], {"search_query": "x"}, monkeypatch)
    assert "collect(DISTINCT na)" in _listing(statements)[0]


# ------------------------------------------------------------------ arango

def _arango(candidates: list[str]) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(spec=logging.Logger), MagicMock())
    provider.http_client = MagicMock()
    walked: list[tuple[str, dict]] = []

    async def run(name: str, bind: dict, transaction: str | None = None) -> list:
        walked.append((name, bind))
        if name == "app":
            return [{"handle": f"apps/{APP}", "opens": False}]
        if name == "name_matches":
            return candidates[: bind["kh_cap"]]
        return []

    provider._kh_v3_run = AsyncMock(side_effect=run)
    provider._walked = walked
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    provider._kh_v3_page_result = AsyncMock(return_value={"rows": []})
    return provider


async def _arango_steps(provider: ArangoHTTPProvider, filters: dict | None, **overrides) -> list[tuple[str, dict]]:
    await provider.get_knowledge_hub_connector_page_v3(
        APP, ORG, ["uk1"], [APP], ["g1"], flatten=True, filters=filters, name_parents=False, **overrides,
    )
    return provider._walked


@pytest.mark.asyncio
async def test_arango_a_name_search_walks_only_towards_the_matches() -> None:
    steps = await _arango_steps(_arango(["records/r1"]), {"search_query": "Shipping"})
    names = [name for name, _ in steps]
    assert names[1] == "name_matches"
    assert steps[1][1]["kh_search"] == "shipping"
    # The App walk is the restricted one: it reads only the matches and their ancestors.
    assert "step_app" not in names
    assert "step_app_within" in names or "step_up" in names


@pytest.mark.asyncio
async def test_arango_without_a_name_the_walk_is_unchanged() -> None:
    names = [name for name, _ in await _arango_steps(_arango(["records/r1"]), None)]
    assert "name_matches" not in names
    assert "step_app" in names


@pytest.mark.asyncio
@pytest.mark.parametrize(("max_depth", "name_first"), [(2, True), (50, True), (60, False)])
async def test_arango_a_name_search_deeper_than_50_takes_the_full_walk(max_depth, name_first) -> None:
    """The name-restricted walks look at most 50 hops up from a match."""
    names = [name for name, _ in await _arango_steps(
        _arango(["records/r1"]), {"search_query": "x"}, max_depth=max_depth,
    )]
    assert ("name_matches" in names) is name_first
    assert ("step_app" in names) is not name_first


@pytest.mark.asyncio
async def test_arango_too_many_matches_fall_back(monkeypatch) -> None:
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MAX", 1)
    names = [name for name, _ in await _arango_steps(_arango(["records/r1", "records/r2"]), {"search_query": "x"})]
    assert "name_matches" in names and "step_app" in names


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [{"search_query": "x"}, None])
async def test_neo4j_the_page_is_cut_from_rows_sorted_before_they_are_collected(filters) -> None:
    """ORDER BY + LIMIT over the collected rows keeps the whole row list on each
    row it holds (745 MB for 201 rows of 5650 matches, 1.6 GB for a 50k-record
    connector's first page on the benchmark graph); sorting before the collect
    is charged each row once."""
    listing, _ = _listing(await _statements(_neo4j(["r1"]), filters))
    head, _, cut = listing.partition("AS rows")
    assert "ORDER BY nullRank" in head
    assert "UNWIND range(0, size(rows[0..$kh_limit]) - 1) AS kh_i" in cut and "ORDER BY kh_i" in cut
    assert "LIMIT $kh_limit" not in cut


async def _arango_folder_steps(below: int, matches: list[str], monkeypatch: pytest.MonkeyPatch, **overrides) -> list[tuple[str, dict]]:
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 100)
    provider = _arango(matches)
    provider._kh_v3_connector_id = AsyncMock(return_value=APP)
    provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], []))
    answer = provider._kh_v3_run.side_effect

    async def run(name: str, bind: dict, transaction: str | None = None) -> list:
        found = await answer(name, bind, transaction)
        if name == "browse_start":
            return [{"handle": "recordGroups/g1", "fromApp": True, "crumbNodes": [], "crumbEdges": []}]
        if name == "count_below":
            return [min(below, bind["kh_cap"])]
        return matches if name == "name_matches_app" else found

    provider._kh_v3_run = AsyncMock(side_effect=run)
    return await _arango_steps(provider, {"search_query": "x"}, start_id="g1", start_type="recordGroup", **overrides)


@pytest.mark.asyncio
async def test_arango_a_name_search_in_a_large_folder_walks_only_towards_the_matches(monkeypatch) -> None:
    steps = await _arango_folder_steps(100, ["records/r1"], monkeypatch)
    names = [name for name, _ in steps]
    assert "step_browse" not in names and "step_browse_within" in names
    assert next(b for n, b in steps if n == "name_matches_app")["app_id"] == APP
    assert next(b for n, b in steps if n == "count_below")["kh_depth"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(("below", "walks_up"), [(119, False), (120, True)])
async def test_arango_a_folder_holding_few_nodes_for_each_match_is_walked_down(below, walks_up, monkeypatch) -> None:
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_BELOW_PER_MATCH", 60)
    names = [n for n, _ in await _arango_folder_steps(below, ["records/r1", "records/r2"], monkeypatch)]
    assert ("step_browse_within" in names) is walks_up
    assert ("step_browse" in names) is not walks_up


def test_arango_the_walk_towards_the_matches_asks_about_a_parent_once() -> None:
    """Whether a parent hangs below a seed is a walk of its own: made for each distinct parent, not for each of its children."""
    step = ArangoHTTPProvider._kh_v3_listing_aql()["step_browse_within"]
    grouped, facts, children = step.index("COLLECT kh_ph = kh_pd._id"), step.index("LET kh_pr = "), step.index("FOR kh_cc IN kh_chs")
    assert grouped < step.index("LET kh_pm = ") < facts < children


@pytest.mark.asyncio
@pytest.mark.parametrize(("below", "max_depth"), [(99, 50), (100, 60)])
async def test_arango_a_small_folder_or_a_deeper_walk_reads_down(below, max_depth, monkeypatch) -> None:
    names = [n for n, _ in await _arango_folder_steps(below, ["records/r1"], monkeypatch, max_depth=max_depth)]
    assert "step_browse" in names and "step_browse_within" not in names
