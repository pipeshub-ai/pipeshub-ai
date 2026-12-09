"""How a chat turn runs in the org's AI mode: one profile per turn, read from the mode resolver and the call budget.

Cloud, and an install where no mode was ever chosen, get `CLOUD_PROFILE`, under which every chat path behaves as it
did before AI modes existed. A Private mode changes what the turn may send: the prompt and tool set its profile
allows, which side calls run, and how evidence and earlier turns are shown (`evidence.py`).

The profile is bound for the turn (`bound_profile`), so call sites deep in tools (the grep side call, the search
rewrite) read it without new parameters; with nothing bound they behave as today.

The contract's override keys this module reads, through the resolver's policy: ``promptProfile``, ``webSearch``,
``agentChatMode`` and ``reasoning`` (the default effort when the asker chose none; a choice always wins, and a local
model's thinking is capped by the call budget, ``app/ai_mode/local_wire.py``).
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from app.ai_mode.budget import UNCHANGED, EndpointBudget, budget_for

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.agents.chat_modes.policy import ChatModePolicy
    from app.ai_mode.resolver import AiModeResolver, ResolvedMode

logger = logging.getLogger(__name__)

SEARCH_TOOL: Final = "knowledgegraph__search"
FETCH_TOOL: Final = "knowledgegraph__fetch_record"
# The tools a profile grants; None keeps the turn's own grant.
PROFILE_TOOLS: Final[dict[str, tuple[str, ...] | None]] = {
    "compact": (SEARCH_TOOL, FETCH_TOOL),
    "compact_plus": (
        SEARCH_TOOL, FETCH_TOOL, "knowledgegraph__navigate", "knowledgegraph__list_files",
        "knowledgegraph__search_timeline", "knowledgegraph__lookup_record",
    ),
    "standard": None,
}
# Refused for a built agent (an agent key) when the mode does not allow agents.
AGENTS_OFF_CODE: Final = "AI_MODE_AGENTS_OFF"
# Refused for a durable (agent harness) run in any Private mode, until those runs build Private-mode turns.
DURABLE_OFF_CODE: Final = "AI_MODE_DURABLE_RUNS_OFF"
DURABLE_OFF_MESSAGE: Final = (
    "Background runs are not available in this workspace's private AI mode yet. Ask in the chat instead."
)
AGENTS_OFF_MESSAGE: Final = (
    "Agents are turned off in this workspace's AI mode. Ask in the assistant instead, or ask an admin to choose "
    "a mode that allows agents."
)


@dataclass(frozen=True)
class ChatProfile:
    resolved: ResolvedMode | None
    budget: EndpointBudget

    @property
    def private(self) -> bool:
        return self.resolved is not None and self.resolved.private

    @property
    def prompt_profile(self) -> str:
        return self.resolved.policy.prompt_profile if self.private else "standard"  # type: ignore[union-attr]

    @property
    def compact(self) -> bool:
        return self.prompt_profile == "compact"

    @property
    def tools(self) -> tuple[str, ...] | None:
        return PROFILE_TOOLS.get(self.prompt_profile) if self.private else None

    @property
    def web_search(self) -> bool:
        return not self.private or self.resolved.policy.web_search_default  # type: ignore[union-attr]

    @property
    def built_agents(self) -> bool:
        return not self.private or self.resolved.policy.built_agents  # type: ignore[union-attr]

    @property
    def agent_chat_as_quick(self) -> bool:
        return self.private and self.resolved.policy.agent_chat_mode == "quick"  # type: ignore[union-attr]

    def side_call(self, name: str) -> bool:
        return not self.private or name in self.resolved.policy.side_calls  # type: ignore[union-attr]

    def reasoning_effort(self, requested: str | None) -> str | None:
        """The reasoning effort the turn's model is built with: the asker's choice, and with none the mode's default
        (``reasoning``: off is ``none``, so a local model does not think). Cloud keeps the request's."""
        if not self.private or requested:
            return requested
        return {"off": "none", "low": "low", "on": "high"}.get(self.resolved.policy.reasoning, "none")  # type: ignore[union-attr]

    def window(self, model_window: int) -> int:
        """The context window a turn is shaped for: the model's, and in a Private mode never more than the call
        budget allows (prompt plus answer)."""
        b = self.budget
        if not self.private or b.max_prompt_tokens is None:
            return model_window
        return min(model_window, b.max_prompt_tokens + (b.max_output_tokens or 0))


