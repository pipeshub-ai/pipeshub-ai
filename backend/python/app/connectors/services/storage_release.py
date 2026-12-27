"""Durable release of a deleted connector's blob storage.

Deleting a connector or KB ends with ``StorageCleanupHelper.release_connector_storage``:
shared content is handed over to a surviving holder, then the connector's
storage is deleted, and nothing is deleted if any handover failed. A connector's
credentials are deleted with it. The intent is recorded before the graph delete,
because afterwards nothing else knows which connector's storage is owed, and
cleared only once a release completed.
``StorageReleaseReconciler`` retries whatever is left, from the connectors
service, under a Redis leader lease like the trash purge.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import delete_config_confirmed
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.core.base.token_service.oauth_revoke import (
    revoke_connector_grant,
    revoke_user_connection_grant,
)
from app.connectors.core.base.user_access import (
    delete_all_connections,
    list_connections,
)
from app.connectors.core.base.version_time import drop_version_time_demand
from app.connectors.core.sync.sync_coordinator import leader_owner_identity
from app.connectors.services.connector_intents import (
    ConnectorIntentStore,
    exists_in_any_org,
)
from app.connectors.services.conversation_redaction_intents import (
    record_redaction_intent,
    settle_after_delete,
)
from app.connectors.services.delete_notices import INTENT_FIELDS, DeleteNotices
from app.connectors.services.paid_results_cleanup import connector_record_ids
from app.connectors.services.vector_cleanup_events import (
    build_connector_cleanup_events,
    build_gone_connector_cleanup_events,
    log_cleanup_publish_failure,
)
from app.connectors.sources.localKB.handlers.delete_lease import (
    FINISHER_OWNER,
    hold_delete_lease,
    lease_is_held,
)
from app.core.org_context import for_org, spawn_in_request
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.modules.record_metadata.schemas import delete_connector_schemas
from app.services.cache.invalidation_hooks import (
    notify_principals_changed,
    retire_connector_epoch,
)
from app.services.graph_db.common.utils import held_by_another_org
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.messaging.lanes.lifecycle import free_lane_of_deleted_connector
from app.services.messaging.utils import MessagingUtils
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.services.kafka_service import KafkaService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PENDING_DIRECTORY = "/services/storageRelease/pending/"
LEADER_KEY = "storage_release:leader"
# An intent no attempt has touched yet is left this long to the delete that
# recorded it, which may still be running.
GRACE_MS = 15 * 60 * 1000
# Wait after a failed attempt, doubled per attempt up to the cap. Never given
# up: a release blocked by an older storage service completes once it upgrades.
RETRY_MS = 5 * 60 * 1000
RETRY_CAP_MS = 6 * 60 * 60 * 1000
# An intent whose app still exists is dropped (its delete was reverted) only
# after this long: a KB has no DELETING status while its delete runs.
STALE_MS = 24 * 60 * 60 * 1000
TICK_SECONDS = 5 * 60.0
STARTUP_GRACE_SECONDS = 120.0
LEASE_TTL_SECONDS = 30 * 60
# The leader lock is renewed this often while a KB delete is finished, so a long delete never
# lets a second replica start the same one.
HEARTBEAT_SECONDS = 5 * 60.0
_MAX_BACKOFF_MULTIPLIER = 4


class StorageReleaseIntentError(Exception):
    """The intent could not be recorded; the deletion must not go ahead."""


_STORE = ConnectorIntentStore(PENDING_DIRECTORY, StorageReleaseIntentError, "storage release", keep_first=INTENT_FIELDS)


async def record_pending_storage_release(
    config_service: ConfigurationService, *, org_id: str, connector_id: str, now_ms: int | None = None,
    **fields: Any,  # noqa: ANN401 - what the delete notices need once the app is gone (delete_notices.intent_fields)
) -> None:
    """Raises ``StorageReleaseIntentError`` when the KV store refuses the write."""
    await _STORE.record(config_service, org_id=org_id, connector_id=connector_id, now_ms=now_ms, **fields)


async def clear_pending_storage_release(config_service: ConfigurationService, intent: dict[str, Any]) -> bool:
    return await _STORE.clear(config_service, intent)


async def read_pending_storage_release(
    config_service: ConfigurationService, org_id: str, connector_id: str,
) -> dict[str, Any] | None:
    """The org's pending release of the connector, or None. Raises when the store cannot answer."""
    return await _STORE.read(config_service, org_id, connector_id)


