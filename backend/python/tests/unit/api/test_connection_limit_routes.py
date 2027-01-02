"""PP-7: every route a connected app reaches data through keeps to its limit.

The limit rides on the request user as ``knowledgeLimit`` (see
``app.api.middlewares.auth``). These call the handlers directly with a graph
whose ``check_access`` applies the scopes it is given, so what is checked is
the real ``outside_connection`` path, not a stub of it.
"""

import json
from collections.abc import Iterable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.actions.knowledge_graph.models import (
    LookupMatch,
    LookupResult,
    NavigationView,
    NodeRef,
    NodeRow,
)
from app.api.connection_limit import (
    ids_outside_connection,
    ids_outside_connection_on_restore,
    keep_path_inside_connection,
    refuse_outside_connection,
)
from app.api.routes.agent import _resolve_turn_filters
from app.api.routes.records import read_record_content
from app.api.routes.search import SearchQuery, search
from app.connectors.api.router import (
    download_file,
    get_record_by_id,
    get_record_content,
    knowledge_graph_lookup,
    knowledge_graph_navigate,
    stream_record,
)
from app.connectors.sources.localKB.api.knowledge_hub_router import _handle_get_nodes
from app.models.entities import RecordType
from app.modules.retrieval.selection_scope import (
    CONNECTION_LIMIT_TOO_LARGE_MESSAGE,
    CONNECTION_OUTSIDE_MESSAGE,
    NamedNode,
    SelectionScope,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.attachment_utils import keep_accessible_attachments
from tests.support.record_access import InMemoryRecordAccess


@pytest.fixture(autouse=True)
def _apps() -> None:
    """The apps the records here belong to, as the store holds them (the link rule reads each record's app)."""
    from app.models.entities import remember_app_types

    remember_app_types({"app-in": "KB"})

ROUTER = "app.connectors.api.router"
DEMO_CHECK = "app.modules.demo_data.access.is_hidden_demo_record"  # looked up there by refuse_hidden_demo_record

#: Each node the fake graph knows, with the app it lives in.
ROWS = {
    "app-in": {"id": "app-in"},
    "app-out": {"id": "app-out"},
    "rec-in": {"id": "rec-in", "connectorId": "app-in", "groupIds": []},
    "rec-out": {"id": "rec-out", "connectorId": "app-out", "groupIds": []},
}
LIMIT = {"apps": ["app-in"], "recordGroups": [], "records": []}


def _graph() -> AsyncMock:
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey-1"})

    async def check_access(
        user_key: str, org_id: str, *, node_ids: Iterable[str] = (),
        scopes: Iterable[SelectionScope] = (), **_: object,
    ) -> AccessCheck:
        ids = frozenset(i for i in node_ids if i in ROWS)
        return AccessCheck(
            node_ids=ids,
            node_ids_in_scope=frozenset(i for i in ids if all(s.admits(ROWS[i]) for s in scopes)),
        )

    graph.check_access = AsyncMock(side_effect=check_access)
    return graph


def _request(limit: dict | None = LIMIT, graph: AsyncMock | None = None) -> MagicMock:
    user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    if limit is not None:
        user.update(isOAuth=True, knowledgeLimit=limit)
    request = MagicMock()
    request.state.user = user
    request.app.state.graph_provider = graph
    request.app.container.redis_provider = AsyncMock(return_value=None)
    return request


class TestTheSharedCheck:
    @pytest.mark.asyncio
    async def test_a_request_without_a_limit_asks_the_graph_nothing(self) -> None:
        graph = _graph()
        assert await ids_outside_connection(_request(None), graph, "org-1", "user-1", ["rec-out"]) == set()
        graph.get_user_by_user_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_outside_the_limit_is_refused_with_its_reason(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await refuse_outside_connection(_request(), _graph(), "org-1", "user-1", "rec-out")
        assert exc.value.status_code == 403 and exc.value.detail == CONNECTION_OUTSIDE_MESSAGE
        await refuse_outside_connection(_request(), _graph(), "org-1", "user-1", "rec-in")

    @pytest.mark.asyncio
    async def test_a_limit_too_large_to_resolve_is_a_422_not_a_500(self) -> None:
        from app.modules.retrieval.selection_scope import SelectionTooLargeError

        with patch("app.api.connection_limit.outside_connection", AsyncMock(side_effect=SelectionTooLargeError)):
            with pytest.raises(HTTPException) as exc:
                await refuse_outside_connection(_request(), _graph(), "org-1", "user-1", "rec-in")
        assert exc.value.status_code == 422 and exc.value.detail == CONNECTION_LIMIT_TOO_LARGE_MESSAGE

    @pytest.mark.asyncio
    async def test_a_node_the_graph_does_not_know_is_outside(self) -> None:
        """Deleted, or never there: never treated as inside."""
        assert await ids_outside_connection(_request(), _graph(), "org-1", "user-1", ["gone"]) == {"gone"}


def _trashed(key: str, parent: str | None = None) -> dict:
    return {"record": {"_key": key}, "parentId": parent}


class TestRestoreInTheTrash:
    """A deleted node is never returned by check_access, so a restore judges a
    delete batch by where it sits."""

    @staticmethod
    async def _outside(trashed: list[dict], kb_id: str = "app-in", live_ids: list[str] | None = None,
                       limit: dict | None = LIMIT, graph: AsyncMock | None = None) -> set[str]:
        return await ids_outside_connection_on_restore(
            _request(limit), graph or _graph(), "org-1", "user-1", kb_id, live_ids or [], trashed,
        )

    @pytest.mark.asyncio
    async def test_a_file_from_a_collection_inside_the_limit_comes_back(self) -> None:
        assert await self._outside([_trashed("gone")]) == set()
        assert await self._outside([_trashed("gone")], kb_id="app-out") == {"gone"}

    @pytest.mark.asyncio
    async def test_a_batch_is_judged_by_the_live_folder_it_came_from(self) -> None:
        folder = [_trashed("dir"), _trashed("file", "dir")]
        assert await self._outside([{**folder[0], "parentId": "rec-in"}, folder[1]]) == set()
        assert await self._outside([{**folder[0], "parentId": "rec-out"}, folder[1]]) == {"dir", "file"}

    @pytest.mark.asyncio
    async def test_one_member_outside_the_limit_is_named_for_the_refusal(self) -> None:
        batch = [_trashed("a", "rec-in"), _trashed("b", "rec-out")]
        assert await self._outside(batch) == {"b"}

    @pytest.mark.asyncio
    async def test_a_limit_that_names_a_folder_in_the_trash_admits_what_was_deleted_with_it(self) -> None:
        graph = _graph()
        graph.get_selection_nodes = AsyncMock(return_value={
            "groups": [], "records": [{"id": "dir", "vrid": "", "connectorId": "app-in"}], "truncated": False,
        })
        limit = {"apps": [], "recordGroups": [], "records": ["dir"]}
        batch = [_trashed("dir", "rec-out"), _trashed("file", "dir")]
        assert await self._outside(batch, limit=limit, graph=graph) == set()
        assert await self._outside([_trashed("other", "rec-out")], limit=limit, graph=graph) == {"other"}

    @pytest.mark.asyncio
    async def test_a_live_id_is_checked_as_it_is_and_no_limit_asks_nothing(self) -> None:
        assert await self._outside([], live_ids=["rec-in", "rec-out"]) == {"rec-out"}
        graph = _graph()
        assert await self._outside([_trashed("gone")], limit=None, graph=graph) == set()
        graph.get_user_by_user_id.assert_not_awaited()


class TestRecordsById:
    @staticmethod
    def _graph_with_access() -> AsyncMock:
        graph = _graph()
        # The shared fake answers the record read; the limit's own check stays this file's stub (C-27 allows it).
        check_access = graph.check_access
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-in", "rec-out").serve(graph)
        graph.check_access = check_access
        graph.get_document = AsyncMock(return_value={"connectorId": "app-out", "_key": "org-1"})
        return graph

    @pytest.mark.asyncio
    async def test_record_metadata(self) -> None:
        request = _request()
        request.app.container.config_service.return_value = AsyncMock()
        with patch(DEMO_CHECK, AsyncMock(return_value=False)):
            with pytest.raises(HTTPException) as exc:
                await get_record_by_id("rec-out", request, graph_provider=self._graph_with_access())
            assert exc.value.status_code == 403
            assert await get_record_by_id("rec-in", request, graph_provider=self._graph_with_access())

    @pytest.mark.asyncio
    async def test_record_content_is_never_fetched_outside_the_limit(self) -> None:
        request = _request()
        request.app.container.config_service.return_value = AsyncMock()
        fetch = AsyncMock(return_value={"ok": True, "records": []})
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._fetch_multiple_records_impl", fetch):
            with pytest.raises(HTTPException) as exc:
                await get_record_content("rec-out", request, graph_provider=self._graph_with_access())
        assert exc.value.status_code == 403
        fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_streaming_a_file_outside_the_limit(self) -> None:
        graph = self._graph_with_access()
        graph.get_record_by_id = AsyncMock(return_value=SimpleNamespace(
            id="rec-out", org_id="org-1", connector_id="app-out", record_type=RecordType.FILE,
        ))
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._resolve_record_content_response", AsyncMock()) as serve:
            with pytest.raises(HTTPException) as exc:
                await stream_record(_request(), "rec-out", graph_provider=graph, config_service=AsyncMock())
        assert exc.value.status_code == 403
        serve.assert_not_awaited()

    async def _follow_link(self, request: MagicMock, record_id: str, serve: AsyncMock, *, hidden_demo: bool = False) -> object:
        """Follow a valid signed link to ``record_id``, minted for user-1."""
        graph = self._graph_with_access()
        graph.get_document = AsyncMock(return_value={"_key": "org-1", "type": "DRIVE"})
        graph.get_record_by_id = AsyncMock(return_value=SimpleNamespace(
            id=record_id, org_id="org-1", connector_id=ROWS[record_id]["connectorId"], record_type=RecordType.FILE,
        ))
        handler = MagicMock()
        handler.validate_token.return_value = SimpleNamespace(
            user_id="user-1", record_id=record_id, additional_claims={"org_id": "org-1"},
        )
        with patch(DEMO_CHECK, AsyncMock(return_value=hidden_demo)), \
             patch(f"{ROUTER}._resolve_record_content_response", serve):
            return await download_file(
                request, "org-1", record_id, "drive", "link-token", signed_url_handler=handler, graph_provider=graph,
            )

    @pytest.mark.asyncio
    async def test_a_signed_link_to_a_file_outside_the_limit_is_refused(self) -> None:
        """The limit may have been narrowed after the link was minted."""
        serve = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await self._follow_link(_request(), "rec-out", serve)
        assert exc.value.status_code == 403 and exc.value.detail == CONNECTION_OUTSIDE_MESSAGE
        serve.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("limit", "record_id"), [(LIMIT, "rec-in"), (None, "rec-out")])
    async def test_a_signed_link_inside_the_limit_or_without_one_is_served(
        self, limit: dict | None, record_id: str,
    ) -> None:
        serve = AsyncMock(return_value="content")
        assert await self._follow_link(_request(limit), record_id, serve) == "content"

    @pytest.mark.asyncio
    async def test_a_signed_link_followed_by_the_indexing_service_is_served(self) -> None:
        request = _request(None)
        request.state.user = {"orgId": "org-1", "token_type": "scoped", "scopes": ["connector:signedUrl"]}
        serve = AsyncMock(return_value="content")
        assert await self._follow_link(request, "rec-out", serve) == "content"

    @pytest.mark.asyncio
    async def test_a_signed_link_to_a_switched_off_demo_record_outside_the_limit_is_still_a_404(self) -> None:
        serve = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await self._follow_link(_request(), "rec-out", serve, hidden_demo=True)
        assert exc.value.status_code == 404
        serve.assert_not_awaited()

    @staticmethod
    def _reader_request(graph: AsyncMock) -> MagicMock:
        request = _request(graph=graph)
        request.app.container.graph_provider = AsyncMock(return_value=graph)
        request.app.container.blob_store = AsyncMock(return_value=MagicMock())
        return request

    @pytest.mark.asyncio
    async def test_a_budgeted_read_outside_the_limit_is_refused_before_any_fetch(self) -> None:
        graph = self._graph_with_access()
        fetch = AsyncMock(return_value={"ok": True, "records": []})
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch("app.api.routes.records._fetch_multiple_records_impl", fetch):
            with pytest.raises(HTTPException) as exc:
                await read_record_content("rec-out", self._reader_request(graph), mode="record", query=None,
                                          start_block=None, start_record=0, max_chars=40_000, extract=False)
        assert exc.value.status_code == 403 and exc.value.detail == CONNECTION_OUTSIDE_MESSAGE
        fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_switched_off_demo_record_outside_the_limit_is_still_a_404(self) -> None:
        graph = self._graph_with_access()
        with patch(DEMO_CHECK, AsyncMock(return_value=True)):
            with pytest.raises(HTTPException) as exc:
                await read_record_content("rec-out", self._reader_request(graph), mode="record", query=None,
                                          start_block=None, start_record=0, max_chars=40_000, extract=False)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_a_thread_read_is_bounded_to_the_limit(self) -> None:
        """The reader filters replies, so its note, summaries and skipped ids
        name nothing outside the limit either."""
        from app.agents.actions.knowledge_graph.ops.scope import ids_within_scope

        graph = self._graph_with_access()
        fetch = AsyncMock(return_value={"ok": True, "records": []})
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch("app.api.routes.records._resolve_thread_record_group", AsyncMock(return_value={"id": "t"})), \
             patch("app.api.routes.records._fetch_thread_records_impl", fetch), \
             patch("app.api.routes.records.read_thread", AsyncMock(return_value={"content": ""})):
            await read_record_content("rec-in", self._reader_request(graph), mode="thread", query=None,
                                      start_block=None, start_record=0, max_chars=40_000, extract=False)
        state = fetch.call_args.kwargs["scope_state"]
        assert await ids_within_scope(state, graph, "ukey-1", "org-1", ["rec-in", "rec-out"]) == {"rec-in"}


class TestBrowsing:
    @staticmethod
    async def _navigate(request: MagicMock, graph: AsyncMock, node_id: str | None = None,
                        view: NavigationView | None = None, apps: list[str] | None = None,
                        navigator: MagicMock | None = None) -> dict:
        catalog = MagicMock(connector_ids=MagicMock(return_value=apps or ["app-in", "app-out"]), connectors=[])
        with patch(f"{ROUTER}.ConnectorCatalog.build", AsyncMock(return_value=catalog)), \
             patch(f"{ROUTER}.GraphNavigator", navigator or MagicMock()) as patched:
            patched.return_value.navigate = AsyncMock(return_value=view or NavigationView(
                current=None, breadcrumbs=[], related=[], pagination=None, web_url=None,
                indexing_status=None, connector=None,
                rows=[
                    NodeRow(id=i, name=i, node_type="app", sub_type=None, is_record=False,
                            has_children=True, detail=None)
                    for i in ("app-in", "app-out")
                ],
            ))
            return await knowledge_graph_navigate(
                request=request, graph_provider=graph, node_id=node_id, page=1, limit=50, depth=1,
                node_types=None, created_after=None, created_before=None,
                modified_after=None, modified_before=None, cursor=None,
            )

    @pytest.mark.asyncio
    async def test_the_root_lists_only_what_is_shared(self) -> None:
        result = await self._navigate(_request(), _graph())
        assert [row["id"] for row in result["rows"]] == ["app-in"]
        assert "app-out" not in result["text"]

    @pytest.mark.asyncio
    async def test_the_root_is_bounded_before_paging(self) -> None:
        """Rows outside the limit never fill a page, so no page comes back empty."""
        navigator = MagicMock()
        await self._navigate(_request(), _graph(), navigator=navigator)
        assert navigator.return_value.navigate.call_args.kwargs["connector_ids"] == ["app-in"]
        await self._navigate(_request(None), _graph(), navigator=navigator)
        assert navigator.return_value.navigate.call_args.kwargs["connector_ids"] is None

    @pytest.mark.asyncio
    async def test_a_root_with_no_app_inside_the_limit_is_empty(self) -> None:
        navigator = MagicMock()
        unreachable = {"apps": ["app-gone"], "recordGroups": [], "records": []}
        result = await self._navigate(_request(unreachable), _graph(), navigator=navigator)
        assert result["rows"] == []
        navigator.return_value.navigate.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_root_lists_a_collection_the_limit_names(self) -> None:
        """The real catalog leaves collections out (filter options skip type KB),
        so a limit naming only a collection must still reach it at the root."""
        graph = _graph()
        graph.get_knowledge_hub_filter_options = AsyncMock(
            return_value={"apps": [{"id": "app-out", "name": "Drive", "type": "DRIVE"}]},
        )
        with patch(f"{ROUTER}.GraphNavigator") as navigator:
            navigator.return_value.navigate = AsyncMock(return_value=NavigationView(
                current=None, breadcrumbs=[], related=[], pagination=None, web_url=None,
                indexing_status=None, connector=None,
                rows=[NodeRow(id="rec-in", name="rec-in", node_type="record", sub_type=None,
                              is_record=True, has_children=False, detail=None)],
            ))
            result = await knowledge_graph_navigate(
                request=_request(), graph_provider=graph, node_id=None, page=1, limit=50, depth=1,
                node_types=None, created_after=None, created_before=None,
                modified_after=None, modified_before=None, cursor=None,
            )
        assert navigator.return_value.navigate.call_args.kwargs["connector_ids"] == ["app-in"]
        assert [row["id"] for row in result["rows"]] == ["rec-in"]

    @pytest.mark.asyncio
    async def test_opening_a_node_outside_the_limit_is_refused(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await self._navigate(_request(), _graph(), node_id="app-out")
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_the_path_above_a_shared_node_names_only_what_is_shared(self) -> None:
        crumbs = [NodeRef(id=i, name=f"name-{i}", node_type="app", sub_type=None, is_record=False)
                  for i in ("app-out", "app-in")]
        view = NavigationView(current=None, breadcrumbs=crumbs, rows=[], related=[], pagination=None,
                              web_url=None, indexing_status=None, connector=None)
        result = await self._navigate(_request(), _graph(), node_id="rec-in", view=view)
        assert [crumb["id"] for crumb in result["breadcrumbs"]] == ["app-in"]
        assert "name-app-out" not in result["text"]

    @pytest.mark.asyncio
    async def test_without_a_limit_the_listing_is_untouched(self) -> None:
        result = await self._navigate(_request(None), _graph())
        assert [row["id"] for row in result["rows"]] == ["app-in", "app-out"]

    @pytest.mark.asyncio
    async def test_lookup_answers_a_record_outside_the_limit_as_not_found(self) -> None:
        catalog = MagicMock(connector_ids=MagicMock(return_value=["app-in", "app-out"]),
                            is_empty=MagicMock(return_value=False), connectors=[])
        matches = [
            LookupMatch(id=i, name=i, record_type="FILE", connector_name="KB", web_url=None,
                        indexing_status="COMPLETED", identifier_used=f"ref-{i}")
            for i in ("rec-in", "rec-out")
        ]
        with patch(f"{ROUTER}.ConnectorCatalog.build", AsyncMock(return_value=catalog)), \
             patch(f"{ROUTER}.RecordResolver") as resolver:
            resolver.return_value.resolve_many = AsyncMock(return_value=LookupResult(
                matches=matches, ambiguous=True, not_found_identifiers=[],
            ))
            result = await knowledge_graph_lookup(
                request=_request(), graph_provider=_graph(),
                identifiers=["ref-rec-in", "ref-rec-out"], connector_name=None,
            )
        assert [m["id"] for m in result["matches"]] == ["rec-in"]
        assert result["not_found_identifiers"] == ["ref-rec-out"]
        assert result["ambiguous"] is False

    @pytest.mark.asyncio
    async def test_the_knowledge_hub_hides_nodes_and_refuses_parents_outside_the_limit(self) -> None:
        graph = _graph()
        service = AsyncMock()
        service.get_nodes = AsyncMock(return_value=SimpleNamespace(
            success=True, error=None, errorCode=None, typed_records={"rec-out": {}, "rec-in": {}},
            items=[SimpleNamespace(id=i, parentId=None, parent=None) for i in ("rec-in", "rec-out")],
            breadcrumbs=None, parentNode=None,
        ))
        kwargs = {
            "parent_type": None, "only_containers": False, "page": 1, "limit": 50, "sort_by": "updatedAt",
            "sort_order": "desc", "q": None, "node_types": None, "record_types": None, "origins": None,
            "connector_ids": None, "indexing_status": None, "created_at": None, "updated_at": None, "size": None,
            "flattened": True, "include": None,
        }
        result = await _handle_get_nodes(
            request=_request(graph=graph), knowledge_hub_service=service, parent_id=None, **kwargs,
        )
        assert [item.id for item in result.items] == ["rec-in"]
        assert list(result.typed_records) == ["rec-in"]

        outside_parent = "6f1c2b9e-0000-4000-8000-000000000000"
        with pytest.raises(HTTPException) as exc:
            await _handle_get_nodes(
                request=_request(graph=graph), knowledge_hub_service=service,
                parent_id=outside_parent, **kwargs,
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("connector", "hide", "expected"), [
        ("ONEDRIVE", False, "/record/rec-od"),
        ("DROPBOX", False, "/record/rec-od"),
        ("CONFLUENCE", True, None),
        ("CONFLUENCE", False, "https://x.example/Secret%20Folder/a.docx"),
    ])
    async def test_the_limited_root_answers_a_named_files_link_as_the_reader_may_see_it(
        self, connector: str, hide: bool, expected: str | None,
    ) -> None:
        """A stored OneDrive or Dropbox link spells the folders above the file, which the limit does not open: the
        limited root gives the record's own page, and a hidden link stays hidden."""
        stored = "https://x.example/Secret%20Folder/a.docx"
        node = NamedNode(key="records", id="rec-od", doc={
            "recordName": "a.docx", "recordType": "FILE", "connectorName": connector, "webUrl": stored,
            "hideWeburl": hide, "connectorId": "app-named",
        })
        graph = _graph()
        # The record's app, of the type its name names: the link rule reads the app from the store.
        graph.get_document = AsyncMock(side_effect=lambda key, coll, *a, **k: {"_key": key, "type": connector}
                                       if (key, coll) == ("app-named", "apps") else None)
        limit = {"apps": [], "recordGroups": [], "records": ["rec-od"]}
        catalog = MagicMock(connector_ids=MagicMock(return_value=[]), connectors=[])
        with patch(f"{ROUTER}.ConnectorCatalog.build", AsyncMock(return_value=catalog)), \
             patch(f"{ROUTER}.named_inside_connection", AsyncMock(return_value=[node])):
            result = await knowledge_graph_navigate(
                request=_request(limit), graph_provider=graph, node_id=None, page=1, limit=50, depth=1,
                node_types=None, created_after=None, created_before=None,
                modified_after=None, modified_before=None, cursor=None,
            )
        assert [row["web_url"] for row in result["rows"]] == [expected]
        if expected != stored:
            assert "Secret" not in result["text"] and "x.example" not in result["text"]


class TestSearchRoute:
    @staticmethod
    async def _search(request, filters) -> dict:
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value={"searchResults": [], "status_code": 200})
        request.app.container.logger.return_value = MagicMock()
        chain = MagicMock(ainvoke=AsyncMock(return_value=""))
        with patch("app.api.routes.search.setup_query_transformation", return_value=(chain, chain)), \
             patch("app.api.routes.search.resolve_llm_for_search", AsyncMock(return_value=MagicMock())):
            await search(request=request, body=SearchQuery(query="q", filters=filters),
                         retrieval_service=retrieval, graph_provider=MagicMock())
        return retrieval.search_with_filters.call_args.kwargs["filter_groups"]

    @pytest.mark.asyncio
    async def test_a_limited_search_runs_inside_the_limit(self) -> None:
        sent = await self._search(_request(), {})
        assert sent["apps"] == ["app-in"] and sent["connectionApps"] == ["app-in"] and sent["strictScope"]

    @pytest.mark.asyncio
    async def test_a_client_sent_bound_is_dropped_and_cannot_widen(self) -> None:
        sent = await self._search(_request(), {"kb": ["app-out"], "connectionApps": ["app-out"],
                                               "allowedApps": ["app-out"]})
        assert sent["connectionApps"] == ["app-in"] and "allowedApps" not in sent
        assert sent["kb"] == ["app-out"]  # the pick stays; the bound drops every hit outside the limit

    @pytest.mark.asyncio
    async def test_an_unlimited_search_drops_client_sent_bounds_only(self) -> None:
        sent = await self._search(_request(None), {"apps": ["a"], "connectionApps": ["x"]})
        assert sent == {"apps": ["a"]}


class TestKnowledgeBaseRoutes:
    @staticmethod
    def _path_request(limit=LIMIT, **path_params) -> MagicMock:
        request = _request(limit, graph=_graph())
        request.path_params = path_params
        return request

    @pytest.mark.asyncio
    async def test_a_knowledge_base_folder_or_record_outside_the_limit_is_refused_by_id(self) -> None:
        for params in ({"kb_id": "app-out"}, {"kb_id": "app-in", "folder_id": "rec-out"}, {"record_id": "rec-out"},
                       {"record_group_id": "rec-out"}):
            with pytest.raises(HTTPException) as exc:
                await keep_path_inside_connection(self._path_request(**params))
            assert exc.value.status_code == 403, params
        await keep_path_inside_connection(self._path_request(kb_id="app-in", record_id="rec-in"))

    @pytest.mark.asyncio
    async def test_routes_without_ids_and_unlimited_tokens_pass_untouched(self) -> None:
        await keep_path_inside_connection(self._path_request())
        request = self._path_request(None, kb_id="app-out")
        await keep_path_inside_connection(request)
        request.app.state.graph_provider.get_user_by_user_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_only_limit_reaches_its_folder_through_its_collection(self) -> None:
        limit = {"apps": [], "recordGroups": [], "records": ["rec-in"]}
        graph = _graph()
        graph.get_selection_nodes = AsyncMock(return_value={
            "groups": [], "records": [{"id": "rec-in", "vrid": "", "connectorId": "app-in"}], "truncated": False,
        })

        def request(**params) -> MagicMock:
            req = _request(limit, graph=graph)
            req.path_params = params
            return req

        graph.get_document = AsyncMock(return_value={"connectorId": "app-in"})
        await keep_path_inside_connection(request(kb_id="app-in", folder_id="rec-in"))
        for params in ({"kb_id": "app-in"}, {"kb_id": "app-in", "folder_id": "rec-out"}):
            with pytest.raises(HTTPException):
                await keep_path_inside_connection(request(**params))
        graph.get_document = AsyncMock(return_value={"connectorId": "another-kb"})
        with pytest.raises(HTTPException):
            await keep_path_inside_connection(request(kb_id="app-in", folder_id="rec-in"))

    @pytest.mark.asyncio
    async def test_a_move_lands_only_inside_the_limit(self) -> None:
        from app.connectors.sources.localKB.api.kb_router import move_record

        async def move(new_parent_id: str | None) -> AsyncMock:
            request = _request(graph=_graph())
            request.json = AsyncMock(return_value={"newParentId": new_parent_id})
            service = AsyncMock()
            service.move_record = AsyncMock(return_value={"success": True})
            await move_record("app-in", "rec-in", request, kb_service=service)
            return service.move_record

        (await move("rec-in")).assert_awaited_once()
        (await move(None)).assert_awaited_once()
        for outside in ("rec-out", "app-out"):
            with pytest.raises(HTTPException) as exc:
                await move(outside)
            assert exc.value.status_code == 403
        limit = {"apps": [], "recordGroups": [], "records": ["rec-in"]}
        graph = _graph()
        graph.get_selection_nodes = AsyncMock(return_value={
            "groups": [], "records": [{"id": "rec-in", "vrid": "", "connectorId": "app-in"}], "truncated": False,
        })
        request = _request(limit, graph=graph)
        request.json = AsyncMock(return_value={"newParentId": None})
        service = AsyncMock()
        with pytest.raises(HTTPException):
            await move_record("app-in", "rec-in", request, kb_service=service)
        service.move_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_restore_is_left_to_the_restore_itself(self) -> None:
        request = self._path_request(record_id="rec-out")
        request.scope = {"route": SimpleNamespace(path="/api/v1/kb/record/{record_id}/restore")}
        await keep_path_inside_connection(request)

    def test_every_knowledge_base_route_carries_the_check(self) -> None:
        from app.connectors.sources.localKB.api.kb_router import kb_router

        for route in kb_router.routes:
            calls = [d.dependency for d in route.dependencies]
            assert keep_path_inside_connection in calls, route.path

    @pytest.mark.asyncio
    async def test_the_knowledge_base_list_hides_what_is_not_shared(self) -> None:
        from app.connectors.sources.localKB.api.kb_router import (
            list_user_knowledge_bases,
        )

        service = AsyncMock()
        service.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [{"id": "app-in"}, {"id": "app-out"}], "pagination": {}, "filters": {},
        })
        result = await list_user_knowledge_bases(
            request=_request(graph=_graph()), page=1, limit=20, search=None, permissions=None,
            sort_by="name", sort_order="asc", kb_service=service,
        )
        assert [kb["id"] for kb in result["knowledgeBases"]] == ["app-in"]

    def test_record_delete_and_reindex_carry_the_check(self) -> None:
        from app.connectors.api.router import router

        guarded = {
            (route.path, method)
            for route in router.routes
            for method in getattr(route, "methods", ())
            if keep_path_inside_connection in [d.dependency for d in route.dependencies]
        }
        assert ("/api/v1/records/{record_id}", "DELETE") in guarded
        assert ("/api/v1/records/{record_id}/reindex", "POST") in guarded
        assert ("/api/v1/record-groups/{record_group_id}/reindex", "POST") in guarded


