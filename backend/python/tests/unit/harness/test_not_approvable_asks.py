"""8f: a durable run's approval card says when approving can't make the call run (``notApprovable``).

The host's own checks (an edition's egress hooks) still judge an approved call when it runs, and some refuse it
whatever the person answered. ``NotApprovableAsks`` reads them before the call is asked about: the card's reason names
why (one of the contract's NOT_APPROVABLE_REASONS, never a source or a person), offers no edit, no "allow for this
conversation" and no "Don't ask again", and a conversation grant given elsewhere answers nothing. It changes no
decision. The field reaches only a journal whose claim names ``approval_not_approvable``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.not_approvable import (
    NotApprovableAsks,
    egress_judge,
    not_approvable_asks,
)
from harness_core.contracts.generated.sink import SinkDescriptor
from harness_core.effects.edits import offering_edit
from harness_core.effects.flow import NOT_APPROVABLE_FIELD, reason_for_journal
from harness_core.effects.types import ToolEffect
from harness_core.journal.types import (
    APPROVAL_EDITS,
    APPROVAL_NOT_APPROVABLE,
    APPROVAL_REASONS,
    APPROVAL_RULE_LAYERS,
)
from harness_core.kernel.core.messages import ToolCall
from harness_core.logs import HarnessLog
from harness_core.testing.interactions import ManualWakeup
from tests.support.log_capture import logged_line
from tests.unit.harness_core.durable.support import RUN, World, reply, scripted

if TYPE_CHECKING:
    from pydantic import JsonValue

    from harness_core.effects.types import ApprovalDecision

WRITE = ToolEffect("jira@ts1/create_issue", "write", False, SinkDescriptor(egress="external", args_leave_boundary=True))
CALL = ToolCall(id="c1", name="jira__create_issue", arguments={"project_key": "PT", "summary": "Q3 plan"})
FLOW: dict[str, JsonValue] = {
    "rule": "flow_external_write",
    "layer": "flow",
    "toolId": WRITE.tool_id,
    "sensitivity": "unknown",
    "sources": [],
    "moreSources": 0,
    "conversationGrant": True,
    "ruleGrant": {"instanceId": "ts1", "toolName": "create_issue"},
}
LOG = HarnessLog.named("test.not_approvable")


class AsksWithFlow:
    """The flow rule's ask, with its grant offers, for every write."""

    def __call__(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
        return "ask" if effect.needs_intent_commit else "allow"

    def ask_reason(self, call: ToolCall, effect: ToolEffect) -> dict[str, JsonValue]:
        return {**FLOW, "toolId": effect.tool_id}

    def grant_answers(self, call: ToolCall, effect: ToolEffect) -> bool:
        return True

    def denial(self, call: ToolCall, effect: ToolEffect) -> tuple[str, str]:
        return ("own", "own denial")


def _judge(code: str | None) -> Any:  # noqa: ANN401
    async def judge(call: ToolCall) -> str | None:
        return code

    return judge


class TestTheReason:
    async def test_a_call_the_hosts_checks_refuse_names_why_and_offers_nothing_more(self) -> None:
        policy = NotApprovableAsks(AsksWithFlow(), _judge("shared_sources"), LOG)
        await policy.consult(CALL, WRITE)
        reason = policy.ask_reason(CALL, WRITE)
        assert reason is not None
        assert reason[NOT_APPROVABLE_FIELD] == "shared_sources"
        assert reason["conversationGrant"] is False and "ruleGrant" not in reason
        # The rest of the card's reason is the rule's own.
        assert {k: reason[k] for k in ("rule", "layer", "toolId", "sensitivity")} == {
            "rule": "flow_external_write", "layer": "flow", "toolId": WRITE.tool_id, "sensitivity": "unknown",
        }
        assert policy.grant_answers(CALL, WRITE) is False

    async def test_it_changes_no_decision_and_keeps_the_rules_denial(self) -> None:
        policy = NotApprovableAsks(AsksWithFlow(), _judge("shared_sources"), LOG)
        await policy.consult(CALL, WRITE)
        assert policy(CALL, WRITE) == "ask"
        assert policy.denial(CALL, WRITE) == ("own", "own denial")

    async def test_a_call_the_checks_let_run_keeps_its_card_as_before(self) -> None:
        policy = NotApprovableAsks(AsksWithFlow(), _judge(None), LOG)
        await policy.consult(CALL, WRITE)
        assert policy.ask_reason(CALL, WRITE) == FLOW
        assert policy.grant_answers(CALL, WRITE) is True

    async def test_a_call_never_consulted_keeps_its_card_as_before(self) -> None:
        policy = NotApprovableAsks(AsksWithFlow(), _judge("shared_sources"), LOG)
        assert policy.ask_reason(CALL, WRITE) == FLOW

    async def test_checks_that_cant_be_read_leave_the_card_as_it_was(self, caplog: pytest.LogCaptureFixture) -> None:
        async def broken(call: ToolCall) -> str | None:
            raise RuntimeError("store down")

        policy = NotApprovableAsks(AsksWithFlow(), broken, LOG)
        with caplog.at_level(logging.WARNING):
            await policy.consult(CALL, WRITE)
        assert policy.ask_reason(CALL, WRITE) == FLOW
        logged_line(caplog.records, logging.WARNING, "tool.approval_not_approvable_unknown", "RuntimeError")

    async def test_a_code_the_contract_does_not_list_reads_as_the_general_one(self) -> None:
        policy = NotApprovableAsks(AsksWithFlow(), _judge("something_new"), LOG)
        await policy.consult(CALL, WRITE)
        assert policy.ask_reason(CALL, WRITE)[NOT_APPROVABLE_FIELD] == "shared_sources"  # type: ignore[index]

    async def test_a_later_consult_of_the_same_call_reads_the_checks_again(self) -> None:
        codes: list[str | None] = ["shared_sources", None]

        async def judge(call: ToolCall) -> str | None:
            return codes.pop(0)

        policy = NotApprovableAsks(AsksWithFlow(), judge, LOG)
        await policy.consult(CALL, WRITE)
        await policy.consult(CALL, WRITE)
        assert policy.ask_reason(CALL, WRITE) == FLOW

    async def test_a_rule_that_names_no_reason_still_gets_one_that_says_why(self) -> None:
        class Silent:
            def __call__(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
                return "ask"

        policy = NotApprovableAsks(Silent(), _judge("shared_answer"), LOG)
        await policy.consult(CALL, WRITE)
        reason = policy.ask_reason(CALL, WRITE)
        assert reason == {
            "rule": "writes", "toolId": WRITE.tool_id, "conversationGrant": False, NOT_APPROVABLE_FIELD: "shared_answer",
        }

    def test_no_edit_is_offered_on_a_card_approving_cant_make_run(self) -> None:
        offered = offering_edit(CALL, WRITE, {**FLOW, NOT_APPROVABLE_FIELD: "shared_sources"})
        assert "editable" not in offered
        assert offering_edit(CALL, WRITE, FLOW)["editable"] is True


@pytest.mark.parametrize(("accepts", "kept"), [(True, True), (False, False)])
def test_the_field_reaches_only_a_journal_that_names_it(accepts: bool, kept: bool) -> None:
    journaled = reason_for_journal({**FLOW, NOT_APPROVABLE_FIELD: "shared_sources"}, layers=True, not_approvable=accepts)
    assert journaled is not None
    assert (NOT_APPROVABLE_FIELD in journaled) is kept


class _Registry:
    """The registry facets the judge reads."""

    def __init__(self) -> None:
        self.tool = type("T", (), {"name": "jira__create_issue"})()

    def has(self, name: str) -> bool:
        return name == "jira__create_issue"

    def expand_tool_names(self, names: list[str]) -> list[str]:
        return []

    def path_for_name(self, name: str) -> str | None:
        return "/tools/jira/create_issue" if name == "jira__create_issue" else None

    def tags_for_name(self, name: str) -> tuple[Any, ...]:
        return ("write",)

    def has_path(self, path: str) -> bool:
        return path == "/tools/jira/create_issue"

    def resolve(self, path: str) -> Any:  # noqa: ANN401
        return self.tool


class TestTheEgressJudge:
    async def test_it_asks_the_edition_with_what_the_executor_would_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}

        class Extension:
            async def not_approvable(self, context: Any, **call: Any) -> str | None:  # noqa: ANN401
                seen.update(call, context=context)
                return "shared_sources"

        monkeypatch.setattr("app.modules.agents.chat_extension.get_chat_extension", lambda: Extension())
        context = object()
        registry = _Registry()
        assert await egress_judge(context, registry)(CALL) == "shared_sources"  # type: ignore[arg-type]
        assert seen == {
            "context": context, "tool_path": "/tools/jira/create_issue", "tool_input": dict(CALL.arguments),
            "tags": ("write",), "tool": registry.tool, "name": "jira__create_issue",
        }

    async def test_a_tool_the_run_lacks_is_never_judged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "app.modules.agents.chat_extension.get_chat_extension", lambda: pytest.fail("judged a missing tool")
        )
        missing = ToolCall(id="c2", name="nope", arguments={})
        assert await egress_judge(object(), _Registry())(missing) is None  # type: ignore[arg-type]

    async def test_this_builds_chat_extension_refuses_nothing(self) -> None:
        from app.modules.agents.chat_extension import ChatExtension

        assert await ChatExtension().not_approvable(
            object(), tool_path="/tools/jira/create_issue", tool_input={}, tags=(), tool=None, name="x",  # type: ignore[arg-type]
        ) is None

    def test_the_wrapper_is_built_around_the_runs_policy(self) -> None:
        base = AsksWithFlow()
        policy = not_approvable_asks(base, context=object(), registry=_Registry(), log=LOG)  # type: ignore[arg-type]
        assert isinstance(policy, NotApprovableAsks) and policy.base is base


