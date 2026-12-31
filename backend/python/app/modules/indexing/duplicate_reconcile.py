"""Copy a primary record's taxonomy and entity points to the duplicates that
were parked QUEUED while it indexed (same MD5, same org).

The promotion that un-parks them sets ``duplicateReconcilePending`` on the
primary in the same write, so the work cannot be lost to a crash. The record
handler reconciles the copies it promoted right after the promotion, for a
bounded time. What fails or is left then is the stale record recovery loop's
(``retry_pending_duplicate_reconciles``), which goes through the copies in
slices: the delivery ends either way, since its record is indexed.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org, system
from app.modules.indexing.replaced_content import follows_its_content
from app.services.graph_db.common.record_visibility import holds_replaced_text
from app.services.graph_db.copy_fence import CopyFence, CopyFenceError
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_ATTEMPTS_FIELD,
    DUPLICATE_RECONCILE_DUE_AT_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    DUPLICATE_RECONCILE_PENDING_FIELD,
    DUPLICATE_RECONCILE_TOKEN_FIELD,
    next_reconcile_token,
)
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Failed retries wait GRACE * 2**attempts (20, 40, 80, 160 minutes), so a
# short outage does not use up the budget.
MAX_RECONCILE_ATTEMPTS = 5
# A delivery holds an indexing slot while it reconciles: it starts no further copy after the slice, and
# is cut off at the limit, a hung store call included.
RECONCILE_SLICE_S = 20.0
RECONCILE_INLINE_LIMIT_S = 60.0
# The sweep shares the recovery pass with other repairs.
RECONCILE_PASS_S = 60.0
# One copy that hangs must not hold back the ones after it.
COPY_LIMIT_S = 60.0

_RECORDS = CollectionNames.RECORDS.value
_RECONCILED_STATUSES = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})
# FAILED is left out: the copy stays NOT_STARTED and takes the outcome of a later
# successful redrive, which a FAILED copy would never be offered.
_FINAL_EXTRACTION = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.SKIPPED.value})


@dataclass
class ReconcileProgress:
    """How far a walk over a record's copies (in key order) has come, and whether one of them failed."""

    after: str = ""
    failed: bool = False


@dataclass(frozen=True)
class OwnPromotion:
    """The copies a promotion un-parked, when it is all the pending flag stands for: ``token`` is its own arm."""

    copy_ids: frozenset[str]
    token: int


# Walks the sweep has not finished: record -> (the token, due time and vrid it goes on from, its progress). In memory: a
# restart, or a pass on another replica, only walks from the first copy again, and the flag stays until one walk is whole.
_unfinished: dict[str, tuple[tuple[object, object, object], ReconcileProgress]] = {}
_MAX_UNFINISHED = 1000


