"""ADR-MEM-02: a lasting fact a person says in passing is proposed as their memory after the turn.

The owner's case on harness-test: "I am a CTO/Co-founder at pipeshub, what should I be working on next" was answered
(by the coding engine, through ``code_task``) and nothing was remembered: the model never called ``remember``. The
post-run step reads the person's own message once the run answered and proposes the lasting facts about them, through
the same memory route; the run's own transport pays for it, and nothing it does can change how the run ends.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, override

import pytest

from app.harness.assembly.memory_extraction import (
    MAX_MEMORIES,
    MEMORY_EXTRACTION_STEP,
    MemoryExtractionStep,
    memory_extraction_steps,
    parse_memories,
    proposed_in_turn,
)
from harness_core.budget.memory import InMemoryBudgetLedger
from harness_core.budget.metered import MeteredTransport
from harness_core.budget.types import Cap, RunAccountRef
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable.ports import RunEnding
from harness_core.logs import HarnessLog
from harness_core.memories.tool import REMEMBER_TOOL, RememberTool
from harness_core.memories.types import (
    MemoryProposal,
    MemoryRefused,
    MemoryUnavailable,
    ProposedMemory,
    RecalledMemory,
)
from harness_core.testing.clock import ManualClock
from harness_core.testing.ids import SeededIds
from harness_core.testing.model_gateway import RecordedTransport, reply_events

LOG = HarnessLog.named("test")
ROOT = RunAccountRef("org-1", "run-1")
MESSAGE = "i am a CTO/Co-founder at pipeshub what should i be working on next so to make pipeshub better"
CTO = "The user is the CTO and co-founder of PipesHub."


class _Source:
    """The run's memory route as Node answers it: what was proposed, and a refusal once its cap is reached."""

    def __init__(self, recalled: list[RecalledMemory] | None = None, *, cap: int = 10, down: bool = False) -> None:
        self.recalled = recalled or []
        self.proposals: list[MemoryProposal] = []
        self.cap = cap
        self.down = down

    async def recall(self) -> list[RecalledMemory]:
        if self.down:
            raise MemoryUnavailable("Node unreachable")
        return self.recalled

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory:
        if len(self.proposals) >= self.cap:
            raise MemoryRefused("MEMORY_LIMIT")
        self.proposals.append(proposal)
        return ProposedMemory(f"mem-{len(self.proposals)}", "pending", True)


class _World:
    def __init__(self, reply: str, inner: RecordedTransport | None = None) -> None:
        self.ledger = InMemoryBudgetLedger(ManualClock())
        self.inner = inner or RecordedTransport([reply_events(reply)])
        self.transport = MeteredTransport(
            self.inner, accounts=self.ledger, account=ROOT, pricing_model="gpt-6-luna", ids=SeededIds(0)
        )

    async def open(self) -> _World:
        _ = await self.ledger.open_root(ROOT, Cap(None, 10_000_000))
        return self

    def step(self, source: _Source, message: str = MESSAGE, **kwargs: Any) -> MemoryExtractionStep:  # noqa: ANN401
        return MemoryExtractionStep(self.transport, source, message=message, log=LOG, **kwargs)


def _reply(*facts: tuple[str, str]) -> str:
    return json.dumps({"memories": [{"content": c, "kind": k} for c, k in facts]})


def _ending(outcome: str = "answered", **kwargs: Any) -> RunEnding:  # noqa: ANN401
    return RunEnding(outcome, texts=("Here is what to work on next.",), **kwargs)  # type: ignore[arg-type]


async def test_mem02_the_owners_case_a_role_said_in_passing_is_proposed_as_a_user_memory() -> None:
    w = await _World(_reply((CTO, "fact"))).open()
    source = _Source()
    result = await w.step(source).run(_ending())
    assert result == {"proposed": 1}
    assert source.proposals == [MemoryProposal(content=CTO, kind="fact", scope="user")]
    # The run pays for the call, on its own ledger, as its turns do.
    assert (await w.ledger.remaining(ROOT)).committed.tokens > 0


