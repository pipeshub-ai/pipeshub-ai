"""Janitor runs and the items its tasks handled.

No per-org labels, like ``soft_delete_metrics``: the label set stays bounded however many orgs an install serves.
"""

from app.plugins.telemetry.backend import METRICS_BACKEND

JANITOR_RUNS = METRICS_BACKEND.counter(
    "pipeshub_janitor_runs_total",
    "Janitor task ticks, by how they ended",
    ["task", "outcome"],
)

JANITOR_ITEMS = METRICS_BACKEND.counter(
    "pipeshub_janitor_items_total",
    "Items a janitor task handled, by result; deleted counts would-deletes in dry-run",
    ["task", "result", "dry_run"],
)

JANITOR_BATCH_SECONDS = METRICS_BACKEND.histogram(
    "pipeshub_janitor_batch_seconds",
    "Wall-clock time of one janitor batch",
    ["task"],
    buckets=(0.05, 0.25, 1.0, 5.0, 15.0, 60.0, 300.0),
)

JANITOR_BACKLOG = METRICS_BACKEND.gauge(
    "pipeshub_janitor_backlog",
    "Items a janitor task reported still waiting",
    ["task"],
)


def record_janitor_run(task: str, outcome: str) -> None:
    JANITOR_RUNS.inc(task, outcome)


def record_janitor_items(task: str, result: str, n: int, *, dry_run: bool) -> None:
    if n > 0:
        JANITOR_ITEMS.inc(task, result, "true" if dry_run else "false", value=n)


def observe_janitor_batch(task: str, seconds: float) -> None:
    JANITOR_BATCH_SECONDS.observe(task, value=seconds)


def set_janitor_backlog(task: str, n: int) -> None:
    JANITOR_BACKLOG.set(task, value=n)
