"""A durable run's question before the model runs: the pre-run questions step, its OR-composed gate and the card.

The step runs once per run and journals its result as ``pre_run.questions``; the gate (beside the clarification
gate) ends the run on ``needs_input`` before any model call; a crash between the ask and the park asks once; the
step belongs to a person's own top-level run only.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import edition_services
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.pre_run_questions import (
    PRE_RUN_QUESTIONS_KEY,
    PreRunContext,
    record_ids_in_search,
)
from app.harness.assembly.loop import CLARIFYING_INTENT_KEY, GOAL_SLOT
from app.harness.assembly.pre_run_questions import (
    NOTICE_DUE_FIELD,
    PRE_RUN_QUESTIONS_SLOT,
    AnyPreRunGate,
    PreRunQuestionsGate,
    PreRunQuestionsStep,
    gate_with_questions,
    notice_due_in,
    pre_run_questions_step,
    questions_in,
)
from app.harness.presentation import QUESTION_ASKED, PipesHubPresenter
from harness_core.failpoints import Raise
from harness_core.journal.types import JournalEvent
from harness_core.kernel.durable.ports import RunEnding
from harness_core.testing import ModelScript, ScriptedModel, armed
from harness_core.testing.contracts.durable_ports import (
    GateCase,
    PreRunGateContract,
    PreRunStepContract,
)
from harness_core.testing.durable import ScriptedModelPort
from harness_core.testing.durable_ports import SlotPreRunGate
from harness_core.tools.registry import ToolRegistry
from tests.support.bound_org import bind_test_org
from tests.support.review_seam import ReviewClock, stamped_check
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.harness_core.durable.support import (
    RUN,
    SESSION,
    Crash,
    World,
    reply,
    scripted,
)

CRASH = Raise(Crash)


def _card(*ids: str) -> list[dict[str, Any]]:
    return [{
        "question": "Several documents match. Which one should I use?",
        # An option that is a record names it (``recordId``), as the check leaves it.
        "options": [{"id": i, "label": f"Option {n}", "kind": "record", "recordId": i} for n, i in enumerate(ids, 1)],
    }]


def _slot(*ids: str, intent: str = "the request") -> dict[str, Any]:
    return {"intent": intent, "questions": _card(*ids)}


class CountingStep:
    """A questions step that counts how often it ran and settles on ``result``."""

    key = PRE_RUN_QUESTIONS_KEY

    def __init__(self, result: Any) -> None:  # noqa: ANN401
        self.result = result
        self.runs = 0

    async def run(self, input_text: str) -> Any:  # noqa: ANN401
        self.runs += 1
        return self.result


def _gate(steps: list[Any]) -> Any:  # noqa: ANN401
    return gate_with_questions(SlotPreRunGate(GOAL_SLOT), steps)


def _world() -> World:
    world = World()
    world.admit()
    return world


# ---- the run asks before the model ----


async def test_a_run_with_a_question_in_its_slot_asks_before_the_model_is_called() -> None:
    world = _world()
    step = CountingStep(_slot("r1", "r2"))
    model, port = scripted(reply("never said"))
    done = await world.run(world.kernel(port, pre_run=[step], pre_run_gate=_gate([step])))

    assert (done.status, done.reason) == ("completed", "needs_input")
    assert port.calls == [] and model.remaining == 1, "the model was never called"
    assert world.events("tool.intent") == []
    [saved] = world.events("loop.state_saved")
    assert saved.data["slots"][PRE_RUN_QUESTIONS_SLOT] == _slot("r1", "r2")


@pytest.mark.parametrize(
    "result",
    [{"intent": "x", "questions": []}, None, {"questions": _card("r1", "r1")}, {"questions": [{"question": "q"}]},
     {"questions": [*_card("r1", "r2"), *_card("r1", "r2")]}, "text", {"questions": "r1"}],
    ids=["none_asked", "null", "duplicate_ids", "no_options", "two_questions", "not_a_slot", "not_a_list"],
)
async def test_a_slot_that_holds_no_valid_card_lets_the_run_go_on(result: Any) -> None:  # noqa: ANN401
    world = _world()
    step = CountingStep(result)
    model, port = scripted(reply("the answer"))
    done = await world.run(world.kernel(port, pre_run=[step], pre_run_gate=_gate([step])))
    assert (done.status, done.reason) == ("completed", None)
    assert model.remaining == 0 and len(port.calls) == 1


async def test_a_crash_after_the_step_committed_asks_once_and_never_runs_the_step_or_the_model_again() -> None:
    world = _world()
    step = CountingStep(_slot("r1", "r2"))
    model, port = scripted(reply("never said"))
    with armed({"worker.prerun.after_commit": CRASH}):
        await world.crash(world.kernel(port, pre_run=[step], pre_run_gate=_gate([step])))
    assert world.events("run.completed") == [] and step.runs == 1

    done = await world.run(world.kernel(port, pre_run=[step], pre_run_gate=_gate([step])))

    assert (done.status, done.reason) == ("completed", "needs_input")
    assert step.runs == 1, "the journaled slot was read back"
    assert port.calls == [] and model.remaining == 1
    assert len(world.events("loop.state_saved")) == 1
    [complete] = world.events("run.completed")
    assert complete.data["outcome"] == "needs_input"
    assert len(world.events("message.completed")) == 1, "one park, one record of the person's message"


async def test_a_crash_after_the_step_committed_shows_one_card_when_the_run_is_presented() -> None:
    from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_WRITERS

    world = World(extension_writers=EVENT_WRITERS)  # type: ignore[arg-type]
    world.admit()
    step = CountingStep(_slot("r1", "r2"))
    _, port = scripted(reply("never said"))

    def kernel() -> Any:  # noqa: ANN401
        presenter = PipesHubPresenter(make_context(conversation_id=SESSION, protocol="agui", run_id=RUN), ToolRegistry())
        return world.kernel(port, pre_run=[step], pre_run_gate=_gate([step]), presenter=presenter)

    with armed({"worker.prerun.after_commit": CRASH}):
        await world.crash(kernel())
    done = await world.run(kernel())

    assert done.reason == "needs_input" and port.calls == []
    [asked] = world.events(QUESTION_ASKED)
    assert [o["id"] for o in asked.data["toolData"]["questions"][0]["options"]] == ["r1", "r2"]


async def test_the_clarification_gate_still_asks_and_a_run_with_neither_goes_on() -> None:
    world = _world()
    step = CountingStep({"questions": []})
    goal_step = SimpleNamespace(key="goal", run=AsyncMock(return_value=[{"question": "q"}]))
    model, port = scripted(reply("never said"))
    done = await world.run(world.kernel(port, pre_run=[goal_step, step], pre_run_gate=_gate([goal_step, step])))
    assert done.reason == "needs_input" and port.calls == [], "the other gate asked"


def test_the_gates_are_or_composed() -> None:
    slots = {PRE_RUN_QUESTIONS_SLOT: _slot("a", "b")}
    other = {GOAL_SLOT: [1]}
    gate = AnyPreRunGate(SlotPreRunGate(GOAL_SLOT), PreRunQuestionsGate())
    assert gate.needs_input(slots) and gate.needs_input(other) and gate.needs_input({**slots, **other})
    assert not gate.needs_input({}) and not gate.needs_input({PRE_RUN_QUESTIONS_SLOT: {"questions": []}})


async def test_without_the_step_the_gate_is_the_one_it_was_and_the_run_is_the_same() -> None:
    plain = SlotPreRunGate(GOAL_SLOT)
    assert gate_with_questions(plain, []) is plain
    assert gate_with_questions(plain, [SimpleNamespace(key="goal")]) is plain
    traces = []
    for gate in (plain, gate_with_questions(plain, [])):
        world = _world()
        _, port = scripted(reply("the answer"))
        done = await world.run(world.kernel(port, pre_run=[SimpleNamespace(key="goal", run=AsyncMock(return_value="g"))],
                                            pre_run_gate=gate))
        traces.append(([e.type for e in world.events()], done.status, done.reason))
    assert traces[0] == traces[1]


# ---- which runs get the step ----


def _inputs(
    *, run_kind: str = "interactive", sub_agent: object = None, unattended: bool = False, ui: bool = True,
    query: str = "what is the leave policy", previous: list[dict[str, Any]] | None = None,
) -> tuple[Any, Any, Any]:
    claim = SimpleNamespace(spec=SimpleNamespace(run_kind=run_kind))
    run = SimpleNamespace(
        sub_agent=sub_agent, unattended=unattended, query=query, previous_conversations=previous or [],
    )
    env = SimpleNamespace(context=SimpleNamespace(has_ui_client=ui))
    return claim, run, env


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    """The org the run is bound to, as the assembler binds it (`set_request_context`)."""
    yield from bind_test_org("org-1")


@pytest.fixture
def with_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: 0.5, raising=False)


def test_a_persons_own_top_level_run_gets_the_step(with_budget: None) -> None:
    step = pre_run_questions_step(*_inputs())
    assert isinstance(step, PreRunQuestionsStep) and step.key == PRE_RUN_QUESTIONS_KEY


_CARD_TURN = {"role": "bot_response", "content": "q", "tool_results": [
    {"tool_name": "internaltools__ask_user_question", "result": "{}"}]}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"run_kind": "child"}, {"run_kind": "scheduled"}, {"run_kind": "webhook"}, {"sub_agent": object()},
        {"unattended": True}, {"ui": False}, {"query": "User selections:\nQ: Which?\nA: Copy 1"},
        {"previous": [{"role": "user_query", "content": "a"}, _CARD_TURN, {"role": "user_query", "content": "b"},
                      _CARD_TURN]},
    ],
    ids=["child", "scheduled", "webhook", "sub_agent", "triggered", "no_ui", "card_reply", "cards_used"],
)
def test_a_child_a_scheduled_or_other_run_that_may_not_ask_gets_no_step(with_budget: None, kwargs: dict[str, Any]) -> None:
    assert pre_run_questions_step(*_inputs(**kwargs)) is None


def test_by_default_no_run_gets_a_step() -> None:
    assert pre_run_questions_step(*_inputs()) is None


# ---- the step itself ----


def _ctx() -> AgentContext:
    service = MagicMock()
    service.search_with_filters = AsyncMock(return_value={
        "searchResults": [{"metadata": {"recordId": "r1"}}, {"metadata": {"recordId": "r2"}}],
    })
    return AgentContext.from_chat_state(
        {"org_id": "org-1", "user_id": "user-1", "query": "q", "retrieval_service": service,
         "graph_provider": MagicMock()},
        event_sink=MagicMock(), protocol="legacy",
    )



@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """The check runs on a clock the test drives: the step waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)


