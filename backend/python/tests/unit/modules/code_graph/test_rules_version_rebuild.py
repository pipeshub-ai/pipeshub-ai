"""CG02: an EDGE_RULES_VERSION bump reaches repos that do not change.

A repo whose last full build ran under other edge rules is owed a full rebuild by the reconciler's sweep (started
within the sweep's cap), and is reported ``stale`` until it runs.
"""
import logging
from typing import NoReturn
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.code_graph import edge_build_reconciler
from app.modules.code_graph.build_state import (
    BuildState,
    BuildStateStore,
    GraphStatus,
    graph_status,
    sync_point_key_for,
)
from app.modules.code_graph.version import EDGE_RULES_VERSION
from tests.support.graph_read_errors import SENTINELS, unmarked
from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.modules.code_graph.sync_point_fakes import FakeSyncPoints

DAY_MS = 24 * 3600 * 1000
WEEK_S = 7 * 24 * 3600
NOW_MS = 100 * DAY_MS     # fake clock: no test reads the wall clock
OLD_RULES = "2026.10.20"
_y, _m, _d = EDGE_RULES_VERSION.split(".")
OTHER_STAMPS = {   # Q1 compares for equality: any other stamp is owed, including ones a string order gets wrong
    "newer": f"{int(_y) + 1}.1.1",                  # a newer replica's stamp in a rolling upgrade
    "same-month": f"{_y}.{_m}.{int(_d) + 1}",       # differs only in the day
    "not-zero-padded": f"{_y}.9.30",                # older, but sorts after a two-digit month as a string
}


def _points(rows: dict[str, dict]) -> FakeSyncPoints:
    points = FakeSyncPoints()
    for key, extra in rows.items():
        points.points[sync_point_key_for(key)] = {
            "syncPointKey": sync_point_key_for(key), "orgId": "org-1", "connectorId": "c-1",
            "syncDataPointType": "codeEdgeBuild", "edgeBuildStatus": "ready", **extra,
        }
    return points


def _built(version: str | None, *, full_ago_ms: int = DAY_MS, **extra) -> dict:
    """A quiet repo: built, nothing owed, its last full build recent (the weekly rebuild is not due)."""
    row = {"lastEdgeBuildAt": NOW_MS - full_ago_ms, "lastFullEdgeBuildAt": NOW_MS - full_ago_ms,
           "edgeBuildPending": False, **extra}
    if version is not None:
        row["edgeBuildVersion"] = version
    return row


def _owed(points: FakeSyncPoints, key: str) -> bool:
    return bool(points.points[sync_point_key_for(key)].get("edgeBuildFullRequestId"))


@pytest.mark.asyncio
async def test_a_quiet_repo_built_under_other_rules_is_owed_a_full_rebuild() -> None:
    points = _points({
        "old-rules": _built(OLD_RULES),
        "no-version": _built(None),                     # last full build predates the stamp
        "current": _built(EDGE_RULES_VERSION),
        "never-built": {"edgeBuildStatus": None},
        "already-owed": _built(OLD_RULES, edgeBuildPending=True),
    })

    requested = await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS)

    owed = {k for k in ("old-rules", "no-version", "current", "never-built", "already-owed") if _owed(points, k)}
    assert owed == {"old-rules", "no-version"}
    assert requested == 2
    for key in owed:
        assert points.points[sync_point_key_for(key)]["edgeBuildPending"] is True
        assert points.points[sync_point_key_for(key)]["edgeBuildRequestedAt"] == NOW_MS


@pytest.mark.asyncio
async def test_version_owed_rebuilds_start_within_the_sweep_cap() -> None:
    """An upgrade owes every repo at once; each sweep starts at most its limit, so load is spread out."""
    points = _points({f"repo-{i}": _built(OLD_RULES) for i in range(7)})
    await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS)
    service = MagicMock()
    service.start_build = AsyncMock(return_value=True)

    started = await edge_build_reconciler.reconcile_once(points, service, MagicMock(), now_ms=NOW_MS + 61_000, limit=5)

    assert started == 5 and service.start_build.await_count == 5


