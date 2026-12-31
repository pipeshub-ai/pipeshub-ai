"""A question put to the person before a turn runs (``edition_services.pre_run_questions``), on the streamed turn.

The seam is off by default (budget 0): nothing is called, nothing changes. With a budget a check may run the one
knowledge search the knowledge-search tool would run, and ask one question about records that search or the
turn's prefetch admitted. The card ends the turn: no model call, no tool. Whatever goes wrong with the check asks
nothing, and every outcome takes the same time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agent_loop_lib.core.types import Goal
from app.agents.actions.knowledge_graph.ops.search import _execute_search
from app.agents.agent_loop import pre_run_questions as mod
from app.agents.agent_loop.card_answers import RECORD_CHOICE_QUESTION
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.pre_run_questions import (
    PreRunContext,
    pre_run_question,
    record_ids_in_search,
    validated_questions,
)
from app.agents.agent_loop.stream_bridge import run_agent_loop_stream, run_chat_stream
from app.agents.agent_loop.tool_approvals import RESUMING
from app.agents.chat_modes.policy import AGENT_POLICY, INTERNAL_SEARCH_POLICY
from app.agents.chat_modes.prefetch import PrefetchResult
from app.agents.chat_modes.setup import timeline_replaces_prefetch
from app.utils.chat_helpers import CitationRefMapper
from tests.support.bound_org import bind_test_org
from tests.support.log_capture import assert_not_logged
from tests.support.review_seam import ReviewClock, stamped_check

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

BUDGET = 0.01
SPAN_QUESTION = "what changed in the leave policy between March and May 2026"
PLAIN_QUESTION = "what is the leave policy"


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202
    yield from bind_test_org("org-1")


@pytest.fixture(autouse=True)
def _no_error_is_logged(caplog: pytest.LogCaptureFixture):  # noqa: ANN202
    """The checks fail soft, so an error the code logs on the way would pass unseen: none is expected here."""
    caplog.set_level(logging.WARNING)
    yield
    errors = [f"{r.name}: {r.getMessage()}" for r in caplog.get_records("call") if r.levelno >= logging.ERROR]
    assert errors == []


def _graph() -> MagicMock:
    """A graph the demo-data check can read: no app is switched off."""
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[])
    return graph


def _hit(record_id: str, vrid: str) -> dict[str, Any]:
    return {"content": "text", "score": 0.9, "metadata": {"recordId": record_id, "virtualRecordId": vrid}}


def _search_response(*record_ids: str) -> dict[str, Any]:
    return {
        "status_code": 200, "status": "success",
        "searchResults": [_hit(rid, f"v-{rid}") for rid in record_ids],
        "virtual_to_record_map": {f"v-{rid}": {"_key": rid, "id": rid} for rid in record_ids},
    }


def _retrieval(*record_ids: str) -> MagicMock:
    service = MagicMock()
    service.search_with_filters = AsyncMock(return_value=_search_response(*record_ids))
    return service


def _card(*option_ids: str) -> list[dict[str, Any]]:
    return [{
        "question": RECORD_CHOICE_QUESTION,
        "options": [{"id": rid, "label": f"Option {i}", "kind": "record"} for i, rid in enumerate(option_ids, 1)],
    }]


async def _ask_from_own_search(ctx: PreRunContext, prefetch: PrefetchResult | None) -> list[dict[str, Any]] | None:
    response = await ctx.search(None)
    ids = sorted(record_ids_in_search(response))
    return _card(*ids) if len(ids) >= 2 else None


async def _ask_from_prefetch_only(ctx: PreRunContext, prefetch: PrefetchResult | None) -> list[dict[str, Any]] | None:
    if prefetch is None:
        return None
    ids = sorted(record_ids_in_prefetch(prefetch))
    return _card(*ids) if len(ids) >= 2 else None


def record_ids_in_prefetch(prefetch: PrefetchResult) -> set[str]:
    return mod.record_ids_in_prefetch(prefetch)



@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """The check runs on a clock the test drives: its deadline is waited for without really waiting."""
    return ReviewClock().install(monkeypatch)


class _Seam:
    """An implementation of the seam that records how it was called."""

    def __init__(self, impl: Callable[[PreRunContext, PrefetchResult | None], Awaitable[Any]]) -> None:
        self.impl = impl
        self.calls: list[tuple[PreRunContext, PrefetchResult | None]] = []

    async def __call__(self, context: PreRunContext, prefetch: PrefetchResult | None, deadline: float) -> Any:  # noqa: ANN401
        self.calls.append((context, prefetch))
        return await stamped_check(self.impl)(context, prefetch, deadline)


def _installed(monkeypatch: pytest.MonkeyPatch, impl: Callable[..., Awaitable[Any]], budget: float = BUDGET) -> _Seam:
    seam = _Seam(impl)
    monkeypatch.setattr(edition_services, "pre_run_questions", seam, raising=False)
    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: budget, raising=False)
    return seam


class _Run:
    """What a turn's fake agent saw."""

    def __init__(self) -> None:
        self.stream = MagicMock(side_effect=AssertionError("the agent must not run"))
        self.finalizer = AsyncMock(side_effect=AssertionError("the answer must not be built"))
        self.llm = MagicMock()
        self.agent = MagicMock()
        self.agent.stream = self.stream

    def ran(self) -> bool:
        return self.stream.called or self.finalizer.called

    def model_calls(self) -> int:
        return len(self.llm.mock_calls)