async def list_pending_storage_releases(config_service: ConfigurationService) -> list[dict[str, Any]]:
    return await _STORE.list(config_service)


def retry_delay_ms(attempts: int) -> int:
    return min(RETRY_MS * (2 ** attempts), RETRY_CAP_MS)


async def _revoke_vendor_grants(logger: Logger, config_service: ConfigurationService, connector_id: str) -> None:
    """Before the credentials go, so the tokens are still there to revoke. Never raises."""
    try:
        for connection in await list_connections(config_service, connector_id):
            await revoke_user_connection_grant(config_service, connector_id, connection, logger)
    except Exception as exc:
        logger.warning("vendor_revoke connector=%s users not listed: %s", connector_id, type(exc).__name__)
    await revoke_connector_grant(config_service, connector_id, logger)


async def delete_connector_credentials(
    logger: Logger, config_service: ConfigurationService, connector_id: str,
) -> bool:
    """Whether the connector's credentials, and every other key it kept under its own
    directory, are gone. Never raises."""
    directory = f"/services/connectors/{connector_id}/"
    key = f"{directory}config"
    await _revoke_vendor_grants(logger, config_service, connector_id)
    try:
        # Each user's own credential for a per-user connector goes with the connector's.
        users_gone = await delete_all_connections(config_service, connector_id)
        gone = await delete_config_confirmed(config_service, key) and users_gone
        # What a connector stored for itself between syncs (Slack's pending threads, metadata
        # schemas) belongs to no other connector and would outlive this one.
        for leftover in await config_service.list_keys_in_directory(directory):
            gone = await delete_config_confirmed(config_service, leftover) and gone
        # The ids of its records waiting for a version-time read go too (they would expire with their TTL).
        await drop_version_time_demand([connector_id])
        if gone:
            return True
    except SecretUnavailable:
        raise
    except Exception:
        logger.warning("Connector credentials not confirmed deleted | connector=%s", connector_id, exc_info=True)
        return False
    logger.warning("Connector credentials not deleted | connector=%s", connector_id)
    return False


