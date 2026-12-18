"""Records nothing. Same names as ``app.telemetry.modules.prompt_cache_metrics``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.tool_schema import ToolSchema


async def bind_shared_prefix_store(config_service: Any, log: Any) -> None:  # noqa: ANN401
    return None


async def close_shared_prefix_store() -> None:
    return None


def call_started(conversation_id: str | None, source: str, *, at: float, new_conversation: bool) -> bool:
    return False


async def record_call(
    *, source: str, provider: str, model: str, usage: TokenUsage, principal: str | None = None,
    first_call: bool = False, tools: Sequence[ToolSchema] | None = None,
) -> None:
    return None
