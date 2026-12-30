"""A run never loses the file its request asked for.

Nothing is refused before a limit: the durable loop's last rounds only say how many are left. A run cut by its turn,
token, cost, time or stall limit, and a run about to end after its latest attempt to save failed, gets a closing step
that runs only saving and run-ending calls, one more if it called anything there, and an answer-only turn after
calls in that one: never more than ``maxTurns + 3`` model calls. A reply without a tool call ends it at any step, and
nothing reads the request's wording.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from harness_core.access.spend import OutputAllowance, reservation_for
from harness_core.budget.errors import BudgetRefused
from harness_core.budget.memory import InMemoryBudgetLedger
from harness_core.budget.run_budget import ANSWER_RESERVE_S, RunBudget
from harness_core.budget.types import Amount, Cap, RunAccountRef
from harness_core.budget.wrap_up import WrapUpReserve, WrapUpSize
from harness_core.contracts import dump_contract, validate_contract
from harness_core.contracts.generated.common import ContentRef
from harness_core.contracts.generated.run_spec import RunGates, RunSpec, VerifyGate
from harness_core.failpoints import Arm, Nth, Raise
from harness_core.gates.verify import RunVerifier
from harness_core.kernel.core.messages import AssistantMessage, ToolCall, ToolMessage
from harness_core.kernel.core.responses import TokenUsage
from harness_core.kernel.core.tool_schema import ToolSchema
from harness_core.kernel.core.turn_limit import (
    cut_short_note,
    failed_save_note,
    save_round_note,
    second_save_note,
    wrap_up_note,
    wrap_window,
)
from harness_core.kernel.durable import ToolExecution, driver
from harness_core.kernel.durable.driver import _ClaimedRun
from harness_core.kernel.durable.ports import ModelFailed, TurnPlan
from harness_core.kernel.durable.transcript import encode_assistant
from harness_core.kernel.durable.wrap import (
    CLOSING_SLOT,
    SAVE_REFUSED,
    WRAP_WINDOW_SLOT,
    SaveAttempt,
    WrapRules,
    rounds_by_spend,
    with_addition,
)
from harness_core.testing import Reply, ToolCallSpec, armed
from harness_core.testing.ids import SeededIds
from harness_core.testing.model_types import Usage
from harness_core.testing.run_spec import minimal_run_spec
from tests.unit.harness_core.context.kernel_support import compiler
from tests.unit.harness_core.durable.support import (
    RUN,
    Crash,
    World,
    reply,
    scripted,
    stepping,
)
from tests.unit.harness_core.durable.test_budgetend import FakeWrapUp, Ledgered

if TYPE_CHECKING:
    from collections.abc import Mapping

    from harness_core.kernel.durable.ports import ModelCall
    from harness_core.testing.durable import ScriptedModelPort

ASK = "write up the travel cap and save it as report.md"
ANSWER = "I saved report.md with what I found; the hotel cap is not confirmed."
SAVE = ("run_code", {"name": "report.md"})
BAD = ("run_code", {"name": "report.md", "fail": True})
CALC = ("run_code", {"calc": True, "fail": True})


@dataclass
class _CountingWrapUp(FakeWrapUp):
    calls: list[int] = field(default_factory=list[int])

    async def hold(self, calls: int = 1) -> bool:
        self.calls.append(calls)
        return await super().hold(calls)


def _schema(name: str) -> ToolSchema:
    return ToolSchema(name=name, description=name, input_schema={"type": "object"})


def _world(*, denied: bool = False) -> tuple[World, list[str]]:
    """``run_code`` saves ``name``; ``fail`` fails the script; ``calc`` is a script that saves nothing."""
    world = World()
    saved: list[str] = []

    async def run_code(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        if args.get("fail"):
            return ToolExecution(status="error", content={"error": "boom"})
        if "name" in args:
            saved.append(str(args["name"]))
        return ToolExecution(status="ok", content={"wrote": args.get("name")})

    async def lookup(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        return ToolExecution(status="ok", content={"found": args.get("q")})

    world.tools.add("run_code", run_code, tags=[("category", "execute")], schema=_schema("run_code"))
    world.tools.add("lookup", lookup, tags=[("category", "read")], schema=_schema("lookup"))
    return world, saved


def _rules(*, can_save: bool = True) -> WrapRules:
    def attempt(name: str, args: Mapping[str, object], status: str, content: str) -> SaveAttempt | None:
        if args.get("calc"):
            return None
        return SaveAttempt(status == "ok", (str(args["name"]),) if status == "ok" else ())

    return WrapRules(
        saves=lambda name: name == "run_code",
        attempt=attempt,
        can_save=can_save,
        pricing_model="gpt-4o",
    )


def _look(n: int, *, tokens: int = 100) -> Reply:
    return Reply(
        tool_calls=[ToolCallSpec(id=f"look-{n}", name="lookup", args={"q": f"q{n}"})],
        usage=Usage(input_tokens=tokens, output_tokens=10),
    )


def _spec(max_turns: int, **budgets: Any) -> RunSpec:  # noqa: ANN401
    pinned = cast("dict[str, Any]", dump_contract(minimal_run_spec(max_turns=max_turns)))
    pinned["budgets"].update(budgets)
    return validate_contract(RunSpec, pinned)


def _final(world: World) -> dict[str, Any]:
    return dict(world.events("run.completed")[0].data)


def _slots(world: World) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for event in world.events("loop.state_saved"):
        out.update(cast("dict[str, Any]", event.data["slots"]))
    return out


def _windows(world: World) -> list[dict[str, Any]]:
    return [
        e.data["slots"][WRAP_WINDOW_SLOT]  # type: ignore[index,call-overload]
        for e in world.events("loop.state_saved")
        if WRAP_WINDOW_SLOT in cast("dict[str, Any]", e.data["slots"])
    ]


def _newest(port: ScriptedModelPort, call: int) -> str:
    message = port.calls[call].messages[-1]
    assert isinstance(message, ToolMessage)
    return message.step_footer


def _results(port: ScriptedModelPort, call: int = -1) -> list[str]:
    return [str(m.content) for m in port.calls[call].messages if isinstance(m, ToolMessage)]


async def _answer(world: World) -> str:
    final = [e for e in world.events("message.completed") if e.data.get("isFinal")]
    return (await world.blob(cast("dict[str, Any]", final[-1].data["textRef"]))).decode()


def _offered(port: ScriptedModelPort, call: int) -> set[str]:
    return {t.name for t in port.calls[call].tools or []}


def _all_text(port: ScriptedModelPort, call: int) -> str:
    return "\n".join(m.model_dump_json() for m in port.calls[call].messages)


class _Between:
    """``port``, with ``on`` run before the ``at``-th call (from 1)."""

    def __init__(self, port: ScriptedModelPort, at: int, on: Any) -> None:  # noqa: ANN401
        # A provider that is down stays down: a failing ``on`` fails every call from the ``at``-th, retries included.
        self.port, self.at, self.on, self.n = port, at, on, 0

    async def sample(self, call: ModelCall, on_delta: Any) -> Any:  # noqa: ANN401
        self.n += 1
        if self.n == self.at or (self.on is _fail and self.n > self.at):
            self.on()
        return await self.port.sample(call, on_delta)

    def restore(self, raw: bytes, *, provider: str, transport: str) -> Any:  # noqa: ANN401
        return self.port.restore(raw, provider=provider, transport=transport)


def _fail() -> None:
    raise ModelFailed("server_error")


# ---- before the limit


def test_the_window_is_two_or_three_rounds_and_never_the_first() -> None:
    assert [wrap_window(n) for n in (1, 2, 3, 8, 10, 14, 15, 40, 100)] == [0, 1, 2, 2, 2, 2, 3, 3, 3]


@pytest.mark.parametrize("left", [None, 1, 2, 3])
@pytest.mark.parametrize("can_save", [True, False])
def test_the_rounds_left_note_never_tells_the_model_to_stop(left: int | None, can_save: bool) -> None:
    note = wrap_up_note(left, "turns", can_save=can_save).lower()
    for stop in ("then reply", "without calling tools", "do not call", "reply now", "final answer"):
        assert stop not in note
    assert ("save" in note) is can_save


@pytest.mark.parametrize("max_turns", [3, 8, 15])
async def test_nothing_is_refused_before_the_limit_and_the_note_says_to_save(max_turns: int) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=max_turns)
    looks = [_look(n) for n in range(1, max_turns)]
    _, port = scripted(*looks, reply("", ("create_issue", {"title": "x"}), ("lookup", {"q": "late"})), reply("done"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed"
    assert not any(SAVE_REFUSED in r for r in _results(port))
    assert len(world.saas.effects) == 1
    window = wrap_window(max_turns)
    assert [w["left"] for w in _windows(world)] == list(range(window, 0, -1))
    assert "save what you have found for it now" in _newest(port, max_turns - window) and "update it later" in _newest(port, max_turns - window)
    assert "You can still call tools in this round" in _newest(port, max_turns - 1)


async def test_a_run_that_saves_early_is_sent_what_it_was_sent_without_the_rules() -> None:
    sent: list[list[str]] = []
    for wrapped in (True, False):
        world, saved = _world()
        world.admit(text=ASK, max_turns=15)
        _, port = scripted(_look(1), reply("", SAVE), reply(ANSWER))
        overrides = {"wrap": _rules()} if wrapped else {}
        _ = await world.run(world.kernel(port, **overrides))
        sent.append([m.model_dump_json() for call in port.calls for m in call.messages])
        assert len(port.calls) == 3 and _windows(world) == []
    assert sent[0] == sent[1]


# ---- the closing step of a cut run


async def test_a_cut_run_gets_a_step_to_save_and_answers_in_the_next() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=3)
    _, port = scripted(_look(1), _look(2), _look(3), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"]
    assert await _answer(world) == ANSWER
    assert _final(world) == {"outcome": "answered", "truncatedBy": "turns"}
    assert len(port.calls) == 5
    assert port.calls[3].tool_choice is None and _offered(port, 3) == {"lookup", "run_code"}
    assert _newest(port, 3).endswith(save_round_note("turns"))
    assert _offered(port, 2) == {"lookup", "run_code"}
    assert port.calls[4].tool_choice is None and _offered(port, 4) == {"lookup", "run_code"}
    assert _newest(port, 4).endswith(second_save_note("turns"))
    # The data the run gathered is in the closing step's context.
    assert all(f"q{n}" in _all_text(port, 3) for n in (1, 2, 3))
    assert _slots(world)[CLOSING_SLOT] == {"turns": [4, 5], "reason": "turns"}


async def test_a_plain_question_cut_short_costs_no_extra_call() -> None:
    world, saved = _world()
    world.admit(text="what is the travel cap", max_turns=3)
    _, port = scripted(_look(1), _look(2), _look(3), reply("400 USD; it stopped early."))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == 4
    assert await _answer(world) == "400 USD; it stopped early."
    assert _final(world) == {"outcome": "answered", "truncatedBy": "turns"}


async def test_a_run_with_no_tool_that_saves_has_no_closing_step() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules(can_save=False)))

    assert len(port.calls) == 3 and port.calls[2].tool_choice == "none" and CLOSING_SLOT not in _slots(world)


async def test_a_call_that_saves_nothing_is_refused_by_name_in_the_closing_step() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(
        _look(1), _look(2), reply("", ("lookup", {"q": "more"}), ("create_issue", {"title": "x"}), SAVE), reply(ANSWER)
    )
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"]
    assert world.saas.effects == []
    assert sum(SAVE_REFUSED in r for r in _results(port)) == 2
    assert len(port.calls) == 4, "the step after it answers"


@pytest.mark.parametrize(
    "first", [BAD, ("run_code", {"name": "figures.json"}), ("lookup", {"q": "late"})],
    ids=["failed", "saved-another-file", "refused-read"],
)
async def test_a_second_step_follows_any_call_in_the_first(first: tuple[str, dict[str, Any]]) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", first), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and "report.md" in saved
    assert len(port.calls) == 5 == 2 + 3
    assert _offered(port, 3) == {"lookup", "run_code"} and port.calls[3].tool_choice is None
    assert _newest(port, 3).endswith(second_save_note("turns"))
    assert port.calls[4].tool_choice == "none" and _newest(port, 4).endswith(cut_short_note("turns"))
    assert _slots(world)[CLOSING_SLOT]["turns"] == [3, 4]


@pytest.mark.parametrize("max_turns", [1, 2, 3, 8])
@pytest.mark.parametrize("step", [BAD, SAVE])
async def test_the_bound_is_three_calls_past_max_turns(max_turns: int, step: tuple[str, dict[str, Any]]) -> None:
    """A model that fails, or saves only one of two files, every time it is let: ``maxTurns + 3`` calls, no more."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=max_turns)
    looks = [_look(n) for n in range(max_turns)]
    model, port = scripted(*looks, reply("", step), reply("", step), reply("", step), reply("", step))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == max_turns + 3
    assert port.calls[-1].tool_choice == "none" and model.remaining == 1


