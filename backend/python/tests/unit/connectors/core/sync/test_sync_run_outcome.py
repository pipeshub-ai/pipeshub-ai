"""A sync run records when it started, when it ended and how (scenario BU-06).

"Last synced" in the UI used to read the app doc's updatedAtTimestamp, which any write moves
(starting a run, saving settings), so a run that hung for days still looked recent. The run's
start write now stamps lastSyncStartedAtTimestamp, and its IDLE write stamps
lastSyncFinishedAtTimestamp with lastSyncOutcome in the same update.
"""

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.connector_service import (
    ConnectorSyncSkippedError,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys as Keys
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_runner import run_sync_task

_LOG = logging.getLogger("test")


def _graph_provider() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING"})
    return gp


def _connector(run_sync) -> MagicMock:
    connector = MagicMock()
    connector.run_sync = run_sync
    return connector


def _start_write(gp: AsyncMock) -> dict:
    (payload,) = gp.batch_upsert_nodes.await_args_list[0].args[0]
    return payload


def _idle_write(gp: AsyncMock) -> dict:
    (idle,) = [c.args[2] for c in gp.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    return idle


async def _ok() -> None:
    return None


async def _boom() -> None:
    raise RuntimeError("site down")


async def _skip() -> None:
    raise ConnectorSyncSkippedError("DESKTOP_OFFLINE")


@pytest.mark.parametrize(
    "run_sync, outcome",
    [(_ok, "succeeded"), (_boom, "failed"), (_skip, "skipped")],
)
async def test_the_run_records_how_it_ended(run_sync, outcome: str) -> None:
    gp = _graph_provider()

    with contextlib.suppress(RuntimeError):
        await run_sync_task(_connector(run_sync), "c1", gp, _LOG)

    start = _start_write(gp)
    idle = _idle_write(gp)
    assert start[Keys.LAST_SYNC_STARTED_AT] == start["updatedAtTimestamp"]
    assert idle[Keys.LAST_SYNC_OUTCOME] == outcome
    assert idle[Keys.LAST_SYNC_FINISHED_AT] == idle["updatedAtTimestamp"]
    assert idle[Keys.LAST_SYNC_FINISHED_AT] >= start[Keys.LAST_SYNC_STARTED_AT]


@pytest.mark.parametrize(
    "start_status, cleared",
    [(AppStatus.FULL_SYNCING.value, True), (AppStatus.SYNCING.value, False)],
)
async def test_a_full_sync_clears_the_full_sync_it_owed_in_its_start_write(
    start_status: str, cleared: bool
) -> None:
    """One write to the app doc. A second writer clearing pendingFullSync at the
    same moment failed one of the two in ArangoDB (write-write conflict)."""
    gp = _graph_provider()

    await run_sync_task(_connector(_ok), "c1", gp, _LOG, start_status=start_status)

    start = _start_write(gp)
    assert start["status"] == start_status
    if cleared:
        assert start[Keys.PENDING_FULL_SYNC] is False
    else:
        assert Keys.PENDING_FULL_SYNC not in start
    assert not [c for c in gp.update_node.await_args_list if Keys.PENDING_FULL_SYNC in c.args[2]
                and c.args[2][Keys.PENDING_FULL_SYNC] is False]


async def test_a_full_sync_that_read_only_part_of_the_source_is_recorded_as_partial() -> None:
    """Each time, not only while a retry is owed: a source that keeps failing must not turn into a good run."""
    connector = _connector(_ok)
    connector.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    connector.full_sync_coverage = lambda: FullSyncCoverage(complete=False)

    outcomes = []
    for _ in range(3):
        gp = _graph_provider()
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
        outcomes.append(_idle_write(gp)[Keys.LAST_SYNC_OUTCOME])

    assert outcomes == ["partial"] * 3


@pytest.mark.parametrize(
    "coverage, outcome",
    [
        (FullSyncCoverage(), "succeeded"),
        (FullSyncCoverage(read_failed=False), "succeeded"),
        (FullSyncCoverage(read_failed=True), "partial"),
    ],
)
async def test_a_full_sync_that_kept_what_it_could_not_read_removes_the_rest_and_is_not_a_good_run(
    coverage: FullSyncCoverage, outcome: str
) -> None:
    """The connector noted what is stored of the unread part as kept, so nothing is missing for the removal."""
    connector = _connector(None)
    connector.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    connector.full_sync_coverage = lambda: coverage

    async def writes_one_record() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", "records", "r1")

    connector.run_sync = writes_one_record
    gp = _graph_provider()
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, True))

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    idle = _idle_write(gp)
    assert idle[Keys.LAST_SYNC_OUTCOME] == outcome
    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    # No full sync is owed for it: the next sync, quick or full, reads the part again.
    assert Keys.PENDING_FULL_SYNC not in idle