async def _agent_mode_turn(
    run: _Run, *, state: dict[str, Any] | None = None, query: str = PLAIN_QUESTION,
    service: MagicMock | None = None, proceeds: bool = False, resume: dict[str, Any] | None = None,
) -> list[str]:
    """One agent-route turn (no prefetch exists in this mode). ``resume``: what the factory records in the turn's
    tool state when it recognises the message as the answer to a card or an approval."""
    chat_state = {
        "org_id": "org-1", "user_id": "user-1", "query": query, "has_ui_client": True,
        "retrieval_service": service if service is not None else _retrieval("r1", "r2"),
        "graph_provider": _graph(), **(state or {}),
    }

    async def _create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):  # noqa: ANN202
        context.tool_state.update(resume or {})
        return run.agent, MagicMock(), Goal(description="the request"), []

    async def _stream(goal, **kwargs):  # noqa: ANN202
        run.agent.last_stream_result = MagicMock(
            success=True, error=None, output="answer", needs_input=False, cancelled=False, confidence=None,
        )
        return
        yield  # pragma: no cover

    if proceeds:
        run.agent.stream = _stream
        run.finalizer = AsyncMock(return_value={"answer": "answer"})
    with (
        patch("app.modules.agents.qna.chat_state.build_initial_state", return_value=chat_state),
        patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_create),
        patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=run.finalizer),
    ):
        return [
            chunk async for chunk in run_agent_loop_stream(
                query_info={"query": query, "chatMode": "react"},
                user_info={"userId": "user-1", "orgId": "org-1"},
                llm=run.llm, log=MagicMock(), retrieval_service=chat_state["retrieval_service"],
                graph_provider=_graph(), reranker_service=MagicMock(), config_service=MagicMock(),
            )
        ]


def _cards(frames: list[str]) -> list[dict[str, Any]]:
    return [
        json.loads(frame.split("data: ", 1)[1].strip())["toolData"]
        for frame in frames if frame.startswith("event: ask_user_question")
    ]


def _option_ids(card: dict[str, Any]) -> list[str]:
    return [o["id"] for o in card["questions"][0]["options"]]


# ---- the seam is off by default ----


def test_the_default_asks_nothing_and_costs_nothing() -> None:
    assert edition_services.pre_run_questions_budget(MagicMock()) == 0.0
    assert asyncio.run(edition_services.pre_run_questions(MagicMock(), None, 0.0)) is None


async def test_a_turn_without_the_seam_runs_as_before_and_never_searches_for_a_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = _installed(monkeypatch, _ask_from_own_search, budget=0.0)
    run, service = _Run(), _retrieval("r1", "r2")
    frames = await _agent_mode_turn(run, service=service, proceeds=True)
    assert called.calls == [] and service.search_with_filters.await_count == 0
    assert _cards(frames) == [] and run.finalizer.await_count == 1


