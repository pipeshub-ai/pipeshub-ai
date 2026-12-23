"""The prompt-cache metrics port, as a loaded plug-in provides it (``app.plugins.get_capability``).

The agent loop never imports a plug-in. A build without one gets the no-op default: nothing is counted and no tool
list is kept. The port is looked up on every call, so a transport built before the plug-ins loaded still reports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, cast

from app.plugins import PROMPT_CACHE_METRICS, get_capability

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.tool_schema import ToolSchema


class ToolListMemo(Protocol):
    def of(self, tools: Sequence[ToolSchema] | None) -> object | None:
        """The handle ``sender_started`` takes for ``tools``; the same one for the same list within a request."""
        ...


class PromptCacheMetrics(Protocol):
    def tool_lists(self) -> ToolListMemo:
        """A fresh memo for one request's tool lists."""
        ...

    def call_started(self, conversation_id: str | None, source: str, *, at: float, new_conversation: bool) -> bool:
        """A call starts at ``at`` (``time.monotonic``); True when it is the first main call of a new conversation."""
        ...

    def sender_started(
        self, *, source: str, provider: str, model: str, principal: str | None, first_call: bool, tools: object | None,
    ) -> None:
        """The call is sent now with ``tools`` (a handle from ``ToolListMemo.of``). Never waits for a store."""
        ...

    def record_call(self, *, source: str, provider: str, model: str, usage: TokenUsage) -> None:
        """One finished call and the cache counts its provider reported."""
        ...


class _NoToolLists:
    def of(self, tools: Sequence[ToolSchema] | None) -> object | None:
        return None


class _NoPromptCacheMetrics:
    def tool_lists(self) -> ToolListMemo:
        return _NO_TOOL_LISTS

    def call_started(self, conversation_id: str | None, source: str, *, at: float, new_conversation: bool) -> bool:
        return False

    def sender_started(
        self, *, source: str, provider: str, model: str, principal: str | None, first_call: bool, tools: object | None,
    ) -> None:
        return None

    def record_call(self, *, source: str, provider: str, model: str, usage: TokenUsage) -> None:
        return None


_NO_TOOL_LISTS = _NoToolLists()
NOOP_PROMPT_CACHE_METRICS: PromptCacheMetrics = _NoPromptCacheMetrics()


def prompt_cache_metrics() -> PromptCacheMetrics:
    factory = get_capability(PROMPT_CACHE_METRICS)
    provided = cast("Callable[[], PromptCacheMetrics]", factory)() if callable(factory) else None
    return provided or NOOP_PROMPT_CACHE_METRICS


def _tool_lists() -> ToolListMemo:
    return prompt_cache_metrics().tool_lists()


@dataclass(eq=False)
class CacheMetricsRequest:
    """One request's facts for the prompt-cache metrics, shared by every transport the request builds, whichever
    registration (LangChain or the provider's SDK) serves a call. None of it is logged or exported.

    ``opening``: the conversation had no turn before this request. The request's first main call clears it, so no
    later call of the request counts as a conversation's first, whatever the plug-in's bounded gap cache still holds.
    ``tool_lists``: each list's handle, so its digest is computed once per request."""

    conversation_id: str | None = None
    principal: str | None = None
    opening: bool = False
    tool_lists: ToolListMemo = field(default_factory=_tool_lists)


__all__ = [
    "NOOP_PROMPT_CACHE_METRICS",
    "CacheMetricsRequest",
    "PromptCacheMetrics",
    "ToolListMemo",
    "prompt_cache_metrics",
]