@pytest.mark.parametrize(
    "coverage, outcome",
    [
        (FullSyncCoverage(), "succeeded"),
        (FullSyncCoverage(complete=False), "partial"),
        (FullSyncCoverage(lists_everything=False), "succeeded"),
        # It read a list of changes, not everything: nothing failed.
        (FullSyncCoverage(complete=False, read_failed=False), "succeeded"),
        (FullSyncCoverage(complete=False, read_failed=True), "partial"),
    ],
)
async def test_a_quick_sync_that_could_not_read_part_of_the_source_is_not_a_good_run(
    coverage: FullSyncCoverage, outcome: str
) -> None:
    connector = _connector(_ok)
    connector.full_sync_coverage = lambda: coverage
    gp = _graph_provider()
    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.SYNCING.value)
    idle = _idle_write(gp)
    assert idle[Keys.LAST_SYNC_OUTCOME] == outcome
    # No full sync is owed for it: the next sync, quick or full, reads the part again.
    assert Keys.PENDING_FULL_SYNC not in idle


async def test_a_stopped_run_is_recorded_as_stopped() -> None:
    gp = _graph_provider()
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(run_sync_task(_connector(forever), "c1", gp, _LOG))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _idle_write(gp)[Keys.LAST_SYNC_OUTCOME] == "stopped"


async def test_a_run_whose_lease_was_lost_writes_no_outcome() -> None:
    """Someone else owns the connector now: its status and outcome are theirs to write."""
    gp = _graph_provider()
    lease = SyncLease("c1", "tok", 1)
    started = asyncio.Event()

    async def until_lease_lost() -> None:
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(
        run_sync_task(_connector(until_lease_lost), "c1", gp, _LOG, lease=lease, coordinator=AsyncMock())
    )
    await started.wait()
    lease.lost.set()
    await asyncio.wait_for(task, 5)

    assert not [c for c in gp.update_node.await_args_list if Keys.LAST_SYNC_OUTCOME in c.args[2]]


async def test_the_connectors_summary_of_the_run_is_stored_with_its_outcome() -> None:
    gp = _graph_provider()

    async def summarised() -> None:
        connector.last_sync_summary = {"pagesSaved": 12, "stopReason": "max_pages"}

    connector = _connector(summarised)

    await run_sync_task(connector, "c1", gp, _LOG)

    import json

    assert json.loads(_idle_write(gp)[Keys.LAST_SYNC_SUMMARY]) == {"pagesSaved": 12, "stopReason": "max_pages"}


async def test_a_connector_without_a_summary_clears_the_last_one() -> None:
    gp = _graph_provider()
    connector = _connector(_ok)
    connector.last_sync_summary = None

    await run_sync_task(connector, "c1", gp, _LOG)

    assert _idle_write(gp)[Keys.LAST_SYNC_SUMMARY] is None


async def test_a_run_stopped_before_it_starts_stores_no_summary_of_the_last_run() -> None:
    gp = _graph_provider()
    connector = _connector(_ok)
    connector.last_sync_summary = {"pagesSaved": 12}  # a cached connector's last run
    writing = asyncio.Event()

    async def slow_start_write(*_: object, **__: object) -> None:
        writing.set()
        await asyncio.sleep(3600)

    gp.batch_upsert_nodes = AsyncMock(side_effect=slow_start_write)
    task = asyncio.create_task(run_sync_task(connector, "c1", gp, _LOG))
    await writing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _idle_write(gp)[Keys.LAST_SYNC_SUMMARY] is None


async def test_what_the_admin_has_to_do_is_stored_with_the_outcome() -> None:
    """The instance card's action-needed badge reads it; written in the IDLE update, not a second one."""
    import json

    from app.connectors.core.base.connector.connector_service import ActionItem

    gp = _graph_provider()

    async def reports_an_item() -> None:
        connector.last_action_items = [
            ActionItem(code="certificate_sign_in", title="Switch", message="Upload a certificate", action="authenticate",
                       docs_url="https://docs.example.com/steps")
        ]

    connector = _connector(reports_an_item)

    await run_sync_task(connector, "c1", gp, _LOG)

    assert json.loads(_idle_write(gp)[Keys.ACTION_ITEMS]) == [{
        "code": "certificate_sign_in", "severity": "warning", "title": "Switch",
        "message": "Upload a certificate", "action": "authenticate", "docsUrl": "https://docs.example.com/steps",
    }]