async def _step_result(monkeypatch: pytest.MonkeyPatch, impl: Any) -> Any:  # noqa: ANN401
    monkeypatch.setattr(edition_services, "pre_run_questions", stamped_check(impl), raising=False)
    step = PreRunQuestionsStep(SimpleNamespace(context=_ctx()), SimpleNamespace(query="the request"), 0.01)
    return await step.run("the request")


async def test_the_step_journals_the_question_it_was_given_for_the_records_its_search_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def impl(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
        return _card(*sorted(record_ids_in_search(await ctx.search(None))))

    assert await _step_result(monkeypatch, impl) == _slot("r1", "r2")


async def test_a_step_whose_check_fails_journals_no_question(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("down")

    async def unadmitted(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
        return _card("r1", "elsewhere")

    with caplog.at_level(logging.WARNING):
        for impl in (boom, unadmitted):
            assert await _step_result(monkeypatch, impl) == {"intent": "the request", "questions": []}
    assert len([r for r in caplog.records if r.getMessage() == "pre_run_questions.failed"]) == 2


async def _strict_step_result(monkeypatch: pytest.MonkeyPatch, impl: Any, *, strict: bool) -> tuple[Any, AgentContext]:  # noqa: ANN401
    monkeypatch.setattr(edition_services, "pre_run_questions", stamped_check(impl), raising=False)
    context = _ctx()
    context.tool_state["review_strict"] = strict
    step = PreRunQuestionsStep(SimpleNamespace(context=context), SimpleNamespace(query="the request"), 0.01)
    return await step.run("the request"), context


async def _boom(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
    raise RuntimeError("down")


async def test_a_step_whose_check_fails_in_a_strict_request_journals_that_the_answer_owes_a_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot, context = await _strict_step_result(monkeypatch, _boom, strict=True)
    assert slot == {"intent": "the request", "questions": [], NOTICE_DUE_FIELD: True}
    assert notice_due_in({PRE_RUN_QUESTIONS_SLOT: slot})
    assert context.tool_state.get("review_notice_due") is not True, "the journal carries it, not this attempt's state"


async def test_a_step_whose_check_fails_in_a_request_that_is_not_strict_journals_what_it_always_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot, _ = await _strict_step_result(monkeypatch, _boom, strict=False)
    assert slot == {"intent": "the request", "questions": []}
    assert not notice_due_in({PRE_RUN_QUESTIONS_SLOT: slot})


async def test_a_step_whose_check_works_in_a_strict_request_owes_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def impl(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
        return _card(*sorted(record_ids_in_search(await ctx.search(None))))

    slot, _ = await _strict_step_result(monkeypatch, impl, strict=True)
    assert slot == _slot("r1", "r2")


@pytest.mark.parametrize("slot", [None, {}, {"questions": []}, {NOTICE_DUE_FIELD: False}, {NOTICE_DUE_FIELD: "true"}, "x"])
def test_only_a_true_mark_in_the_slot_owes_a_notice(slot: Any) -> None:  # noqa: ANN401
    assert not notice_due_in({} if slot is None else {PRE_RUN_QUESTIONS_SLOT: slot})


# ---- the notice on the answer ----


@pytest.fixture
def finalizer(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.agent_loop import respond

    class Finalizer:
        def __init__(self, context: Any, *_args: Any) -> None:  # noqa: ANN401
            self._context = context

        async def run(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            return {"answer": kwargs["agent_output"], "parts": self._context.transcript_collector.parts, "citations": []}

    monkeypatch.setattr(respond, "AnswerFinalizer", Finalizer)


async def _answered(*events: JournalEvent) -> dict[str, Any]:
    presenter = PipesHubPresenter(
        make_context(conversation_id="s-1", protocol="agui", run_id="run-1"), ToolRegistry(),
    )
    ending = RunEnding(outcome="answered", texts=("The answer.",), answer="The answer.", events=events)
    [done] = [e for e in await presenter.finalize(ending) if e.type == "x.pipeshub.answer.finalized"]
    return dict(done.data)


@pytest.mark.usefixtures("finalizer")
async def test_a_run_whose_check_failed_in_a_strict_request_ends_its_answer_with_the_notice_once() -> None:
    from app.modules.retrieval.retrieved_review import DEFAULT_REVIEW_NOTICE

    slot = {**_slot(), "questions": [], NOTICE_DUE_FIELD: True}
    data = await _answered(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: slot}))
    assert data["answer"] == f"The answer.\n\n{DEFAULT_REVIEW_NOTICE}"
    assert data["partTexts"][-1] == data["answer"] and str(data).count(DEFAULT_REVIEW_NOTICE) == 2


async def test_an_answer_whose_own_review_already_added_the_notice_gets_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A review that failed later in the run gave the answer the notice already: the journal's mark adds no second."""
    from app.agents.agent_loop import respond
    from app.modules.retrieval.retrieved_review import DEFAULT_REVIEW_NOTICE

    class Finalizer:
        def __init__(self, context: Any, *_args: Any) -> None:  # noqa: ANN401
            self._context = context

        async def run(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            answer = f"{kwargs['agent_output']}\n\n{DEFAULT_REVIEW_NOTICE}"
            return {"answer": answer, "parts": self._context.transcript_collector.parts, "citations": []}

    monkeypatch.setattr(respond, "AnswerFinalizer", Finalizer)
    slot = {**_slot(), "questions": [], NOTICE_DUE_FIELD: True}
    data = await _answered(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: slot}))
    assert data["answer"] == f"The answer.\n\n{DEFAULT_REVIEW_NOTICE}"
    assert data["answer"].count(DEFAULT_REVIEW_NOTICE) == 1


@pytest.mark.usefixtures("finalizer")
async def test_a_run_whose_check_did_not_fail_answers_exactly_as_it_did() -> None:
    plain = await _answered()
    for slot in ({"intent": "x", "questions": []}, _slot("r1", "r2")):
        assert await _answered(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: slot})) == plain
    assert plain["answer"] == "The answer."


# ---- what the person sees ----


def _saved(seq: int, **slots: Any) -> JournalEvent:  # noqa: ANN401
    return JournalEvent(
        org_id="org", session_id="s", stream_id="s", seq=seq, run_id="run-1", type="loop.state_saved",
        critical=False, ts="2026-11-11T12:00:00Z", writer="worker", data={"slots": slots},
    )


async def _asked(*events: JournalEvent) -> list[dict[str, Any]]:
    presenter = PipesHubPresenter(make_context(conversation_id="s-1", protocol="agui", run_id="run-1"), ToolRegistry())
    ending = RunEnding(outcome="needs_input", events=events)
    return [dict(e.data) for e in await presenter.finalize(ending) if e.type == QUESTION_ASKED]


async def test_the_card_shows_the_question_once_with_the_option_ids_and_kinds_it_supplied() -> None:
    [asked] = await _asked(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: _slot("r1", "r2")}))
    [question] = asked["toolData"]["questions"]
    assert [(o["id"], o["kind"], o["label"]) for o in question["options"]] == [
        ("r1", "record", "Option 1"), ("r2", "record", "Option 2"),
    ]
    assert question["question"] == "Several documents match. Which one should I use?" and asked["toolData"]["userIntent"] == "the request"


