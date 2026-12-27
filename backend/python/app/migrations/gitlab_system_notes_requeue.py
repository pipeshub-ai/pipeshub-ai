"""Re-index the GitLab issues and merge requests that were indexed before system notes were left out.

Content already indexed keeps the system notes it was built with until the item changes at GitLab.
Every GitLab ticket and merge request whose indexing finished, or failed, is moved from COMPLETED or
FAILED to QUEUED in one compare-and-set per status and sent to the connector's reindex event, which takes only QUEUED records; the
connector streams fresh content, now without system notes. Only records of switched-on GitLab
connectors (team and personal) are taken: the indexer holds events of a switched-off connector, so
those are left for a later run, and the run is not marked done while any is left.

Every move is recoverable by this migration itself: an outbox entry naming the page is saved before
the move and kept until none of its records waits in QUEUED, so a crash, a refused publish or an
event the connector did not act on is sent again by the next start. A cursor per connector, saved
after each page, lets a stopped run resume; a flag marks the run done. One replica runs it under a
leader lease, and reads the flag, cursors and outbox only after taking it.
``GITLAB_SYSTEM_NOTES_REQUEUE=false`` skips it without writing the flag.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import delete_config_confirmed
from app.config.constants.arangodb import ProgressStatus, RecordTypes
from app.connectors.services.reindex_events import build_reindex_event
from app.core.org_context import for_org
from app.migrations.file_type_requeue.migration import _list_apps, _org_of
from app.modules.indexing.connector_off_events import ConnectorState, connector_state
from app.utils import error_class
from app.utils.env_config import env_seconds
from app.utils.env_utils import env_bool
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "FLAG_KEY",
    "LEASE_KEY",
    "LEASE_TTL_SECONDS",
    "OUTBOX_DIRECTORY",
    "PAGE_SIZE",
    "PROGRESS_KEY",
    "RequeueResult",
    "run_gitlab_system_notes_requeue",
    "run_gitlab_system_notes_requeue_at_startup",
]

FLAG_KEY = "/migrations/gitlab_system_notes_requeue"
PROGRESS_KEY = "/migrations/gitlab_system_notes_requeue_progress"
OUTBOX_DIRECTORY = "/migrations/gitlab_system_notes_requeue_outbox/"
LEASE_KEY = "pipeshub:migrations:gitlab_system_notes_requeue"
LEASE_TTL_SECONDS = 600
PAGE_SIZE = 200
# Re-sends of a page whose event was sent but whose records still wait, before it is given up.
MAX_RESENDS = 5
_RESEND_WAIT_CAP_MS = 24 * 3600 * 1000
_PAUSE_SECONDS = 0.5
_JOB = "gitlab_system_notes_requeue"
_CONNECTOR_TYPES = frozenset({"gitlab", "gitlabpersonal"})
# FAILED too: items an earlier bug made fail stay FAILED, as a sync skips an item that has not changed.
_REQUEUE_STATUSES = (ProgressStatus.COMPLETED.value, ProgressStatus.FAILED.value)
_RECORD_TYPES = frozenset({RecordTypes.TICKET.value, RecordTypes.PULL_REQUEST.value})


@dataclass
class RequeueResult:
    ran: bool = False
    complete: bool = False
    requeued: int = 0
    events: int = 0
    skipped_off: int = 0


class _LeaseLost(Exception):
    pass


def _type_of(app: dict[str, Any]) -> str:
    return str(app.get("type") or "").replace(" ", "").lower()


async def _publish(kafka_service: Any, logger: logging.Logger, *, org_id: str, connector_id: str,
                   connector_type: str, ids: list[str]) -> bool:
    event = build_reindex_event(
        event_type=f"{connector_type}.reindex", org_id=org_id, connector_id=connector_id,
        connector_name=connector_type, record_ids=ids,
    )
    try:
        # Signed under the org: an enforcing consumer rejects an event that carries no org context.
        with for_org(org_id, job=_JOB):
            # The batch call reports a refused send instead of raising, so the broker's failure is logged once, by
            # the producer; publish_event logs it again with its error text before raising.
            acks = await kafka_service.publish_events(event["topic"], [{
                "eventType": event["eventType"],
                "timestamp": get_epoch_timestamp_in_ms(),
                "payload": event["payload"],
            }])
    except Exception as exc:
        error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.publish_failed", exc,
                                level=logging.WARNING, include_error_text=False, connector_id=connector_id, records=len(ids))
        return False
    return bool(acks) and all(acks)


async def _save(config_service: ConfigurationService, key: str, value: dict[str, Any]) -> bool:
    try:
        return bool(await config_service.update_config(key, lambda _current: value))
    except Exception:
        return False


async def _drop(config_service: ConfigurationService, logger: logging.Logger, key: str) -> bool:
    """True when the entry is gone, also when it was gone already."""
    try:
        if await delete_config_confirmed(config_service, key):
            return True
        log_event(logger, "migration.gitlab_system_notes_requeue.outbox_delete_failed", level=logging.WARNING)
    except Exception as exc:
        # The next drain finds the records moved on and drops it then.
        error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.outbox_delete_failed", exc,
                                level=logging.WARNING, include_error_text=False)
    return False


async def _move_and_send(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, kafka_service: Any,
    logger: logging.Logger, *, org_id: str, connector_id: str, connector_type: str, ids: list[str],
    expected: str = ProgressStatus.COMPLETED.value,
) -> tuple[list[str], bool | None, bool]:
    """Move the ids from ``expected`` to QUEUED and send their event, behind an outbox entry saved first.

    Returns the ids moved, whether the event was sent (None when nothing moved), and whether the outbox entry
    is as it should be: recording the send (else the next start sends the page again at once instead of after the
    wait), or gone when nothing moved."""
    key = f"{OUTBOX_DIRECTORY}{uuid4().hex}"
    entry: dict[str, Any] = {"orgId": org_id, "connectorId": connector_id, "connectorType": connector_type,
                             "ids": ids, "sent": False}
    if not await _save(config_service, key, entry):
        log_event(logger, "migration.gitlab_system_notes_requeue.outbox_not_saved", level=logging.WARNING,
                  connector_id=connector_id, records=len(ids))
        return [], False, True
    with for_org(org_id, job=_JOB):
        won = await graph_provider.compare_and_set_indexing_status(
            ids, expected, ProgressStatus.QUEUED.value,
        )
    if not won:
        # A kept entry is drained by the next start; until then the run is not done.
        return [], None, await _drop(config_service, logger, key)
    entry["ids"] = won
    await _save(config_service, key, entry)  # a superset left behind only costs the drain a read
    sent = await _publish(kafka_service, logger, org_id=org_id, connector_id=connector_id,
                          connector_type=connector_type, ids=won)
    recorded = True
    if sent:
        entry["sent"], entry["sentAt"] = True, get_epoch_timestamp_in_ms()
        recorded = await _save(config_service, key, entry)
        if not recorded:
            log_event(logger, "migration.gitlab_system_notes_requeue.outbox_not_saved", level=logging.WARNING,
                      connector_id=connector_id, records=len(won))
    return won, sent, recorded


def _resend_wait_ms(attempts: int) -> int:
    """How long after its last send a still-queued record is sent again: the stranded-record age, doubled per send."""
    # Capped before the conversion: a huge value would otherwise overflow the int.
    base_s = min(env_seconds("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", 3600.0), _RESEND_WAIT_CAP_MS / 1000)
    return min(int(base_s * 1000) * (2 ** max(0, attempts)), _RESEND_WAIT_CAP_MS)


async def _drain_outbox(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, kafka_service: Any,
    lock: LeaderLock, logger: logging.Logger, keys: list[str], pause_seconds: float,
) -> bool:
    """Send again what an earlier run moved and that still waits. False while anything is left unsent or unread."""
    now = get_epoch_timestamp_in_ms()
    drained = True
    for key in keys:
        try:
            entry = await config_service.get_config(key, use_cache=False, raise_on_error=True)
            if entry is None:
                continue
            fields = (entry.get("orgId"), entry.get("connectorId"), entry.get("connectorType")) if isinstance(entry, dict) else ()
            ids = [i for i in (entry.get("ids") or []) if isinstance(i, str)] if isinstance(entry, dict) else []
            if not (len(fields) == 3 and all(fields) and ids):
                log_event(logger, "migration.gitlab_system_notes_requeue.outbox_malformed", level=logging.ERROR)
                drained = await _drop(config_service, logger, key) and drained
                continue
            org_id, connector_id, connector_type = fields
            with for_org(org_id, job=_JOB):
                # Raises on a failed read: an empty answer would drop the only record of what still waits.
                docs = await graph_provider.get_records_by_record_ids(ids, org_id, raise_on_error=True)
            waiting = [d for d in docs or [] if d.get("isDeleted") is not True
                       and d.get("indexingStatus") == ProgressStatus.QUEUED.value]
            waiting_ids = [str(d.get("_key") or d.get("id")) for d in waiting]
            if not waiting_ids:
                drained = await _drop(config_service, logger, key) and drained
                continue
            resends = entry.get("resends") if isinstance(entry.get("resends"), int) else 0
            if entry.get("sent") is True:
                if resends >= MAX_RESENDS:
                    log_event(logger, "migration.gitlab_system_notes_requeue.resends_exhausted", level=logging.WARNING,
                              connector_id=connector_id, records=len(waiting_ids))
                    drained = await _drop(config_service, logger, key) and drained
                    continue
                last = entry.get("sentAt") if isinstance(entry.get("sentAt"), int) else 0
                wait = _resend_wait_ms(resends)
                resend = [str(d.get("_key") or d.get("id")) for d in waiting
                          if now - max(int(d.get("queuedAtTimestamp") or 0), last) >= wait]
            else:
                resend = waiting_ids
            entry["ids"] = waiting_ids
            if resend:
                if not await _publish(kafka_service, logger, org_id=org_id, connector_id=connector_id,
                                      connector_type=connector_type, ids=resend):
                    drained = False
                else:
                    if entry.get("sent") is True:
                        entry["resends"] = resends + 1
                    # The time of this send, not of the drain's start: the pauses before it would shorten its wait.
                    entry["sent"], entry["sentAt"] = True, get_epoch_timestamp_in_ms()
                    if pause_seconds:
                        await asyncio.sleep(pause_seconds)
            if not await _save(config_service, key, entry):
                # The stored entry still shows the send count before this one; the next start reads it again.
                drained = False
        except _LeaseLost:
            raise
        except Exception as exc:
            drained = False
            error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.drain_failed", exc,
                                    level=logging.WARNING, include_error_text=False)
        if not await lock.refresh():
            raise _LeaseLost
    return drained


async def _walk_connector(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, kafka_service: Any, lock: LeaderLock,
    logger: logging.Logger, *, org_id: str, connector_id: str, connector_type: str, cursors: dict[str, str],
    result: RequeueResult, pause_seconds: float,
) -> bool:
    """True when the connector's records were all moved and sent; False when an event or a cursor was not saved."""
    after = cursors.get(connector_id) or None
    while True:
        with for_org(org_id, job=_JOB):
            page = await graph_provider.get_records_by_status(
                org_id, connector_id, list(_REQUEUE_STATUSES), limit=PAGE_SIZE, after_key=after,
                is_placeholder=False,
            )
        if not page:
            return True
        for status in _REQUEUE_STATUSES:
            ids = [r.id for r in page
                   if not r.is_internal and getattr(r.record_type, "value", r.record_type) in _RECORD_TYPES
                   and getattr(r.indexing_status, "value", r.indexing_status) == status]
            if not ids:
                continue
            moved, sent, recorded = await _move_and_send(
                config_service, graph_provider, kafka_service, logger, org_id=org_id, connector_id=connector_id,
                connector_type=connector_type, ids=ids, expected=status,
            )
            if sent is False:
                return False
            if sent:
                result.requeued += len(moved)
                result.events += 1
                if pause_seconds:
                    await asyncio.sleep(pause_seconds)
            if not recorded:
                # Sent, but the entry still says unsent: not done, and the cursor stays before this page.
                return False
        after = page[-1].id
        cursors[connector_id] = after
        # After the send: a stop in between sends the page again, which the outbox makes harmless.
        if not await _save(config_service, PROGRESS_KEY, {"cursors": cursors}):
            return False
        if not await lock.refresh():
            raise _LeaseLost
        if len(page) < PAGE_SIZE:
            return True


