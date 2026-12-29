"""Durable release of a deleted connector's blob storage.

Deleting a connector or KB ends with ``StorageCleanupHelper.release_connector_storage``:
shared content is handed over to a surviving holder, then the connector's
storage is deleted, and nothing is deleted if any handover failed. A connector's
credentials are deleted with it. The intent is recorded before the graph delete,
because afterwards nothing else knows which connector's storage is owed, and
cleared only once a release completed.
``StorageReleaseReconciler`` retries whatever is left, from the connectors
service, under a Redis leader lease like the trash purge.

A connector's intent is recorded by the delete request, and is also what makes
sure that its delete ends: ``state`` says how far it got (below), and the loop
starts every delete that nobody is running (``EventService._handle_delete``).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import delete_config_confirmed
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.content_cache.source_choice import owed_keys_of_connector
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
    owner_of,
)
from app.connectors.services.delete_notices import (
    INTENT_FIELDS,
    DeleteNotices,
    intent_fields,
)
from app.connectors.services.owed_files import send_owed_files
from app.connectors.sources.localKB.handlers.delete_lease import (
    lease_is_held,
    lease_key,
)
from app.core.org_context import for_org, spawn_in_request
from app.core.org_jobs import for_each_org
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.modules.record_metadata.schemas import delete_connector_schemas
from app.services.cache.invalidation_hooks import retire_connector_epoch
from app.services.graph_db.common.utils import held_by_another_org
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.messaging.utils import MessagingUtils
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.store_deadline import statement_limit
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.services.kafka_service import KafkaService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PENDING_DIRECTORY = "/services/storageRelease/pending/"
# Says that a request marked, or was about to mark, a connector whose delete was not confirmed yet: a last check could still refuse
# it. Only a recorded intent confirms it.
UNCONFIRMED_DIRECTORY = "/services/storageRelease/unconfirmed/"
# Far longer than any outage a leftover mark has to wait out.
_UNCONFIRMED_TTL_SECONDS = 30 * 24 * 60 * 60
# Another write may hold the connector: the loop does not wait for it, the next search tries again.
_CLEAR_MARK_SECONDS = 60.0
LEADER_KEY = "storage_release:leader"
# An intent no attempt has touched yet is left this long to the delete that
# recorded it, which may still be running.
GRACE_MS = 15 * 60 * 1000
# The same for an intent with a ``state``: whoever works on one holds the delete lease, so this only leaves the delete
# event the time to arrive.
STATE_GRACE_MS = 60 * 1000
# Wait after a failed attempt, doubled per attempt up to the cap. Never given
# up: a release blocked by an older storage service completes once it upgrades.
RETRY_MS = 5 * 60 * 1000
RETRY_CAP_MS = 6 * 60 * 60 * 1000
# An intent whose app still exists is dropped (its delete was reverted) only
# after this long: a KB has no DELETING status while its delete runs.
STALE_MS = 24 * 60 * 60 * 1000
TICK_SECONDS = 5 * 60.0
STARTUP_GRACE_SECONDS = 120.0
# A leader that dies without releasing the lock (kill -9, a lost host) holds the work up no longer than this.
LEASE_TTL_SECONDS = 120
# The leader renews the lock this often as long as its loop runs, so a round of any length keeps it. Two leaders would do
# no harm: each piece of work is claimed or done idempotently.
RENEW_SECONDS = 30.0
# How often connectors marked DELETING without an intent are looked for (and at the loop's first tick).
SEARCH_SECONDS = 15 * 60.0
_MAX_BACKOFF_MULTIPLIER = 4

# How far a connector's delete got (``state`` of its intent). An intent of a knowledge base, or one an earlier version
# recorded, has none. Moved by compare-and-set only, so of a run that wants to delete and one that puts back, one wins.
ASKED = "asked"  # confirmed; no run has begun to delete anything
DELETE_BEGUN = "deleting"  # part of it may be gone: never put back
PUT_BACK = "putBack"  # nothing was deleted and it is being put back: no run may start
ROWS_GONE = "deleted"  # its graph rows are gone and the cleanup events sent; its stored files and credentials are owed
UNFINISHED = frozenset({ASKED, DELETE_BEGUN, PUT_BACK})


class StorageReleaseIntentError(Exception):
    """The intent could not be recorded; the deletion must not go ahead."""


class _StorageReleases(ConnectorIntentStore):
    def _combined(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """A delete can be asked for again while an earlier request's run has begun: a sync wrote over the mark. What that
        run removed is gone whatever the newer entry says, so together they are a delete that has begun."""
        combined = super()._combined(entries)
        if combined.get("state") == ASKED and any(e.get("state") in (None, DELETE_BEGUN, ROWS_GONE) for e in entries):
            combined["state"] = DELETE_BEGUN
        return combined


_STORE = _StorageReleases(PENDING_DIRECTORY, StorageReleaseIntentError, "storage release", keep_first=INTENT_FIELDS)


async def record_pending_storage_release(
    config_service: ConfigurationService, *, org_id: str, connector_id: str, now_ms: int | None = None,
    **fields: Any,  # noqa: ANN401 - what the delete notices need once the app is gone (delete_notices.intent_fields)
) -> None:
    """Raises ``StorageReleaseIntentError`` when the KV store refuses the write."""
    await _STORE.record(config_service, org_id=org_id, connector_id=connector_id, now_ms=now_ms, **fields)


async def note_unconfirmed_delete(config_service: ConfigurationService, org_id: str, connector_id: str) -> None:
    """Raises ``StorageReleaseIntentError`` when it is not certainly stored. It is never taken back: beside an intent it says nothing."""
    if not await config_service.set_config(
        f"{UNCONFIRMED_DIRECTORY}{org_id}/{connector_id}/noted", {"orgId": org_id, "connectorId": connector_id},
        ttl_seconds=_UNCONFIRMED_TTL_SECONDS, keep_in_cache=False,
    ):
        raise StorageReleaseIntentError(f"could not note the delete of connector {connector_id} as unconfirmed")


async def delete_was_unconfirmed(config_service: ConfigurationService, org_id: str, connector_id: str) -> bool:
    """Raises when the store cannot answer: an unread note must not pass for a confirmed delete."""
    return await config_service.get_config(
        f"{UNCONFIRMED_DIRECTORY}{org_id}/{connector_id}/noted", use_cache=False, keep_in_cache=False, raise_on_error=True,
    ) is not None


async def clear_pending_storage_release(config_service: ConfigurationService, intent: dict[str, Any]) -> bool:
    return await _STORE.clear(config_service, intent)


async def read_pending_storage_release(
    config_service: ConfigurationService, org_id: str, connector_id: str,
) -> dict[str, Any] | None:
    """The org's pending release of the connector, or None. Raises when the store cannot answer."""
    return await _STORE.read(config_service, org_id, connector_id)