async def test_the_intent_question_comes_before_a_pre_run_question() -> None:
    goal = {"description": "d", "clarifyingQuestions": [{"question": "Which project?", "options": [
        {"label": "Atlas"}, {"label": "Orbit"}]}], CLARIFYING_INTENT_KEY: "intent"}
    [asked] = await _asked(_saved(1, **{GOAL_SLOT: goal, PRE_RUN_QUESTIONS_SLOT: _slot("r1", "r2")}))
    assert asked["toolData"]["questions"][0]["question"] == "Which project?"


async def test_a_slot_that_is_not_a_card_shows_no_card() -> None:
    assert await _asked(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: {"questions": [{"question": "q"}]}})) == []
    assert await _asked(_saved(1, **{PRE_RUN_QUESTIONS_SLOT: {"intent": "x", "questions": []}})) == []


def test_the_slot_is_read_back_as_it_was_written() -> None:
    assert questions_in({PRE_RUN_QUESTIONS_SLOT: _slot("a", "b", intent="why")}) == ("why", _card("a", "b"))
    assert questions_in({}) is None


# ---- the assembled runtime ----


async def _assembled(*, trigger: dict[str, Any] | None = None, run_kind: str | None = None) -> Any:  # noqa: ANN401
    from app.harness.assembly.assembler import PipesHubRuntimeAssembler
    from tests.unit.harness.assembly import world as w

    spec = w.pinned_spec(tool_ids=[])
    if run_kind is not None:
        spec = spec.model_copy(update={"run_kind": run_kind})
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[])))
    assembler = PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port))
    return await assembler.build(w.claim(spec, trigger=trigger))