async def release_connector_storage(
    logger: Logger,
    helper: StorageCleanupHelper,
    config_service: ConfigurationService,
    *,
    org_id: str,
    connector_id: str,
    org_config_service: ConfigurationService | None = None,
    intent: dict[str, Any] | None = None,
    now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
    notices: DeleteNotices | None = None,
) -> bool:
    """Run one release and settle its intent: cleared when it completed,
    rescheduled with backoff when it did not. ``org_config_service`` holds the
    connector's credentials; None when it has none (a KB). ``notices`` tells
    people when a long delete is done or keeps failing. Never raises."""
    unread = False
    if intent is None:
        # Read before the release: a delete recorded while it runs is not settled by it.
        try:
            intent = await _STORE.read(config_service, org_id, connector_id)
        except Exception:
            unread = True
            logger.warning("Storage release intent not read | org=%s connector=%s", org_id, connector_id, exc_info=True)
    try:
        result = await helper.release_connector_storage(org_id, connector_id)
        completed = result.completed
    except Exception:
        logger.exception("Storage release raised | org=%s connector=%s", org_id, connector_id)
        completed = False
    # Attempted whatever the storage did, so a stuck handover never keeps them.
    if org_config_service is not None and not await delete_connector_credentials(
        logger, org_config_service, connector_id
    ):
        completed = False
    # The schema registry writes through the service-wide store, for KBs as for connectors.
    try:
        if not await delete_connector_schemas(config_service, connector_id):
            logger.warning("Metadata schemas not deleted | connector=%s", connector_id)
            completed = False
    except Exception:
        logger.warning("Metadata schemas not deleted | connector=%s", connector_id, exc_info=True)
        completed = False
    # The delete retired it already; again here, so a store that failed then is retried with the intent.
    if not await retire_connector_epoch(connector_id, org_id):
        completed = False
    try:
        if completed:
            if not unread and (intent is None or await clear_pending_storage_release(config_service, intent)):
                logger.info("Storage release intent cleared | org=%s connector=%s", org_id, connector_id)
                if notices is not None and intent is not None:
                    await notices.removed(intent, now_ms())
                return True
            # Held back like a failed attempt: released again at once, it would keep every later intent waiting.
            logger.warning("Storage release intent not cleared | org=%s connector=%s", org_id, connector_id)
            completed = False
        if unread:
            return False  # what was recorded is still there
        current = intent or {"orgId": org_id, "connectorId": connector_id, "requestedAt": now_ms()}
        attempts = int(current.get("attempts") or 0)
        wait = retry_delay_ms(attempts)
        if await _STORE.reschedule(config_service, current, next_attempt_at=now_ms() + wait) and notices is not None:
            await notices.rescheduled(current)
        logger.warning(
            "Storage release kept for retry | org=%s connector=%s attempts=%d retry_in_s=%d",
            org_id, connector_id, attempts + 1, wait // 1000,
        )
    except Exception:
        logger.warning(
            "Storage release intent not updated | org=%s connector=%s", org_id, connector_id, exc_info=True,
        )
    return completed