# ---- a turn with no prefetch: the check runs its own search ----


async def test_in_agent_mode_the_check_searches_under_the_tools_scope_and_asks_one_card_with_nothing_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seam = _installed(monkeypatch, _ask_from_own_search)
    run, service = _Run(), _retrieval("r2", "r1")
    state = {
        "filters": {"apps": ["app-1", "app-2"], "kb": ["kb-1"], "strictScope": True, "entityFilters": {"x": ["1"]}},
        "user_info": {"userId": "user-1", "orgId": "org-1", "callerUserId": "caller-9"},
    }
    frames = await _agent_mode_turn(run, state=state, service=service)

    [card] = _cards(frames)
    assert _option_ids(card) == ["r1", "r2"]
    assert [o["kind"] for o in card["questions"][0]["options"]] == ["record", "record"]
    assert not run.ran() and run.model_calls() == 0
    # The check had no prefetch to reuse, and its one search is the one the tool would make.
    assert [prefetch for _, prefetch in seam.calls] == [None]
    service.search_with_filters.assert_awaited_once()
    kwargs = service.search_with_filters.await_args.kwargs
    assert kwargs["queries"] == [PLAIN_QUESTION]
    assert kwargs["caller_user_id"] == "caller-9" and kwargs["org_id"] == "org-1" and kwargs["user_id"] == "user-1"
    assert kwargs["filter_groups"]["strictScope"] is True
    assert kwargs["filter_groups"]["entityFilters"] == {"x": ["1"]}
    assert kwargs["limit"] == 33  # 100 // min(3 sources, 5): the tool's own limit for three sources
    assert kwargs["time_range"] is None and kwargs["virtual_record_ids_from_tool"] is None
    frames_text = "\n".join(frames)
    assert frames_text.count("event: ask_user_question") == 1 and frames[-1].startswith("event: complete")