@pytest.fixture
def deployment() -> Any:  # noqa: ANN401
    from tests.unit.harness.assembly import world as w

    with w.deployment():
        yield


async def test_an_assembled_run_has_the_step_and_both_gates_only_when_a_budget_is_set(
    deployment: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.harness.assembly.loop import ClarificationGate

    runtime = await _assembled()
    assert PRE_RUN_QUESTIONS_KEY not in [s.key for s in runtime.pre_run]
    assert isinstance(runtime.pre_run_gate, ClarificationGate), "by default the gate is the one it was"

    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: 0.5, raising=False)
    runtime = await _assembled()
    assert [s.key for s in runtime.pre_run][-1] == PRE_RUN_QUESTIONS_KEY
    assert isinstance(runtime.pre_run_gate, AnyPreRunGate)
    assert runtime.pre_run_gate.needs_input({PRE_RUN_QUESTIONS_SLOT: _slot("a", "b")})


async def test_an_assembled_run_a_trigger_started_or_a_child_run_gets_no_step_and_no_extra_gate(
    deployment: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.harness.assembly.loop import ClarificationGate

    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: 0.5, raising=False)
    controls = await _assembled()
    assert PRE_RUN_QUESTIONS_KEY in [s.key for s in controls.pre_run], "control: an interactive run has it"
    for runtime in (
        await _assembled(trigger={"kind": "schedule", "id": "s1", "name": "weekly"}),
        await _assembled(run_kind="child"),
    ):
        assert PRE_RUN_QUESTIONS_KEY not in [s.key for s in runtime.pre_run]
        assert isinstance(runtime.pre_run_gate, ClarificationGate)


