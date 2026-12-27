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
    FACTS_PER_TURN,
    MEMORY_EXTRACTION_STEP,
    Fact,
    MemoryExtractionStep,
    memory_extraction_steps,
    parse_memories,
    proposed_in_turn,
)
from harness_core.budget.memory import InMemoryBudgetLedger
from harness_core.budget.metered import MeteredTransport
from harness_core.budget.types import Cap, RunAccountRef
from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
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

    def __init__(
        self,
        recalled: list[RecalledMemory] | None = None,
        *,
        cap: int = 10,
        down: bool = False,
        turn: list[RecalledMemory] | None = None,
        stall: bool = False,
    ) -> None:
        self.recalled = recalled or []
        self.turn = turn or []
        self.proposals: list[MemoryProposal] = []
        self.cap = cap
        self.down = down
        self.stall = stall

    async def recall(self) -> list[RecalledMemory]:
        if self.stall:
            _ = await asyncio.Event().wait()
        if self.down:
            raise MemoryUnavailable("Node unreachable")
        return self.recalled

    async def known(self) -> list[RecalledMemory]:
        return await self.recall()

    async def turn_proposals(self) -> list[RecalledMemory]:
        if self.down:
            raise MemoryUnavailable("Node unreachable")
        return self.turn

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
        ("x" * (RELEASE_DEFAULTS.memory.max_chars + 1), "fact"),
        ("The user leads the platform team.", "opinion"),
        ("The user leads the platform team.", "fact"),
    )
    assert parse_memories(reply, []) == [Fact("The user leads the platform team.", "fact")]
    assert parse_memories("I cannot help with that.", []) == []
    assert parse_memories('{"memories": "none"}', []) == []


def test_mem02_at_most_three_facts_a_turn() -> None:
    reply = _reply(*((f"The user works with tool number {i}.", "fact") for i in range(6)))
    assert len(parse_memories(reply, [])) == FACTS_PER_TURN


def test_mem02_the_turns_own_remember_calls_are_read_as_proposed() -> None:
    calls = (
        ToolCall(id="a", name=REMEMBER_TOOL, arguments={"memories": [{"content": "One."}, {"content": "Two."}, "bad"]}),
        ToolCall(id="b", name="search", arguments={"memories": [{"content": "Not a memory."}]}),
    )
    assert proposed_in_turn(_ending(tool_calls=calls)) == ["One.", "Two."]
    # A hand-off's own remember list is the turn's too (DEEPROUTE2).
    handoff = ToolCall(id="c", name="code_task", arguments={"goal": "g", "remember": [{"content": "Three."}, "Four."]})
    assert proposed_in_turn(_ending(tool_calls=(handoff,))) == ["Three."]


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


async def test_mem02_memory_that_cannot_be_recalled_proposes_nothing_it_could_repeat_what_is_known() -> None:
    # Node answers its records-check outage as an error (G-04): not knowing what the person has is not "nothing".
    w = await _World(_reply((CTO, "fact"))).open()
    source = _Source(down=True)
    assert await w.step(source).run(_ending()) == {"proposed": 0, "skipped": "memory_unavailable"}
    assert w.inner.calls == [] and source.proposals == []


class _ServingDown(_Source):
    """Node's serving read fails (its withdrawal scan, memory v2 F) while what the person has still reads."""

    async def recall(self) -> list[RecalledMemory]:
        raise MemoryUnavailable("withdrawal scan failed")

    async def known(self) -> list[RecalledMemory]:
        return self.recalled


async def test_memf_the_pass_reads_what_the_person_has_not_what_may_be_served() -> None:
    w = await _World(_reply((CTO, "fact"))).open()
    source = _ServingDown()
    assert await w.step(source).run(_ending()) == {"proposed": 1}
    assert [p.content for p in source.proposals] == [CTO]


async def test_mem02_the_after_turn_pass_never_shows_a_memory_the_fetch_withholds_after_a_revocation() -> None:
    # Node's fetch checks each memory's sources again (G-04); the pass reads it fresh and shows only what it served.
    w = await _World(_reply(), RecordedTransport([reply_events(_reply()), reply_events(_reply())])).open()
    kept = RecalledMemory("m1", "user", "fact", "The user prefers short answers.")
    revoked = RecalledMemory("m2", "user", "fact", "The user owns the Atlas roadmap.")
    source = _Source([kept, revoked])
    await w.step(source).run(_ending())
    source.recalled = [kept]
    await w.step(source).run(_ending())
    before, after = (json.dumps([m.model_dump(mode="json") for m in c.messages]) for c in w.inner.calls)
    assert revoked.content in before and kept.content in before
    assert revoked.content not in after and kept.content in after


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


# --- review round on #6776 ---------------------------------------------------------------------------------------------


async def test_mem02_a_fact_the_turn_already_proposed_anywhere_is_not_proposed_again() -> None:
    """Cursor, blocking: the engine child of a hand-off proposed the fact first; Node lists the turn's proposals."""
    by_engine = RecalledMemory("mem-c1", "user", "fact", CTO)
    w = await _World(_reply((CTO, "fact"), ("The user prefers tables.", "preference"))).open()
    source = _Source(turn=[by_engine])
    assert await w.step(source).run(_ending()) == {"proposed": 1}
    assert [p.content for p in source.proposals] == ["The user prefers tables."]
    [call] = w.inner.calls
    assert CTO in json.dumps([m.model_dump(mode="json") for m in call.messages])