async def test_the_pre_run_search_makes_the_same_call_as_the_knowledge_search_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same ``search_with_filters`` arguments (so the one admission it builds is the tool's), for a request with
    a scope, a strict scope, an entity filter and a caller."""
    filters = {"apps": ["app-1"], "kb": ["kb-1", "kb-2"], "strictScope": True, "entityFilters": {"d": ["hr"]}}

    def _state(service: MagicMock) -> dict[str, Any]:
        return {
            "org_id": "org-1", "user_id": "user-1", "filters": filters, "retrieval_service": service,
            "graph_provider": _graph(), "logger": logging.getLogger("t"),
            "user_info": {"callerUserId": "caller-9"},
        }

    tool_service = _retrieval()
    with contextlib.suppress(Exception):  # what the tool does after its search is not under test
        await _execute_search(_state(tool_service), "leave policy")
    pre_service = _retrieval()
    await mod.PreRunSearch(_state(pre_service), "leave policy")(None)

    assert tool_service.search_with_filters.await_count >= 1
    tool_kwargs = tool_service.search_with_filters.await_args_list[0].kwargs
    pre_kwargs = pre_service.search_with_filters.await_args.kwargs
    assert pre_kwargs == tool_kwargs


async def test_a_service_agents_pre_run_search_reads_under_the_agents_grants_not_the_callers() -> None:
    """A service agent's request checks records under the agent's knowledge identity, as its search tool does: a
    record only the person asking can read never reaches the check or its options."""

    def _state(service: MagicMock) -> dict[str, Any]:
        return {
            "org_id": "org-1", "user_id": "user-1", "knowledge_user_id": "agent-account-1", "filters": {},
            "retrieval_service": service, "graph_provider": _graph(), "logger": logging.getLogger("t"),
            "user_info": {"callerUserId": "user-1"},
        }

    tool_service = _retrieval()
    with contextlib.suppress(Exception):  # what the tool does after its search is not under test
        await _execute_search(_state(tool_service), "leave policy")
    pre_service = _retrieval()
    await mod.PreRunSearch(_state(pre_service), "leave policy")(None)

    pre_kwargs = pre_service.search_with_filters.await_args.kwargs
    assert pre_kwargs["user_id"] == "agent-account-1"
    assert pre_kwargs == tool_service.search_with_filters.await_args_list[0].kwargs


async def test_reusing_the_prefetch_alone_asks_nothing_in_agent_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: only search mode prefetches, so a check that reads only the prefetch never asks here."""
    assert INTERNAL_SEARCH_POLICY.prefetch_retrieval is True
    assert AGENT_POLICY.prefetch_retrieval is False
    run, service = _Run(), _retrieval("r1", "r2")
    _installed(monkeypatch, _ask_from_prefetch_only)
    frames = await _agent_mode_turn(run, service=service, proceeds=True)
    assert _cards(frames) == [] and service.search_with_filters.await_count == 0
    assert run.finalizer.await_count == 1


# ---- the streamed search-mode turn: a prefetch, or none for a question over a span of time ----


def _chat_kwargs(query: str, service: MagicMock, run: _Run) -> dict[str, Any]:
    config_service = AsyncMock()
    config_service.get_config.return_value = {"providers": []}
    return {
        "query_info": {"query": query, "chatMode": "internal_search", "filters": {}},
        "user_info": {"userId": "user-1", "orgId": "org-1"},
        "llm": run.llm, "policy": INTERNAL_SEARCH_POLICY, "log": MagicMock(), "retrieval_service": service,
        "graph_provider": _graph(), "reranker_service": MagicMock(), "config_service": config_service,
    }


async def _search_mode_turn(
    run: _Run, query: str, service: MagicMock, *, prefetch: PrefetchResult | None = None,
    previous: list[dict[str, Any]] | None = None,
) -> list[str]:
    chat_state = {
        "org_id": "org-1", "user_id": "user-1", "query": query, "has_ui_client": True,
        "retrieval_service": service, "graph_provider": _graph(),
        "previous_conversations": previous or [],
    }

    async def _create(self, context, llm, chat_mode, *, query, model_name="", model_key=None):  # noqa: ANN202
        return run.agent, MagicMock(constraints=[]), Goal(description="the request"), []

    def _start_prefetch(*args: Any, **kwargs: Any) -> asyncio.Future[Any] | None:  # noqa: ANN401
        if prefetch is None:
            return None
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        future.set_result(prefetch)
        return future

    sql, slack = (
        patch("app.agents.chat_modes.setup.fetch_user_connector_instances", new=AsyncMock(return_value=[])),
        patch("app.agents.chat_modes.setup.fetch_available_connectors", new=AsyncMock(return_value=[])),
    )
    with (
        patch("app.modules.agents.qna.chat_state.build_initial_state", return_value=chat_state),
        sql, slack,
        patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_create),
        patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=run.finalizer),
        patch("app.agents.agent_loop.stream_bridge.start_prefetch", new=_start_prefetch),
        patch("app.agents.agent_loop.stream_bridge.apply_and_read_prefetch", new=AsyncMock()),
        patch("app.agents.agent_loop.stream_bridge.emit_prefetch_retrieval_context", new=AsyncMock()),
    ):
        return [chunk async for chunk in run_chat_stream(**_chat_kwargs(query, service, run))]


def _prefetched(*record_ids: str) -> PrefetchResult:
    records = {f"v-{rid}": {"id": rid, "_key": rid} for rid in record_ids}
    return PrefetchResult(
        formatted_context="context", final_results=[], virtual_record_id_to_result=records,
        tool_records=list(records.values()), citation_ref_mapper=CitationRefMapper(), is_empty=False,
    )


async def test_a_question_over_a_span_of_time_has_no_prefetch_so_the_check_searches_for_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert timeline_replaces_prefetch(SPAN_QUESTION)
    assert not timeline_replaces_prefetch(PLAIN_QUESTION), "control: a plain question prefetches"
    seam = _installed(monkeypatch, _ask_from_own_search)
    run, service = _Run(), _retrieval("r1", "r2")
    frames = await _search_mode_turn(run, SPAN_QUESTION, service, prefetch=None)

    [card] = _cards(frames)
    assert _option_ids(card) == ["r1", "r2"]
    assert not run.ran() and run.model_calls() == 0
    assert [prefetch for _, prefetch in seam.calls] == [None]
    service.search_with_filters.assert_awaited_once()
    assert service.search_with_filters.await_args.kwargs["queries"] == [SPAN_QUESTION]


