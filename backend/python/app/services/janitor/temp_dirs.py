"""Temp folders and files whose owner process is gone (sandboxes, conversions, certificate files): every host sweeps its own."""

from __future__ import annotations

import asyncio
from typing import Any

from app.services.janitor.settings import (
    JanitorNotSetUpError,
    RetentionSettings,
    load_retention_settings,
)
from app.services.janitor.task import BatchResult, JanitorContext
from app.utils.error_class import error_text
from app.utils.temp_sweep import SweepResult, sweep_temp_root

SETTING_KEY = "tempDirMaxAgeHours"


class TempDirsTask:
    name = "tempDirs"
    interval_seconds = 3600.0
    leased = False  # /tmp is per host and per container
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = (SETTING_KEY,)

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        swept = await asyncio.to_thread(sweep_temp_root, ctx.settings.age_ms(SETTING_KEY) / 1000, dry_run=ctx.dry_run)
        return BatchResult(
            processed=swept.removed + swept.kept_alive + swept.kept_young + swept.failed,
            deleted=swept.removed, skipped=swept.kept_alive, failed=swept.failed,
        )


async def startup_temp_sweep(app_container: Any, logger: Any) -> SweepResult | None:  # noqa: ANN401
    """One sweep before a service starts serving. Unlike the janitor it never waits on the settings: a read that fails uses the defaults,
    because this only touches this host's own temp entries. None when the task is switched off."""
    try:
        from app.edition_services import janitor_settings_config

        settings = await load_retention_settings(await janitor_settings_config(app_container))
    except Exception as e:
        # Before setup there is nothing to read, so a fresh install is not a warning.
        log = logger.info if isinstance(e, JanitorNotSetUpError) else logger.warning
        log("Temp sweep at startup uses the default window: the retention settings could not be read (%s)", error_text(e))
        settings = RetentionSettings.from_config(None)
    task = TempDirsTask()
    switches = settings.task(task.name, default_enabled=task.default_enabled, default_dry_run=task.default_dry_run)
    if not switches.enabled:
        return None
    swept = await asyncio.to_thread(sweep_temp_root, settings.age_ms(SETTING_KEY) / 1000, dry_run=switches.dry_run)
    if swept.removed or swept.failed:
        logger.info(
            "Temp sweep at startup%s: %d removed, %d kept (owner running), %d failed",
            " (dry-run, nothing removed)" if switches.dry_run else "", swept.removed, swept.kept_alive, swept.failed,
        )
    return swept