class StorageReleaseReconciler:
    """Each tick settles at most one due intent left by a delete that did not
    finish its storage release."""

    def __init__(
        self,
        *,
        logger: Logger,
        graph_provider: IGraphDBProvider,
        config_service: ConfigurationService,
        lock: LeaderLock,
        now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
        config_service_for: Callable[[str], Awaitable[ConfigurationService]] | None = None,
        finish_kb_delete: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        finish_connector_delete: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        lease_held: Callable[[str], Awaitable[bool]] | None = None,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        notices: DeleteNotices | None = None,
    ) -> None:
        self.logger = logger
        self.notices = notices
        self.finish_kb_delete = finish_kb_delete
        self.finish_connector_delete = finish_connector_delete
        self.lease_held = lease_held
        self.heartbeat_seconds = heartbeat_seconds
        self.graph = graph_provider
        self.config_service = config_service
        self.lock = lock
        self.now_ms = now_ms
        self.config_service_for = config_service_for

    async def tick(self) -> str:
        """``not_leader``, ``idle``, ``released``, ``retrying``, ``dropped`` or ``deleted``."""
        if not await self.lock.try_acquire():
            return "not_leader"
        now = self.now_ms()
        unread: Exception | None = None
        read_any = False
        for intent in await list_pending_storage_releases(self.config_service):
            requested = int(intent.get("requestedAt") or 0)
            if not intent.get("attempts") and requested > now - GRACE_MS:
                continue
            if int(intent.get("nextAttemptAt") or 0) > now:
                continue
            org_id, connector_id = str(intent.get("orgId") or ""), str(intent["connectorId"])
            if not org_id:
                self.logger.warning("Storage release intent has no org; skipped | connector=%s", connector_id)
                continue
            # Raised, not None: a failed read must never pass for a gone app. Read in the intent's org: a store that
            # scopes reads by org answers None for an id only another org holds, and the others answer its app.
            try:
                with for_org(org_id, job="storage_release"):
                    app = await self.graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
                    foreign = app is not None and await held_by_another_org(self.graph, connector_id, app, org_id)
                if app is None:
                    # Credentials are keyed by the connector alone, so an id another org holds keeps them: the read
                    # above answers None for it in a store that scopes reads by org. Only whether it exists is used.
                    elsewhere = await exists_in_any_org(self.graph, connector_id)
            except Exception as e:
                # Kept, and no other org's release waits for it.
                unread = e
                self.logger.warning(
                    "Storage release kept; its connector could not be read | org=%s connector=%s error=%s",
                    org_id, connector_id, type(e).__name__,
                )
                continue
            read_any = True
            if foreign:
                self.logger.warning(
                    "Storage release skipped; the connector is another org's | org=%s connector=%s", org_id, connector_id,
                )
                if requested > now - STALE_MS:
                    continue
                # It can never be settled.
                if await clear_pending_storage_release(self.config_service, intent):
                    return "dropped"
                continue
            if app is not None:
                if app.get("status") == APP_STATUS_DELETING:
                    finisher = self.finish_kb_delete if app.get("type") == Connectors.KNOWLEDGE_BASE.value else self.finish_connector_delete
                    if finisher is None:
                        continue
                    outcome = await self._finish_kb_delete(finisher, intent, org_id, connector_id)
                    if outcome is None:
                        continue
                    return outcome
                if requested > now - STALE_MS:
                    continue
                if not await clear_pending_storage_release(self.config_service, intent):
                    # "dropped" would look again at once, and find the same intent before the later ones.
                    self.logger.warning(
                        "Storage release intent not cleared | org=%s connector=%s", org_id, connector_id,
                    )
                    continue
                self.logger.info(
                    "Storage release intent dropped; the connector still exists | org=%s connector=%s",
                    org_id, connector_id,
                )
                return "dropped"
            self.logger.info(
                "Storage release retried | org=%s connector=%s attempts=%d",
                org_id, connector_id, int(intent.get("attempts") or 0),
            )
            try:
                org_config = None if elsewhere else (
                    await self.config_service_for(org_id) if self.config_service_for else self.config_service
                )
            except Exception:
                self.logger.warning(
                    "Storage release kept for retry; the org's config is unavailable | org=%s connector=%s",
                    org_id, connector_id, exc_info=True,
                )
                await self._reschedule(intent, now)
                return "retrying"
            helper = StorageCleanupHelper(self.logger, self.graph, self.config_service)
            try:
                with for_org(org_id, job="storage_release"):
                    done = await release_connector_storage(
                        self.logger, helper, self.config_service,
                        org_id=org_id, connector_id=connector_id, org_config_service=org_config,
                        intent=intent, now_ms=self.now_ms, notices=self.notices,
                    )
            finally:
                await helper.close()
            return "released" if done else "retrying"
        if unread is not None and not read_any:
            # The store, not one connector: the loop backs off.
            raise unread
        return "idle"


    async def _finish_kb_delete(self, finisher: Callable[[str, str], Awaitable[dict[str, Any]]], intent: dict[str, Any], org_id: str, kb_id: str) -> str | None:
        """Complete the delete of a KB or connector stuck DELETING, after the grace period. None: a delete is under way."""
        # A hint only: correctness never depends on it (the cascade is idempotent). Read in the intent's org, as the delete
        # wrote it: a store that keys settings by org refuses the read without one, and a failed read counts as held.
        if self.lease_held is not None:
            with for_org(org_id, job="storage_release"):
                held = await self.lease_held(kb_id)
            if held:
                self.logger.info("Interrupted delete not resumed yet: its lease is held | org=%s connector=%s", org_id, kb_id)
                return None
        attempts = int(intent.get("attempts") or 0)
        self.logger.info("Interrupted delete resumed | org=%s connector=%s attempts=%d", org_id, kb_id, attempts)

        async def keep_leadership() -> None:
            while True:
                await asyncio.sleep(self.heartbeat_seconds)
                try:
                    await self.lock.refresh()
                except Exception:
                    self.logger.warning("Could not renew the storage-release leader lock", exc_info=True)

        heartbeat = spawn_in_request(keep_leadership(), name="storage-release-heartbeat")
        try:
            # This loop runs detached, with no ambient org; the delete's org-checked graph calls need the intent's.
            with for_org(org_id, job="storage_release"):
                result = await finisher(org_id, kb_id)
        except Exception:
            self.logger.exception("Interrupted delete could not be resumed | org=%s connector=%s", org_id, kb_id)
            result = {"success": False}
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat
        if result.get("success"):
            # The storage release is owed still; the next pass finds the KB gone and runs it.
            return "deleted"
        self.logger.warning(
            "Interrupted delete still unfinished; kept for retry | org=%s connector=%s attempts=%d retry_in_s=%d",
            org_id, kb_id, attempts + 1, retry_delay_ms(attempts) // 1000,
        )
        await self._reschedule(intent, self.now_ms())
        return "retrying"

    async def _reschedule(self, intent: dict[str, Any], now: int) -> None:
        """An intent that cannot be updated stays as it is, and is tried again at the next tick."""
        try:
            if await _STORE.reschedule(
                self.config_service, intent, next_attempt_at=now + retry_delay_ms(int(intent.get("attempts") or 0)),
            ) and self.notices is not None:
                await self.notices.rescheduled(intent)
        except Exception:
            self.logger.warning("Storage release intent not updated | connector=%s", intent.get("connectorId"), exc_info=True)