class TestChatTurns:
    @pytest.mark.asyncio
    async def test_an_attached_record_outside_the_limit_is_dropped_and_an_upload_kept(self) -> None:
        graph = _graph()
        access = graph.check_access.side_effect

        async def check_access(user_key: str, org_id: str, **kwargs: object) -> AccessCheck:
            if kwargs.get("virtual_record_ids"):
                return AccessCheck(records_by_vrid={"v-in": "rec-in", "v-out": "rec-out", "v-up": "upload"})
            return await access(user_key, org_id, **kwargs)

        graph.check_access = AsyncMock(side_effect=check_access)
        graph.get_nodes_by_field_in = AsyncMock(return_value=[
            {"id": "upload", "orgId": "org-1", "origin": "UPLOAD", "connectorId": "attachments_org-1"},
        ])
        attachments = [{"virtualRecordId": v} for v in ("v-in", "v-out", "v-up")]
        history = [{"attachments": [{"virtualRecordId": "v-out"}]}]
        kept, kept_history = await keep_accessible_attachments(
            graph, org_id="org-1", user_id="user-1", is_service_account=False, attachments=attachments,
            previous_conversations=history, logger=MagicMock(), connection_sources=LIMIT,
        )
        assert [a["recordId"] for a in kept] == ["rec-in", "upload"]
        assert kept_history == [{"attachments": []}]

    @pytest.mark.asyncio
    async def test_a_universal_agent_turn_with_no_pick_is_prepared_inside_the_limit(self) -> None:
        prepare = AsyncMock(return_value={"prepared": True})
        with patch("app.api.routes.agent.prepare_turn_scope", prepare):
            filters = await _resolve_turn_filters(
                agent_id="agentIdPlaceholder", agent_knowledge=[], requested_filters={},
                graph_provider=_graph(), caller_user_id="user-1", org_id="org-1", logger=MagicMock(),
                connection_sources={"apps": [], "recordGroups": [], "records": ["rec-in"]},
            )
        assert filters == {"prepared": True}
        assert prepare.call_args.kwargs["connection_sources"]["records"] == ["rec-in"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("strict", "apps"), [(True, []), (False, ["app-in"])])
    async def test_a_project_turn_left_with_no_source_keeps_its_empty_pick_under_the_limit(
        self, strict: bool, apps: list[str],
    ) -> None:
        # A project chat whose scope came to nothing: the app's limit only bounds the pick, it never fills it.
        filters = await _resolve_turn_filters(
            agent_id="agentIdPlaceholder", agent_knowledge=[], requested_filters={"apps": [], "kb": []},
            graph_provider=_graph(), caller_user_id="user-1", org_id="org-1", logger=MagicMock(),
            connection_sources={"apps": ["app-in"], "recordGroups": [], "records": []}, strict=strict,
        )
        assert filters["apps"] == apps
        assert filters["connectionApps"] == ["app-in"]


