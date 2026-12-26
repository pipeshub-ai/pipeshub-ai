"""The usage push plug-in: sends what the telemetry plug-in collects to the collector over HTTP.

Built only together with ``app.plugins.telemetry``, which it reads from. Its loop (``pusher``) also applies the
install's stored collection setting; a build without this plug-in collects the same data, applies the setting
through ``app.plugins.telemetry.collection_setting``, and pushes nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.plugins.telemetry import USAGE_PUSH

if TYPE_CHECKING:
    from app.plugins import PluginContext, ServiceRuntime
    from app.plugins.telemetry_push.pusher import MetricsPusher


class TelemetryPushPlugin:
    name = "telemetry_push"

    def register(self, ctx: PluginContext) -> None:
        from app.plugins.telemetry_push.pusher import MetricsPusher

        service_name = ctx.service_name
        ctx.provide(USAGE_PUSH, MetricsPusher)
        pushers: list[MetricsPusher] = []

        async def start_pusher(runtime: ServiceRuntime) -> None:
            pusher = MetricsPusher(runtime.config_service, service_name, runtime.logger)
            pushers.append(pusher)
            await pusher.start()  # logs and does nothing when the flag is off

        async def stop_pusher() -> None:
            while pushers:
                await pushers.pop().stop()

        ctx.on_start(start_pusher)
        ctx.on_stop(stop_pusher)


plugin = TelemetryPushPlugin()
