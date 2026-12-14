"""The durable run's past turns, as the agent-loop hooks read them (``RunScope.turns``).

``Agent.step`` appends each turn that called tools (or was continued) to ``RunScope.turns``, and hooks decide on
them: what the run already looked up, which calls failed. A durable run rebuilds them from its journal whenever it
opens a turn, so its hooks see the same turns, on a resumed attempt too, and the journal records nothing new.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.loop import PipesHubTurnShaper, run_turns
from harness_core.contracts.generated.common import ContentRef
from harness_core.driver import RunDriver
from harness_core.kernel.durable.director import SYNTHETIC_PROVIDER, SYNTHETIC_TRANSPORT
from harness_core.kernel.fold import Invocation, ResponseRecord, RunState, ToolCallRef
from harness_core.testing import (
    ManualClock,
    ModelScript,
    Reply,
    ScriptedModel,
    ToolCallSpec,
    Turn,
)
from harness_core.testing.durable import ScriptedModelPort

from . import world as w
from .test_parity import _durable_turn_one  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Iterator

    from harness_core.journal.memory import InMemoryJournal
    from harness_core.kernel.core.types import AgentTurn

JIRA_SEARCH = f"jira@{w.JIRA}/search_issues"
REF = ContentRef(ref="inline:", hash="sha256:" + "0" * 64, size=0)


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


def call(name: str, **args: Any) -> Reply:  # noqa: ANN401
    return Reply(tool_calls=[ToolCallSpec(name=name, args=args)])


async def drive(
    *replies: Reply, query: str = "which bugs are open?", tool_ids: tuple[str, ...] = (JIRA_SEARCH,)
) -> tuple[ScriptedModelPort, InMemoryJournal]:
    """One durable run of ``replies`` over ``tool_ids`` (the Jira search), through the driver, as the worker runs it."""
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="turns", turns=[Turn(reply=r) for r in replies])))
    clock = ManualClock()
    journal = w.pipeshub_journal(clock=clock, lease_ms=30_000)
    journal.admit(
        "run-1", org_id=w.ORG, session_id="ses-1", spec=w.pinned_spec(tool_ids=list(tool_ids)), input_text=query
    )
    driver = RunDriver(
        journal=journal,  # pyright: ignore[reportArgumentType] - the in-memory journal predates `above`
        assembler=w.ClaimAssembler(PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port))),
        clock=clock,
    )
    _ = await driver.run_claimed(await w.claim_next(journal))
    return port, journal


def response(turn: int, *names: str, synthetic: bool = False) -> ResponseRecord:
    return ResponseRecord(
        seq=turn, turn=turn, message_ref=REF,
        provider=SYNTHETIC_PROVIDER if synthetic else "openai", transport=SYNTHETIC_TRANSPORT if synthetic else "chat",
        tool_calls=[ToolCallRef(call_id=f"c{turn}.{i}", name=n, args_digest="sha256:x") for i, n in enumerate(names)],
    )


def ran(turn: int, *outcomes: tuple[str, str | None], state: str = "completed") -> dict[str, Invocation]:
    return {
        f"t{turn}.{i}": Invocation(
            invocation_id=f"t{turn}.{i}", turn=turn, index=i, call_id=f"c{turn}.{i}", name=name,
            args_digest="sha256:x", state=state, status=status,  # type: ignore[arg-type]
        )
        for i, (name, status) in enumerate(outcomes)
    }


async def test_a_tool_hook_sees_the_turns_before_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the driver: each call's hooks see the run's earlier turns, as ``Agent.step`` has them; before, every
    durable turn saw none."""
    seen: list[list[list[tuple[str, bool]]]] = []
    tool_scope = PipesHubTurnShaper.tool_scope

    def spying(self: PipesHubTurnShaper, call_: Any) -> Any:  # noqa: ANN401
        scope = tool_scope(self, call_)
        seen.append([[(r.name, r.is_error) for r in t.tool_results] for t in scope.turn.run.turns])
        return scope

    monkeypatch.setattr(PipesHubTurnShaper, "tool_scope", spying)
    port, _ = await drive(
        call("jira__search_issues", jql="status = open"),
        call("jira__search_issues", jql="status = closed"),
        Reply(text="Two are open."),
    )
    assert len(port.calls) == 3
    assert seen == [[], [[("jira__search_issues", False)]]]


def test_the_journal_gives_the_turns_agent_step_appends() -> None:
    """A model turn with its calls and outcomes; a continued no-tool turn, empty; never a strategy's synthetic turn,
    a batch still running, or a turn at or after the one being opened."""
    state = RunState(
        run_id="run-1",
        turn=5,
        responses=[
            response(1, "knowledgegraph__search", synthetic=True),
            response(2, "jira__search_issues", "jira__create_issue"),
            response(3),
            response(4, "jira__search_issues"),
            response(5, "jira__search_issues"),
        ],
        invocations={
            **ran(1, ("knowledgegraph__search", "ok")),
            **ran(2, ("jira__search_issues", "ok"), ("jira__create_issue", "error")),
            **ran(4, ("jira__search_issues", None), state="intent"),
            **ran(5, ("jira__search_issues", "ok")),
        },
    )
    [looked, continued] = run_turns(state, 5)
    assert [c.name for c in looked.tool_calls] == ["jira__search_issues", "jira__create_issue"]
    assert [(r.name, r.is_error) for r in looked.tool_results] == [
        ("jira__search_issues", False), ("jira__create_issue", True),
    ]
    assert not continued.tool_calls and not continued.tool_results
    assert len(run_turns(state, 6)) == 3, "turn 5's completed batch counts once turn 6 opens"
    assert run_turns(state, 1) == []


async def test_a_resumed_attempt_has_the_turns_of_the_attempt_before() -> None:
    """A worker that takes the run over at turn 2's dispatch (it never shaped a turn) has turn 1 from the journal."""
    agent = w.agent_doc()
    spec = w.pinned_spec(tool_ids=[JIRA_SEARCH])
    resumed, slots, _ = await _durable_turn_one(w.Services(agent=agent), spec, "quick", "which bugs are open?")
    fresh = resumed.shaper
    fresh._scope = fresh._turn = None  # type: ignore[union-attr] - a new attempt has not begun
    journaled = RunState(
        run_id="run-1", slots=slots, turn=2,
        responses=[response(1, "jira__search_issues"), response(2, "jira__search_issues")],
        invocations=ran(1, ("jira__search_issues", "ok")),
    )
    await fresh.enter(2, journaled)  # type: ignore[union-attr]
    [turn] = cast("list[AgentTurn]", fresh._scope.turns)  # type: ignore[union-attr]
    assert [(r.name, r.is_error) for r in turn.tool_results] == [("jira__search_issues", False)]
