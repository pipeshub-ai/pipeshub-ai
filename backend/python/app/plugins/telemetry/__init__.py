"""The telemetry plug-in: usage metrics and events for the collector, and the ops ``/metrics`` port.

Nothing outside this package imports it; ``app.plugins_manifest`` names it and
``app.plugins.load_plugins`` calls ``plugin.register``. It listens to platform
events (``listeners``) and turns each into the metric observation or event
record its call site used to make. A build without telemetry deletes this
package and its manifest line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app import platform_events
from app.plugins import (
    PROMPT_CACHE_METRICS,
    USAGE_COLLECTION,
    PluginContext,
    ServiceRuntime,
    get_capability,
)

# Provided by the push plug-in (app.plugins.telemetry_push) while it is loaded.
USAGE_PUSH = "usage_push"

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import FastAPI

    from app.plugins.telemetry.collection_setting import CollectionSettingWatcher
    from app.plugins.telemetry.ops_exporter import OpsExporter


class UsageCollection:
    """What ``get_capability("usage_collection")`` answers while this plug-in is loaded."""

    def __init__(self, *, enabled: bool) -> None:
        self.enabled = enabled

    def describe(self) -> str:
        from app.plugins.telemetry.flag import TELEMETRY_COLLECTION_FLAG

        if not self.enabled:
            return f"installed, switched off by {TELEMETRY_COLLECTION_FLAG}; nothing is collected"
        return "installed and on; sent to the collector while the install's metric collection setting allows it"


class TelemetryPlugin:
    name = "telemetry"

    def register(self, ctx: PluginContext) -> None:
        from app.plugins.telemetry import harness_capabilities, listeners
        from app.plugins.telemetry.collection_setting import CollectionSettingWatcher
        from app.plugins.telemetry.flag import telemetry_enabled

        enabled = telemetry_enabled()
        service_name = ctx.service_name
        ctx.provide(USAGE_COLLECTION, UsageCollection(enabled=enabled))
        if enabled:
            ctx.on_app(lambda app: _add_metrics_middleware(app, service_name))
            listeners.subscribe(ctx.on)
            _provide_prompt_cache_metrics(ctx)

        watchers: list[CollectionSettingWatcher] = []

        async def start_watcher(runtime: ServiceRuntime) -> None:
            # The push plug-in's loop applies the stored setting itself.
            if get_capability(USAGE_PUSH) is not None:
                return
            watcher = CollectionSettingWatcher(runtime.config_service, service_name, runtime.logger)
            watchers.append(watcher)
            await watcher.start()  # does nothing when the flag is off

        async def stop_watcher() -> None:
            while watchers:
                await watchers.pop().stop()

        ctx.on_start(start_watcher)
        ctx.on_stop(stop_watcher)
        # Whatever the collection flag says, as before: the harness's ops metrics follow the backend the flag picks.
        harness_capabilities.provide(ctx)
        _OpsExporterWiring(service_name.removesuffix("_service")).attach(ctx)


# The services whose agents make model calls: their senders are matched across workers through the install's Redis.
_PROMPT_CACHE_STORE_SERVICES = frozenset({"query_service", "agent_harness_worker"})


def _prompt_cache_metrics() -> object:
    from app.plugins.telemetry.modules import prompt_cache_metrics

    return prompt_cache_metrics


def _provide_prompt_cache_metrics(ctx: PluginContext) -> None:
    ctx.provide(PROMPT_CACHE_METRICS, _prompt_cache_metrics)
    if ctx.service_name not in _PROMPT_CACHE_STORE_SERVICES:
        return

    async def bind(runtime: ServiceRuntime) -> None:
        from app.plugins.telemetry.modules.prompt_cache_metrics import (
            bind_shared_prefix_store,
        )

        await bind_shared_prefix_store(runtime.config_service, runtime.logger)

    async def close() -> None:
        from app.plugins.telemetry.modules.prompt_cache_metrics import (
            close_shared_prefix_store,
        )

        await close_shared_prefix_store()

    ctx.on_start(bind)
    ctx.on_stop(close)


def _add_metrics_middleware(app: FastAPI, service_name: str) -> None:
    # Imported here: starlette is loaded only by a service that has an ASGI app, never by the sandbox broker.
    from app.plugins.telemetry.middleware import MetricsMiddleware

    app.add_middleware(MetricsMiddleware, service_name=service_name)


class _OpsExporterWiring:
    """Runs the ops exporter for as long as the service's resource governor runs.

    The exporter has its own switch (``PIPESHUB_METRICS_ENABLED``), so it is wired
    whatever the collection flag says. The governor is read from ``app.state``,
    where the service keeps it; an event never carries the object.
    """

    def __init__(self, service: str) -> None:
        self._service = service
        self._app: FastAPI | None = None
        self._exporter: OpsExporter | None = None

    def attach(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        ctx.on_app(self._keep_app)
        ctx.on("resource_governor.started", self._started)
        ctx.on("resource_governor.stopped", self._stopped)
        if not platform_events.is_listening("job.exiting", _publish_counters_at_exit):  # one publish per job, however many hosts
            ctx.on("job.exiting", _publish_counters_at_exit)

    def _keep_app(self, app: FastAPI) -> None:
        self._app = app

    def _started(self, _name: str, _payload: Mapping[str, Any]) -> None:
        from app.plugins.telemetry.ops_exporter import exporter_from_env

        governor = getattr(getattr(self._app, "state", None), "governor", None)
        if governor is None or self._exporter is not None:
            return
        self._exporter = exporter_from_env(governor, self._service)
        if self._exporter is not None:
            self._exporter.start()
            # Subscribed only with the exporter on: the service counts records only while someone listens.
            self._ctx.on("records.indexing_status.counted", _record_status_counted)

    def _stopped(self, _name: str, _payload: Mapping[str, Any]) -> None:
        # Bounded (a join of at most STOP_JOIN_S and one snapshot write), at shutdown only, and
        # what the service did inline at this point: the last snapshot must be folded into the
        # carry before the process leaves.
        exporter, self._exporter = self._exporter, None
        if exporter is not None:
            exporter.stop()


def _publish_counters_at_exit(_name: str, payload: Mapping[str, Any]) -> None:
    # A short-lived job has no exporter: its membership counters go into the container's carry (a no-op with the exporter off).
    from app.plugins.telemetry.ops_exporter import publish_counters_at_exit
    from app.services.vector_db.membership_seq import metrics_snapshot

    publish_counters_at_exit(payload["service"], metrics_snapshot)


def _record_status_counted(_name: str, payload: Mapping[str, Any]) -> None:
    from app.plugins.telemetry.ops_exporter import set_record_status_counts

    counts = payload.get("records_by_status")
    if counts is None:
        set_record_status_counts(None)
    else:
        set_record_status_counts(counts, fresh_until=payload["fresh_until"])


plugin = TelemetryPlugin()