class DuplicateReconciler:
    def __init__(
        self,
        *,
        graph_provider: IGraphDBProvider,
        sink: Any,  # noqa: ANN401 - SinkOrchestrator; None when entities are off
        sync_vector_membership: Callable[[str], Awaitable[None]],
        logger: Logger,
    ) -> None:
        self.graph = graph_provider
        self.sink = sink
        self.sync_vector_membership = sync_vector_membership
        self.logger = logger

    async def _copy_relationships(self, record_id: str, sibling_key: str, fence: CopyFence | None) -> bool:
        if fence is None:
            return bool(await self.graph.copy_document_relationships(record_id, sibling_key))
        try:
            return bool(await self.graph.copy_document_relationships(record_id, sibling_key, fence=fence))
        except CopyFenceError:
            return False

    async def reconcile(
        self, record_id: str, virtual_record_id: str | None, *,
        only: Collection[str] | None = None, progress: ReconcileProgress | None = None, budget_s: float | None = None,
    ) -> bool | None:
        """Copy taxonomy edges and entity points from ``record_id`` to every
        same-org sibling of its virtual record (``only``: to those of them). Idempotent: edge copy is an
        upsert, and membership is recomputed from the graph.

        Returns whether every sibling was reconciled; failures are logged. None when ``budget_s`` ran out
        first (one copy is always done): ``progress`` then says where the next call goes on.
        """
        if not virtual_record_id:
            return True
        progress = progress if progress is not None else ReconcileProgress()
        started = time.monotonic()
        try:
            sibling_keys = sorted(
                key for key in (
                    await self.graph.get_records_by_virtual_record_id(virtual_record_id, raise_on_error=True)
                    or []
                )
                if key and key != record_id and key > progress.after and (only is None or key in only)
            )
            if not sibling_keys:
                return not progress.failed
            # A read that fails must fail the reconcile, so the pending flag stays
            # for the retry sweep; None is a record that is gone.
            source_doc = await self.graph.get_document(record_id, _RECORDS, raise_on_error=True)
            org_id = (source_doc or {}).get("orgId")
            if not org_id:
                return True

            if not progress.after:
                # First, and once for all copies: a promoted copy already reads as indexed, and search finds it only by this.
                try:
                    # The retry sweep runs with no org bound: the points are written for the record's own org.
                    with for_org(org_id, job="duplicate-reconcile"):
                        await self.sync_vector_membership(virtual_record_id)
                except Exception as e:
                    self.logger.warning(
                        "Membership sync for the duplicates of record %s (vrid=%s) failed: %s",
                        record_id, virtual_record_id, error_text(e),
                    )
                    progress.failed = True
            for position, sibling_key in enumerate(sibling_keys):
                if budget_s is not None and position and time.monotonic() - started >= budget_s:
                    return None
                try:
                    async with asyncio.timeout(COPY_LIMIT_S):
                        copied = await self._reconcile_copy(record_id, virtual_record_id, source_doc, sibling_key)
                except Exception as e:
                    self.logger.warning(
                        "Failed to reconcile duplicate %s of record %s: %s", sibling_key, record_id, error_text(e),
                    )
                    copied = False
                progress.failed = progress.failed or not copied
                progress.after = sibling_key
            return not progress.failed
        except Exception as e:
            self.logger.warning(
                "Failed to reconcile promoted duplicates for record %s (vrid=%s): %s",
                record_id, virtual_record_id, error_text(e),
            )
            return False

    async def _reconcile_copy(
        self, record_id: str, virtual_record_id: str, source_doc: dict[str, Any], sibling_key: str,
    ) -> bool:
        org_id = source_doc["orgId"]
        complete = True
        sibling_doc = await self.graph.get_document(sibling_key, _RECORDS, raise_on_error=True)
        # get_records_by_virtual_record_id is not org-scoped; a
        # virtualRecordId shared across orgs must not carry this
        # org's taxonomy to another tenant's record.
        if sibling_doc is None or sibling_doc.get("orgId") != org_id:
            if sibling_doc is not None:
                self.logger.warning(
                    "Skipping cross-org duplicate %s for record %s (vrid=%s)",
                    sibling_key, record_id, virtual_record_id,
                )
            return True
        fence = None
        if follows_its_content(sibling_doc.get("connectorName")) or follows_its_content(source_doc.get("connectorName")):
            if not (source_doc.get("contentRev") and sibling_doc.get("contentRev")) or holds_replaced_text(sibling_doc):
                return True  # its text was replaced: what its own run reads is its own
            fence = CopyFence(target_rev=sibling_doc["contentRev"], source_rev=source_doc["contentRev"])
        # The copy reports failure as False rather than raising.
        if not await self._copy_relationships(record_id, sibling_key, fence):
            self.logger.warning(
                "Taxonomy copy to duplicate %s of record %s failed", sibling_key, record_id,
            )
            return False
        # A copy indexed while the primary waited for classification on first
        # use took its NOT_STARTED; it shares the primary's outcome, set once
        # the taxonomy is there so the status never claims what is missing.
        outcome = source_doc.get("extractionStatus")
        if (
            outcome in _FINAL_EXTRACTION
            and sibling_doc.get("indexingStatus") == ProgressStatus.COMPLETED.value
            and sibling_doc.get("extractionStatus") == ProgressStatus.NOT_STARTED.value
            # A copy that owes its classification is settled by the revision's follower, which writes the outcome
            # together with the taxonomy it belongs to; this copy would otherwise read as final before it has it.
            and not sibling_doc.get(CLASSIFY_OWED_FIELD)
            # Fenced: a copy whose revision moved since the read is that revision's own.
            and not await self.graph.update_node_fields_if_match(
                sibling_key,
                _RECORDS,
                {"extractionStatus": outcome},
                {
                    "extractionStatus": ProgressStatus.NOT_STARTED.value,
                    "contentRev": sibling_doc.get("contentRev"),
                },
            )
        ):
            self.logger.warning(
                "Extraction status of duplicate %s of record %s not written", sibling_key, record_id,
            )
            complete = False
        # Separate from the taxonomy copy, which skips mentionsEntity. A
        # failure still lets the entity sync run, and keeps the reconcile
        # pending so a retry copies the mentions; the copy is an upsert.
        try:
            await self.graph.copy_named_entity_mentions(record_id, sibling_key, **({"fence": fence} if fence else {}))
        except Exception as exc:
            self.logger.warning(
                "Named-entity mention copy to duplicate %s of record %s failed: %s",
                sibling_key, record_id, type(exc).__name__,
            )
            complete = False
        if self.sink is not None and not await self.sink.sync_entities_for_duplicate(sibling_doc):
            self.logger.warning(
                "Entity sync for duplicate %s of record %s failed", sibling_key, record_id,
            )
            complete = False
        return complete