#: A file in a folder of app-in; a limit naming only the file leaves the folder out.
FILE_LIMIT = {"apps": [], "recordGroups": [], "records": ["rec-in"]}
FOLDER_LIMIT = {"apps": [], "recordGroups": [], "records": ["folder-in"]}


def _graph_under(limit: dict, *, folder_source_id: str = "ext-folder") -> AsyncMock:
    graph = _graph()
    ROWS.setdefault("folder-in", {"id": "folder-in", "connectorId": "app-in", "groupIds": []})
    below = {"rec-in": ["rec-in"], "folder-in": ["folder-in", "rec-in"]}
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": [
        {"id": i, "vrid": "", "connectorId": "app-in"} for named in limit["records"] for i in below.get(named, [])
    ]})
    # Above the file, for the reader's own check (app.api.record_parents): its folder, then its app. user-1 reads both.
    graph.get_record_parent_adjacency = AsyncMock(return_value={
        "nodes": {"rec-in": {"id": "rec-in", "type": "record", "name": "budget.xlsx"},
                  "folder-in": {"id": "folder-in", "type": "record", "name": "Q3"},
                  "app-in": {"id": "app-in", "type": "app", "name": "Finance"}},
        "parents": {"rec-in": [{"parent_id": "folder-in", "parent_type": "record", "via": "nodeRelations"}],
                    "folder-in": [{"parent_id": "app-in", "parent_type": "app", "via": "belongsTo"}]},
    })
    # The parent's source id, read from the folder record itself (a collection folder's is its own id).
    graph.get_records_by_record_ids = AsyncMock(return_value=[{"_key": "folder-in", "externalRecordId": folder_source_id}])
    return graph


