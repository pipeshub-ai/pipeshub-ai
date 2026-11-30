"""``forget_memory`` asks its person every time (ADR-MEM-04 D1), as the schedules toolset's changes do.

``MemoryAsks`` wraps the run's approval policy: a valid ``forget_memory`` call is always asked, with no conversation
grant on its card, so no org, agent or deployment rule (which only narrow) and no earlier "allow for this
conversation" can let one through. Before a call is asked about, ``consult`` checks with the host that the memory is
one the run may forget; a call that cannot succeed runs unasked and the tool reports why, so nobody is asked about
nothing. When the check cannot be made the call is asked, and the host decides on the forget itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from harness_core.effects.flow import grant_answerable
from harness_core.effects.policy import stricter
from harness_core.effects.redaction import redaction_of
from harness_core.effects.types import (
    POLICY_DENIAL,
    ExplainsAsk,
    ExplainsDenial,
    consult_policy,
    refresh_policy,
)
from harness_core.memories.forget_tool import MAX_MEMORY_ID_CHARS
from harness_core.memories.types import MemoryRefused, MemoryUnavailable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from harness_core.effects.redaction import Redaction
    from harness_core.effects.types import ApprovalDecision, ApprovalPolicy, ToolEffect
    from harness_core.kernel.core.messages import ToolCall
    from harness_core.memories.ports import MemorySource

ASK_RULE: Final = "tool"
ASK_LAYER: Final = "deployment"


@dataclass
class MemoryAsks:
    """``base`` with the person asked before every ``forget_memory`` (``tool_id``) the run makes."""

    base: ApprovalPolicy
    tool_id: str
    source: MemorySource
    # By the call's id: the refusal code of a call that cannot succeed, so it is not asked about.
    _refused: dict[str, str] = field(default_factory=lambda: {}, init=False, repr=False)

    def _ours(self, effect: ToolEffect) -> bool:
        return effect.tool_id == self.tool_id

    def __call__(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
        decision = self.base(call, effect)
        if not self._ours(effect) or decision == "deny":
            return decision
        if call.id in self._refused:
            # The tool refuses it without forgetting anything: no layer has anything to ask about.
            return "allow" if decision == "ask" else decision
        return stricter(decision, "ask")

    async def refresh(self) -> None:
        await refresh_policy(self.base)

    async def consult(self, call: ToolCall, effect: ToolEffect) -> None:
        await consult_policy(self.base, call, effect)
        if not self._ours(effect):
            return
        memory_id = call.arguments.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id.strip() or len(memory_id) > MAX_MEMORY_ID_CHARS:
            self._refused[call.id] = "invalid_call"
            return
        try:
            await self.source.forgettable(memory_id)
        except MemoryRefused as refused:
            self._refused[call.id] = refused.detail
        except MemoryUnavailable:
            # Asked without the check: the host still forgets only what the run may forget.
            return

    def ask_reason(self, call: ToolCall, effect: ToolEffect) -> Mapping[str, JsonValue] | None:
        base = self.base(call, effect)
        reason = self.base.ask_reason(call, effect) if base == "ask" and isinstance(self.base, ExplainsAsk) else None
        if not self._ours(effect) or self(call, effect) != "ask":
            return reason
        if reason:
            return {**reason, "conversationGrant": False}
        return {"rule": ASK_RULE, "layer": ASK_LAYER, "toolId": effect.tool_id, "conversationGrant": False}

    def grant_answers(self, call: ToolCall, effect: ToolEffect) -> bool:
        if self._ours(effect):
            return False
        return self.base(call, effect) != "deny" and grant_answerable(self.base, call, effect)

    def redaction(self, call: ToolCall, effect: ToolEffect) -> Redaction | None:
        return redaction_of(self.base, call, effect)

    def denial(self, call: ToolCall, effect: ToolEffect) -> tuple[str, str]:
        return self.base.denial(call, effect) if isinstance(self.base, ExplainsDenial) else POLICY_DENIAL


def memory_asks(policy: ApprovalPolicy, *, tool_id: str, source: MemorySource | None) -> ApprovalPolicy:
    """The run's policy with ``forget_memory`` asked every time, when the run is offered it (``source``)."""
    return MemoryAsks(policy, tool_id, source) if source is not None else policy