async def test_reusing_the_prefetch_alone_asks_nothing_for_a_question_over_a_span_of_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _installed(monkeypatch, _ask_from_prefetch_only)
    run = _Run()
    frames = await _search_mode_turn_proceeding(run, SPAN_QUESTION, _retrieval("r1", "r2"), prefetch=None)
    assert _cards(frames) == []


async def _search_mode_turn_proceeding(run: _Run, query: str, service: MagicMock, **kwargs: Any) -> list[str]:  # noqa: ANN401
    async def _stream(goal: Any, **kw: Any):  # noqa: ANN202, ANN401
        run.agent.last_stream_result = MagicMock(
            success=True, error=None, output="answer", needs_input=False, cancelled=False, confidence=None,
        )
        return
        yield  # pragma: no cover

    run.agent.stream = _stream
    run.finalizer = AsyncMock(return_value={"answer": "answer"})
    return await _search_mode_turn(run, query, service, **kwargs)


async def test_the_check_is_given_the_turns_prefetch_and_may_offer_only_its_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seam = _installed(monkeypatch, _ask_from_prefetch_only)
    run, service = _Run(), _retrieval()
    prefetch = _prefetched("p1", "p2")
    frames = await _search_mode_turn(run, PLAIN_QUESTION, service, prefetch=prefetch)

    [card] = _cards(frames)
    assert _option_ids(card) == ["p1", "p2"]
    assert [p for _, p in seam.calls] == [prefetch]
    assert service.search_with_filters.await_count == 0
    assert not run.ran() and run.model_calls() == 0


# ---- when the turn may not open with a card ----


