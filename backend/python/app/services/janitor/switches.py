"""Switches in ``dataRetention`` for clean-ups that run outside the janitor loop (a sync, a disconnect).

Each one is an object under ``dataRetention`` (``fullSyncDelete``, ``indexingOffDeindex``, ...). A switch that
cannot be read counts as off: these gate deletes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.janitor.settings import SETTINGS_FIELD
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService

FULL_SYNC_DELETE = "fullSyncDelete"
INDEXING_OFF_DEINDEX = "indexingOffDeindex"
PER_USER_DISCONNECT_DELETE = "perUserDisconnectDelete"
VENDOR_REVOKE = "vendorRevoke"

DEFAULTS: dict[str, dict[str, Any]] = {
    FULL_SYNC_DELETE: {
        "enabled": True,
        "dryRun": True,
        "maxDeleteFraction": 0.5,
        "minDeletesForValve": 10,
        "maxDeleteFractionAfterScopeChange": 0.9,
    },
    INDEXING_OFF_DEINDEX: {"enabled": True, "dryRun": True},
    PER_USER_DISCONNECT_DELETE: {"enabled": True, "dryRun": True},
    VENDOR_REVOKE: {"enabled": True},
}


def resolve_switches(section: str, raw: object) -> dict[str, Any]:
    """The section's stored values over its defaults; a value of the wrong type keeps the default."""
    defaults = DEFAULTS[section]
    stored = raw if isinstance(raw, dict) else {}
    out = dict(defaults)
    for key, default in defaults.items():
        value = stored.get(key)
        if isinstance(default, bool):
            if isinstance(value, bool):
                out[key] = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            out[key] = type(default)(value)
    return out


async def load_switches(config_service: ConfigurationService, section: str, logger: Logger | None = None) -> dict[str, Any]:
    """The section's switches; ``enabled`` is False when the settings cannot be read."""
    try:
        stored = await config_service.get_config(PLATFORM_SETTINGS_KEY, default={}, use_cache=True, raise_on_error=True)
    except Exception as exc:
        if logger is not None:
            logger.warning("dataRetention.%s unreadable, treated as off: %s", section, error_text(exc))
        return {**DEFAULTS[section], "enabled": False}
    retention = (stored or {}).get(SETTINGS_FIELD) if isinstance(stored, dict) else None
    return resolve_switches(section, (retention or {}).get(section) if isinstance(retention, dict) else None)