def _kb_finisher(
    logger: Logger,
    graph_provider: IGraphDBProvider,
    kafka_service: KafkaService,
    config_service: ConfigurationService,
) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    # Deferred: the KB service imports this module.
    from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService

    return KnowledgeBaseService(logger, graph_provider, kafka_service, config_service=config_service).finish_delete


async def _pushed_files_removed(
    config_service: ConfigurationService, logger: Logger, org_id: str, app: dict[str, Any], connector_id: str,
) -> bool:
    """A local repository's pushed files go before its graph rows, as in the delete event: nothing could say whose they were."""
    # Imported when used: the local repository loads its connector, which this module does not otherwise need.
    from app.connectors.sources.local_repo.cleanup import remove_mirror
    from app.connectors.sources.local_repo.store import LOCAL_REPO_CONNECTOR_NAME

    if app.get("type") != LOCAL_REPO_CONNECTOR_NAME:
        return True
    return await remove_mirror(config_service, logger, org_id, app.get("createdBy"), connector_id)


def _connector_finisher(
    logger: Logger,
    graph_provider: IGraphDBProvider,
    kafka_service: KafkaService,
    on_deleted: Callable[[str, str], Awaitable[None]] | None = None,
    config_service: ConfigurationService | None = None,
) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    """The rest of a connector delete whose event could not finish it: the graph delete (it picks up where it stopped), then the vector-cleanup events
    and ``on_deleted(org_id, connector_id)``. The storage release is the next pass's. Never raises."""
    async def finish(org_id: str, connector_id: str) -> dict[str, Any]:
        # Taken only when nobody holds it, and held to the end: a delete event that fails puts the connector back, which must
        # not happen while the rows go here.
        async with hold_delete_lease(
            config_service, connector_id, f"{FINISHER_OWNER}{uuid4().hex}", logger, exclusive=True,
        ) as ours:
            if not ours:
                logger.info("Interrupted delete not resumed yet: another delete holds its lease | org=%s connector=%s", org_id, connector_id)
                return {"success": False}
            return await finish_held(org_id, connector_id)

    async def finish_held(org_id: str, connector_id: str) -> dict[str, Any]:
        try:
            # As the delete event does, before the graph rows go: nothing can list the records after.
            record_ids = (
                await connector_record_ids(graph_provider, config_service, logger, org_id, connector_id, raise_on_error=True)
                if config_service is not None else []
            )
            # Read under the lease, right before the rows go: a delete event that failed before it has put the connector back.
            app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if app is not None and app.get("status") != APP_STATUS_DELETING:
                logger.warning("Interrupted delete left alone; the connector was put back | org=%s connector=%s", org_id, connector_id)
                return {"success": False}
            if app is not None and config_service is not None and not await _pushed_files_removed(
                config_service, logger, org_id, app, connector_id,
            ):
                return {"success": False}
            # Before the graph rows go: nothing can list the records after. Raises, which leaves the delete unfinished.
            redaction_keys = (
                await record_redaction_intent(config_service, org_id=org_id, connector_id=connector_id, record_ids=record_ids)
                if config_service is not None else []
            )
            try:
                result = await graph_provider.delete_connector_instance(connector_id=connector_id, org_id=org_id)
            finally:
                await notify_principals_changed(org_id)
            if config_service is not None:
                # Whatever the outcome: only records the graph no longer holds are redacted and purged.
                await settle_after_delete(config_service, graph_provider, logger, redaction_keys)
            if result.get("success"):
                events = build_connector_cleanup_events(
                    org_id=org_id, connector_id=connector_id,
                    vector_membership_backfilled=result.get("vector_membership_backfilled", False),
                    vector_membership_backfill_exhausted=result.get("vector_membership_backfill_exhausted", False),
                    connector_name=result.get("connector_name"), record_group_ids=result.get("record_group_ids"),
                    virtual_record_ids=result.get("virtual_record_ids", []),
                )
            elif await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) is None:
                # Gone already (its answer was lost, or a redelivery finished it). No app doc to name it by: the name only picks
                # a collection, and the purge spans them all.
                events = build_gone_connector_cleanup_events(org_id=org_id, connector_id=connector_id, connector_name=None)
            else:
                return {"success": False}
            for event in events:
                try:
                    if await kafka_service.publish_event("record-events", event) is False:
                        raise RuntimeError("the message broker did not accept the event")
                except Exception as e:
                    log_cleanup_publish_failure(logger, event, f"connector {connector_id}", e)
            await free_lane_of_deleted_connector(logger, connector_id)
            if on_deleted is not None:
                # Still a success: a failed finish runs the whole graph delete again, and what the hook
                # cleans is healed by the next connector delete of the org.
                try:
                    await on_deleted(org_id, connector_id)
                except Exception:
                    logger.warning("connector_deleted_hook failed | org=%s connector=%s", org_id, connector_id, exc_info=True)
            return {"success": True}
        except Exception:
            logger.exception("Connector delete could not be finished | org=%s connector=%s", org_id, connector_id)
            return {"success": False}

    return finish