async def test_nothing_left_to_do_clears_the_stored_items() -> None:
    gp = _graph_provider()

    async def nothing_to_do() -> None:
        connector.last_action_items = []

    connector = _connector(nothing_to_do)

    await run_sync_task(connector, "c1", gp, _LOG)

    assert Keys.ACTION_ITEMS in _idle_write(gp) and _idle_write(gp)[Keys.ACTION_ITEMS] is None


async def test_a_connector_that_reports_no_items_leaves_the_stored_ones() -> None:
    gp = _graph_provider()

    await run_sync_task(_connector(_ok), "c1", gp, _LOG)

    assert Keys.ACTION_ITEMS not in _idle_write(gp)


async def test_what_a_run_could_not_match_is_stored_as_text_for_the_status_route() -> None:
    from app.services.permissions.access_status import status

    gp = _graph_provider()
    found = [{"code": "github_people_not_linked", "items": 2, "people": ["ann", "bob"]}]

    async def reports_people() -> None:
        connector.last_permission_warnings = found

    connector = _connector(reports_people)

    await run_sync_task(connector, "c1", gp, _LOG)

    written = _idle_write(gp)
    assert isinstance(written[Keys.PERMISSION_WARNINGS], str)
    assert status(written)["warnings"] == [{**found[0], "container": None, "fix": None}]


async def test_an_empty_report_clears_the_stored_warnings_and_none_leaves_them() -> None:
    gp = _graph_provider()

    async def everybody_is_linked() -> None:
        connector.last_permission_warnings = []

    connector = _connector(everybody_is_linked)

    await run_sync_task(connector, "c1", gp, _LOG)
    assert Keys.PERMISSION_WARNINGS in _idle_write(gp) and _idle_write(gp)[Keys.PERMISSION_WARNINGS] is None

    gp = _graph_provider()
    await run_sync_task(_connector(_ok), "c1", gp, _LOG)
    assert Keys.PERMISSION_WARNINGS not in _idle_write(gp)


async def test_eta_in_sync_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connector that reads version times gets what is still owed in the summary the run stores; others are unchanged."""
    import json

    from app.connectors.core.sync import sync_runner

    seen: list[str] = []

    async def fake_run(connector: object, connector_id: str, graph_provider: object, **_: object) -> dict:
        seen.append(connector_id)
        return {"pending": 7, "readsLastHour": 2, "etaMs": 86_400_000}

    monkeypatch.setattr(sync_runner, "run_version_times", fake_run)
    gp = _graph_provider()

    async def summarised() -> None:
        connector.last_sync_summary = {"pagesSaved": 3}

    connector = _connector(summarised)
    await run_sync_task(connector, "c1", gp, _LOG)
    assert seen == ["c1"]
    assert json.loads(_idle_write(gp)[Keys.LAST_SYNC_SUMMARY]) == {
        "pagesSaved": 3, "versionTimes": {"pending": 7, "readsLastHour": 2, "etaMs": 86_400_000},
    }


async def test_a_connector_without_version_reads_keeps_its_summary_as_it_was() -> None:
    import json

    gp = _graph_provider()

    async def summarised() -> None:
        connector.last_sync_summary = {"pagesSaved": 3}

    connector = _connector(summarised)
    await run_sync_task(connector, "c1", gp, _LOG)
    assert json.loads(_idle_write(gp)[Keys.LAST_SYNC_SUMMARY]) == {"pagesSaved": 3}


async def test_the_version_time_reads_stop_when_the_lease_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads after a sync run under the sync's lease: once it is lost (another run owns the connector) the runner is
    told to stop before its next read, so two runners never read for one connector at once."""
    from app.connectors.core.sync import sync_runner

    lease = SyncLease("c1", "tok", 1)
    answers: list[bool] = []

    async def fake_run(connector: object, connector_id: str, graph_provider: object, **kwargs: object) -> dict:
        should_stop = kwargs["should_stop"]
        answers.append(should_stop())
        lease.lost.set()
        answers.append(should_stop())
        return {"pending": 1, "readsLastHour": 1, "etaMs": 3_600_000}

    monkeypatch.setattr(sync_runner, "run_version_times", fake_run)
    await run_sync_task(_connector(_ok), "c1", _graph_provider(), _LOG, lease=lease, coordinator=AsyncMock())
    assert answers == [False, True]