# ---- the durable port contracts, run against these adapters ----


class TestPreRunQuestionsStepContract(PreRunStepContract):
    @pytest.fixture
    def pre_run_step(self, monkeypatch: pytest.MonkeyPatch) -> PreRunQuestionsStep:
        async def ask(context: Any, prefetched: Any) -> Any:  # noqa: ANN401
            return _card("r1", "r2")

        monkeypatch.setattr(edition_services, "pre_run_questions", stamped_check(ask), raising=False)
        return PreRunQuestionsStep(SimpleNamespace(context=_ctx()), SimpleNamespace(query="the request"), 0.01)


class TestPreRunQuestionsGateContract(PreRunGateContract):
    @pytest.fixture
    def gate_case(self) -> GateCase:
        return GateCase(
            PreRunQuestionsGate(),
            asks={PRE_RUN_QUESTIONS_SLOT: _slot("r1", "r2")},
            proceeds={PRE_RUN_QUESTIONS_SLOT: {"intent": "the request", "questions": []}},
        )


class TestAnyPreRunGateContract(PreRunGateContract):
    @pytest.fixture
    def gate_case(self) -> GateCase:
        return GateCase(
            AnyPreRunGate(SlotPreRunGate("other.slot"), PreRunQuestionsGate()),
            asks={PRE_RUN_QUESTIONS_SLOT: _slot("r1", "r2")},
            proceeds={PRE_RUN_QUESTIONS_SLOT: {"intent": "the request", "questions": []}},
        )


