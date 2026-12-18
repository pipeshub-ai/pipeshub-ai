"""Records nothing. Same names as ``app.telemetry.modules.prompt_cache_metrics``."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.kernel.core.responses import TokenUsage
    from harness_core.kernel.core.tool_schema import ToolSchema


def record_call(
    *, source: str, provider: str, model: str, usage: TokenUsage, conversation_id: str | None = None,
    principal: str | None = None, new_conversation: bool = False, tools: Sequence[ToolSchema] | None = None,
) -> None:
    return None
