"""`tests/support/ai_mode_config.resolver_ready` gives the resolver what it reads."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.agents.chat_modes.private_mode import chat_profile
from tests.support.ai_mode_config import resolver_ready


async def test_a_mock_with_no_mode_reads_as_cloud() -> None:
    config = resolver_ready(AsyncMock())
    config.get_config.return_value = {"providers": []}
    assert not (await chat_profile(config, "org-1")).private


async def test_a_mock_with_a_mode_reads_as_that_mode_and_keeps_its_other_answers() -> None:
    config = AsyncMock()
    config.get_config.side_effect = lambda key, *a, **k: {"other": key}
    config = resolver_ready(config, ai_mode="cpu")
    assert (await chat_profile(config, "org-1")).compact
    assert await config.get_config("/services/webSearch") == {"other": "/services/webSearch"}


async def test_a_plain_mock_reads_as_cloud_too() -> None:
    """A MagicMock config (the graph e2e suites' search state): its unscoped service is itself, not a new mock."""
    config = resolver_ready(MagicMock())
    config.get_config.return_value = {"providers": []}
    assert config.get_raw_service() is config
    assert config.cached_at("/services/aiModels") is None
    assert not (await chat_profile(config, "org-1")).private
