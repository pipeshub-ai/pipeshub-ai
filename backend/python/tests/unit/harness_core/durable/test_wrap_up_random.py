"""Random runs under the wrap-up rules: crash points, review recoveries, budget refusals, queued input, approvals and
cancel, from fixed seeds. Every run ends inside ``maxTurns + 3`` model calls, with one final answer, no save lost or
run twice, and only saving calls run in a step for saving."""

from __future__ import annotations

import random
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from harness_core.failpoints import Arm, Nth, Raise
from harness_core.kernel.durable import ToolExecution
from harness_core.kernel.durable.ports import ModelFailed
from harness_core.kernel.durable.wrap import CLOSING_SLOT, SaveAttempt, WrapRules
from harness_core.testing import Reply, ToolCallSpec, armed
from tests.unit.harness_core.durable.support import RUN, Crash, World, scripted
from tests.unit.harness_core.durable.test_budgetend import FakeWrapUp

if TYPE_CHECKING:
    from collections.abc import Mapping

SEEDS = range(200)
CRASH_POINTS = (
    "worker.model.before_response_commit",
    "worker.model.after_response_commit",
    "worker.commit.after_ack",
    "worker.tool.before_outcome_commit",
)
ENDED = ("completed", "cancelled", "failed")


class _Model:
    """A fresh random reply each call; ``allow`` calls are paid for, then only what the reserve pays."""

    def __init__(self, rng: random.Random, world: World, odds: Mapping[str, float]) -> None:
        self.rng, self.world, self.odds, self.calls = rng, world, odds, 0
        self.wrap: FakeWrapUp | None = None

    async def sample(self, call: Any, on_delta: Any) -> Any:  # noqa: ANN401
        self.calls += 1
        rng, odds = self.rng, self.odds
        drew = self.wrap is not None and self.wrap.armed
        if drew:
            assert self.wrap is not None
            self.wrap.armed = self.wrap.is_held = False
        if self.calls > odds["allow"] and not drew:
            raise ModelFailed("budget_exhausted")
        if rng.random() < odds["error"]:
            raise ModelFailed("server_error")
        if rng.random() < odds["queue"]:
            self.world.journal.queue_input(RUN, f"queued {self.calls}")
        if rng.random() < odds["cancel"]:
            self.world.journal.request_cancel(RUN)

        def spec(tool: str, **args: Any) -> ToolCallSpec:  # noqa: ANN401
            return ToolCallSpec(id=f"c{self.calls}-{rng.randrange(10**6)}", name=tool, args=args)

        calls: list[ToolCallSpec] = []
        if rng.random() < odds["text"]:
            text = rng.choice(["ANSWER with enough words in it to stand on its own feet.", "ok", ""])
        else:
            for i in range(rng.choice([1, 1, 1, 2, 3])):
                kind = rng.choice(["lookup", "saves", "fails"])
                if kind == "lookup":
                    calls.append(spec("lookup", q=f"q{self.calls}.{i}"))
                else:
                    failing = {"fail": True} if kind == "fails" else {}
                    calls.append(spec("run_code", name=f"f{self.calls}.{i}", **failing))
            text = rng.choice(["", "let me see"])
        stop = {"stop_reason": "max_tokens"} if rng.random() < odds["cut"] else {}
        _, port = scripted(Reply(text=text, tool_calls=calls, **stop))
        return await port.sample(call, on_delta)

    def restore(self, raw: bytes, *, provider: str, transport: str) -> Any:  # noqa: ANN401
        return scripted(Reply(text="x"))[1].restore(raw, provider=provider, transport=transport)


class _Review:
    def __init__(self, rng: random.Random, odds: float) -> None:
        self.rng, self.odds = rng, odds

    async def review(self, message: Any, turn: int, run: Any) -> str | None:  # noqa: ANN401
        return "go on, please" if not message.text.strip() or self.rng.random() < self.odds else None


