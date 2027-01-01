"""Releases a record's QUEUED md5 copies, and finishes what a promotion leaves to do.

A copy parks (QUEUED) only while its twin is still *indexing*. When the twin's indexing ends the
promotion writes the copy COMPLETED with the twin's vrid in one statement, together with the
enrichment it still owes (``copy_enrichment_fields``): the follower jobs of the classification and
entity stages settle those from the revision's stage state. A twin that is still classifying
therefore does not hold its copies back, and no copy ever carries a pending ``extractionStatus``
copied from it.

Two triggers share one release body (:func:`release_queued_copies`): the record handler when the
record path ends (``INDEX_END``), and the classify stage when it writes the final
``extractionStatus`` (``ENRICHMENT_END``, which also covers copies indexed while the twin's
classification waited for first use). Steps: promote, reconcile the promoted copies (membership and
entity points; for a bounded time, the recovery sweep has the rest), clear ``duplicateReconcilePending`` on its own token, and ask for the code edge
build of the repos the promoted copies complete.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.indexing.copy_checksum import copy_is_of
from app.modules.indexing.duplicate_reconcile import (
    RECONCILE_INLINE_LIMIT_S,
    RECONCILE_SLICE_S,
    DuplicateReconciler,
    OwnPromotion,
    arm_pending_reconcile,
    clear_pending_reconcile,
    own_promotion,
    read_reconcile_token,
    rearm_failed_reconcile,
)
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.pipeline.connector_gate import connector_gone
from app.modules.pipeline.record_indexed import run_record_indexed_hook
from app.services.cache.invalidation_hooks import notify_record_indexed
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_PENDING_FIELD,
    IGraphDBProvider,
)
from app.utils.error_class import error_text

SyncVectorMembership = Callable[[str], Awaitable[None]]
# (record id, virtual record id, copy ids) of a record whose copies were just promoted.
CopiesPromoted = Callable[[str, str | None, list[str]], Awaitable[None]]

_RELEASED_ON = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})
RECONCILE_ATTEMPTS = 2
RECONCILE_RETRY_DELAY_S = 1.0
# The indexed hook is best effort (``edition_services.record_indexed``); its own budget is per copy.
HOOKS_AT_ONCE = 8
HOOKS_LIMIT_S = 30.0


logger = logging.getLogger(__name__)


class ReleaseTrigger(StrEnum):
    """What ended: the twin's indexing (record path) or its enrichment (classify stage)."""

    INDEX_END = "index_end"
    ENRICHMENT_END = "enrichment_end"


@dataclass(frozen=True)
class ReleaseSteps:
    """What a caller supplies to the shared release body; each step is the caller's own implementation."""

    # Called with the promotion as a third argument when only its own copies are to be reconciled. Must not raise for a
    # copy that is not done: the record is indexed, and the pending flag has the sweep finish it.
    reconcile: Callable[..., Awaitable[None]]
    has_copies: Callable[[str, str | None], Awaitable[bool]]
    arm_pending: Callable[[str], Awaitable[None]]
    # What writes the stored copies; None when there is no stored copy to look at.
    sink: object | None
    # Called when a copy waits and the record's stored copy is not of its content: the copies stay QUEUED.
    send_next: Callable[[str, str | None, str | None], Awaitable[None]]
    after_promotion: CopiesPromoted | None = None