async def run_gitlab_system_notes_requeue(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, kafka_service: Any, logger: logging.Logger,
    *, lock: LeaderLock, pause_seconds: float = _PAUSE_SECONDS,
) -> RequeueResult:
    """Run the re-index once, on the replica that holds the lease."""
    result = RequeueResult()
    if not env_bool("GITLAB_SYSTEM_NOTES_REQUEUE", True):
        log_event(logger, "migration.gitlab_system_notes_requeue.skipped", reason="switched_off")
        return result
    try:
        flag = await config_service.get_config(FLAG_KEY, use_cache=False, raise_on_error=True)
        pending = await config_service.list_keys_in_directory(OUTBOX_DIRECTORY)
        if isinstance(flag, dict) and flag.get("done") is True and not pending:
            return result
    except Exception as exc:
        error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.skipped", exc, level=logging.WARNING,
                                include_error_text=False, reason="state_unreadable")
        return result
    if not await lock.try_acquire():
        log_event(logger, "migration.gitlab_system_notes_requeue.skipped", level=logging.WARNING, reason="no_lease")
        return result

    result.ran = True
    try:
        # Again, under the lease: another replica may have finished while this one waited for it.
        try:
            flag = await config_service.get_config(FLAG_KEY, use_cache=False, raise_on_error=True)
            pending = await config_service.list_keys_in_directory(OUTBOX_DIRECTORY)
        except Exception as exc:
            error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.skipped", exc, level=logging.WARNING,
                                    include_error_text=False, reason="state_unreadable")
            return result
        done = isinstance(flag, dict) and flag.get("done") is True
        complete = True
        # Before the walk's own reads: a failure there must not hold back events that only wait to be sent again.
        if pending:
            complete = await _drain_outbox(config_service, graph_provider, kafka_service, lock, logger, pending,
                                           pause_seconds)
        if done:
            result.complete = complete
            if pending:
                log_event(logger, "migration.gitlab_system_notes_requeue.drained", entries=len(pending),
                          complete=complete)
            return result
        try:
            progress = await config_service.get_config(PROGRESS_KEY, use_cache=False, raise_on_error=True)
            apps = await _list_apps(graph_provider)
        except Exception as exc:
            error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.skipped", exc, level=logging.WARNING,
                                    include_error_text=False, reason="state_unreadable")
            result.complete = False
            return result
        raw = progress.get("cursors") if isinstance(progress, dict) else None
        cursors: dict[str, str] = {k: v for k, v in (raw or {}).items() if isinstance(k, str) and isinstance(v, str)}
        for app in apps:
            org_id, connector_id, connector_type = _org_of(app), app.get("_key") or app.get("id"), _type_of(app)
            if connector_type not in _CONNECTOR_TYPES or not org_id or not connector_id:
                continue
            state = connector_state(app)
            if state in (ConnectorState.DELETING, ConnectorState.REMOVED):
                continue
            if state is not ConnectorState.ACTIVE:
                # Not walked, and the run is not done: its events would be held, not acted on.
                result.skipped_off += 1
                complete = False
                continue
            try:
                complete = await _walk_connector(
                    config_service, graph_provider, kafka_service, lock, logger, org_id=str(org_id),
                    connector_id=str(connector_id), connector_type=connector_type, cursors=cursors, result=result,
                    pause_seconds=pause_seconds,
                ) and complete
            except _LeaseLost:
                raise
            except Exception as exc:
                complete = False
                error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.connector_failed", exc,
                                        include_error_text=False, connector_id=connector_id)
        if complete and not await _save(config_service, FLAG_KEY, {
            "done": True, "requeued": result.requeued, "timestamp": get_epoch_timestamp_in_ms(),
        }):
            # Not done: the next start finds no flag and walks again.
            log_event(logger, "migration.gitlab_system_notes_requeue.flag_not_saved", level=logging.WARNING)
            complete = False
        result.complete = complete
    except _LeaseLost:
        log_event(logger, "migration.gitlab_system_notes_requeue.lease_lost", level=logging.WARNING)
        result.complete = False
    finally:
        await lock.release()
    log_event(logger, "migration.gitlab_system_notes_requeue.end", records=result.requeued, events=result.events,
              skipped_off=result.skipped_off, complete=result.complete)
    return result


async def run_gitlab_system_notes_requeue_at_startup(
    config_service: ConfigurationService, graph_provider: IGraphDBProvider, kafka_service: Any, logger: logging.Logger,
    *, redis_config: Any,
) -> RequeueResult:
    """The startup call: the migration under its own Redis leader lease, closed when it ends."""
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )

    lock = VectorMembershipBackfillLeaderLock(
        logger, redis_config, f"gitlab_system_notes_requeue:{uuid4().hex}", ttl_seconds=LEASE_TTL_SECONDS, key=LEASE_KEY,
    )
    try:
        return await run_gitlab_system_notes_requeue(config_service, graph_provider, kafka_service, logger, lock=lock)
    finally:
        await lock.close()