FIRST = "ix.approve.t1.0"
ASKED: dict[str, JsonValue] = {"channel": "#general", "text": "Q3 numbers attached"}


async def _held(world: World, code: str | None, *, decision: str = "denied") -> None:
    world.admit()
    _, port = scripted(reply("", ("post_message", ASKED)), reply("done"))
    wakeup = ManualWakeup(world.clock)

    def on_wait(waits: int) -> None:
        if waits == 1:
            world.journal.resolve_interaction(RUN, FIRST, decision)
            wakeup.wake(RUN)

    wakeup.on_wait = on_wait
    policy = NotApprovableAsks(AsksWithFlow(), _judge(code), LOG)
    done = await world.run(
        world.kernel(port, approval=policy, interactions=wakeup, approval_hold_s=10.0, interaction_poll_s=2.0)
    )
    assert done.status == "completed"


class TestOnTheLoop:
    async def test_the_card_the_run_journals_names_why_and_offers_no_edit_or_grant(self) -> None:
        world = World()
        await _held(world, "shared_sources")
        [explained] = world.events("interaction.explained")
        assert explained.data[NOT_APPROVABLE_FIELD] == "shared_sources"
        assert explained.data["conversationGrant"] is False
        assert "editable" not in explained.data and "ruleGrant" not in explained.data
        # Denying still ends the ask: the run goes on and nothing was sent.
        assert [e for e in world.saas.effects if e.op == "post_message"] == []

    async def test_a_call_the_checks_let_run_journals_its_card_as_before(self) -> None:
        world = World()
        await _held(world, None)
        [explained] = world.events("interaction.explained")
        assert NOT_APPROVABLE_FIELD not in explained.data
        assert explained.data["editable"] is True

    async def test_an_older_journal_gets_the_card_as_before(self) -> None:
        world = World(journal_accepts=frozenset({APPROVAL_REASONS, APPROVAL_RULE_LAYERS, APPROVAL_EDITS}))
        await _held(world, "shared_sources")
        [explained] = world.events("interaction.explained")
        assert NOT_APPROVABLE_FIELD not in explained.data

    async def test_a_journal_that_names_it_takes_it(self) -> None:
        world = World(
            journal_accepts=frozenset({APPROVAL_REASONS, APPROVAL_RULE_LAYERS, APPROVAL_EDITS, APPROVAL_NOT_APPROVABLE})
        )
        await _held(world, "shared_skill")
        [explained] = world.events("interaction.explained")
        assert explained.data[NOT_APPROVABLE_FIELD] == "shared_skill"
