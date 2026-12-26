"""Durable sweep of what indexing and syncs write for a connector after its delete.

Indexing already in flight when a connector or KB is deleted keeps writing its
blocks and stage states for a while: a run that started before the delete may
commit long after it. So does a sync that outlives the delete's bounded stop, with
records, groups, roles, sync points and source accounts. The delete sweeps for
itself, but a count of zero does not prove those writers are done, and once the
app is gone nothing else knows the connector existed. So the deleting service
records an intent before the graph delete, and ``LateWriteSweeper`` sweeps the
connector again, from the connectors service under a Redis leader lease, until
nothing has been written for it for ``QUIET_MS``. Each pass also sends the
connector's vector and entity cleanup again, for the points such a run writes
after the delete's purge, and takes the records' text out of the conversations
where a stop cut the delete's own step short.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from functools import partial
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache.source_choice import owed_keys_of_connector
from app.connectors.core.sync.sync_coordinator import leader_owner_identity
from app.connectors.services.connector_intents import (
    ConnectorIntentStore,
    exists_in_any_org,
    owner_of,
)
from app.connectors.services.conversation_redaction_intents import settle_left_entries
from app.core.org_context import for_org
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.services.graph_db.common.app_visibility import is_app_deleting
from app.services.graph_db.common.utils import held_by_another_org
from app.services.messaging.utils import MessagingUtils
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PENDING_DIRECTORY = "/services/lateWriteSweep/pending/"
# Record groups named in one entry: etcd refuses a request over 1.5 MB, which is some 19,000 of them.
_GROUPS_PER_ENTRY = 5000
LEADER_KEY = "late_write_sweep:leader"
# What a sync writes beside its records and sync points, each naming its connector.
_LATE_NODE_COLLECTIONS = (
    CollectionNames.RECORD_GROUPS.value, CollectionNames.GROUPS.value, CollectionNames.ROLES.value,
    CollectionNames.SOURCE_ACCOUNTS.value,
)
# The delete sweeps for itself first, and may still be running.
GRACE_MS = 5 * 60 * 1000
# A record may legitimately stay IN_PROGRESS for about 2 h (the PDF processing
# timeout, the parse admission wait and the lease; docs/indexing-service.md), and a
# stage job picked up meanwhile writes after it. Nothing written for this long
# means no writer from before the delete is left.
QUIET_MS = 6 * 60 * 60 * 1000
# Something still writing a week on is not a writer from before the delete.
GIVE_UP_MS = 7 * 24 * 60 * 60 * 1000
# An intent whose app still exists (and is not being deleted) is dropped after
# this long: its delete failed or was undone, and a live connector is never swept.
STALE_MS = 24 * 60 * 60 * 1000
# Between passes, doubled per pass up to the cap.
RETRY_MS = 5 * 60 * 1000
RETRY_CAP_MS = 60 * 60 * 1000
TICK_SECONDS = 5 * 60.0
STARTUP_GRACE_SECONDS = 120.0
LEASE_TTL_SECONDS = 30 * 60
_MAX_BACKOFF_MULTIPLIER = 4
_DELETE_BATCH = 500


class LateWriteSweepIntentError(Exception):
    """The intent could not be recorded; the deletion must not go ahead."""


_STORE = ConnectorIntentStore(PENDING_DIRECTORY, LateWriteSweepIntentError, "late-write sweep")


async def record_pending_late_write_sweep(
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    *,
    org_id: str,
    connector_id: str,
    now_ms: int | None = None,
) -> None:
    """Raises ``LateWriteSweepIntentError`` when the KV store refuses the write, or when the
    connector's record groups cannot be read.

    The intent keeps the connector's record groups, read here before the delete removes
    them: the links indexing writes late carry a group and no connector (see
    ``IGraphDBProvider.sweep_deleted_connector_writes``)."""
    try:
        rows = await graph_provider.get_nodes_by_filters(
            collection=CollectionNames.RECORD_GROUPS.value,
            filters={"connectorId": connector_id},
            return_fields=["_key"],
            raise_on_error=True,
        )
    except Exception as e:
        raise LateWriteSweepIntentError(
            f"could not read the record groups to sweep for connector {connector_id}"
        ) from e
    # A retried delete may run after the first attempt removed some groups: those are in that attempt's own entry.
    groups = list(dict.fromkeys(str(row["_key"]) for row in rows or [] if row.get("_key")))
    for start in range(0, max(len(groups), 1), _GROUPS_PER_ENTRY):
        await _STORE.record(
            config_service, org_id=org_id, connector_id=connector_id, now_ms=now_ms,
            recordGroupIds=groups[start:start + _GROUPS_PER_ENTRY],
        )


async def list_pending_late_write_sweeps(config_service: ConfigurationService) -> list[dict[str, Any]]:
    return await _STORE.list(config_service)


def retry_delay_ms(passes: int) -> int:
    return min(RETRY_MS * (2 ** passes), RETRY_CAP_MS)


class LateWriteSweeper:
    """Each tick sweeps every due intent once."""

    def __init__(
        self,
        *,
        logger: Logger,
        graph_provider: IGraphDBProvider,
        config_service: ConfigurationService,
        lock: LeaderLock,
        processor_for: Callable[[str], Awaitable[Any]],
        now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
        release_storage: Callable[[str, str], Awaitable[int]] | None = None,
        republish_cleanup: Callable[[str, str], Awaitable[None]] | None = None,
        settle_conversations: Callable[[str, str], Awaitable[None]] | None = None,
        forget_settings: Callable[[str, str], Awaitable[int]] | None = None,
    ) -> None:
        self.logger = logger
        self.graph = graph_provider
        self.config_service = config_service
        self.lock = lock
        # The org's records processor: a late record goes through the record delete, which also takes its vectors,
        # stored content and title point.
        self.processor_for = processor_for
        self.now_ms = now_ms
        # (org, connector) -> stored files removed: what indexing stored for the connector after its release ran.
        self.release_storage = release_storage
        # (org, connector): the connector's vector cleanup sent again. An indexing run in flight at the delete writes
        # its chunk and entity points after the delete's own purge ran; that purge finds points by their connectorIds.
        self.republish_cleanup = republish_cleanup
        # (org, connector): the text of its records leaves the org's conversations, where the delete's own step was cut off.
        self.settle_conversations = settle_conversations
        # (org, connector) -> settings removed: what a sync kept for itself after the delete had removed them.
        self.forget_settings = forget_settings

    async def tick(self) -> dict[str, int]:
        """How many intents ended each way: ``swept``, ``retrying``, ``cleared``, ``dropped``,
        ``given_up``; ``{"not_leader": 1}`` when another replica holds the lease."""
        if not await self.lock.try_acquire():
            return {"not_leader": 1}
        outcomes: Counter[str] = Counter()
        for intent in await list_pending_late_write_sweeps(self.config_service):
            outcome = await self._settle(intent, self.now_ms())
            if outcome:
                outcomes[outcome] += 1
        return dict(outcomes)

    async def _settle(self, intent: dict[str, Any], now: int) -> str | None:
        requested = int(intent.get("requestedAt") or 0)
        if requested > now - GRACE_MS or int(intent.get("nextAttemptAt") or 0) > now:
            return None
        org_id, connector_id = str(intent["orgId"]), str(intent["connectorId"])
        try:
            # The loop runs with no ambient org, and a store that scopes every read by org
            # (PostgreSQL) refuses one made outside it.
            with for_org(org_id, job="late_write_sweep"):
                # Raised, not None: a failed read must never pass for a gone app.
                app = await self.graph.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
                if app is not None:
                    if await held_by_another_org(self.graph, connector_id, app, org_id):
                        self.logger.warning(
                            "Late-write sweep skipped; the connector is another org's | org=%s connector=%s",
                            org_id, connector_id,
                        )
                        if requested > now - STALE_MS:
                            return None
                        # It can never be settled.
                        await self._clear(intent)
                        return "dropped"
                    if is_app_deleting(app) or requested > now - STALE_MS:
                        return None
                    await self._clear(intent)
                    self.logger.info(
                        "Late-write sweep dropped; the connector still exists | org=%s connector=%s",
                        org_id, connector_id,
                    )
                    return "dropped"
                removed, left = await self._sweep_pass(intent, org_id, connector_id)
        except Exception:
            if now - requested >= GIVE_UP_MS:
                await self._clear(intent)
                self.logger.error(
                    "Late-write sweep given up: its passes for connector %s in org %s have failed for a week "
                    "after its delete", connector_id, org_id, exc_info=True,
                )
                return "given_up"
            self.logger.warning(
                "Late-write sweep failed; kept for retry | org=%s connector=%s", org_id, connector_id, exc_info=True,
            )
            # On Arango a writer still running surfaces as a write conflict that raises here, so a
            # failed pass restarts the quiet clock instead of counting toward it.
            await self._reschedule(intent, now, {"lastFoundAt": now})
            return "retrying"
        if removed:
            self.logger.warning(
                "Late-write sweep removed %d item(s) (records, groups, blocks, stored files, ...) written after the delete "
                "| org=%s connector=%s", removed, org_id, connector_id,
            )
        found = {"lastFoundAt": now} if removed or left else None
        if found:
            intent = {**intent, **found}
        quiet_since = max(requested, int(intent.get("lastFoundAt") or 0))
        if not left and now - quiet_since >= QUIET_MS:
            await self._clear(intent)
            self.logger.info("Late-write sweep finished | org=%s connector=%s", org_id, connector_id)
            return "cleared"
        if now - requested >= GIVE_UP_MS:
            await self._clear(intent)
            self.logger.error(
                "Late-write sweep given up: something still writes for connector %s in org %s a week after "
                "its delete (%d left after the last pass)", connector_id, org_id, left,
            )
            return "given_up"
        await self._reschedule(intent, now, found)
        return "swept"

    async def _sweep_pass(self, intent: dict[str, Any], org_id: str, connector_id: str) -> tuple[int, int]:
        """One pass: the graph, the stored files and the vector cleanup. Each part is attempted whatever the others did
        (a storage release that keeps failing must not hold back the vector cleanup, nor a record the groups), and a
        failure of any is raised after all ran, so the pass is retried. Returns (removed, left)."""
        removed = left = 0
        failures: list[Exception] = []

        async def indexed() -> int:
            nonlocal left
            swept, left = await self.graph.sweep_deleted_connector_writes(
                connector_id, [str(g) for g in intent.get("recordGroupIds") or []],
            )
            return swept

        steps: list[Callable[[], Awaitable[int | None]]] = [
            # A sync that outlived the delete's bounded stop writes records after its last pass.
            # Before the block sweep, so it takes the blocks of these records too.
            partial(self._delete_late_records, org_id, connector_id),
            *(partial(self._delete_late_nodes, collection, connector_id) for collection in _LATE_NODE_COLLECTIONS),
            partial(self._delete_late_sync_points, connector_id),
            partial(self._delete_late_links, connector_id),
            partial(self._delete_link_state, connector_id),
            indexed,
            # The delete drops these once, best effort; a store without them does nothing.
            partial(self.graph.kh_scope_forget, connector_id),
        ]
        if self.release_storage is not None:
            steps.append(partial(self.release_storage, org_id, connector_id))
        if self.forget_settings is not None:
            steps.append(partial(self.forget_settings, org_id, connector_id))
        if self.republish_cleanup is not None:
            steps.append(partial(self.republish_cleanup, org_id, connector_id))
        if self.settle_conversations is not None:
            steps.append(partial(self.settle_conversations, org_id, connector_id))
        for step in steps:
            try:
                removed += await step() or 0
            except Exception as exc:  # raised below, after the other steps ran
                failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("late-write sweep pass failed", failures)
        return removed, left

    async def _delete_late_records(self, org_id: str, connector_id: str) -> int:
        rows = await self.graph.get_nodes_by_filters(
            collection=CollectionNames.RECORDS.value,
            filters={"connectorId": connector_id},
            return_fields=["_key"],
            raise_on_error=True,
        )
        keys = list(dict.fromkeys(str(row["_key"]) for row in rows or [] if row.get("_key")))
        if not keys:
            return 0
        processor = await self.processor_for(org_id)
        deleted = 0
        for i in range(0, len(keys), _DELETE_BATCH):
            # Hard, and trashed ones too: the connector is gone, so nothing would ever purge them from the trash.
            result = await processor.on_records_deleted_cascade(
                keys[i:i + _DELETE_BATCH], connector_id, include_trashed_roots=True, soft_delete=False,
            ) or {}
            if not result.get("success"):
                raise RuntimeError(f"late records of connector {connector_id} not deleted: {result.get('reason')}")
            deleted += int(result.get("successfully_deleted") or 0)
        return deleted

    async def _delete_late_nodes(self, collection: str, connector_id: str) -> int:
        """The nodes of ``collection`` that still name the connector, with their edges, a page at a time."""
        deleted, after = 0, ""
        while True:
            rows = await self.graph.get_documents_paginated(
                collection, limit=_DELETE_BATCH, filters={"connectorId": connector_id}, sort_field="_key",
                after_key=after, return_fields=["_key"], raise_on_error=True,
            )
            keys = [str(row["_key"]) for row in rows or []]
            if not keys:
                return deleted
            await self.graph.delete_nodes_and_edges(keys, collection)
            deleted += len(keys)
            if len(keys) < _DELETE_BATCH:
                return deleted
            after = keys[-1]

    async def _delete_late_sync_points(self, connector_id: str) -> int:
        """By their own key: on Neo4j a sync point has no ``id`` to page by. The store's delete spares those a full sync
        carries over, a few per connector."""
        sync_points = CollectionNames.SYNC_POINTS.value
        deleted, complete = await self.graph.delete_sync_points_by_connector_id(connector_id)
        if not complete:
            raise RuntimeError(f"late sync points of connector {connector_id} not deleted")
        spared = await self.graph.get_nodes_by_filters(
            sync_points, {"connectorId": connector_id}, return_fields=["syncPointKey"], raise_on_error=True,
        )
        for point in spared:
            await self.graph.remove_sync_point(point["syncPointKey"], sync_points)
        return deleted + len(spared)

    async def _delete_late_links(self, connector_id: str) -> int:
        """What names the connector and hangs off none of its nodes: a membership of the gone app (only a store without
        foreign keys keeps one), and the link from its creator to the account it signs in with."""
        deleted, failed = await self.graph.delete_edges_of_nodes(
            [f"{CollectionNames.APPS.value}/{connector_id}"], [CollectionNames.USER_APP_RELATION.value],
        )
        if failed:
            raise RuntimeError(f"late memberships of connector {connector_id} not deleted")
        return deleted + int(await self.graph.remove_authenticated_as(connector_id))

    async def _delete_link_state(self, connector_id: str) -> int:
        """The row in which the link reconciler notes how far it read the connector's records again. It is named after the
        connector and linked to nothing, so the delete of no node takes it along."""
        states, key = CollectionNames.LINK_STATES.value, f"catchup:{connector_id}"
        if await self.graph.get_document(key, states, raise_on_error=True) is None:
            return 0
        await self.graph.delete_nodes_and_edges([key], states)
        return 1

    async def _reschedule(self, intent: dict[str, Any], now: int, fields: dict[str, Any] | None = None) -> None:
        delay = retry_delay_ms(int(intent.get("attempts") or 0))
        try:
            await _STORE.reschedule(self.config_service, intent, next_attempt_at=now + delay, fields=fields)
        except Exception:
            self.logger.warning(
                "Late-write sweep intent not updated | connector=%s", intent.get("connectorId"), exc_info=True,
            )

    async def _clear(self, intent: dict[str, Any]) -> None:
        org_id, connector_id = str(owner_of(intent)), str(intent["connectorId"])
        try:
            if await _STORE.clear(self.config_service, intent):
                return
        except Exception:
            self.logger.warning("Late-write sweep intent not cleared | connector=%s", connector_id, exc_info=True)
            return
        self.logger.warning("Late-write sweep intent not cleared | org=%s connector=%s", org_id, connector_id)


async def release_late_storage(
    logger: Logger, graph_provider: IGraphDBProvider, config_service: ConfigurationService, org_id: str, connector_id: str,
) -> int:
    """Stored files written for a gone connector after its storage release completed (an indexing run that was in
    flight at the delete): released again, handover first, as the delete does. Returns the rows removed, or 1 while
    storage is still removing them: nothing failed, and the next pass looks again. Raises when the release did not
    complete, so the pass is retried."""
    # Deferred: the storage release imports widely.
    from app.connectors.core.base.data_processor.storage_cleanup import (
        StorageCleanupHelper,
    )
    from app.connectors.services.storage_release import (
        read_pending_storage_release,
    )

    # While its release is pending, the delete or the storage reconciler still owns the connector's storage.
    if await read_pending_storage_release(config_service, org_id, connector_id) is not None:
        return 0
    helper = StorageCleanupHelper(logger, graph_provider, config_service)
    try:
        result = await helper.release_connector_storage(org_id, connector_id)
    finally:
        await helper.close()
    if result.running:
        return 1
    if not result.completed:
        raise RuntimeError(f"late storage of connector {connector_id} not released: {result.reason}")
    return result.deleted


async def forget_late_settings(
    logger: Logger, graph_provider: IGraphDBProvider, config_service: ConfigurationService,
    config_service_for: Callable[[str], Awaitable[ConfigurationService]] | None, org_id: str, connector_id: str,
) -> int:
    """What a sync that outlived the delete kept under the gone connector's settings (where it got to) after the delete had
    removed them. Returns how many entries; raises when one stays, so the pass is retried."""
    # Deferred: the storage release imports widely.
    from app.connectors.services.storage_release import (
        delete_connector_credentials,
        read_pending_storage_release,
    )
    from app.connectors.sources.localKB.handlers.delete_lease import lease_key

    # While its release is pending, the delete or the storage reconciler removes them. They are keyed by the connector
    # alone, so an id another org holds keeps them.
    if await read_pending_storage_release(config_service, org_id, connector_id) is not None:
        return 0
    if await exists_in_any_org(graph_provider, connector_id):
        return 0
    settings = config_service if config_service_for is None else await config_service_for(org_id)
    late = [
        key for key in await settings.list_keys_in_directory(f"/services/connectors/{connector_id}/")
        if not key.endswith(lease_key(connector_id))
    ] + await owed_keys_of_connector(settings, connector_id)
    if late and not await delete_connector_credentials(logger, settings, connector_id):
        raise RuntimeError(f"late settings of connector {connector_id} not removed")
    return len(late)


async def republish_vector_cleanup(producer: Any, org_id: str, connector_id: str) -> None:  # noqa: ANN401 - the messaging producer
    """The gone connector's vector and entity cleanup, sent again: both purges are idempotent and find the points by
    their ``connectorIds``. Raises when an event is not sent, so the pass is retried."""
    from app.connectors.services.vector_cleanup_events import (
        build_gone_connector_cleanup_events,
    )

    for event in build_gone_connector_cleanup_events(org_id=org_id, connector_id=connector_id, connector_name=None):
        await producer.send_message(topic="record-events", message=event)


async def run_late_write_sweep_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    config_service_for: Callable[[str], Awaitable[ConfigurationService]] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"late-write-sweep:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    processors: dict[str, Any] = {}

    async def processor_for(org_id: str) -> Any:  # noqa: ANN401
        if org_id not in processors:
            from app.connectors.services.ungranted_records import build_processor
            processors[org_id] = await build_processor(
                logger, await app_container.data_store(), app_container.config_service(), org_id,
            )
        return processors[org_id]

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
                config_service = app_container.config_service()
                await LateWriteSweeper(
                    logger=logger, graph_provider=graph_provider,
                    config_service=config_service, lock=lock, processor_for=processor_for,
                    release_storage=partial(release_late_storage, logger, graph_provider, config_service),
                    republish_cleanup=partial(republish_vector_cleanup, app_container.messaging_producer),
                    settle_conversations=partial(settle_left_entries, config_service, graph_provider, logger),
                    forget_settings=partial(forget_late_settings, logger, graph_provider, config_service, config_service_for),
                ).tick()
                backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Late-write sweep tick failed")
                if lock is not None:
                    await lock.close()
                    lock = None
                backoff = min(backoff * 2, _MAX_BACKOFF_MULTIPLIER)
            await sleep(TICK_SECONDS * backoff)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()