async def release_queued_copies(
    graph: IGraphDBProvider,
    record_id: str,
    record: dict,
    *,
    trigger: ReleaseTrigger,
    entities_owed: bool,
    steps: ReleaseSteps,
) -> int:
    """Promote the QUEUED copies of an indexed ``record`` and finish the promotion. Returns how many were promoted.

    Raises ``QueuedCopiesNotReleasedError`` when the promotion could not run. A reconcile looks at the copies just
    promoted. It walks every sibling of the vrid only when the flag says an earlier one is unfinished;
    at ``ENRICHMENT_END`` it also runs for copies indexed while the classification waited for first use.
    No path reconciles per copy event.
    """
    indexing_status = record.get("indexingStatus")
    virtual_record_id = record.get("virtualRecordId")
    # Read before the promotion, which arms the flag afresh.
    had_pending = bool(record.get(DUPLICATE_RECONCILE_PENDING_FIELD))
    org_id = record.get("orgId")
    promoted_ids: list[str] = []
    promoted = await _promote(graph, record_id, record, org_id, steps, entities_owed=entities_owed, promoted_ids=promoted_ids)
    if promoted < 0:
        raise QueuedCopiesNotReleasedError(record_id)
    if promoted > 0 and indexing_status == ProgressStatus.COMPLETED.value:
        await notify_record_indexed(
            connector_name=record.get("connectorName"),
            connector_id=record.get("connectorId"),
            external_record_group_id=record.get("externalGroupId"),
            org_id=org_id,
        )
        # Before the reconcile: a retry promotes nothing, so these copies are told now or never.
        await _run_indexed_hooks(graph, org_id, promoted_ids, virtual_record_id)
    if promoted > 0 or had_pending:
        # Each finished record of a content promotes the few copies that wait for it; walking all the others each time
        # took longer than a delivery may.
        own = await own_promotion(graph, record_id, record, promoted_ids)
        await steps.reconcile(record_id, virtual_record_id, *([own] if own else []))
    elif trigger is ReleaseTrigger.ENRICHMENT_END and await steps.has_copies(record_id, virtual_record_id):
        await steps.arm_pending(record_id)
        await steps.reconcile(record_id, virtual_record_id)
    if promoted > 0 and steps.after_promotion is not None:
        await steps.after_promotion(record_id, virtual_record_id, promoted_ids)
    return promoted


async def _run_indexed_hooks(graph: IGraphDBProvider, org_id: str | None, copy_ids: Sequence[str], virtual_record_id: str | None) -> None:
    waiting = iter(copy_ids)

    async def run() -> None:
        for copy_id in waiting:
            await run_record_indexed_hook(graph, org_id, copy_id, virtual_record_id)

    try:
        async with asyncio.timeout(HOOKS_LIMIT_S):
            await asyncio.gather(*(run() for _ in range(min(HOOKS_AT_ONCE, len(copy_ids)))))
    except TimeoutError:
        logger.warning("The indexed hook was not run for %d of %d promoted copies: out of time", len(list(waiting)), len(copy_ids))