CLOUD_PROFILE: Final = ChatProfile(None, UNCHANGED)


def private_mode_policy(policy: ChatModePolicy, profile: ChatProfile) -> ChatModePolicy:
    """The chat mode a turn runs as under ``profile``: an assistant turn in agent mode is a quick search where the
    mode serves it so, and web search is left out where the mode keeps it off. Cloud keeps ``policy``."""
    from app.agents.chat_modes.policy import INTERNAL_SEARCH_POLICY

    if not profile.private:
        return policy
    if policy.name == "agent" and profile.agent_chat_as_quick:
        # Runs as a quick search, under the workspace's agent instructions. A caller that turned internal search
        # off keeps it off: the quick turn then searches nothing.
        quick = replace(INTERNAL_SEARCH_POLICY, system_prompt_key=policy.system_prompt_key)
        return quick if policy.has_knowledge else replace(quick, has_knowledge=False, prefetch_retrieval=False)
    if not profile.web_search:
        # Only the web search mode, which this mode cannot serve, falls back to searching the workspace.
        if policy.name == "web_search":
            return INTERNAL_SEARCH_POLICY
        if policy.include_web_search:
            return replace(policy, include_web_search=False, deep_research=False)
    return policy

def _resolver_for(config_service: Any) -> AiModeResolver:  # noqa: ANN401 - ConfigurationService
    from app.ai_mode.runtime import shared_resolver

    return shared_resolver(config_service)


async def chat_profile(config_service: Any, org_id: str | None, model_key: str | None = None) -> ChatProfile:  # noqa: ANN401
    """The profile for one chat turn of ``org_id``. A mode that cannot be decided raises what chat answers for it
    (`AiModeResolver.resolve_for_chat`): nothing is sent on a guess."""
    # An unbound org still reads the deployment's document and floor: a Private floor is never skipped.
    resolved = await _resolver_for(config_service).resolve_for_chat(org_id or "")
    if not resolved.private:
        return ChatProfile(resolved, UNCHANGED)
    from app.ai_mode.probe import CapsBudgetProbe

    return ChatProfile(resolved, await budget_for(resolved, model_key, CapsBudgetProbe(config_service)))


async def budget_for_model(profile: ChatProfile, config_service: Any, model_key: str | None) -> ChatProfile:  # noqa: ANN401
    """``profile`` budgeted for the model the turn runs on, once the route has chosen it (a saved agent's own model,
    or one picked by name): the endpoint probed when the mode was resolved may be another model's. Cloud keeps
    ``profile``."""
    if not profile.private:
        return profile
    from app.ai_mode.probe import CapsBudgetProbe

    return ChatProfile(profile.resolved, await budget_for(profile.resolved, model_key, CapsBudgetProbe(config_service)))


_bound: contextvars.ContextVar[ChatProfile | None] = contextvars.ContextVar("chat_profile", default=None)


@contextmanager
def bound_profile(profile: ChatProfile) -> Iterator[ChatProfile]:
    token = _bound.set(profile)
    try:
        yield profile
    finally:
        _bound.reset(token)


def bind_for_this_task(profile: ChatProfile) -> None:
    """Binds ``profile`` for the rest of the calling task, for a task that lives exactly as long as its turn."""
    _bound.set(profile)


def current_profile() -> ChatProfile:
    return _bound.get() or CLOUD_PROFILE


def side_call_label(name: str) -> AbstractContextManager[None]:
    """In a Private mode, labels the model calls inside as the side call ``name``, never as the turn's main call,
    so they get no conversation's cache salt. Cloud keeps the caller's label (it names the call to an LLM gateway)."""
    from harness_core.kernel.core.usage_source import llm_usage_source

    return llm_usage_source(name) if current_profile().private else nullcontext()


def side_call_allowed(name: str) -> bool:
    """Whether the side call ``name`` (a policy side-call name: grep, rewrite, expansion, ...) may run now."""
    return current_profile().side_call(name)


__all__ = [
    "AGENTS_OFF_CODE",
    "AGENTS_OFF_MESSAGE",
    "CLOUD_PROFILE",
    "DURABLE_OFF_CODE",
    "DURABLE_OFF_MESSAGE",
    "FETCH_TOOL",
    "PROFILE_TOOLS",
    "SEARCH_TOOL",
    "ChatProfile",
    "bind_for_this_task",
    "bound_profile",
    "chat_profile",
    "current_profile",
    "private_mode_policy",
    "side_call_allowed",
    "side_call_label",
]
