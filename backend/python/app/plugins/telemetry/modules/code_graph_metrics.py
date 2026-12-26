"""Code-graph edge builds (outcomes, duration, what they resolved, the backlog) and tool calls.

No per-org or per-repo labels, like ``scheduling_metrics``: the label set stays
bounded however many repos an install indexes. Which repo is affected is in the
build logs and on GET /repos.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.plugins.telemetry.backend import METRICS_BACKEND

if TYPE_CHECKING:
    from collections.abc import Mapping

BUILDS = METRICS_BACKEND.counter(
    "pipeshub_code_graph_builds_total",
    "Edge builds by how they settled: ready, waiting_on_indexing, partial, waiting_on_memory, deferred_disk, error "
    "(retried with backoff, or failed for good) or lease_lost",
    ["outcome"],
)

BUILD_DURATION = METRICS_BACKEND.histogram(
    "pipeshub_code_graph_build_duration_seconds",
    "Wall-clock time of an edge build that ran to the end",
    ["mode"],
    buckets=(0.5, 2.0, 10.0, 30.0, 60.0, 300.0, 900.0, 1800.0, 3600.0),
)

EDGES_WRITTEN = METRICS_BACKEND.counter(
    "pipeshub_code_graph_edges_written_total",
    "Edges written by edge builds, by relation",
    ["relation"],
)

REFERENCES = METRICS_BACKEND.counter(
    "pipeshub_code_graph_references_total",
    "References a build could not bind: external (stdlib, packages), unresolved, "
    "or ambiguous and skipped rather than guessed",
    ["result"],
)

EVENTS = METRICS_BACKEND.counter(
    "pipeshub_code_graph_events_total",
    "files_without_facts: files a build kept old edges for (stored facts unreadable); "
    "busy_request: requests left to a build already running; "
    "reconciler_start: owed builds the reconciler started",
    ["event"],
)

# A backlog that only grows means builds are failing or never started.
OWED_BUILDS = METRICS_BACKEND.gauge(
    "pipeshub_code_graph_owed_builds",
    "Repos owed a build at the last reconciler sweep, due now or backing off",
    ["state"],
)

TOOL_CALLS = METRICS_BACKEND.counter(
    "pipeshub_code_graph_tool_calls_total",
    "Calls that reach a code-graph tool, from in-product agents and from MCP (every "
    "pipeshub_code_* tool but pipeshub_code_repos), by tool and outcome (ok, or error: refused "
    "arguments, a failed lookup or an exception). A request refused before it reaches a tool "
    "(an unknown or unreadable repo, invalid MCP input) is not counted here",
    ["tool", "outcome"],
)


def record_tool_call(tool: str, *, ok: bool) -> None:
    TOOL_CALLS.inc(tool, "ok" if ok else "error")


def record_build(
    outcome: str,
    mode: str | None = None,
    duration_seconds: float | None = None,
    edges_by_relation: Mapping[str, int] | None = None,
    external_references: int = 0,
    unresolved_references: int = 0,
    ambiguous_references: int = 0,
    files_without_facts: int = 0,
) -> None:
    """How an edge build settled; the rest only for a build that ran to the end."""
    BUILDS.inc(outcome)
    if mode and duration_seconds is not None:
        BUILD_DURATION.observe(mode, value=duration_seconds)
    for relation, count in (edges_by_relation or {}).items():
        EDGES_WRITTEN.inc(relation, value=count)
    for name, count in (("external", external_references), ("unresolved", unresolved_references),
                        ("ambiguous_skipped", ambiguous_references)):
        if count:
            REFERENCES.inc(name, value=count)
    if files_without_facts:
        EVENTS.inc("files_without_facts", value=files_without_facts)


def record_busy_request() -> None:
    EVENTS.inc("busy_request")


def record_reconcile_sweep(due: int, waiting: int, started: int) -> None:
    OWED_BUILDS.set("due", value=due)
    OWED_BUILDS.set("waiting", value=waiting)
    if started:
        EVENTS.inc("reconciler_start", value=started)