async def retry_pending_duplicate_reconciles(
    *,
    graph_provider: IGraphDBProvider,
    reconciler: DuplicateReconciler,
    logger: Logger,
    page_size: int,
    now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
) -> int:
    """Reconcile primaries whose pending flag is due: their handler did not
    clear it within ``DUPLICATE_RECONCILE_GRACE_MS`` of the promotion.

    Holds no ``record:<id>`` lease. The consumer hands back an event whose
    record lease it cannot take within seconds, so holding it through a
    reconcile would hold up a real update or delete; recovery's own lock already
    keeps sweeps apart, and a reconcile is idempotent. What must not race is the
    flag: it is cleared only while its due time is still the one this sweep
    read, so a promotion made meanwhile keeps its flag.

    The rows share ``RECONCILE_PASS_S``: a record with many copies gets a slice of it and is due again at once,
    going on from the copy it reached.

    A failure is counted on the record and pushes the due time back; after
    ``MAX_RECONCILE_ATTEMPTS`` the flag is cleared and the count kept, so an
    operator can find the record. Returns how many records were reconciled.
    """
    # The read spans every organisation; each row's follow-up is bound to the organisation the row carries.
    with system("duplicate_reconcile"):
        rows = await graph_provider.get_records_pending_duplicate_reconcile(
            due_before_ms=now_ms(), limit=page_size,
        )
    reconciled = 0
    started = time.monotonic()
    slice_s = max(RECONCILE_SLICE_S, RECONCILE_PASS_S / max(1, len(rows)))
    # The longest due first, so a record that gets slice after slice does not keep the others waiting.
    for row in sorted(rows, key=lambda r: _int(r.get(DUPLICATE_RECONCILE_DUE_AT_FIELD))):
        if time.monotonic() - started >= RECONCILE_PASS_S:
            break
        record_id = row.get("_key")
        if not record_id:
            continue
        org_id = row.get("orgId")
        due = row.get(DUPLICATE_RECONCILE_DUE_AT_FIELD)
        if not org_id:
            # Nothing can run for it, and left pending it would take a place in every page: clear the flag; it is counted once that applied.
            with system("duplicate_reconcile"):
                try:
                    cleared = await graph_provider.update_node_fields_if_match(
                        record_id, _RECORDS, _cleared(0),
                        {DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_DUE_AT_FIELD: due,
                         DUPLICATE_RECONCILE_TOKEN_FIELD: row.get(DUPLICATE_RECONCILE_TOKEN_FIELD)},
                    )
                except Exception:
                    cleared = False
                    logger.warning("duplicate_reconcile: could not drop the pending reconcile of %s", record_id, exc_info=True)
            if cleared:
                logger.warning("duplicate_reconcile: record %s has no organisation; its pending reconcile was dropped", record_id)
                platform_events.emit("recovery.org_pass.finished", job="duplicate_reconcile", outcome="no_org_row")
            continue
        with for_org(str(org_id), job="duplicate_reconcile"):
            try:
                if await _retry_one(graph_provider, reconciler, logger, record_id, now_ms, slice_s):
                    reconciled += 1
            except Exception:
                logger.warning(
                    "duplicate_reconcile: retry failed for record %s", record_id, exc_info=True,
                )
                try:
                    await _record_failure(
                        graph_provider, logger, record_id,
                        _int(row.get(DUPLICATE_RECONCILE_ATTEMPTS_FIELD)), due, now_ms,
                        row.get(DUPLICATE_RECONCILE_TOKEN_FIELD),
                    )
                except Exception:
                    logger.warning("duplicate_reconcile: could not count the failure on %s", record_id)
    if rows:
        logger.info(
            "duplicate_reconcile: retried %d pending record(s), reconciled %d", len(rows), reconciled,
        )
    return reconciled


