"""A durable run's question before the model runs: ``edition_services.pre_run_questions`` as a pre-run step.

``PreRunQuestionsStep`` runs once per run, after the goal step, and journals what ``pre_run_question`` returned
as the slot ``pre_run.questions``; a resumed attempt reads it back and neither searches nor asks again.
``PreRunQuestionsGate`` is OR-composed with the clarification gate (``any_gate``): when the slot holds a valid
card the run completes ``needs_input`` through the kernel's own pre-model ask, so the model is never called,
and the presenter shows the card from the slot (``questions_in``).

Only a person's own top-level run gets the step (``pre_run_questions_step``): never a child run, a sub-agent, a
run a schedule or trigger started, a run with no chat to show a card in, or one whose message answers a card.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from app.agents.agent_loop.pre_run_questions import (
    PRE_RUN_QUESTIONS_KEY,
    pre_run_question,
    questions_budget_for,
    validated_questions,
)
from harness_core.kernel.durable.slots import PRE_RUN_SLOT_PREFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from pydantic import JsonValue

    from app.harness.assembly.context import RunContext
    from app.harness.assembly.tool_environment import ToolEnvironment
    from harness_core.kernel.durable.ports import PreRunGate, PreRunStep

PRE_RUN_QUESTIONS_SLOT = PRE_RUN_SLOT_PREFIX + PRE_RUN_QUESTIONS_KEY
#: The slot field set when the check failed in a strict request: the run's answer carries the review notice.
NOTICE_DUE_FIELD = "noticeDue"


class PreRunQuestionsStep:
    """Asks ``pre_run_question`` with the run's own tool environment (its scope, retrieval service and caller)."""

    key = PRE_RUN_QUESTIONS_KEY

    def __init__(
        self, env: ToolEnvironment, run: RunContext, budget: float, prefetched: Callable[[], Any] = lambda: None,
    ) -> None:
        self._env = env
        self._run = run
        self._budget = budget
        self._prefetched = prefetched

    async def run(self, input_text: str) -> JsonValue:
        questions = await pre_run_question(
            self._env.context, self._run.query, self._prefetched(), budget=self._budget,
        )
        slot: dict[str, Any] = {"intent": self._run.query, "questions": questions or []}
        if self._failed_in_strict_request():
            slot[NOTICE_DUE_FIELD] = True
        return slot

    def _failed_in_strict_request(self) -> bool:
        """Whether ``pre_run_question`` marked the request. The mark moves into the slot, so a resumed attempt knows it
        too and the run's presenter adds the notice from the journal, once, whichever attempt answers."""
        from app.modules.retrieval.retrieved_review import (
            REVIEW_NOTICE_DUE_STATE_KEY,
            review_notice_due,
        )

        state = self._env.context.tool_state
        due = review_notice_due(state)
        if due:
            state[REVIEW_NOTICE_DUE_STATE_KEY] = False
        return due


class PreRunQuestionsGate:
    """Asks when the slot holds one valid question. What the slot holds is checked again here: a slot that is not a
    card asks nothing."""

    def needs_input(self, slots: Mapping[str, JsonValue]) -> bool:
        return questions_in(slots) is not None


def questions_in(slots: Mapping[str, JsonValue]) -> tuple[str, list[dict[str, Any]]] | None:
    """The intent and the one question the pre-run slot holds, or ``None`` when it holds no valid card. The option
    ids are not checked against the records again (the step did, before it journaled the slot)."""
    from app.agents.actions.internal_tools.intrim_tools import supplied_question_payload

    slot = slots.get(PRE_RUN_QUESTIONS_SLOT)
    raw = slot.get("questions") if isinstance(slot, dict) else None
    if not isinstance(raw, list) or not raw:
        return None
    try:
        ids = {o["id"] for q in raw if isinstance(q, dict) for o in q.get("options") or [] if isinstance(o, dict)}
        questions = validated_questions(raw, ids)
        if questions is None:
            return None
        supplied_question_payload("", questions)
    except (ValueError, TypeError, AttributeError, KeyError):
        return None
    intent = slot.get("intent") if isinstance(slot, dict) else None
    return (intent if isinstance(intent, str) else ""), questions


def notice_due_in(slots: Mapping[str, JsonValue]) -> bool:
    """Whether the pre-run slot says the check failed in a strict request, so the answer carries the review notice."""
    slot = slots.get(PRE_RUN_QUESTIONS_SLOT)
    return isinstance(slot, dict) and slot.get(NOTICE_DUE_FIELD) is True


def notice_due_in_events(events: Iterable[Any]) -> bool:
    """``notice_due_in`` for the slots a run's journal saved (``loop.state_saved``)."""
    slots: dict[str, Any] = {}
    for event in events:
        saved = cast("dict[str, Any]", event.data).get("slots") if event.type == "loop.state_saved" else None
        if isinstance(saved, dict):
            slots.update(saved)
    return notice_due_in(slots)


class AnyPreRunGate:
    """The pre-run gates OR-composed: the run asks first when any of them says so."""

    def __init__(self, *gates: PreRunGate) -> None:
        self._gates = gates

    def needs_input(self, slots: Mapping[str, JsonValue]) -> bool:
        return any(gate.needs_input(slots) for gate in self._gates)


def gate_with_questions(gate: PreRunGate, steps: list[PreRunStep] | tuple[PreRunStep, ...]) -> PreRunGate:
    """``gate``, with the questions gate beside it when a questions step is among ``steps``; ``gate`` itself
    otherwise."""
    if any(getattr(step, "key", None) == PRE_RUN_QUESTIONS_KEY for step in steps):
        return AnyPreRunGate(gate, PreRunQuestionsGate())
    return gate


def pre_run_questions_step(
    claim: Any, run: RunContext, env: ToolEnvironment, prefetched: Callable[[], Any] = lambda: None,  # noqa: ANN401
) -> PreRunStep | None:
    """The step for this run, or ``None``: a run that may not ask a card, or one for which ``pre_run_questions_budget``
    is zero (the default)."""
    from app.harness.assembly.grounding_gate import may_ask
    from harness_core.gateway.asking import asks_person

    if not asks_person(claim.spec) or not may_ask(run, has_ui_client=bool(env.context.has_ui_client)):
        return None
    budget = questions_budget_for(env.context)
    return PreRunQuestionsStep(env, run, budget, prefetched) if budget > 0 else None


__all__ = [
    "NOTICE_DUE_FIELD",
    "PRE_RUN_QUESTIONS_SLOT",
    "AnyPreRunGate",
    "PreRunQuestionsGate",
    "PreRunQuestionsStep",
    "gate_with_questions",
    "notice_due_in",
    "notice_due_in_events",
    "pre_run_questions_step",
    "questions_in",
]
