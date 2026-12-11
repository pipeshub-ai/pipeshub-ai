"""An approval card that offers Allow only where approving can make the call run (8f).

A durable run asks its person through the kernel's card. The host's own checks on the call (the edition's egress hooks,
``ChatExtension.not_approvable``) still run when the approved call executes, and some of them refuse whatever the person
answered: in a shared chat, nothing a run read that not everyone in it can open may leave from here, and no card of
the run's own can change that. ``NotApprovableAsks`` reads those checks before the call is asked about, and its reason
names why (``notApprovable``), so the card shows Allow disabled with a short reason and keeps Deny, and the decision
route refuses an approval of it whatever the request says. It changes no decision: a call that asks still asks, and
the checks still judge the call when it runs, so a check that could not be read beforehand only leaves the card as it
was.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from harness_core.contracts.generated.enums import NOT_APPROVABLE_REASONS
from harness_core.effects.ask_reason import plain_reason
from harness_core.effects.flow import NOT_APPROVABLE_FIELD, grant_answerable
from harness_core.effects.redaction import redaction_of
from harness_core.effects.types import (
    POLICY_DENIAL,
    ExplainsAsk,
    ExplainsDenial,
    consult_policy,
    default_lifted,
    refresh_policy,
)
from harness_core.tools.executor import resolved_tool_name

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from pydantic import JsonValue

    from app.agents.agent_loop.context import AgentContext
    from harness_core.effects.redaction import Redaction
    from harness_core.effects.types import ApprovalDecision, ApprovalPolicy, ToolEffect
    from harness_core.kernel.core.messages import ToolCall
    from harness_core.logs import HarnessLog
    from harness_core.tools.registry import ToolRegistry

# The reason's fields that offer the person more than one Allow; none stays on a card approving can't make run.
_OFFERS: Final = frozenset({"ruleGrant"})
NOT_APPROVABLE_LOG: Final = "tool.approval_not_approvable"
NOT_APPROVABLE_UNKNOWN_LOG: Final = "tool.approval_not_approvable_unknown"


@dataclass
class NotApprovableAsks:
    """``base`` whose card says when approving can't make the call run (``judge``: the host's checks, by call)."""

    base: ApprovalPolicy
    judge: Callable[[ToolCall], Awaitable[str | None]]
    log: HarnessLog
    # By the call's id: why approving it can't make it run, as the judge said before it was decided.
    _found: dict[str, str] = field(default_factory=lambda: {}, init=False, repr=False)

    async def refresh(self) -> None:
        await refresh_policy(self.base)

    async def consult(self, call: ToolCall, effect: ToolEffect) -> None:
        await consult_policy(self.base, call, effect)
        _ = self._found.pop(call.id, None)
        try:
            found = await self.judge(call)
        except Exception as exc:
            # Never raises: the card stays as it was, and the checks still run when the call does.
            self.log.warning(NOT_APPROVABLE_UNKNOWN_LOG, toolId=effect.tool_id, error=type(exc).__name__)
            return
        if found is None:
            return
        # A code the contract does not list is still a refusal: the card says the most general one.
        code = found if found in NOT_APPROVABLE_REASONS else "shared_sources"
        self._found[call.id] = code
        self.log.info(NOT_APPROVABLE_LOG, toolId=effect.tool_id, reason=code)

    def __call__(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
        return self.base(call, effect)

    def not_approvable(self, call: ToolCall) -> str | None:
        """Why approving ``call`` can't make it run, as consulted; None when it can, or was not consulted."""
        return self._found.get(call.id)

    def ask_reason(self, call: ToolCall, effect: ToolEffect) -> Mapping[str, JsonValue] | None:
        reason = self.base.ask_reason(call, effect) if isinstance(self.base, ExplainsAsk) else None
        code = self._found.get(call.id)
        if code is None:
            return reason
        # The card says why it can't be approved whatever rule asked, and offers no Allow beyond the one it disables.
        kept: dict[str, JsonValue] = {
            key: value for key, value in (reason or plain_reason(effect)).items() if key not in _OFFERS
        }
        return {**kept, "conversationGrant": False, NOT_APPROVABLE_FIELD: code}

    def grant_answers(self, call: ToolCall, effect: ToolEffect) -> bool:
        # An "allow for this conversation" given elsewhere approves nothing here: the checks refuse the call anyway.
        return call.id not in self._found and grant_answerable(self.base, call, effect)

    def lifts_default(self, call: ToolCall, effect: ToolEffect) -> bool:
        return default_lifted(self.base, call, effect)

    def redaction(self, call: ToolCall, effect: ToolEffect) -> Redaction | None:
        return redaction_of(self.base, call, effect)

    def denial(self, call: ToolCall, effect: ToolEffect) -> tuple[str, str]:
        return self.base.denial(call, effect) if isinstance(self.base, ExplainsDenial) else POLICY_DENIAL


def egress_judge(context: AgentContext, registry: ToolRegistry) -> Callable[[ToolCall], Awaitable[str | None]]:
    """The edition's egress hooks on ``call`` as the run's executor would run it: the same resolved name, path, tags and
    registered tool the hooks' ``ToolCallContext`` gets (``ToolExecutor._dispatch``)."""
    from app.modules.agents.chat_extension import get_chat_extension

    async def judge(call: ToolCall) -> str | None:
        name = resolved_tool_name(registry, call.name)
        path = registry.path_for_name(name)
        if path is None:
            # A tool the run lacks never runs: nothing checks it.
            return None
        tags = registry.tags_for_name(name)
        tool: Any = registry.resolve(path) if registry.has_path(path) else None
        return await get_chat_extension().not_approvable(
            context,
            tool_path=path,
            tool_input=dict(call.arguments),
            tags=tags,
            tool=tool,
            name=str(getattr(tool, "name", None) or name),
        )

    return judge


def not_approvable_asks(
    policy: ApprovalPolicy, *, context: AgentContext, registry: ToolRegistry, log: HarnessLog
) -> ApprovalPolicy:
    """The run's policy whose card says when approving can't make a call run (outermost, so every rule's ask does)."""
    return NotApprovableAsks(policy, egress_judge(context, registry), log)


__all__ = [
    "NOT_APPROVABLE_LOG",
    "NOT_APPROVABLE_UNKNOWN_LOG",
    "NotApprovableAsks",
    "egress_judge",
    "not_approvable_asks",
]
