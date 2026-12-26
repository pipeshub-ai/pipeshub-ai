"""A task that deletes nothing: its saved state shows the janitor is running, and under which lease."""

from __future__ import annotations

from app.services.janitor.task import BatchResult, JanitorContext


class HeartbeatTask:
    name = "heartbeat"
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        beats = int(ctx.cursor.get("beats") or 0) + 1
        return BatchResult(processed=1, cursor={"beats": beats, "lastBeatAt": ctx.now_ms})
