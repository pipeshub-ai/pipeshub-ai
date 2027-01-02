"""A chat turn's people reach every search of the turn, and its dates the prefetch, search and find_records (TS-RET-13).

``filters.people`` rides in the turn's ``filters``. The chat and agent routes take the four date fields
(``createdAfter``, ``createdBefore``, ``modifiedAfter``, ``modifiedBefore``) and carry them as the turn's
``time_range`` (``TURN_TIME_RANGE_KEY``); a body without them has none, and its searches carry none.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import QueryParams

from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range
from app.agents.actions.knowledge_graph.ops.timeline import TIMELINE_SUMMARIES_ENV_VAR
from app.agents.agent_loop.context import AgentContext
from app.agents.chat_modes.prefetch import prefetch_retrieval
from app.modules.agents.qna.chat_state import build_initial_state
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_KEY,
    TURN_TIME_RANGE_STATE_KEY,
    intersect_time_ranges,
    turn_time_range,
)
from app.schedules.firing import SCHEDULE_CONNECTIONS_HEADER

_PEOPLE = [{"roles": ["author"], "self": True}]
_DATES = {"createdAfter": "2025-01-01", "createdBefore": "2025-03-31"}
_TURN, _ = parse_time_range(created_after="2025-01-01", created_before="2025-03-31")


@pytest.fixture(autouse=True)
def _plain_ranked_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TIMELINE_SUMMARIES_ENV_VAR, "false")


async def _assistant_query_dict(headers: dict[str, str] | None = None, **body: Any) -> dict[str, Any]:  # noqa: ANN401
    """What the assistant route hands the chat loop for ``body``."""
    from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

    request = MagicMock()
    request.state.user = {"orgId": "org-1", "userId": "user-1", "email": "u@example.com"}
    request.query_params = QueryParams({"sendUserInfo": "true"})
    request.app.container.logger.return_value = MagicMock()
    request.headers = headers or {}

    async def _fake_run_chat_stream(*_args: Any, **_kwargs: Any):  # noqa: ANN401, ANN202
        yield "event: complete\ndata: {}\n\n"

    from tests.support.ai_mode_config import cloud_mode

    # The route reads the org's AI mode before it builds the model; these tests are about the turn dict, so cloud.
    with cloud_mode(), patch(
        "app.api.routes.chatbot.get_llm_for_chat",
        new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
    ), patch("app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream) as run:
        [_ async for _ in _generate_chat_stream_via_agent_loop(
            request, ChatQuery(query="what did I send?", **body), AsyncMock(), MagicMock(), AsyncMock(),
        )]
    return run.call_args.args[0]


def _empty_retrieval() -> AsyncMock:
    retrieval = AsyncMock()
    retrieval.search_with_filters = AsyncMock(
        return_value={"status_code": 200, "searchResults": [], "virtual_to_record_map": {}},
    )
    return retrieval


@pytest.mark.asyncio
async def test_assistant_turn_people_reach_search() -> None:
    """The assistant route keeps the turn's people in ``filters``; the state built from them gives a knowledge tool
    search the people and the body's dates."""
    query_dict = await _assistant_query_dict(filters={"apps": ["app-1"], "people": _PEOPLE}, **_DATES)

    assert query_dict["filters"]["people"] == _PEOPLE
    assert query_dict[TURN_TIME_RANGE_KEY] == _TURN

    retrieval = _empty_retrieval()
    state = build_initial_state(
        query_dict, {"userId": "user-1", "orgId": "org-1"}, MagicMock(), logging.getLogger("test"), retrieval,
        AsyncMock(), None, MagicMock(), "", "", {}, "react", has_sql_connector=False,
    )
    assert state.get(TURN_TIME_RANGE_STATE_KEY) == _TURN
    with patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep") as grep:
        await execute_search(state, "what did I send?")

    kwargs = retrieval.search_with_filters.await_args.kwargs
    assert kwargs["filter_groups"]["people"] == _PEOPLE
    assert "types" not in kwargs["filter_groups"]
    assert kwargs["time_range"] == _TURN
    assert kwargs["user_id"] == "user-1"
    grep.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [{"recordIds": ["rec-1"], "complete": True}, None])
async def test_what_the_earlier_answers_used_reaches_the_tools(given: dict[str, Any] | None) -> None:
    query_dict = await _assistant_query_dict(**({"sourcesGiven": given} if given else {}))
    state = build_initial_state(
        query_dict, {"userId": "user-1", "orgId": "org-1"}, MagicMock(), logging.getLogger("test"), AsyncMock(),
        AsyncMock(), None, MagicMock(), "", "", {}, "react", has_sql_connector=False,
    )
    assert state["sources_given"] == given


