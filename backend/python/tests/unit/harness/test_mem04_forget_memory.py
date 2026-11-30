"""ADR-MEM-04: ``forget_memory`` asks its person every time, and forgets only on their approval of exactly that call.

The tool's contract and wording, the approval wrapper (always asked, no conversation grant, a call that cannot
succeed not asked about), and where the tool is offered (a run a person is in, never a child, an engine or a firing).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.harness.assembly.assembler import (
    FORGET_MEMORY_TOOL_ID,
    _RunMemory,
    forget_memory_tool,
)
from app.harness.memory_asks import MemoryAsks, memory_asks
from harness_core.contracts.generated.sink import SinkDescriptor
from harness_core.effects.policy import LayeredApprovalPolicy, parse_rules
from harness_core.effects.types import ToolContext, ToolEffect, allow_all, args_digest
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable.effects import classify_tool_effect
from harness_core.memories import (
    FORGET_MEMORY_TOOL,
    ForgetMemoryTool,
    InMemoryMemorySource,
)
from harness_core.memories.forget_tool import (
    FORGOTTEN,
    GONE,
    NOT_APPROVED,
    NOT_FORGOTTEN,
    NOT_HERE,
    NOT_ONE_OF_THEIRS,
    UNKNOWN,
)
from harness_core.memories.types import RecalledMemory
from harness_core.tools.durable_port import _CALL  # pyright: ignore[reportPrivateUsage]
from harness_core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator

ACME = RecalledMemory("mem_acme", "user", "fact", "Works at Acme.", {"complete": True, "sources": []})
HERE = RecalledMemory("mem_here", "session", "fact", "This chat tracks release 9.", {"complete": True, "sources": []})
AGENTS = RecalledMemory("mem_agent", "agent", "preference", "Answer in French.", {"complete": True, "sources": []})
EFFECT = ToolEffect(FORGET_MEMORY_TOOL_ID, "write", True, SinkDescriptor(egress="self", args_leave_boundary=False))
OTHER = ToolEffect("jira@inst/create_issue", "write", False, SinkDescriptor(egress="external", args_leave_boundary=True))
ORG_ALLOWS = LayeredApprovalPolicy((parse_rules({"writes": "allow"}),), ("org",))
ORG_ALLOWS_THE_TOOL = LayeredApprovalPolicy((parse_rules({"tools": {FORGET_MEMORY_TOOL_ID: "allow"}}),), ("org",))
ORG_DENIES = LayeredApprovalPolicy((parse_rules({"writes": "deny"}),), ("org",))


def _source(write_scopes: tuple[str, ...] = ("user", "session")) -> InMemoryMemorySource:
    return InMemoryMemorySource([ACME, HERE, AGENTS], write_scopes=cast("Any", write_scopes))


def _call(memory_id: str = ACME.memory_id, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=FORGET_MEMORY_TOOL, arguments={"memory_id": memory_id})


@pytest.fixture
def approved() -> Iterator[tuple[InMemoryMemorySource, ForgetMemoryTool]]:
    """A run whose person approved ``forget_memory(mem_acme)``: the kernel puts that approval on the call's context."""
    source = _source()
    approval = source.approve_forget(ACME.memory_id, "ix-forget-1")
    token = _CALL.set(
        ToolContext("run-1", "org-1", "inv_1", "att-1", "k", interaction_id="ix-forget-1", args_digest=approval.call_args_digest)
    )
    try:
        yield source, ForgetMemoryTool(source, tool_id=FORGET_MEMORY_TOOL_ID)
    finally:
        _CALL.reset(token)


# --- the tool -------------------------------------------------------------------------------------------------------


def test_mem04_one_memory_per_call_a_write_to_the_person_s_own_store_destructive_and_idempotent() -> None:
    tool = ForgetMemoryTool(_source(), tool_id=FORGET_MEMORY_TOOL_ID)
    schema = tool.to_schema().input_schema
    assert schema["required"] == ["memory_id"] and set(schema["properties"]) == {"memory_id"}
    effect = classify_tool_effect(tool.name, tool.tags)
    assert (effect.effect, effect.idempotent, effect.sink.egress) == ("write", True, "self")
    assert effect.mark == "destructive"
    assert "asked to confirm" in tool.description and "replaces" in tool.description


async def test_mem04_forgets_on_the_approval_the_call_ran_under(approved: tuple[InMemoryMemorySource, ForgetMemoryTool]) -> None:
    source, tool = approved
    done = await tool.execute(memory_id=ACME.memory_id)
    assert done.success and done.data == {"memoryId": ACME.memory_id, "result": FORGOTTEN}
    assert source.forgotten == [ACME.memory_id]
    assert ACME.memory_id not in [m.memory_id for m in await source.recall()]
    # A retry after a crash: already gone, nothing more to forget.
    again = await tool.execute(memory_id=ACME.memory_id)
    assert again.success and again.data == {"memoryId": ACME.memory_id, "result": GONE}