def _file_doc() -> dict:
    return {
        "_key": "rec-in", "recordName": "budget.xlsx", "connectorId": "app-in", "connectorName": "KB",
        "recordGroupId": "app-in", "externalGroupId": "ext-collection",
        "parentNodeId": "folder-in", "externalParentId": "ext-folder", "rootRecordGroupId": None,
    }


def _readable(
    graph: AsyncMock, record: dict | None = None, *, knowledge_base: dict | None = None, folder: dict | None = None,
) -> AsyncMock:
    """user-1 owns ``rec-in`` (``record`` its stored document) in the shared fake, which answers the record's
    access and details read; the limit's own check (``check_access``) stays this file's stub."""
    check_access = graph.check_access
    access = InMemoryRecordAccess().user("user-1", "org-1").record("rec-in", "org-1", **(record or {}))
    access.grant("rec-in", user="user-1", role="OWNER").place("rec-in", knowledge_base=knowledge_base, folder=folder)
    access.serve(graph)
    graph.check_access = check_access
    return graph


class TestParentsOutsideTheLimit:
    """A file the limit names can sit in a folder the limit leaves out: the
    file is returned and that folder is not named."""

    @staticmethod
    async def _search(limit: dict | None) -> tuple[dict, AsyncMock]:
        graph = _graph_under(limit or FILE_LIMIT)
        doc = _file_doc()
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value={
            "searchResults": [{"metadata": {"recordId": "rec-in"}}], "records": [doc],
            "virtual_to_record_map": {"v-in": doc}, "status_code": 200,
        })
        request = _request(limit)
        request.app.container.logger.return_value = MagicMock()
        chain = MagicMock(ainvoke=AsyncMock(return_value=""))
        with patch("app.api.routes.search.setup_query_transformation", return_value=(chain, chain)), \
             patch("app.api.routes.search.resolve_llm_for_search", AsyncMock(return_value=MagicMock())):
            response = await search(request=request, body=SearchQuery(query="q"),
                                    retrieval_service=retrieval, graph_provider=graph)
        return json.loads(response.body), graph

    @pytest.mark.asyncio
    async def test_a_search_hit_named_alone_does_not_name_its_folder(self) -> None:
        body, _ = await self._search(FILE_LIMIT)

        (record,) = body["records"]
        assert record["parentNodeId"] is None and record["externalParentId"] is None
        assert record["recordGroupId"] is None and record["externalGroupId"] is None
        assert body["virtual_to_record_map"]["v-in"]["parentNodeId"] is None
        assert "folder-in" not in json.dumps(body) and "ext-folder" not in json.dumps(body)

    @pytest.mark.asyncio
    async def test_a_search_hit_in_a_named_folder_keeps_its_folder(self) -> None:
        body, _ = await self._search(FOLDER_LIMIT)

        (record,) = body["records"]
        assert record["parentNodeId"] == "folder-in" and record["externalParentId"] == "ext-folder"
        assert record["recordGroupId"] is None  # the collection is only partly shared

    @staticmethod
    async def _search_with_paths(limit: dict | None) -> dict:
        graph = _graph_under(limit if limit and limit.get("records") else FILE_LIMIT)
        doc = {**_file_doc(), "filePath": "src/billing/secret/a.py",
               "fileRecord": {"path": "/Finance/Board/budget.xlsx", "webUrl": "https://files.example/b"}}
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value={
            "searchResults": [{"metadata": {"recordId": "rec-in"}}], "records": [doc],
            "virtual_to_record_map": {"v-in": doc}, "status_code": 200,
        })
        request = _request(limit)
        request.app.container.logger.return_value = MagicMock()
        chain = MagicMock(ainvoke=AsyncMock(return_value=""))
        with patch("app.api.routes.search.setup_query_transformation", return_value=(chain, chain)), \
             patch("app.api.routes.search.resolve_llm_for_search", AsyncMock(return_value=MagicMock())):
            response = await search(request=request, body=SearchQuery(query="q"),
                                    retrieval_service=retrieval, graph_provider=graph)
        return json.loads(response.body)

    @pytest.mark.asyncio
    async def test_a_narrow_limits_search_names_no_source_path(self) -> None:
        body = await self._search_with_paths(FILE_LIMIT)

        (record,) = body["records"]
        assert record["filePath"] is None and record["fileRecord"]["path"] is None
        assert record["fileRecord"]["webUrl"] == "https://files.example/b"
        assert "secret" not in json.dumps(body) and "Board" not in json.dumps(body)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, LIMIT])
    async def test_a_search_keeps_source_paths_without_a_limit_or_under_a_whole_app_one(self, limit) -> None:
        body = await self._search_with_paths(limit)

        (record,) = body["records"]
        assert record["filePath"] == "src/billing/secret/a.py"
        assert record["fileRecord"]["path"] == "/Finance/Board/budget.xlsx"

    @pytest.mark.asyncio
    async def test_an_unlimited_search_is_unchanged(self) -> None:
        body, graph = await self._search(None)

        assert body["records"] == [_file_doc()]
        # Only the reader's own check runs, which this reader passes: no limit's scope is asked.
        assert all(not c.kwargs.get("scopes") for c in graph.check_access.await_args_list)

    @staticmethod
    async def _details(limit: dict | None) -> dict:
        graph = _readable(
            _graph_under(limit or FILE_LIMIT), _file_doc(),
            knowledge_base={"id": "app-in", "name": "Finance", "orgId": "org-1"},
            folder={"id": "folder-in", "name": "Q3"},
        )
        graph.get_document = AsyncMock(return_value={"connectorId": "app-in", "_key": "rec-in"})
        request = _request(limit)
        request.app.container.config_service.return_value = AsyncMock()
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._stage_states_of", AsyncMock(return_value=None)):
            return await get_record_by_id("rec-in", request, graph_provider=graph)

    @pytest.mark.asyncio
    async def test_record_details_of_a_file_named_alone_name_no_folder(self) -> None:
        details = await self._details(FILE_LIMIT)

        assert details["folder"] is None and details["knowledgeBase"] is None
        assert details["record"]["parentNodeId"] is None and details["record"]["recordName"] == "budget.xlsx"

    @pytest.mark.asyncio
    async def test_record_details_in_a_named_folder_keep_the_folder(self) -> None:
        details = await self._details(FOLDER_LIMIT)

        assert details["folder"] == {"id": "folder-in", "name": "Q3"}
        assert details["record"]["parentNodeId"] == "folder-in"

    @pytest.mark.asyncio
    async def test_unlimited_record_details_are_unchanged(self) -> None:
        details = await self._details(None)

        assert details["folder"]["id"] == "folder-in" and details["knowledgeBase"]["id"] == "app-in"
        assert details["record"].items() >= _file_doc().items()