@pytest.mark.asyncio
async def test_assistant_turn_people_reach_the_tools_that_open_records_by_id() -> None:
    """The turn's people also hold for ``fetch_record`` (and every tool reading ``turn_people``): the state built
    from the route asks the record-filter engine with them, for the token user, and a record they did not write
    reads as one that does not exist."""
    from app.agents.actions.knowledge_graph.ops.fetch import _ids_outside_scope
    from app.modules.retrieval.allowed_scope import frozen_scope

    query_dict = await _assistant_query_dict(filters={"people": _PEOPLE})
    retrieval = AsyncMock()
    mine = {"v-mine": "rec-mine"}
    retrieval.allowed_scope = AsyncMock(return_value=frozen_scope(checked=mine, accessible=mine, record_level=True))
    state = build_initial_state(
        query_dict, {"userId": "user-1", "orgId": "org-1"}, MagicMock(), logging.getLogger("test"), retrieval,
        AsyncMock(), None, MagicMock(), "", "", {}, "react", has_sql_connector=False,
    )
    context = MagicMock()
    context.tool_state, context.graph_provider = state, AsyncMock()
    # Both ids are content files: the people decide each (a folder or a non-record would pass).
    context.graph_provider.get_nodes_by_field_in = AsyncMock(
        side_effect=lambda _coll, _field, ids, **_: [{"id": i, "isFile": True} for i in ids],
    )
    context.graph_provider.org_node_kinds = AsyncMock(side_effect=lambda org, ids: dict.fromkeys(ids, "records"))
    context.user_id, context.org_id = "user-1", "org-1"

    assert await _ids_outside_scope(context, ["rec-mine", "rec-theirs"]) == ["rec-theirs"]
    args, kwargs = retrieval.allowed_scope.await_args
    assert args[2]["people"] == _PEOPLE
    assert kwargs["people_self_user_id"] == "user-1"


@pytest.mark.asyncio
async def test_assistant_turn_without_dates_has_no_turn_range() -> None:
    query_dict = await _assistant_query_dict(filters={"apps": ["app-1"]})
    assert query_dict.get(TURN_TIME_RANGE_KEY) is None
    assert "people" not in query_dict["filters"]


@pytest.mark.asyncio
async def test_the_prefetch_holds_the_turns_people_and_dates() -> None:
    """The prefetch searches once, with the turn's people and dates; ``strictDates`` is not a request field."""
    query_dict = await _assistant_query_dict(
        filters={"apps": ["app-1"], "people": _PEOPLE}, strictDates=True, **_DATES,
    )

    from app.agents.chat_modes.setup import ChatSetup, start_prefetch

    setup = ChatSetup(chat_state={}, query_info=query_dict, attachments=MagicMock(), ref_mapper=MagicMock(),
                      blob_store=object())
    context = SimpleNamespace(tool_state={}, org_id="org-1", user_id="user-1", user_info={"userId": "user-1"})
    policy = SimpleNamespace(prefetch_retrieval=True)
    started = AsyncMock(return_value=None)
    with patch("app.agents.chat_modes.setup.prefetch_retrieval", started), \
            patch("app.agents.chat_modes.setup.spawn_in_request", side_effect=lambda coro: coro), \
            patch("app.agents.chat_modes.setup.admission_from_state", return_value=None):
        await start_prefetch(  # type: ignore[misc]
            setup, context, policy, retrieval_service=object(), graph_provider=object(),  # type: ignore[arg-type]
            is_multimodal_llm=False, log=logging.getLogger("test"),
        )
    prefetch_kwargs = started.await_args.kwargs
    assert prefetch_kwargs["time_range"] == _TURN
    assert prefetch_kwargs["filters"]["people"] == _PEOPLE

    retrieval = AsyncMock()
    retrieval.search_with_filters = AsyncMock(return_value={"status_code": 404, "message": "No accessible documents"})
    await prefetch_retrieval(
        query="what did I send?", org_id="org-1", user_id="user-1", retrieval_service=retrieval,
        graph_provider=object(), blob_store=object(), filters=prefetch_kwargs["filters"], limit=10,  # type: ignore[arg-type]
        is_multimodal_llm=False, previous_conversations=None, logger=logging.getLogger("test"),
        time_range=prefetch_kwargs["time_range"],
    )
    retrieval.search_with_filters.assert_awaited_once()
    kwargs = retrieval.search_with_filters.await_args.kwargs
    assert kwargs["time_range"] == _TURN
    assert kwargs["filter_groups"]["people"] == _PEOPLE


