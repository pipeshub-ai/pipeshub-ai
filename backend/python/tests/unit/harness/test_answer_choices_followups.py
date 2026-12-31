"""The block of answer choices a durable run ends with: kept with the run beside its suggestions, ids and a label only.

It is offered only after a run that made no call that is not read-only (decided from the calls its journal holds and the
run's own registry), never by a re-answer or for a reply to a question card, only to a Node that names
``run_answer_choices``, and never sent to the activity bus or the model.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app import edition_services
from app.agents.agent_loop.answer_choices import RECORD_CHOICES_LABEL
from app.harness.assembly.answer_choice_offer import answer_choice_offer
from app.harness.assembly.followups import (
    FOLLOWUPS_KIND,
    FollowupsStep,
    followups_steps,
)
from app.harness.journal_node.client import AttemptFollowups
from harness_core.budget.memory import InMemoryBudgetLedger
from harness_core.budget.metered import MeteredTransport
from harness_core.budget.types import Cap, RunAccountRef
from harness_core.journal.memory import InMemoryLiveBus
from harness_core.journal.types import FOLLOWUPS, RUN_ANSWER_CHOICES
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable.ports import RunEnding
from harness_core.logs import HarnessLog
from harness_core.testing.clock import ManualClock
from harness_core.testing.ids import SeededIds
from harness_core.testing.model_gateway import RecordedTransport, reply_events
from harness_core.tools.base import Tag

if TYPE_CHECKING:
    from collections.abc import Sequence

QUESTION = "What does the handbook say about travel?"
ANSWER = "Book through the portal."
ITEMS = ["Who approves it?", "What is the limit?", "Is there a form?"]
BLOCK = {"id": "blk1", "label": RECORD_CHOICES_LABEL, "options": [{"id": "o1", "recordId": "r1"}, {"id": "o2"}]}
LOG = HarnessLog.named("tests.answer_choices.followups")
ROOT = RunAccountRef("org-1", "run-1")


class _Sink:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Any]] = []

    async def deliver(self, items: Sequence[str], choices: Any = None) -> bool:  # noqa: ANN401
        self.calls.append((list(items), choices))
        return True


class _Registry:
    """The run's registry as the offer reads it: a path and tags per tool name."""

    def __init__(self, **tools: tuple[str, tuple[Tag, ...]]) -> None:
        self._tools = tools

    def path_for_name(self, name: str) -> str | None:
        return self._tools[name][0] if name in self._tools else None

    def tags_for_name(self, name: str) -> tuple[Tag, ...]:
        return self._tools[name][1] if name in self._tools else ()


SEARCH = ("/toolsets/retrieval/search", (Tag("category", "knowledge"), Tag("type", "read"), Tag("effect", "read")))
WRITE = ("/toolsets/slack/send_message", (Tag("category", "write"),))
FINAL = ("/toolsets/builtin/final_answer", (Tag("lifecycle", "final"),))
SPAWN = ("/toolsets/builtin/spawn_agent", (Tag("spawn", "true"),))
REGISTRY = _Registry(search=SEARCH, send=WRITE, final_answer=FINAL, spawn=SPAWN)


