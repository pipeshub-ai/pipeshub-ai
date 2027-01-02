"""``entity_ids`` accept the record groups the model was handed this turn.

Besides the ids ``search_entities`` returned, a record group the conversation
is limited to, or one ``navigate`` showed, scopes ``search`` and
``search_timeline``. Every one still goes through the permission-checked
resolver; an id from anywhere else is refused, as an invalid call.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.tools.base import ToolOutput
from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents.actions.knowledge_graph.knowledge_graph import (
    KnowledgeGraph,
    _failed_if_error,
)
from app.agents.actions.knowledge_graph.ops import entity_records, timeline
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_INDEX_CACHE_KEY,
    RECORD_SCOPED_ENTITY_CACHE_KEY,
    remember_record_groups,
)
from app.agents.actions.knowledge_graph.ops.entity_records import EntitySearchScope
from app.agents.actions.knowledge_graph.ops.search import (
    SELECTION_IS_THE_SCOPE_NOTE,
    UNKNOWN_ENTITY_IDS_MESSAGE,
    execute_search,
)
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from tests.unit.agents.actions.knowledge_graph.test_search import (
    _RENDER_PATCHES,
    _found,
)
from tests.unit.agents.actions.knowledge_graph.test_search import (
    _state as _search_state,
)
from tests.unit.agents.actions.knowledge_graph.test_timeline import (
    _THREE_MONTHS,
    _Corpus,
    _run,
    _state,
)

_SEARCH = "app.agents.actions.knowledge_graph.ops.search"
_SPAN = {"start": "2026-03-01", "end": "2026-05-31"}


def _selected(corpus: _Corpus, *groups: str, apps: tuple[str, ...] = ()) -> dict[str, Any]:
    return _state(corpus, filters={"apps": list(apps), "kb": [], "recordGroups": list(groups)})


def _scope(*vrids: str) -> EntitySearchScope:
    return EntitySearchScope(virtual_ids=list(vrids), truncated=False)


class TestTimeline:
    @pytest.mark.asyncio
    async def test_the_whole_selection_named_searches_through_the_selection(self) -> None:
        """The reported case: the one selected project, passed as entity_ids."""
        corpus = _Corpus(_THREE_MONTHS)
        resolver = AsyncMock(side_effect=AssertionError("the selection filter covers it"))
        with patch.object(timeline, "resolve_entity_virtual_ids", resolver):
            text = await _run(corpus, _selected(corpus, "grp-sel"), entity_ids=["grp-sel"], **_SPAN)

        assert isinstance(text, str) and "apr yyy" in text
        assert SELECTION_IS_THE_SCOPE_NOTE in text
        assert corpus.calls and all(c["filter_groups"]["recordGroups"] == ["grp-sel"] for c in corpus.calls)
        assert all(c["virtual_record_ids_from_tool"] is None for c in corpus.calls)

    @pytest.mark.asyncio
    async def test_one_of_several_selected_groups_scopes_through_the_resolver(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        resolver = AsyncMock(return_value=_scope("apr"))
        with patch.object(timeline, "resolve_entity_virtual_ids", resolver):
            text = await _run(corpus, _selected(corpus, "grp-a", "grp-b"), entity_ids=["grp-a"], **_SPAN)

        assert isinstance(text, str) and "apr yyy" in text
        assert resolver.await_args.args[1] == [("grp-a", "record_group")]
        assert all(c["virtual_record_ids_from_tool"] == ["apr"] for c in corpus.calls)

    @pytest.mark.asyncio
    async def test_a_group_selected_beside_a_whole_app_still_narrows_to_the_group(self) -> None:
        """Dropping entity_ids here would widen the search to the whole app."""
        corpus = _Corpus(_THREE_MONTHS)
        resolver = AsyncMock(return_value=_scope("apr"))
        with patch.object(timeline, "resolve_entity_virtual_ids", resolver):
            text = await _run(corpus, _selected(corpus, "grp-a", apps=("slack-1",)), entity_ids=["grp-a"], **_SPAN)

        assert SELECTION_IS_THE_SCOPE_NOTE not in text
        assert all(c["virtual_record_ids_from_tool"] == ["apr"] for c in corpus.calls)

    @pytest.mark.asyncio
    async def test_a_group_navigate_showed_scopes_the_timeline(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        state = _state(corpus)
        remember_record_groups(state, ["grp-nav"])
        resolver = AsyncMock(return_value=_scope("may"))
        with patch.object(timeline, "resolve_entity_virtual_ids", resolver):
            await _run(corpus, state, entity_ids=["grp-nav"], **_SPAN)

        assert resolver.await_args.args[1] == [("grp-nav", "record_group")]

    @pytest.mark.asyncio
    async def test_an_id_from_anywhere_else_is_refused_and_searches_nothing(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        result = json.loads(await _run(corpus, _selected(corpus, "grp-sel"), entity_ids=["other"], **_SPAN))

        assert result["status"] == "error"
        assert result["message"] == UNKNOWN_ENTITY_IDS_MESSAGE.format(ids=["other"])
        assert result["error_code"] == "invalid_call"
        assert corpus.calls == []

    @pytest.mark.asyncio
    async def test_a_selected_group_the_user_cannot_read_finds_nothing(self) -> None:
        """The selection is the client's; the resolver's access check decides."""
        corpus = _Corpus(_THREE_MONTHS)
        page = MagicMock(records=[], next_offset=None, capped=False)
        listing = AsyncMock(return_value=page)
        with patch.object(entity_records, "load_entity_access_context", AsyncMock(return_value=MagicMock(leaves_out=False))), \
                patch.object(entity_records, "list_accessible_entity_records", listing):
            result = json.loads(await _run(
                corpus, _selected(corpus, "grp-a", "grp-unreadable"), entity_ids=["grp-unreadable"], **_SPAN,
            ))

        assert result["status"] == "success" and result["result_count"] == 0
        assert "No accessible records" in result["message"]
        assert listing.await_args.kwargs["entity_id"] == "grp-unreadable"
        assert corpus.calls == []


async def _search(state: dict[str, Any], resolver: AsyncMock | None = None, **kwargs: Any) -> str:  # noqa: ANN401
    with ExitStack() as stack:
        for render_patch in _RENDER_PATCHES:
            stack.enter_context(render_patch)
        stack.enter_context(patch(f"{_SEARCH}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[])))
        stack.enter_context(patch(
            "app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None),
        ))
        if resolver is not None:
            stack.enter_context(patch(f"{_SEARCH}.resolve_entity_virtual_ids", resolver))
        return await execute_search(state, "renewal", **kwargs)


def _search_selected(retrieval: AsyncMock, *groups: str) -> dict[str, Any]:
    state = _search_state(retrieval)
    state["filters"] = {"apps": [], "kb": [], "recordGroups": list(groups)}
    return state


class TestSearch:
    @pytest.mark.asyncio
    async def test_the_whole_selection_named_searches_through_the_selection(self) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = _found()
        resolver = AsyncMock(side_effect=AssertionError("the selection filter covers it"))
        text = await _search(_search_selected(retrieval, "grp-sel"), resolver, entity_ids=["grp-sel"])

        kwargs = retrieval.search_with_filters.call_args.kwargs
        assert kwargs["filter_groups"]["recordGroups"] == ["grp-sel"]
        assert kwargs["virtual_record_ids_from_tool"] is None
        assert SELECTION_IS_THE_SCOPE_NOTE in text

    @pytest.mark.asyncio
    async def test_one_of_several_selected_groups_scopes_through_the_resolver(self) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = _found()
        resolver = AsyncMock(return_value=MagicMock(virtual_ids=["vr1"], truncated=False, entities_skipped=0, left_out=False))
        await _search(_search_selected(retrieval, "grp-a", "grp-b"), resolver, entity_ids=["grp-b"])

        assert resolver.await_args.args[1] == [("grp-b", "record_group")]
        assert retrieval.search_with_filters.call_args.kwargs["virtual_record_ids_from_tool"] == ["vr1"]

    @pytest.mark.asyncio
    async def test_an_id_from_anywhere_else_is_refused(self) -> None:
        retrieval = AsyncMock()
        result = json.loads(await _search(_search_selected(retrieval, "grp-sel"), entity_ids=["other"]))

        assert result["status"] == "error" and result["error_code"] == "invalid_call"
        assert "source_ids" in result["message"] and "knowledgegraph__navigate" in result["message"]
        retrieval.search_with_filters.assert_not_called()


class TestEntityToolsOff:
    """With the knowledge-graph tools off, entity_ids still take the record groups the conversation is limited to:
    they scope a search, they do not search the graph."""

    @staticmethod
    def _off(state: dict[str, Any]) -> dict[str, Any]:
        state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.OFF)
        return state

    @staticmethod
    def _listing(*vrids: str) -> AsyncMock:
        page = MagicMock(records=[{"virtualRecordId": v} for v in vrids], next_offset=None, capped=False)
        return AsyncMock(return_value=page)

    @pytest.mark.asyncio
    async def test_one_of_several_selected_groups_scopes_the_timeline(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        listing = self._listing("apr")
        with patch.object(entity_records, "load_entity_access_context", AsyncMock(return_value=MagicMock(leaves_out=False))), \
                patch.object(entity_records, "list_accessible_entity_records", listing):
            text = await _run(corpus, self._off(_selected(corpus, "grp-a", "grp-b")), entity_ids=["grp-a"], **_SPAN)

        assert isinstance(text, str) and "apr yyy" in text
        assert listing.await_args.kwargs["entity_type"] == "record_group"
        assert corpus.calls and all(c["virtual_record_ids_from_tool"] == ["apr"] for c in corpus.calls)

    @pytest.mark.asyncio
    async def test_one_of_several_selected_groups_scopes_the_search(self) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = _found()
        listing = self._listing("vr1")
        with patch.object(entity_records, "load_entity_access_context", AsyncMock(return_value=MagicMock(leaves_out=False))), \
                patch.object(entity_records, "list_accessible_entity_records", listing):
            await _search(self._off(_search_selected(retrieval, "grp-a", "grp-b")), entity_ids=["grp-b"])

        assert retrieval.search_with_filters.call_args.kwargs["virtual_record_ids_from_tool"] == ["vr1"]

    @pytest.mark.asyncio
    async def test_no_other_entity_type_scopes_a_search(self) -> None:
        state = self._off({"graph_provider": AsyncMock()})
        listing = self._listing("vr1")
        with patch.object(entity_records, "load_entity_access_context", AsyncMock(return_value=MagicMock(leaves_out=False))), \
                patch.object(entity_records, "list_accessible_entity_records", listing):
            scope = await entity_records.resolve_entity_virtual_ids(state, [("t1", "topic"), ("p1", "person")])

        assert scope.virtual_ids == [] and listing.await_count == 0


class TestNavigateRemembers:
    def test_only_record_groups_and_never_over_an_entity_search_type(self) -> None:
        state: dict[str, Any] = {RECORD_SCOPED_ENTITY_CACHE_KEY: {"grp-1": "subcategory"}}
        remember_record_groups(state, ["grp-1", "grp-2", ""])

        assert state[RECORD_SCOPED_ENTITY_CACHE_KEY] == {"grp-1": "subcategory", "grp-2": "record_group"}
        assert ENTITY_INDEX_CACHE_KEY not in state

    @pytest.mark.asyncio
    async def test_navigate_remembers_the_groups_it_showed_and_nothing_else(self) -> None:
        from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
            _make_knowledge_hub_response,
            _make_node_item,
            _make_state,
        )

        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        items = [
            _make_node_item("grp-shown", "Payments", node_type="recordGroup"),
            _make_node_item("grp-hidden", "Private", node_type="recordGroup"),
            _make_node_item("rec-1", "A ticket", node_type="record"),
            _make_node_item("fold-1", "A folder", node_type="folder"),
        ]

        async def nameable(_state, _gp, _uk, _org, *, ancestor_ids, row_ids, related_ids) -> tuple[None, set[str], set[str]]:
            return None, {i for i in row_ids if i != "grp-hidden"}, set(related_ids)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=items, total=len(items))),
        ), patch("app.agents.actions.knowledge_graph.knowledge_graph.navigation_nameable_ids", nameable):
            success, _text = await KnowledgeGraph(state=state).navigate()

        assert success
        assert state[RECORD_SCOPED_ENTITY_CACHE_KEY] == {"grp-shown": "record_group"}
        assert ENTITY_INDEX_CACHE_KEY not in state


    @pytest.mark.asyncio
    async def test_a_group_the_reply_left_out_is_not_remembered(self) -> None:
        """Past the byte cap, or the opened node on a cursor page, a group was never shown."""
        from app.agents.actions.knowledge_graph import knowledge_graph as kg_module
        from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
            _make_knowledge_hub_response,
            _make_node_item,
            _make_state,
        )

        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        items = [
            _make_node_item("grp-shown", "Payments", node_type="recordGroup"),
            _make_node_item("grp-cut", "Past the cap", node_type="recordGroup"),
        ]
        real = kg_module.render_navigation_view_with_ids

        def capped(*args: Any, **kwargs: Any) -> tuple[str, list[str]]:  # noqa: ANN401
            text, emitted = real(*args, **kwargs)
            return text, [node_id for node_id in emitted if node_id != "grp-cut"]

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=items, total=len(items))),
        ), patch.object(kg_module, "render_navigation_view_with_ids", capped):
            success, _text = await KnowledgeGraph(state=state).navigate()

        assert success
        assert state[RECORD_SCOPED_ENTITY_CACHE_KEY] == {"grp-shown": "record_group"}

    @pytest.mark.asyncio
    async def test_a_group_on_the_path_shown_is_remembered(self) -> None:
        from app.connectors.sources.localKB.api.knowledge_hub_models import (
            BreadcrumbItem,
        )
        from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
            _make_knowledge_hub_response,
            _make_node_item,
            _make_state,
        )

        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "PA-1787 Payment outage", "nodeType": "record", "subType": "TICKET",
            "connector": "JIRA", "indexingStatus": "COMPLETED",
        })
        graph_provider.get_linked_records = AsyncMock(return_value=[])
        response = _make_knowledge_hub_response(items=[_make_node_item("child1", "PA-1801", "record")], total=1)
        response.breadcrumbs = [
            BreadcrumbItem(id="app1", name="Jira", nodeType="app", subType="JIRA"),
            BreadcrumbItem(id="rg1", name="Payments", nodeType="recordGroup", subType="PROJECT"),
            BreadcrumbItem(id="rec1", name="PA-1787 Payment outage", nodeType="record", subType="TICKET"),
        ]
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=response),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")

        assert success and "Payments" in text
        assert state[RECORD_SCOPED_ENTITY_CACHE_KEY] == {"rg1": "record_group"}


class TestTheErrorCode:
    def test_an_invalid_call_carries_its_code(self) -> None:
        payload = json.dumps({"status": "error", "message": "bad", "error_code": "invalid_call"})
        out = _failed_if_error(payload)

        assert isinstance(out, ToolOutput)
        assert (out.success, out.error, out.error_code) == (False, payload, "invalid_call")

    def test_a_service_failure_stays_a_plain_failure(self) -> None:
        payload = json.dumps({"status": "error", "message": "Retrieval services not available"})
        assert _failed_if_error(payload) == (False, payload)

    def test_the_search_service_s_own_message_reaches_the_person(self) -> None:
        payload = json.dumps({"status": "error", "status_code": 503, "message": "We couldn't reach the search index."})
        out = _failed_if_error(payload)

        assert (out.success, out.error, out.error_code) == (False, payload, None)
        assert out.public_reason == "We couldn't reach the search index."

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("kwargs", "code"), [
        ({"entity_ids": ["made-up"]}, "invalid_call"),
        ({"date_field": "indexed"}, "invalid_call"),
        ({"start": "March"}, "invalid_call"),
        ({"start": "2026-05-31", "end": "2026-03-01"}, "invalid_call"),
    ])
    async def test_the_timeline_tool_reports_bad_input_as_an_invalid_call(
        self, kwargs: dict[str, Any], code: str,
    ) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        instance = KnowledgeGraph(state=_state(corpus))
        tools = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
        tool = next(t for t in tools if t.name.endswith("search_timeline"))
        out = await tool.execute(query="slack bot problems", **kwargs)

        assert out.success is False and out.error_code == code
        assert corpus.calls == []

    @pytest.mark.asyncio
    async def test_the_search_tool_reports_unknown_entity_ids_as_an_invalid_call(self) -> None:
        retrieval = AsyncMock()
        instance = KnowledgeGraph(state=_search_selected(retrieval, "grp-sel"))
        tools = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
        tool = next(t for t in tools if t.name.endswith("__search") or t.name == "search")
        out = await tool.execute(query="renewal", entity_ids=["other"])

        assert out.success is False and out.error_code == "invalid_call"
        assert "source_ids" in (out.error or "")
        retrieval.search_with_filters.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_services_are_not_an_invalid_call(self) -> None:
        instance = KnowledgeGraph(state={"logger": MagicMock(), "filters": {}})
        tools = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
        tool = next(t for t in tools if t.name.endswith("search_timeline"))
        out = await tool.execute(query="q")

        assert out.success is False and out.error_code is None

    @pytest.mark.asyncio
    async def test_navigate_reports_a_bad_date_as_an_invalid_call(self) -> None:
        from tests.unit.agents.actions.knowledge_graph.test_knowledge_graph_navigate import (
            _make_state,
        )

        out = await KnowledgeGraph(state=_make_state()).navigate(created_after="not-a-date")

        assert isinstance(out, ToolOutput)
        assert out.success is False and out.error_code == "invalid_call"
        assert "not a valid ISO 8601 date" in (out.error or "")
