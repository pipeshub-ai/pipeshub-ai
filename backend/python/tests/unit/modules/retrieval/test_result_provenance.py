"""Provenance on search hits and on readable chat sources (TS-PRV-03, -05, -06, -08, TS-FAIL-03, TS-PERF-04 count)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.retrieval.result_provenance import (
    attach_provenance,
    people_view,
    read_provenance,
)

ORG = "org-1"
VIEWER = "u-mei"


def _record(rid: str, **fields: object) -> dict:
    return {"_key": rid, "recordName": rid, "connectorId": "app-1", "connectorName": "Drive",
            "createdAtTimestamp": 9_999_000, "updatedAtTimestamp": 9_999_500, **fields}


def _response(*records: dict) -> dict:
    hits = [{"content": "x", "metadata": {"recordId": r["_key"], "connectorId": "app-1"}} for r in records]
    hits.append({"content": "y", "metadata": {"recordId": "not-a-returned-record"}})
    return {"searchResults": hits, "records": list(records)}


def _graph(summary: object = None, *, side_effect: Exception | None = None) -> AsyncMock:
    graph = AsyncMock()
    graph.get_records_people_summary = AsyncMock(return_value=summary or {}, side_effect=side_effect)
    return graph


async def test_hits_get_source_dates_not_sync_time() -> None:
    response = _response(_record("r1", sourceCreatedAtTimestamp=1000, sourceLastModifiedTimestamp=2000), _record("r2"))
    await attach_provenance(response, graph_provider=_graph(), org_id=ORG, viewer_user_key=VIEWER,
                            logger=logging.getLogger("t"))
    first, second, stray = (h["metadata"] for h in response["searchResults"])
    assert (first["sourceCreatedAtTimestamp"], first["sourceLastModifiedTimestamp"]) == (1000, 2000)
    # No source date: null, never the record's sync times.
    assert second["sourceCreatedAtTimestamp"] is None and second["sourceLastModifiedTimestamp"] is None
    assert "sourceCreatedAtTimestamp" not in stray


async def test_location_is_the_shown_trail_names() -> None:
    response = _response(_record("r1"), _record("r2"))
    trails = {"r1": [{"id": "app-1", "type": "app", "name": "Drive"}, {"id": "f", "type": "record", "name": "Plans"},
                     {"id": "g", "type": "record", "name": None}]}
    await attach_provenance(response, graph_provider=_graph(), org_id=ORG, viewer_user_key=VIEWER,
                            logger=logging.getLogger("t"), trails=trails)
    assert response["searchResults"][0]["metadata"]["location"] == ["Drive", "Plans"]
    assert response["searchResults"][1]["metadata"]["location"] is None


async def test_display_name_never_email() -> None:
    summary = {"r1": {"author": {"id": "u-priya", "collection": "users", "name": "Priya Rao"}, "lastModifiedBy": None}}
    response = _response(_record("r1"))
    await attach_provenance(response, graph_provider=_graph(summary), org_id=ORG, viewer_user_key=VIEWER,
                            logger=logging.getLogger("t"))
    meta = response["searchResults"][0]["metadata"]
    assert meta["author"] == {"id": "u-priya", "name": "Priya Rao", "isCurrentUser": False}
    assert meta["lastModifiedBy"] is None
    assert "@" not in str(meta["author"])


def test_is_current_user_only_for_viewer() -> None:
    mine = {"author": {"id": VIEWER, "collection": "users", "name": "Mei"},
            "lastModifiedBy": {"id": VIEWER, "collection": "person", "name": "Mei (outside)"}}
    view = people_view(mine, frozenset({VIEWER}))
    assert view["author"]["isCurrentUser"] is True
    # A person node with the same key is not the viewer's graph user.
    assert view["lastModifiedBy"]["isCurrentUser"] is False
    assert people_view(mine, frozenset())["author"]["isCurrentUser"] is False


@pytest.mark.parametrize("name", ["zed@else.io", "Zed <zed@else.io>"])
def test_a_non_member_is_not_named_by_address(name: str) -> None:
    named = {"id": "p-zed", "collection": CollectionNames.PEOPLE.value, "name": name}
    view = people_view({"author": named, "lastModifiedBy": named}, frozenset())
    assert view == {"author": None, "lastModifiedBy": None}
    member = {"id": "u-zed", "collection": "users", "name": name}
    assert people_view({"author": member}, frozenset())["author"]["name"] == name
    outsider = {"id": "p-yan", "collection": CollectionNames.PEOPLE.value, "name": "Yan"}
    assert people_view({"author": outsider}, frozenset())["author"]["name"] == "Yan"


async def test_read_failure_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    response = _response(_record("r1", sourceCreatedAtTimestamp=1000))
    with caplog.at_level(logging.WARNING):
        await attach_provenance(response, graph_provider=_graph(side_effect=ConnectionError("store down priya@acme.test")),
                                org_id=ORG, viewer_user_key=VIEWER, logger=logging.getLogger("t"))
    meta = response["searchResults"][0]["metadata"]
    assert "author" not in meta and "lastModifiedBy" not in meta
    assert meta["sourceCreatedAtTimestamp"] == 1000
    assert any(r.getMessage() == "provenance.read_failed" for r in caplog.records)
    assert "priya@acme.test" not in caplog.text


async def test_single_provider_call_per_response() -> None:
    records = [_record(f"r{i}") for i in range(50)]
    response = _response(*records)
    response["searchResults"] += [{"content": "z", "metadata": {"recordId": "r0"}} for _ in range(5)]
    graph = _graph()
    await attach_provenance(response, graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                            logger=logging.getLogger("t"))
    graph.get_records_people_summary.assert_awaited_once()
    asked, org = graph.get_records_people_summary.await_args.args
    assert sorted(asked) == sorted(f"r{i}" for i in range(50)) and org == ORG
    assert graph.get_records_people_summary.await_args.kwargs == {
        "author_edges": ["AUTHORED_BY"], "modifier_edges": ["LAST_MODIFIED_BY"]}


async def test_no_hits_no_read() -> None:
    graph = _graph()
    await attach_provenance({"searchResults": [], "records": []}, graph_provider=graph, org_id=ORG,
                            viewer_user_key=VIEWER, logger=logging.getLogger("t"))
    graph.get_records_people_summary.assert_not_awaited()


async def test_read_provenance_only_for_given_records_and_fails_open_on_record_read() -> None:
    graph = _graph({"r1": {"author": {"id": "u-a", "collection": "users", "name": "Ann"}, "lastModifiedBy": None}})
    graph.get_records_by_record_ids = AsyncMock(return_value=[_record("r1", sourceCreatedAtTimestamp=5)])
    graph.get_record_parent_adjacency = AsyncMock(return_value={"nodes": {}, "parents": {}})
    out = await read_provenance(["r1"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                logger=logging.getLogger("t"))
    assert out["r1"]["author"] == {"id": "u-a", "name": "Ann", "isCurrentUser": False}
    assert out["r1"]["sourceCreatedAtTimestamp"] == 5
    graph.get_records_by_record_ids = AsyncMock(side_effect=ConnectionError("down"))
    assert await read_provenance(["r1"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                 logger=logging.getLogger("t")) == {}


# ---- the connected app's limit (TS-PRV-04)

def _limit_request(limit: dict | None) -> object:
    from types import SimpleNamespace
    return SimpleNamespace(state=SimpleNamespace(user={"knowledgeLimit": limit} if limit is not None else {}))


def test_location_trimmed_when_hidden() -> None:
    from app.api.connection_limit import hide_record_source_paths
    payload = {"searchResults": [
        {"metadata": {"recordId": "r1", "connectorId": "app-whole", "location": ["Drive", "Plans"]}},
        {"metadata": {"recordId": "r2", "connectorId": "app-part", "location": ["Mail", "Inbox"]}},
    ], "records": [{"_key": "r2", "connectorId": "app-part", "location": "Mail (App ID: app-part)"}]}
    hide_record_source_paths(_limit_request({"apps": ["app-whole"], "recordGroups": [], "records": ["r2"]}), payload)
    assert payload["searchResults"][0]["metadata"]["location"] == ["Drive", "Plans"]
    assert payload["searchResults"][1]["metadata"]["location"] is None
    # The model's trail string was already kept inside the limit when it was built; it is not touched here.
    assert payload["records"][0]["location"] == "Mail (App ID: app-part)"
    untouched = {"searchResults": [{"metadata": {"connectorId": "app-part", "location": ["Mail"]}}]}
    hide_record_source_paths(_limit_request(None), untouched)
    assert untouched["searchResults"][0]["metadata"]["location"] == ["Mail"]


def _provenance_graph() -> AsyncMock:
    graph = _graph({"r3": {"author": {"id": "u-x", "collection": "users", "name": "Xu"}, "lastModifiedBy": None}})
    graph.get_records_by_record_ids = AsyncMock(return_value=[
        _record("r1", connectorId="app-whole"), _record("r2", connectorId="app-part"),
        _record("r3", connectorId="app-part", sourceCreatedAtTimestamp=7)])
    return graph


def _trails(*_a: object, **_k: object) -> dict:
    return {"r1": [{"id": "app-whole", "type": "app", "name": "Drive"}],
            "r2": [{"id": "app-part", "type": "app", "name": "Mail"}, {"id": "f", "type": "record", "name": "Inbox"}],
            "r3": [{"id": "app-part", "type": "app", "name": "Mail"}]}


def _scope() -> object:
    from app.modules.retrieval.selection_scope import SelectionScope
    return SelectionScope(app_ids=frozenset({"app-whole"}), records={"r2": ("v2", "app-part")})


async def test_chat_trail_respects_the_connected_app_limit() -> None:
    from unittest.mock import patch
    limit = {"apps": ["app-whole"], "recordGroups": [], "records": ["r2"]}
    scope = _scope()
    resolve = AsyncMock(side_effect=_trails)
    with patch("app.modules.retrieval.result_provenance.connection_bound_scope", AsyncMock(return_value=scope)) as bound, \
            patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", resolve):
        out = await read_provenance(["r1", "r2"], graph_provider=_provenance_graph(), org_id=ORG, viewer_user_key=VIEWER,
                                    logger=logging.getLogger("t"), connection_limit=limit)
    assert bound.await_args.args[3] == {"connectionApps": ["app-whole"], "connectionRecordGroups": [],
                                       "connectionRecords": ["r2"]}
    assert resolve.await_args.kwargs["connection_limit"] is scope
    assert out["r1"]["location"] == ["Drive"]
    # An app the limit does not cover whole shows no trail, as a search hit's.
    assert out["r2"]["location"] is None


async def test_a_record_outside_the_limit_gets_no_provenance() -> None:
    """Provenance never crosses the connected app's limit, even for a record the caller passed as readable."""
    from unittest.mock import patch
    graph = _provenance_graph()
    resolve = AsyncMock(side_effect=_trails)
    with patch("app.modules.retrieval.result_provenance.connection_bound_scope", AsyncMock(return_value=_scope())), \
            patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", resolve):
        out = await read_provenance(["r1", "r2", "r3"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                    logger=logging.getLogger("t"),
                                    connection_limit={"apps": ["app-whole"], "records": ["r2"]})
    assert sorted(out) == ["r1", "r2"]
    assert "r3" not in resolve.await_args.args[0]
    assert "r3" not in graph.get_records_people_summary.await_args.args[0]


async def test_a_record_in_a_limited_group_keeps_its_provenance() -> None:
    from unittest.mock import patch

    from app.modules.retrieval.selection_scope import SelectionScope
    graph = _graph({})
    graph.get_records_by_record_ids = AsyncMock(return_value=[
        _record("r4", connectorId="app-part", recordGroupId="g1", sourceCreatedAtTimestamp=4)])
    scope = SelectionScope(groups={"g1": "app-part"})
    with patch("app.modules.retrieval.result_provenance.connection_bound_scope", AsyncMock(return_value=scope)), \
            patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", AsyncMock(return_value={})):
        out = await read_provenance(["r4"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                    logger=logging.getLogger("t"), connection_limit={"recordGroups": ["g1"]})
    assert out["r4"]["sourceCreatedAtTimestamp"] == 4


async def test_chat_trail_without_a_limit_is_whole() -> None:
    from unittest.mock import patch
    with patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", AsyncMock(side_effect=_trails)) as resolve:
        out = await read_provenance(["r1", "r2"], graph_provider=_provenance_graph(), org_id=ORG, viewer_user_key=VIEWER,
                                    logger=logging.getLogger("t"))
    assert resolve.await_args.kwargs["connection_limit"] is None
    assert out["r2"]["location"] == ["Mail", "Inbox"]


async def test_unresolved_limit_gives_no_provenance() -> None:
    from unittest.mock import patch
    graph = _provenance_graph()
    with patch("app.modules.retrieval.result_provenance.connection_bound_scope",
               AsyncMock(side_effect=ConnectionError("down"))), \
            patch("app.modules.retrieval.result_provenance.resolve_ancestor_trails", AsyncMock(side_effect=_trails)):
        out = await read_provenance(["r1", "r2"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                    logger=logging.getLogger("t"), connection_limit={"apps": ["app-whole"]})
    assert out == {}
    graph.get_records_people_summary.assert_not_awaited()
    # A limit with no viewer to resolve it against gives none either.
    assert await read_provenance(["r1"], graph_provider=graph, org_id=ORG, viewer_user_key=None,
                                 logger=logging.getLogger("t"), connection_limit={"apps": ["app-whole"]}) == {}


# ---- a trail that could not be read is not shown at all, never a shorter one

def _trail_graph(**overrides: object) -> AsyncMock:
    graph = _graph({})
    graph.get_records_by_record_ids = AsyncMock(return_value=[_record("r1", connectorId="app-1")])
    adjacency = {"nodes": {"r1": {"id": "r1", "type": "record", "name": "r1"},
                           "f": {"id": "f", "type": "record", "name": "Plans"},
                           "app-1": {"id": "app-1", "type": "app", "name": "Drive"}},
                 "parents": {"r1": [{"parent_id": "f", "parent_type": "record", "via": "nodeRelations"}],
                             "f": [{"parent_id": "app-1", "parent_type": "app", "via": "belongsTo"}]}}
    graph.get_record_parent_adjacency = AsyncMock(return_value=adjacency)
    from types import SimpleNamespace
    graph.check_access = AsyncMock(return_value=SimpleNamespace(node_ids=["f"]))
    for name, value in overrides.items():
        setattr(graph, name, value)
    return graph


async def test_readable_trail_is_shown() -> None:
    out = await read_provenance(["r1"], graph_provider=_trail_graph(), org_id=ORG, viewer_user_key=VIEWER,
                                logger=logging.getLogger("t"))
    assert out["r1"]["location"] == ["Drive", "Plans"]


@pytest.mark.parametrize("failure", ["adjacency_raises", "adjacency_empty", "access_raises"])
async def test_failed_trail_read_shows_no_location(failure: str) -> None:
    from app.agents.actions.knowledge_graph.location import resolve_ancestor_trails
    overrides = {
        "adjacency_raises": {"get_record_parent_adjacency": AsyncMock(side_effect=ConnectionError("down"))},
        "adjacency_empty": {"get_record_parent_adjacency": AsyncMock(return_value={"nodes": {}, "parents": {}})},
        "access_raises": {"check_access": AsyncMock(side_effect=ConnectionError("down"))},
    }[failure]
    graph = _trail_graph(**overrides)
    out = await read_provenance(["r1"], graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                                logger=logging.getLogger("t"))
    assert out["r1"]["location"] is None
    # A search hit: the same read, then attach_provenance with the failed set the retrieval service passes.
    failed: set[str] = set()
    trails = await resolve_ancestor_trails(["r1"], graph_provider=graph, org_id=ORG, user_key=VIEWER,
                                           record_docs={"r1": _record("r1")}, failed_out=failed)
    response = _response(_record("r1"))
    await attach_provenance(response, graph_provider=graph, org_id=ORG, viewer_user_key=VIEWER,
                            logger=logging.getLogger("t"), trails=trails, failed=failed)
    assert response["searchResults"][0]["metadata"]["location"] is None


async def test_no_user_key_shows_no_location() -> None:
    from app.agents.actions.knowledge_graph.location import resolve_ancestor_trails
    failed: set[str] = set()
    trails = await resolve_ancestor_trails(["r1"], graph_provider=_trail_graph(), org_id=ORG, user_key="",
                                           record_docs={"r1": _record("r1")}, failed_out=failed)
    assert failed == {"r1"}
    response = _response(_record("r1"))
    await attach_provenance(response, graph_provider=_graph(), org_id=ORG, viewer_user_key=None,
                            logger=logging.getLogger("t"), trails=trails, failed=failed)
    assert response["searchResults"][0]["metadata"]["location"] is None


# ---- names or None and the document library's root folder (TS-PRV-09)

def test_a_nameless_trail_is_none_not_empty() -> None:
    from app.agents.actions.knowledge_graph.location import shown_location
    assert shown_location([{"id": "app-1", "type": "app", "name": ""}]) is None
    assert shown_location([{"id": "app-1", "type": "app", "name": None}, {"id": "f", "type": "record"}]) is None
    assert shown_location([]) is None and shown_location(None) is None


def test_drive_root_segment_dropped() -> None:
    from app.agents.actions.knowledge_graph.location import (
        display_location,
        shown_location,
    )
    trail = [{"id": "app-1", "type": "app", "name": "SharePoint"},
             {"id": "d", "type": "recordGroup", "groupType": "DRIVE", "name": "Documents"},
             {"id": "root-1", "type": "record", "name": "root"},
             {"id": "f", "type": "record", "name": "Plans"}]
    assert shown_location(trail) == ["SharePoint", "Documents", "Plans"]
    # Only directly under a document library: a folder a person named "root" elsewhere stays.
    assert display_location(["Drive", "Team", "root"], ["app", "SPACE", "record"]) == ["Drive", "Team", "root"]
    assert display_location(["Drive", "Plans", "root"], ["app", "record", "record"]) == ["Drive", "Plans", "root"]
    assert display_location(["Drive", "root"], ["app", "record"]) == ["Drive", "root"]


async def test_root_hidden_when_a_limit_starts_the_trail_at_it() -> None:
    """A connected app limited to the document library's top folder starts the trail at that folder; its
    ``root`` name is still not shown, though the group it sits under is cut away."""
    from types import SimpleNamespace

    from app.agents.actions.knowledge_graph.location import (
        render_trail,
        resolve_ancestor_trails,
    )
    from app.modules.retrieval.selection_scope import SelectionScope
    nodes = {"app-1": {"id": "app-1", "type": "app", "name": "SharePoint"},
             "d": {"id": "d", "type": "recordGroup", "groupType": "DRIVE", "name": "Documents"},
             "root-1": {"id": "root-1", "type": "record", "name": "root", "connectorId": "app-1"},
             "f": {"id": "f", "type": "record", "name": "Plans", "connectorId": "app-1"},
             "s": {"id": "s", "type": "record", "name": "s.pdf", "connectorId": "app-1"}}
    parents = {"s": [{"parent_id": "f", "parent_type": "record", "via": "nodeRelations"}],
               "f": [{"parent_id": "root-1", "parent_type": "record", "via": "nodeRelations"}],
               "root-1": [{"parent_id": "d", "parent_type": "recordGroup", "via": "belongsTo"}],
               "d": [{"parent_id": "app-1", "parent_type": "app", "via": "belongsTo"}]}
    graph = AsyncMock()
    graph.get_record_parent_adjacency = AsyncMock(return_value={"nodes": nodes, "parents": parents})
    graph.check_access = AsyncMock(return_value=SimpleNamespace(node_ids=["d", "root-1", "f"]))
    from app.agents.actions.knowledge_graph.location import shown_location
    limit = SelectionScope(records={"root-1": ("v-root", "app-1"), "f": ("v-f", "app-1"), "s": ("v-s", "app-1")})
    trails = await resolve_ancestor_trails(["s"], graph_provider=graph, org_id=ORG, user_key=VIEWER,
                                           record_docs={"s": {"_key": "s", "connectorId": "app-1"}}, connection_limit=limit)
    assert shown_location(trails["s"]) == ["Plans"]
    # The model's rendering is not display: it keeps the stored name.
    assert render_trail(trails["s"]).startswith("root (Record ID: root-1)")
    whole = await resolve_ancestor_trails(["s"], graph_provider=graph, org_id=ORG, user_key=VIEWER,
                                          record_docs={"s": {"_key": "s", "connectorId": "app-1"}})
    assert shown_location(whole["s"]) == ["SharePoint", "Documents", "Plans"]