@pytest.mark.parametrize(
    "case",
    ["no_ui_client", "card_reply", "typed_card_reply", "approval_reply", "cards_used", "one_card_left"],
)
async def test_a_turn_that_may_not_show_a_card_does_not_run_the_check(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    seam = _installed(monkeypatch, _ask_from_own_search)
    shown = {"role": "bot_response", "content": "q", "tool_results": [
        {"tool_name": "internaltools__ask_user_question", "result": json.dumps({"questions": []})},
    ]}
    state: dict[str, Any] = {}
    query = PLAIN_QUESTION
    if case == "no_ui_client":
        state["has_ui_client"] = False
    if case == "card_reply":
        query = "User selections:\nQ: Which copy?\nA: Copy 1"
    # Typed words the factory took as the answer to the card shown, and the answer to an approval card.
    resume = {
        "typed_card_reply": {"ask_user_question_resume": "Q: Which copy?\nA: the March one"},
        "approval_reply": {RESUMING: True},
    }.get(case)
    if case in {"cards_used", "one_card_left"}:
        state["previous_conversations"] = [
            {"role": "user_query", "content": "ask"}, shown,
            *([{"role": "user_query", "content": "again"}, shown] if case == "cards_used" else []),
        ]
    run = _Run()
    await _agent_mode_turn(run, state=state, query=query, proceeds=True, resume=resume)
    if case == "one_card_left":
        assert len(seam.calls) == 1, "control: a request that has used one of its two cards may still ask"
    else:
        assert seam.calls == []


# ---- the check never decides the turn (fail closed) ----


async def _raises(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    raise RuntimeError("search backend said: the user's message was 'secret-text'")


async def _hangs(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await asyncio.sleep(30)


async def _offers_an_unadmitted_record(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await ctx.search(None)
    return _card("r1", "not-admitted")


async def _asks_two(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await ctx.search(None)
    return [*_card("r1", "r2"), *_card("r1", "r2")]


async def _malformed(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await ctx.search(None)
    return [{"question": "Which?", "options": [{"label": "no id"}, {"label": "also none"}]}]


async def _not_json(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await ctx.search(None)
    return [{"question": "Which?", "options": [{"id": "r1", "label": object()}]}]


async def _searches_twice(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
    await ctx.search(None)
    await ctx.search("another")
    return _card("r1", "r2")


@pytest.mark.parametrize(
    ("impl", "reason"),
    [
        (_raises, "error"), (_hangs, "timeout"), (_offers_an_unadmitted_record, "invalid"), (_asks_two, "invalid"),
        (_malformed, "invalid"), (_not_json, "invalid"), (_searches_twice, "error"),
    ],
    ids=lambda v: getattr(v, "__name__", v),
)
async def test_a_check_that_fails_asks_nothing_and_the_turn_runs_as_it_would_have(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, impl: Any, reason: str,  # noqa: ANN401
) -> None:
    _installed(monkeypatch, impl)
    run = _Run()
    with caplog.at_level(logging.WARNING):
        frames = await _agent_mode_turn(run, proceeds=True)
    assert _cards(frames) == []
    assert run.finalizer.await_count == 1, "the turn ran"
    [line] = [r for r in caplog.records if r.getMessage() == "pre_run_questions.failed"]
    assert getattr(line, "reason", None) == reason
    assert_not_logged(caplog.records, "secret-text", "not-admitted")


async def test_a_stop_during_the_check_ends_the_turn_stopped_and_shows_no_card(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _stopped_while_checking(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
        card = await _ask_from_own_search(ctx, prefetch)
        ctx.request.cancellation_token.cancel()  # Stop acknowledged: the token is set, the task is not cancelled
        return card

    _installed(monkeypatch, _stopped_while_checking)
    run = _Run()
    run.finalizer = AsyncMock(return_value={"answer": ""})
    frames = await _agent_mode_turn(run)
    assert _cards(frames) == []
    assert not run.stream.called, "nothing runs after the stop"
    run.finalizer.assert_awaited_once()
    assert run.finalizer.await_args.kwargs["agent_cancelled"] is True


async def test_a_disconnect_during_the_check_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cancelled(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
        raise asyncio.CancelledError

    task = asyncio.ensure_future(_padded(_cancelled, ReviewClock()))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _context() -> AgentContext:
    return AgentContext.from_chat_state(
        {"org_id": "org-1", "user_id": "user-1", "query": "q", "retrieval_service": _retrieval("r1", "r2"),
         "graph_provider": _graph()},
        event_sink=MagicMock(), protocol="legacy",
    )


async def _padded(impl: Any, clock: ReviewClock, *, budget: float = 1.0) -> Any:  # noqa: ANN401
    with patch.object(edition_services, "pre_run_questions", stamped_check(impl), create=True):
        return await pre_run_question(_context(), "q", None, budget=budget)


async def _after_spending(clock: ReviewClock, seconds: float, impl: Any) -> Any:  # noqa: ANN401
    async def _impl(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
        clock.now += seconds
        return await impl(ctx, prefetch)

    return _impl


@pytest.mark.parametrize(
    ("impl", "spent"),
    [
        (_ask_from_own_search, 0.2), (_ask_from_own_search, 0.9), (_raises, 0.0), (_raises, 0.6),
        (_offers_an_unadmitted_record, 0.3), (_asks_two, 0.1),
    ],
    ids=lambda v: getattr(v, "__name__", v),
)
async def test_every_outcome_returns_after_the_same_budget(impl: Any, spent: float, _review_clock: ReviewClock) -> None:  # noqa: ANN401
    clock = _review_clock
    start = clock.now
    await _padded(await _after_spending(clock, spent, impl), clock, budget=1.0)
    assert clock.now - start == pytest.approx(1.0)


async def test_a_timeout_returns_after_the_budget_too(_review_clock: ReviewClock) -> None:
    clock = _review_clock
    start = clock.now
    assert await _padded(_hangs, clock, budget=0.02) is None
    assert clock.now - start == pytest.approx(0.02)


async def test_returning_early_would_be_seen_in_the_time_it_takes() -> None:
    """Control: a wrapper that returns at once on failure takes a different time from one that answers."""

    async def naive(impl: Any, clock: ReviewClock) -> Any:  # noqa: ANN401
        try:
            return await impl(PreRunContext(_context(), "q", mod.PreRunSearch({}, "q")), None)
        except Exception:
            return None

    failing, answering = ReviewClock(), ReviewClock()
    await naive(await _after_spending(failing, 0.0, _raises), failing)
    await naive(await _after_spending(answering, 0.7, _raises), answering)
    assert failing.now != answering.now


async def test_a_cancelled_turn_does_not_wait_out_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    running = asyncio.Event()

    async def _waits(ctx: PreRunContext, prefetch: PrefetchResult | None) -> Any:  # noqa: ANN401
        running.set()
        await asyncio.sleep(60)

    import time

    from app.modules.retrieval import retrieved_review as rr

    monkeypatch.setattr(rr, "_monotonic", time.monotonic)  # the real clock: the turn is cancelled while it waits
    monkeypatch.setattr(rr, "_sleep", asyncio.sleep)
    task = asyncio.ensure_future(_padded(_waits, ReviewClock(), budget=30.0))
    await running.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_budget_that_cannot_be_read_or_is_not_positive_skips_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    seam = _installed(monkeypatch, _ask_from_own_search)
    for bad in (0, -1.0, float("nan"), float("inf")):
        monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context, bad=bad: bad, raising=False)
        assert await pre_run_question(_context(), "q", None) is None

    def _boom(context: object) -> float:
        raise RuntimeError("config down")

    monkeypatch.setattr(edition_services, "pre_run_questions_budget", _boom, raising=False)
    assert await pre_run_question(_context(), "q", None) is None
    assert seam.calls == []


# ---- what a question may be ----


def test_a_question_offers_only_the_records_that_were_admitted() -> None:
    asked = validated_questions(_card("a", "b"), {"a", "b", "c"})
    assert asked is not None and [(o["id"], o["label"]) for o in asked[0]["options"]] == [("a", "Option 1"), ("b", "Option 2")]
    assert validated_questions(None, set()) is None and validated_questions([], set()) is None
    for bad in (_card("a", "z"), _card("a", "b") * 2, "text", [None], [{"question": "q", "options": "a"}]):
        with pytest.raises(mod.InvalidQuestions):
            validated_questions(bad, {"a", "b"})


def test_an_option_that_is_a_record_carries_it_as_its_record_id() -> None:
    # The card is filtered per reader by this field, so it is never left off an option.
    asked = validated_questions(_card("a", "b"), {"a", "b"})
    assert asked is not None
    assert [o["recordId"] for o in asked[0]["options"]] == ["a", "b"]
    given = _card("a", "b")
    given[0]["options"][0]["recordId"] = "a"
    assert validated_questions(given, {"a", "b"}) is not None


@pytest.mark.parametrize("other", ["b", "not-admitted", "", 7])
def test_an_option_naming_another_record_than_its_id_is_refused(other: Any) -> None:  # noqa: ANN401
    given = _card("a", "b")
    given[0]["options"][0]["recordId"] = other
    with pytest.raises(mod.InvalidQuestions):
        validated_questions(given, {"a", "b"})


# ---- no text taken from a record is stored ----


_TITLE = "Withdrawn planning memo"


def test_question_text_naming_a_record_is_refused() -> None:
    raw = [{"question": f"Which copy of '{_TITLE}' do you mean?", "options": [
        {"id": "rec-a", "label": "Option 1"}, {"id": "rec-b", "label": "Option 2"}]}]
    with pytest.raises(mod.InvalidQuestions):
        validated_questions(raw, {"rec-a", "rec-b"})


@pytest.mark.parametrize(
    ("where", "change"),
    [
        ("header", lambda q: q.__setitem__("header", _TITLE)),
        ("question description", lambda q: q.__setitem__("description", _TITLE)),
        ("a field no card has", lambda q: q.__setitem__("note", _TITLE)),
        ("option label", lambda q: q["options"][0].__setitem__("label", _TITLE)),
        ("label of another number", lambda q: q["options"][0].__setitem__("label", "Option 2")),
        ("option description", lambda q: q["options"][0].__setitem__("description", _TITLE)),
        ("a field no option has", lambda q: q["options"][1].__setitem__("title", _TITLE)),
        ("option kind", lambda q: q["options"][1].__setitem__("kind", "Withdrawn memo")),
    ],
)
def test_a_card_of_records_holds_only_neutral_text(where: str, change: Callable[[dict[str, Any]], None]) -> None:
    raw = _card("a", "b")
    change(raw[0])
    with pytest.raises(mod.InvalidQuestions):
        validated_questions(raw, {"a", "b"})


@pytest.mark.parametrize("value", [_TITLE, "", 1, None])
def test_a_multi_select_that_is_not_a_boolean_is_refused(value: Any) -> None:  # noqa: ANN401
    raw = _card("a", "b")
    raw[0]["multiSelect"] = value
    with pytest.raises(mod.InvalidQuestions):
        validated_questions(raw, {"a", "b"})


@pytest.mark.parametrize("value", [True, False])
def test_a_boolean_multi_select_is_kept(value: bool) -> None:
    raw = _card("a", "b")
    raw[0]["multiSelect"] = value
    asked = validated_questions(raw, {"a", "b"})
    assert asked is not None and asked[0]["multiSelect"] is value


def _leaves(value: Any, at: str = "") -> list[tuple[str, Any]]:  # noqa: ANN401
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item, f"{at}[]")]
    if isinstance(value, dict):
        return [leaf for key, item in value.items() for leaf in _leaves(item, f"{at}.{key}" if at else key)]
    return [(at, value)]


def test_the_stored_card_of_records_has_only_neutral_fields() -> None:
    """The card a pre-run question stores (``supplied_question_payload`` of the validated question), field by field.
    A field added to it fails here until it is listed with what it may hold."""
    from app.agents.actions.internal_tools.intrim_tools import supplied_question_payload
    from app.agents.agent_loop.parked_turn import with_expiry

    asked = validated_questions(_card("a", "b"), {"a", "b"})
    assert asked is not None
    stored = with_expiry(supplied_question_payload("the person's own request", asked))
    allowed: dict[str, Callable[[Any], bool]] = {
        "name": lambda v: v == "ask_user_question",
        # The person's own words, never a record's.
        "userIntent": lambda v: v == "the person's own request",
        "expiresAt": lambda v: isinstance(v, str),
        "questions[].uuid": lambda v: isinstance(v, str),
        "questions[].question": lambda v: v == RECORD_CHOICE_QUESTION,
        "questions[].multiSelect": lambda v: v is False,
        "questions[].options[].id": lambda v: v in {"a", "b"},
        "questions[].options[].recordId": lambda v: v in {"a", "b"},
        "questions[].options[].label": lambda v: v in {"Option 1", "Option 2"},
        "questions[].options[].isUserInput": lambda v: v is False,
        "questions[].options[].kind": lambda v: v == "record",
    }
    for field, value in _leaves(stored):
        assert field in allowed, f"{field} is not a neutral card field"
        assert allowed[field](value), f"{field} holds {value!r}"


def test_the_reply_to_a_card_of_records_is_rebuilt_neutral() -> None:
    """The reply the model reads for a card of records names options by number, whatever the saved card's labels say,
    and a reply whose ids do not check keeps no word of the client's text."""
    from app.agents.agent_loop.card_answers import CardAnswer, card_selections_text

    card = {"questions": [{"uuid": "q-1", "question": f"Which copy of {_TITLE}?", "options": [
        {"id": "a", "label": _TITLE, "recordId": "a"}, {"id": "b", "label": "Other", "recordId": "b"}]}]}
    history = [{"role": "bot_response", "tool_results": [
        {"tool_name": "internaltools__ask_user_question", "result": json.dumps(card), "status": "success"}]}]
    sent = f'User selections:\n1. "Which copy of {_TITLE}?" → {_TITLE}'
    picked = card_selections_text(history, (CardAnswer("q-1", ("a",)),), sent)
    assert picked == f'User selections:\n1. "{RECORD_CHOICE_QUESTION}" → Option 1'
    unchecked = card_selections_text(history, (), sent)
    assert _TITLE not in unchecked
    assert unchecked == f'User selections:\n1. "{RECORD_CHOICE_QUESTION}" → a choice was made'
    assert card_selections_text(history, (), "neither, use last year") == "neither, use last year"
