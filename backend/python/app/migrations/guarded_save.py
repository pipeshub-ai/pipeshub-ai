"""A migration's save of a record it rewrote from an earlier read."""

from typing import Any

from app.config.configuration_service import NO_CHANGE, ConfigurationService


async def save_if_unchanged(config_service: ConfigurationService, path: str, before: Any, after: Any) -> bool:
    """Write ``after`` (built from ``before``, the value read) only while the stored value is still ``before``.

    A save by someone else in between is not overwritten: this answers False, and the migration, whose marker is not set
    yet, redoes the record on its next start from the value that is stored then."""
    wrote = False

    def replace(current: Any) -> Any:
        nonlocal wrote
        wrote = current == before
        return after if wrote else NO_CHANGE

    await config_service.update_config(path, replace)
    return wrote
