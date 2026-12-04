"""A configuration service that answers one stored AI mode, and a helper that installs the indexing gate over it."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.ai_mode.resolver import AiModeResolver
from app.modules.pipeline import ai_mode
from app.modules.pipeline.ai_mode import IndexingModeGate

if TYPE_CHECKING:
    from collections.abc import Callable

AI_MODELS = "/services/aiModels"


class FakeAiConfig:
    """The resolver's view of ConfigurationService: the AI models document holds ``aiMode`` (or nothing)."""

    def __init__(self, mode: str | None, *, overrides: dict[str, Any] | None = None) -> None:
        self.document: dict[str, Any] | None = (
            None if mode is None else {"aiMode": {"mode": mode, "overrides": overrides or {}}}
        )
        self.fail: Exception | None = None
        self.reads = 0

    def add_change_listener(self, listener: Callable[..., object]) -> None:
        pass

    def change_feed_seen_at(self) -> float | None:
        return time.monotonic()

    async def publish_change_heartbeat(self) -> None:
        pass

    async def get_config(self, key: str, **_: object) -> object:
        assert key == AI_MODELS
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        return self.document


def use_gate(config: FakeAiConfig) -> IndexingModeGate:
    """Install a gate over ``config`` for this process (the test resets it), with no deployment floor."""
    gate = IndexingModeGate(AiModeResolver(config, env_mode=None))  # type: ignore[arg-type]
    ai_mode.set_indexing_gate(gate)
    return gate