def _run(**overrides: Any) -> Any:  # noqa: ANN401
    values = {"org_id": "org-1", "actor_id": "u1", "session_id": "ses-1", "query": QUESTION, "answer_choice": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def _ending(*calls: str, outcome: str = "answered") -> RunEnding:
    return RunEnding(  # type: ignore[arg-type]
        outcome, texts=(ANSWER,), tool_calls=tuple(ToolCall(id=f"c{i}", name=name) for i, name in enumerate(calls))
    )


@pytest.fixture
def seam(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def _offer(context: Any, result: Any) -> Any:  # noqa: ANN401
        seen.append((context, result))
        return BLOCK

    monkeypatch.setattr(edition_services, "answer_choices", _offer)
    return seen


async def _offered(run: Any, ending: RunEnding, registry: Any = REGISTRY) -> Any:  # noqa: ANN401
    return await answer_choice_offer(run, registry, {"q": 1}, LOG)(ending)


async def test_a_run_that_only_read_offers_the_block_the_extension_supplies(seam: list[Any]) -> None:
    assert await _offered(_run(), _ending("search", "final_answer")) == BLOCK
    [(context, result)] = seam
    # The verified org, user and conversation come from the run, never from a client field.
    assert (context.org_id, context.user_id, context.conversation_id, context.question) == (
        "org-1", "u1", "ses-1", QUESTION,
    )
    assert context.chosen is None and result.answer == ANSWER


@pytest.mark.parametrize("calls", [("send",), ("search", "send"), ("mystery_tool",), ("spawn",)])
async def test_a_run_with_a_call_not_classified_read_only_offers_no_block(seam: list[Any], calls: tuple[str, ...]) -> None:
    # A write, an unclassified tool, a tool the registry does not hold (an MCP tool) and a spawn all count as not read.
    assert await _offered(_run(), _ending(*calls)) is None
    assert seam == []


async def test_a_read_only_call_made_in_an_earlier_attempt_still_counts_as_a_call_the_journal_holds(
    seam: list[Any],
) -> None:
    # The decision reads the run's journaled calls, not an attempt's memory: a write the first attempt made is seen.
    assert await _offered(_run(), _ending("send", "search")) is None


@pytest.mark.parametrize(
    "run",
    [
        _run(answer_choice={"blockId": "blk1", "options": [{"id": "o1"}]}),
        _run(query='User selections:\n1. "Which?" → A'),
        _run(query="   "),
    ],
)
async def test_a_re_answer_and_a_reply_to_a_question_card_offer_no_block(seam: list[Any], run: Any) -> None:  # noqa: ANN401
    assert await _offered(run, _ending("search")) is None
    assert seam == []


@pytest.mark.parametrize("outcome", ["error", "stopped", "needs_input"])
async def test_only_an_answered_run_offers_a_block(seam: list[Any], outcome: str) -> None:
    assert await _offered(_run(), _ending("search", outcome=outcome)) is None


async def test_an_extension_error_or_a_block_that_does_not_hold_up_offers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("down")

    monkeypatch.setattr(edition_services, "answer_choices", boom)
    assert await _offered(_run(), _ending("search")) is None

    async def bad(*_a: Any) -> Any:  # noqa: ANN401
        return {"id": "b", "label": "x", "options": [{"id": "o", "title": "kept?"}, {"id": "o"}]}

    monkeypatch.setattr(edition_services, "answer_choices", bad)
    assert await _offered(_run(), _ending("search")) is None


async def test_a_cancelled_run_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancelled(*_a: Any) -> Any:  # noqa: ANN401
        raise asyncio.CancelledError

    monkeypatch.setattr(edition_services, "answer_choices", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _offered(_run(), _ending("search"))


async def test_the_default_offers_no_block() -> None:
    assert await _offered(_run(), _ending("search")) is None


class _World:
    def __init__(self, text: str = json.dumps(ITEMS)) -> None:
        self.ledger = InMemoryBudgetLedger(ManualClock())
        self.inner = RecordedTransport([reply_events(text)])
        self.transport = MeteredTransport(
            self.inner, accounts=self.ledger, account=ROOT, pricing_model="gpt-6-luna", ids=SeededIds(0)
        )
        self.bus = InMemoryLiveBus()
        self.sink = _Sink()

    async def open(self) -> _World:
        _ = await self.ledger.open_root(ROOT, Cap(None, 10_000_000))
        return self

    def step(self, offer: Any = None) -> FollowupsStep:  # noqa: ANN401
        return FollowupsStep(
            self.transport, question=QUESTION, run_id="run-1", fence=2, bus=self.bus, sink=self.sink, log=LOG, offer=offer
        )


async def _block(_ending: RunEnding) -> dict[str, Any]:
    return dict(BLOCK)


async def test_the_block_is_kept_beside_the_suggestions_and_never_goes_to_the_bus_or_the_model() -> None:
    w = await _World().open()
    step = w.step(_block)
    await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == [(ITEMS, BLOCK)]
    # The bus (a stream any reader may follow) carries the suggestions as before: what a reader sees of the block is
    # decided when it is read, for that reader.
    [frame] = await w.bus.read("run-1")
    assert (frame.kind, frame.data) == (FOLLOWUPS_KIND, {"items": [{"text": t} for t in ITEMS]})
    [call] = w.inner.calls
    sent = json.dumps([m.model_dump(mode="json") for m in call.messages])
    assert "blk1" not in sent and "Use another copy" not in sent and "o1" not in sent


async def test_a_block_is_kept_alone_when_the_model_offers_no_suggestions() -> None:
    w = await _World("I cannot help with that.").open()
    step = w.step(_block)
    await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == [([], BLOCK)]
    assert await w.bus.read("run-1") == []


async def test_a_step_with_no_offer_delivers_the_suggestions_exactly_as_before() -> None:
    w = await _World().open()
    step = w.step()
    await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == [(ITEMS, None)]


async def test_an_offer_that_fails_or_is_slow_leaves_the_suggestions() -> None:
    async def boom(_e: RunEnding) -> dict[str, Any]:
        raise RuntimeError("down")

    w = await _World().open()
    step = w.step(boom)
    await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == [(ITEMS, None)]


async def test_a_suggestion_call_that_fails_still_keeps_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed_call(_prepared: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("provider down")

    w = await _World().open()
    step = w.step(_block)
    monkeypatch.setattr(step, "_call", failed_call)
    # The error still reaches the kernel, which logs it, as it does for a run with no block.
    with pytest.raises(RuntimeError):
        await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == [([], BLOCK)]


async def test_a_suggestion_call_that_fails_with_no_block_delivers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed_call(_prepared: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("provider down")

    w = await _World().open()
    step = w.step()
    monkeypatch.setattr(step, "_call", failed_call)
    with pytest.raises(RuntimeError):
        await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == []


async def test_a_cancelled_suggestion_call_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def cancelled(_prepared: Any) -> Any:  # noqa: ANN401
        raise asyncio.CancelledError

    w = await _World().open()
    step = w.step(_block)
    monkeypatch.setattr(step, "_call", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await step.run(await step.prepare(_ending("search")))
    assert w.sink.calls == []


class _Claim:
    run_id = "run-1"
    fence = 2

    def __init__(self, *features: str) -> None:
        self._features = features

    def journal_accepts(self, feature: str) -> bool:
        return feature in self._features


async def _steps(claim: Any, sink: Any) -> list[Any]:  # noqa: ANN401
    return followups_steps(
        RecordedTransport([reply_events(json.dumps(ITEMS))]), claim=claim, question=QUESTION, enabled=True,
        child=False, bus=None, sink=sink, log=LOG, offer=_block,
    )


async def test_a_node_without_the_feature_is_sent_the_suggestions_alone() -> None:
    sink = _Sink()
    [step] = await _steps(_Claim(FOLLOWUPS), sink)
    await step.run(await step.prepare(_ending("search")))
    assert sink.calls == [(ITEMS, None)]


async def test_a_node_with_the_feature_is_sent_the_block_too() -> None:
    sink = _Sink()
    [step] = await _steps(_Claim(FOLLOWUPS, RUN_ANSWER_CHOICES), sink)
    await step.run(await step.prepare(_ending("search")))
    assert sink.calls == [(ITEMS, BLOCK)]


async def test_the_post_to_node_carries_the_block_beside_the_items_never_among_them() -> None:
    posted: list[dict[str, Any]] = []

    class _Route:
        async def post(self, path: str, *, body: dict[str, Any], operation: str) -> Any:  # noqa: ANN401
            posted.append({"path": path, "body": body})
            return SimpleNamespace(status_code=200)

    followups = AttemptFollowups(_Route())  # type: ignore[arg-type]
    assert await followups.deliver(ITEMS, BLOCK)
    assert await followups.deliver(ITEMS)
    assert await followups.deliver([], BLOCK)
    assert posted[0]["body"] == {"items": [{"text": t} for t in ITEMS], "answerChoices": BLOCK}
    assert all("kind" not in item for item in posted[0]["body"]["items"])
    # Without a block the body is what it always was.
    assert posted[1]["body"] == {"items": [{"text": t} for t in ITEMS]}
    # A block that came without suggestions is sent alone.
    assert posted[2]["body"] == {"items": [], "answerChoices": BLOCK}
