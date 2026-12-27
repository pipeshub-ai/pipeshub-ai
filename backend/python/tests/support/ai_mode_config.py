"""Configuration-service stand-ins the AI-mode resolver can read.

The resolver (`app.ai_mode.resolver.AiModeResolver`) calls three methods of the real `ConfigurationService`
synchronously or as coroutines, and an `AsyncMock` gets both wrong. A chat or agent route test whose config is a mock
makes it readable with `resolver_ready`, which also says which mode the stored AI models document carries (none: the
install never chose one, so the turn is a cloud turn).
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import Iterator

AI_MODELS_KEY = "/services/aiModels"


def resolver_ready(config: Any, *, ai_mode: str | None = None) -> Any:  # noqa: ANN401
    config.add_change_listener = MagicMock()
    config.change_feed_seen_at = MagicMock(return_value=None)
    config.publish_change_heartbeat = AsyncMock()
    # `cached_at` says the copy's age is unknown, which the resolver reads as the oldest the cache allows. `get_raw_service`
    # answers this same stand-in. A mock's own methods would answer child mocks that cannot be compared or awaited.
    config.cached_at = MagicMock(return_value=None)
    config.get_raw_service = MagicMock(return_value=config)
    inner = config.get_config.side_effect
    wrapped = AsyncMock(return_value=config.get_config.return_value)

    async def get_config(key: str, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
        if key == AI_MODELS_KEY and ai_mode is not None:
            return {"aiMode": {"mode": ai_mode}}
        # Read at call time: a test may set the return value after this.
        result = wrapped.return_value
        if inner is not None:
            result = inner(key, *args, **kwargs)
            result = await result if hasattr(result, "__await__") else result
        # A bare mock is not a stored document; the resolver fails closed on one, so read it as nothing saved.
        if key == AI_MODELS_KEY and not (result is None or isinstance(result, dict)):
            return None
        return result

    wrapped.side_effect = get_config
    config.get_config = wrapped
    return config


@contextmanager
def cloud_mode() -> Iterator[None]:
    """The chat, agent and search routes read every org as cloud, for suites whose config mocks say nothing about AI
    modes and cannot be read by the resolver. Private-mode behaviour is tested where the mode is real."""
    from app.agents.chat_modes.private_mode import CLOUD_PROFILE

    profile = AsyncMock(return_value=CLOUD_PROFILE)
    with (
        patch("app.api.routes.chatbot.chat_profile", new=profile),
        patch("app.api.routes.agent.chat_profile", new=profile),
        patch("app.api.routes.search._model_rewrite_allowed", new=AsyncMock(return_value=True)),
    ):
        yield
