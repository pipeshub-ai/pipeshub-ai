"""A duplicate copy is written with or without ``entitiesOwed`` by the named-entity flag; a failed settings read must not read as off."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.featureflag.platform_settings import (
    is_named_entity_extraction_enabled,
)


@pytest.mark.asyncio
async def test_a_failing_settings_read_raises_when_asked_to_and_degrades_otherwise() -> None:
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=ConnectionError("the store went away"))
    assert await is_named_entity_extraction_enabled(config) is False, "the default read still answers the release default"
    with pytest.raises(ConnectionError):
        await is_named_entity_extraction_enabled(config, raise_on_error=True)


@pytest.mark.asyncio
async def test_a_saved_flag_is_read_the_same_either_way() -> None:
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"featureFlags": {"ENABLE_NAMED_ENTITY_EXTRACTION": True}})
    assert await is_named_entity_extraction_enabled(config) is True
    assert await is_named_entity_extraction_enabled(config, raise_on_error=True) is True