SOURCE_PATH = "/Finance/Q3/budget.xlsx"


class TestSourcePathsUnderALimit:
    """A file's path in its source names every folder above it. A limit that
    covers the file's whole app keeps it; any narrower limit does not."""

    @staticmethod
    async def _details(limit: dict | None, record: dict | None = None, *, under_app: bool = False) -> dict:
        graph = _readable(
            _graph_under(limit if limit and limit.get("records") else FILE_LIMIT),
            record or {**_file_doc(), "fileRecord": {
                "path": SOURCE_PATH, "webUrl": "https://files.example/budget.xlsx", "extension": "xlsx",
            }},
        )
        if under_app:
            graph.get_record_parent_adjacency = AsyncMock(return_value={
                "nodes": {"rec-in": {"id": "rec-in", "type": "record", "name": "budget.xlsx"},
                          "app-in": {"id": "app-in", "type": "app", "name": "Finance"}},
                "parents": {"rec-in": [{"parent_id": "app-in", "parent_type": "app", "via": "belongsTo"}]},
            })
        graph.get_document = AsyncMock(return_value={"connectorId": "app-in", "_key": "rec-in"})
        request = _request(limit)
        request.app.container.config_service.return_value = AsyncMock()
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._stage_states_of", AsyncMock(return_value=None)):
            return await get_record_by_id("rec-in", request, graph_provider=graph)

    @pytest.mark.asyncio
    async def test_record_details_under_a_file_limit_hide_the_path_and_keep_the_web_url(self) -> None:
        details = await self._details(FILE_LIMIT)

        file_record = details["record"]["fileRecord"]
        assert file_record["path"] is None
        assert file_record["webUrl"] == "https://files.example/budget.xlsx" and file_record["extension"] == "xlsx"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, LIMIT])
    async def test_record_details_keep_the_path_without_a_limit_or_under_a_whole_app_limit(self, limit) -> None:
        details = await self._details(limit)

        assert details["record"]["fileRecord"]["path"] == SOURCE_PATH

    @pytest.mark.asyncio
    async def test_a_source_parent_with_no_parent_node_is_hidden_whatever_the_limit(self) -> None:
        # The stored source parent names no node on the reader's trail (the file sits right under its app): the
        # parent fields come from that trail, so it is never named.
        record = {"_key": "rec-in", "connectorId": "app-in", "externalParentId": "ext-folder", "parentNodeId": None}

        for limit in (FILE_LIMIT, LIMIT, None):
            details = await self._details(limit, dict(record), under_app=True)
            assert details["record"]["externalParentId"] is None, limit

    @staticmethod
    async def _folder_children(limit: dict | None) -> dict:
        from app.connectors.sources.localKB.api.kb_router import get_folder_children

        service = MagicMock()
        service.get_folder_children = AsyncMock(return_value={
            "success": True,
            "container": {"id": "folder-in", "name": "Q3", "path": "/Finance/Q3", "type": "folder"},
            "folders": [{"id": "sub", "name": "Drafts", "path": "/Finance/Q3/Drafts"}],
            "records": [{"id": "rec-in", "fileRecord": {"path": SOURCE_PATH, "webUrl": "https://f/b"}}],
        })
        return await get_folder_children("app-in", "folder-in", _request(limit), kb_service=service)

    @pytest.mark.asyncio
    async def test_a_folder_listing_under_a_folder_limit_names_no_path(self) -> None:
        listed = await self._folder_children(FOLDER_LIMIT)

        assert listed["container"]["path"] is None and listed["folders"][0]["path"] is None
        assert listed["records"][0]["fileRecord"] == {"path": None, "webUrl": "https://f/b"}
        assert listed["container"]["name"] == "Q3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, LIMIT])
    async def test_a_folder_listing_keeps_paths_without_a_limit_or_under_a_whole_app_limit(self, limit) -> None:
        listed = await self._folder_children(limit)

        assert listed["container"]["path"] == "/Finance/Q3"
        assert listed["records"][0]["fileRecord"]["path"] == SOURCE_PATH


def _collection_file(store: str) -> dict:
    """A collection file in a folder, as each store returns it. Its folder is
    named by the source parent, the folder's own id, with no parent node set:
    Arango returns the empty parent keys as null, and Neo4j, which stores no
    null property, leaves them out."""
    doc = {"_key": "rec-in", "recordName": "budget.xlsx", "connectorId": "app-in",
           "externalGroupId": "app-in", "externalParentId": "folder-in"}
    if store == "arango":
        doc.update(recordGroupId=None, rootRecordGroupId=None, parentNodeId=None)
    return doc


STORES = ["neo4j", "arango"]


class TestCollectionFilesWithNoParentNode:
    @staticmethod
    async def _search(limit: dict | None, store: str) -> dict:
        graph = _graph_under(limit if limit and limit.get("records") else FILE_LIMIT, folder_source_id="folder-in")
        doc = _collection_file(store)
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value={
            "searchResults": [{"metadata": {"recordId": "rec-in"}}], "records": [doc],
            "virtual_to_record_map": {"v-in": doc}, "status_code": 200,
        })
        request = _request(limit)
        request.app.container.logger.return_value = MagicMock()
        chain = MagicMock(ainvoke=AsyncMock(return_value=""))
        with patch("app.api.routes.search.setup_query_transformation", return_value=(chain, chain)), \
             patch("app.api.routes.search.resolve_llm_for_search", AsyncMock(return_value=MagicMock())):
            response = await search(request=request, body=SearchQuery(query="q"),
                                    retrieval_service=retrieval, graph_provider=graph)
        return json.loads(response.body)

    @staticmethod
    async def _details(limit: dict | None, store: str) -> dict:
        graph = _readable(
            _graph_under(limit if limit and limit.get("records") else FILE_LIMIT, folder_source_id="folder-in"),
            _collection_file(store),
        )
        graph.get_document = AsyncMock(return_value={"connectorId": "app-in", "_key": "rec-in"})
        request = _request(limit)
        request.app.container.config_service.return_value = AsyncMock()
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._stage_states_of", AsyncMock(return_value=None)):
            return await get_record_by_id("rec-in", request, graph_provider=graph)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store", STORES)
    async def test_a_search_hit_named_alone_does_not_name_its_folder(self, store) -> None:
        body = await self._search(FILE_LIMIT, store)

        assert body["records"][0]["externalParentId"] is None
        assert body["virtual_to_record_map"]["v-in"]["externalParentId"] is None
        assert "folder-in" not in json.dumps(body)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store", STORES)
    async def test_record_details_of_a_file_named_alone_name_no_folder(self, store) -> None:
        details = await self._details(FILE_LIMIT, store)

        assert details["record"]["externalParentId"] is None
        assert "folder-in" not in json.dumps(details)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store", STORES)
    @pytest.mark.parametrize("limit", [FOLDER_LIMIT, LIMIT, None])
    async def test_a_folder_the_limit_shares_stays_named(self, limit, store) -> None:
        body = await self._search(limit, store)
        details = await self._details(limit, store)

        assert body["records"][0]["externalParentId"] == "folder-in"
        assert details["record"]["externalParentId"] == "folder-in"