async def list_pending_storage_releases(config_service: ConfigurationService) -> list[dict[str, Any]]:
    return await _STORE.list(config_service)


async def set_storage_release_state(
    config_service: ConfigurationService, intent: dict[str, Any], state: str, *, expected: tuple[str | None, ...],
    where: dict[str, Any] | None = None, **fields: Any,  # noqa: ANN401
) -> bool:
    return await _STORE.set_state(config_service, intent, state, expected=expected, where=where, **fields)


def retry_delay_ms(attempts: int) -> int:
    return min(RETRY_MS * (2 ** attempts), RETRY_CAP_MS)


async def postpone_storage_release(
    logger: Logger, config_service: ConfigurationService, intent: dict[str, Any], *, now_ms: int,
    notices: DeleteNotices | None = None,
) -> None:
    """Count a failed attempt and hold the intent back. Never raises: one that cannot be updated stays as it is, and is
    tried again at the next tick."""
    delay = retry_delay_ms(int(intent.get("attempts") or 0))
    try:
        if await _STORE.reschedule(config_service, intent, next_attempt_at=now_ms + delay) and notices is not None:
            await notices.rescheduled(intent)
    except Exception:
        logger.warning("Storage release intent not updated | connector=%s", intent.get("connectorId"), exc_info=True)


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
    directory or in the ledgers of the git sources, are gone. Never raises."""
    directory = f"/services/connectors/{connector_id}/"
    key = f"{directory}config"
    await _revoke_vendor_grants(logger, config_service, connector_id)
    try:
        # Each user's own credential for a per-user connector goes with the connector's.
        users_gone = await delete_all_connections(config_service, connector_id)
        gone = await delete_config_confirmed(config_service, key) and users_gone
        # What a connector stored for itself between syncs (Slack's pending threads, metadata
        # schemas) belongs to no other connector and would outlive this one.
        for leftover in [
            *await config_service.list_keys_in_directory(directory), *await owed_keys_of_connector(config_service, connector_id),
        ]:
            if leftover.endswith(lease_key(connector_id)):
                continue  # held by the delete this release is part of; it goes with its holder, or expires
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
) -> bool | None:
    """Run one release and settle its intent: cleared when it completed,
    rescheduled with backoff when it did not. A release storage is still busy
    with has not failed: it is asked again at the next tick, the attempt is
    not counted, and the answer is None. ``org_config_service`` holds the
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
    running = False
    try:
        result = await helper.release_connector_storage(org_id, connector_id)
        completed = result.completed
        running = not completed and result.running
    except Exception:
        logger.exception("Storage release raised | org=%s connector=%s", org_id, connector_id)
        completed = False
    # Attempted whatever the storage did, so a stuck handover never keeps them.
    if org_config_service is not None and not await delete_connector_credentials(
        logger, org_config_service, connector_id
    ):
        completed = running = False
    # The schema registry writes through the service-wide store, for KBs as for connectors.
    try:
        if not await delete_connector_schemas(config_service, connector_id):
            logger.warning("Metadata schemas not deleted | connector=%s", connector_id)
            completed = running = False
    except Exception:
        logger.warning("Metadata schemas not deleted | connector=%s", connector_id, exc_info=True)
        completed = running = False
    # The delete retired it already; again here, so a store that failed then is retried with the intent.
    if not await retire_connector_epoch(connector_id, org_id):
        completed = running = False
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
        if running:
            await _STORE.reschedule(config_service, current, next_attempt_at=now_ms(), failed=False)
            logger.info("Storage release still running; asked again at the next tick | org=%s connector=%s", org_id, connector_id)
            return None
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
    """Each tick starts every due connector delete nobody is running, and settles
    at most one due intent whose storage release a delete did not finish."""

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
        start_connector_delete: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        lease_held: Callable[[str], Awaitable[bool]] | None = None,
        notices: DeleteNotices | None = None,
    ) -> None:
        self.logger = logger
        self.notices = notices
        self.finish_kb_delete = finish_kb_delete
        self.start_connector_delete = start_connector_delete
        self.lease_held = lease_held
        self.graph = graph_provider
        self.config_service = config_service
        self.lock = lock
        self.now_ms = now_ms
        self.config_service_for = config_service_for

    async def tick(self, *, search: bool = False) -> str:
        """``not_leader``, ``idle``, ``started``, ``released``, ``retrying``, ``dropped`` or ``deleted``. One that fails or
        is only started does not end the tick, so it never keeps the later ones waiting. ``search``: look first for
        connectors marked DELETING that have no intent."""
        if not await self.lock.try_acquire():
            return "not_leader"
        now = self.now_ms()
        if search:
            await self._record_marks_without_an_intent(now)
        outcome = "idle"
        unread: Exception | None = None
        read_any = False
        # Connector deletes first: they are only started here, while finishing a knowledge base or releasing files can take hours.
        for intent in sorted(await list_pending_storage_releases(self.config_service), key=lambda i: i.get("state") not in UNFINISHED):
            requested = int(intent.get("requestedAt") or 0)
            grace = STATE_GRACE_MS if intent.get("state") else GRACE_MS
            if not intent.get("attempts") and requested > now - grace:
                continue
            if int(intent.get("nextAttemptAt") or 0) > now:
                continue
            if outcome == "retrying" and not await self.lock.try_acquire():
                return outcome  # the one that failed can have taken minutes; another replica leads now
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
            deleting = app is not None and app.get("status") == APP_STATUS_DELETING
            is_kb = app is not None and app.get("type") == Connectors.KNOWLEDGE_BASE.value
            if intent.get("state") in UNFINISHED or (deleting and not is_kb):
                # The run itself decides what is left to do, under the delete lease.
                if self.start_connector_delete is not None and await self.start_connector_delete(intent):
                    outcome = "started"
                continue
            if await self._lease_is_held(org_id, connector_id):
                self.logger.info("Interrupted delete not resumed yet: its lease is held | org=%s connector=%s", org_id, connector_id)
                continue
            if app is not None:
                if deleting:
                    if self.finish_kb_delete is None:
                        continue
                    finished = await self._finish_kb_delete(self.finish_kb_delete, intent, org_id, connector_id)
                    if finished == "retrying":
                        outcome = finished
                        continue
                    return finished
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
                outcome = "retrying"
                continue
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
            if done:
                return "released"
            outcome = "retrying"
        if unread is not None and not read_any:
            # The store, not one connector: the loop backs off.
            raise unread
        return outcome

    async def _record_marks_without_an_intent(self, now: int) -> None:
        """Record an intent for every connector and KB that has been DELETING for ``GRACE_MS`` without one: the request
        died right after the mark, or an earlier version lost the delete event. ``state`` without ``previousIsActive``: what
        an earlier version already deleted is not known, so it is never put back. A mark whose request noted it as unconfirmed is
        cleared instead: it changed nothing else. Never raises; the next search looks again."""
        async def one_org(org_id: str) -> None:
            marked = await self.graph.get_nodes_by_field_in(
                CollectionNames.APPS.value, "status", [APP_STATUS_DELETING], raise_on_error=True,
            )
            # A legacy app names no org: only the org that links to it may delete it.
            linked = {
                _key(a) for a in await self.graph.get_org_apps(org_id, active_only=False, raise_on_error=True)
            } if any(not owner_of(a) for a in marked) else set()
            for app in marked:
                connector_id, since = _key(app), int(app.get("updatedAtTimestamp") or 0) or now - GRACE_MS
                mine = owner_of(app) == org_id or (not owner_of(app) and connector_id in linked)
                if not mine or (org_id, connector_id) in known or since > now - GRACE_MS:
                    continue
                if await delete_was_unconfirmed(self.config_service, org_id, connector_id):
                    # ``known`` lacks an intent that could not be read; this read raises then, and the mark stays.
                    if await read_pending_storage_release(self.config_service, org_id, connector_id) is not None:
                        continue
                    # Only the mark as it was read: a newer request has one of its own.
                    with statement_limit(_CLEAR_MARK_SECONDS):
                        undone = await self.graph.update_node_fields_if_match(
                            connector_id, CollectionNames.APPS.value,
                            {"status": None, "updatedAtTimestamp": now},
                            {"status": APP_STATUS_DELETING, "updatedAtTimestamp": app.get("updatedAtTimestamp")},
                        )
                    if undone:
                        self.logger.warning("Unconfirmed delete undone | org=%s connector=%s", org_id, connector_id)
                    continue
                fields = {} if app.get("type") == Connectors.KNOWLEDGE_BASE.value else {
                    # Its request died before it told anybody, or could not say that it had marked it. An older mark was
                    # left by an earlier version: its people need no notice now.
                    "untold": since > now - STALE_MS,
                    "state": ASKED, **intent_fields(app, None), "deleteStartedAt": since,
                }
                await record_pending_storage_release(
                    self.config_service, org_id=org_id, connector_id=connector_id, now_ms=since, **fields,
                )
                self.logger.warning(
                    "Interrupted delete found without an intent; it is resumed | org=%s connector=%s", org_id, connector_id,
                )

        try:
            known = {
                (str(owner_of(i)), str(i["connectorId"])) for i in await list_pending_storage_releases(self.config_service)
            }
            await for_each_org(self.graph, "storage_release", one_org, self.logger, raise_on_error=True)
        except Exception as e:
            self.logger.warning("Interrupted deletes without an intent not looked for | error=%s", type(e).__name__)

    async def _lease_is_held(self, org_id: str, connector_id: str) -> bool:
        """A hint only: correctness never depends on it (the cascade is idempotent). Read in the intent's org, as the delete
        wrote it: a store that keys settings by org refuses the read without one, and a failed read counts as held."""
        if self.lease_held is None:
            return False
        with for_org(org_id, job="storage_release"):
            return await self.lease_held(connector_id)

    async def _finish_kb_delete(self, finisher: Callable[[str, str], Awaitable[dict[str, Any]]], intent: dict[str, Any], org_id: str, kb_id: str) -> str:
        """Complete the delete of a KB stuck DELETING, after the grace period."""
        attempts = int(intent.get("attempts") or 0)
        self.logger.info("Interrupted delete resumed | org=%s connector=%s attempts=%d", org_id, kb_id, attempts)

        try:
            # This loop runs detached, with no ambient org; the delete's org-checked graph calls need the intent's.
            with for_org(org_id, job="storage_release"):
                result = await finisher(org_id, kb_id)
        except Exception:
            self.logger.exception("Interrupted delete could not be resumed | org=%s connector=%s", org_id, kb_id)
            result = {"success": False}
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
        await postpone_storage_release(self.logger, self.config_service, intent, now_ms=now, notices=self.notices)


