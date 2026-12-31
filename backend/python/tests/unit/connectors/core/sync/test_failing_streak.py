"""H06: a connector whose syncs keep failing mails the people its sync notices go to, at most once a day each."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError

from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.failing_streak import (
    MAIL_AFTER_FAILED_SYNCS,
    mail_failing_streak,
    next_streak,
)
from app.schema.arango.documents import app_schema
from app.services.notification.types import NotificationOutcome, NotificationType

LOG = logging.getLogger("test")
DAY_MS = 86_400_000


@pytest.mark.parametrize(
    ("previous", "outcome", "expected"),
    [
        (None, SyncRunOutcome.FAILED, 1),
        (2, SyncRunOutcome.FAILED, 3),
        ("2", SyncRunOutcome.FAILED, 1),
        (True, SyncRunOutcome.FAILED, 1),
        (-4, SyncRunOutcome.FAILED, 1),
        (7, SyncRunOutcome.SUCCEEDED, 0),
        (7, SyncRunOutcome.PARTIAL, 0),
        (7, SyncRunOutcome.STOPPED, None),
        (7, SyncRunOutcome.SKIPPED, None),
    ],
)
def test_the_streak_counts_failures_and_a_success_ends_it(previous, outcome, expected) -> None:
    assert next_streak(previous, outcome) == expected


def _connector(prepared: object = None) -> MagicMock:
    service = AsyncMock()
    connector = MagicMock(connector_id="c1")
    connector._notification_title = lambda event: f"Drive: {event}"
    connector._prepare_notification = MagicMock(
        return_value=prepared if prepared is not None else (service, {"org_id": "o1", "recipient_user_ids": ["u1"]}),
    )
    connector.service = service
    return connector


@pytest.mark.asyncio
async def test_below_the_threshold_nothing_is_sent() -> None:
    connector = _connector()
    await mail_failing_streak(connector, MAIL_AFTER_FAILED_SYNCS - 1, LOG)
    connector._prepare_notification.assert_not_called()


@pytest.mark.asyncio
async def test_at_the_threshold_one_mail_a_day_goes_to_the_sync_notice_audience() -> None:
    connector = _connector()

    await mail_failing_streak(connector, 3, LOG, now_ms=5 * DAY_MS + 10)

    args, kwargs = connector._prepare_notification.call_args
    assert args[0] is NotificationType.CONNECTOR_SYNC_ERROR
    assert args[2] == "Drive: 3 syncs failed in a row"
    assert args[4:] == (None, None, None)  # the connector's own recipients: its creator and who last synced it
    assert kwargs == {"suppress_repeats": False}
    sent = connector.service.publish_notification.await_args.kwargs
    assert sent["dedupe_key"] == "connectorSyncFailing:c1:5"
    assert sent["email_template"] == "connector.syncFailingEmail"
    assert sent["recipient_user_ids"] == ["u1"]


@pytest.mark.asyncio
async def test_the_next_day_has_its_own_key_and_the_same_day_repeats_it() -> None:
    keys = []
    for now in (5 * DAY_MS + 1, 5 * DAY_MS + 999, 6 * DAY_MS):
        connector = _connector()
        await mail_failing_streak(connector, 4, LOG, now_ms=now)
        keys.append(connector.service.publish_notification.await_args.kwargs["dedupe_key"])
    assert keys == ["connectorSyncFailing:c1:5", "connectorSyncFailing:c1:5", "connectorSyncFailing:c1:6"]


@pytest.mark.asyncio
async def test_switched_off_it_sends_the_notice_without_the_mail(monkeypatch) -> None:
    monkeypatch.setenv("NOTIFICATION_EVENTS_DISABLED", "connector.syncFailingEmail")
    connector = _connector()
    await mail_failing_streak(connector, 3, LOG)
    assert "email_template" not in connector.service.publish_notification.await_args.kwargs


@pytest.mark.asyncio
async def test_a_connector_with_no_audience_or_a_failing_publish_never_raises() -> None:
    await mail_failing_streak(_connector(NotificationOutcome.SKIPPED), 3, LOG)
    connector = _connector()
    connector.service.publish_notification.side_effect = RuntimeError("broker down")
    await mail_failing_streak(connector, 3, LOG)


def _graph(stored: dict) -> AsyncMock:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING", **stored})
    return graph


@pytest.mark.asyncio
async def test_a_failed_run_stores_the_streak_with_its_outcome_and_mails() -> None:
    graph = _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 2})
    connector = MagicMock()
    with (
        patch.object(sync_runner, "mail_failing_streak", AsyncMock()) as mail,
        patch.object(sync_runner, "dispose_connector", AsyncMock()),
    ):
        await sync_runner._finalize(graph, LOG, "c1", None, None, connector, outcome=SyncRunOutcome.FAILED)

    written = graph.update_node.await_args.args[2]
    assert written[ConnectorStateKeys.LAST_SYNC_OUTCOME] == "failed"
    assert written[ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW] == 3
    mail.assert_awaited_once_with(connector, 3, LOG)


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck_at", ["mail_failing_streak", "_deleting_or_gone"])
async def test_a_notice_that_never_returns_does_not_hold_the_lease(stuck_at: str) -> None:
    graph = _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 2})
    lease = MagicMock()
    lease.lost.is_set.return_value = False
    coordinator = AsyncMock()

    async def stuck(*_: object) -> None:
        await asyncio.sleep(30)

    with (
        patch.object(sync_runner, "_write_idle", AsyncMock(return_value=True)),
        patch.object(sync_runner, "_deleting_or_gone", AsyncMock(return_value=False)),
        patch.object(sync_runner, stuck_at, stuck),
        patch.object(sync_runner, "_NOTICE_TIMEOUT_S", 0.01),
        patch.object(sync_runner, "dispose_connector", AsyncMock()),
    ):
        await asyncio.wait_for(
            sync_runner._finalize(graph, LOG, "c1", lease, coordinator, MagicMock(), outcome=SyncRunOutcome.FAILED), 5,
        )

    coordinator.end.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_a_count_read_that_never_returns_leaves_the_stored_count() -> None:
    async def stuck(*_: object, **__: object) -> None:
        await asyncio.sleep(30)

    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=stuck)
    with patch.object(sync_runner, "_NOTICE_TIMEOUT_S", 0.01):
        streak = await asyncio.wait_for(
            sync_runner._failed_syncs_in_a_row(graph, LOG, "c1", SyncRunOutcome.FAILED), 5,
        )

    assert streak is None
    graph.get_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_succeeded_run_ends_the_streak_and_mails_no_one() -> None:
    graph = _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 5})
    with (
        patch.object(sync_runner, "mail_failing_streak", AsyncMock()) as mail,
        patch.object(sync_runner, "dispose_connector", AsyncMock()),
    ):
        await sync_runner._finalize(graph, LOG, "c1", None, None, MagicMock(), outcome=SyncRunOutcome.SUCCEEDED)

    assert graph.update_node.await_args.args[2][ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW] == 0
    mail.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stopped_run_leaves_the_streak_alone() -> None:
    graph = _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 5})
    with patch.object(sync_runner, "dispose_connector", AsyncMock()):
        await sync_runner._finalize(graph, LOG, "c1", None, None, MagicMock(), outcome=SyncRunOutcome.STOPPED)

    assert ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW not in graph.update_node.await_args.args[2]


@pytest.mark.asyncio
async def test_a_streak_that_cannot_be_read_is_not_written_and_the_run_still_ends() -> None:
    graph = _graph({})
    graph.get_document = AsyncMock(side_effect=[RuntimeError("graph down"), {"id": "c1"}, {"id": "c1"}])
    with (
        patch.object(sync_runner, "mail_failing_streak", AsyncMock()) as mail,
        patch.object(sync_runner, "dispose_connector", AsyncMock()),
    ):
        await sync_runner._finalize(graph, LOG, "c1", None, None, MagicMock(), outcome=SyncRunOutcome.FAILED)

    written = graph.update_node.await_args.args[2]
    assert written["status"] == "IDLE"
    assert ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW not in written
    mail.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_the_run_does_not_dispose_still_mails() -> None:
    connector = MagicMock()
    with (
        patch.object(sync_runner, "mail_failing_streak", AsyncMock()) as mail,
        patch.object(sync_runner, "dispose_connector", AsyncMock()) as dispose,
    ):
        await sync_runner._finalize(
            _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 2}), LOG, "c1", None, None, None,
            outcome=SyncRunOutcome.FAILED, notice_connector=connector,
        )

    mail.assert_awaited_once_with(connector, 3, LOG)
    dispose.assert_not_awaited()


def test_the_app_schema_holds_the_streak() -> None:
    assert ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW in app_schema["rule"]["properties"]


@pytest.mark.asyncio
async def test_the_mail_gets_a_root_relative_link() -> None:
    service = AsyncMock()
    connector = _connector((service, {"redirect_link": "workspace/connectors/team/"}))
    await mail_failing_streak(connector, 3, LOG)
    assert service.publish_notification.await_args.kwargs["redirect_link"] == "/workspace/connectors/team/"


class _DriveSyncIncomplete(RuntimeError):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "level"), [(None, logging.WARNING), (1, logging.WARNING), (2, logging.ERROR), (7, logging.ERROR)])
async def test_an_incomplete_sync_warns_until_the_third_failed_run_in_a_row(stored, level) -> None:
    graph = _graph({} if stored is None else {ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: stored})
    assert await sync_runner._incomplete_sync_level(
        graph, LOG, "c1", _DriveSyncIncomplete("2 folders unread"), SyncRunOutcome.FAILED,
    ) == (level, (stored or 0) + 1)


@pytest.mark.asyncio
async def test_an_incomplete_sync_whose_streak_cannot_be_read_still_alerts() -> None:
    graph = AsyncMock()
    graph.get_document = AsyncMock(side_effect=RuntimeError("graph down"))
    assert await sync_runner._incomplete_sync_level(graph, LOG, "c1", _DriveSyncIncomplete(), SyncRunOutcome.FAILED) == (logging.ERROR, None)


@pytest.mark.asyncio
async def test_other_failures_and_a_stamped_class_keep_their_own_level() -> None:
    from app.utils.error_class import mark_error

    stamped = _DriveSyncIncomplete()
    mark_error(stamped, "internal")
    signed_out = _DriveSyncIncomplete()
    signed_out.__cause__ = RefreshError("invalid_grant: revoked", {"error": "invalid_grant"})      # the owner's to repair, however often it fails
    graph = _graph({ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW: 7})
    assert await sync_runner._incomplete_sync_level(graph, LOG, "c1", signed_out, SyncRunOutcome.FAILED) == (None, None)
    assert await sync_runner._incomplete_sync_level(graph, LOG, "c1", RuntimeError("boom"), SyncRunOutcome.FAILED) == (None, None)
    assert await sync_runner._incomplete_sync_level(graph, LOG, "c1", stamped, SyncRunOutcome.FAILED) == (None, None)
    graph.get_document.assert_not_awaited()