@pytest.mark.asyncio
async def test_the_prefetch_is_given_a_check_over_the_turns_state() -> None:
    """The graph context the prefetch adds is limited by the turn's own state, graph and org."""
    from app.agents.chat_modes.setup import ChatSetup, start_prefetch

    setup = ChatSetup(chat_state={}, query_info={"query": "q", "filters": {"people": _PEOPLE}},
                      attachments=MagicMock(), ref_mapper=MagicMock(), blob_store=object())
    context = SimpleNamespace(tool_state={}, org_id="org-1", user_id="user-1", user_info={"userId": "user-1"})
    graph = object()
    started = AsyncMock(return_value=None)
    gate = AsyncMock(return_value={"r1"})
    with patch("app.agents.chat_modes.setup.prefetch_retrieval", started), \
            patch("app.agents.chat_modes.setup.spawn_in_request", side_effect=lambda coro: coro), \
            patch("app.agents.chat_modes.setup.admission_from_state", return_value=None), \
            patch("app.agents.chat_modes.setup.ids_by_turn_filters", gate):
        await start_prefetch(  # type: ignore[misc]
            setup, context, SimpleNamespace(prefetch_retrieval=True), retrieval_service=object(),  # type: ignore[arg-type]
            graph_provider=graph, is_multimodal_llm=False, log=logging.getLogger("test"),
        )
        assert await started.await_args.kwargs["admit_ids"]({"r1", "r2"}) == {"r1"}

    gate.assert_awaited_once_with(context.tool_state, graph, "org-1", {"r1", "r2"})


def test_turn_time_range_reads_the_chat_dates() -> None:
    assert turn_time_range("2025-01-01", "2025-03-31", None, None) == _TURN
    assert turn_time_range(None, None, None, None) is None
    with pytest.raises(ValueError, match="invalid turn dates"):
        turn_time_range("not a date", None, None, None)


@pytest.mark.parametrize(
    ("turn", "own", "expected"),
    [
        (None, None, None),
        (None, {"source_created_after_ms": 5}, {"source_created_after_ms": 5}),
        ({"source_created_after_ms": 5}, None, {"source_created_after_ms": 5}),
        ({"source_created_after_ms": 5, "source_created_before_ms": 9},
         {"source_created_after_ms": 1, "source_created_before_ms": 20, "dated_only": 1},
         {"source_created_after_ms": 5, "source_created_before_ms": 9, "dated_only": 1}),
        ({"source_updated_before_ms": 9}, {"source_updated_before_ms": 3}, {"source_updated_before_ms": 3}),
    ],
)
def test_intersect_time_ranges_never_widens(turn, own, expected) -> None:
    assert intersect_time_ranges(turn, own) == expected


def test_agent_turn_route_carries_people_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent route keeps the turn's people inside the agent's sources and carries the body's dates."""
    from tests.support.agent_routes import InMemoryGraph, as_user, make_client

    calls: list[dict[str, Any]] = []

    def fake_loop(query_info: dict, user_info: dict, *_a: object, **_k: object):  # noqa: ANN202
        calls.append(query_info)

        async def gen():  # noqa: ANN202
            yield "event: complete\ndata: {}\n\n"
        return gen()

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}

    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake_loop)
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    graph = InMemoryGraph()
    graph.add_agent("private", "alice")
    client, _ = make_client(graph)
    response = client.post(
        "/api/v1/agent/private/chat/stream", headers=as_user("alice"),
        json={"query": "hi", "filters": {"people": _PEOPLE}, **_DATES, "strictDates": True},
    )
    assert response.status_code == 200, response.text
    (query_info,) = calls
    assert query_info["filters"]["people"] == _PEOPLE
    assert query_info[TURN_TIME_RANGE_KEY] == _TURN


@pytest.mark.parametrize(
    "dates",
    [
        {"createdAfter": "not a date"},
        {"modifiedBefore": "2025-01-01T00:00:00"},  # no offset
        {"createdAfter": "2025-03-31", "createdBefore": "2025-01-01"},  # after > before
        {"modifiedAfter": "x" * 65},
    ],
)
def test_a_chat_body_with_dates_no_search_can_hold_is_refused(dates: dict[str, str]) -> None:
    from pydantic import ValidationError

    from app.api.routes.agent import ChatQuery as AgentChatQuery
    from app.api.routes.chatbot import ChatQuery

    for model in (ChatQuery, AgentChatQuery):
        with pytest.raises(ValidationError):
            model(query="q", **dates)


