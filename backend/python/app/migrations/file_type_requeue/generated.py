"""A second pass of the file-type re-queue: generated code a connector now indexes symbols-only.

Before "Index Generated Code" existed (or while it was off), the indexer refused a file its generator marked (protoc's
``DO NOT EDIT`` header) as FILE_TYPE_NOT_SUPPORTED with ``GENERATED_FILE_SKIPPED``. Its sha does not change, so no sync
event brings it back. This pass re-queues those records once per connector and rules key (``path_policy.rules_key``) when
the connector's switch is on, through the first pass's machinery: the compare-and-set out of FILE_TYPE_NOT_SUPPORTED, the
outbox and its drain, manual-mode parking and the leader lease. A record the indexer refuses again (a minified body has the
same reason) keeps that reason, and the flag stops another pass.

A connector whose switch is off has its flag set to the "off" key, so turning it on later runs the pass again. Turning it
off re-queues nothing here: the walk the toggle starts removes the path-generated records and saves the rest, and the
save re-indexes each one stored symbols-only (a header-detected file is then refused as before the switch; a file only a nested rule kept is indexed in full).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordTypes
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.code_indexing_flags import (
    GENERATED_SWITCH_CONNECTORS,
    generated_code_on,
)
from app.core.org_context import for_org
from app.migrations.file_type_requeue.migration import (
    RequeueResult,
    _drain_outbox,
    _LeaseLost,
    _list_apps,
    _org_of,
    _parks_everything,
    _save_entry,
    _walk_connector,
)
from app.modules.indexing.connector_off_events import ConnectorState, connector_state
from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION
from app.modules.parsers.code_parser.routing import name_skip
from app.utils.error_class import log_failure
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import GENERATED_FILE_SKIPPED

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.models.entities import Record
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["FLAG_PREFIX", "LEASE_KEY", "OUTBOX_DIRECTORY", "is_generated_selected", "run_generated_requeue"]

FLAG_PREFIX = "/migrations/generated_code_requeue/"
OUTBOX_DIRECTORY = "/migrations/generated_code_requeue_outbox/"
LEASE_KEY = "pipeshub:migrations:generated_code_requeue"
LEASE_TTL_SECONDS = 600
#: How often the connector service looks for a connector whose switch was turned on (``connectors_main``).
INTERVAL_SECONDS = 600


def _rules_key(on: bool) -> str:  # noqa: FBT001 - one flag, read as the switch
    """``path_policy.rules_key`` for the switch alone (the key a walk under that switch stamps)."""
    return f"{BUILTIN_RULES_VERSION}:g{int(on)}"


def is_generated_selected(record: Record, row: dict[str, Any]) -> tuple[bool, str | None]:
    """A code file refused as generated whose name does not refuse it again (a lock file, ``.min.js``, a map or snapshot)."""
    if record.is_internal or record.is_placeholder or record.is_deleted or row.get("isInternal") or row.get("isPlaceholder"):
        return False, None
    return (
        row.get("recordType") == RecordTypes.CODE_FILE.value
        and row.get("reason") == GENERATED_FILE_SKIPPED
        and name_skip(row.get("recordName")) is None
    ), None


async def run_generated_requeue(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    kafka_service: Any,  # the connectors service's messaging service
    logger: Logger,
    *,
    lock: LeaderLock,
    pause_seconds: float = 0.5,
) -> RequeueResult:
    """One look at every code connector: re-queue the generated files of those whose switch is on and whose flag is another key."""
    result = RequeueResult()
    try:
        apps = [a for a in await _list_apps(graph_provider) if str(a.get("type") or "") in GENERATED_SWITCH_CONNECTORS]
    except Exception as exc:
        log_failure(logger, "generated_code_requeue.connectors_unread", exc, level=logging.WARNING, include_error_text=False)
        return result
    try:
        pending = await config_service.list_keys_in_directory(OUTBOX_DIRECTORY)
    except Exception as exc:
        log_failure(logger, "generated_code_requeue.outbox_unlisted", exc, level=logging.WARNING, include_error_text=False)
        pending = []
    due: list[tuple[dict[str, Any], str]] = []
    for app in apps:
        connector_id, org_id = app.get("_key") or app.get("id"), _org_of(app)
        if not connector_id or not org_id or connector_state(app) in (ConnectorState.DELETING, ConnectorState.REMOVED):
            continue
        try:
            with for_org(org_id, job="generated_code_requeue"):
                on = await generated_code_on(
                    config_service, str(app.get("type")), connector_id,
                    not_before_ms=app.get(ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT),
                )
                flag = await config_service.get_config(f"{FLAG_PREFIX}{connector_id}", use_cache=False, raise_on_error=True)
        except Exception as exc:
            log_failure(logger, "generated_code_requeue.settings_unread", exc, level=logging.WARNING, include_error_text=False,
                        connector_id=connector_id)
            continue
        key = _rules_key(on)
        stored = flag.get("rules") if isinstance(flag, dict) else None
        # A filter save after the pass (an on-off-on toggle inside one look) runs it again: files refused while off are back.
        ran_at = flag.get("timestamp") if isinstance(flag, dict) else None
        saved_after = ran_at is not None and (app.get(ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT) or 0) > ran_at
        if on and (stored != key or saved_after):
            due.append((app, key))
        elif not on and stored not in (None, key):
            # Off now: a later "on" must run the pass again.
            await _save_entry(config_service, f"{FLAG_PREFIX}{connector_id}", {"rules": key, "timestamp": get_epoch_timestamp_in_ms()})
    if not due and not pending:
        return result
    if not await lock.try_acquire():
        logger.info("Generated-code re-queue skipped: the lease is held elsewhere or the lock backend is unavailable")
        return result
    result.ran = True
    complete = True
    try:
        if pending:
            complete = await _drain_outbox(config_service, graph_provider, kafka_service, lock, logger, pending)
        for app, key in due:
            connector_id, org_id = app.get("_key") or app.get("id"), _org_of(app)
            connector_type = str(app.get("type") or "").replace(" ", "").lower()
            # Before the settings are read: a save after this instant is newer than the pass and runs it again.
            started = get_epoch_timestamp_in_ms()
            try:
                with for_org(org_id, job="generated_code_requeue"):
                    manual, files_off = await _parks_everything(config_service, connector_type, connector_id, logger)
                sent_all = await _walk_connector(
                    config_service, graph_provider, kafka_service, lock, logger,
                    org_id=org_id, connector_id=connector_id, connector_type=connector_type,
                    manual=manual, files_off=files_off, parked_connector=False, disabled=frozenset(), result=result,
                    pause_seconds=pause_seconds, select=is_generated_selected, outbox=OUTBOX_DIRECTORY,
                )
            except _LeaseLost:
                raise
            except Exception as exc:
                sent_all = False
                # Retried on the next look.
                log_failure(logger, "generated_code_requeue.connector_failed", exc, level=logging.WARNING, include_error_text=False,
                            connector_id=connector_id)
            if sent_all:
                # Only once every page was sent: a pass cut short runs again, and moves nothing twice.
                await _save_entry(config_service, f"{FLAG_PREFIX}{connector_id}", {
                    "rules": key, "requeued": result.requeued, "parked": result.parked, "timestamp": started,
                })
            complete = complete and sent_all
    except _LeaseLost:
        logger.warning("Generated-code re-queue stopped: the lease was lost; the next look resumes it")
        complete = False
    finally:
        await lock.release()
    result.complete = complete
    logger.info("Generated-code re-queue: %d record(s) queued, %d left for manual indexing", result.requeued, result.parked)
    return result
