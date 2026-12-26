"""dataRetention: defaults, bounds, env overrides, per-task switches, and the twin of Node's defaults."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from app.services.janitor import settings as settings_module
from app.services.janitor.settings import (
    BOUNDS,
    DATA_RETENTION_DEFAULTS,
    DAY_MS,
    HOUR_MS,
    RetentionSettings,
    load_retention_settings,
    override_env_name,
    register_age_key,
    upper_snake,
)

NODE_FILE = Path(__file__).parents[5] / "nodejs/apps/src/libs/janitor/data-retention.ts"


def test_defaults_when_missing() -> None:
    s = RetentionSettings.from_config(None, env={})
    assert s.age_ms("userActivitiesDays") == 180 * DAY_MS
    assert s.age_ms("abandonedUploadHours") == 24 * HOUR_MS
    assert s.count("fileVersionsKeep") == 10
    assert s.tasks == {}


def test_bounds_clamp_and_floor() -> None:
    assert RetentionSettings.from_config({"userActivitiesDays": 1}, env={}).age_ms("userActivitiesDays") == 31 * DAY_MS
    assert RetentionSettings.from_config({"userActivitiesDays": 99999}, env={}).age_ms("userActivitiesDays") == 3650 * DAY_MS
    assert RetentionSettings.from_config({"userActivitiesDays": "abc"}, env={}).age_ms("userActivitiesDays") == 180 * DAY_MS
    assert RetentionSettings.from_config({"userActivitiesDays": True}, env={}).age_ms("userActivitiesDays") == 180 * DAY_MS
    assert RetentionSettings.from_config({"userActivitiesDays": 40.5}, env={}).age_ms("userActivitiesDays") == 180 * DAY_MS
    assert RetentionSettings.from_config({"fileVersionsKeep": 0}, env={}).count("fileVersionsKeep") == 1


def test_env_override_seconds_bypasses_floor() -> None:
    s = RetentionSettings.from_config({}, env={"DATA_RETENTION_USER_ACTIVITIES_SECONDS": "5"})
    assert s.age_ms("userActivitiesDays") == 5000
    s = RetentionSettings.from_config({}, env={"DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS": "60"})
    assert s.age_ms("tempDirMaxAgeHours") == 60_000
    assert override_env_name("softDeleteGraceDays") == "DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS"
    assert override_env_name("orphanGraphNodeMinAgeDays") == "DATA_RETENTION_ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS"


def test_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        RetentionSettings.from_config(None, env={}).age_ms("nope")


def test_extra_keys_are_kept_and_resolved_once_registered(monkeypatch) -> None:
    monkeypatch.setattr(settings_module, "_EXTRA_AGE_KEYS", {})
    s = RetentionSettings.from_config({"someLedgerDays": 50}, env={})
    assert s.extra == {"someLedgerDays": 50}
    with pytest.raises(KeyError):
        s.age_ms("someLedgerDays")
    register_age_key("someLedgerDays", default=400, low=30, high=3650)
    assert s.age_ms("someLedgerDays") == 50 * DAY_MS
    assert RetentionSettings.from_config({"someLedgerDays": 2}, env={}).age_ms("someLedgerDays") == 30 * DAY_MS
    assert RetentionSettings.from_config({}, env={}).age_ms("someLedgerDays") == 400 * DAY_MS
    assert RetentionSettings.from_config({}, env={"DATA_RETENTION_SOME_LEDGER_SECONDS": "7"}).age_ms("someLedgerDays") == 7000
    with pytest.raises(ValueError):
        register_age_key("userActivitiesDays", default=1, low=1, high=2)


def test_task_settings_defaults_and_override() -> None:
    s = RetentionSettings.from_config({}, env={})
    assert s.task("x", default_enabled=True, default_dry_run=True).dry_run is True
    s = RetentionSettings.from_config({"tasks": {"x": {"dryRun": False}}}, env={})
    assert s.task("x", default_enabled=True, default_dry_run=True).dry_run is False
    s = RetentionSettings.from_config({"tasks": {"x": {"dryRun": False, "enabled": False}}}, env={"JANITOR_X_DRY_RUN": "true"})
    switches = s.task("x", default_enabled=True, default_dry_run=False)
    assert switches.dry_run is True and switches.enabled is False
    s = RetentionSettings.from_config({"tasks": {"userActivities": {"dryRun": True}}}, env={"JANITOR_USER_ACTIVITIES_DRY_RUN": "false"})
    assert s.task("userActivities", default_enabled=True, default_dry_run=True).dry_run is False


def test_task_switches_ignore_non_booleans() -> None:
    s = RetentionSettings.from_config({"tasks": {"x": {"enabled": "no", "dryRun": 0}, "y": "bad"}}, env={})
    assert s.task("x", default_enabled=True, default_dry_run=True) == settings_module.TaskSettings(True, True)
    assert "y" not in s.tasks


def test_upper_snake() -> None:
    assert upper_snake("userActivities") == "USER_ACTIVITIES"
    assert upper_snake("heartbeat") == "HEARTBEAT"
    assert upper_snake("ttlSweep") == "TTL_SWEEP"


def _node_object(name: str) -> str:
    match = re.search(rf"export const {name}[^=]*=\s*\{{(.*?)\}}", NODE_FILE.read_text(encoding="utf-8"), re.S)
    assert match is not None, f"{name} not found in {NODE_FILE}"
    return match.group(1)


def test_defaults_match_node() -> None:
    defaults = dict(re.findall(r"(\w+):\s*(\d+)", _node_object("DATA_RETENTION_DEFAULTS")))
    assert {k: int(v) for k, v in defaults.items()} == DATA_RETENTION_DEFAULTS
    bounds = {k: (int(lo), int(hi)) for k, lo, hi in re.findall(r"(\w+):\s*\[\s*(\d+),\s*(\d+)\s*\]", _node_object("DATA_RETENTION_BOUNDS"))}
    assert bounds == BOUNDS


async def test_load_settings_fails_closed() -> None:
    config = AsyncMock()
    config.get_config.side_effect = RuntimeError("store down")
    with pytest.raises(RuntimeError):
        await load_retention_settings(config)
    config.get_config.assert_awaited_with(PLATFORM_SETTINGS_KEY, default={}, use_cache=False, raise_on_error=True)


async def test_load_settings_rejects_a_value_that_is_not_an_object() -> None:
    config = AsyncMock()
    config.get_config.return_value = "not json"
    with pytest.raises(ValueError):
        await load_retention_settings(config)


async def test_load_settings_reads_data_retention() -> None:
    config = AsyncMock()
    config.get_config.return_value = {"featureFlags": {}, "dataRetention": {"mailLogDays": 10}}
    assert (await load_retention_settings(config)).age_ms("mailLogDays") == 10 * DAY_MS
    config.get_config.return_value = None
    assert (await load_retention_settings(config)).age_ms("mailLogDays") == 90 * DAY_MS
