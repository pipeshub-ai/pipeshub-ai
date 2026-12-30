"""The ENABLE_KH_EXACT_TOTALS gate: off by default, read through the config cache."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    is_kh_exact_totals_enabled,
)


@pytest.mark.parametrize(("settings", "on"), [(None, False), ({"featureFlags": {}}, False), ({"featureFlags": {"ENABLE_KH_EXACT_TOTALS": False}}, False),
                                              ({"featureFlags": {"ENABLE_KH_EXACT_TOTALS": True}}, True)])
async def test_off_until_labs_turns_it_on(settings, on) -> None:
    config = MagicMock(get_config=AsyncMock(side_effect=lambda _key, default=None, **_kw: default if settings is None else settings))
    assert await is_kh_exact_totals_enabled(config) is on
    assert config.get_config.await_args.args[0] == PLATFORM_SETTINGS_KEY and config.get_config.await_args.kwargs["use_cache"] is True


async def test_off_without_a_config_service_or_while_the_store_fails() -> None:
    assert await is_kh_exact_totals_enabled(None) is False
    assert await is_kh_exact_totals_enabled(MagicMock(get_config=AsyncMock(side_effect=RuntimeError("store down")))) is False
