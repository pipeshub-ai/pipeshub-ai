"""Main's per-tool approval rules (MCP #4003, toolsets #4256) on a durable run (SYNC3).

Today's loop asks with its own card and parks the turn; a durable run asks through its kernel's
approval interaction instead (needs_input, resumed by the person's answer). Which calls ask, run or
are refused is main's decision (`tool_approvals.decide`: the instance's, the person's or an extra
layer's rule, else what the call does to data); this layer only narrows the run's own policy with it, so the
stricter of the two wins. The gate itself still runs in the tool executor and, told by ``KERNEL_ASKS``, refuses only
what is blocked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.agents.agent_loop.tool_approvals import (
    _RULES_CACHE,
    KERNEL_ASKS,
    _blocked_message,
    _rules_for,
    _target,
    call_kind,
    decide,
    may_be_destructive,
    unresolved_mcp_call,
    unresolved_message,
)
from harness_core.effects.flow import destination_wire, grant_answerable
from harness_core.effects.policy import stricter
from harness_core.effects.redaction import redaction_of
from harness_core.effects.types import (
    POLICY_DENIAL,
    ExplainsAsk,
    ExplainsDenial,
    refresh_policy,
)
from harness_core.kernel.core.messages import malformed_call_error
from harness_core.tools.executor import resolved_tool_name

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pydantic import JsonValue

    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.tool_approvals import ApprovalTarget, Rule
    from app.agents.mcp.tool_kind import ToolKind
    from harness_core.effects.flow import AskDestination, ConversationGrants
    from harness_core.effects.redaction import Redaction
    from harness_core.effects.types import ApprovalDecision, ApprovalPolicy, ToolEffect
    from harness_core.kernel.core.messages import ToolCall
    from harness_core.tools.registry import ToolRegistry

TOOL_RULES_DENIAL = "tool_rules"


@dataclass(frozen=True)
class _PathRules:
    """What was read for one tool: each call is decided from it, since one call can do more than the tool's kind says."""

    target: ApprovalTarget
    own: Rule | None = None
    layer: Rule | None = None
    unavailable: bool = False

    @property
    def explicit(self) -> bool:
        """A person's, an instance's or an extra layer's setting, not the starting rule of what the call does."""
        return self.own is not None or self.layer is not None


