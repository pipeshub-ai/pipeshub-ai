"""The custom system prompts are an optional customization read for every chat: an unreadable value is answered with
the built-in prompts (and a warning), never an error that breaks the chat stream."""

import logging
from unittest.mock import AsyncMock, MagicMock

from app.api.routes.chatbot import load_system_prompts
from app.utils.encryption.encryption_service import SecretUnavailable


async def test_unreadable_system_prompts_are_the_built_in_ones() -> None:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(side_effect=SecretUnavailable("/services/systemPrompts", "tag_failure"))
    log = MagicMock(spec=logging.Logger)

    assert await load_system_prompts(config_service, log) == {}
    log.warning.assert_called_once()


async def test_readable_system_prompts_are_returned() -> None:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={"customSystemPrompt": "be brief"})

    assert await load_system_prompts(config_service, logging.getLogger("t")) == {"customSystemPrompt": "be brief"}