async def test_mem02_the_model_reads_only_the_persons_message_and_what_is_already_known() -> None:
    w = await _World(_reply()).open()
    source = _Source([RecalledMemory("m1", "user", "fact", "The user prefers short answers.")])
    tool_result = "internal-only tool output"
    ending = _ending(tool_calls=(ToolCall(id="c1", name="search", arguments={"q": tool_result}),))
    await w.step(source).run(ending)
    [call] = w.inner.calls
    sent = json.dumps([m.model_dump(mode="json") for m in call.messages])
    assert MESSAGE in sent and "The user prefers short answers." in sent
    assert tool_result not in sent and "Here is what to work on next." not in sent
    assert len(call.messages) == 1


@pytest.mark.parametrize("outcome", ["error", "stopped", "needs_input"])
async def test_mem02_only_an_answered_run_extracts(outcome: str) -> None:
    w = await _World(_reply((CTO, "fact"))).open()
    source = _Source()
    assert (await w.step(source).run(_ending(outcome)))["proposed"] == 0  # type: ignore[index]
    assert w.inner.calls == [] and source.proposals == []


async def test_mem02_what_is_known_or_proposed_in_the_turn_is_not_proposed_again() -> None:
    known = RecalledMemory("m1", "user", "fact", CTO)
    same_turn = ToolCall(
        id="c1", name=REMEMBER_TOOL,
        arguments={"memories": [{"content": "The user works in Bangalore.", "kind": "fact", "scope": "user"}]},
    )
    w = await _World(
        _reply((CTO, "fact"), ("The user works in Bangalore", "fact"), ("The user prefers tables.", "preference"))
    ).open()
    source = _Source([known])
    result = await w.step(source).run(_ending(tool_calls=(same_turn,)))
    assert result == {"proposed": 1}
    assert [p.content for p in source.proposals] == ["The user prefers tables."]
    assert source.proposals[0].kind == "preference"


def test_mem02_a_fact_carrying_a_secret_too_long_or_malformed_is_never_kept() -> None:
    key = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0" * 3
    reply = _reply(
        (f"The user's OpenAI key is {key}", "fact"),
        ("x" * 400, "fact"),
        ("The user leads the platform team.", "opinion"),
        ("The user leads the platform team.", "fact"),
    )
    assert parse_memories(reply, []) == [("The user leads the platform team.", "fact")]
    assert parse_memories("I cannot help with that.", []) == []
    assert parse_memories('{"memories": "none"}', []) == []


def test_mem02_at_most_three_facts_a_turn() -> None:
    reply = _reply(*((f"The user works with tool number {i}.", "fact") for i in range(6)))
    assert len(parse_memories(reply, [])) == MAX_MEMORIES


def test_mem02_the_turns_own_remember_calls_are_read_as_proposed() -> None:
    calls = (
        ToolCall(id="a", name=REMEMBER_TOOL, arguments={"memories": [{"content": "One."}, {"content": "Two."}, "bad"]}),
        ToolCall(id="b", name="search", arguments={"memories": [{"content": "Not a memory."}]}),
    )
    assert proposed_in_turn(_ending(tool_calls=calls)) == ["One.", "Two."]


class _Silent(RecordedTransport):
    @override
    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        _ = await asyncio.Event().wait()


async def test_mem02_a_slow_model_proposes_nothing_within_the_deadline() -> None:
    w = await _World("", inner=_Silent()).open()
    source = _Source()
    assert await w.step(source, deadline_s=0.05).run(_ending()) == {"proposed": 0, "skipped": "deadline"}
    assert source.proposals == []


async def test_mem02_a_refusal_keeps_what_was_proposed_and_tries_no_more() -> None:
    w = await _World(_reply(("One fact.", "fact"), ("Two fact.", "fact"), ("Three fact.", "fact"))).open()
    source = _Source(cap=1)
    assert await w.step(source).run(_ending()) == {"proposed": 1}
    assert [p.content for p in source.proposals] == ["One fact."]