@dataclass
class ToolRulesPolicy:
    base: ApprovalPolicy
    context: AgentContext
    registry: ToolRegistry
    # Per path: the rules read for the tool. Filled by ``refresh``; deciding reads nothing.
    _rules: dict[str, _PathRules] = field(default_factory=dict)
    # The session's "allow for this conversation" answers, and where a call goes: they answer main's default ask
    # (a write asks first) for that tool and destination, never an admin's own Ask or Block.
    grants: ConversationGrants | None = None
    destination: Callable[[ToolCall, ToolEffect], AskDestination | None] | None = None

    def __post_init__(self) -> None:
        self.context.tool_state[KERNEL_ASKS] = True

    async def refresh(self) -> None:
        await refresh_policy(self.base)
        # An Ask is read again at every decision: the card's "Don't ask again" saves the person's rule mid-run. Every
        # other tool of that server is decided again from the same read: the executor's gate reads it too and takes the
        # kernel's calls as approved, so a tool cached here at Allow that now asks would run unasked.
        asks = {path for path in self._rules if self._can_ask(path)}
        cache = self.context.tool_state.get(_RULES_CACHE, {})
        reread: set[tuple[str, str]] = set()
        for path in asks:
            target = _target(self.context, path)
            if target is not None:
                reread.add((target.source, target.instance_id))
                cache.pop((target.source, target.instance_id), None)
        for path in list(self._rules):
            target = _target(self.context, path)
            if path in asks or (target is not None and (target.source, target.instance_id) in reread):
                del self._rules[path]
        for name in self.registry.names():
            path = self.registry.path_for_name(name)
            target = _target(self.context, path) if path else None
            if target is None or path in self._rules:
                continue
            rules = await _rules_for(self.context, target.source, target.instance_id, personal=target.personal)
            self._rules[path] = _PathRules(target, unavailable=True) if rules.unavailable else _PathRules(
                target, own=rules.rules.tools.get(target.tool_name), layer=rules.layer.tools.get(target.tool_name),
            )

    def _verdict(self, held: _PathRules, kind: ToolKind) -> tuple[Rule, str]:
        """The rule for a call of this tool that does ``kind`` to data, and the refusal text of a Block."""
        target = held.target
        if held.unavailable:
            return ("block", (
                f"The approval rules for {target.tool_name} on {target.owner} couldn't be checked, "
                "so it wasn't run. Tell the user to try again in a moment."
            ))
        # A durable run always has someone to ask, a service-account agent's too (ADR-OWD-09 R34): the kernel's
        # interaction reaches the person who started the run (the chat, or a schedule's actor in the inbox) and the
        # approvals queue whoever else may decide. Only today's loop, with no card for such a run, reads Ask as Block.
        # The rest as the executor's gate decides it, which refuses a Block whatever was approved here.
        verdict = decide(
            own=held.own, layer=held.layer, kind=kind, source=target.defaults or target.source, watched=True,
            enabled_on_project=self.context.project_tools_selected,
        )
        return (verdict.rule, _blocked_message(verdict.reason, target) if verdict.rule == "block" else "")

    def _can_ask(self, path: str) -> bool:
        held = self._rules[path]
        kinds: set[ToolKind] = {held.target.kind}
        if may_be_destructive(held.target, path):
            kinds.add("destructive")
        return any(self._verdict(held, kind)[0] == "ask" for kind in kinds)

    def _path(self, call: ToolCall) -> str | None:
        # The tool the executor runs for this name: it also takes a repeated name, or a toolset's with one tool.
        return self.registry.path_for_name(resolved_tool_name(self.registry, call.name))

    def _held(self, call: ToolCall) -> _PathRules | None:
        path = self._path(call)
        return self._rules.get(path) if path else None

    def _kind(self, call: ToolCall, held: _PathRules, path: str) -> ToolKind:
        # Arguments that couldn't be parsed never run (the executor answers them), so nobody is asked about them.
        if malformed_call_error(call.name, call.arguments) is not None:
            return held.target.kind
        return call_kind(held.target, path, call.arguments)

    def _rule(self, call: ToolCall) -> tuple[Rule, str]:
        path = self._path(call)
        if not path:
            return ("allow", "")
        held = self._rules.get(path)
        if held is None:
            # Read at each decision, never cached: the server's adapter may be registered later in the run.
            return ("block", unresolved_message(path)) if unresolved_mcp_call(self.context, path) else ("allow", "")
        return self._verdict(held, self._kind(call, held, path))

    def _default_ask(self, call: ToolCall) -> bool:
        """An ask "allow for this conversation" may answer: the starting rule's, and not for a call that does more
        than its tool's kind says, since the grant names the tool and may have been given for an ordinary write."""
        path, held = self._path(call), self._held(call)
        if not path or held is None or held.explicit or self._kind(call, held, path) != held.target.kind:
            return False
        return self._rule(call)[0] == "ask"

    def _where(self, call: ToolCall, effect: ToolEffect) -> AskDestination | None:
        return self.destination(call, effect) if self.destination is not None else None

    def _own(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
        rule, _ = self._rule(call)
        if self._default_ask(call) and self.grants is not None:
            where = self._where(call, effect)
            if where is not None and self.grants.allows(effect.tool_id, where.key):
                return "allow"
        return "deny" if rule == "block" else rule

    def __call__(self, call: ToolCall, effect: ToolEffect) -> ApprovalDecision:
        return stricter(self.base(call, effect), self._own(call, effect))

    def lifts_default(self, call: ToolCall, effect: ToolEffect) -> bool:
        """The person's, the instance's or an extra layer's own Allow of this tool, where it is the rule that
        wins (D-ALLOW-1), not the tool kind's default."""
        held = self._held(call)
        return held is not None and held.explicit and self._rule(call)[0] == "allow"

    def grant_answers(self, call: ToolCall, effect: ToolEffect) -> bool:
        own = self._own(call, effect)
        return (own == "allow" or self._default_ask(call)) and grant_answerable(self.base, call, effect)

    def redaction(self, call: ToolCall, effect: ToolEffect) -> Redaction | None:
        return redaction_of(self.base, call, effect)

    def denial(self, call: ToolCall, effect: ToolEffect) -> tuple[str, str]:
        rule, text = self._rule(call)
        if rule == "block":
            return TOOL_RULES_DENIAL, text
        return self.base.denial(call, effect) if isinstance(self.base, ExplainsDenial) else POLICY_DENIAL

    def ask_reason(self, call: ToolCall, effect: ToolEffect) -> Mapping[str, JsonValue] | None:
        """Why the card asks (SYNC3 open item): the run's own policy when it asks, else main's rule, named as a
        tool rule a person or an instance set, or the default that a write asks first. Only the default may be
        allowed for the conversation, and only where the call's destination can be named."""
        if isinstance(self.base, ExplainsAsk) and self.base(call, effect) == "ask":
            return self.base.ask_reason(call, effect)
        held = self._held(call)
        if held is None or self._rule(call)[0] != "ask":
            return self.base.ask_reason(call, effect) if isinstance(self.base, ExplainsAsk) else None
        # An instance's own rule is the organization's; the kind's starting rule is the product's default.
        explicit = held.explicit
        where = None if explicit or self.grants is None or not self.grants.enabled else self._where(call, effect)
        reason: dict[str, JsonValue] = {
            "rule": "tool" if explicit else "writes", "layer": "org" if explicit else "deployment",
            "toolId": effect.tool_id, "conversationGrant": where is not None and self.grant_answers(call, effect),
        }
        if where is not None:
            reason["destination"] = destination_wire(where)
        target = held.target
        if not explicit and target.source == "mcp":
            # Main's "Don't ask again" saves the person's own rule, so only for their MCP tool: a toolset's are the admin's.
            reason["ruleGrant"] = {"instanceId": target.instance_id, "toolName": target.tool_name}
        return reason


__all__ = ["TOOL_RULES_DENIAL", "ToolRulesPolicy"]
