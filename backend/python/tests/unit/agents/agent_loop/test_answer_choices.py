"""Answer choices: a block of choices under a finished answer, offered by the extension, ids only.

The block is offered only after a turn that ran read-only tools, is never offered for the answer a pick started, and the
re-answer a pick starts may only read.
"""

from __future__ import annotations

import asyncio
import os
import random
from typing import TYPE_CHECKING, Any

import pytest

from app import edition_services
from app.agents.agent_loop import answer_choices as ac
from app.agents.agent_loop.answer_choices import (
    READ_ONLY_REFUSAL,
    AnswerChoiceOption,
    AnswerChoices,
    ChosenAnswerChoice,
    answer_choice_guard,
    offer_answer_choices,
    parse_answer_choices,
    parse_chosen_answer_choice,
    register_answer_choice_guard,
)
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from harness_core.kernel.hooks.middleware.context import ToolCallContext
from harness_core.kernel.hooks.middleware.decisions import PreDecision
from harness_core.tools.base import Tag
from tests.unit.agents.adapter.conftest import make_context

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

SEARCH = ("/toolsets/retrieval/search", (Tag("category", "knowledge"), Tag("type", "read"), Tag("effect", "read")))
WRITE = ("/toolsets/slack/send_message", (Tag("category", "write"),))
MCP = ("/mcp/acme/post_note", ())
FINAL = ("/toolsets/builtin/final_answer", (Tag("lifecycle", "final"),))
PLAN = ("/toolsets/builtin/create_plan", (Tag("planning", "create_plan"),))
SPAWN = ("/toolsets/builtin/spawn_agent", (Tag("spawn", "true"),))

BLOCK = {"id": "blk1", "label": ac.RECORD_CHOICES_LABEL, "options": [{"id": "o1", "recordId": "r1"}, {"id": "o2"}]}


class _Sink:
    async def write(self, event: dict[str, Any]) -> bool:
        return True


async def _call(context: Any, tool: tuple[str, tuple[Tag, ...]]) -> ToolCallContext:  # noqa: ANN401
    ctx = ToolCallContext(tool_path=tool[0], tool_input={}, tags=list(tool[1]))
    ran: list[bool] = []

    async def next_fn() -> None:
        ran.append(True)

    await answer_choice_guard(context)(ctx, next_fn)
    ctx.metadata["ran"] = bool(ran)
    return ctx


def _watched(**overrides: Any) -> AgentContext:  # noqa: ANN401
    context = make_context(**overrides)
    register_answer_choice_guard(_FakeHooks(), context)
    return context


class _FakeHooks:
    def on(self, _event: object) -> _FakeHooks:
        return self

    def use(self, _middleware: object) -> None:
        return None


@pytest.fixture
def offers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def _offer(context: Any, result: Any) -> Any:  # noqa: ANN401
        seen.append((context, result))
        return BLOCK

    monkeypatch.setattr(edition_services, "answer_choices", _offer)
    return seen


def test_a_block_is_kept_as_ids_and_the_label_only() -> None:
    block = parse_answer_choices(
        {"id": "b", "label": "More", "options": [{"id": "o1", "recordId": "r1", "title": "A secret title", "text": "x"}]}
    )
    assert block == AnswerChoices("b", ac.RECORD_CHOICES_LABEL, (AnswerChoiceOption("o1", "r1"),))
    assert block is not None and block.to_wire() == {"id": "b", "label": ac.RECORD_CHOICES_LABEL, "options": [{"id": "o1", "recordId": "r1"}]}
    assert "secret" not in str(block.to_wire())


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "x",
        {"id": "", "label": "L", "options": [{"id": "o"}]},
        {"id": "b", "label": "", "options": [{"id": "o"}]},
        {"id": "b", "label": "L", "options": []},
        {"id": "b", "label": "L", "options": [{"id": "o"}] * 2},
        {"id": "b", "label": "L", "options": [{"id": f"o{i}"} for i in range(9)]},
        {"id": "b", "label": "L", "options": [{"id": "o", "recordId": 5}]},
        {"id": "b", "label": "L", "options": ["o"]},
        {"id": "x" * 65, "label": "L", "options": [{"id": "o"}]},
    ],
)
def test_a_block_that_does_not_hold_up_is_refused_whole(raw: object) -> None:
    assert parse_answer_choices(raw) is None