class TestWhatAReadNamesBesideTheRecord:
    """Every read by id hands the connection's limit to what it names beside
    the record (links, related tables, source parent, live ticket fields)."""

    @staticmethod
    def _graph_with_access() -> AsyncMock:
        graph = _readable(_graph())
        graph.get_document = AsyncMock(return_value={"connectorId": "app-in", "_key": "rec-in"})
        return graph

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, FILE_LIMIT])
    async def test_the_record_content_route(self, limit) -> None:
        request = _request(limit)
        request.app.container.config_service.return_value = AsyncMock()
        fetch = AsyncMock(return_value={"ok": True, "records": [{"id": "rec-in"}]})
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch(f"{ROUTER}._fetch_multiple_records_impl", fetch), \
             patch(f"{ROUTER}.record_to_text", return_value="text"):
            await get_record_content("rec-in", request, graph_provider=_graph_under(FILE_LIMIT) if limit else _graph())
        assert fetch.await_args.kwargs["connection_sources"] == limit

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, FILE_LIMIT])
    async def test_the_budgeted_read_route(self, limit) -> None:
        graph = _readable(_graph_under(FILE_LIMIT))
        graph.get_document = AsyncMock(return_value={"connectorId": "app-in", "_key": "rec-in"})
        request = _request(limit, graph=graph)
        request.app.container.graph_provider = AsyncMock(return_value=graph)
        request.app.container.blob_store = AsyncMock(return_value=MagicMock())
        fetch = AsyncMock(return_value={"ok": True, "records": [{"id": "rec-in"}]})
        with patch(DEMO_CHECK, AsyncMock(return_value=False)), \
             patch("app.api.routes.records._fetch_multiple_records_impl", fetch), \
             patch("app.api.routes.records.read_record", AsyncMock(return_value={"content": ""})):
            await read_record_content("rec-in", request, mode="record", query=None,
                                      start_block=None, start_record=0, max_chars=40_000, extract=False)
        assert fetch.await_args.kwargs["connection_sources"] == limit

    @staticmethod
    def _block() -> str:
        return "Record ID: rec-in\nName: budget.xlsx\nExternal Parent ID: ext-folder\n* Linked Record ID: rec-out"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("limit", "shown"), [(FILE_LIMIT, False), (FOLDER_LIMIT, True), (None, True)])
    async def test_navigate_names_a_source_parent_only_inside_the_limit(self, limit, shown) -> None:
        graph = _graph_under(limit or FILE_LIMIT)
        graph.get_records_by_record_ids = AsyncMock(return_value=[{"id": "rec-in", "parentNodeId": "folder-in"}])
        view = NavigationView(
            current=NodeRef(id="rec-in", name="budget.xlsx", node_type="record", sub_type=None, is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None,
            connector=None, context_block=self._block(),
        )
        result = await TestBrowsing._navigate(_request(limit), graph, node_id="rec-in", view=view)

        assert ("ext-folder" in result["context_block"]) is shown
        assert ("ext-folder" in result["text"]) is shown
        assert ("rec-out" in result["context_block"]) is (limit is None)
        if limit is None:
            graph.get_records_by_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lookup_names_no_source_parent_outside_the_limit(self) -> None:
        graph = _graph_under(FILE_LIMIT)
        graph.get_records_by_record_ids = AsyncMock(return_value=[{"id": "rec-in", "parentNodeId": "folder-in"}])
        catalog = MagicMock(connector_ids=MagicMock(return_value=["app-in"]),
                            is_empty=MagicMock(return_value=False), connectors=[])
        match = LookupMatch(id="rec-in", name="budget.xlsx", record_type="FILE", connector_name="KB", web_url=None,
                            indexing_status="COMPLETED", identifier_used="ref", context_block=self._block())
        with patch(f"{ROUTER}.ConnectorCatalog.build", AsyncMock(return_value=catalog)), \
             patch(f"{ROUTER}.RecordResolver") as resolver:
            resolver.return_value.resolve_many = AsyncMock(return_value=LookupResult(
                matches=[match], ambiguous=False, not_found_identifiers=[],
            ))
            result = await knowledge_graph_lookup(
                request=_request(FILE_LIMIT), graph_provider=graph, identifiers=["ref"], connector_name=None,
            )
        assert "ext-folder" not in result["matches"][0]["context_block"] and "ext-folder" not in result["text"]
        assert "rec-out" not in result["text"]


class TestACollectionUpdateResponse:
    """The answer to an update names nothing of the collection the limit leaves out."""

    @staticmethod
    async def _response(limit: dict | None) -> dict:
        from app.connectors.sources.localKB.api.kb_router import (
            _keep_update_inside_connection,
        )

        response = {
            "updatedRecord": {**_file_doc(), "fileRecord": {"path": SOURCE_PATH}},
            "kb": {"id": "app-in", "name": "Finance", "folders": [
                {"id": "folder-in", "name": "Q3"}, {"id": "rec-out", "name": "Board"},
            ]},
        }
        graph = _graph_under(limit if limit and limit.get("records") else FILE_LIMIT)
        await _keep_update_inside_connection(_request(limit, graph=graph), response, "app-in")
        return response

    @pytest.mark.asyncio
    async def test_a_file_limit_hides_the_collection_its_folder_and_path(self) -> None:
        response = await self._response(FILE_LIMIT)

        assert response["kb"] == {}
        assert response["updatedRecord"]["parentNodeId"] is None
        assert response["updatedRecord"]["fileRecord"]["path"] is None

    @pytest.mark.asyncio
    async def test_a_folder_limit_keeps_only_its_folder(self) -> None:
        response = await self._response(FOLDER_LIMIT)

        assert response["kb"] == {}  # the collection itself is only partly shared

    @pytest.mark.asyncio
    async def test_a_whole_collection_limit_keeps_folders_inside_it(self) -> None:
        response = await self._response(LIMIT)

        assert [f["id"] for f in response["kb"]["folders"]] == ["folder-in"]
        assert response["updatedRecord"]["fileRecord"]["path"] == SOURCE_PATH

    @pytest.mark.asyncio
    async def test_an_unlimited_update_is_unchanged(self) -> None:
        response = await self._response(None)

        assert len(response["kb"]["folders"]) == 2 and response["updatedRecord"] == {
            **_file_doc(), "fileRecord": {"path": SOURCE_PATH},
        }


class TestReviewFindingsOnTheRelatedStack:
    """Rows under an opened node, a whole-app limit's blocks, and an update
    whose limit check fails."""

    @staticmethod
    def _row(summary: str) -> NodeRow:
        return NodeRow(id="rec-in", name="link", node_type="record", sub_type="LINK", is_record=True,
                       has_children=False, detail=None, context_summary=summary)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("limit", "shown"), [(FOLDER_LIMIT, False), (None, True)])
    async def test_a_row_summary_names_no_linked_record_outside_the_limit(self, limit, shown) -> None:
        graph = _graph_under(FOLDER_LIMIT)
        graph.get_records_by_record_ids = AsyncMock(return_value=[{"id": "rec-in", "connectorId": "app-in"}])
        view = NavigationView(
            current=NodeRef(id="folder-in", name="Q3", node_type="folder", sub_type=None, is_record=True),
            breadcrumbs=[], related=[], pagination=None, web_url=None, indexing_status=None, connector=None,
            rows=[self._row("URL: https://x, Linked Record ID: rec-out")],
        )
        result = await TestBrowsing._navigate(_request(limit), graph, node_id="folder-in", view=view)

        (row,) = result["rows"]
        assert ("rec-out" in row["context_summary"]) is shown and ("rec-out" in result["text"]) is shown
        assert "URL: https://x" in row["context_summary"]

    @pytest.mark.asyncio
    async def test_a_whole_app_limit_keeps_a_blocks_path_and_source_parent(self) -> None:
        graph = _graph()
        graph.get_records_by_record_ids = AsyncMock(return_value=[{"id": "rec-in", "connectorId": "app-in"}])
        block = "Record ID: rec-in\nName: a.py\nExternal Parent ID: ext-dir\nPath: src/billing/a.py"
        view = NavigationView(
            current=NodeRef(id="rec-in", name="a.py", node_type="record", sub_type=None, is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None, web_url=None, indexing_status=None,
            connector=None, context_block=block,
        )
        result = await TestBrowsing._navigate(_request(LIMIT), graph, node_id="rec-in", view=view)

        assert result["context_block"] == block

    @staticmethod
    async def _update(limit: dict | None, graph: AsyncMock) -> dict:
        from app.connectors.sources.localKB.api.kb_router import update_record

        request = _request(limit, graph=graph)
        request.json = AsyncMock(return_value={"updates": {"recordName": "budget.xlsx"}})
        request.app.container.logger.return_value = MagicMock()
        service = MagicMock()
        service.update_record = AsyncMock(return_value={"success": True, "updatedRecord": _file_doc()})
        return await update_record("rec-in", request, kb_service=service, kafka_service=MagicMock())

    @pytest.mark.asyncio
    async def test_an_update_whose_limit_check_fails_names_nothing_above_the_record(self) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )

        graph = _graph_under(FILE_LIMIT)
        graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "app-in", "kb_name": "Finance"})
        graph.get_user_kb_permission = AsyncMock(return_value="OWNER")
        graph.get_knowledge_base = AsyncMock(return_value={"id": "app-in", "name": "Finance", "folders": []})
        graph.get_knowledge_hub_parent_node = AsyncMock(return_value=None)
        graph.check_access = AsyncMock(side_effect=PermissionVerificationUnavailableError("graph down"))

        response = await self._update(FILE_LIMIT, graph)

        record = response["updatedRecord"]
        assert response["kb"] == {} and record["recordName"] == "budget.xlsx"
        for field in ("parentNodeId", "externalParentId", "recordGroupId", "externalGroupId"):
            assert record[field] is None, field
        assert response["userPermission"] is None   # unknown, not "NONE": that reads as a revoked permission

    @pytest.mark.asyncio
    async def test_an_unlimited_update_whose_enrichment_fails_is_unchanged(self) -> None:
        graph = _graph_under(FILE_LIMIT)     # the reader's trail: the file's folder, then its app
        graph._get_kb_context_for_record = AsyncMock(side_effect=RuntimeError("graph down"))

        response = await self._update(None, graph)

        assert response["updatedRecord"] == _file_doc()


