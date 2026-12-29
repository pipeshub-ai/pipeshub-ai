"""The operators' series of custom sources: their rows in the ops exporter's table, and the writer that hands this process's
values (``app.connectors.sources.custom_source.watch``) to whichever process of the container serves the port."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.connectors.sources.custom_source import watch

if TYPE_CHECKING:
    from collections.abc import Callable

#: The closed values of the labels these series add, for ``ops_exporter.CLOSED_LABELS``.
LABELS = {"route": frozenset(watch.ROUTES), "code": watch.CODES}

_started: threading.Thread | None = None


def series(gauge: Callable[..., Any], counter: Callable[..., Any]) -> dict[str, Any]:
    """The rows for ``ops_exporter.SERIES``, built with its own two constructors."""
    routes = {"route": LABELS["route"]}
    by_route = ("route",)
    return {
        watch.UNSENT: gauge((), "max", "Delete events of custom sources not yet taken by the broker (up to 1,000 an org)."),
        watch.NOT_INDEXED_AGE: gauge((), "max", "Age of the oldest item of a custom source that is not indexed."),
        watch.EXPIRED_AGE: gauge((), "max", "Age past its date of the oldest expired row of a custom source."),
        watch.CLOSED_WITHOUT_REASON: gauge((), "max", "Custom sources closed to everybody with no reason stored."),
        watch.CLOSE_FAILED: counter((), "Closings of a custom source that failed, or that could not store their reason."),
        watch.CHANGE_HEAD_AGE: gauge((), "max", "Time the same change has been at the head of a PostgreSQL change log."),
        watch.REMOVED["uploads"]: counter((), "Uploaded files clean-up removed."),
        watch.REMOVED["rows"]: counter((), "Expired rows clean-up removed."),
        watch.FILTER_REFUSED: counter((), "Searches a store refused because their filter listed too much."),
        watch.REQUESTS: counter(by_route, "Push API requests.", allowed=routes),
        watch.REQUEST_SECONDS: counter(by_route, "Time spent on push API requests.", allowed=routes),
        watch.IN_WORK: gauge(by_route, "sum", "Push API requests in work.", allowed=routes),
        watch.PLACE_WAIT_SECONDS: counter(by_route, "Time spent waiting for a place.", allowed=routes),
        watch.COMMITS: counter((), "Writing transactions of custom sources."),
        watch.COMMIT_SECONDS: counter((), "Time spent in writing transactions."),
        watch.RETRIES: counter((), "Writing transactions tried again."),
        watch.REFUSALS: counter(("code",), "Refused requests and entries.", allowed={"code": LABELS["code"]}),
    }


def publish(service: str, *, interval: float = 5.0) -> threading.Thread | None:
    """With ``PIPESHUB_METRICS_ENABLED``, write this process's values every ``interval`` seconds."""
    global _started  # noqa: PLW0603 - one writer per process
    if os.environ.get("PIPESHUB_METRICS_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    if _started is not None:
        return _started
    from app.plugins.telemetry.ops_exporter import DEFAULT_RUN_DIR, SnapshotWriter

    writer = SnapshotWriter(
        Path(os.environ.get("PIPESHUB_RUN_DIR", DEFAULT_RUN_DIR)), service, lambda: ({}, watch.metrics_snapshot()))

    def run() -> None:
        while True:
            writer.write()      # never raises
            time.sleep(interval)

    _started = threading.Thread(target=run, name="custom-source-metrics", daemon=True)
    _started.start()
    return _started