def test_the_default_offers_no_block() -> None:
    assert asyncio.run(edition_services.answer_choices(None, None)) is None  # type: ignore[arg-type]


async def test_a_read_only_turn_is_offered_the_block_the_edition_supplies(offers: list[Any]) -> None:
    context = _watched()
    assert (await _call(context, SEARCH)).metadata["ran"]
    assert (await _call(context, FINAL)).metadata["ran"]
    assert await offer_answer_choices(context, "The answer.", ["r1"]) == BLOCK
    seen_context, seen_result = offers[0]
    assert seen_context.chosen is None and seen_result.cited_record_ids == ("r1",)


@pytest.mark.parametrize("tool", [WRITE, MCP, SPAWN])
async def test_a_turn_that_ran_a_call_not_classified_read_only_offers_no_block(
    offers: list[Any], tool: tuple[str, tuple[Tag, ...]],
) -> None:
    context = _watched()
    await _call(context, SEARCH)
    await _call(context, tool)
    assert await offer_answer_choices(context, "The answer.") is None
    assert offers == []


async def test_the_loops_own_machinery_does_not_count_as_an_effect(offers: list[Any]) -> None:
    context = _watched()
    await _call(context, PLAN)
    assert await offer_answer_choices(context, "A.") == BLOCK


async def test_a_request_the_guard_did_not_watch_is_never_offered_a_block(offers: list[Any]) -> None:
    assert await offer_answer_choices(make_context(), "A.") is None
    assert offers == []


async def test_the_answer_a_pick_started_offers_no_block(offers: list[Any]) -> None:
    context = _watched(answer_choice=ChosenAnswerChoice("blk1", (AnswerChoiceOption("o1", "r1"),)))
    assert await offer_answer_choices(context, "A.") is None
    assert offers == []