def test_mem02_a_malformed_kind_skips_only_that_item() -> None:
    reply = json.dumps({"memories": [
        {"content": "Bad kind list.", "kind": []}, {"content": "Bad kind map.", "kind": {}}, {"content": "Kept.", "kind": "fact"},
    ]})
    assert parse_memories(reply, []) == [Fact("Kept.", "fact")]


def test_mem02_two_different_facts_are_never_taken_for_one() -> None:
    reply = _reply(("The user uses JavaScript.", "fact"), ("the user uses java", "fact"))
    assert parse_memories(reply, ["The user uses Java."]) == [Fact("The user uses JavaScript.", "fact")]
    # The symbols of a name are the name: C++, C# and Node.js are three facts; a repeat is still one.
    named = _reply(("The user uses C#.", "fact"), ("The user uses Node.js.", "fact"), ('"The user uses C++!"', "fact"))
    assert [f.content for f in parse_memories(named, ["The user uses C++."])] == [
        "The user uses C#.", "The user uses Node.js.",
    ]


async def test_mem02_a_correction_names_the_memory_it_replaces_and_only_one_the_run_was_given() -> None:
    old = RecalledMemory("mem-acme", "user", "fact", "The user works at Acme.")
    other = RecalledMemory("mem-agent", "agent", "fact", "The agent answers in English.")
    reply = json.dumps({"memories": [
        {"content": "The user works at Beta.", "kind": "fact", "replaces": "mem-acme"},
        {"content": "The user lives in Lisbon.", "kind": "fact", "replaces": "mem-agent"},
        {"content": "The user uses Rust.", "kind": "fact", "replaces": "mem-unknown"},
    ]})
    w = await _World(reply).open()
    source = _Source([old, other])
    await w.step(source, message="I moved to Beta last week, can you update my intro?").run(_ending())
    assert [(p.content, p.replaces) for p in source.proposals] == [
        ("The user works at Beta.", "mem-acme"),
        ("The user lives in Lisbon.", None),
        ("The user uses Rust.", None),
    ]
    [call] = w.inner.calls
    assert "[mem-acme] The user works at Acme." in json.dumps([m.model_dump(mode="json") for m in call.messages])


async def test_mem02_a_correction_may_replace_a_fact_this_turn_proposed() -> None:
    """CodeRabbit: the turn proposed 'works at Acme', the message corrects it; the proposal is retired, not kept."""
    earlier = RecalledMemory("mem-turn-1", "user", "fact", "The user works at Acme.")
    reply = json.dumps({"memories": [{"content": "The user works at Beta.", "kind": "fact", "replaces": "mem-turn-1"}]})
    w = await _World(reply).open()
    source = _Source(turn=[earlier])
    await w.step(source, message="Correction: I work at Beta, not Acme.").run(_ending())
    assert [(p.content, p.replaces) for p in source.proposals] == [("The user works at Beta.", "mem-turn-1")]
    [call] = w.inner.calls
    assert "[mem-turn-1] The user works at Acme." in json.dumps([m.model_dump(mode="json") for m in call.messages])


async def test_mem02_a_correction_to_words_already_known_still_retires_what_it_names() -> None:
    """CodeRabbit: both 'lives in London' and 'lives in Paris' were known, and the message corrects London to Paris.
    A correction is kept for what it retires; a plain repeat and a correction restating its own target are not."""
    london = RecalledMemory("mem-london", "user", "fact", "The user lives in London.")
    paris = RecalledMemory("mem-paris", "user", "fact", "The user lives in Paris.")
    reply = json.dumps({"memories": [
        {"content": "The user lives in Paris.", "kind": "fact", "replaces": "mem-london"},
        {"content": "The user lives in Paris.", "kind": "fact"},
        {"content": "The user lives in Paris.", "kind": "fact", "replaces": "mem-paris"},
    ]})
    w = await _World(reply).open()
    source = _Source([london, paris])
    await w.step(source, message="I don't live in London any more, it's Paris now.").run(_ending())
    assert [(p.content, p.replaces) for p in source.proposals] == [("The user lives in Paris.", "mem-london")]


async def test_mem02_a_correction_this_turn_already_proposed_is_proposed_once() -> None:
    london = RecalledMemory("mem-london", "user", "fact", "The user lives in London.")
    reply = json.dumps({"memories": [{"content": "The user lives in Paris.", "kind": "fact", "replaces": "mem-london"}]})
    w = await _World(reply).open()
    source = _Source([london], turn=[RecalledMemory("mem-turn-1", "user", "fact", "The user lives in Paris.")])
    await w.step(source, message="It's Paris now, not London.").run(_ending())
    assert source.proposals == []


async def test_mem02_one_deadline_bounds_the_whole_pass_a_stalled_node_included() -> None:
    w = await _World(_reply((CTO, "fact"))).open()
    source = _Source(stall=True)
    assert await w.step(source, deadline_s=0.05).run(_ending()) == {"proposed": 0, "skipped": "deadline"}
    assert w.inner.calls == [] and source.proposals == []


def test_mem02_code_task_asks_for_facts_said_in_passing_as_remember_does() -> None:
    from app.harness.assembly.code_task import REMEMBER_FIELD_HELP
    from app.harness.assembly.handoff_instructions import REMEMBER_IN_HANDOFF

    for text in (REMEMBER_FIELD_HELP, REMEMBER_IN_HANDOFF):
        assert "lasting fact" in text and "role" in text
    assert "Only when the person asked you to remember" not in REMEMBER_FIELD_HELP