async def run_storage_release_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    config_service_for: Callable[[str], Awaitable[ConfigurationService]] | None = None,
    on_connector_deleted: Callable[[str, str], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"storage-release:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    waiting = False  # logged once per wait, not every tick
    backoff = 1
    try:
        while True:
            try:
                if lock is None:
                    lock = VectorMembershipBackfillLeaderLock(
                        logger,
                        await MessagingUtils._get_redis_config(app_container),
                        owner,
                        ttl_seconds=LEASE_TTL_SECONDS,
                        key=LEADER_KEY,
                    )
                reconciler = StorageReleaseReconciler(
                    logger=logger, graph_provider=graph_provider,
                    config_service=app_container.config_service(), lock=lock,
                    config_service_for=config_service_for,
                    finish_kb_delete=_kb_finisher(
                        logger, graph_provider, app_container.kafka_service(), app_container.config_service(),
                    ),
                    finish_connector_delete=_connector_finisher(
                        logger, graph_provider, app_container.kafka_service(), on_connector_deleted,
                        app_container.config_service(),
                    ),
                    lease_held=lambda kb_id: lease_is_held(app_container.config_service(), kb_id),
                    notices=DeleteNotices(app_container.kafka_service(), logger),
                )
                outcome = await reconciler.tick()
                if outcome == "not_leader" and not waiting:
                    logger.info(
                        "Storage release waits for its leader lease (another holder, or the store is down) | ttl_s=%d",
                        LEASE_TTL_SECONDS,
                    )
                waiting = outcome == "not_leader"
                backoff = 1
                if outcome in ("released", "dropped", "deleted"):
                    # More may be due; look again without waiting a full tick.
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Storage release tick failed")
                if lock is not None:
                    await lock.close()
                    lock = None
                backoff = min(backoff * 2, _MAX_BACKOFF_MULTIPLIER)
            await sleep(TICK_SECONDS * backoff)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()
