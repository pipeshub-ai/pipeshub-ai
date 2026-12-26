"""A connector whose syncs keep failing mails the people its sync notices go to, at most once a day each.

The count lives on the app doc next to ``lastSyncOutcome``, so it holds across restarts and pods; the per-day dedupe key
makes the notification service store, and so mail, one notice per person and day whichever pod sends it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.connectors.core.constants import SyncRunOutcome
from app.services.notification.notification_service import event_is_live
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

    from app.connectors.core.base.connector.connector_service import BaseConnector

MAIL_AFTER_FAILED_SYNCS = 3
_EMAIL = "connector.syncFailingEmail"
_DAY_MS = 86_400_000


def next_streak(previous: object, outcome: SyncRunOutcome) -> int | None:
    """The failed syncs in a row after this run, or None when the run says nothing about the source (stopped, skipped)."""
    if outcome in (SyncRunOutcome.SUCCEEDED, SyncRunOutcome.PARTIAL):
        return 0
    if outcome is not SyncRunOutcome.FAILED:
        return None
    count = previous if isinstance(previous, int) and not isinstance(previous, bool) and previous > 0 else 0
    return count + 1


async def mail_failing_streak(
    connector: BaseConnector, streak: int, logger: logging.Logger, *, now_ms: int | None = None,
) -> None:
    """Never raises: the sync has ended whatever happens here."""
    if streak < MAIL_AFTER_FAILED_SYNCS:
        return
    try:
        prepared = connector._prepare_notification(
            NotificationType.CONNECTOR_SYNC_ERROR,
            NotificationSeverity.ERROR,
            connector._notification_title(f"{streak} syncs failed in a row"),
            "The last syncs of this connector all failed, so new changes are not reaching search. "
            "Check the connector's settings and its sign-in.",
            None,
            None,
            None,
            suppress_repeats=False,
        )
        if isinstance(prepared, NotificationOutcome):
            return
        service, notice = prepared
        # The mail sender only makes a button of a root-relative link.
        link = notice.get("redirect_link")
        if link and not link.startswith(("/", "http")):
            notice["redirect_link"] = f"/{link}"
        day = (now_ms if now_ms is not None else get_epoch_timestamp_in_ms()) // _DAY_MS
        notice["dedupe_key"] = f"connectorSyncFailing:{connector.connector_id}:{day}"
        if event_is_live(_EMAIL, shadow=False):
            notice["email_template"] = _EMAIL
        await service.publish_notification(**notice)
    except Exception as e:
        logger.warning("Could not send the failing-sync mail: %s", type(e).__name__)
