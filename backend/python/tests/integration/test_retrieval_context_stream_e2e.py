"""`includeRetrievalContext` end to end through `askAIStream`: the measurement
frames appear only when asked for, never change the answer or the rest of the
stream, and a fault in them never costs the user the answer."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from app.api.routes.chatbot import askAIStream
from tests.integration.test_agent_turn_limit_e2e import (  # noqa: F401  (fixture)
    _TOOL,
    _answer,
    _request,
    _route_kwargs,
    _ScriptedChatModel,
    chat_model,
)
from tests.integration.test_chat_stream_agent_loop_e2e import (  # noqa: F401  (fixture)
    _bound_as_auth,
    _drain,
    _events_by_name,
)
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - a fixture, used by name

# These call the route handler directly, below the route guard.
pytestmark = pytest.mark.usefixtures("loop_caller_verified")


@pytest.fixture(autouse=True)
def measurement_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The measurement frames are an admin's: Node answers the caller's stored role as admin."""
    from unittest.mock import AsyncMock

    from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

    answer = AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, role="admin"))
    monkeypatch.setattr("app.api.middlewares.auth.fetch_caller_role", answer)

_QUESTION = "Which tools can search indexed knowledge?"
_ANSWER = "The knowledge search tool can."
_TELEMETRY = {"retrieval_context", "run_usage"}


def _script() -> list[AIMessage]:
    return [
        AIMessage(content="", tool_calls=[
            {"name": _TOOL, "args": {"query": "search indexed knowledge"}, "id": "call-1"},
        ]),
        AIMessage(content=_ANSWER),
    ]


async def _stream(**body: Any) -> dict[str, list[dict]]:  # noqa: ANN401
    request = _request({"query": _QUESTION, "chatMode": "agent", **body})
    return _events_by_name(await _drain(await askAIStream(request=request, **_route_kwargs())))


def _custom(events: dict[str, list[dict]], name: str) -> list[dict]:
    return [e["value"] for e in events.get("CUSTOM", []) if e.get("name") == name]


def _without_telemetry(events: dict[str, list[dict]]) -> dict[str, int]:
    """Event counts by name, CUSTOM telemetry frames left out."""
    counts = {name: len(frames) for name, frames in events.items() if name != "CUSTOM"}
    other_custom = [e for e in events.get("CUSTOM", []) if e.get("name") not in _TELEMETRY]
    if other_custom:
        counts["CUSTOM"] = len(other_custom)
    return counts


class TestRetrievalContextOnTheStream:
    async def test_no_frames_unless_asked_for(self, chat_model: _ScriptedChatModel) -> None:  # noqa: F811  (fixture imported above)
        chat_model.responses = _script()

        events = await _stream()

        assert _answer(events) == _ANSWER
        assert _custom(events, "retrieval_context") == []
        assert _custom(events, "run_usage") == []

    async def test_frames_change_nothing_else_on_the_stream(self, chat_model: _ScriptedChatModel) -> None:  # noqa: F811  (fixture imported above)
        chat_model.responses = _script()
        plain = await _stream()
        chat_model.responses, chat_model.calls = _script(), []

        measured = await _stream(includeRetrievalContext=True)

        assert _answer(measured) == _answer(plain) == _ANSWER
        assert _without_telemetry(measured) == _without_telemetry(plain)
        [usage] = _custom(measured, "run_usage")
        assert usage["llmCalls"] == 2
        assert usage["turns"] == 1, "one tool round; the final reply is not a round"
        assert len(usage["calls"]) == 2
        prefetch = [f for f in _custom(measured, "retrieval_context") if f["source"] == "prefetch"]
        assert len(prefetch) == 1, "one prefetch frame per opted-in turn, even when it ran nothing"

    async def test_a_fault_in_the_trace_still_delivers_the_answer(self, chat_model: _ScriptedChatModel) -> None:  # noqa: F811  (fixture imported above)
        chat_model.responses = _script()

        with patch(
            "app.agents.agent_loop.retrieval_ledger.RetrievalContextLedger.take_delta",
            side_effect=RuntimeError("ledger bug"),
        ), patch(
            "app.agents.agent_loop.protocol.run_usage.RunUsagePayload.from_ledger",
            side_effect=RuntimeError("usage bug"),
        ):
            events = await _stream(includeRetrievalContext=True)

        assert _answer(events) == _ANSWER
        assert _custom(events, "retrieval_context") == []
        assert _custom(events, "run_usage") == []



