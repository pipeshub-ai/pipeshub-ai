"""A chat extension can look at a request before the run's goal is made (`ChatExtension.before_goal`), in every mode, with the
run's model. Here it adds what the assistant said before to the history."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agent_loop_lib.core.messages import ToolCall
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop.router import select_loop_and_goal
from app.modules.agents.chat_extension import ChatExtension
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

CLARIFY = '```clarify\n{"user_intent": "Greet someone", "questions": [{"question": "Whom?", "options": [{"label": "Ann"}, {"label": "Bo"}]}]}\n```'


class _Adds(ChatExtension):
    def __init__(self, *, settles: bool) -> None:
        self.settles = settles
        self.seen: list[tuple[str, object]] = []

    async def before_goal(self, context: AgentContext, query: str, llm: Any) -> bool:  # noqa: ANN401
        self.seen.append((query, llm))
        context.previous_conversations = [
            {"role": "user_query", "content": "how do they say hello?"}, {"role": "bot_response", "content": "They say moin."},
        ]
        return self.settles


async def _select(
    monkeypatch: pytest.MonkeyPatch, extension: ChatExtension, *, mode: str = "react", resume: bool = False, says: str = "Say hi.\nreact",
    **context: Any,  # noqa: ANN401
) -> tuple[ScriptedTransport, FakeChatModel, list[Any]]:
    """The intent call, the model and the questions back of a turn that says "hi"."""
    monkeypatch.setattr("app.agents.agent_loop.router.get_chat_extension", lambda: extension)
    transport, llm = ScriptedTransport().add_tool_call(ToolCall(id="tc1", name="task_complete", arguments={"output": says})), FakeChatModel()
    registry = TransportRegistry()
    registry.register("langchain", lambda: transport)
    _, _, clarifying, _ = await select_loop_and_goal(
        chat_mode=mode, query="hi", llm=llm, context=make_context(**context), transport_registry=registry, resume=resume,
    )
    return transport, llm, clarifying


@pytest.mark.parametrize(("mode", "intent_calls"), [("quick", 0), ("react", 1), ("planExecute", 1), ("deep", 1), ("auto", 1)])
async def test_it_is_asked_once_in_every_mode_and_the_intent_call_reads_what_it_added(
    monkeypatch: pytest.MonkeyPatch, mode: str, intent_calls: int,
) -> None:
    extension = _Adds(settles=False)
    transport, llm, _ = await _select(monkeypatch, extension, mode=mode)
    assert extension.seen == [("hi", llm)]
    assert ["They say moin." in str(call["messages"]) for call in transport.calls] == [True] * intent_calls


@pytest.mark.parametrize("settles", [True, False])
async def test_only_a_request_it_settles_is_asked_no_question_back(monkeypatch: pytest.MonkeyPatch, *, settles: bool) -> None:
    _, _, clarifying = await _select(monkeypatch, _Adds(settles=settles), says=CLARIFY)
    assert bool(clarifying) is not settles


async def test_by_default_nothing_is_asked_added_or_settled(monkeypatch: pytest.MonkeyPatch) -> None:
    transport, llm, clarifying = await _select(monkeypatch, ChatExtension(), says=CLARIFY, previous_conversations=[])
    assert llm.ainvoke_calls == [] and len(transport.calls) == 1 and clarifying


@pytest.mark.parametrize(
    "turn", [{"mode": "quick", "resume": True}, {"resume": True}, {"mode": "auto", "resume": True}, {"tool_approval": {"approvalId": "a", "decision": "allow"}}],
)
async def test_a_turn_that_answers_a_card_goes_on_without_it(monkeypatch: pytest.MonkeyPatch, turn: dict[str, Any]) -> None:
    extension = _Adds(settles=False)
    _, _, clarifying = await _select(monkeypatch, extension, says=CLARIFY, **turn)
    assert extension.seen == [] and clarifying == []
