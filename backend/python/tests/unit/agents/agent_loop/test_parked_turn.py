"""`parked_turn`: a turn that stopped for the person (an approval card or an ask-user question) is
kept as the model had it and put back, in place of the history's summarised copy, for the request
that answers it."""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

from app.agent_loop_lib.context.manager import ContextManager
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop.factory import inject_ask_user_question_resume
from tests.unit.agents.adapter.conftest import make_context

_QUESTION = "Create a page in Testspace, then ask me whether to add a footer comment"
_PAGE = "Created page 98765 in space TS."
_KEY = "/services/agents/parked-turns/conv-1/user-1"
_CREATE = ToolCall(id="c1", name="mcp_atlassian_createConfluencePage", arguments={"title": "Plan"})


def _ask(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name="internaltools__ask_user_question", arguments={"questions": [{"question": "Comment?"}]})


class _Store:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, *, keep_in_cache: bool = True) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.values.get(key, default))

    async def set_config(self, key: str, value: Any, *, ttl_seconds: int | None = None, keep_in_cache: bool = True) -> bool:  # noqa: ANN401
        self.values[key] = copy.deepcopy(value)
        self.ttls[key] = ttl_seconds
        return True


def _context(store: _Store, **overrides: Any) -> Any:  # noqa: ANN401
    return make_context(config_service=store, conversation_id="conv-1", **overrides)


async def _history(*messages: Message) -> ContextManager:
    history = ContextManager()
    for message in messages:
        await history.add(message)
    return history


def _as_the_model_had_it(page: str = _PAGE) -> list[Message]:
    return [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE]),
        ToolMessage(content=page, tool_call_id="c1"),
        AssistantMessage(content="", tool_calls=[_ask("q1")]),
        ToolMessage(content='{"questions": ["Comment?"]}', tool_call_id="q1"),
    ]


def _as_the_history_has_it() -> list[Message]:
    """The next request's copy of the same turn: each result only as its summary."""
    return [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE]),
        ToolMessage(content="Plan", tool_call_id="c1"),
        AssistantMessage(content="", tool_calls=[_ask("q1")]),
        ToolMessage(content="Asked 1 question", tool_call_id="q1"),
    ]


async def _keep_question(store: _Store, run: list[Message] | None = None) -> None:
    agent = SimpleNamespace(
        context=await _history(*(run or _as_the_model_had_it())), visible_tools={"mcp_atlassian_createConfluencePage"},
    )
    await parked_turn.keep_question(_context(store), agent)  # type: ignore[arg-type]


async def test_an_answered_question_carries_on_with_the_turn_as_the_model_had_it() -> None:
    store = _Store()
    await _keep_question(store)
    context = _context(store)
    agent = SimpleNamespace(context=await _history(*_as_the_history_has_it()))

    await parked_turn.restore_question(context, agent.context)
    await inject_ask_user_question_resume(agent, 'User selections:\n1. "Comment?" → yes')  # type: ignore[arg-type]

    messages = await agent.context.messages()
    assert any(isinstance(m, ToolMessage) and m.content == _PAGE for m in messages)
    assert isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "q1" and "yes" in messages[-1].content
    assert context.tool_state[parked_turn.VISIBLE_TOOLS] == ["mcp_atlassian_createConfluencePage"]
    assert store.ttls[_KEY] == parked_turn.QUESTION_TTL_SECONDS


async def test_an_earlier_answer_in_the_history_is_not_taken_for_the_question() -> None:
    """The history keeps each answer to a question as a user message; the turn still starts at the
    person's question, so the calls before that answer aren't there twice."""
    store = _Store()
    run = [
        *_as_the_model_had_it()[:3],
        AssistantMessage(content="", tool_calls=[_ask("q0")]),
        ToolMessage(content='{"status": "answered"}', tool_call_id="q0"),
        *_as_the_model_had_it()[3:],
    ]
    await _keep_question(store, run)
    history = await _history(
        *_as_the_history_has_it()[:3],
        AssistantMessage(content="", tool_calls=[_ask("q0")]),
        ToolMessage(content="Asked 1 question", tool_call_id="q0"),
        UserMessage(content='User selections:\n1. "Which space?" → Testspace'),
        *_as_the_history_has_it()[3:],
    )

    await parked_turn.restore_question(_context(store), history)

    messages = await history.messages()
    assert [c.id for m in messages if isinstance(m, AssistantMessage) for c in m.tool_calls or []] == ["c1", "q0", "q1"]
    assert [m.content for m in messages if isinstance(m, UserMessage)] == [_QUESTION]


async def test_someone_elses_answer_gets_no_turn() -> None:
    store = _Store()
    await _keep_question(store)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, user_id="user-2"), history, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


async def test_an_answer_from_another_workspace_gets_no_turn() -> None:
    store = _Store()
    await _keep_question(store)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, org_id="org-2"), history, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


async def test_a_later_question_does_not_get_an_earlier_turn() -> None:
    store = _Store()
    await _keep_question(store)
    later = [*_as_the_history_has_it()[:3], AssistantMessage(content="", tool_calls=[_ask("q2")])]

    assert await parked_turn.restore(_context(store), await _history(*later), call_id="q2") is None


