"""Releases a record's QUEUED md5 copies once its enrichment has really ended.

A record's copies wait (QUEUED) while its ``extractionStatus`` is QUEUED or IN_PROGRESS:
they share its enrichment, and promoting them earlier would copy a taxonomy that does
not exist yet with a status nothing would ever finalise. The record handler releases
them when the record path ends; with classification as a stage, the record path ends
first, so the classify stage releases them when it writes the record's final
``extractionStatus``. Same steps as the record handler's ``_release_queued_copies``:
promote, reconcile their taxonomy, clear ``duplicateReconcilePending``, and ask
for the code edge build of the repos the promoted copies complete.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.indexing.duplicate_reconcile import (
    DuplicateReconciler,
    rearm_failed_reconcile,
)
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.pipeline.connector_gate import connector_gone
from app.services.cache.invalidation_hooks import notify_record_indexed
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_ATTEMPTS_FIELD,
    DUPLICATE_RECONCILE_DUE_AT_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    DUPLICATE_RECONCILE_PENDING_FIELD,
    IGraphDBProvider,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

SyncVectorMembership = Callable[[str], Awaitable[None]]
# (record id, virtual record id) of a record whose copies were just promoted.
CopiesPromoted = Callable[[str, str | None], Awaitable[None]]

_RELEASED_ON = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})
RECONCILE_ATTEMPTS = 2
RECONCILE_RETRY_DELAY_S = 1.0


class QueuedCopiesNotReleasedError(Exception):
    """The promotion did not run; the caller must retry, or the copies stay QUEUED for good."""


class QueuedCopies:
    """Bound to the vector-membership sync when the indexing service has built it. Unbound,
    a reconcile reports itself incomplete and the pending flag leaves it to the retry sweep."""

    def __init__(self, graph: IGraphDBProvider, sink: object | None, logger: logging.Logger) -> None:
        super().__init__()
        self._graph = graph
        self._sink = sink
        self._logger = logger
        self._sync: SyncVectorMembership | None = None
        self._on_promoted: CopiesPromoted | None = None

    def bind(self, sync_vector_membership: SyncVectorMembership | None) -> None:
        self._sync = sync_vector_membership

    def bind_copies_promoted(self, on_promoted: CopiesPromoted | None) -> None:
        """Called after a promotion, as the record handler's release does: a promoted
        copy can be the last file of a code repo, and nothing else asks for its edge build."""
        self._on_promoted = on_promoted

    async def _sync_vector_membership(self, virtual_record_id: str) -> None:
        if self._sync is None:
            raise RuntimeError("vector membership sync is not bound to the stage runtime")
        await self._sync(virtual_record_id)

    async def release(self, record_ids: Sequence[str]) -> None:
        """Promote and reconcile each record's QUEUED copies. Raises
        ``QueuedCopiesNotReleasedError`` when a promotion could not run."""
        for record_id in record_ids:
            await self._release_one(record_id)

    async def _release_one(self, record_id: str) -> None:
        record = await self._graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        if record is None or not is_live_record(record):
            # A record in the trash is headed for the purge, which takes its vectors: its copies are left QUEUED, and the stranded-record sweep
            # sends them to be indexed themselves.
            if record is not None:
                self._logger.info("Release of the copies of %s skipped: reference not live", record_id)
            return
        indexing_status = record.get("indexingStatus")
        if indexing_status not in _RELEASED_ON:
            return
        if await connector_gone(self._graph, record.get("connectorId")):
            self._logger.info("Release of the copies of %s skipped: its connector is gone or being deleted", record_id)
            return
        virtual_record_id = record.get("virtualRecordId")
        had_pending = bool(record.get(DUPLICATE_RECONCILE_PENDING_FIELD))
        # Promoting makes the copies holders of the virtual record without writing a point: under its guard, like a
        # duplicate attach, so a delete of its points cannot run between its holder read and the promotion.
        async with guard_virtual_record(f"promote:{record_id}", record.get("orgId"), virtual_record_id):
            promoted = await self._graph.update_queued_duplicates_status(record_id, indexing_status, virtual_record_id)
            if promoted < 0:
                raise QueuedCopiesNotReleasedError(record_id)
            if promoted > 0 or had_pending:
                await self._reconcile(record_id, virtual_record_id)
            elif await self._has_copies(record_id, virtual_record_id):
                await self._arm_pending(record_id)
                await self._reconcile(record_id, virtual_record_id)
            if promoted > 0 and self._on_promoted is not None:
                await self._on_promoted(record_id, virtual_record_id)
        if promoted > 0 and indexing_status == ProgressStatus.COMPLETED.value:
            await notify_record_indexed(
                connector_name=record.get("connectorName"),
                connector_id=record.get("connectorId"),
                external_record_group_id=record.get("externalGroupId"),
                org_id=record.get("orgId"),
            )

    async def _has_copies(self, record_id: str, virtual_record_id: str | None) -> bool:
        """Copies indexed while this record waited for first use took NOT_STARTED,
        which reads as final, so no promotion counts them; the reconcile gives them
        the outcome. One lookup, and only when classification has ended."""
        if not virtual_record_id:
            return False
        try:
            keys = await self._graph.get_records_by_virtual_record_id(virtual_record_id, raise_on_error=True) or []
        except Exception:
            # Unknown is not "none": leave it to the retry sweep, which outlives this
            # delivery, and fail the delivery so the stage runs release again.
            await self._arm_pending(record_id)
            raise
        return any(key and key != record_id for key in keys)

    async def _arm_pending(self, record_id: str) -> None:
        """The fields the promotion sets in its own write, so a reconcile that fails
        or never runs is finished by the retry sweep."""
        await self._graph.update_node(record_id, CollectionNames.RECORDS.value, {
            DUPLICATE_RECONCILE_PENDING_FIELD: True,
            DUPLICATE_RECONCILE_ATTEMPTS_FIELD: 0,
            DUPLICATE_RECONCILE_DUE_AT_FIELD: get_epoch_timestamp_in_ms() + DUPLICATE_RECONCILE_GRACE_MS,
        })

    async def _reconcile(self, record_id: str, virtual_record_id: str | None) -> None:
        reconciler = DuplicateReconciler(
            graph_provider=self._graph,
            sink=self._sink,
            sync_vector_membership=self._sync_vector_membership,
            logger=self._logger,
        )
        for attempt in range(RECONCILE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(RECONCILE_RETRY_DELAY_S)
            if await reconciler.reconcile(record_id, virtual_record_id):
                try:
                    await self._graph.update_node(
                        record_id, CollectionNames.RECORDS.value, {DUPLICATE_RECONCILE_PENDING_FIELD: False}
                    )
                except Exception as exc:
                    # Only costs one redundant reconcile later.
                    self._logger.warning("Could not clear the reconcile flag on record %s: %s", record_id, exc)
                return
        if await rearm_failed_reconcile(self._graph, self._logger, record_id):
            self._logger.warning(
                "Duplicates of record %s still need reconciling; left pending for the recovery retry", record_id
            )