class TestRunUsageOnEveryExit:
    """The frame goes out however the turn ends, and only once."""

    async def test_a_clarifying_question_still_reports_the_turn(
        self, chat_model: _ScriptedChatModel,  # noqa: F811  (fixture imported above)
    ) -> None:
        from app.agents.actions.internal_tools.intrim_tools import (
            AskUserQuestionItemInput,
        )
        from app.agents.agent_loop.factory import PipesHubAgentFactory

        chat_model.responses = _script()
        create = PipesHubAgentFactory.create

        async def create_then_ask(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            agent, runtime, goal, _questions = await create(self, *args, **kwargs)
            question = AskUserQuestionItemInput(question="Which quarter?", options=["Q1", "Q2", "Q3"])
            return agent, runtime, goal, [question]

        with patch.object(PipesHubAgentFactory, "create", create_then_ask):
            events = await _stream(includeRetrievalContext=True)

        assert "RUN_ERROR" not in events, events.get("RUN_ERROR")
        [usage] = _custom(events, "run_usage")
        assert "turns" not in usage, "the loop never ran"
        assert chat_model.calls == [], "no model call was made"

    async def test_a_failure_after_the_frame_sends_no_second_one(
        self, chat_model: _ScriptedChatModel,  # noqa: F811  (fixture imported above)
    ) -> None:
        chat_model.responses = _script()

        with patch(
            "app.agents.agent_loop.respond.AnswerFinalizer.run", side_effect=RuntimeError("finalizer bug"),
        ):
            events = await _stream(includeRetrievalContext=True)

        assert len(_custom(events, "run_usage")) == 1
        assert "RUN_ERROR" in events


class TestTheFlagIsDecidedBeforeTheStreamOpens:
    """The response status is still open when the flag is decided, so a token Node refuses is a 401 on the
    streaming route too, never a 200 stream that breaks; an unread role still answers, without the frames."""

    async def test_a_refused_token_is_401_before_the_stream_starts(
        self, chat_model: _ScriptedChatModel, monkeypatch: pytest.MonkeyPatch,  # noqa: F811  (fixture imported above)
    ) -> None:
        from unittest.mock import AsyncMock

        from app.api.middlewares import auth
        from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

        chat_model.responses = _script()
        monkeypatch.setattr(auth, "fetch_caller_role", AsyncMock(return_value=CallerRole(CallerRoleStatus.REJECTED)))
        request = _request({"query": _QUESTION, "chatMode": "agent", "includeRetrievalContext": True})
        with pytest.raises(auth.AuthRejected) as refused:
            await askAIStream(request=request, **_route_kwargs())
        assert refused.value.status_code == 401

    async def test_an_unread_role_answers_without_the_frames(
        self, chat_model: _ScriptedChatModel, monkeypatch: pytest.MonkeyPatch,  # noqa: F811  (fixture imported above)
    ) -> None:
        from unittest.mock import AsyncMock

        from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

        chat_model.responses = _script()
        monkeypatch.setattr(
            "app.api.middlewares.auth.fetch_caller_role", AsyncMock(return_value=CallerRole(CallerRoleStatus.UNKNOWN)),
        )
        events = await _stream(includeRetrievalContext=True)
        assert _answer(events) == _ANSWER
        assert _custom(events, "run_usage") == []

    async def test_a_members_flag_is_dropped_on_the_route(
        self, chat_model: _ScriptedChatModel, monkeypatch: pytest.MonkeyPatch,  # noqa: F811  (fixture imported above)
    ) -> None:
        from unittest.mock import AsyncMock

        from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus

        chat_model.responses = _script()
        monkeypatch.setattr(
            "app.api.middlewares.auth.fetch_caller_role",
            AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, role="member")),
        )
        events = await _stream(includeRetrievalContext=True)
        assert _answer(events) == _ANSWER
        assert _custom(events, "run_usage") == []
        assert _custom(events, "retrieval_context") == []