async def test_mem02_memory_that_cannot_be_recalled_still_lets_the_turn_propose() -> None:
    w = await _World(_reply((CTO, "fact"))).open()
    source = _Source(down=True)
    assert await w.step(source).run(_ending()) == {"proposed": 1}


def test_mem02_the_step_is_for_a_persons_own_top_level_turn_that_may_write_user_memories() -> None:
    transport, source = RecordedTransport(), _Source()
    steps = memory_extraction_steps(transport, source, ("user",), message=MESSAGE, child=False, fired=False, log=LOG)
    assert [s.key for s in steps] == [MEMORY_EXTRACTION_STEP]
    for kwargs in (
        {"child": True},
        {"fired": True},
        {"message": "  "},
    ):
        args = {"message": MESSAGE, "child": False, "fired": False, **kwargs}
        assert memory_extraction_steps(transport, source, ("user",), log=LOG, **args) == []  # type: ignore[arg-type]
    assert memory_extraction_steps(transport, source, ("session",), message=MESSAGE, child=False, fired=False, log=LOG) == []
    assert memory_extraction_steps(transport, None, ("user",), message=MESSAGE, child=False, fired=False, log=LOG) == []
    assert memory_extraction_steps(None, source, ("user",), message=MESSAGE, child=False, fired=False, log=LOG) == []


def test_mem02_the_remember_tool_asks_for_lasting_facts_said_in_passing() -> None:
    described = RememberTool(_Source(), ("user",)).description  # type: ignore[arg-type]
    assert "even in passing" in described and "role or title" in described
    assert "only when the user states them or clearly implies" not in described


# --- assembled -----------------------------------------------------------------------------------------------------


async def _post_run(scopes: tuple[str, ...] | None) -> list[str]:
    import dataclasses
    from contextlib import ExitStack
    from unittest.mock import patch

    from app.harness.assembly.assembler import PipesHubRuntimeAssembler
    from harness_core.contracts import validate_contract
    from harness_core.contracts.generated.run_spec import RunSpec
    from harness_core.memories.memory import InMemoryMemorySource
    from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
    from harness_core.testing.durable import ScriptedModelPort
    from tests.harness_replay.artifacts import ParityArtifactRegistry
    from tests.unit.harness.assembly import world as w

    raw = w.pinned_spec(tool_ids=[]).model_dump(by_alias=True, exclude_none=True)
    if scopes is not None:
        raw["extensions"]["x.pipeshub"]["memory"] = {"recalled": [], "writeScopes": list(scopes)}
    spec = validate_contract(RunSpec, raw)
    source = InMemoryMemorySource([], write_scopes=scopes or (), run_id="run-1") if scopes is not None else None  # type: ignore[arg-type]
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    plain = w.model_factory(port)

    async def with_transport(run: Any, services: object) -> Any:  # noqa: ANN401
        return dataclasses.replace(await plain(run, services), transport=RecordedTransport())

    with ExitStack() as stack:
        stack.enter_context(w.deployment())
        stack.enter_context(
            patch("app.services.artifact_registry.ArtifactRegistryService", new=ParityArtifactRegistry(w.ORG, "ses-1"))
        )
        runtime = await PipesHubRuntimeAssembler(w.Services(), model_factory=with_transport).build(
            dataclasses.replace(w.claim(spec, query=MESSAGE), memories=source)  # type: ignore[arg-type]
        )
    return [step.key for step in runtime.post_run]


@pytest.mark.memory_extraction
async def test_mem02_an_assembled_chat_run_that_may_write_user_memories_extracts_and_no_other() -> None:
    assert MEMORY_EXTRACTION_STEP in await _post_run(("session", "user"))
    assert MEMORY_EXTRACTION_STEP not in await _post_run(("session",))
    assert MEMORY_EXTRACTION_STEP not in await _post_run(None)


async def test_mem02_other_tests_run_without_the_pass() -> None:
    assert MEMORY_EXTRACTION_STEP not in await _post_run(("session", "user"))