async def test_a_save_cut_off_at_the_output_limit_gets_the_second_step() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    cut = Reply(tool_calls=[ToolCallSpec(name="run_code", args={"name": "report.md"})], stop_reason="max_tokens")
    _, port = scripted(_look(1), _look(2), cut, reply("", SAVE), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert saved == ["report.md"] and await _answer(world) == ANSWER


@pytest.mark.parametrize("at", [3, 4, 5])
async def test_a_model_error_in_a_closing_step_still_ends_the_run(at: int) -> None:
    """At the first step, the second step and the answer."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", BAD), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(_Between(port, at, _fail), wrap=_rules()))

    assert done.status == "completed"
    assert _final(world)["truncatedBy"] == "turns"
    assert saved == ([] if at < 5 else ["report.md"])


@pytest.mark.parametrize("at", [2, 3, 4, 5])
async def test_input_queued_during_a_closing_step_reaches_the_answer_or_waits(at: int) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", BAD), reply("", SAVE), reply(ANSWER), reply("extra"))
    queue = _Between(port, at, lambda: world.journal.queue_input(RUN, "also add the 2025 cap"))
    done = await world.run(world.kernel(queue, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"] and len(port.calls) == 5
    assert _final(world)["truncatedBy"] == "turns"
    seen = "also add the 2025 cap" in _all_text(port, 4)
    assert seen or not world.events("input.consumed"), "consumed only when the model was shown it"


async def test_no_compaction_runs_in_a_closing_step() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    compacted: list[int] = []

    async def compact(*_: object, **__: object) -> None:
        compacted.append(len(port.calls))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_ClaimedRun, "_user_compact", compact)
        _ = await world.run(world.kernel(port, wrap=_rules()))

    assert compacted == [0, 1], "asked before the two working calls only"


@pytest.mark.parametrize(("can_save", "held"), [(True, {2}), (False, {1})])
async def test_a_run_that_can_save_holds_the_reserve_for_two_closing_calls(can_save: bool, held: set[int]) -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=8)
    _, port = scripted(_look(1), reply(ANSWER))
    wrap = _CountingWrapUp()
    _ = await world.run(world.kernel(port, wrap=_rules(can_save=can_save), wrap_up=wrap))  # type: ignore[arg-type]

    assert set(wrap.calls) == held


async def test_a_token_cap_that_trips_first_still_saves_the_file_from_the_reserve() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    wrap = FakeWrapUp()
    ledgered = Ledgered(port, wrap, allow=2)
    done = await world.run(world.kernel(ledgered, wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    assert done.status == "completed"
    assert saved == ["report.md"]
    assert await _answer(world) == ANSWER
    assert _final(world) == {"outcome": "answered", "truncatedBy": "budget"}
    assert wrap.drawn == 2, "the save round and the answer each drew on the reserve"


_ACC = RunAccountRef("org-1", "run-1")


@dataclass
class _Metered:
    """``port`` paying each call from a real ledger, the armed reservation first."""

    port: ScriptedModelPort
    ledger: InMemoryBudgetLedger
    wrap: WrapUpReserve
    prompt: int
    n: int = 0

    async def sample(self, call: ModelCall, on_delta: Any) -> Any:  # noqa: ANN401
        self.n += 1
        size = min(self.prompt, self.wrap.size.input_tokens) if call.max_output_tokens else self.prompt
        held = self.wrap.take()
        if held is None:
            wanted, least = reservation_for(
                size, "gpt-5.4", OutputAllowance(), charges_usd=False, output_limit=call.max_output_tokens
            )
            try:
                held = await self.ledger.reserve(_ACC, f"c{self.n}", wanted, minimum=least, ttl_s=60)
            except BudgetRefused as refused:
                raise ModelFailed("budget_exhausted") from refused
        got = await self.port.sample(call, on_delta)
        _ = await self.ledger.commit(held, Amount(0, size + 500))
        return got

    def restore(self, raw: bytes, *, provider: str, transport: str) -> Any:  # noqa: ANN401
        return self.port.restore(raw, provider=provider, transport=transport)


async def _capped(world: World, cap: int, prompt: int, port: ScriptedModelPort, rules: WrapRules) -> _Metered:
    ledger = InMemoryBudgetLedger(world.clock)
    await ledger.open_root(_ACC, Cap(None, cap))
    wrap = WrapUpReserve(
        accounts=ledger, account=_ACC, pricing_model="gpt-5.4", ids=SeededIds(1),
        size=WrapUpSize.for_window(None), charges_usd=False, clock=world.clock,
    )
    metered = _Metered(port, ledger, wrap, prompt)
    _ = await world.run(world.kernel(metered, wrap=rules, wrap_up=wrap))
    return metered


async def test_the_save_at_the_turn_limit_leaves_the_answers_share_of_a_nearly_spent_cap() -> None:
    """Three calls of 100k leave room for the save and, only because it was held first, the answer."""
    world, saved = _world()
    world.admit(text=ASK, spec=_spec(3, maxTokens=450_000))
    _, port = scripted(_look(1), _look(2), _look(3), reply("", SAVE), reply(ANSWER))
    _ = await _capped(world, 450_000, 100_000, port, _rules())

    assert saved == ["report.md"] and await _answer(world) == ANSWER
    assert _final(world)["truncatedBy"] == "turns"


async def test_when_only_one_closing_call_fits_the_file_wins_and_no_model_words_the_answer() -> None:
    world, saved = _world()
    world.admit(text=ASK, spec=_spec(9, maxTokens=1_000_000))
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    wrap = FakeWrapUp()
    done = await world.run(world.kernel(Ledgered(port, wrap, allow=2), wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    assert done.status == "completed" and saved == ["report.md"]


async def test_a_save_round_that_cannot_be_paid_for_still_answers() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(_look(1), reply("never"))
    wrap = FakeWrapUp(can_hold=False)
    ledgered = Ledgered(port, wrap, allow=1)
    done = await world.run(world.kernel(ledgered, wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    assert done.status == "completed"
    assert _final(world) == {"outcome": "answered", "truncatedBy": "budget"}
    assert saved == []


async def test_the_dollar_cap_opens_the_window_from_the_journaled_usage() -> None:
    world, saved = _world()
    # gpt-4o: each response costs about 0.025 USD, so a cap of 0.06 pays for about one more after the first.
    world.admit(text=ASK, spec=_spec(40, maxCostUsd=0.06))
    _, port = scripted(_look(1, tokens=10_000), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed"
    (window, *_) = _windows(world)
    assert (window["turn"], window["limit"], window["left"]) == (2, "budget", 1)
    assert "about 1 tool round left" in _newest(port, 1) and "spending limit" in _newest(port, 1)
    assert saved == ["report.md"]


def test_rounds_by_spend_takes_the_nearer_cap_and_leaves_what_is_held() -> None:
    usage = TokenUsage(input_tokens=900, output_tokens=100)
    assert rounds_by_spend([usage] * 2, model="gpt-4o", max_tokens=10_000, max_cost_usd=0, held_tokens=0, held_micros=0) == 8
    assert rounds_by_spend([usage], model="gpt-4o", max_tokens=10_000, max_cost_usd=0, held_tokens=7_000, held_micros=0) == 2
    assert rounds_by_spend([], model="gpt-4o", max_tokens=10, max_cost_usd=1, held_tokens=0, held_micros=0) is None


async def test_the_working_time_running_out_still_saves_the_file_first() -> None:
    world, saved = _world()
    # More than one answer's reserve (231 s), less than it and the share of the run's time kept for saving (25 s).
    deadline = (world.clock.now() + timedelta(seconds=250)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text=ASK, spec=_spec(15, calendarDeadline=deadline))
    _, port = scripted(_look(1), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed"
    assert _final(world) == {"outcome": "answered", "truncatedBy": "time"}
    assert saved == ["report.md"] and await _answer(world) == ANSWER


async def test_a_stalled_run_still_saves_the_file_it_owes() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    same = [_look(0) for _ in range(4)]
    _, port = scripted(*same, reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed"
    assert _final(world) == {"outcome": "answered", "truncatedBy": "stall"}
    assert saved == ["report.md"] and await _answer(world) == ANSWER


async def test_a_save_that_needs_approval_in_the_closing_step_runs_once_approved() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    model, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))

    def ask_for_code(call: Any, effect: Any) -> str:  # noqa: ANN401
        return "ask" if effect.effect == "execute" else "allow"

    kernel = lambda: world.kernel(port, wrap=_rules(), approval=ask_for_code)  # noqa: E731
    first = await world.run(kernel())
    assert first.status == "suspended" and saved == []

    world.journal.resolve_interaction(RUN, "ix.approve.t3.0", "approved")
    done = await world.run(kernel())
    assert done.status == "completed"
    assert saved == ["report.md"] and await _answer(world) == ANSWER
    assert model.remaining == 0


async def test_a_save_a_person_denied_is_no_failed_save() -> None:
    """The run is ending by itself after the refusal: it is not given a step to try again."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", SAVE), reply("Not saved, as you said."), reply("never"))
    kernel = lambda: world.kernel(  # noqa: E731
        port, wrap=_rules(), approval=lambda c, e: "ask" if e.effect == "execute" else "allow"
    )
    assert (await world.run(kernel())).status == "suspended"
    world.journal.resolve_interaction(RUN, "ix.approve.t1.0", "denied")
    done = await world.run(kernel())

    assert done.status == "completed" and saved == [] and len(port.calls) == 2
    assert CLOSING_SLOT not in _slots(world)