def test_a_chat_body_without_dates_has_no_turn_range() -> None:
    from app.api.routes.chatbot import ChatQuery
    from app.modules.retrieval.turn_filters import request_turn_time_range

    assert request_turn_time_range(ChatQuery(query="q")) is None
    assert request_turn_time_range(ChatQuery(query="q", modifiedAfter="2025-01-01"))


@pytest.mark.parametrize(
    "dates",
    [
        {"createdAfter": "not a date"},
        {"createdAfter": "2025-03-31", "createdBefore": "2025-01-01"},
        {"createdAfter": "2099-01-01"},
        {"modifiedAfter": "2099-01-01", "modifiedBefore": "2099-12-31"},
    ],
)
def test_the_agent_route_refuses_dates_without_echoing_them(monkeypatch: pytest.MonkeyPatch, dates: dict[str, str]) -> None:
    """A refused date is a 4xx from the route itself, and the body never repeats the value that was sent."""
    from tests.support.agent_routes import InMemoryGraph, as_user, make_client

    def fake_loop(*_a: object, **_k: object):  # noqa: ANN202
        raise AssertionError("a refused body reached the agent loop")

    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake_loop)
    graph = InMemoryGraph()
    graph.add_agent("private", "alice")
    client, _ = make_client(graph)
    response = client.post("/api/v1/agent/private/chat/stream", headers=as_user("alice"), json={"query": "hi", **dates})
    assert response.status_code in (400, 422), response.text
    assert "2099" not in response.text and "not a date" not in response.text


_SHOWN = {"x-pipeshub-chat-features": "dashboard_proposals"}


@pytest.mark.asyncio
async def test_the_assistant_route_hands_the_turn_what_its_node_shows() -> None:
    assert (await _assistant_query_dict(headers=_SHOWN))["nodeFeatures"] == ["dashboard_proposals"]
    assert (await _assistant_query_dict())["nodeFeatures"] == []


def test_the_agent_route_does_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.agent_routes import InMemoryGraph, as_user, make_client

    seen: list[dict[str, Any]] = []

    async def fake_loop(query_info: dict[str, Any], *_a: object, **_k: object):  # noqa: ANN202
        seen.append(query_info)
        yield "event: complete\ndata: {}\n\n"

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}

    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake_loop)
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    graph = InMemoryGraph()
    graph.add_agent("private", "alice")
    client, _ = make_client(graph)
    for headers in (_SHOWN, {}):
        client.post("/api/v1/agent/private/chat/stream", headers={**as_user("alice"), **headers}, json={"query": "hi"})
    assert [query["nodeFeatures"] for query in seen] == [["dashboard_proposals"], []]


# A turn carries two things from the request's headers to the run: what its Node shows of the stream, and the
# connections the conversation's schedule holds. Neither may replace the other.
_BOTH = {**_SHOWN, SCHEDULE_CONNECTIONS_HEADER: '{"jira": "connection-1"}'}


def _marks(query: dict[str, Any]) -> tuple[object, object]:
    return query["nodeFeatures"], query["heldConnections"]


@pytest.mark.asyncio
async def test_the_assistant_route_hands_the_turn_both_the_node_features_and_the_held_connections() -> None:
    assert _marks(await _assistant_query_dict(headers=_BOTH)) == (["dashboard_proposals"], {"jira": "connection-1"})


def test_the_agent_route_hands_the_turn_both(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.agent_routes import InMemoryGraph, as_user, make_client

    seen: list[dict[str, Any]] = []

    async def fake_loop(query_info: dict[str, Any], *_a: object, **_k: object):  # noqa: ANN202
        seen.append(query_info)
        yield "event: complete\ndata: {}\n\n"

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}

    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake_loop)
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    graph = InMemoryGraph()
    graph.add_agent("private", "alice")
    client, _ = make_client(graph)
    client.post("/api/v1/agent/private/chat/stream", headers={**as_user("alice"), **_BOTH}, json={"query": "hi"})
    assert [_marks(query) for query in seen] == [(["dashboard_proposals"], {"jira": "connection-1"})]


def test_the_run_state_keeps_both() -> None:
    query = {"query": "hi", "nodeFeatures": ["dashboard_proposals"], "heldConnections": {"jira": "connection-1"}}
    user = {"userId": "u1", "orgId": "o1", "userEmail": "u@example.com"}
    state = build_initial_state(
        query, user, None, logging.getLogger("test"), None, None, None, None, "m", "k", has_sql_connector=False,
    )
    context = AgentContext.from_chat_state(state)
    assert context.node_features == frozenset({"dashboard_proposals"})
    assert context.tool_state["held_connections"] == {"jira": "connection-1"}