@pytest.mark.asyncio
async def test_a_repo_already_on_the_current_rules_is_not_asked_again() -> None:
    """No rebuild loop: once a full build stamps the current version, the sweep leaves the repo alone."""
    points = _points({"current": _built(EDGE_RULES_VERSION)})
    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS) == 0
    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS + DAY_MS) == 0


@pytest.mark.parametrize(("state", "status"), [
    (BuildState(5, False, 1, outcome="ready", build_version=OLD_RULES), GraphStatus.STALE),
    (BuildState(5, False, 1, outcome="ready"), GraphStatus.STALE),       # no stamp: built before versions were kept
    (BuildState(5, False, 1, build_version=OLD_RULES), GraphStatus.STALE),
    (BuildState(5, False, 1, outcome="ready", build_version=EDGE_RULES_VERSION), GraphStatus.READY),
    # A stored outcome that says more still wins.
    (BuildState(5, True, 1, outcome="building", build_version=OLD_RULES), GraphStatus.BUILDING),
    (BuildState(5, True, 1, outcome="failed", build_version=OLD_RULES), GraphStatus.FAILED),
    (BuildState(5, True, 1, outcome="partial", build_version=OLD_RULES), GraphStatus.PARTIAL),
    (BuildState(None, True, 1, build_version=OLD_RULES), GraphStatus.NEVER_BUILT),
])
def test_graph_status_reports_edges_from_other_rules_as_stale(state, status) -> None:
    assert graph_status(state) is status


@pytest.mark.asyncio
async def test_the_weekly_rule_is_unchanged_for_a_repo_on_the_current_rules() -> None:
    """Exactly one interval old is due; one ms younger is not; seconds are not milliseconds."""
    points = _points({
        "at-interval": _built(EDGE_RULES_VERSION, full_ago_ms=WEEK_S * 1000),
        "just-younger": _built(EDGE_RULES_VERSION, full_ago_ms=WEEK_S * 1000 - 1),
        "an-hour-ago": _built(EDGE_RULES_VERSION, full_ago_ms=3600 * 1000),
    })
    await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS, interval_s=WEEK_S)
    assert {k for k in ("at-interval", "just-younger", "an-hour-ago") if _owed(points, k)} == {"at-interval"}


@pytest.mark.asyncio
async def test_other_rules_are_owed_even_with_no_full_build_and_a_minute_old_build() -> None:
    points = _points({
        "minute-old": _built(OLD_RULES, full_ago_ms=60_000),
        "never-full": {"lastEdgeBuildAt": NOW_MS - DAY_MS, "edgeBuildPending": False, "edgeBuildVersion": OLD_RULES},
    })
    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS) == 2


def _assert_one_text_free_failure(caplog: pytest.LogCaptureFixture) -> None:
    logged_line(caplog.records, logging.WARNING, "code_edge_full_rebuild", "ConnectionError")
    assert_text_free(caplog.records, *SENTINELS)


@pytest.mark.asyncio
async def test_a_graph_outage_in_the_sweep_marks_nothing_and_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    """An outage is not an absence: an unreadable org is a failed org (WARNING), never "nothing owed"."""
    points = _points({"old-rules": _built(OLD_RULES)})

    async def down(*_a: object, **_k: object) -> NoReturn:
        raise unmarked()
    points.get_nodes_by_filters = down
    log = logging.getLogger("cg02-rules-version-sweep")

    with caplog.at_level(logging.INFO, logger=log.name):
        assert await edge_build_reconciler.request_due_full_rebuilds(points, log, now_ms=NOW_MS) == 0
    assert not _owed(points, "old-rules")
    _assert_one_text_free_failure(caplog)


