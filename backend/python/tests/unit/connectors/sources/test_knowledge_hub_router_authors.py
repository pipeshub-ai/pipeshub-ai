"""The Knowledge listing's Author filter (``author_ids``) through the route and the service.

The route runs the real ``KnowledgeHubService``; the graph is an autospec of each production provider, so a
keyword argument a store does not take fails here, as it would at run time. The listing stub filters by author
the way the stores do (``kh_listing_stub``): a record with an author edge to one of the ids.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.api import knowledge_hub_router
from app.connectors.sources.localKB.api.knowledge_hub_models import NodeItem
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    MAX_AUTHOR_IDS,
    _admits,
    _handle_get_nodes,
    _parse_author_ids,
)
from app.connectors.sources.localKB.handlers.kh_bounded import decode_bounded_cursor
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.unit.agents.actions.kh_listing_stub import node, root_listings, stub_listing
from tests.unit.api import test_connection_limit_listing as limit_listing

PRIYA, MEI = "priya-user-1", "mei-person-1"
USER_KEY = "user-key-1"
PROVIDERS = (Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider)

BASE_ARGS: dict[str, Any] = {
    "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
    "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
    "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
    "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
}


def _request(graph: Any = None, user: dict | None = None) -> MagicMock:  # noqa: ANN401
    request = MagicMock()
    request.state.user = user or {"userId": "user-1", "orgId": "org-1", "role": "member"}
    request.app.state.graph_provider = graph or MagicMock()
    return request


def _ok_service() -> AsyncMock:
    service = AsyncMock()
    result = MagicMock()
    result.success = True
    service.get_nodes.return_value = result
    return service


class TestTheRouteParsesAuthorIds:
    async def test_author_ids_parsed_capped_and_forwarded(self) -> None:
        service = _ok_service()

        await _handle_get_nodes(
            request=_request(), knowledge_hub_service=service, **BASE_ARGS, author_ids=f" {PRIYA} ,{MEI},{PRIYA},",
        )

        assert service.get_nodes.await_args.kwargs["author_ids"] == [PRIYA, MEI]
        many = ",".join(f"id-{i}" for i in range(MAX_AUTHOR_IDS + 1))
        with pytest.raises(HTTPException) as too_many:
            await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS, author_ids=many)
        assert too_many.value.status_code == 400
        assert _parse_author_ids(",".join(f"id-{i}" for i in range(MAX_AUTHOR_IDS))) is not None

    @pytest.mark.parametrize("bad", ["priya@example.com", "a b", "../x", "x/y", "-lead", "x" * 257])
    async def test_a_bad_id_is_refused_without_echoing_it(self, bad: str) -> None:
        service = _ok_service()

        with pytest.raises(HTTPException) as refused:
            await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS, author_ids=f"ok-1,{bad}")

        assert refused.value.status_code == 400
        assert bad not in str(refused.value.detail) and "ok-1" not in str(refused.value.detail)
        service.get_nodes.assert_not_awaited()

    async def test_no_author_ids_forwards_none(self) -> None:
        service = _ok_service()

        await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS)

        assert service.get_nodes.await_args.kwargs["author_ids"] is None


class TestTheRouteParsesModifierIds:
    async def test_modifier_ids_parsed_capped_and_forwarded(self) -> None:
        service = _ok_service()

        await _handle_get_nodes(
            request=_request(), knowledge_hub_service=service, **BASE_ARGS, modifier_ids=f" {PRIYA} ,{MEI},{PRIYA},",
        )

        assert service.get_nodes.await_args.kwargs["modifier_ids"] == [PRIYA, MEI]
        assert service.get_nodes.await_args.kwargs["author_ids"] is None
        many = ",".join(f"id-{i}" for i in range(MAX_AUTHOR_IDS + 1))
        with pytest.raises(HTTPException) as too_many:
            await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS, modifier_ids=many)
        assert too_many.value.status_code == 400
        assert _parse_author_ids(",".join(f"id-{i}" for i in range(MAX_AUTHOR_IDS)), "modifier") is not None

    @pytest.mark.parametrize("bad", ["priya@example.com", "a b", "../x", "x/y", "-lead", "x" * 257])
    async def test_a_bad_id_is_refused_without_echoing_it(self, bad: str) -> None:
        service = _ok_service()

        with pytest.raises(HTTPException) as refused:
            await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS, modifier_ids=f"ok-1,{bad}")

        assert refused.value.status_code == 400
        assert bad not in str(refused.value.detail) and "ok-1" not in str(refused.value.detail)
        service.get_nodes.assert_not_awaited()

    async def test_no_modifier_ids_forwards_none(self) -> None:
        service = _ok_service()

        await _handle_get_nodes(request=_request(), knowledge_hub_service=service, **BASE_ARGS)

        assert service.get_nodes.await_args.kwargs["modifier_ids"] is None


class TestTheLimitedRoot:
    """A connected app limited below app level: its root is listed by the route itself (``_named_root``,
    ``_search_inside_connection``), so the Author filter is applied there too."""

    @pytest.fixture(autouse=True)
    def _authored_corpus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        authored = {"zz-a": [PRIYA], "zz-c": [PRIYA, MEI], "big-07": [MEI]}
        modified = {"zz-a": [MEI], "zz-c": [MEI], "big-07": [PRIYA]}
        corpus = {
            app: [{**row, "authorIds": authored.get(row["id"], []), "modifierIds": modified.get(row["id"], [])} for row in rows]
            for app, rows in limit_listing.CORPUS.items()
        }
        monkeypatch.setattr(limit_listing, "CORPUS", corpus)
        self.authored = authored
        self.modified = modified

    def _graph(self) -> MagicMock:
        graph = limit_listing._graph()

        async def matching(record_ids: list[str], org_id: str, *, people: list[dict], **_: object) -> frozenset[str]:
            assert org_id == "org-1"
            found = set(record_ids)
            for clause in people:      # one clause per facet sent: a record must match each
                wanted = set(clause["userIds"]) | set(clause["personIds"])
                assert clause["inTypes"] == []
                by_edge = {"AUTHORED_BY": self.authored, "LAST_MODIFIED_BY": self.modified}[clause["outTypes"][0]]
                found = {i for i in found if set(by_edge.get(i, ())) & wanted}
            return frozenset(found)

        graph.get_record_ids_matching.side_effect = matching
        return graph

    async def test_admits_applies_author_ids_for_limited_root(self) -> None:
        graph = self._graph()

        result = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, author_ids=PRIYA, flattened=False)

        assert [item.id for item in result.items] == ["zz-a"]
        assert result.pagination.totalItems == 1

    async def test_named_records_get_their_people_on_the_page(self) -> None:
        """TS-KH-05 on a limited root: its named records are listed by the route, which reads their people once for
        the page; a folder gets none."""
        graph = self._graph()
        graph.get_records_people_summary = AsyncMock(return_value={
            "zz-a": {"author": {"id": PRIYA, "collection": "people", "name": "Priya"}, "lastModifiedBy": None},
        })

        result = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, flattened=False)

        by_id = {item.id: item for item in result.items}
        assert by_id["zz-a"].author.model_dump() == {"id": PRIYA, "name": "Priya", "isCurrentUser": False}
        assert all(item.author is None for item in result.items if item.id != "zz-a")
        assert graph.get_records_people_summary.await_count == 1
        assert set(graph.get_records_people_summary.await_args.args[0]) == {
            item.id for item in result.items if item.nodeType == "record"
        }

    def test_admits_reads_authored_records_only(self) -> None:
        query = {"q": None, "node_types": None, "record_types": None, "origins": None, "indexing_status": None,
                 "connector_ids": None, "only_containers": False, "created_at": None, "updated_at": None,
                 "size": None, "author_ids": [PRIYA]}
        record = NodeItem(id="r1", name="r1", nodeType="record", origin="CONNECTOR", createdAt=0, updatedAt=0, hasChildren=False)
        folder = NodeItem(id="f1", name="f1", nodeType="folder", origin="CONNECTOR", createdAt=0, updatedAt=0, hasChildren=True)

        assert _admits(record, query, frozenset({"r1"})) is True
        assert _admits(record, query, frozenset()) is False
        assert _admits(folder, query, frozenset({"f1"})) is False
        assert _admits(record, {**query, "author_ids": None}) is True

    async def test_modifier_ids_filters_and_rides_in_bounded_cursor(self) -> None:
        graph = self._graph()

        first = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, modifier_ids=MEI, limit=1)
        carried = decode_bounded_cursor(first.pagination.nextCursor).params
        second = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, limit=1, cursor=first.pagination.nextCursor)

        assert carried["modifier_ids"] == MEI and "author_ids" not in carried
        assert [item.id for item in first.items] == ["zz-a"]
        assert [item.id for item in second.items] == ["zz-c"]
        assert second.pagination.hasNext is False and second.pagination.totalItems == 2

    async def test_author_and_modifier_must_both_match(self) -> None:
        graph = self._graph()

        result = await limit_listing._nodes(
            graph, limit_listing.FOLDER_LIMIT, author_ids=PRIYA, modifier_ids=MEI,
        )
        none = await limit_listing._nodes(
            graph, limit_listing.FOLDER_LIMIT, author_ids=PRIYA, modifier_ids=PRIYA,
        )

        assert [item.id for item in result.items] == ["zz-a", "zz-c"]      # priya wrote both, mei edited both
        assert none.items == []      # priya wrote two, but mei edited both

    async def test_named_records_modifier_alone_lists_the_record_the_person_edited(self) -> None:
        """A limited root that names records: the Last modified by facet alone keeps the record the person edited."""
        result = await limit_listing._nodes(self._graph(), limit_listing.FILES_LIMIT, modifier_ids=MEI, flattened=False)

        assert [item.id for item in result.items] == ["zz-a"]      # mei edited zz-a; priya edited big-07

    @pytest.mark.parametrize("author, modifier", [(MEI, MEI), (PRIYA, PRIYA)])
    async def test_named_records_author_and_modifier_are_both_required(self, author: str, modifier: str) -> None:
        """Each person is the author of one of the two records and the editor of the other, never of the same one: the facets together keep none."""
        graph = self._graph()

        alone = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, author_ids=author, flattened=False)
        both = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, author_ids=author, modifier_ids=modifier, flattened=False)

        assert len(alone.items) == 1      # the author clause alone keeps a record, so an empty answer below is the modifier clause's
        assert both.items == [] and both.pagination.totalItems == 0

    async def test_named_records_both_facets_keep_the_record_that_meets_both(self) -> None:
        result = await limit_listing._nodes(self._graph(), limit_listing.FILES_LIMIT, author_ids=PRIYA, modifier_ids=MEI, flattened=False)

        assert [item.id for item in result.items] == ["zz-a"]

    @pytest.mark.parametrize("ids", [["person-of-another-org"], ["guessed-id-0"], ["person-with-nothing-readable"]])
    async def test_an_unmatched_modifier_is_the_same_answer_as_no_match(self, ids: list[str]) -> None:
        """Another org's person, a guessed id and a person none of whose records the viewer can read all match nothing,
        and the answer is the same in status, shape and counts."""
        graph = self._graph()

        baseline = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, modifier_ids="nobody-1", flattened=False)
        result = await limit_listing._nodes(graph, limit_listing.FILES_LIMIT, modifier_ids=",".join(ids), flattened=False)

        assert result.success is True and baseline.success is True
        assert result.items == [] and baseline.items == []
        assert result.pagination.totalItems == baseline.pagination.totalItems == 0
        assert result.model_dump(exclude={"filters", "metadata"}) == baseline.model_dump(exclude={"filters", "metadata"})

    async def test_a_bad_modifier_id_carried_in_a_cursor_is_refused(self) -> None:
        graph = self._graph()
        first = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, modifier_ids=MEI, limit=1)
        bounded = decode_bounded_cursor(first.pagination.nextCursor)
        forged = knowledge_hub_router.encode_bounded_cursor(
            bounded.mode, bounded.seen, bounded.position, {**bounded.params, "modifier_ids": "a b"}, bound=bounded.bound,
        )

        with pytest.raises(HTTPException) as refused:
            await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, limit=1, cursor=forged)

        assert refused.value.status_code == 400

    def test_admits_reads_modified_records_only(self) -> None:
        query = {"q": None, "node_types": None, "record_types": None, "origins": None, "indexing_status": None,
                 "connector_ids": None, "only_containers": False, "created_at": None, "updated_at": None,
                 "size": None, "author_ids": None, "modifier_ids": [MEI]}
        record = NodeItem(id="r1", name="r1", nodeType="record", origin="CONNECTOR", createdAt=0, updatedAt=0, hasChildren=False)
        folder = NodeItem(id="f1", name="f1", nodeType="folder", origin="CONNECTOR", createdAt=0, updatedAt=0, hasChildren=True)

        assert _admits(record, query, frozenset({"r1"})) is True
        assert _admits(record, query, frozenset()) is False
        assert _admits(folder, query, frozenset({"f1"})) is False
        assert _admits(record, {**query, "modifier_ids": None}) is True

    async def test_author_ids_rides_in_bounded_cursor(self) -> None:
        """TS-KH-03 (unit part): a limited search pages its author matches once each, by a cursor that carries the filter."""
        graph = self._graph()

        first = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, author_ids=PRIYA, limit=1)
        carried = decode_bounded_cursor(first.pagination.nextCursor).params
        second = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, limit=1, cursor=first.pagination.nextCursor)

        assert carried["author_ids"] == PRIYA
        assert [item.id for item in first.items] == ["zz-a"]
        assert [item.id for item in second.items] == ["zz-c"]
        assert second.pagination.hasNext is False and second.pagination.totalItems == 2

    @pytest.mark.parametrize(("knowledge_limit", "parent", "parent_type"), [
        (limit_listing.APP_LIMIT, "kb-big", "app"),
        (limit_listing.MIXED_LIMIT, limit_listing.FOLDER, "folder"),
    ])
    async def test_a_listing_under_a_limit_reads_no_people(
        self, knowledge_limit: dict, parent: str, parent_type: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Scale: the Author options are looked up on demand (``GET /search/people``), never with a listing."""
        monkeypatch.setattr(knowledge_hub_router, "_validate_uuid_format", lambda *_: None)
        graph = self._graph()

        result = await limit_listing._nodes(graph, knowledge_limit, parent_id=parent, parent_type=parent_type, include="availableFilters")

        assert result.success is True, result.error
        _assert_no_people_read(graph)

    async def test_a_bad_id_carried_in_a_cursor_is_refused(self) -> None:
        graph = self._graph()
        first = await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, author_ids=PRIYA, limit=1)
        bounded = decode_bounded_cursor(first.pagination.nextCursor)
        forged = knowledge_hub_router.encode_bounded_cursor(
            bounded.mode, bounded.seen, bounded.position, {**bounded.params, "author_ids": "a b"}, bound=bounded.bound,
        )

        with pytest.raises(HTTPException) as refused:
            await limit_listing._nodes(graph, limit_listing.FOLDER_LIMIT, limit=1, cursor=forged)

        assert refused.value.status_code == 400


