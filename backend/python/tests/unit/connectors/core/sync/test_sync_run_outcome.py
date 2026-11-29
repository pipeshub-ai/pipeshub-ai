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
from app.connectors.core.constants import ConnectorStateKeys as Keys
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


async def test_a_failed_run_records_a_safe_summary_and_action_item_without_driver_text() -> None:
    import json

    from neo4j.exceptions import ClientError

    secret = "sensitive-record-key-in-driver-text"
    gp = _graph_provider()

    async def times_out() -> None:
        raise ClientError._hydrate_neo4j(
            code="Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
            message=f"Transaction timed out on {secret}",
        )

    with pytest.raises(ClientError):
        await run_sync_task(_connector(times_out), "c1", gp, _LOG)

    idle = _idle_write(gp)
    summary = json.loads(idle[Keys.LAST_SYNC_SUMMARY])
    items = json.loads(idle[Keys.ACTION_ITEMS])
    assert idle[Keys.LAST_SYNC_OUTCOME] == "failed"
    assert summary["errorClass"] == "timeout"
    assert summary["reason"]
    assert "graph store" not in summary["reason"].lower()
    assert "graph store" not in items[0]["message"].lower()
    assert secret not in idle[Keys.LAST_SYNC_SUMMARY]
    assert secret not in idle[Keys.ACTION_ITEMS]
    assert items[0]["code"] == "sync_failed"
    assert items[0]["severity"] == "error"
    assert items[0]["params"] == {"errorClass": "timeout"}


async def test_a_failed_run_preserves_stored_action_items_when_connector_sets_none() -> None:
    import json

    gp = _graph_provider()
    gp.get_document = AsyncMock(return_value={
        "id": "c1",
        "status": "SYNCING",
        Keys.ACTION_ITEMS: json.dumps([
            {
                "code": "certificate_sign_in",
                "severity": "warning",
                "title": "Switch",
                "message": "Upload a certificate",
                "action": "authenticate",
                "docsUrl": "https://docs.example.com/steps",
            },
            {
                "code": "sync_failed",
                "severity": "error",
                "title": "Old failure",
                "message": "Stale",
            },
        ]),
    })

    with pytest.raises(RuntimeError):
        await run_sync_task(_connector(_boom), "c1", gp, _LOG)

    items = json.loads(_idle_write(gp)[Keys.ACTION_ITEMS])
    assert [item["code"] for item in items] == ["certificate_sign_in", "sync_failed"]
    assert items[0]["docsUrl"] == "https://docs.example.com/steps"


async def test_a_failed_run_leaves_stored_action_items_unchanged_when_reads_fail() -> None:
    import json

    gp = _graph_provider()
    gp.get_document = AsyncMock(side_effect=[RuntimeError("db down"), RuntimeError("db down"), {"id": "c1", "status": "SYNCING"}])

    with pytest.raises(RuntimeError):
        await run_sync_task(_connector(_boom), "c1", gp, _LOG)

    idle = _idle_write(gp)
    assert idle[Keys.LAST_SYNC_OUTCOME] == "failed"
    assert json.loads(idle[Keys.LAST_SYNC_SUMMARY])["errorClass"] == "internal"
    assert Keys.ACTION_ITEMS not in idle


async def test_a_failed_run_adds_sync_failed_after_a_successful_empty_retry_read() -> None:
    import json

    gp = _graph_provider()
    gp.get_document = AsyncMock(side_effect=[RuntimeError("blip"), None, {"id": "c1", "status": "SYNCING"}])

    with pytest.raises(RuntimeError):
        await run_sync_task(_connector(_boom), "c1", gp, _LOG)

    items = json.loads(_idle_write(gp)[Keys.ACTION_ITEMS])
    assert [item["code"] for item in items] == ["sync_failed"]


async def test_a_failed_run_preserves_connector_action_items_when_connector_sets_a_list() -> None:
    import json

    from app.connectors.core.base.connector.connector_service import ActionItem

    gp = _graph_provider()
    gp.get_document = AsyncMock(return_value={
        "id": "c1",
        "status": "SYNCING",
        Keys.ACTION_ITEMS: json.dumps([
            {"code": "certificate_sign_in", "severity": "warning", "title": "Switch", "message": "Upload"},
        ]),
    })

    async def sets_own_and_fails() -> None:
        connector.last_action_items = [
            ActionItem(code="folder_filter_unmatched", title="No match", message="Check filter"),
        ]
        raise RuntimeError("boom")

    connector = _connector(sets_own_and_fails)

    with pytest.raises(RuntimeError):
        await run_sync_task(connector, "c1", gp, _LOG)

    items = json.loads(_idle_write(gp)[Keys.ACTION_ITEMS])
    assert [item["code"] for item in items] == ["folder_filter_unmatched", "sync_failed"]


async def test_a_subsequent_successful_run_clears_a_stored_sync_failed_action_item() -> None:
    import json

    gp = _graph_provider()
    gp.get_document = AsyncMock(return_value={
        "id": "c1",
        "status": "SYNCING",
        Keys.ACTION_ITEMS: json.dumps([
            {"code": "sync_failed", "severity": "error", "title": "Timed out", "message": "Retry"},
        ]),
    })

    await run_sync_task(_connector(_ok), "c1", gp, _LOG)

    idle = _idle_write(gp)
    assert Keys.ACTION_ITEMS in idle and idle[Keys.ACTION_ITEMS] is None


async def test_a_subsequent_successful_run_keeps_docs_url_when_clearing_sync_failed() -> None:
    import json

    gp = _graph_provider()
    gp.get_document = AsyncMock(return_value={
        "id": "c1",
        "status": "SYNCING",
        Keys.ACTION_ITEMS: json.dumps([
            {
                "code": "certificate_sign_in",
                "severity": "warning",
                "title": "Switch",
                "message": "Upload a certificate",
                "action": "authenticate",
                "docsUrl": "https://docs.example.com/steps",
            },
            {"code": "sync_failed", "severity": "error", "title": "Timed out", "message": "Retry"},
        ]),
    })

    await run_sync_task(_connector(_ok), "c1", gp, _LOG)

    items = json.loads(_idle_write(gp)[Keys.ACTION_ITEMS])
    assert items == [{
        "code": "certificate_sign_in",
        "severity": "warning",
        "title": "Switch",
        "message": "Upload a certificate",
        "action": "authenticate",
        "docsUrl": "https://docs.example.com/steps",
    }]