async def test_an_extension_error_or_an_invalid_block_offers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _watched()

    async def _boom(*_a: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("down")

    monkeypatch.setattr(edition_services, "answer_choices", _boom)
    assert await offer_answer_choices(context, "A.") is None

    async def _partial(*_a: Any) -> Any:  # noqa: ANN401
        return {"id": "b", "label": "L", "options": [{"id": "o"}, {"id": "o"}]}

    monkeypatch.setattr(edition_services, "answer_choices", _partial)
    assert await offer_answer_choices(context, "A.") is None


async def test_an_extension_that_never_answers_offers_none_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    never = asyncio.Event()

    async def _hangs(*_a: Any) -> Any:  # noqa: ANN401
        await never.wait()

    monkeypatch.setattr(edition_services, "answer_choices", _hangs)
    monkeypatch.setattr(ac, "OFFER_DEADLINE_S", 0.01, raising=False)
    # The outer bound only stops a hung offer from hanging the test; the offer's own deadline must end it first.
    assert await asyncio.wait_for(offer_answer_choices(_watched(), "A."), timeout=5) is None


async def test_a_cancelled_turn_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cancelled(*_a: Any) -> Any:  # noqa: ANN401
        raise asyncio.CancelledError

    monkeypatch.setattr(edition_services, "answer_choices", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        await offer_answer_choices(_watched(), "A.")


async def test_the_re_answer_refuses_every_call_not_classified_read_only() -> None:
    context = _watched(answer_choice=ChosenAnswerChoice("blk1", (AnswerChoiceOption("o1"),)))
    assert (await _call(context, SEARCH)).metadata["ran"]
    for tool in (WRITE, MCP, SPAWN):
        refused = await _call(context, tool)
        assert refused.decision == PreDecision.DENY and not refused.metadata["ran"]
        assert refused.decision_reason == READ_ONLY_REFUSAL


async def test_a_first_answer_still_runs_every_call() -> None:
    context = _watched()
    ran = await _call(context, WRITE)
    assert ran.decision == PreDecision.ALLOW and ran.metadata["ran"]


def test_a_pick_that_does_not_parse_still_makes_a_read_only_re_answer() -> None:
    assert parse_chosen_answer_choice({"blockId": "b", "options": []}) is None
    context = make_context(answer_choice=ac.ChosenAnswerChoice("", ()))
    assert context.answer_choice is not None
    from app.agents.agent_loop.context import _answer_choice

    assert _answer_choice({"junk": 1}) == ChosenAnswerChoice("", ())
    assert _answer_choice(None) is None
    assert _answer_choice({"blockId": "b", "options": [{"id": "o", "recordId": "r"}]}) == ChosenAnswerChoice(
        "b", (AnswerChoiceOption("o", "r"),)
    )


async def _finalized(context: AgentContext) -> dict[str, Any]:
    return await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, event_sink=_Sink(), agent_output="The answer.", streamed_answer="The answer.",
    )


async def test_the_default_leaves_the_completion_without_a_block() -> None:
    context = _watched()
    await _call(context, SEARCH)
    assert "answerChoices" not in await _finalized(context)


async def test_the_completion_carries_the_block_after_a_read_only_turn_and_not_after_a_write(offers: list[Any]) -> None:
    read = _watched()
    await _call(read, SEARCH)
    assert (await _finalized(read))["answerChoices"] == BLOCK
    wrote = _watched()
    await _call(wrote, WRITE)
    assert "answerChoices" not in await _finalized(wrote)


def test_a_block_of_records_keeps_the_fixed_label_never_the_extension_text() -> None:
    title = "Plan for the north site"
    block = parse_answer_choices({"id": "b", "label": f"More like {title}", "options": [{"id": "o1", "recordId": "r1"}, {"id": "o2"}]})
    assert block is not None and block.label == ac.RECORD_CHOICES_LABEL
    assert title not in str(block.to_wire())
    plain = parse_answer_choices({"id": "b", "label": "Try a shorter answer", "options": [{"id": "o1"}]})
    assert plain is not None and plain.label == "Try a shorter answer"


def test_the_label_rule_holds_over_seeded_blocks() -> None:
    """Seeded (FUZZ_SEED, FUZZ_N): a kept block whose options name a record has the fixed label; any other keeps its own."""
    seed = int(os.environ.get("FUZZ_SEED", "20261204"))
    r = random.Random(seed)
    labels: list[object] = ["Pick one", "Budget memo, final (v3)", "", "x" * 200, "x" * 201, "\u00e9" * 120, " ", 7, None]
    records: list[object] = ["rec-1", "", None, 5, "r" * 128, "r" * 129, "MISSING"]
    kept = 0
    for i in range(int(os.environ.get("FUZZ_N", "500"))):
        options = []
        for k in range(r.choice([0, 1, 1, 2, 3, 8, 9])):
            option: dict[str, object] = {"id": r.choice([f"o{k}", f"o{k}", "", "o0"])}
            record = r.choice(records)
            if record != "MISSING":
                option["recordId"] = record
            if r.random() < 0.2:
                option["label"] = "Title of a record"
            options.append(option)
        raw = {"id": r.choice(["b1", "b1", "", "b" * 65]), "label": r.choice(labels), "options": options}
        block = parse_answer_choices(raw)
        if block is None:
            continue
        kept += 1
        wire = block.to_wire()
        names_record = any("recordId" in o for o in wire["options"])
        assert block.label == (ac.RECORD_CHOICES_LABEL if names_record else raw["label"]), (seed, i, raw)
        assert "Title of a record" not in str(wire), (seed, i, raw)
    assert kept > 0, seed
