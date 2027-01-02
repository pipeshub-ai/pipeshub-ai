"""``dataRetention`` in the platform settings: windows, counts and per-task switches.

The defaults and bounds here are the same as Node's ``src/libs/janitor/data-retention.ts``;
``tests/unit/services/janitor/test_janitor_settings.py`` keeps the two equal.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.config.configuration_service import ConfigurationService

SETTINGS_FIELD = "dataRetention"
HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS

DATA_RETENTION_DEFAULTS: dict[str, int] = {
    "softDeleteGraceDays": 30,
    "userActivitiesDays": 180,
    "mailLogDays": 90,
    "docstoreChangesDays": 14,
    "expiredAuthArtifactsDays": 30,
    "abandonedUploadHours": 24,
    "feedbackAttachmentDays": 90,
    "fileVersionsKeep": 10,
    "orphanGraphNodeMinAgeDays": 7,
    "tempDirMaxAgeHours": 24,
    "skillCandidateMaxAgeDays": 90,
    "chatRetentionDays": 365,
}

# Floors keep a typo from emptying a store: userActivitiesDays stays above the 30-day refresh token lifetime,
# docstoreChangesDays above a rollback follower's window.
BOUNDS: dict[str, tuple[int, int]] = {
    "softDeleteGraceDays": (1, 3650),
    "userActivitiesDays": (31, 3650),
    "mailLogDays": (1, 3650),
    "docstoreChangesDays": (7, 3650),
    "expiredAuthArtifactsDays": (1, 3650),
    "abandonedUploadHours": (1, 8760),
    "feedbackAttachmentDays": (1, 3650),
    "fileVersionsKeep": (1, 1000),
    "orphanGraphNodeMinAgeDays": (1, 365),
    "tempDirMaxAgeHours": (1, 720),
    "skillCandidateMaxAgeDays": (1, 3650),
    "chatRetentionDays": (7, 3650),
}

COUNT_KEYS = frozenset({"fileVersionsKeep"})
TASK_NAME = re.compile(r"^[a-z][A-Za-z0-9]{1,63}$")

# Age keys a build adds beyond the shared ones: key -> (default, low, high), read from ``extra``.
_EXTRA_AGE_KEYS: dict[str, tuple[int, int, int]] = {}


class JanitorNotSetUpError(Exception):
    """Raised while reading the settings when no organisation exists yet: the runner skips quietly, not as an error."""


def register_age_key(key: str, *, default: int, low: int, high: int) -> None:
    """Let ``age_ms`` resolve an age key that is not one of the shared ones (``...Days`` or ``...Hours``)."""
    if key in DATA_RETENTION_DEFAULTS or not key.endswith(("Days", "Hours")):
        raise ValueError(f"not an extra age key: {key}")
    _EXTRA_AGE_KEYS[key] = (default, low, high)


def upper_snake(name: str) -> str:
    """``userActivities`` -> ``USER_ACTIVITIES``."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).upper()


def _unit_ms(key: str) -> int:
    if key.endswith("Days"):
        return DAY_MS
    if key.endswith("Hours"):
        return HOUR_MS
    raise ValueError(f"not an age key: {key}")


def override_env_name(key: str) -> str:
    """``tempDirMaxAgeHours`` -> ``DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS``."""
    base = re.sub(r"(Days|Hours)$", "", key)
    return f"DATA_RETENTION_{upper_snake(base)}_SECONDS"


def env_seconds(name: str, env: Mapping[str, str] = os.environ) -> float | None:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def env_bool(name: str, env: Mapping[str, str] = os.environ) -> bool | None:
    raw = (env.get(name) or "").strip().lower()
    if raw in ("true", "1", "yes"):
        return True
    if raw in ("false", "0", "no"):
        return False
    return None


def bounded_int(raw: object, default: int, low: int, high: int) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, float) and not raw.is_integer():
        return default
    try:
        return min(high, max(low, int(raw)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _age_ms(key: str, raw: object, default: int, low: int, high: int, env: Mapping[str, str]) -> int:
    # The override bypasses the floor on purpose: it is how a test shortens a window to seconds.
    seconds = env_seconds(override_env_name(key), env)
    if seconds is not None:
        return int(seconds * 1000)
    return bounded_int(raw, default, low, high) * _unit_ms(key)


@dataclass(frozen=True)
class TaskSettings:
    enabled: bool
    dry_run: bool


@dataclass(frozen=True)
class RetentionSettings:
    values_ms: Mapping[str, int]
    counts: Mapping[str, int]
    tasks: Mapping[str, Mapping[str, bool]]
    extra: Mapping[str, Any]
    env: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_config(cls, raw: object, env: Mapping[str, str] = os.environ) -> RetentionSettings:
        raw = raw if isinstance(raw, dict) else {}
        values_ms: dict[str, int] = {}
        counts: dict[str, int] = {}
        for key, default in DATA_RETENTION_DEFAULTS.items():
            low, high = BOUNDS[key]
            if key in COUNT_KEYS:
                counts[key] = bounded_int(raw.get(key), default, low, high)
            else:
                values_ms[key] = _age_ms(key, raw.get(key), default, low, high, env)
        tasks: dict[str, dict[str, bool]] = {}
        stored_tasks = raw.get("tasks")
        if isinstance(stored_tasks, dict):
            for name, switches in stored_tasks.items():
                if not isinstance(name, str) or not isinstance(switches, dict):
                    continue
                tasks[name] = {
                    k: v
                    for k, v in switches.items()
                    if k in ("enabled", "dryRun", "includePreexisting", "legacyStubUsers") and isinstance(v, bool)
                }
        extra = {k: v for k, v in raw.items() if k not in DATA_RETENTION_DEFAULTS and k != "tasks"}
        return cls(values_ms=values_ms, counts=counts, tasks=tasks, extra=extra, env=dict(env))

    def age_ms(self, key: str) -> int:
        """The window for ``key`` in ms; ``KeyError`` for a key nobody declared, so a typo fails the task instead of reading 0."""
        if key in self.values_ms:
            return self.values_ms[key]
        if key in _EXTRA_AGE_KEYS:
            default, low, high = _EXTRA_AGE_KEYS[key]
            return _age_ms(key, self.extra.get(key), default, low, high, self.env)
        raise KeyError(key)

    def count(self, key: str) -> int:
        return self.counts[key]

    def task(self, name: str, *, default_enabled: bool, default_dry_run: bool) -> TaskSettings:
        stored = self.tasks.get(name) or {}
        enabled = stored.get("enabled", default_enabled)
        dry_run = stored.get("dryRun", default_dry_run)
        forced = env_bool(f"JANITOR_{upper_snake(name)}_DRY_RUN", self.env)
        return TaskSettings(enabled=enabled, dry_run=dry_run if forced is None else forced)

    def include_preexisting(self, name: str) -> bool:
        return bool((self.tasks.get(name) or {}).get("includePreexisting", False))


async def load_retention_settings(config_service: ConfigurationService) -> RetentionSettings:
    """Reads PLATFORM_SETTINGS_KEY with raise_on_error=True; a failed read raises (the tick is skipped, nothing is deleted)."""
    stored = await config_service.get_config(PLATFORM_SETTINGS_KEY, default={}, use_cache=False, raise_on_error=True)
    if stored is None:
        stored = {}
    if not isinstance(stored, dict):
        raise ValueError("the platform settings are not an object")
    return RetentionSettings.from_config(stored.get(SETTINGS_FIELD))
