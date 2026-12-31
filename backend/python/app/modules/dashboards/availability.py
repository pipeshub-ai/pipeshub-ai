"""Whether dashboards are served: by this build, a constant in code so that nothing an install sets can turn on a half-built
feature, and for this organisation, whose own switch is a second one."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import read_platform_feature_flag

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

DASHBOARDS_AVAILABLE: Final[bool] = False


async def dashboards_on(config_service: ConfigurationService) -> bool:
    """Both switches. A setting that cannot be read is off."""
    return DASHBOARDS_AVAILABLE and await read_platform_feature_flag(
        CONFIG.ENABLE_DASHBOARDS, config_service, use_cache=True, fail_closed=True)


__all__ = ["DASHBOARDS_AVAILABLE", "dashboards_on"]