def _key(app: dict[str, Any]) -> str:
    return str(app.get("id") or app.get("_key") or "")


def _kb_finisher(
    logger: Logger,
    graph_provider: IGraphDBProvider,
    kafka_service: KafkaService,
    config_service: ConfigurationService,
) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    # Deferred: the KB service imports this module.
    from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService

    return KnowledgeBaseService(logger, graph_provider, kafka_service, config_service=config_service).finish_delete


def _connector_delete_starter(
    logger: Logger, app_container: Any, graph_provider: IGraphDBProvider,  # noqa: ANN401
) -> Callable[[dict[str, Any]], Awaitable[bool]]:
    """Starts the delete an intent owes, as its event does. False when this process runs it already."""
    # Deferred: the event service imports this module.
    from app.connectors.core.base.content_cache.tombstone import (
        Tombstones,
        default_cache_root,
    )
    from app.connectors.services.event_service import delete_runs_here
    from app.edition_services import EventService

    service = EventService(
        logger=logger, graph_provider=graph_provider, app_container=app_container,
        cache_marks=Tombstones(default_cache_root()),
    )

    async def start(intent: dict[str, Any]) -> bool:
        org_id, connector_id = str(owner_of(intent)), str(intent["connectorId"])
        if delete_runs_here(org_id, connector_id):
            return False
        # The name only labels log lines: the run reads the stored type.
        name = str(intent.get("connectorType") or "connector").replace(" ", "").replace(".", "").lower()
        with for_org(org_id, job="storage_release"):
            return await service.process_event(f"{name}.delete", {"orgId": org_id, "connectorId": connector_id})

    return start


