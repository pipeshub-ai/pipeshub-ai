"""Records nothing. Same names as ``app.telemetry.modules.prompt_cache_metrics``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.tool_schema import ToolSchema


class ToolList:
    def __init__(self, tools: Iterable[ToolSchema]) -> None:
        self.tools = tuple(tools)
        self.digest: str | None = None

    def __len__(self) -> int:
        return len(self.tools)


class ToolLists:
    def __init__(self, max_lists: int = 16) -> None:
        return None

    def of(self, tools: Sequence[ToolSchema] | None) -> ToolList | None:
        return None


async def bind_shared_prefix_store(config_service: Any, log: Any) -> None:  # noqa: ANN401
    return None


async def close_shared_prefix_store() -> None:
    return None


def call_started(conversation_id: str | None, source: str, *, at: float, new_conversation: bool) -> bool:
    return False


def sender_started(
    *, source: str, provider: str, model: str, principal: str | None, first_call: bool,
    tools: ToolList | Sequence[ToolSchema] | None,
) -> None:
    return None


def record_call(*, source: str, provider: str, model: str, usage: TokenUsage) -> None:
    return None