class TestKnowledgeSearchRoutes:
    """The knowledge-search routes: a token limited to connection A
    never gets a record of connection B, however the request names it."""

    VRIDS = {"v-in": "rec-in", "v-out": "rec-out"}

    @staticmethod
    def _search_graph() -> AsyncMock:
        """A graph that finds both records readable and applies the scopes it is given."""
        from app.services.graph_db.interface.graph_db_provider import (
            AccessibleContainers,
        )

        graph = _graph()
        graph.get_org_apps = AsyncMock(return_value=[{"_key": "app-in"}, {"_key": "app-out"}])
        graph.get_accessible_containers = AsyncMock(
            return_value=AccessibleContainers(app_ids=frozenset({"app-in", "app-out"})),
        )

        async def readable(vrids, user_id, org_id, *, scopes=(), scope_connector_ids=None, **_: object) -> dict:
            return {
                v: TestKnowledgeSearchRoutes.VRIDS[v] for v in vrids
                if v in TestKnowledgeSearchRoutes.VRIDS
                and all(s.admits(ROWS[TestKnowledgeSearchRoutes.VRIDS[v]]) for s in scopes)
                and (scope_connector_ids is None or ROWS[TestKnowledgeSearchRoutes.VRIDS[v]]["connectorId"] in scope_connector_ids)
            }

        graph.filter_accessible_virtual_record_ids = AsyncMock(side_effect=readable)
        graph.get_records_by_record_ids = AsyncMock(side_effect=lambda record_ids, org_id: [
            {"_key": r, "recordName": f"{r}.txt", "recordType": "FILE", "connectorName": "DRIVE",
             "connectorId": ROWS[r]["connectorId"], "virtualRecordId": r.replace("rec", "v"),
             "origin": "CONNECTOR", "indexingStatus": "COMPLETED", "version": 0}
            for r in record_ids
        ])
        return graph

    @staticmethod
    async def _grep(limit: dict | None, **body: object) -> tuple[dict, list[dict]]:
        """The grep answer, and the filters the scan was given. The scan finds
        both records whatever it is told, so what the answer keeps is the
        route's own bound."""
        from app.api.routes import knowledge_search as ks
        from app.core.org_context import OrgContext, bind

        seen: list[dict] = []

        async def scan(**kwargs: dict) -> list[dict]:
            seen.append(kwargs["filters"])
            if "app-out" in [*(kwargs["filters"].get("apps") or []), *(kwargs["filters"].get("kb") or [])]:
                # Scanning the connection outside the limit is observable: it is big, or slow.
                kwargs["coverage"].stop("some records were not read in time (app-out)")
            for v in TestKnowledgeSearchRoutes.VRIDS:
                kwargs["found"][v] = {"virtual_record_id": v, "match_count": "1", "match_preview": "m"}
            return list(kwargs["found"].values())

        retrieval = MagicMock()
        retrieval.blob_store.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [
            {"index": 0, "data": "marker", "code_metadata": None}]}})
        retrieval.blob_store.get_document_ids_by_virtual_record_ids = AsyncMock(return_value={})
        body.setdefault("pattern", "marker")
        with bind(OrgContext("org-1", "user-1", "user", "jwt", "req-1")), \
             patch.object(ks, "run_pattern_match_with_llm_grep", scan), \
             patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
             patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
            response = await ks.grep(
                _request(limit), ks.GrepQuery(**body), retrieval, TestKnowledgeSearchRoutes._search_graph(),
            )
        return json.loads(response.body), seen

    @staticmethod
    def _ids(answer: dict) -> set[str]:
        return {r["recordId"] for r in answer["records"]}

    @pytest.mark.asyncio
    async def test_grep_with_a_limited_token_returns_only_records_inside_it(self) -> None:
        answer, seen = await self._grep(LIMIT)
        assert self._ids(answer) == {"rec-in"}
        assert seen[0]["connectionApps"] == ["app-in"] and seen[0]["strictScope"] is True

    @pytest.mark.asyncio
    async def test_grep_naming_a_connection_outside_the_limit_returns_nothing(self) -> None:
        answer, _ = await self._grep(LIMIT, filters={"apps": ["app-out"]})
        assert answer["records"] == [] and answer["totalRecords"] == 0

    @pytest.mark.asyncio
    async def test_grep_naming_both_connections_still_stays_inside_the_limit(self) -> None:
        answer, _ = await self._grep(LIMIT, filters={"apps": ["app-in", "app-out"]})
        assert self._ids(answer) == {"rec-in"}

    @pytest.mark.asyncio
    async def test_grep_with_a_limit_that_resolves_to_nothing_reaches_nothing_not_everything(self) -> None:
        answer, _ = await self._grep({"apps": [], "recordGroups": [], "records": []})
        assert answer["records"] == []

    @pytest.mark.asyncio
    async def test_grep_cannot_be_widened_by_a_client_sent_bound(self) -> None:
        answer, seen = await self._grep(LIMIT, filters={"connectionApps": ["app-out"]})
        assert self._ids(answer) == {"rec-in"}
        assert seen[0]["connectionApps"] == ["app-in"]

    @pytest.mark.asyncio
    async def test_grep_without_a_limit_is_unchanged(self) -> None:
        answer, seen = await self._grep(None)
        assert self._ids(answer) == {"rec-in", "rec-out"}
        assert "connectionApps" not in seen[0] and "strictScope" not in seen[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [LIMIT, None])
    async def test_the_entity_routes_bind_the_limit_into_the_state_they_search_with(self, limit: dict | None) -> None:
        from app.api.routes import knowledge_search as ks
        from app.core.org_context import OrgContext, bind
        from app.services.featureflag.platform_settings import KnowledgeGraphFlags

        off = KnowledgeGraphFlags(tools=False, people_and_companies=False, named_entities=False)
        with bind(OrgContext("org-1", "user-1", "user", "jwt", "req-1")), \
             patch("app.api.routes.chatbot.load_entity_vector_store", AsyncMock(return_value=MagicMock())), \
             patch("app.agents.agent_loop.knowledge_graph_policy.knowledge_graph_flags", AsyncMock(return_value=off)):
            state = await ks._entity_state(_request(limit), _graph())
        filters = state["filters"]
        if limit is None:
            assert "connectionApps" not in filters
        else:
            assert filters["connectionApps"] == ["app-in"] and filters["strictScope"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["apps", "kb"])
    async def test_naming_a_connection_outside_the_limit_answers_as_a_name_that_does_not_exist(self, key: str) -> None:
        """Out of the limit means out of the scan, so its existence and state show nowhere."""
        outside, seen = await self._grep(LIMIT, filters={key: ["app-out"]})
        unknown, _ = await self._grep(LIMIT, filters={key: ["app-nonexistent"]})
        assert outside == unknown
        assert all("app-out" not in [*(f.get("apps") or []), *(f.get("kb") or [])] for f in seen)

    @pytest.mark.asyncio
    async def test_naming_a_connection_the_limit_reaches_only_in_part_is_still_scanned(self) -> None:
        """A limit naming a folder inside app-in reaches app-in, so naming app-in is not dropped."""
        partial = {"apps": [], "recordGroups": ["g-in"], "records": []}
        from app.modules.retrieval.selection_scope import SelectionScope

        with patch("app.api.routes.knowledge_search.connection_apps",
                   AsyncMock(return_value=(frozenset(), frozenset({"app-in"})))), \
             patch("app.modules.retrieval.selection_scope.connection_bound_scope",
                   AsyncMock(return_value=SelectionScope(groups={"g-in": "app-in"}))):
            _, seen = await self._grep(partial, filters={"apps": ["app-in", "app-out"]})
        assert seen and seen[0]["apps"] == ["app-in"]