async def run_storage_release_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    config_service_for: Callable[[str], Awaitable[ConfigurationService]] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"storage-release:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    waiting = False  # logged once per wait, not every tick
    search_at = time.monotonic()
    backoff = 1

    async def keep_leadership() -> None:
        while True:
            await asyncio.sleep(RENEW_SECONDS)
            if lock is not None:
                try:
                    await lock.refresh()      # renews the lock only for its owner: nothing happens while another process leads
                except Exception:
                    logger.warning("Could not renew the storage-release leader lock", exc_info=True)

    renewal = spawn_in_request(keep_leadership(), name="storage-release-lease")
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
                # First: a tick can take hours, or fail for a reason that is not these files'.
                await send_owed_files(app_container.config_service(), app_container.kafka_service(), logger, lock)
                reconciler = StorageReleaseReconciler(
                    logger=logger, graph_provider=graph_provider,
                    config_service=app_container.config_service(), lock=lock,
                    config_service_for=config_service_for,
                    finish_kb_delete=_kb_finisher(
                        logger, graph_provider, app_container.kafka_service(), app_container.config_service(),
                    ),
                    start_connector_delete=_connector_delete_starter(logger, app_container, graph_provider),
                    lease_held=lambda kb_id: lease_is_held(app_container.config_service(), kb_id),
                    notices=DeleteNotices(app_container.kafka_service(), logger),
                )
                search = time.monotonic() >= search_at
                outcome = await reconciler.tick(search=search)
                if search and outcome != "not_leader":
                    search_at = time.monotonic() + SEARCH_SECONDS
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
        renewal.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewal
        if lock is not None:
            await lock.release()
            await lock.close()
