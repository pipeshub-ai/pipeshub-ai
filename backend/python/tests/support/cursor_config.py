"""A configuration service that holds the secret the listings' cursors are sealed with."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.config.constants.service import config_node_constants


def cursor_config(secret: str | None = "listing-cursor-test-secret") -> MagicMock:
    """``get_config`` answers ``scopedJwtSecret`` (None: a store without one) and every other key's default."""

    async def get_config(key: str, default: object = None, **_: object) -> object:
        if key == config_node_constants.SECRET_KEYS.value:
            return {"scopedJwtSecret": secret} if secret else {}
        return default

    config = MagicMock()
    config.get_config = AsyncMock(side_effect=get_config)
    return config


def printed_cursor(text: str) -> str:
    """The cursor in a tool's continue call."""
    return text.split('cursor="', 1)[1].split('"', 1)[0]