async def _retry_one(
    graph_provider: IGraphDBProvider,
    reconciler: DuplicateReconciler,
    logger: Logger,
    record_id: str,
    now_ms: Callable[[], int],
    slice_s: float,
) -> bool:
    record = await graph_provider.get_document(record_id, _RECORDS)
    if not record or record.get(DUPLICATE_RECONCILE_PENDING_FIELD) is not True:
        return False
    due = record.get(DUPLICATE_RECONCILE_DUE_AT_FIELD)
    fence = {
        DUPLICATE_RECONCILE_PENDING_FIELD: True,
        DUPLICATE_RECONCILE_DUE_AT_FIELD: due,
        DUPLICATE_RECONCILE_TOKEN_FIELD: record.get(DUPLICATE_RECONCILE_TOKEN_FIELD),
    }
    if record.get("indexingStatus") not in _RECONCILED_STATUSES:
        # Reindexed or failed since the promotion: there is nothing to copy
        # now, and its next completion re-arms the flag if needed.
        await graph_provider.update_node_fields_if_match(
            record_id, _RECORDS, _cleared(0), fence,
        )
        logger.info(
            "duplicate_reconcile: record %s is %s; dropped its pending reconcile",
            record_id, record.get("indexingStatus"),
        )
        return False
    token, vrid = record.get(DUPLICATE_RECONCILE_TOKEN_FIELD), record.get("virtualRecordId")
    stopped_at, progress = _unfinished.pop(record_id, (None, None))
    if stopped_at != (token, due, vrid):
        progress = None  # promoted again or indexed anew since: other copies
    progress = progress or ReconcileProgress()
    done = await reconciler.reconcile(record_id, vrid, progress=progress, budget_s=slice_s)
    if done is None:
        again = now_ms()
        if await graph_provider.update_node_fields_if_match(
            record_id, _RECORDS, {DUPLICATE_RECONCILE_DUE_AT_FIELD: again}, fence,
        ):
            if len(_unfinished) >= _MAX_UNFINISHED:
                _unfinished.pop(next(iter(_unfinished)))
            _unfinished[record_id] = ((token, again, vrid), progress)
        return False
    if done:
        if await graph_provider.update_node_fields_if_match(record_id, _RECORDS, _cleared(0), fence):
            logger.info("duplicate_reconcile: reconciled record %s on retry", record_id)
            return True
        logger.info(
            "duplicate_reconcile: record %s was promoted again during the retry; flag kept",
            record_id,
        )
        return False
    await _record_failure(
        graph_provider, logger, record_id,
        _int(record.get(DUPLICATE_RECONCILE_ATTEMPTS_FIELD)), due, now_ms,
        record.get(DUPLICATE_RECONCILE_TOKEN_FIELD),
    )
    return False


