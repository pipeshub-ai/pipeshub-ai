"""Keeps this service's metric collection gauge and consent in step with the install's stored setting.

The push plug-in (``app.plugins.telemetry_push``) does this as part of its loop. A build without it runs this
watcher instead, so what the registry carries does not depend on how it is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from app.core.org_context import spawn_detached
from app.edition import COLLECTION_NEEDS_CONSENT, METRICS_CONSENT_DEFAULT
from app.plugins.telemetry.backend import METRICS_BACKEND
from app.plugins.telemetry.event_buffer import event_buffer
from app.plugins.telemetry.flag import set_collection_consent, telemetry_enabled
from app.plugins.telemetry.modules.collection_metrics import (
    set_metric_collection_enabled,
)
from app.utils.logging_fields import log_once
from app.utils.request_context import new_system_root, reset_context, set_context

# Shared config key: Node's `configPaths.metricsCollection`.
METRICS_CONFIG_KEY = "/services/metricsCollection"
DEFAULT_INTERVAL_MS = 300000
# Where recording waits for consent, switching it off must take effect promptly.
CONSENT_POLL_INTERVAL_S = 5
FAILURE_LOG_REPEAT_S = 3600


def _as_dict(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _as_bool(value: object, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _interval_s(raw_value: object) -> float:
    try:
        ms = float(str(raw_value).strip())
    except (TypeError, ValueError):
        ms = float(DEFAULT_INTERVAL_MS)
    return (ms if ms > 0 else float(DEFAULT_INTERVAL_MS)) / 1000


async def apply_stored_setting(config_service: Any, service_name: str) -> float:  # noqa: ANN401 - the service's own
    """Reads the setting once and applies it. Returns how long to wait before the next read."""
    # A failed read raises and keeps the last applied setting: an outage is not the edition default.
    raw = _as_dict(await config_service.get_config(METRICS_CONFIG_KEY, default={}, raise_on_error=True))
    enabled = _as_bool(raw.get("enableMetricCollection"), default=METRICS_CONSENT_DEFAULT)
    if COLLECTION_NEEDS_CONSENT and not enabled:
        # Switched off: what was gathered before must never be sent later.
        event_buffer.switch_off()
        METRICS_BACKEND.reset()
        return CONSENT_POLL_INTERVAL_S
    set_collection_consent(enabled)
    # After the consent: the write is dropped while consent is off.
    set_metric_collection_enabled(service_name, enabled)
    return CONSENT_POLL_INTERVAL_S if COLLECTION_NEEDS_CONSENT else _interval_s(raw.get("pushIntervalMs"))


class CollectionSettingWatcher:
    def __init__(self, config_service: Any, service_name: str, logger: Any) -> None:  # noqa: ANN401
        self._config_service = config_service
        self._service_name = service_name
        self._logger = logger
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if telemetry_enabled() and (self._task is None or self._task.done()):
            self._task = spawn_detached(self._run())

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def _run(self) -> None:
        while True:
            sleep_s = float(CONSENT_POLL_INTERVAL_S)
            token = set_context(new_system_root())
            try:
                sleep_s = await apply_stored_setting(self._config_service, self._service_name)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                quiet = not log_once(f"telemetry.collection_setting:failed:{type(e).__name__}", FAILURE_LOG_REPEAT_S)
                # Imported here: at module import it would load the HTTP stack into the sandbox broker.
                from app.utils import error_class

                error_class.log_failure(
                    self._logger, "telemetry.collection_setting.read_failed", e,
                    level=logging.DEBUG if quiet else None, include_error_text=False,
                )
            finally:
                reset_context(token)
            await asyncio.sleep(sleep_s)