def _people(graph: MagicMock, orgs: dict[str, str]) -> None:
    """``get_nodes_by_field_in`` over users and person nodes: ``orgs`` maps each id that exists to its org."""

    async def by_ids(collection: str, _field: str, ids: list[str], **_: object) -> list[dict[str, Any]]:
        assert collection in (CollectionNames.USERS.value, CollectionNames.PEOPLE.value)
        return [{"_key": i, "orgId": orgs[i]} for i in ids if i in orgs]

    graph.get_nodes_by_field_in.side_effect = by_ids


def _service(graph: MagicMock) -> KnowledgeHubService:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"scopedJwtSecret": "s" * 32})
    return KnowledgeHubService(logger=MagicMock(), graph_provider=graph, config_service=config, excluded_app_ids=frozenset())


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.__name__)
class TestTheServiceOnEveryStore:
    CORPUS = {
        "app-1": [
            {**node("p1", "plan", record_type="FILE"), "authorIds": [PRIYA]},
            {**node("k1", "upload", record_type="FILE"), "authorIds": []},
            {**node("f1", "folder", "folder"), "authorIds": [PRIYA]},
        ],
    }

    def _graph(self, provider: type) -> MagicMock:
        graph = create_autospec(provider, instance=True)
        stub_listing(graph, USER_KEY, self.CORPUS)
        graph.get_hidden_app_ids.return_value = []
        graph.get_user_by_user_id.return_value = {"_key": USER_KEY, "email": "u@example.com"}
        _people(graph, {PRIYA: "org-1", MEI: "org-1", "foreign-1": "org-2"})
        return graph

    async def test_an_author_filter_searches_records_even_when_asked_to_browse(self, provider: type) -> None:
        """An Author filter lists the records of the whole subtree, whatever ``flattened`` says: a one-level browse decides
        its rows under scan bounds before the access check (review R1-1)."""
        graph = self._graph(provider)

        at_root = await _service(graph).get_nodes("user-1", "org-1", author_ids=[PRIYA], flattened=False)
        in_app = await _service(graph).get_nodes(
            "user-1", "org-1", parent_id="app-1", parent_type="app", author_ids=[PRIYA], flattened=False,
        )

        assert at_root.success is True and in_app.success is True, (at_root.error, in_app.error)
        assert root_listings(graph) == []
        pages = [call.kwargs for call in graph.get_knowledge_hub_connector_page_v3.await_args_list]
        assert pages and all(p["flatten"] is True and p["filters"]["author_ids"] == [PRIYA] for p in pages)
        assert [i.id for i in at_root.items] == ["p1"] and [i.id for i in in_app.items] == ["p1"]

    async def test_applied_echoes_the_ids_as_sent_whoever_they_name(self, provider: type) -> None:
        """The ids are echoed as sent: an id of a member, a removed member, a person known only through an unreadable
        or deleted record, another org's person and a made-up id are echoed alike, and the listing is the same either way:
        no lookup of the ids is made, so only the request decides the echo."""
        ids = [PRIYA, "removed-member", "person-of-unreadable-record", "person-of-deleted-record", "foreign-1", "made-up-1"]
        answers = []
        for known in ({PRIYA: "org-1", MEI: "org-1", "foreign-1": "org-2"}, {}):
            graph = self._graph(provider)
            _people(graph, known)
            answers.append(await _service(graph).get_nodes("user-1", "org-1", author_ids=list(ids)))
            graph.get_nodes_by_field_in.assert_not_awaited()

        for result in answers:
            assert result.success is True, result.error
            assert result.filters.applied.authorIds == ids
        first, second = answers
        assert [i.id for i in first.items] == [i.id for i in second.items]
        assert first.pagination.totalItems == second.pagination.totalItems
        assert first.filters.applied.model_dump() == second.filters.applied.model_dump()

    async def test_a_search_forwards_author_ids_and_flattens(self, provider: type) -> None:
        graph = self._graph(provider)

        result = await _service(graph).get_nodes("user-1", "org-1", author_ids=[PRIYA])

        assert result.success is True, result.error
        pages = [call.kwargs for call in graph.get_knowledge_hub_connector_page_v3.await_args_list]
        assert pages and all(p["filters"]["author_ids"] == [PRIYA] for p in pages)
        assert all(p["flatten"] is True for p in pages)
        assert [item.id for item in result.items] == ["p1"]
        assert result.filters.applied.authorIds == [PRIYA]

    async def test_the_service_cursor_carries_author_ids(self, provider: type) -> None:
        graph = self._graph(provider)
        corpus = {"app-1": [{**node(f"p{i}", f"plan {i}", record_type="FILE"), "authorIds": [PRIYA]} for i in range(3)]
                  + [{**node("k1", "upload", record_type="FILE"), "authorIds": []}]}
        stub_listing(graph, USER_KEY, corpus)
        service = _service(graph)

        seen: list[str] = []
        page = await service.get_nodes("user-1", "org-1", author_ids=[PRIYA], limit=1, sort_by="name", sort_order="asc")
        seen += [i.id for i in page.items]
        while page.pagination.nextCursor:
            page = await service.get_nodes("user-1", "org-1", limit=1, cursor=page.pagination.nextCursor)
            assert page.filters.applied.authorIds == [PRIYA]
            seen += [i.id for i in page.items]

        assert seen == ["p0", "p1", "p2"]


    async def test_a_modifier_filter_searches_forwards_and_echoes(self, provider: type) -> None:
        graph = self._graph(provider)
        corpus = {"app-1": [
            {**node("p1", "plan", record_type="FILE"), "authorIds": [PRIYA], "modifierIds": [MEI]},
            {**node("p2", "other", record_type="FILE"), "authorIds": [PRIYA], "modifierIds": [PRIYA]},
            {**node("f1", "folder", "folder"), "modifierIds": [MEI]},
        ]}
        stub_listing(graph, USER_KEY, corpus)

        only_modifier = await _service(graph).get_nodes("user-1", "org-1", modifier_ids=[MEI], flattened=False)
        both = await _service(graph).get_nodes("user-1", "org-1", author_ids=[PRIYA], modifier_ids=[PRIYA])
        neither = await _service(graph).get_nodes("user-1", "org-1", author_ids=[MEI], modifier_ids=[PRIYA])

        assert [i.id for i in only_modifier.items] == ["p1"]      # records only, and searched whatever ``flattened`` says
        assert only_modifier.filters.applied.modifierIds == [MEI] and only_modifier.filters.applied.authorIds is None
        assert [i.id for i in both.items] == ["p2"]
        assert both.filters.applied.authorIds == [PRIYA] and both.filters.applied.modifierIds == [PRIYA]
        assert neither.items == []
        pages = [call.kwargs for call in graph.get_knowledge_hub_connector_page_v3.await_args_list]
        assert pages and all(p["flatten"] is True for p in pages)
        assert {tuple(p["filters"].get("modifier_ids") or ()) for p in pages} >= {(MEI,), (PRIYA,)}

    async def test_the_service_cursor_carries_modifier_ids(self, provider: type) -> None:
        graph = self._graph(provider)
        corpus = {"app-1": [{**node(f"p{i}", f"plan {i}", record_type="FILE"), "modifierIds": [MEI]} for i in range(3)]
                  + [{**node("k1", "upload", record_type="FILE"), "modifierIds": []}]}
        stub_listing(graph, USER_KEY, corpus)
        service = _service(graph)

        seen: list[str] = []
        page = await service.get_nodes("user-1", "org-1", modifier_ids=[MEI], limit=1, sort_by="name", sort_order="asc")
        seen += [i.id for i in page.items]
        while page.pagination.nextCursor:
            page = await service.get_nodes("user-1", "org-1", limit=1, cursor=page.pagination.nextCursor)
            assert page.filters.applied.modifierIds == [MEI]
            seen += [i.id for i in page.items]

        assert seen == ["p0", "p1", "p2"]