async def rearm_failed_reconcile(
    graph_provider: IGraphDBProvider,
    logger: Logger,
    record_id: str,
    now_ms: Callable[[], int] | None = None,
) -> bool:
    """Keep a retry trigger for a reconcile whose every attempt failed.

    A sweep can clear the pending flag while a slow promotion is still in
    flight (it finds no promoted copies yet), so the handler's failed reconcile
    may find no flag left. The flag is set again with the first failure's
    backoff, and only when the record itself says it is not pending: a flag that
    is set (by the promotion, or by an earlier re-arm) already has its own due
    time and attempt count, which the sweep owns. The write is fenced on the
    flag, due time and indexing status that were read, so a promotion made meanwhile keeps its
    own flag. A record the sweep gave up on (attempt count at the limit) is not
    re-armed, so the retries stay bounded. Returns whether the flag was set; a failed read or write is logged and
    answers False.
    """
    try:
        # A failed read must raise (and be logged below), not answer None: here
        # None means the record is gone, and an unread record keeps no flag.
        record = await graph_provider.get_document(record_id, _RECORDS, raise_on_error=True)
        if not isinstance(record, dict):
            return False
        if record.get(DUPLICATE_RECONCILE_PENDING_FIELD) is True:
            return False
        if record.get("indexingStatus") not in _RECONCILED_STATUSES:
            return False
        attempts = _int(record.get(DUPLICATE_RECONCILE_ATTEMPTS_FIELD)) + 1
        if attempts >= MAX_RECONCILE_ATTEMPTS:
            return False
        return bool(
            await graph_provider.update_node_fields_if_match(
                record_id,
                _RECORDS,
                {
                    DUPLICATE_RECONCILE_PENDING_FIELD: True,
                    DUPLICATE_RECONCILE_ATTEMPTS_FIELD: attempts,
                    DUPLICATE_RECONCILE_DUE_AT_FIELD: (now_ms or get_epoch_timestamp_in_ms)() + DUPLICATE_RECONCILE_GRACE_MS * 2 ** attempts,
                    DUPLICATE_RECONCILE_TOKEN_FIELD: _int(record.get(DUPLICATE_RECONCILE_TOKEN_FIELD)) + 1,
                },
                {
                    DUPLICATE_RECONCILE_PENDING_FIELD: record.get(DUPLICATE_RECONCILE_PENDING_FIELD),
                    DUPLICATE_RECONCILE_DUE_AT_FIELD: record.get(DUPLICATE_RECONCILE_DUE_AT_FIELD),
                    DUPLICATE_RECONCILE_TOKEN_FIELD: record.get(DUPLICATE_RECONCILE_TOKEN_FIELD),
                    "indexingStatus": record.get("indexingStatus"),
                },
            )
        )
    except Exception as exc:
        logger.warning("Could not re-arm the reconcile of record %s: %s", record_id, type(exc).__name__)
        return False


async def _record_failure(
    graph_provider: IGraphDBProvider,
    logger: Logger,
    record_id: str,
    previous_attempts: int,
    due: object,
    now_ms: Callable[[], int],
    token: object = None,
) -> None:
    attempts = previous_attempts + 1
    fence = {
        DUPLICATE_RECONCILE_PENDING_FIELD: True,
        DUPLICATE_RECONCILE_DUE_AT_FIELD: due,
        DUPLICATE_RECONCILE_TOKEN_FIELD: token,
    }
    if attempts >= MAX_RECONCILE_ATTEMPTS:
        if await graph_provider.update_node_fields_if_match(
            record_id, _RECORDS, _cleared(attempts), fence,
        ):
            logger.warning(
                "duplicate_reconcile: giving up on record %s after %d attempts; its duplicates "
                "may lack taxonomy or entity points until reindexed",
                record_id, attempts,
            )
        return
    await graph_provider.update_node_fields_if_match(record_id, _RECORDS, {
        DUPLICATE_RECONCILE_ATTEMPTS_FIELD: attempts,
        DUPLICATE_RECONCILE_DUE_AT_FIELD: now_ms() + DUPLICATE_RECONCILE_GRACE_MS * 2 ** attempts,
    }, fence)


