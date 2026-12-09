"""Neo4j's browse lists every child the batch check admits: the page statement hands back the children its rules leave undecided, the check is
asked about them, and the page is read again only when it admits one (a folder and the App alike, one statement when nothing is undecided). A
real graph is in tests/permissions/test_conformance_kh.py."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


@pytest.fixture(autouse=True)
def _legacy_browse(monkeypatch: pytest.MonkeyPatch) -> None:
    # The undecided-children reads are the legacy browse's; split is the default (docs/knowledge-hub-browse.md).
    monkeypatch.setenv("KH_BROWSE_MODE", "legacy")


def _payload(undecided: list[str], probes: list | None = None) -> list[dict]:
    return [{"rows": [], "total": 0, "nRecord": 0, "nFolder": 0, "nGroup": 0, "crumbNodes": [], "crumbEdges": [],
             "khUndecided": [{"id": i, "sortKey": i, "nullRank": 0} for i in undecided], "khProbes": probes or []}]


def _provider(*answers: list[dict], admits: set[str]) -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider._kh_listing_state_ready = AsyncMock(return_value=True)
    provider._kh_v3_connector_and_size = AsyncMock(return_value=("app1", 0))
    provider._kh_v3_chain_tops = AsyncMock(return_value={})
    provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], []))
    provider._kh_v3_app_declared_scope = AsyncMock(return_value=[])
    provider._kh_v3_app_seeds = AsyncMock(return_value=[])
    provider._kh_v3_org_hides = AsyncMock(return_value=True)
    provider._kh_query = AsyncMock(side_effect=list(answers))
    provider.check_access = AsyncMock(side_effect=lambda _u, _o, node_ids=(), **_: AccessCheck(node_ids=frozenset(set(node_ids) & admits)))
    return provider


async def _browse(provider: Neo4jProvider, start: str | None) -> None:
    await provider.get_knowledge_hub_connector_page_v3(
        "app1", "org1", ["u1"], ["app1"], ["g9"], flatten=False, start_id=start, start_type="recordGroup" if start else "app")


async def test_a_folder_is_read_again_with_the_undecided_children_the_check_admits() -> None:
    provider = _provider(_payload(["k1", "k2"]), _payload(["k2"]), admits={"k1"})
    await _browse(provider, "g1")
    first, second = provider._kh_query.await_args_list
    assert "AS khUndecided" in first.args[0] and second.args[0] == first.args[0]
    # a row's own children are read only where its rules select none: a row with an arrow is asked about itself alone
    assert "CASE WHEN built IS NULL OR built.hasChildren THEN false ELSE" in first.args[0]
    assert set(provider.check_access.await_args_list[0].kwargs["node_ids"]) == {"k1", "k2"}
    assert second.kwargs["parameters"]["kh_placed"] == ["k1"]


async def test_a_folder_whose_undecided_children_the_check_refuses_is_read_once() -> None:
    provider = _provider(_payload(["k2"]), admits=set())
    await _browse(provider, "g1")
    assert provider._kh_query.await_count == 1


async def test_the_app_reads_its_undecided_children_in_its_own_page_statement() -> None:
    """No statement of its own for the undecided children: the App's page statement returns them, as a folder's does."""
    provider = _provider(_payload([]), admits=set())
    await _browse(provider, None)
    statement, = (c.args[0] for c in provider._kh_query.await_args_list)
    assert "AS khUndecided" in statement and "CALL (app, allNodes)" in statement
    assert "CASE WHEN built.hasChildren THEN false ELSE" in statement
    provider.check_access.assert_not_awaited()

    provider = _provider(_payload(["k1", "k2"]), _payload([]), admits={"k1"})
    await _browse(provider, None)
    first, second = provider._kh_query.await_args_list
    assert second.args[0] == first.args[0] and second.kwargs["parameters"]["kh_placed"] == ["k1"]


async def test_past_the_first_window_the_browse_asks_about_the_next_children_in_the_page_s_order() -> None:
    """More undecided children than one window asks about: the next window asks about those past the last one asked, so a child the check
    admits past the first window is listed (it was left out when the browse asked about the first ones by id alone)."""
    cap = Neo4jProvider._KH_UNDECIDED_MAX
    kids = [f"k{i:04d}" for i in range(cap + 1)]
    provider = _provider(admits={kids[cap]})
    answers, reads = [_payload(kids), _payload([])], []

    async def query(_q: str, parameters: dict, **_: object) -> list[dict]:
        reads.append(dict(parameters))      # the statement's parameters as each read had them
        return answers.pop(0)
    provider._kh_query = query
    await _browse(provider, "g1")
    first, second = reads
    assert first["kh_uread"] == Neo4jProvider._KH_UNDECIDED_WINDOW_MAX + 1 and first["ku_id"] is None
    assert [len(c.kwargs["node_ids"]) for c in provider.check_access.await_args_list] == [cap, 1]
    # the second read lists the one the check admits, and reads no more undecided ones
    assert second["kh_placed"] == [kids[cap]] and second["kh_uread"] == 0


async def test_a_browse_walks_below_a_child_for_the_stub_test_only_when_the_child_is_a_stub() -> None:
    """The stub test (is anything readable below a placeholder?) walks down from the node. Written as `NOT stub OR EXISTS {walk}` the planner
    ran the walk for every child of every row (60k db hits per row of a 250-file folder), so each subquery opens with the stub test. Not a
    CASE around the subquery: Neo4j plans that as a nested plan, and a page statement took three times main's planning time and ran a 768 MB
    heap out of memory."""
    provider = _provider(_payload([]), admits=set())
    await _browse(provider, "g1")
    statement = provider._kh_query.await_args_list[0].args[0]
    assert " OR EXISTS { WITH * WHERE " in statement and " OR EXISTS { WITH app, " not in statement
    assert "THEN true ELSE EXISTS" not in statement


async def test_a_row_kept_for_its_frontier_stays_only_where_the_check_admits_a_child_of_it() -> None:
    """A row its rules list nothing under (a stub with no way below it, a sidebar record) is kept by the statement with its frontier; the check
    is asked about the frontier once, and the page is read again only when it refuses one, with that row asked and not kept."""
    provider = _provider(_payload([], ["s1", "s2"]), _payload([], ["s1"]), admits={"c3"})
    frontiers = {"s1": ["c1"], "s2": ["c2", "c3"]}
    provider._kh_v3_frontiers = AsyncMock(side_effect=lambda ids, *_a, **_k: ({i: frontiers[i] for i in ids}, set()))
    await _browse(provider, "g1")
    first, second = provider._kh_query.await_args_list
    assert set(provider.check_access.await_args_list[0].kwargs["node_ids"]) == {"c1", "c2", "c3"}
    assert provider.check_access.await_count == 1      # s1 is not asked twice
    assert second.kwargs["parameters"]["kh_asked"] == ["s1", "s2"] and second.kwargs["parameters"]["kh_kept"] == ["s2"]

    provider = _provider(_payload([], ["s2"]), admits={"c3"})
    provider._kh_v3_frontiers = AsyncMock(return_value=({"s2": ["c3"]}, set()))
    await _browse(provider, "g1")
    assert provider._kh_query.await_count == 1      # every row kept: the page stands


async def test_a_stub_whose_walk_meets_a_group_that_lists_a_chain_top_is_kept() -> None:
    """A placeholder group whose only content is a chain-top (a granted record that belongs to it and hangs from nothing) has no child for the
    check: it is kept where the chain-top walk places something under a placeholder group on its frontier's walk, and dropped where it places
    nothing."""
    provider = _provider(_payload([], ["s1", "s2"]), _payload([], ["s1"]), admits=set())
    provider._kh_v3_frontiers = AsyncMock(return_value=({"s1": [], "s2": []}, {"s1"}))
    await _browse(provider, "g1")
    _, second = provider._kh_query.await_args_list
    assert second.kwargs["parameters"]["kh_asked"] == ["s1", "s2"] and second.kwargs["parameters"]["kh_kept"] == ["s1"]
    # the page statement keeps a stub that holds a granted record until it is asked, and the frontier statement names such groups apart
    assert f"OR {provider._kh_held_stub('n', state=True)}))" in second.args[0]
    assert "kh_fy:RecordGroup" in provider._kh_v3_frontier("node", "true", state=True, grant_once=False, held=True)