async def test_the_compiled_request_carries_the_window_note_and_keeps_it_as_sent() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=3)
    _, port = scripted(_look(1), _look(2), _look(3), reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules(), context=compiler()))

    assert done.status == "completed"
    assert saved == ["report.md"]
    third = [m for m in port.calls[2].messages if isinstance(m, ToolMessage)][-1]
    assert "1 tool round left" in third.step_footer
    footers = [m.step_footer for m in port.calls[3].messages if isinstance(m, ToolMessage)]
    assert save_round_note("turns") in footers[-1]
    later = [m for m in port.calls[3].messages if isinstance(m, ToolMessage) and m.tool_call_id == third.tool_call_id]
    assert [m.step_footer for m in later] == [third.step_footer]


@pytest.mark.parametrize("hit", [3, 4, 5, 6])
async def test_a_worker_lost_around_the_closing_steps_decides_the_same_and_saves_once(hit: int) -> None:
    """Crash after the response of the last round (3), of each closing step (4, 5) and of the answer (6)."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=3)
    model, port = scripted(_look(1), _look(2), _look(3), reply("", BAD), reply("", SAVE), reply(ANSWER))
    with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(hit))}):
        await world.crash(world.kernel(port, wrap=_rules()))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and model.remaining == 0
    assert saved == ["report.md"] and await _answer(world) == ANSWER
    assert _final(world) == {"outcome": "answered", "truncatedBy": "turns"}


@pytest.mark.parametrize("hit", [2, 3, 4])
async def test_a_run_journaled_without_the_rules_finishes_under_them(hit: int) -> None:
    """Started by a worker that knows no closing step, lost, and finished by one that does."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=3)
    _, port = scripted(_look(1), _look(2), _look(3), reply("", SAVE), reply(ANSWER), reply("x"))
    with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(hit))}):
        await world.crash(world.kernel(port))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) <= 6
    assert saved == (["report.md"] if hit < 4 else [])