async def test_mem04_never_forgets_another_memory_than_the_one_approved(
    approved: tuple[InMemoryMemorySource, ForgetMemoryTool],
) -> None:
    source, tool = approved
    # The context's digest is the approved call's; this call's arguments name another memory.
    done = await tool.execute(memory_id=HERE.memory_id)
    assert not done.success and done.error == NOT_APPROVED
    assert source.forgotten == []


async def test_mem04_the_host_s_refusals_reach_the_model_in_words() -> None:
    source = _source()
    tool = ForgetMemoryTool(source, tool_id=FORGET_MEMORY_TOOL_ID)
    for memory_id, expected in ((AGENTS.memory_id, NOT_ONE_OF_THEIRS), (ACME.memory_id, NOT_ONE_OF_THEIRS)):
        approval = source.approve_forget(memory_id, f"ix-{memory_id}")
        token = _CALL.set(ToolContext("r", "o", "i", "a", "k", interaction_id=f"ix-{memory_id}", args_digest=approval.call_args_digest))
        try:
            if memory_id == ACME.memory_id:
                source.forget(ACME.memory_id)
                source.proposed.clear()
                # Gone before the forget: nothing to forget is not a refusal.
                done = await tool.execute(memory_id=memory_id)
                assert done.success and done.data["result"] == GONE  # type: ignore[index]
                continue
            done = await tool.execute(memory_id=memory_id)
            assert not done.success and done.error == expected
        finally:
            _CALL.reset(token)
    no_scope = ForgetMemoryTool(_source(("agent",)), tool_id=FORGET_MEMORY_TOOL_ID)
    token = _CALL.set(ToolContext("r", "o", "i", "a", "k", interaction_id="ix", args_digest=args_digest({"memory_id": "m"})))
    try:
        done = await no_scope.execute(memory_id=ACME.memory_id)
        assert not done.success and done.error == NOT_HERE
    finally:
        _CALL.reset(token)


async def test_mem04_a_call_run_unasked_says_why_it_cannot_succeed_not_that_nobody_approved() -> None:
    """The policy let it run unasked because it cannot succeed: the model hears the reason, not "not approved"."""
    source = _source()
    tool = ForgetMemoryTool(source, tool_id=FORGET_MEMORY_TOOL_ID)
    token = _CALL.set(ToolContext("r", "o", "i", "a", "k"))
    try:
        done = await tool.execute(memory_id=AGENTS.memory_id)
        assert not done.success and done.error == NOT_ONE_OF_THEIRS
        source.down = True
        down = await tool.execute(memory_id=ACME.memory_id)
        assert not down.success and down.error == NOT_FORGOTTEN
    finally:
        _CALL.reset(token)
    assert source.forgotten == []


async def test_mem04_a_lost_answer_is_reported_as_unknown_never_as_nothing_forgotten(
    approved: tuple[InMemoryMemorySource, ForgetMemoryTool],
) -> None:
    source, tool = approved
    source.down = True
    done = await tool.execute(memory_id=ACME.memory_id)
    assert not done.success and done.error == UNKNOWN and "safe" in UNKNOWN


async def test_mem04_an_invalid_id_or_a_call_outside_a_run_forgets_nothing() -> None:
    source = _source()
    tool = ForgetMemoryTool(source, tool_id=FORGET_MEMORY_TOOL_ID)
    for bad in ("", "   ", "x" * 257, 7):
        done = await tool.execute(memory_id=bad)
        assert not done.success and done.error_code == "invalid_call"
    outside = await tool.execute(memory_id=ACME.memory_id)
    assert not outside.success and outside.error == NOT_HERE
    assert source.forgotten == []


# --- always asked ---------------------------------------------------------------------------------------------------


async def _consulted(policy: MemoryAsks, call: ToolCall, effect: ToolEffect = EFFECT) -> MemoryAsks:
    await policy.consult(call, effect)
    return policy


@pytest.mark.parametrize("base", [allow_all, ORG_ALLOWS, ORG_ALLOWS_THE_TOOL], ids=["no-rules", "org-writes", "org-tool"])
async def test_mem04_every_valid_forget_is_asked_whatever_rule_allows_it(base: Any) -> None:  # noqa: ANN401
    call = _call()
    assert base(call, EFFECT) == "allow"
    policy = await _consulted(MemoryAsks(base, FORGET_MEMORY_TOOL_ID, _source()), call)
    assert policy(call, EFFECT) == "ask"
    assert policy.grant_answers(call, EFFECT) is False
    reason = policy.ask_reason(call, EFFECT)
    assert reason is not None and reason["conversationGrant"] is False and reason["toolId"] == FORGET_MEMORY_TOOL_ID


async def test_mem04_a_deny_stays_a_deny_and_other_tools_are_untouched() -> None:
    call = _call()
    assert (await _consulted(MemoryAsks(ORG_DENIES, FORGET_MEMORY_TOOL_ID, _source()), call))(call, EFFECT) == "deny"
    policy = MemoryAsks(allow_all, FORGET_MEMORY_TOOL_ID, _source())
    other = ToolCall(id="c2", name="create_issue", arguments={})
    assert policy(other, OTHER) == "allow"


