"""Background task that pushes this service's metrics to the collector gateway."""

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from app.core.org_context import spawn_detached
from app.edition import COLLECTION_NEEDS_CONSENT
from app.telemetry.backend import LOCAL_ONLY_PREFIXES, METRICS_BACKEND
from app.telemetry.event_buffer import event_buffer
from app.telemetry.flag import (
    TELEMETRY_COLLECTION_FLAG,
    set_collection_consent,
    telemetry_enabled,
)
from app.telemetry.modules.collection_metrics import set_metric_collection_enabled
from app.utils import error_class
from app.utils.logging_fields import log_event, log_once
from app.utils.request_context import (
    HEADER_REQUEST_ID,
    get_context,
    new_system_root,
    reset_context,
    set_context,
)

SCHEMA_VERSION = 1

# Shared config key — mirrors Node's `configPaths.metricsCollection`.
METRICS_CONFIG_KEY = "/services/metricsCollection"

PUSH_TIMEOUT_S = 10
METRICS_VERSION = "2"

REQUIRED_CONFIG_FIELDS = (
    "serverUrl",
    "installId",
    "apiKey",
    "appVersion",
    "pushIntervalMs",
    "enableMetricCollection",
)

DEFAULT_PUSH_INTERVAL_MS = 300000
CONFIG_POLL_INTERVAL_S = 5
# A collector outage fails every tick in every worker: one WARNING per kind per hour, DEBUG between.
FAILURE_LOG_REPEAT_S = 3600