class TestGrepUnderALimitBelowAppLevel:
    """A limit that names only a folder or a file reaches records of an app it
    does not name whole. The scan must still run on that app, and what it finds
    is cut to the folder or file: never its sibling files, never another app."""

    ROWS = {
        "app-in": {"id": "app-in"}, "app-out": {"id": "app-out"},
        "g-in": {"id": "g-in", "connectorId": "app-in"},
        "g-sib": {"id": "g-sib", "connectorId": "app-in"},
        "g-out": {"id": "g-out", "connectorId": "app-out"},
        "rec-in": {"id": "rec-in", "connectorId": "app-in", "groupIds": ["g-in"]},
        "rec-sib": {"id": "rec-sib", "connectorId": "app-in", "groupIds": ["g-sib"]},
        "rec-out": {"id": "rec-out", "connectorId": "app-out", "groupIds": ["g-out"]},
    }
    VRIDS = {"v-in": "rec-in", "v-sib": "rec-sib", "v-out": "rec-out"}
    GROUP_APP = {"g-in": "app-in", "g-sib": "app-in", "g-out": "app-out"}
    FOLDER = {"apps": [], "recordGroups": ["g-in"], "records": []}
    FILE = {"apps": [], "recordGroups": [], "records": ["rec-in"]}

    @classmethod
    def _graph(cls) -> AsyncMock:
        from app.services.graph_db.interface.graph_db_provider import (
            AccessibleContainers,
        )

        graph = TestKnowledgeSearchRoutes._search_graph()
        graph.get_org_apps = AsyncMock(return_value=[{"_key": "app-in"}, {"_key": "app-out"}])
        graph.get_accessible_containers = AsyncMock(
            return_value=AccessibleContainers(app_ids=frozenset({"app-in", "app-out"})),
        )
        graph.get_nodes_by_field_in = AsyncMock(return_value=[])

        async def check_access(user_key, org_id, *, node_ids=(), scopes=(), **_) -> AccessCheck:
            ids = frozenset(i for i in node_ids if i in cls.ROWS)
            return AccessCheck(
                node_ids=ids,
                node_ids_in_scope=frozenset(i for i in ids if all(s.admits(cls.ROWS[i]) for s in scopes)),
            )

        async def selection_nodes(org_id, *, group_ids=(), record_ids=(), exact_record_ids=(), limit=0) -> dict:
            return {
                "groups": [{"id": g, "connectorId": cls.GROUP_APP[g]} for g in group_ids if g in cls.GROUP_APP],
                "records": [{"id": r, "vrid": v, "connectorId": cls.ROWS[r]["connectorId"]}
                            for v, r in cls.VRIDS.items() if r in record_ids],
            }

        async def readable(vrids, user_id, org_id, *, scopes=(), scope_connector_ids=None, **_) -> dict:
            return {
                v: cls.VRIDS[v] for v in vrids
                if v in cls.VRIDS and all(s.admits(cls.ROWS[cls.VRIDS[v]]) for s in scopes)
                and (scope_connector_ids is None or cls.ROWS[cls.VRIDS[v]]["connectorId"] in scope_connector_ids)
            }

        graph.check_access = AsyncMock(side_effect=check_access)
        graph.get_selection_nodes = AsyncMock(side_effect=selection_nodes)
        graph.filter_accessible_virtual_record_ids = AsyncMock(side_effect=readable)
        graph.get_records_by_record_ids = AsyncMock(side_effect=lambda record_ids, org_id: [
            {"_key": r, "recordName": f"{r}.txt", "recordType": "FILE", "connectorName": "DRIVE",
             "connectorId": cls.ROWS[r]["connectorId"], "virtualRecordId": r.replace("rec", "v"),
             "origin": "CONNECTOR", "indexingStatus": "COMPLETED", "version": 0}
            for r in record_ids
        ])
        return graph

    @classmethod
    async def _grep(cls, limit: dict | None, **body: object) -> tuple[set[str], list[list[str]]]:
        """The record ids the answer keeps, and the apps each scan ran on. The
        scan resolves its apps as the real one does, and finds a record in
        every app it runs on."""
        from app.api.routes import knowledge_search as ks
        from app.core.org_context import OrgContext, bind
        from app.modules.retrieval import selection_scope
        from app.utils.pattern_match import resolve_connector_ids_for_search

        selection_scope._memo.clear()
        graph = cls._graph()
        ran: list[list[str]] = []

        async def scan(**kwargs: dict) -> list[dict]:
            apps = await resolve_connector_ids_for_search(graph, "org-1", kwargs["filters"])
            ran.append(sorted(apps))
            for v, r in cls.VRIDS.items():
                if cls.ROWS[r]["connectorId"] in apps:
                    kwargs["found"][v] = {"virtual_record_id": v, "match_count": "1", "match_preview": "m"}
            return list(kwargs["found"].values())

        retrieval = MagicMock()
        retrieval.blob_store.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [
            {"index": 0, "data": "marker", "code_metadata": None}]}})
        retrieval.blob_store.get_document_ids_by_virtual_record_ids = AsyncMock(return_value={})
        body.setdefault("pattern", "marker")
        with bind(OrgContext("org-1", "user-1", "user", "jwt", "req-1")), \
             patch.object(ks, "run_pattern_match_with_llm_grep", scan), \
             patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
             patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
            response = await ks.grep(_request(limit), ks.GrepQuery(**body), retrieval, graph)
        return {r["recordId"] for r in json.loads(response.body)["records"]}, ran

    @pytest.mark.asyncio
    async def test_a_folder_only_limit_finds_the_record_in_the_folder_and_not_its_sibling(self) -> None:
        found, ran = await self._grep(self.FOLDER)
        assert found == {"rec-in"}
        assert ran == [["app-in"]]

    @pytest.mark.asyncio
    async def test_a_folder_only_limit_with_the_folder_named_in_the_request(self) -> None:
        found, ran = await self._grep(self.FOLDER, filters={"recordGroups": ["g-in"]})
        assert found == {"rec-in"}
        assert ran == [["app-in"]]

    @pytest.mark.asyncio
    async def test_a_file_only_limit_finds_the_file_and_not_its_sibling(self) -> None:
        found, ran = await self._grep(self.FILE)
        assert found == {"rec-in"}
        assert ran == [["app-in"]]

    @pytest.mark.asyncio
    async def test_a_file_only_limit_with_the_file_named_in_the_request(self) -> None:
        found, ran = await self._grep(self.FILE, filters={"records": ["rec-in"]})
        assert found == {"rec-in"}
        assert ran == [["app-in"]]

    @pytest.mark.asyncio
    async def test_naming_a_sibling_folder_outside_the_limit_finds_nothing(self) -> None:
        found, _ = await self._grep(self.FOLDER, filters={"recordGroups": ["g-sib"]})
        assert found == set()

    @pytest.mark.asyncio
    async def test_naming_a_folder_of_another_app_neither_finds_nor_scans_it(self) -> None:
        found, ran = await self._grep(self.FOLDER, filters={"recordGroups": ["g-out"]})
        assert found == set()
        assert all("app-out" not in apps for apps in ran)

    @pytest.mark.asyncio
    async def test_naming_the_other_app_beside_a_folder_limit_is_not_scanned(self) -> None:
        found, ran = await self._grep(self.FOLDER, filters={"apps": ["app-out"]})
        assert found == set()
        assert all("app-out" not in apps for apps in ran)

    @pytest.mark.asyncio
    async def test_an_unlimited_token_is_unchanged(self) -> None:
        found, ran = await self._grep(None)
        assert found == {"rec-in", "rec-sib", "rec-out"}
        assert ran == [["app-in", "app-out"]]


class TestTheUpdateAnswerUnderALimit:
    """PUT /knowledgeBase/record/:id: the reader's own answer is worked out before the limit on the enriched path and
    on both fallbacks, so a file-only limit names no folder it leaves out; with no limit, a reader of the folder keeps
    it."""

    @staticmethod
    async def _update(limit: dict | None, path: str) -> dict:
        from app.connectors.sources.localKB.api.kb_router import update_record

        graph = _graph_under(FILE_LIMIT)
        if path == "enriched":
            graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "app-in", "kb_name": "Finance"})
            graph.get_user_kb_permission = AsyncMock(return_value="OWNER")
            graph.get_knowledge_base = AsyncMock(return_value={"id": "app-in", "name": "Finance", "folders": []})
            graph.get_knowledge_hub_parent_node = AsyncMock(return_value=None)
        elif path == "no-kb-context":
            graph._get_kb_context_for_record = AsyncMock(return_value=None)
        else:
            graph._get_kb_context_for_record = AsyncMock(side_effect=RuntimeError("graph down"))
        request = _request(limit, graph=graph)
        request.json = AsyncMock(return_value={"updates": {"recordName": "budget.xlsx"}})
        request.app.container.logger.return_value = MagicMock()
        service = MagicMock()
        service.update_record = AsyncMock(return_value={"success": True, "updatedRecord": _file_doc()})
        return await update_record("rec-in", request, kb_service=service, kafka_service=MagicMock())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["enriched", "no-kb-context", "enrichment-fails"])
    async def test_a_file_only_limit_names_no_folder_in_the_update_answer(self, path: str) -> None:
        response = await self._update(FILE_LIMIT, path)
        text = json.dumps(response, default=str)
        assert "folder-in" not in text and "ext-folder" not in text, (path, response["updatedRecord"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["enriched", "no-kb-context", "enrichment-fails"])
    async def test_without_a_limit_the_reader_keeps_the_folder_they_read(self, path: str) -> None:
        response = await self._update(None, path)
        assert response["updatedRecord"]["parentNodeId"] == "folder-in", (path, response["updatedRecord"])