# ---- the prefetch the goal step ran, read by the questions step after it ----


def _goal_step(chat: Any) -> Any:  # noqa: ANN401
    from app.harness.assembly.loop import GoalStep

    return GoalStep(
        SimpleNamespace(context=SimpleNamespace(needs_whole_document=False), chat=chat),
        SimpleNamespace(loop_mode="quick", query="the request", egress="none"),
        SimpleNamespace(chat_model=lambda: None),
        MagicMock(),
        SimpleNamespace(begin=AsyncMock()),
        tool_names=[],
        attachment_text="",
        registry=ToolRegistry(),
        log=MagicMock(),
    )


async def test_the_goal_step_keeps_the_prefetch_it_ran_and_none_before_or_without_a_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.agents.agent_loop.router as router
    import app.harness.assembly.chat as chat
    from app.harness.assembly.loop import GoalStep

    goal = SimpleNamespace(
        description="the request", user_message="the request", interpretation="", attachment_text="",
        requirements=[], success_criteria=[], constraints=[], gaps=[],
    )
    mode = SimpleNamespace(name="quick", loop_kind="react", compose_domain_agents=False, skip_intent=True)
    monkeypatch.setattr(router, "select_loop_and_goal", AsyncMock(return_value=(None, goal, [], mode)))
    prefetch = object()
    shaped = AsyncMock(return_value=prefetch)
    monkeypatch.setattr(chat, "shape_chat_goal", shaped)
    monkeypatch.setattr(GoalStep, "_ground", AsyncMock(return_value=None))

    step = _goal_step(chat=object())
    assert step.prefetched is None, "nothing is prefetched before the step runs"
    await step.run("the request")
    assert step.prefetched is prefetch
    shaped.assert_awaited_once()

    without_chat = _goal_step(chat=None)
    await without_chat.run("the request")
    assert without_chat.prefetched is None


async def test_an_assembled_run_s_questions_step_reads_the_prefetch_of_its_goal_step(
    deployment: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.harness.assembly.loop import GoalStep

    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: 0.5, raising=False)
    runtime = await _assembled()
    (goal,) = [s for s in runtime.pre_run if isinstance(s, GoalStep)]
    (questions,) = [s for s in runtime.pre_run if s.key == PRE_RUN_QUESTIONS_KEY]
    assert questions._prefetched() is None
    prefetch = object()
    goal.prefetched = prefetch
    assert questions._prefetched() is prefetch