def _as_dict(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _as_bool(value: object, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _interval_s(raw_value: object) -> float:
    try:
        ms = float(str(raw_value).strip())
    except (TypeError, ValueError):
        ms = float(DEFAULT_PUSH_INTERVAL_MS)
    if ms <= 0:
        ms = float(DEFAULT_PUSH_INTERVAL_MS)
    return ms / 1000


# Every uvicorn worker runs its own pusher, but `instanceId` is installation-wide and
# `service` is a constant, so without this the collector receives N conflicting
# registries under one identity and cannot tell them apart.
_PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def without_local_only(metrics_text: str) -> str:
    """The exposition text without the families that stay on the install (``LOCAL_ONLY_PREFIXES``)."""
    kept = []
    for line in metrics_text.splitlines(keepends=True):
        words = line.split()
        name = words[2] if line.startswith("#") and len(words) > 2 else line.split("{", 1)[0].split(" ", 1)[0]
        if not name.startswith(LOCAL_ONLY_PREFIXES):
            kept.append(line)
    return "".join(kept)


class MetricsPusher:
    """Periodically serializes the registry and POSTs it to the gateway."""

    def __init__(self, config_service, service_name: str, logger) -> None:
        self._config_service = config_service
        self._service_name = service_name
        self._logger = logger
        self._task: Optional[asyncio.Task] = None
        self._waiting_for_config_logged = False

    async def start(self) -> None:
        if not telemetry_enabled():
            self._log_with_context(
                f"Telemetry disabled ({TELEMETRY_COLLECTION_FLAG} is not 'true'); "
                f"pusher for '{self._service_name}' will not start"
            )
            return
        if self._task is None or self._task.done():
            self._task = spawn_detached(self._run())
            self._log_with_context(
                f"📈 Telemetry pusher started for '{self._service_name}'"
            )

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._log_with_context("📉 Telemetry pusher stopped")

    def _log_with_context(self, message: str) -> None:
        if get_context() is not None:
            self._logger.info(message)
            return
        token = set_context(new_system_root())
        try:
            self._logger.info(message)
        finally:
            reset_context(token)

    async def _run(self) -> None:
        # Where recording waits for the admin's switch, the switch is read every few seconds so that switching it off
        # takes effect promptly, and the push still waits for its own interval. Otherwise the loop sleeps from one
        # push to the next.
        next_push: float = 0.0
        while True:
            sleep_s = float(CONFIG_POLL_INTERVAL_S)
            token = set_context(new_system_root())
            try:
                cfg = await self._load_config()
                if cfg is None:
                    if not self._waiting_for_config_logged:
                        self._waiting_for_config_logged = True
                        self._logger.info(
                            "Telemetry deferred: waiting for the Node service "
                            "to publish the metrics config"
                        )
                else:
                    self._waiting_for_config_logged = False
                    if not COLLECTION_NEEDS_CONSENT:
                        sleep_s = cfg["interval_s"]
                    if not cfg["enabled"]:
                        set_collection_consent(False)
                        if COLLECTION_NEEDS_CONSENT:
                            # Switched off: what was gathered before must never be sent later.
                            event_buffer.switch_off()
                            METRICS_BACKEND.reset()
                        else:
                            # Reflect current consent locally (not pushed while off).
                            set_metric_collection_enabled(self._service_name, False)
                        next_push = 0.0
                    else:
                        set_collection_consent(True)
                        # After the consent: the write is dropped while recording waits for it.
                        set_metric_collection_enabled(self._service_name, True)
                        now = time.monotonic()
                        if not COLLECTION_NEEDS_CONSENT or now >= next_push:
                            next_push = now + cfg["interval_s"]
                            await self._push(cfg)
                            await self._ship_events(cfg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                quiet = not log_once(f"telemetry.pusher:failed:{type(e).__name__}", FAILURE_LOG_REPEAT_S)
                # No error text: an HTTP client's or the config store's message can quote what the remote sent.
                error_class.log_failure(
                    self._logger, "telemetry.push.failed", e,
                    level=logging.DEBUG if quiet else None, include_error_text=False,
                )
            finally:
                reset_context(token)
            await asyncio.sleep(sleep_s)

    async def _load_config(self) -> Optional[dict]:
        raw = _as_dict(await self._config_service.get_config(METRICS_CONFIG_KEY, default={}))
        if any(raw.get(field) in (None, "") for field in REQUIRED_CONFIG_FIELDS):
            return None
        return {
            "url": raw["serverUrl"],
            "token": raw["apiKey"],
            "interval_s": _interval_s(raw["pushIntervalMs"]),
            "enabled": _as_bool(raw["enableMetricCollection"]),
            "install_id": raw["installId"],
            # Node owns appVersion; every service reports the same value.
            "version": raw["appVersion"],
        }

    def _has_samples(self, metrics_text: str) -> bool:
        return any(
            line.strip() and not line.strip().startswith("#")
            for line in metrics_text.splitlines()
        )

    async def _push(self, cfg: dict) -> None:
        metrics_text = without_local_only(METRICS_BACKEND.serialize())
        if not self._has_samples(metrics_text):
            return
        payload = {
            "metrics": metrics_text,
            "instanceId": cfg["install_id"],
            "processId": _PROCESS_ID,
            "version": cfg["version"],
            "metricsVersion": METRICS_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        headers = self._headers(cfg)
        timeout = aiohttp.ClientTimeout(total=PUSH_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(cfg["url"], json=payload, headers=headers) as resp:
                if resp.status == 413:
                    # The registry only grows, so a 413 would otherwise recur until restart.
                    self._log_rejected("telemetry.metrics_push.rejected", resp, registry_reset=True)
                    METRICS_BACKEND.reset()
                elif resp.status >= 400:
                    # Nothing to retry: the registry is cumulative, so the next tick sends these values again.
                    self._log_rejected("telemetry.metrics_push.rejected", resp)
                else:
                    self._logger.debug("telemetry.metrics_push.ok")

    def _log_rejected(self, event: str, resp: aiohttp.ClientResponse, **fields: object) -> None:
        # Status and content type only: the body is the remote's text (a proxy's HTML error page), never logged.
        cls = error_class.classify_error(resp.status)
        loud = log_once(f"telemetry.pusher:{event}:{resp.status}", FAILURE_LOG_REPEAT_S)
        log_event(
            self._logger, event, level=error_class.level_for(cls) if loud else logging.DEBUG,
            status=resp.status, content_type=resp.content_type, error_class=cls, outcome="failure", **fields,
        )

    @staticmethod
    def _headers(cfg: dict) -> dict:
        ctx = get_context()
        headers = {
            HEADER_REQUEST_ID: ctx.root_id if ctx else new_system_root(),
            "X-Metrics-Version": METRICS_VERSION,
        }
        if cfg["token"]:
            headers["Authorization"] = f"Bearer {cfg['token']}"
        return headers

    @staticmethod
    def _collector_url(metrics_url: str, suffix: str) -> str:
        # The events endpoint sits alongside metrics on the collector host.
        if "collect-metrics" in metrics_url:
            return metrics_url.replace("collect-metrics", suffix)
        parts = urlsplit(metrics_url)
        return urlunsplit((parts.scheme, parts.netloc, f"/{suffix}", "", ""))

    async def _ship_events(self, cfg: dict) -> None:
        events = event_buffer.drain()
        if not events:
            return
        payload = {
            "instanceId": cfg["install_id"],
            "processId": _PROCESS_ID,
            "service": self._service_name,
            "version": cfg["version"],
            "metricsVersion": METRICS_VERSION,
            "schemaVersion": SCHEMA_VERSION,
            "events": events,
        }
        headers = self._headers(cfg)
        url = self._collector_url(cfg["url"], "collect-events")
        timeout = aiohttp.ClientTimeout(total=PUSH_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status >= 400:
                    # The buffer was drained before the post: these events are not sent again.
                    self._log_rejected("telemetry.events_push.rejected", resp, events_dropped=len(events))