@pytest.mark.parametrize("seed", SEEDS)
async def test_random_runs_end_inside_the_bound(seed: int) -> None:
    rng = random.Random(seed)
    world = World()
    ran: list[tuple[str, str, bool]] = []
    looked: list[str] = []

    async def run_code(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        ran.append((args["name"], ctx.invocation_id, bool(args.get("fail"))))
        if args.get("fail"):
            return ToolExecution(status="error", content={"error": "boom"})
        return ToolExecution(status="ok", content={"wrote": args["name"]})

    async def lookup(args: Mapping[str, Any], ctx: Any) -> ToolExecution:  # noqa: ANN401
        looked.append(ctx.invocation_id)
        return ToolExecution(status="ok", content={"found": args["q"]})

    world.tools.add("run_code", run_code, tags=[("category", "execute")])
    world.tools.add("lookup", lookup, tags=[("category", "read")])
    max_turns = rng.choice([1, 2, 3, 4, 6, 15])
    odds = {
        "allow": rng.choice([10**6, 10**6, rng.randrange(0, max_turns + 3)]),
        "error": rng.choice([0, 0, 0.1]),
        "queue": rng.choice([0, 0, 0.2]),
        "cancel": rng.choice([0, 0, 0.05]),
        "text": rng.choice([0.05, 0.2, 0.4]),
        "cut": rng.choice([0, 0.15]),
    }
    review = _Review(rng, rng.choice([0, 0.5, 1]))
    can_hold = rng.random() < 0.8
    reserved = rng.random() < 0.7
    model = _Model(rng, world, odds)
    crashes = rng.choice([0, 1, 1, 2])
    asks = rng.random() < 0.25
    world.admit(text="save it as report.md", max_turns=max_turns)

    def kernel() -> Any:  # noqa: ANN401
        over: dict[str, Any] = {
            "wrap": WrapRules(
                saves=lambda name: name == "run_code",
                attempt=lambda name, args, status, content: SaveAttempt(status == "ok"),
                pricing_model="gpt-4o",
            ),
            "review": review,
        }
        if reserved:
            over["wrap_up"] = model.wrap = FakeWrapUp(can_hold=can_hold)  # each attempt holds its own
        if asks:
            over["approval"] = lambda c, e: "ask" if e.effect == "execute" and len(c.id) % 3 == 0 else "allow"
        return world.kernel(model, **over)

    def decide_open() -> None:
        for interaction in list(world.journal._runs[RUN].open_interactions):  # type: ignore[attr-defined]
            world.journal.resolve_interaction(RUN, interaction, rng.choice(["approved", "denied"]))

    status = ""
    tool_crash = False
    for attempt in range(1, 60):
        decide_open()
        if attempt <= crashes:
            point, hit = rng.choice(CRASH_POINTS), rng.randrange(1, 9)
            try:
                with armed({point: Arm(Raise(Crash), Nth(hit))}):
                    status = (await world.run(kernel())).status
            except Crash:
                tool_crash |= point.startswith("worker.tool") or point.endswith("after_ack")
                world.expire()
                status = str(world.journal.status(RUN))
                if status in ENDED:
                    break
                continue
        else:
            status = (await world.run(kernel())).status
        if status != "suspended":
            break

    context = f"seed={seed} maxTurns={max_turns} odds={odds} crashes={crashes} asks={asks} status={status} ran={ran}"
    responses = [e for e in world.events("model.response") if e.run_id == RUN]
    finals = [e for e in world.events("message.completed") if e.data.get("isFinal")]
    assert status in ENDED, context
    assert len(responses) <= max_turns + 3, context
    if status == "failed":
        assert odds["error"] > 0 or odds["allow"] < 10**6, context
    if status == "completed":
        assert len(finals) == 1 and (await world.blob(finals[0].data["textRef"])).strip(), context
    if not tool_crash:
        assert max(Counter(invocation for _, invocation, _ in ran).values(), default=0) <= 1, context
        outcomes = {e.data["invocationId"]: e.data["status"] for e in world.events("tool.outcome")}
        if status == "completed":
            assert all(outcomes.get(invocation) == "ok" for _, invocation, fail in ran if not fail), context
    closing = [e.data["slots"][CLOSING_SLOT] for e in world.events("loop.state_saved") if CLOSING_SLOT in e.data["slots"]]
    if closing:
        assert len({slot["turns"][0] for slot in closing}) == 1 and len(closing[-1]["turns"]) <= 2, context
        for turn in closing[-1]["turns"]:
            assert not [invocation for invocation in looked if invocation.startswith(f"t{turn}.")], context
