"""The tempDirs janitor task and the startup sweep: every host sweeps its own temp folder with the dataRetention window."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import edition_services
from app.services.janitor import registry, temp_dirs
from app.services.janitor.settings import JanitorNotSetUpError, RetentionSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.temp_dirs import TempDirsTask, startup_temp_sweep
from app.utils.temp_sweep import SweepResult
from tests.support.log_capture import logged_line

log = logging.getLogger("test-temp-dirs")


def _ctx(settings: RetentionSettings, *, dry_run: bool) -> JanitorContext:
    return JanitorContext(
        app_container=None, graph_provider=None, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=settings, task=MagicMock(dry_run=dry_run), cursor={}, attempts=AttemptLedger(TaskState(), now_ms=0),
        now_ms=0, logger=log,
    )


def test_the_task_is_registered_unleased_and_live() -> None:
    task = next(t for t in registry.default_tasks(MagicMock(), None) if t.name == "tempDirs")
    assert isinstance(task, JanitorTask)
    assert task.leased is False
    assert (task.default_enabled, task.default_dry_run) == (True, True)
    assert task.setting_keys == ("tempDirMaxAgeHours",)


async def test_a_batch_sweeps_with_the_window_and_maps_the_counts(monkeypatch) -> None:
    calls: list[tuple[float, bool]] = []

    def fake_sweep(max_age_s: float, *, dry_run: bool) -> SweepResult:
        calls.append((max_age_s, dry_run))
        return SweepResult(removed=2, kept_alive=3, kept_young=4, failed=1)

    monkeypatch.setattr(temp_dirs, "sweep_temp_root", fake_sweep)
    settings = RetentionSettings.from_config({"tempDirMaxAgeHours": 6}, env={})

    result = await TempDirsTask().run_batch(_ctx(settings, dry_run=True))

    assert calls == [(6 * 3600.0, True)]
    assert (result.processed, result.deleted, result.skipped, result.failed, result.more) == (10, 2, 3, 1, False)


async def test_the_env_override_shortens_the_window(monkeypatch) -> None:
    seen: list[float] = []
    monkeypatch.setattr(temp_dirs, "sweep_temp_root", lambda max_age_s, *, dry_run: seen.append(max_age_s) or SweepResult())
    settings = RetentionSettings.from_config(None, env={"DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS": "60"})

    await TempDirsTask().run_batch(_ctx(settings, dry_run=False))

    assert seen == [60.0]


async def test_startup_sweep_uses_the_defaults_when_the_settings_cannot_be_read(monkeypatch) -> None:
    seen: list[tuple[float, bool]] = []
    monkeypatch.setattr(temp_dirs, "sweep_temp_root", lambda max_age_s, *, dry_run: seen.append((max_age_s, dry_run)) or SweepResult())
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=RuntimeError("kv down"))
    monkeypatch.setattr(edition_services, "janitor_settings_config", AsyncMock(return_value=config))
    monkeypatch.delenv("DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS", raising=False)

    assert await startup_temp_sweep(MagicMock(), log) == SweepResult()
    assert seen == [(24 * 3600.0, True)]


@pytest.mark.parametrize(
    ("error", "level"),
    [(JanitorNotSetUpError("no organisation exists yet"), logging.INFO), (RuntimeError("kv down"), logging.WARNING)],
)
async def test_startup_sweep_warns_about_unread_settings_only_after_setup(monkeypatch, caplog, error, level) -> None:
    sweep = MagicMock(return_value=SweepResult())
    monkeypatch.setattr(temp_dirs, "sweep_temp_root", sweep)
    monkeypatch.setattr(edition_services, "janitor_settings_config", AsyncMock(side_effect=error))
    monkeypatch.delenv("DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS", raising=False)
    monkeypatch.delenv("JANITOR_TEMP_DIRS_DRY_RUN", raising=False)

    with caplog.at_level(logging.INFO, logger=log.name):
        assert await startup_temp_sweep(MagicMock(), log) == SweepResult()

    records = [r for r in caplog.records if r.name == log.name]
    assert len(records) == 1
    logged_line(records, level, "Temp sweep at startup uses the default window")
    sweep.assert_called_once_with(24 * 3600.0, dry_run=True)


async def test_startup_sweep_honours_the_task_switches(monkeypatch) -> None:
    sweep = MagicMock(return_value=SweepResult())
    monkeypatch.setattr(temp_dirs, "sweep_temp_root", sweep)
    stored = {"dataRetention": {"tasks": {"tempDirs": {"enabled": False}}}}
    config = MagicMock()
    config.get_config = AsyncMock(return_value=stored)
    monkeypatch.setattr(edition_services, "janitor_settings_config", AsyncMock(return_value=config))

    assert await startup_temp_sweep(MagicMock(), log) is None
    sweep.assert_not_called()

    stored["dataRetention"]["tasks"]["tempDirs"] = {"dryRun": True}
    await startup_temp_sweep(MagicMock(), log)
    assert sweep.call_args.kwargs == {"dry_run": True}