async def test_one_record_answers_an_approval_and_a_question_from_the_same_run() -> None:
    store = _Store()
    context = _context(store)
    agent = SimpleNamespace(visible_tools=set(), context=await _history(
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE, _ask("q1")]),
        ToolMessage(content="Waiting for your approval to run createConfluencePage on Atlassian.", tool_call_id="c1"),
        ToolMessage(content='{"questions": ["Comment?"]}', tool_call_id="q1"),
    ))

    await parked_turn.keep(context, agent, call_id="c1", ttl_seconds=60)  # type: ignore[arg-type]
    await parked_turn.keep_question(context, agent)  # type: ignore[arg-type]

    assert store.values[_KEY]["callIds"] == ["c1", "q1"]
    assert store.ttls[_KEY] == parked_turn.QUESTION_TTL_SECONDS
    copy_of_the_turn = [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE, _ask("q1")]),
        ToolMessage(content="Waiting for your approval to run createConfluencePage on Atlassian.", tool_call_id="c1"),
        ToolMessage(content="Asked 1 question", tool_call_id="q1"),
    ]
    for call_id in ("c1", "q1"):
        assert await parked_turn.restore(_context(store), await _history(*copy_of_the_turn), call_id=call_id) == []


async def test_a_turn_the_history_no_longer_carries_is_never_put_back() -> None:
    """Its reply was removed, or blanked because the person can't read what it used any more: the
    kept turn would bring that back."""
    store = _Store()
    await _keep_question(store)
    blanked = await _history(UserMessage(content=_QUESTION), AssistantMessage(content="This answer used content you can no longer access."))

    assert await parked_turn.restore(_context(store), blanked, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) for m in await blanked.messages())


async def test_a_long_result_is_kept_cut() -> None:
    store = _Store()
    await _keep_question(store, _as_the_model_had_it(page="x" * 30_000))

    kept_result = store.values[_KEY]["messages"][1]["content"]
    assert kept_result.endswith("[result cut]") and len(kept_result) < 21_000


async def test_an_unreadable_kept_turn_is_one_line_without_its_content(caplog) -> None:
    store = _Store()
    await _keep_question(store)
    store.values[_KEY]["messages"][0] = {"role": "user", "content": {"words": "the person's own words"}}

    with caplog.at_level("DEBUG", logger=parked_turn.logger.name):
        assert await parked_turn.restore(_context(store), await _history(*_as_the_history_has_it()), call_id="q1") is None

    (record,) = [r for r in caplog.records if r.getMessage() == "parked_turn.read_failed"]
    assert getattr(record, "error_type", None) and getattr(record, "error_message", None) is None
    assert "the person's own words" not in (record.exc_text or "") + str(vars(record))


async def test_each_person_in_a_conversation_keeps_their_own_turn() -> None:
    store = _Store()
    await _keep_question(store)
    other = SimpleNamespace(context=await _history(*_as_the_model_had_it(page="Created page 11111.")), visible_tools=set())
    await parked_turn.keep_question(_context(store, user_id="user-2"), other)  # type: ignore[arg-type]

    for user_id, page in (("user-1", _PAGE), ("user-2", "Created page 11111.")):
        history = await _history(*_as_the_history_has_it())
        assert await parked_turn.restore(_context(store, user_id=user_id), history, call_id="q1") is not None
        assert next(m.content for m in await history.messages() if isinstance(m, ToolMessage)) == page


async def test_a_turn_kept_under_the_old_conversation_key_still_carries_on() -> None:
    store = _Store()
    await _keep_question(store)
    store.values["/services/agents/parked-turns/conv-1"] = store.values.pop(_KEY)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, user_id="user-2"), history, call_id="q1") is None
    assert await parked_turn.restore(_context(store), history, call_id="q1") == ["mcp_atlassian_createConfluencePage"]
    assert any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


class _Recording:
    """A request label that keeps which tool results it was told are covered by earlier rows."""

    labels = True

    def __init__(self) -> None:
        self.covered: list[str] = []

    def history_results(self, call_ids: Any) -> None:  # noqa: ANN401
        self.covered.extend(call_ids)


async def test_the_results_put_back_are_covered_as_the_historys_own_are() -> None:
    """The run that asked called a silent tool on its way (`c0`, the stub of a tool the asker hasn't connected): it
    shows in no step, so the history's copy of the turn holds none for it. Put back for the answer, that result is the
    earlier run's, whose row the answer names as a parent: the label is told so, as it is of the history's own results,
    so it stays complete."""
    from app.modules.agents.privacy.ledger import bind_ledger

    store = _Store()
    stub = ToolCall(id="c0", name="slack__not_connected", arguments={})
    run = [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[stub]),
        ToolMessage(content="Slack: not connected (the user can connect it).", tool_call_id="c0"),
        *_as_the_model_had_it()[1:],
    ]
    await _keep_question(store, run)
    history = await _history(*_as_the_history_has_it())
    ledger = _Recording()

    with bind_ledger(ledger):  # type: ignore[arg-type]
        await parked_turn.restore_question(_context(store), history)

    restored = [m.tool_call_id for m in await history.messages() if isinstance(m, ToolMessage)]
    assert restored == ["c0", "c1", "q1"]
    assert sorted(ledger.covered) == ["c0", "c1", "q1"]


async def test_nothing_is_said_covered_when_nothing_is_put_back() -> None:
    from app.modules.agents.privacy.ledger import bind_ledger

    store = _Store()
    await _keep_question(store)
    ledger = _Recording()
    # Someone else's answer: their turn is never put back, so none of its results are covered by this request.
    history = await _history(*_as_the_history_has_it())
    with bind_ledger(ledger):  # type: ignore[arg-type]
        await parked_turn.restore_question(_context(store, user_id="someone-else"), history)
    assert ledger.covered == []
