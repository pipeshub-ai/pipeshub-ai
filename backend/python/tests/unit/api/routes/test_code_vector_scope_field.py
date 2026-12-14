"""`codeVectorScope` on the chat, agent, search and retrieve requests, and how it reaches the semantic search.

Absent or `units` makes the search call it always made (no new keyword); `summary` passes `code_vector_scope="summary"`.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from starlette.datastructures import QueryParams

from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.chat_modes.prefetch import prefetch_retrieval
from app.api.routes import search as search_routes
from tests.unit.agents.actions.knowledge_graph.test_search import (
    _empty_retrieval,
    _entity_search_state,
)


@pytest.fixture(params=["app.api.routes.agent", "app.api.routes.chatbot"])
def chat_query_cls(request: pytest.FixtureRequest) -> type:
    return __import__(request.param, fromlist=["ChatQuery"]).ChatQuery


@pytest.fixture(params=["SearchQuery", "RetrieveQuery"])
def search_query_cls(request: pytest.FixtureRequest) -> type:
    return getattr(search_routes, request.param)


def test_absent_by_default(chat_query_cls, search_query_cls) -> None:
    assert chat_query_cls(query="q").codeVectorScope is None
    assert search_query_cls(query="q").codeVectorScope is None


@pytest.mark.parametrize("value", ["units", "summary"])
def test_accepts_the_two_scopes(chat_query_cls, search_query_cls, value) -> None:
    assert chat_query_cls(query="q", codeVectorScope=value).codeVectorScope == value
    assert search_query_cls(query="q", codeVectorScope=value).codeVectorScope == value


@pytest.mark.parametrize("value", ["all", "SUMMARY", "", 1])
def test_rejects_anything_else(chat_query_cls, search_query_cls, value) -> None:
    with pytest.raises(ValidationError):
        chat_query_cls(query="q", codeVectorScope=value)
    with pytest.raises(ValidationError):
        search_query_cls(query="q", codeVectorScope=value)


@pytest.mark.parametrize(("value", "expected"), [("summary", {"code_vector_scope": "summary"}), ("units", {"code_vector_scope": "units"}), (None, {})])
def test_the_search_routes_pass_the_keyword_only_when_set(search_query_cls, value, expected) -> None:
    assert search_routes._code_scope_kwargs(search_query_cls(query="q", codeVectorScope=value)) == expected


@pytest.mark.parametrize(("scope", "expected"), [("summary", {"code_vector_scope": "summary"}), (None, {})])
async def test_prefetch_passes_the_keyword_only_when_set(scope, expected) -> None:
    retrieval = AsyncMock()
    retrieval.search_with_filters.return_value = {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}
    await prefetch_retrieval(
        query="q", org_id="o", user_id="u", retrieval_service=retrieval, graph_provider=object(), blob_store=object(),
        filters={"apps": ["a"]}, limit=10, is_multimodal_llm=False, previous_conversations=None,
        logger=logging.getLogger("test"), code_vector_scope=scope,
    )
    kwargs = retrieval.search_with_filters.await_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "code_vector_scope"} == expected


@pytest.mark.parametrize(("state_extra", "expected"), [({"code_vector_scope": "summary"}, {"code_vector_scope": "summary"}), ({}, {})])
async def test_the_knowledge_search_tool_passes_the_keyword_only_when_set(state_extra, expected) -> None:
    retrieval = _empty_retrieval()
    state = _entity_search_state(retrieval, **state_extra)
    search_mod = "app.agents.actions.knowledge_graph.ops.search"
    with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[])), \
            patch(f"{search_mod}.await_pattern_match", AsyncMock(return_value=[])), \
            patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None)):
        await execute_search(state, "roadmap")
    assert retrieval.search_with_filters.await_count >= 1
    for call in retrieval.search_with_filters.await_args_list:
        assert {k: v for k, v in call.kwargs.items() if k == "code_vector_scope"} == expected


# ---- from the route to the search: every caller hands the flag on ------------------------------------------------------------
# Each test drives the real handler (or builder) with a spy at the search, so a caller that stops passing the flag fails here.

def _route_request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user1", "orgId": "org1", "email": "dev@example.com"}
    request.app.container.logger.return_value = MagicMock()
    return request


def _spy_retrieval() -> MagicMock:
    service = MagicMock()
    service.search_with_filters = AsyncMock(return_value={"searchResults": [], "records": [], "status": "success", "status_code": 200})
    return service


@pytest.mark.parametrize(("scope", "expected"), [("summary", {"code_vector_scope": "summary"}), (None, {})])
async def test_the_search_route_passes_the_flag_to_the_search(scope, expected) -> None:
    service = _spy_retrieval()
    await search_routes.search(request=_route_request(), body=search_routes.SearchQuery(query="q", rewriteQuery=False, codeVectorScope=scope),
                               retrieval_service=service, graph_provider=MagicMock())
    kwargs = service.search_with_filters.await_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "code_vector_scope"} == expected


@pytest.mark.parametrize(("scope", "expected"), [("summary", {"code_vector_scope": "summary"}), (None, {})])
async def test_the_retrieve_route_passes_the_flag_to_the_search(scope, expected) -> None:
    from app.core.org_context import OrgContext, bind

    service = _spy_retrieval()
    with patch("app.api.routes.search.setup_query_transformation"), bind(OrgContext("org1", "user1", "user", "jwt", "req-1")):
        await search_routes.retrieve(request=_route_request(), body=search_routes.RetrieveQuery(query="q", codeVectorScope=scope),
                                     retrieval_service=service, graph_provider=MagicMock())
    kwargs = service.search_with_filters.await_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "code_vector_scope"} == expected


@pytest.mark.parametrize(("scope", "expected"), [("summary", {"code_vector_scope": "summary"}), (None, {})])
async def test_the_chat_prefetch_started_from_the_turn_passes_the_flag(scope, expected) -> None:
    """``setup.start_prefetch`` reads the turn dict's ``codeVectorScope`` (the benchmark's main path: the prefetch is the search)."""
    from types import SimpleNamespace

    from app.agents.chat_modes.setup import start_prefetch
    from app.utils.chat_helpers import CitationRefMapper

    service = _spy_retrieval()
    setup = SimpleNamespace(query_info={"query": "policy", "filters": {}, "limit": 5, "codeVectorScope": scope},
                            blob_store=MagicMock(), ref_mapper=CitationRefMapper())
    context = SimpleNamespace(org_id="org-1", user_id="u", user_info={}, tool_state={})
    started = start_prefetch(setup, context, SimpleNamespace(prefetch_retrieval=True),  # type: ignore[arg-type]
                             retrieval_service=service, graph_provider=AsyncMock(), is_multimodal_llm=False, log=MagicMock())
    assert started is not None
    await started
    kwargs = service.search_with_filters.await_args.kwargs
    assert {k: v for k, v in kwargs.items() if k == "code_vector_scope"} == expected


async def test_the_assistant_chat_route_puts_the_flag_in_the_turn_dict() -> None:
    from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop
    from app.services.graph_db.interface.graph_db_provider import AccessCheck
    from tests.support.ai_mode_config import cloud_mode

    seen: dict[str, object] = {}

    async def fake_run_chat_stream(query_dict, *args, **kwargs):  # noqa: ANN202
        seen.update(query_dict)
        yield "event: complete\ndata: {}\n\n"

    request = MagicMock()
    request.state.user = {"orgId": "org-1", "userId": "user-1", "email": "u@corp.com"}
    request.query_params = QueryParams("sendUserInfo=true")
    request.app.container.logger.return_value = MagicMock()
    graph = MagicMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
    graph.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={}))
    for scope in ("summary", None):
        seen.clear()
        # The route reads the org's AI mode before it builds the model; this test is about the turn dict, so cloud.
        with cloud_mode(), patch("app.api.routes.chatbot.get_llm_for_chat",
                   new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {}))), \
                patch("app.api.routes.chatbot.symbol_units_marked", new=AsyncMock(return_value=True)), \
                patch("app.api.routes.chatbot.run_chat_stream", side_effect=fake_run_chat_stream):
            [c async for c in _generate_chat_stream_via_agent_loop(request, ChatQuery(query="hi", codeVectorScope=scope), AsyncMock(), graph, AsyncMock())]
        assert seen["codeVectorScope"] == scope