async def read_reconcile_token(graph_provider: IGraphDBProvider, record_id: str) -> int | None:
    """The record's arm token as it stands now (None: never armed), read before a reconcile."""
    record = await graph_provider.get_document(record_id, _RECORDS, raise_on_error=True)
    token = (record or {}).get(DUPLICATE_RECONCILE_TOKEN_FIELD)
    return token if isinstance(token, int) else None


async def own_promotion(
    graph_provider: IGraphDBProvider, record_id: str, before: Mapping[str, Any], copy_ids: Collection[str],
) -> OwnPromotion | None:
    """The promotion of ``copy_ids`` when nothing else is pending for the record as read ``before`` it: the flag was
    clear and the token has moved by the promotion's own arm alone. None: every copy has to be looked at."""
    if before.get(DUPLICATE_RECONCILE_PENDING_FIELD) or not copy_ids:
        return None
    try:
        token = await read_reconcile_token(graph_provider, record_id)
    except Exception:
        return None
    return OwnPromotion(frozenset(copy_ids), token) if token is not None and token == next_reconcile_token(before) else None


async def arm_pending_reconcile(graph_provider: IGraphDBProvider, record_id: str, now_ms: Callable[[], int] | None = None) -> None:
    """Arm the retry trigger: pending, attempts reset, due after the grace, and the token one higher, in one write.

    The write is fenced on the token it read, so two arms (even in one millisecond) never share a token.
    """
    for _ in range(3):
        token = await read_reconcile_token(graph_provider, record_id)
        if await graph_provider.update_node_fields_if_match(
            record_id, _RECORDS,
            {
                DUPLICATE_RECONCILE_PENDING_FIELD: True,
                DUPLICATE_RECONCILE_ATTEMPTS_FIELD: 0,
                DUPLICATE_RECONCILE_DUE_AT_FIELD: (now_ms or get_epoch_timestamp_in_ms)() + DUPLICATE_RECONCILE_GRACE_MS,
                DUPLICATE_RECONCILE_TOKEN_FIELD: (token or 0) + 1,
            },
            {DUPLICATE_RECONCILE_TOKEN_FIELD: token},
        ):
            return
    raise RuntimeError("could not arm the duplicate reconcile: the token kept moving")


async def clear_pending_reconcile(graph_provider: IGraphDBProvider, record_id: str, token: int | None) -> bool:
    """Clear the pending flag only while the token is still the one read before the reconcile: an arm made
    meanwhile (a later promotion) keeps its flag. Returns whether the flag was cleared."""
    return bool(await graph_provider.update_node_fields_if_match(
        record_id, _RECORDS, {DUPLICATE_RECONCILE_PENDING_FIELD: False}, {DUPLICATE_RECONCILE_TOKEN_FIELD: token},
    ))


def _cleared(attempts: int) -> dict[str, Any]:
    return {
        DUPLICATE_RECONCILE_PENDING_FIELD: False,
        DUPLICATE_RECONCILE_ATTEMPTS_FIELD: attempts,
        DUPLICATE_RECONCILE_DUE_AT_FIELD: None,
    }


def _int(value: object) -> int:
    try:
        return max(0, int(value or 0))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


__all__ = [
    "MAX_RECONCILE_ATTEMPTS",
    "DuplicateReconciler",
    "OwnPromotion",
    "ReconcileProgress",
    "arm_pending_reconcile",
    "clear_pending_reconcile",
    "own_promotion",
    "read_reconcile_token",
    "rearm_failed_reconcile",
    "retry_pending_duplicate_reconciles",
]