async def _promote(
    graph: IGraphDBProvider, record_id: str, record: dict, org_id: str | None, steps: ReleaseSteps, *, entities_owed: bool, promoted_ids: list[str],
) -> int:
    """Hand the record's result to its waiting copies: the index only when the stored copy is of their content (``copy_is_of``).

    The others stay QUEUED and are sent for a run of their own. The stored copy is read only when a copy waits; one that parks after
    that look reads the finished record itself."""
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    status, virtual_record_id, md5 = record.get("indexingStatus"), record.get("virtualRecordId"), record.get("md5Checksum")
    if status != ProgressStatus.COMPLETED.value or not virtual_record_id:
        return await graph.update_queued_duplicates_status(
            record_id, status, virtual_record_id, entities_owed=entities_owed, promoted_ids=promoted_ids, run_md5=md5
        )
    try:
        if not await graph.find_next_queued_duplicate(record_id, raise_on_error=True):
            return 0
    except Exception as e:
        raise QueuedCopiesNotReleasedError(record_id) from e
    promoted = 0
    # Under the guard from the look to the write, like an attach: no run stores other content under the id in between.
    try:
        async with guard_virtual_record(f"promote:{record_id}", org_id, virtual_record_id):
            try:
                shown = await copy_is_of(steps.sink, org_id, virtual_record_id, md5)
            except Exception as e:
                raise QueuedCopiesNotReleasedError(record_id) from e
            if shown:
                promoted = await graph.update_queued_duplicates_status(
                    record_id, status, virtual_record_id, entities_owed=entities_owed, promoted_ids=promoted_ids, run_md5=md5
                )
        if shown:
            return promoted
    except VirtualRecordBusy:
        # The record is finished, so its message is not handed back: that would index it again. The next copy's own run looks again.
        if promoted:
            return promoted
    await steps.send_next(record_id, virtual_record_id, md5)
    return 0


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
        self._named_entities_enabled: Callable[[], Awaitable[bool]] | None = None

    def bind(self, sync_vector_membership: SyncVectorMembership | None) -> None:
        self._sync = sync_vector_membership

    def bind_named_entities_enabled(self, enabled: Callable[[], Awaitable[bool]] | None) -> None:
        """Whether promoted copies owe named-entity mentions (the platform flag); unbound, they owe none."""
        self._named_entities_enabled = enabled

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
        if record.get("indexingStatus") not in _RELEASED_ON:
            return
        if await connector_gone(self._graph, record.get("connectorId")):
            self._logger.info("Release of the copies of %s skipped: its connector is gone or being deleted", record_id)
            return
        entities_owed = await self._entities_owed()
        # Promoting makes the copies holders of the virtual record without writing a point: under its guard, like a
        # duplicate attach, so a delete of its points cannot run between its holder read and the promotion.
        async with guard_virtual_record(f"promote:{record_id}", record.get("orgId"), record.get("virtualRecordId")):
            # Read again under the guard: a run that started since the read above has its own content and may move the record.
            current = await self._graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            if current is None or any(
                current.get(f) != record.get(f) for f in ("virtualRecordId", "md5Checksum", "indexingStatus")
            ):
                return
            await release_queued_copies(
                self._graph,
                record_id,
                record,
                trigger=ReleaseTrigger.ENRICHMENT_END,
                entities_owed=entities_owed,
                steps=ReleaseSteps(
                    reconcile=self._reconcile,
                    has_copies=self._has_copies,
                    arm_pending=self._arm_pending,
                    sink=self._sink,
                    send_next=self._leave_waiting,
                    after_promotion=self._on_promoted,
                ),
            )

    async def _leave_waiting(self, record_id: str, _virtual_record_id: str | None, _md5: str | None) -> None:
        """The record handler sent the next copy when the indexing ended; the stranded-record sweep sends any that is left."""
        self._logger.info("The stored copy of %s does not name its content; its waiting copies are indexed themselves", record_id)

    async def _entities_owed(self) -> bool:
        return await self._named_entities_enabled() if self._named_entities_enabled is not None else False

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
        or never runs is finished by the retry sweep. Bumps the arm token."""
        await arm_pending_reconcile(self._graph, record_id)

    async def _reconcile(self, record_id: str, virtual_record_id: str | None, own: OwnPromotion | None = None) -> None:
        reconciler = DuplicateReconciler(
            graph_provider=self._graph,
            sink=self._sink,
            sync_vector_membership=self._sync_vector_membership,
            logger=self._logger,
        )
        try:
            async with asyncio.timeout(RECONCILE_INLINE_LIMIT_S):
                # The token this reconcile started from: a later arm keeps its flag when this one clears.
                token = own.token if own else await read_reconcile_token(self._graph, record_id)
                for attempt in range(RECONCILE_ATTEMPTS):
                    if attempt:
                        await asyncio.sleep(RECONCILE_RETRY_DELAY_S)
                    done = await reconciler.reconcile(
                        record_id, virtual_record_id, only=own.copy_ids if own else None, budget_s=RECONCILE_SLICE_S,
                    )
                    if done is None:
                        break
                    if done:
                        try:
                            await clear_pending_reconcile(self._graph, record_id, token)
                        except Exception as exc:
                            # Only costs one redundant reconcile later.
                            self._logger.warning("Could not clear the reconcile flag on record %s: %s", record_id, error_text(exc))
                        return
        except Exception as exc:
            self._logger.warning("The duplicates of record %s were not all reconciled: %s", record_id, type(exc).__name__)
        if await rearm_failed_reconcile(self._graph, self._logger, record_id):
            self._logger.warning(
                "Duplicates of record %s still need reconciling; left pending for the recovery retry", record_id
            )