# ---- the closing step of a run ending by itself after a failed save

PASTED = "Here are both files, pasted: ..."


async def test_a_run_ending_after_failed_saves_gets_a_step_to_save() -> None:
    """The script fails three ways, then the model pastes the files into its reply."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(
        _look(1), reply("", BAD), reply("", BAD), reply("", BAD), reply(PASTED), reply("", SAVE), reply(ANSWER)
    )
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"]
    assert await _answer(world) == ANSWER
    assert _final(world) == {"outcome": "answered"}, "no limit cut it"
    assert failed_save_note() in _all_text(port, 5) and _offered(port, 5) == {"lookup", "run_code"}
    assert port.calls[6].tool_choice is None and _newest(port, 6).endswith(second_save_note(None))
    assert failed_save_note() not in _all_text(port, 4)


@pytest.mark.parametrize(
    ("steps", "requested"),
    [
        ([CALC], ()),
        ([SAVE, CALC], ("report.md",)),
        ([BAD, SAVE], ("report.md",)),
        ([], ()),
        ([SAVE], ("report.md", "other.md")),
    ],
    ids=["unrelated-error", "saved-then-unrelated-error", "saved-since", "no-file-asked", "one-of-two-saved-no-error"],
)
async def test_a_run_that_ends_well_is_not_delayed(
    steps: list[tuple[str, dict[str, Any]]], requested: tuple[str, ...]
) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(_look(1), *[reply("", s) for s in steps], reply(ANSWER), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == len(steps) + 2
    assert CLOSING_SLOT not in _slots(world)


async def test_one_of_two_saves_in_a_step_failing_is_a_failed_save() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", SAVE, BAD), reply(PASTED), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    # The step saved nothing, so what the run had already said stays in front of what it says now.
    assert len(port.calls) == 3 and await _answer(world) == f"{PASTED}\n\n{ANSWER}"


async def test_the_step_answered_in_words_is_final() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("I cannot save it."), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == 3
    # The step's reply is the last word, but it saved nothing: a one-line reply must not replace the pasted
    # document it was asked to save, which is the only copy the person has.
    assert await _answer(world) == f"{PASTED}\n\nI cannot save it."


@pytest.mark.parametrize("max_turns", [2, 3, 15])
async def test_saves_that_keep_failing_end_within_the_bound(max_turns: int) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=max_turns)
    working = [*(_look(n) for n in range(max_turns - 2)), reply("", BAD)]
    model, port = scripted(*working, reply(PASTED), reply("", BAD), reply("", BAD), reply(ANSWER), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == max_turns + 3
    assert port.calls[-1].tool_choice == "none" and model.remaining == 1
    assert _final(world) == {"outcome": "answered"}


@pytest.mark.parametrize("at", [3, 4, 5])
async def test_a_step_that_cannot_be_taken_keeps_the_answer_the_run_had(at: int) -> None:
    """A model error at the step, at the second one and at the answer after them."""
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("", BAD), reply("", BAD), reply(ANSWER))
    done = await world.run(world.kernel(_Between(port, at, _fail), wrap=_rules()))

    assert done.status == "completed"
    assert await _answer(world) == PASTED and _final(world) == {"outcome": "answered"}


async def test_a_step_that_cannot_be_paid_for_keeps_the_answer_the_run_had() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("never"))
    presenter = _Ending()
    model = Ledgered(port, FakeWrapUp(can_hold=False), allow=2, scope="org")
    done = await world.run(world.kernel(model, wrap=_rules(), presenter=presenter))

    assert done.status == "completed" and await _answer(world) == PASTED
    # The reader is told that money, and whose, stopped the saving.
    assert _final(world) == {"outcome": "answered", "truncatedBy": "budget"}
    assert presenter.seen[-1].truncated_by == "budget" and presenter.seen[-1].budget_scope == "org"


async def test_a_step_that_says_nothing_keeps_the_answer_the_run_had() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply(""))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and await _answer(world) == PASTED


async def test_a_message_queued_during_a_step_that_says_nothing_is_worked_on_too() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply(""), reply("The 2025 cap is 300 USD."))
    queue = _Between(port, 3, lambda: world.journal.queue_input(RUN, "and the 2025 cap?"))
    done = await world.run(world.kernel(queue, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == 4
    assert "and the 2025 cap?" in _all_text(port, 3) and "The 2025 cap is 300 USD." in await _answer(world)


async def test_a_message_queued_during_the_step_is_worked_on_afterwards() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("Saved nothing."), _look(9), reply("follow-up done"))
    queue = _Between(port, 3, lambda: world.journal.queue_input(RUN, "and the 2025 cap?"))
    done = await world.run(world.kernel(queue, wrap=_rules()))

    assert done.status == "completed" and await _answer(world) == "follow-up done"
    assert _offered(port, 3) >= {"lookup", "run_code"} and port.calls[4].tool_choice is None


@pytest.mark.parametrize("hit", [2, 3, 4])
async def test_a_worker_lost_around_the_step_after_a_failed_save_decides_the_same(hit: int) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    model, port = scripted(reply("", BAD), reply(PASTED), reply("", SAVE), reply(ANSWER))
    with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(hit))}):
        await world.crash(world.kernel(port, wrap=_rules()))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and model.remaining == 0
    assert saved == ["report.md"] and await _answer(world) == ANSWER


async def test_turns_and_tokens_running_out_together_still_give_one_closing_step() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    wrap = FakeWrapUp()
    _ = await world.run(world.kernel(Ledgered(port, wrap, allow=2), wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    assert saved == ["report.md"] and await _answer(world) == ANSWER and len(port.calls) == 4


@pytest.mark.parametrize("seconds", [300, 600, 690])
async def test_a_short_deadline_refuses_nothing_and_still_saves(seconds: int) -> None:
    world, saved = _world()
    deadline = (world.clock.now() + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text=ASK, spec=_spec(1 if seconds == 300 else 15, calendarDeadline=deadline))
    looks = [_look(1)] if seconds == 300 else [_look(1), _look(2)]
    _, port = scripted(*looks, reply("", SAVE), reply(ANSWER))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"]
    assert not any(SAVE_REFUSED in r for r in _results(port))


async def test_a_run_gets_the_step_once_even_when_a_limit_cuts_the_follow_up() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=6)
    _, port = scripted(
        reply("", BAD), reply(PASTED), reply("Saved nothing."), _look(4), _look(5), _look(6), reply(ANSWER), reply("never")
    )
    queue = _Between(port, 3, lambda: world.journal.queue_input(RUN, "and the 2025 cap?"))
    done = await world.run(world.kernel(queue, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == 7
    assert port.calls[6].tool_choice == "none" and _slots(world)[CLOSING_SLOT]["turns"] == [3]


# ---- what decides is what the run did, never how the request was worded

_PHRASINGS = (
    "Schreibe mir den Vorfallbericht als Word-Dokument, vorfall.docx.",
    "Kannst du das als PDF rausgeben?",
    "Rédige le compte rendu dans un fichier Word, s'il te plaît.",
    "Il me faut le tableau au format Excel.",
    "Prepárame la presentación; la quiero en PowerPoint.",
    "Déjalo todo en informe.docx cuando acabes.",
    "Preciso disso num documento para enviar à equipa: relatorio.docx.",
    "Mi serve un foglio di calcolo con i totali.",
    "Zet het in een bestand dat ik kan doorsturen.",
    "Przygotuj raport w pliku raport.docx.",
    "Подготовь отчёт в виде документа Word.",
    "Bu özeti bir dosya olarak istiyorum.",
    "मुझे यह रिपोर्ट एक Word फ़ाइल में चाहिए।",
    "レポートをワードファイルでください。",
    "请把评审做成一个我可以转发的 Word 文档。",
    "이 내용을 문서 파일로 정리해 주세요.",
    "أريد التقرير في ملف وورد.",
    "I'll need something attachable for the steering group.",
    "docx pls, same structure as our incident template",
    "The board only reads decks. Sort me out.",
    "One page. Attachment. Friday.",
    "what is the travel cap",
)


@pytest.mark.parametrize("text", _PHRASINGS)
async def test_a_cut_run_saves_what_is_still_missing_however_it_was_asked(text: str) -> None:
    """The first step saves the figures and not the document; the next one still offers the tools that save."""
    world, saved = _world()
    world.admit(text=text, max_turns=2)
    figures = ("run_code", {"name": "figures.json"})
    _, port = scripted(_look(1), _look(2), reply("", figures), reply("", SAVE), reply(ANSWER), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["figures.json", "report.md"]
    assert len(port.calls) == 5 and _offered(port, 3) == {"lookup", "run_code"} and port.calls[3].tool_choice is None
    assert _newest(port, 3).endswith(second_save_note("turns")) and port.calls[4].tool_choice == "none"


@pytest.mark.parametrize("text", _PHRASINGS)
async def test_a_run_that_ends_by_itself_without_a_failed_save_is_never_delayed(text: str) -> None:
    world, _ = _world()
    world.admit(text=text, max_turns=15)
    _, port = scripted(_look(1), reply("I could not attach it; here it is."), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and len(port.calls) == 2 and CLOSING_SLOT not in _slots(world)


async def test_the_step_after_a_save_answers_in_the_same_call_the_answer_would_have_taken() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER), reply("never"))
    done = await world.run(world.kernel(port, wrap=_rules()))

    assert done.status == "completed" and saved == ["report.md"] and len(port.calls) == 4
    assert await _answer(world) == ANSWER and _final(world) == {"outcome": "answered", "truncatedBy": "turns"}


async def test_a_model_that_saves_the_same_file_again_is_stopped_at_the_bound() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply("", SAVE), reply(ANSWER), reply("never"))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert saved == ["report.md", "report.md"] and len(port.calls) == 5 and await _answer(world) == ANSWER


def test_every_closing_note_says_a_binary_file_is_written_by_code() -> None:
    notes = (save_round_note("turns"), failed_save_note(), second_save_note(None), second_save_note("time"))
    assert all("A .docx, .xlsx, .pptx, .pdf or image file cannot be saved as text" in note for note in notes)


# ---- the time and tokens held for the ending


@pytest.mark.parametrize(
    ("seconds", "with_saving", "without"), [(300, 2, 4), (480, 11, 13), (600, 15, 15), (900, 15, 15), (3600, 15, 15)]
)
@pytest.mark.parametrize("can_save", [True, False])
async def test_a_deadline_keeps_a_share_of_the_run_for_saving(
    seconds: int, with_saving: int, without: int, can_save: bool
) -> None:
    """Rounds of 20 s: what is held for saving grows with the run's time, up to one answer's reserve."""
    world = World()
    world.journal._lease_ms = 10**8  # type: ignore[attr-defined]

    async def lookup(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        await stepping(world)(20)
        return ToolExecution(status="ok", content={"found": args.get("q")})

    world.tools.add("lookup", lookup, tags=[("category", "read")], schema=_schema("lookup"))
    deadline = (world.clock.now() + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text="what is the cap?", spec=_spec(15, calendarDeadline=deadline))
    rounds: list[int] = []

    class Model:
        async def sample(self, call: ModelCall, on_delta: Any) -> Any:  # noqa: ANN401
            footers = [m.step_footer for m in call.messages if isinstance(m, ToolMessage)]
            stop = call.tool_choice == "none" or (footers and "You have reached" in (footers[-1] or ""))
            rounds.append(len(rounds))
            _, port = scripted(reply("done") if stop else _look(len(rounds)))
            return await port.sample(call, on_delta)

        def restore(self, raw: bytes, *, provider: str, transport: str) -> Any:  # noqa: ANN401
            return scripted(reply("x"))[1].restore(raw, provider=provider, transport=transport)

    done = await world.run(world.kernel(Model(), wrap=_rules(can_save=can_save)))

    assert done.status == "completed"
    assert len(rounds) - 1 == (with_saving if can_save else without)


# ---- the answer already given


def test_a_closing_reply_adds_to_the_answer_unless_one_holds_the_other_word_for_word() -> None:
    document = "\n".join(f"Finding {i}: the certificate of host {i} expired on day {i}." for i in range(20))
    line = "I could not save the file."
    assert with_addition(document, line) == f"{document}\n\n{line}"
    assert with_addition("", line) == line
    assert with_addition(document, f"{document}\n\n{line}") == f"{document}\n\n{line}"
    assert with_addition(document, "Finding 2: the certificate of host 2 expired on day 2.") == document
    # A repeat with anything left out or reworded is shown as well as the original: nothing is lost.
    gapped = "\n".join(line for line in document.splitlines() if not line.startswith(("Finding 3:", "Finding 7:")))
    for again in (document.replace("day 3.", "day three."), gapped):
        assert with_addition(document, again) == f"{document}\n\n{again}"
    # Words inside a line are not a repeat of it, either way.
    assert with_addition("Sorry. No.", "No.") == "Sorry. No.\n\nNo."
    assert with_addition("Done.", "Not Done. Sorry.") == "Done.\n\nNot Done. Sorry."
    cjk = "".join(f"第{i}项证书已于今天上午十一点过期。" for i in range(12))
    assert with_addition(cjk, cjk) == cjk
    reworded = cjk.replace("第0项", "首项")
    assert with_addition(cjk, reworded) == f"{cjk}\n\n{reworded}"


async def test_the_answer_after_a_second_step_keeps_the_pasted_document() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("", BAD), reply("", BAD), reply("No file."))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert saved == [] and await _answer(world) == f"{PASTED}\n\nNo file."


# ---- what a step may not do


async def test_a_message_queued_in_the_last_round_is_not_shown_to_the_step_for_saving() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER), reply("extra"))
    queue = _Between(port, 2, lambda: world.journal.queue_input(RUN, "also add the 2025 cap"))
    _ = await world.run(world.kernel(queue, wrap=_rules()))

    assert "also add the 2025 cap" not in _all_text(port, 2)


@pytest.mark.parametrize("compiled", [True, False])
async def test_a_step_for_saving_compacts_nothing_on_either_path(compiled: bool) -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    reduced: list[int] = []

    async def reduce(*_: object, **__: object) -> None:
        reduced.append(len(port.calls))

    over: dict[str, Any] = (
        {"context": compiler()} if compiled else {"compactor": compiler(), "auto_compact": True}
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_ClaimedRun, "_reduce", reduce)
        _ = await world.run(world.kernel(port, wrap=_rules(), **over))

    assert saved == ["report.md"] and reduced == [0, 1], "before the two working calls only"


async def test_a_strategy_that_cuts_the_run_in_a_step_does_not_take_the_step_away() -> None:
    class Cuts:
        def before(self, turn: int, state: Any, previous: Any) -> TurnPlan:  # noqa: ANN401
            return TurnPlan(cut_short="budget") if turn >= 3 else TurnPlan()

    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules(), director=Cuts()))

    assert saved == ["report.md"] and _final(world)["truncatedBy"] == "turns"


async def test_an_answer_the_strategy_wrote_after_a_failed_save_gets_no_step() -> None:
    class Writes:
        def before(self, turn: int, state: Any, previous: Any) -> TurnPlan:  # noqa: ANN401
            return TurnPlan(synthetic=AssistantMessage(content="Handed over.")) if turn == 2 else TurnPlan()

    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply("never"))
    _ = await world.run(world.kernel(port, wrap=_rules(), director=Writes()))

    assert len(port.calls) == 1 and CLOSING_SLOT not in _slots(world)


async def test_an_answer_cut_off_at_the_output_limit_after_a_failed_save_gets_no_step() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    cut = reply("part ").model_copy(update={"stop_reason": "max_tokens"})
    _, port = scripted(reply("", BAD), *[cut] * 12)
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert CLOSING_SLOT not in _slots(world)


async def test_no_step_is_taken_when_the_time_for_it_is_gone() -> None:
    world, _ = _world()
    deadline = (world.clock.now() + timedelta(seconds=900)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text=ASK, spec=_spec(15, calendarDeadline=deadline))
    _, port = scripted(reply("", BAD), reply(PASTED), reply("never"))
    late = _Between(port, 2, lambda: world.clock.advance(700))
    world.journal._lease_ms = 10**8  # type: ignore[attr-defined]
    _ = await world.run(world.kernel(late, wrap=_rules()))

    assert len(port.calls) == 2 and await _answer(world) == PASTED


async def test_the_window_leaves_both_closing_calls_unspent() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(_look(1), reply(ANSWER))
    wrap = FakeWrapUp()
    held: list[int] = []

    def rounds(*_: object, **kwargs: Any) -> None:  # noqa: ANN401
        held.append(kwargs["held_tokens"])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(driver, "rounds_by_spend", rounds)
        _ = await world.run(world.kernel(port, wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    one = wrap.size.amount("gpt-4o", charges_usd=True).tokens
    assert held and held[-1] == 2 * one


async def test_a_save_that_was_cancelled_is_no_attempt() -> None:
    """Only a cancelled run journals one today; it must not read as a failed save if that changes."""
    call = ToolCall(id="c1", name="run_code", arguments={"name": "report.md"})
    invocation = SimpleNamespace(
        call_id="c1", state="completed", status="cancelled", decision=None, denied_rule=None, result_ref=None
    )

    async def blob(_: str) -> bytes:
        return encode_assistant(AssistantMessage(content="", tool_calls=[call]))

    run = SimpleNamespace(
        k=SimpleNamespace(wrap=_rules()),
        run=SimpleNamespace(
            response_for=lambda _: SimpleNamespace(tool_calls=["c1"], message_ref="m"),
            invocations_for=lambda _: [invocation],
        ),
        renderer=SimpleNamespace(blob=blob),
        tool_lists=SimpleNamespace(unwrap=lambda c: c),
    )

    assert await _ClaimedRun._save_attempts(cast("_ClaimedRun", run), 1) == []
    invocation.status = "error"
    assert await _ClaimedRun._save_attempts(cast("_ClaimedRun", run), 1) == [SaveAttempt(False)]


# ---- what the notes ask for


def test_no_note_asks_for_a_file_with_nothing_in_it() -> None:
    notes = [
        wrap_up_note(1, 15, can_save=True),
        save_round_note("turns"),
        failed_save_note(),
        second_save_note("turns"),
        second_save_note(None),
    ]
    assert all("do not save an empty file" in note and "what is missing" in note for note in notes)
    assert not any("leave blank" in note for note in notes)
    assert "save what you have found for it now" in wrap_up_note(3, 15, can_save=True)
    closing = save_round_note("turns")
    assert closing.index("still produce your best version") < closing.index("do not save an empty file")


# ---- what the card says


class _Ending:
    key = "test"

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def finalize(self, ending: Any) -> list[Any]:  # noqa: ANN401
        self.seen.append(ending)
        return []


@pytest.mark.parametrize(
    ("replies", "saved_while_ending"),
    [
        ([_look(1), _look(2), reply("", SAVE), reply(ANSWER)], ("report.md",)),  # saved in the closing step
        ([_look(1), reply("", SAVE), reply(ANSWER)], ("report.md",)),  # saved in the last round only
        ([_look(1), _look(2), reply(ANSWER)], ()),
    ],
)
async def test_a_cut_run_says_what_it_saved_as_it_ran_out(
    replies: list[Reply], saved_while_ending: tuple[str, ...]
) -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(*replies)
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), presenter=presenter))  # type: ignore[arg-type]

    assert presenter.seen[-1].saved_while_ending == saved_while_ending


async def test_the_window_opens_while_there_is_still_time_to_save_and_answer() -> None:
    world, _ = _world()
    # Room for another round, not for two answers and the share kept for saving (502 s).
    deadline = (world.clock.now() + timedelta(seconds=400)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text=ASK, spec=_spec(15, calendarDeadline=deadline))
    _, port = scripted(_look(1), _look(2), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert "save what you have found for it now" in _newest(port, 2)


async def test_each_closing_request_is_sized_by_the_reservation_it_draws() -> None:
    class Larger(FakeWrapUp):
        @property
        def next_size(self) -> WrapUpSize:
            return self.size.for_saving() if self.drawn == 0 else self.size

    world, saved = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(_look(1), _look(2), reply("", SAVE), reply(ANSWER))
    wrap = Larger()
    _ = await world.run(world.kernel(Ledgered(port, wrap, allow=2), wrap=_rules(), wrap_up=wrap))  # type: ignore[arg-type]

    assert saved == ["report.md"]
    assert port.calls[2].max_output_tokens == wrap.size.for_saving().output_tokens


# ---- a closing reply that is cut off, sent back, or checked


def _cut(text: str) -> Reply:
    return reply(text).model_copy(update={"stop_reason": "max_tokens"})


class _SendsBack:
    """Sends a cut-off reply, or the ``text`` it is told to, back to work."""

    def __init__(self, text: str | None = None) -> None:
        self.text = text

    async def review(self, message: Any, turn: int, run: Any) -> str | None:  # noqa: ANN401
        return "go on, please" if message.truncated or message.text == self.text else None


async def test_a_closing_reply_cut_off_and_continued_follows_the_whole_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _cut("Saving failed again, so please co"), reply("py it."))
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack(), presenter=presenter))  # type: ignore[arg-type]

    assert await _answer(world) == f"{PASTED}\n\nSaving failed again, so please copy it."
    assert presenter.seen[-1].answer_holds == PASTED


async def test_a_closing_reply_that_is_cut_off_and_then_continued_with_nothing_keeps_both() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _cut("Saving failed again."), reply(""))
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack()))  # type: ignore[arg-type]

    assert await _answer(world) == f"{PASTED}\n\nSaving failed again."


async def test_a_run_sent_back_to_work_after_a_closing_reply_leaves_the_earlier_text_where_it_was() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(
        reply("", BAD), reply(PASTED), reply("No."), reply("", CALC), reply("", CALC), reply("Something else.")
    )
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack("No."), presenter=presenter))  # type: ignore[arg-type]

    assert await _answer(world) == "Something else." and presenter.seen[-1].answer_holds is None


async def test_the_verify_gate_and_a_parent_run_are_given_the_whole_answer() -> None:
    world, _ = _world()
    gates = RunGates(verify=VerifyGate.model_validate({"checks": [{"kind": "citations"}], "onFail": "flag"}))
    world.admit(text=ASK, spec=_spec(15).model_copy(update={"gates": gates}))
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."))
    verified: list[str] = []
    completed: list[str | None] = []
    verify, as_child = RunVerifier.verify, _ClaimedRun._as_child

    async def saw_verify(self: RunVerifier, answer: str, **kwargs: Any) -> Any:  # noqa: ANN401
        verified.append(answer)
        return await verify(self, answer, **kwargs)

    async def saw_child(self: _ClaimedRun, transition: Any, answer: str | None = None, *rest: Any) -> Any:  # noqa: ANN401
        completed.append(answer)
        return await as_child(self, transition, answer, *rest)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunVerifier, "verify", saw_verify)
        patch.setattr(_ClaimedRun, "_as_child", saw_child)
        _ = await world.run(world.kernel(port, wrap=_rules()))

    assert verified == completed == [f"{PASTED}\n\nNo."]


# ---- the time held, its bounds, and which cap says how roomy the account is


def test_the_time_kept_for_saving_is_a_share_of_the_run_and_never_more_than_an_answers() -> None:
    def kept(seconds: int, started: str | None = "2026-01-01T00:00:00Z") -> float:
        spec = _spec(15, calendarDeadline=f"2026-01-01T{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:00Z")
        budget = RunBudget.of_claim(SimpleNamespace(spec=spec, deadline_at_ms=None, depth=0))  # type: ignore[arg-type]
        return budget.saving_time_s(started)

    assert kept(600) == 60 and kept(7200) == ANSWER_RESERVE_S
    assert kept(600, None) == ANSWER_RESERVE_S, "a run whose start is unknown keeps a whole reserve"


async def test_no_step_is_taken_when_only_the_answers_time_is_left() -> None:
    world, _ = _world()
    deadline = (world.clock.now() + timedelta(seconds=900)).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.admit(text=ASK, spec=_spec(15, calendarDeadline=deadline))
    world.journal._lease_ms = 10**8  # type: ignore[attr-defined]
    _, port = scripted(reply("", BAD), reply(PASTED), reply("never"))
    # 280 s left: more than one answer's reserve (231 s), less than it and the share kept for saving (90 s).
    late = _Between(port, 2, lambda: world.clock.advance(620))
    _ = await world.run(world.kernel(late, wrap=_rules()))

    assert len(port.calls) == 2


async def test_a_run_nothing_cut_says_nothing_about_a_file_saved_in_its_last_round() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(_look(1), reply("", SAVE), reply(ANSWER))
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), presenter=presenter))  # type: ignore[arg-type]
    cut = presenter.seen[-1].truncated_by

    world, saved = _world()
    world.admit(text=ASK, max_turns=3)
    _, port = scripted(_look(1), reply("", SAVE), reply(ANSWER))
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), presenter=presenter))  # type: ignore[arg-type]

    assert cut == "turns" and saved == ["report.md"]
    assert presenter.seen[-1].truncated_by is None and presenter.seen[-1].saved_while_ending == ()


# ---- a run that a tool ends (``final_answer``) goes through the same closing decisions as one that ends in text


def _with_final_answer(world: World, category: str) -> None:
    """A read's answer commits with the completion, a write's after its own commit: both are ways a run ends."""

    async def final_answer(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        return ToolExecution(status="ok", content={"ok": True}, answer=str(args["answer"]))

    world.tools.add("final_answer", final_answer, tags=[("category", category)], schema=_schema("final_answer"))
    world.tools.ends_run = lambda name: name == "final_answer"  # type: ignore[attr-defined]


def _answering(text: str, n: int = 1) -> tuple[str, dict[str, str], str]:
    return ("final_answer", {"answer": text}, f"final-{n}")


def _call(spec: tuple[Any, ...]) -> ToolCallSpec:
    name, args, call_id = spec
    return ToolCallSpec(id=call_id, name=name, args=args)


def _ends_with(text: str, n: int = 1) -> Reply:
    return Reply(tool_calls=[_call(_answering(text, n))])


async def _final_text(world: World) -> str:
    completed = [e for e in world.events("message.completed") if e.data.get("isFinal")]
    assert len(completed) == 1
    return (await world.content.get(ContentRef.model_validate(completed[0].data["textRef"]))).decode("utf-8")


TOOL_KINDS = ["read", "execute"]
REFUSAL = "I could not save it."


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_closing_final_answer_that_saved_nothing_adds_to_the_earlier_answer(category: str) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _ends_with(REFUSAL))
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), presenter=presenter))  # type: ignore[arg-type]

    assert await _final_text(world) == f"{PASTED}\n\n{REFUSAL}"
    assert presenter.seen[-1].answer_holds == PASTED


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_closing_final_answer_after_a_save_stands_alone(category: str) -> None:
    world, saved = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(
        reply("", BAD),
        reply(PASTED),
        Reply(tool_calls=[_call(("run_code", {"name": "report.md"}, "save-2")), _call(_answering(ANSWER))]),
    )
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert saved == ["report.md"] and await _final_text(world) == ANSWER


@pytest.mark.parametrize("category", TOOL_KINDS)
@pytest.mark.parametrize("in_one_response", [False, True])
async def test_a_final_answer_after_a_failed_save_gets_the_closing_step_first(
    category: str, in_one_response: bool
) -> None:
    world, saved = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    ending = [_ends_with(PASTED)]
    if in_one_response:
        ending = [Reply(tool_calls=[_call(("run_code", {"name": "report.md", "fail": True}, "bad-1")),
                                    _call(_answering(PASTED))])]
    else:
        ending = [reply("", BAD), *ending]
    _, port = scripted(*ending, reply("", SAVE), reply(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert saved == ["report.md"] and await _final_text(world) == ANSWER
    note = str(port.calls[-2].messages[-1])
    assert failed_save_note()[:60] in note


@pytest.mark.parametrize("category", TOOL_KINDS)
@pytest.mark.parametrize("closing_reply", ["No.", ""])
async def test_the_answer_a_tool_gave_survives_a_closing_step_that_saves_nothing(
    category: str, closing_reply: str
) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), _ends_with(PASTED), reply(closing_reply))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert len(port.calls) == 3
    assert await _final_text(world) == (f"{PASTED}\n\n{closing_reply}" if closing_reply else PASTED)


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_final_answer_with_no_failed_save_ends_the_run_at_once(category: str) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", SAVE), _ends_with(ANSWER))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert len(port.calls) == 2 and await _final_text(world) == ANSWER


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_cut_run_a_final_answer_ends_is_still_cut(category: str) -> None:
    world, saved = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=2)
    _, port = scripted(
        _look(1),
        _look(2),
        Reply(tool_calls=[_call(("run_code", {"name": "report.md"}, "save-1")), _call(_answering(ANSWER))]),
    )
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), presenter=presenter))  # type: ignore[arg-type]

    ending = presenter.seen[-1]
    assert saved == ["report.md"]
    assert (ending.truncated_by, ending.saved_while_ending) == ("turns", ("report.md",))


async def test_a_save_the_store_took_only_part_of_keeps_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("", SAVE), reply("No."))
    rules = _rules()
    partial = replace(
        rules,
        attempt=lambda name, args, status, content: SaveAttempt(False, ("part.md",) if status == "ok" else ()),
    )
    _ = await world.run(world.kernel(port, wrap=partial))

    assert await _final_text(world) == f"{PASTED}\n\nNo."


# ---- every ending of a failed save's closing shares one decision (``_ending_answer``)


def _fails_again(n: int) -> Reply:
    return Reply(tool_calls=[ToolCallSpec(id=f"bad-{n}", name="run_code", args={"name": "report.md", "fail": True})])


@pytest.mark.parametrize("category", TOOL_KINDS)
@pytest.mark.parametrize("by_tool", [False, True], ids=["text", "final_answer"])
async def test_the_answer_only_turn_after_both_steps_keeps_the_earlier_answer(category: str, by_tool: bool) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    last = _ends_with(REFUSAL) if by_tool else reply(REFUSAL)
    _, port = scripted(reply("", BAD), reply(PASTED), _fails_again(2), _fails_again(3), last)
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert len(port.calls) == 5 and port.calls[-1].tool_choice == "none"
    assert await _final_text(world) == f"{PASTED}\n\n{REFUSAL}"


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_tool_that_ends_the_turn_after_a_reply_sent_back_keeps_the_earlier_answer(category: str) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."), _ends_with(REFUSAL))
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack("No.")))  # type: ignore[arg-type]

    assert await _final_text(world) == f"{PASTED}\n\n{REFUSAL}"


@pytest.mark.parametrize("back", ["cut off", "sent back"])
async def test_a_turn_limit_after_the_closing_step_keeps_the_earlier_answer(back: str) -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=2)
    last = _cut("Saving failed again.") if back == "cut off" else reply("No.")
    _, port = scripted(reply("", BAD), reply(PASTED), last, reply("never"))
    presenter = _Ending()
    _ = await world.run(
        world.kernel(port, wrap=_rules(), review=_SendsBack("No."), presenter=presenter)  # type: ignore[arg-type]
    )

    assert len(port.calls) == 3
    assert (await _final_text(world)).startswith(f"{PASTED}\n\n")
    assert presenter.seen[-1].truncated_by == "turns"


async def test_work_that_saved_after_the_closing_step_answers_for_itself_at_a_limit() -> None:
    world, saved = _world()
    world.admit(text=ASK, max_turns=4)
    # The answer-only turn writes nothing: the fallback answers, and the earlier text was saved by then.
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."), reply("", SAVE), reply(""))
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack("No.")))  # type: ignore[arg-type]

    assert saved == ["report.md"] and PASTED not in await _final_text(world)


async def test_a_provider_failure_on_a_closing_reply_being_continued_keeps_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _cut("Saving failed again, so please co"), reply("never"))
    done = await world.run(world.kernel(_Between(port, 4, _fail), wrap=_rules(), review=_SendsBack()))  # type: ignore[arg-type]

    assert done.status == "completed" and await _final_text(world) == PASTED


async def test_a_failure_after_a_closing_reply_was_continued_twice_keeps_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _cut("Saving failed "), _cut("again, so please co"), reply("never"))
    done = await world.run(world.kernel(_Between(port, 5, _fail), wrap=_rules(), review=_SendsBack()))  # type: ignore[arg-type]

    assert done.status == "completed" and await _final_text(world) == PASTED
    assert _final(world) == {"outcome": "answered"}


async def test_money_running_out_after_a_closing_reply_was_continued_twice_keeps_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _cut("Saving failed "), _cut("again, so please co"), reply("never"))
    model = Ledgered(port, FakeWrapUp(can_hold=False), allow=4)
    done = await world.run(world.kernel(model, wrap=_rules(), review=_SendsBack()))  # type: ignore[arg-type]

    assert done.status == "completed" and await _final_text(world) == PASTED
    assert _final(world) == {"outcome": "answered", "truncatedBy": "budget"}


@pytest.mark.parametrize("hit", [None, 3, 4, 5])
async def test_a_later_answer_that_repeats_the_earlier_one_shows_it_once_after_a_resume_too(hit: int | None) -> None:
    """Crash after the closing reply that is sent back (3), the work after it (4) and the final answer (5)."""
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    final = f"{PASTED}\n\nThe flight cap is 900 USD."
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."), reply("", CALC), reply(final))
    presenter = _Ending()

    def kernel() -> Any:  # noqa: ANN401
        return world.kernel(port, wrap=_rules(), review=_SendsBack("No."), presenter=presenter)  # type: ignore[arg-type]

    if hit is not None:
        with armed({"worker.model.after_response_commit": Arm(Raise(Crash), Nth(hit))}):
            await world.crash(kernel())
    _ = await world.run(kernel())

    assert await _answer(world) == final and presenter.seen[-1].answer_holds == PASTED


async def test_an_earlier_answer_that_is_only_part_of_a_later_line_stays_where_it_was() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(
        reply("", BAD), reply("The cap is 250"), reply("No."), reply("", CALC), reply("The cap is 2500 USD after all.")
    )
    presenter = _Ending()
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack("No."), presenter=presenter))  # type: ignore[arg-type]

    assert presenter.seen[-1].answer_holds is None


CORRECTED = "The corrected write-up: the hotel cap is 250 USD a night and the flight cap is 900 USD"


async def test_a_reply_to_later_work_that_a_turn_limit_cuts_off_replaces_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=5)
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."), _look(1), _cut(CORRECTED), reply("never"))
    presenter = _Ending()
    review = _SendsBack("No.")
    _ = await world.run(world.kernel(port, wrap=_rules(), review=review, presenter=presenter))  # type: ignore[arg-type]

    text = await _final_text(world)
    assert len(port.calls) == 5 and CORRECTED in text and PASTED not in text
    assert presenter.seen[-1].truncated_by == "turns" and presenter.seen[-1].answer_holds is None


async def test_words_beside_a_call_after_the_closing_do_not_replace_the_earlier_answer() -> None:
    world, _ = _world()
    world.admit(text=ASK, max_turns=4)
    narrated = _look(1).model_copy(update={"text": "Let me look that up again before I write anything more about it."})
    _, port = scripted(reply("", BAD), reply(PASTED), reply("No."), narrated, reply(""))
    _ = await world.run(world.kernel(port, wrap=_rules(), review=_SendsBack("No.")))  # type: ignore[arg-type]

    assert PASTED in await _final_text(world)


@pytest.mark.parametrize("category", TOOL_KINDS)
async def test_a_closing_tool_that_answers_with_nothing_adds_nothing(category: str) -> None:
    world, _ = _world()
    _with_final_answer(world, category)
    world.admit(text=ASK, max_turns=15)
    _, port = scripted(reply("", BAD), reply(PASTED), _ends_with(""))
    _ = await world.run(world.kernel(port, wrap=_rules()))

    assert await _final_text(world) == PASTED