@pytest.mark.asyncio
async def test_the_full_rebuild_ends_the_wave_for_that_repo() -> None:
    """After the owed build settles, the repo reads ready and the next sweep asks nothing (no loop)."""
    points = _points({"repo": _built(OLD_RULES)})
    await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS)
    store = BuildStateStore(points, MagicMock())
    start = await store.begin("org-1", "c-1", "repo", "lease-1")
    assert await store.settle_built("org-1", "repo", lease_token="lease-1", start=start,
                                    started_at_ms=NOW_MS + 1, advance_watermark=True, full=True)

    assert graph_status(await store.read("org-1", "repo")) is GraphStatus.READY
    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS + DAY_MS) == 0


@pytest.mark.asyncio
async def test_a_build_left_partial_keeps_the_wave_owed_without_a_second_request() -> None:
    """Files without facts hold the stamp back; the repo stays pending (retried by backoff), so the sweep adds nothing."""
    points = _points({"repo": _built(OLD_RULES)})
    await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS)
    store = BuildStateStore(points, MagicMock())
    start = await store.begin("org-1", "c-1", "repo", "lease-1")
    await store.settle_built("org-1", "repo", lease_token="lease-1", start=start, started_at_ms=NOW_MS + 1,
                             advance_watermark=False, full=True, skipped=["rec-1"])
    first_request = points.points[sync_point_key_for("repo")]["edgeBuildFullRequestId"]

    assert graph_status(await store.read("org-1", "repo")) is GraphStatus.PARTIAL
    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS + DAY_MS) == 0
    assert points.points[sync_point_key_for("repo")]["edgeBuildFullRequestId"] == first_request


@pytest.mark.parametrize("outcome", ["retrying", "waiting_on_indexing", "waiting_on_memory", "deferred_disk", "too_large"])
def test_every_stored_outcome_still_wins_over_other_rules(outcome) -> None:
    assert graph_status(BuildState(5, True, 1, outcome=outcome, build_version=OLD_RULES)) is GraphStatus(outcome)


def test_a_pending_repo_on_the_current_rules_is_still_stale() -> None:
    assert graph_status(BuildState(5, True, 1, outcome="ready", build_version=EDGE_RULES_VERSION)) is GraphStatus.STALE


@pytest.mark.asyncio
async def test_any_other_rules_stamp_is_owed_a_full_rebuild() -> None:
    points = _points({key: _built(version) for key, version in OTHER_STAMPS.items()})

    assert await edge_build_reconciler.request_due_full_rebuilds(points, MagicMock(), now_ms=NOW_MS) == len(OTHER_STAMPS)
    assert all(_owed(points, key) for key in OTHER_STAMPS)


@pytest.mark.parametrize("version", list(OTHER_STAMPS.values()))
def test_any_other_rules_stamp_reads_stale(version) -> None:
    assert graph_status(BuildState(5, False, 1, outcome="ready", build_version=version)) is GraphStatus.STALE


class _DownLikeAProvider(FakeSyncPoints):
    """Fails as the Arango/Neo4j providers do: answers [] unless ``raise_on_error``."""

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, *,
                                   raise_on_error=False) -> list[dict]:
        if raise_on_error:
            raise unmarked()
        return []


@pytest.mark.asyncio
async def test_the_sweep_asks_the_provider_to_raise_on_an_outage(caplog: pytest.LogCaptureFixture) -> None:
    """An outage is not an absence: the sweep's state read must ask to raise, so the org is reported failed."""
    points = _DownLikeAProvider()
    points.points[sync_point_key_for("repo")] = {"syncPointKey": sync_point_key_for("repo"), "orgId": "org-1"}
    log = logging.getLogger("cg02-rules-version-sweep")

    with caplog.at_level(logging.INFO, logger=log.name):
        assert await edge_build_reconciler.request_due_full_rebuilds(points, log, now_ms=NOW_MS) == 0
    _assert_one_text_free_failure(caplog)