PEOPLE_READS = ("find_named_nodes", "find_nodes_by_emails", "find_people_linked_to_records", "find_users", "find_people",
                "get_permitted_entity_records", "get_knowledge_hub_author_options", "get_knowledge_hub_author_links")


def _assert_no_people_read(graph: MagicMock) -> None:
    for name in PEOPLE_READS:
        method = getattr(graph, name, None)
        if method is not None:
            method.assert_not_called()


class TestNoAuthorOptionsWithAListing:
    """Scale: a listing never computes the Author options, with or without ``include=availableFilters``; the filter
    looks people up by name when it is opened (``GET /search/people``)."""

    def _graph(self) -> MagicMock:
        graph = create_autospec(Neo4jProvider, instance=True)
        stub_listing(graph, USER_KEY, {"app-1": [node("p1", "plan", record_type="FILE")]})
        graph.get_hidden_app_ids.return_value = []
        graph.get_user_by_user_id.return_value = {"_key": USER_KEY, "email": "u@example.com"}
        return graph

    @pytest.mark.parametrize("parent", [None, "app-1"])
    @pytest.mark.parametrize("include", [None, ["availableFilters"]])
    async def test_a_listing_reads_no_people(self, parent: str | None, include: list[str] | None) -> None:
        graph = self._graph()

        result = await _service(graph).get_nodes(
            "user-1", "org-1", parent_id=parent, parent_type="app" if parent else None, include=include,
        )

        assert result.success is True, result.error
        _assert_no_people_read(graph)
        if include:
            assert "authors" not in result.filters.available.model_dump()

    def test_the_provider_has_no_listing_options_read(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

        for name in ("get_knowledge_hub_author_options", "get_knowledge_hub_author_links"):
            assert not hasattr(IGraphDBProvider, name), name
