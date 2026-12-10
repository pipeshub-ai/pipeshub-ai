"""`tests/support/ai_mode_config.resolver_ready` gives the resolver what it reads."""

from __future__ import annotations

from unittest.mock import AsyncMock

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


async def test_a_bare_mock_configuration_still_fails_loudly_in_the_resolver() -> None:
    """The helper is the tests' answer, not the product's: a configuration whose change feed answers with a mock is a
    misconfiguration, and the resolver raises instead of reading around it."""
    from unittest.mock import MagicMock

    import pytest

    from app.ai_mode.resolver import AiModeResolver

    config = MagicMock()
    config.get_config = AsyncMock(return_value={})
    config.publish_change_heartbeat = AsyncMock()
    with pytest.raises(TypeError):
        await AiModeResolver(config).resolve("org-1")