@pytest.mark.parametrize(
    ("memory_id", "scopes"),
    [
        ("mem_nobody", ("user", "session")),
        (AGENTS.memory_id, ("user", "session")),
        (ACME.memory_id, ("agent",)),
        ("", ("user",)),
        ("m" * 257, ("user",)),
    ],
    ids=["unknown", "agent-scope", "no-own-scope", "empty", "too-long"],
)
async def test_mem04_a_forget_that_cannot_succeed_is_not_asked_about(memory_id: str, scopes: tuple[str, ...]) -> None:
    call = _call(memory_id)
    policy = await _consulted(MemoryAsks(allow_all, FORGET_MEMORY_TOOL_ID, _source(scopes)), call)
    assert policy(call, EFFECT) == "allow"
    # Another call of the same tool in the run is still asked: the check is per call.
    valid = _call(ACME.memory_id, "c9")
    assert (await _consulted(MemoryAsks(allow_all, FORGET_MEMORY_TOOL_ID, _source()), valid))(valid, EFFECT) == "ask"


async def test_mem04_when_the_check_cannot_be_made_the_call_is_still_asked() -> None:
    source = _source()
    source.down = True
    call = _call()
    assert (await _consulted(MemoryAsks(allow_all, FORGET_MEMORY_TOOL_ID, source), call))(call, EFFECT) == "ask"


def test_mem04_the_wrapper_is_only_there_when_the_run_is_offered_the_tool() -> None:
    assert memory_asks(allow_all, tool_id=FORGET_MEMORY_TOOL_ID, source=None) is allow_all
    assert isinstance(memory_asks(allow_all, tool_id=FORGET_MEMORY_TOOL_ID, source=_source()), MemoryAsks)


# --- where it is offered --------------------------------------------------------------------------------------------


def _run(sub_agent: object = None) -> Any:  # noqa: ANN401 - only the fields the offer reads
    return SimpleNamespace(sub_agent=sub_agent)


def _claim(run_kind: str = "interactive", trigger: object = None) -> Any:  # noqa: ANN401
    return SimpleNamespace(spec=SimpleNamespace(run_kind=run_kind), trigger_context=trigger)


def _memory(scopes: tuple[str, ...] = ("user",)) -> _RunMemory:
    return _RunMemory(_source(scopes), True, cast("Any", scopes))


@pytest.mark.parametrize(
    ("memory", "run", "claim", "offered"),
    [
        (_memory(), _run(), _claim(), True),
        (_memory(("session",)), _run(), _claim(), True),
        (None, _run(), _claim(), False),
        (_memory(("agent",)), _run(), _claim(), False),
        (_memory(()), _run(), _claim(), False),
        (_memory(), _run(), _claim(run_kind="child"), False),
        (_memory(), _run(sub_agent=object()), _claim(), False),
        (_memory(), _run(), _claim(trigger=object()), False),
    ],
    ids=["chat", "session-scope", "no-pin", "agent-scope-only", "no-scope", "child", "sub-agent", "fired"],
)
def test_mem04_offered_to_a_run_a_person_is_in_whose_pin_grants_their_own_scopes(
    memory: _RunMemory | None, run: Any, claim: Any, offered: bool,  # noqa: ANN401
) -> None:
    registry = ToolRegistry()
    sourced = forget_memory_tool(memory, registry, run, claim)
    assert (sourced is not None) is offered
    assert registry.has(FORGET_MEMORY_TOOL) is offered
    if sourced is not None:
        assert sourced.tool_id == FORGET_MEMORY_TOOL_ID == "pipeshub@memory/forget_memory"


# --- the assembled loop run -----------------------------------------------------------------------------------------


async def test_mem04_an_assembled_chat_run_offers_forget_and_asks_for_every_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from app.harness.assembly.assembler import PipesHubRuntimeAssembler
    from harness_core.effects.types import refresh_policy
    from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
    from harness_core.testing.durable import ScriptedModelPort
    from tests.unit.harness.assembly import world as w

    monkeypatch.setenv("AGENT_HARNESS_WORKER_ENABLED", "true")
    with w.deployment():
        raw = w.pinned_spec(tool_ids=[]).model_dump(by_alias=True, exclude_none=True)
        raw["extensions"]["x.pipeshub"]["memory"] = {"recalled": [ACME.memory_id], "writeScopes": ["user", "session"]}
        from harness_core.contracts import validate_contract
        from harness_core.contracts.generated.run_spec import RunSpec

        port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
        assembler = PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port))
        claim = dataclasses.replace(w.claim(validate_contract(RunSpec, raw)), memories=_source())
        runtime = await w.first_use(await assembler.build(claim))
        try:
            await refresh_policy(runtime.approval)
            effect = runtime.tools.describe(FORGET_MEMORY_TOOL)
            assert effect is not None and effect.tool_id == FORGET_MEMORY_TOOL_ID
            assert (effect.effect, effect.idempotent, effect.mark) == ("write", True, "destructive")
            await runtime.approval.consult(_call(), effect)
            assert runtime.approval(_call(), effect) == "ask"
            unknown = _call("mem_nobody", "c2")
            await runtime.approval.consult(unknown, effect)
            assert runtime.approval(unknown, effect) == "allow"
        finally:
            if runtime.close is not None:
                await runtime.close()
