"""Duplicate copies follow the enrichment of their content revision.

A copy of indexed content is searchable as soon as its twin's indexing has ended, and carries a
marker for each enrichment stage it still owes (``classifyOwed``, ``entitiesOwed``) in the same write
as its COMPLETED status. This module settles those markers from the revision's stage state, with the
stage's own per-record writers and with no resolver or model call, so a copy gets exactly what the
revision's output holds, even when the twin it was copied from is gone.

* ``FollowerEnrichment.settle`` writes one copy's outcome and removes its marker (the rules are in
  ``docs/indexing-service.md``, section 4.19).
* ``FollowerJobHandler`` consumes the ``pipeline-followers`` topic: one page of up to
  ``FOLLOWER_PAGE`` marked copies of ``(vrid, rev, stage)`` per delivery, with a continuation.
* ``FollowerSweep`` is the backstop for copies a follower missed: each copy is visited at most once at
  its single due time.
* ``FollowerPublisher`` publishes the jobs. Stage-terminal jobs, their continuations and the sweep's
  republishes are *row* jobs: they read and advance ``followers_after_key`` on the stage-state row, fenced
  on the run's attempt and on the key they read. A job with ``row=False`` never touches the row; nothing
  publishes one, so a promoted or attached copy is settled by the stage's terminal follower, the attach's
  inline settle or the sweep.

A follower never acks past a copy it could not settle without making that copy durable first: the copy's
due time is moved out (``FollowerEnrichment.retry_due``: as long as it has owed, from the grace period up to a
day; a copy that has owed a week is given up) before the page's progress advances, and the follower continues.
Only a failed due-time write fails the delivery.
"""

import logging
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org, org_of
from app.exceptions.indexing_exceptions import ProcessingError
from app.modules.pipeline.coordinator import (
    EventPublisher,
    FollowerRedrive,
    Representative,
)
from app.modules.pipeline.leases import RecordLeases, RevisionSuperseded
from app.modules.pipeline.models import (
    FollowerJob,
    ForeignStatus,
    StageJob,
    StageState,
    StageStatePatch,
    own_state,
)
from app.modules.pipeline.publisher import PublisherNotBoundError
from app.modules.pipeline.stage import StageStateStore
from app.modules.pipeline.stages.classify import (
    RESOLUTION_SNAPSHOT_KEY,
    resolution_is_absent,
)
from app.modules.pipeline.stages.entities import MENTION_SNAPSHOT_KEY
from app.services.graph_db.copy_fence import CopyFence, CopyFenceError
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    OWED_FIELDS,
    OWED_SINCE_FIELD,
    IGraphDBProvider,
    copy_enrichment_fields,
)
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
)
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.vector_db.membership import (
    own_record_keys,
    remaining_record_keys,
)
from app.utils.error_class import log_failure
from app.utils.user_errors import CONNECTOR_OFF, ENRICHMENT_FAILED

FOLLOWER_TOPIC = "pipeline-followers"
FOLLOWER_GROUP = "pipeline_followers_group"
FOLLOWER_EVENT = "followerJob"
#: The stages whose copies follow them. Both are stage-runtime stages (``registry.names()``); the follower
#: itself is not one.
FOLLOWER_STAGES: tuple[str, ...] = ("classify", "entities")
#: Copies one follower delivery settles.
FOLLOWER_PAGE = 64
#: Copies one sweep pass reads per stage.
SWEEP_PAGE = 500
#: Failed visits in a row that end an org's sweep pass: the stores are down then, and every further visit would wait for its timeouts too.
SWEEP_FAILURES_IN_A_ROW = 5

#: Why a copy of a revision with no source was finalised without its enrichment.
NO_ENRICHMENT_SOURCE = "no_enrichment_source"
#: Why a copy that could not be settled for ``OWED_GIVE_UP_MS`` was finalised without it. A later COMPLETED classification of its revision
#: marks it owing again (``reowe_finalised_copies``).
OWED_UNSETTLED = "owed_enrichment_unsettled"
#: The longest wait before a copy that cannot be settled is read again; the wait is how long it has owed, so it doubles from the grace.
OWED_RETRY_CAP_MS = 24 * 3_600_000
#: A copy that has owed this long and still cannot be settled is given up: bounded re-arms (about 14 from the grace period).
OWED_GIVE_UP_MS = 7 * 24 * 3_600_000
_LEGACY_LEASE_WAIT_S = 5.0
#: Extraction statuses of a twin whose enrichment has not ended.
_IN_FLIGHT_EXTRACTION = frozenset({ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value, ProgressStatus.PAUSED.value})
def _parked_while_connector_off(document: Mapping[str, Any]) -> bool:
    return (
        document.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value
        and document.get("reason") == CONNECTOR_OFF
        and bool(document.get("virtualRecordId"))
    )


#: Indexing statuses of a sibling that has not reached COMPLETED yet but can.
_INDEXING_AHEAD = frozenset({ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value})
_TERMINAL = frozenset({ProgressStatus.COMPLETED, ProgressStatus.SKIPPED, ProgressStatus.FAILED})
_IN_FLIGHT = frozenset({ProgressStatus.QUEUED, ProgressStatus.IN_PROGRESS, ProgressStatus.PAUSED})


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clock_of(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class FollowerFailed(ProcessingError):
    """A follower job the consumer must dead-letter (it cannot be parsed)."""


class SettleResult(StrEnum):
    SETTLED = "settled"  # output written, marker removed
    KEPT = "kept"  # FAILED outcome written, marker kept without a due time
    SKIPPED_NOOP = "noop"  # the fence failed or the copy is not owed: nothing to do
    ORPHAN = "orphan"  # the copy left the revision: markers removed
    IN_FLIGHT = "in_flight"  # the stage is running again: its terminal outcome carries the copy
    REDRIVE = "redrive"  # the state is superseded or missing: a representative is redriven


@dataclass(frozen=True)
class RevisionState:
    """What one page reads once: the state of ``(vrid, rev, stage)``, and whether the runtime recorded the revision."""

    state: StageState | None
    recorded: bool


class FollowerIO(Protocol):
    """The per-copy writers of a stage, bound to the copy's record and its lease."""

    async def write_classification(
        self, job: StageJob, copy_id: str, output: str, snapshot: Mapping[str, Any] | None
    ) -> bool:
        """The kept classification onto the copy by key. False when the copy moved on."""
        ...

    async def write_mentions(self, job: StageJob, copy_id: str, snapshot: Mapping[str, Any]) -> bool:
        """The kept mentions onto the copy by key. False when the copy moved on."""
        ...

    async def copy_from_twin(self, job: StageJob, twin_id: str, copy_id: str, stage: str) -> bool:
        """A revision with no snapshot: the twin's edges onto the copy, no resolver call."""
        ...

    async def resolve_snapshot(self, job: StageJob, copy_id: str, output: str) -> dict[str, Any] | None:
        """Resolve once for a revision with no snapshot and no live twin."""
        ...

    async def persist_for_copy(self, job: StageJob, copy_id: str, output: str) -> bool:
        """Entities of a revision with no snapshot and no live twin: write the kept extraction for the copy."""
        ...


class ConnectorActive(Protocol):
    async def __call__(self, connector_id: str) -> bool: ...


class FollowerPublisher:
    """Publishes follower jobs. A publish failure is logged and returned, never raised: the obligation stands on
    the stage-state row (row jobs) or on the copies' due times (fast-path jobs)."""

    def __init__(
        self,
        producer: EventPublisher,
        states: StageStateStore,
        *,
        logger: logging.Logger,
        clock_ms: Callable[[], int] = _now_ms,
    ) -> None:
        super().__init__()
        self._producer = producer
        self._states = states
        self._logger = logger
        self._clock_ms = clock_ms

    async def publish(self, job: FollowerJob) -> bool:
        try:
            return bool(
                await self._producer.send_event(
                    FOLLOWER_TOPIC, FOLLOWER_EVENT, job.model_dump(mode="json", by_alias=True), key=job.virtual_record_id
                )
            )
        except PublisherNotBoundError:
            return False
        except Exception:
            self._logger.warning("Publishing the follower job of %s failed; the sweep republishes it", job.state_key)
            return False

    async def publish_terminal(self, org_id: str, virtual_record_id: str, rev: str, stage: str, attempt: int) -> None:
        """The one follower job of a stage's terminal outcome (``row``). Never raises."""
        job = FollowerJob(org_id=org_id, virtual_record_id=virtual_record_id, rev=rev, stage=stage, row=True, attempt=attempt)
        try:
            if await self.publish(job):
                state = await self._states.get(job.state_key)
                if state is not None:
                    await self.mark_published(state)
        except Exception:
            self._logger.warning("Follower job of %s published but not marked; the sweep may republish it", job.state_key)

    async def mark_published(self, state: StageState) -> None:
        if isinstance(state.status, ForeignStatus) or state.status not in _TERMINAL:
            return
        _ = await self._states.cas(
            state.key,
            expected=state.status,
            new=state.status,
            patch=StageStatePatch(published_at_ms=self._clock_ms()),
            expected_attempt=state.attempt,
        )


@dataclass
class LegacyGroup:
    """The siblings of one virtual record as one pass read them, with what was asked of the store about them since."""

    documents: dict[str, Mapping[str, Any]]
    holds_edges: dict[str, bool] = field(default_factory=dict)


async def records_holding_enrichment_edges(graph: IGraphDBProvider, record_ids: Sequence[str], org_id: str) -> set[str]:
    """The records of ``record_ids`` that hold an enrichment edge: two reads for the whole list (taxonomy, then mentions of the rest)."""
    if not record_ids:
        return set()
    links = await graph.get_record_taxonomy_links(list(record_ids), include_departments=True)
    found = {str(link.get("recordId") or "") for link in links or []}
    rest = [key for key in record_ids if key not in found]
    if rest:
        mentions = await graph.get_named_entity_mentions_from_records(org_id, rest)
        found |= {str(mention.get("recordId") or "") for mention in mentions or []}
    return found & set(record_ids)


async def ran_for_another(graph: IGraphDBProvider, state: StageState) -> bool:
    """Whether the last run of ``state`` was for records of another organization. A state names the organization it was first
    written for and the records of its latest dispatch; its output belongs to those records. Where all of them are gone, a
    record of another organization on the same virtual record says it."""
    org_id = state.org_id or ""
    records = [await graph.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True) for key in state.record_ids]
    found = [document for document in records if document is not None]
    if found:
        return any(org_of(document) != org_id for document in found)
    keys = remaining_record_keys(await graph.get_records_by_virtual_record_id(state.virtual_record_id, raise_on_error=True))
    return bool(keys) and len(await own_record_keys(graph, state.virtual_record_id, org_id)) < len(keys)


class FollowerEnrichment:
    """Settles one copy from the state of its content revision."""

    def __init__(
        self,
        graph: IGraphDBProvider,
        states: StageStateStore,
        io_for: Callable[[StageJob], FollowerIO],
        *,
        logger: logging.Logger,
        stage_registered: Callable[[str], bool] = lambda _stage: True,
        clock_ms: Callable[[], int] = _now_ms,
        sync_entities: Callable[[Mapping[str, Any]], Awaitable[bool]] | None = None,
        record_leases: RecordLeases | None = None,
        entities_owed: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        super().__init__()
        self._entities_owed = entities_owed
        self._record_leases = record_leases
        self._graph = graph
        self._states = states
        self._io_for = io_for
        self._sync_entities = sync_entities
        self._logger = logger
        self._stage_registered = stage_registered
        self._clock_ms = clock_ms
        self.counters: Counter[str] = Counter()

    async def settle(self, row: Mapping[str, Any], stage: str, revision: RevisionState) -> SettleResult:
        """Settle one marked copy. ``row`` is the copy's document as the owed-copy query returned it.

        The order is write, then clear, and the clear acts on the state read before the write: the CAS is
        fenced on ``contentRev == rev`` and on the marker, so a copy that moved on or was already settled is a
        no-op. Raises when a write fails; the caller makes the copy durable."""
        marker, _due = OWED_FIELDS[stage]
        copy_id = str(row.get("id") or row.get("_key") or "")
        state = revision.state
        rev = state.rev if state is not None else str(row.get("contentRev") or "")
        if not row.get(marker):
            return SettleResult.SKIPPED_NOOP
        if row.get("indexingStatus") != ProgressStatus.COMPLETED.value or (
            state is not None and row.get("contentRev") != state.rev
        ):
            return await self._orphan(copy_id, str(row.get("contentRev") or rev))
        if not self._stage_registered(stage):
            # An install that has no such stage: nothing will ever run, so nothing is owed.
            fields = {"extractionStatus": ProgressStatus.SKIPPED.value} if stage == "classify" else {}
            return await self._finish(copy_id, rev, stage, fields)
        if state is None or isinstance(state.status, ForeignStatus):
            return SettleResult.REDRIVE
        status = state.status
        if status in _IN_FLIGHT or status is ProgressStatus.NOT_STARTED:
            return SettleResult.IN_FLIGHT
        if status is ProgressStatus.SKIPPED and state.superseded:
            return SettleResult.REDRIVE
        job = self._job_for(state, copy_id)
        if status is ProgressStatus.FAILED:
            fields = self._outcome_fields(stage, ProgressStatus.FAILED, state.reason)
            return await self._finish(
                copy_id, rev, stage, fields, keep_marker=True, fence_due=True, expected_due_ms=_due_of(row, stage)
            )
        if status is ProgressStatus.SKIPPED:
            return await self._finish(
                copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.SKIPPED, state.reason)
            )
        # COMPLETED
        if not state.output:
            # Completed with no output to write (nothing found): the outcome alone.
            return await self._finish(copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.COMPLETED, None))
        if not await self._write(job, copy_id, stage, state):
            return await self._orphan(copy_id, rev)
        return await self._finish(copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.COMPLETED, None))

    async def ended_for_another(self, state: StageState | None) -> bool:
        """Whether ``state`` ended with an outcome its copies must not take (``ran_for_another``): they settle as copies of a
        revision with no state. A superseded one is run again for them instead."""
        return (
            state is not None and not isinstance(state.status, ForeignStatus) and state.status in _TERMINAL
            and not state.superseded and await ran_for_another(self._graph, state)
        )

    async def read_legacy_group(self, vrid: str) -> LegacyGroup:
        """The records of one virtual record, read once (the keys, then each document), for every copy of the group a pass settles: a group of
        N copies costs N + 1 reads, not N per copy. The snapshot is the pass's view: a copy that settles meanwhile still reads as owing in it,
        which only makes it a source later, never wrongly."""
        documents: dict[str, Mapping[str, Any]] = {}
        if vrid:
            for key in sorted(await self._graph.get_records_by_virtual_record_id(vrid, raise_on_error=True) or []):
                document = await self._graph.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True) if key else None
                if document is not None:
                    documents[key] = document
        return LegacyGroup(documents)

    async def reowe_finalised_copies(self, org_id: str, vrid: str, rev: str, *, giver: Mapping[str, Any] | None = None) -> int:
        """A stage's COMPLETED classification of a revision gives its enrichment to the copies of that content a legacy settle finalised
        without one (SKIPPED or FAILED, from a snapshot outcome that was current when it was read): they are marked owing again, as the
        attach would have written them, and the stage's own followers settle them. A race of the legacy settle against the twin's
        classification therefore heals, whichever way it fell. Returns the copies marked. The write is fenced on the copy's own state.

        The classification is given by ``giver``, which the caller takes from the stage state when that is COMPLETED (the copies are settled from
        it); the worker publishes the terminal follower before it writes the twin's headline, so no sibling need be COMPLETED yet. Without a
        ``giver`` a COMPLETED sibling that owes nothing is looked for in the group."""
        if not vrid or not rev:
            return 0
        if self._graph.has_owed_copy_schema_gate() and not await self._graph.accepts_owed_copy_fields():
            return 0
        group = await self.read_legacy_group(vrid)
        if giver is None:
            giver = next(
                (
                    document for document in group.documents.values()
                    if org_of(document) == org_id and str(document.get("contentRev") or "") == rev and not document.get("isDeleted")
                    and document.get("indexingStatus") == ProgressStatus.COMPLETED.value
                    and document.get("extractionStatus") == ProgressStatus.COMPLETED.value
                    and not any(document.get(marker) for marker, _ in OWED_FIELDS.values())
                ),
                None,
            )
        if giver is None:
            return 0
        entities_owed = bool(await self._entities_owed()) if self._entities_owed is not None else False
        fields = copy_enrichment_fields(
            ProgressStatus.COMPLETED.value, giver, self._clock_ms() - DUPLICATE_RECONCILE_GRACE_MS, entities_owed=entities_owed
        )
        updates = {name: value for name, value in fields.items() if name != "contentRev"}
        if updates.get("extractionStatus") != ProgressStatus.NOT_STARTED.value:
            return 0
        marked = 0
        for key, document in group.documents.items():
            if (
                org_of(document) != org_id
                or str(document.get("contentRev") or "") != rev
                or document.get("isDeleted")  # a deleted record is never given an enrichment
                or document.get("indexingStatus") != ProgressStatus.COMPLETED.value
                or document.get("extractionStatus") not in (ProgressStatus.SKIPPED.value, ProgressStatus.FAILED.value)
                or any(document.get(marker) for marker, _ in OWED_FIELDS.values())
            ):
                continue
            expected = {
                "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": document.get("extractionStatus"),
                "contentRev": rev, "reason": document.get("reason"),
                **{marker: None for marker, _ in OWED_FIELDS.values()},
            }
            if await self._graph.update_node_fields_if_match(
                key, CollectionNames.RECORDS.value, {**updates, "reason": None}, expected, unset=("reason",)
            ):
                marked += 1
        if marked:
            self.counters["finalised_reowed"] += marked
        return marked

    def legacy_finalised(self) -> int:
        """How many copies legacy settles have finalised without an enrichment so far (a sweep or a page compares before and after). A copy given
        up at the retry cap counts: it ends SKIPPED like the others, and the twin may have ended between the pass's read of it and that write."""
        return self.counters["legacy_no_twin"] + self.counters["legacy_final_outcome"] + self.counters["owed_given_up"]

    async def heal_after_legacy(self, org_id: str, vrid: str, rev: str) -> None:
        """Once for a group a legacy pass finalised copies of: the twin may have been classified between the pass's last read and its writes, and
        its own follower may have looked for owing copies before those writes. The classification is taken from the stage state when that is
        COMPLETED, as the follower does. Best effort: the copies stay as the legacy settle left them, which is what they were before the heal."""
        giver = None
        try:
            state = own_state(await self._states.get(f"{vrid}:{rev}:classify"), org_id) if vrid and rev else None
            if (
                state is not None and not isinstance(state.status, ForeignStatus) and state.status is ProgressStatus.COMPLETED
                and not await self.ended_for_another(state)
            ):
                giver = {"extractionStatus": ProgressStatus.COMPLETED.value, "contentRev": rev}
        except Exception:
            # An unreadable state is no reason to skip the heal: without a giver it looks for a COMPLETED sibling in the group.
            self._logger.warning("followers.heal_state_read_failed vrid=%s", vrid, exc_info=True)
        try:
            _ = await self.reowe_finalised_copies(org_id, vrid, rev, giver=giver)
        except Exception:
            self._logger.warning("followers.reowe_after_legacy_failed vrid=%s", vrid, exc_info=True)

    async def settle_legacy(self, row: Mapping[str, Any], stage: str, group: LegacyGroup | None = None) -> SettleResult:
        """Settle a copy of a revision the stage runtime never recorded (content indexed before it existed, or a twin
        with no ``contentRev``). Nothing can be redriven for such a revision, so the copy takes its sibling twin's
        outcome, as the duplicate reconcile did: the twin's edges, its extraction status, the
        marker removed. With no live, final twin to copy from there is nothing to wait for either, so the copy ends
        SKIPPED (classify) with the reason recorded; it never stays owed. Raises when a write fails; the caller
        defers the copy (``settle_or_defer``)."""
        marker, _due = OWED_FIELDS[stage]
        copy_id = str(row.get("id") or row.get("_key") or "")
        rev = str(row.get("contentRev") or "")
        if not row.get(marker):
            return SettleResult.SKIPPED_NOOP
        if row.get("indexingStatus") != ProgressStatus.COMPLETED.value:
            return await self._orphan(copy_id, rev)
        if self._record_leases is None:
            return await self._settle_legacy_held(row, stage, copy_id, rev, group)

        async def still_current() -> bool:
            current = await self._graph.get_document(copy_id, CollectionNames.RECORDS.value, raise_on_error=True)
            return (
                current is not None
                and current.get("indexingStatus") == ProgressStatus.COMPLETED.value
                and str(current.get("contentRev") or "") == rev
                and bool(current.get(marker))
            )

        # Two settles of one copy (the attach's inline settle and the sweep's) must not interleave their copy and their marker write: the
        # copy's record lease serialises them, with the copy still on the revision and still owing.
        try:
            async with self._record_leases.hold(
                copy_id, owner=f"legacy:{stage}", wait_s=_LEGACY_LEASE_WAIT_S, still_current=still_current
            ):
                return await self._settle_legacy_held(row, stage, copy_id, rev, group)
        except RevisionSuperseded:
            return SettleResult.SKIPPED_NOOP

    async def _settle_legacy_held(
        self, row: Mapping[str, Any], stage: str, copy_id: str, rev: str, group: LegacyGroup | None
    ) -> SettleResult:
        twin, pending, final = await self._legacy_twin(row, copy_id, rev, group)
        if twin is None and pending is not None:
            # A live sibling of this revision that has not finished: indexed with its enrichment to come (between its indexed write
            # and the hand-off to the stages, classifying, or waiting for first use), or being indexed again. The revision is not
            # legacy, its stage state is only not recorded yet. The twin's own stage settles this copy when it ends; until then
            # the copy stays owed and is read again one grace period later. A twin whose hand-off was lost is recovered at its
            # root by the stranded-record sweep (indexed records waiting for classification with no recorded stage state, see
            # ``indexing_main._republish_stranded_records``); the copies only wait. The deferral is fenced on the due time this read saw.
            self.counters["legacy_pending"] += 1
            return await self.retry_later(row, stage, SettleResult.IN_FLIGHT, fence_due=True)
        if twin is None and final is not None:
            # A sibling of the same org and revision ended its classification without enrichment to copy (SKIPPED, FAILED): that is the
            # revision's outcome, and the copy takes it as the stage runtime would from a recorded state (``settle``): SKIPPED is final,
            # FAILED keeps the marker (a retry of the sibling that records the revision settles the copy then).
            if group is not None and not await self._snapshot_current(group, final):
                # The outcome comes from a snapshot read earlier in the pass, and the sibling has moved since (it was classified again, or
                # indexed onto other content): the copy is not finalised on it, it stays owed and is read again one grace period later.
                return await self._keep_owed(copy_id, rev, stage, row)
            self.counters["legacy_final_outcome"] += 1
            status = ProgressStatus(str(final.get("extractionStatus")))
            fields = self._outcome_fields(stage, status, final.get("reason"))
            if status is ProgressStatus.FAILED and stage == "classify":
                return await self._finish(
                    copy_id, rev, stage, fields, keep_marker=True, fence_due=True, expected_due_ms=_due_of(row, stage)
                )
            return await self._finish(copy_id, rev, stage, fields)
        if twin is None and group is not None and not await self._snapshot_current(group, None):
            return await self._keep_owed(copy_id, rev, stage, row)
        if twin is None:
            self.counters["legacy_no_twin"] += 1
            fields = self._outcome_fields(stage, ProgressStatus.SKIPPED, NO_ENRICHMENT_SOURCE)
            return await self._finish(copy_id, rev, stage, fields)
        twin_id = str(twin.get("id") or twin.get("_key") or "")
        # Both records are fenced on the revisions this read saw: a copy or a twin that moved on since writes nothing (the copy stays owed).
        fence = CopyFence(target_rev=rev, source_rev=str(twin.get("contentRev") or ""))
        if stage == "classify":
            if not await self._graph.copy_document_relationships(twin_id, copy_id, fence=fence):
                raise RuntimeError("the twin's relationships could not be copied")
            fields = {"extractionStatus": twin["extractionStatus"], "lastExtractionTimestamp": self._clock_ms()}
        else:
            await self._graph.copy_named_entity_mentions(twin_id, copy_id, fence=fence)
            if self._sync_entities is not None and not await self._sync_entities(row):
                raise RuntimeError("the entity sync of the copy failed")
            fields = {}
        self.counters["legacy_from_twin"] += 1
        return await self._finish(copy_id, rev, stage, fields)

    async def _keep_owed(self, copy_id: str, rev: str, stage: str, row: Mapping[str, Any]) -> SettleResult:
        """The snapshot a copy would be finalised on has moved: it stays owed and is read again later (``retry_due``)."""
        self.counters["legacy_final_moved"] += 1
        return await self.retry_later(row, stage, SettleResult.IN_FLIGHT, fence_due=True)

    async def _snapshot_current(self, group: LegacyGroup, final: Mapping[str, Any] | None) -> bool:
        """Whether what a copy is about to be finalised on still holds: the final sibling (if any) has the outcome, revision and indexing
        state the group snapshot read for it, and no unstamped COMPLETED sibling the snapshot found without edges has gained one since."""
        if final is not None:
            key = str(final.get("id") or final.get("_key") or "")
            now = await self._graph.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True) if key else None
            if now is None or any(
                now.get(name) != final.get(name) for name in ("extractionStatus", "contentRev", "reason", "indexingStatus")
            ):
                return False
        unproven = [key for key in group.documents if group.holds_edges.get(key) is False]
        if unproven:
            # One batch for every sibling still without edges, not one read per sibling per copy.
            gained = await self._probe_enrichment_edges(unproven, org_of(group.documents[unproven[0]]))
            for key in gained:
                group.holds_edges[key] = True
            if gained:
                return False
        return True

    async def _legacy_twin(
        self, row: Mapping[str, Any], copy_id: str, rev: str, group: LegacyGroup | None = None
    ) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None, Mapping[str, Any] | None]:
        """``(source, pending, final)`` among the live siblings of the copy's virtual record, of the same org and the same content.

        * ``source``: a COMPLETED classification that owes nothing, whose edges the copy takes.
        * ``pending``: a sibling that can still produce an outcome (indexed with its enrichment to come, or being indexed again: QUEUED or
          IN_PROGRESS), when there is no source.
        * ``final``: a sibling whose classification ended without enrichment to copy (SKIPPED or FAILED), when there is neither: its outcome is
          the revision's.

        A sibling that was itself finalised for want of a source is none of these. Same content is the same org and the same ``contentRev``; a
        sibling with no ``contentRev`` is indexed content from before revisions were recorded, and as it holds this virtual record (the lookup
        is by it) it is the same content as a copy that was given its revision when it attached to it."""
        vrid = str(row.get("virtualRecordId") or "")
        if not vrid:
            return None, None, None
        group = group or await self.read_legacy_group(vrid)
        pending: Mapping[str, Any] | None = None
        final: Mapping[str, Any] | None = None
        for key in sorted(k for k in group.documents if k != copy_id):
            document = group.documents[key]
            if (
                org_of(document) != org_of(row)
                or str(document.get("contentRev") or "") not in (rev, "")
            ):
                continue
            if document.get("indexingStatus") in _INDEXING_AHEAD or _parked_while_connector_off(document):
                # It will reach COMPLETED (and record its stages) or fail; an indexed twin parked by a connector that was turned off
                # meanwhile is indexed again when the connector is turned on.
                pending = pending or document
                continue
            if document.get("indexingStatus") != ProgressStatus.COMPLETED.value:
                continue
            if any(document.get(marker) for marker, _ in OWED_FIELDS.values()):
                continue  # a copy that owes is not a source
            status = document.get("extractionStatus")
            if document.get("reason") in (NO_ENRICHMENT_SOURCE, OWED_UNSETTLED):
                continue      # a copy's own outcome (no source, or given up at the retry cap) is no decision about the content
            if status == ProgressStatus.COMPLETED.value:
                # A source holds an enrichment: every real classification stamps ``lastExtractionTimestamp``, and so does a settle. A
                # duplicate promoted by a release up to 1.3.0 was never stamped but holds the edges the reconciler copied onto it; a copy
                # attached while the schema could not take the markers holds none (and the owed-copy repair has yet to reach it). So an
                # unstamped sibling is a source only if it holds an enrichment edge of its own, taxonomy or mention.
                if document.get("lastExtractionTimestamp") is None and not await self._holds_an_enrichment_edge(key, group):
                    continue
                return document, None, None
            if status in _IN_FLIGHT_EXTRACTION or (
                status == ProgressStatus.NOT_STARTED.value and document.get("extractionDeferred")
            ):
                # An indexed twin's hand-off outranks one that is being indexed again. A classification that has sat IN_PROGRESS past stale
                # recovery's window is waited on too: nothing stamps ``lastExtractionTimestamp`` while it runs, so a slow classification looks the
                # same as a dead one, and recovery (``_enrichment_cut_short``) re-queues the dead one. Finalising the copy on it would leave
                # the copy without the enrichment for good when the classification ends by a path no follower job reports. The copy stays
                # owed instead, so the sweep reads it again, and the retry cap (``OWED_GIVE_UP_MS``) ends the wait on a twin that never ends.
                pending = document
            elif status == ProgressStatus.SKIPPED.value or (status == ProgressStatus.FAILED.value and final is None):
                # SKIPPED is a decision about the content; FAILED may be retried, so it is taken only when no sibling decided.
                final = document
        return None, pending, (final if pending is None else None)

    async def _probe_enrichment_edge(self, record_id: str) -> bool:
        links = await self._graph.get_record_taxonomy_links([record_id], include_departments=True)
        return bool(links) or bool(await self._graph.get_named_entities_for_record(record_id))

    async def _probe_enrichment_edges(self, record_ids: Sequence[str], org_id: str) -> set[str]:
        return await records_holding_enrichment_edges(self._graph, record_ids, org_id)

    async def _holds_an_enrichment_edge(self, record_id: str, group: LegacyGroup) -> bool:
        if record_id not in group.holds_edges:
            group.holds_edges[record_id] = await self._probe_enrichment_edge(record_id)
        return group.holds_edges[record_id]

    def _job_for(self, state: StageState, copy_id: str) -> StageJob:
        return state.to_job().model_copy(update={"record_ids": (copy_id,)})

    def _outcome_fields(self, stage: str, status: ProgressStatus, reason: str | None) -> dict[str, Any]:
        if stage != "classify":
            return {}
        fields: dict[str, Any] = {"extractionStatus": status.value, "lastExtractionTimestamp": self._clock_ms()}
        if status is ProgressStatus.FAILED:
            # What the twin's record shows (`worker._failed_reason_for_users`): the stage state keeps the internal reason, which can quote the
            # model's output, and the record's `reason` is read by users.
            fields["reason"] = ENRICHMENT_FAILED
        elif status is ProgressStatus.COMPLETED:
            fields["reason"] = None      # a failure sentence an earlier settle wrote does not outlive the classification (a null drops the field)
        elif reason is not None:
            fields["reason"] = reason
        return fields

    async def _write(self, job: StageJob, copy_id: str, stage: str, state: StageState) -> bool:
        """Write the revision's output onto the copy by key. False when the copy moved on."""
        io = self._io_for(job)
        output = state.output or ""
        if stage == "classify":
            snapshot = _read_key(output, RESOLUTION_SNAPSHOT_KEY)
            if snapshot is None:
                if resolution_is_absent(output):
                    # The save resolved nothing (resolution off or shadow): there is no snapshot to wait for or to build.
                    return await io.write_classification(job, copy_id, output, None)
                return await self._classify_without_snapshot(io, job, copy_id, state)
            return await io.write_classification(job, copy_id, output, snapshot)
        snapshot = _read_key(output, MENTION_SNAPSHOT_KEY)
        if snapshot is None:
            return await self._entities_without_snapshot(io, job, copy_id, state)
        return await io.write_mentions(job, copy_id, snapshot)

    async def _live_twin(self, state: StageState, copy_id: str) -> str | None:
        """The revision's owner while it is live, COMPLETED and still on ``rev``: its edges can be copied."""
        for candidate in state.record_ids:
            if candidate == copy_id:
                continue
            document = await self._graph.get_document(candidate, CollectionNames.RECORDS.value, raise_on_error=True)
            if (
                document is not None
                and org_of(document) == state.org_id
                and document.get("contentRev") == state.rev
                and document.get("indexingStatus") == ProgressStatus.COMPLETED.value
                and not document.get("classifyOwed")
                and not document.get("entitiesOwed")
            ):
                return candidate
        return None

    async def _classify_without_snapshot(self, io: FollowerIO, job: StageJob, copy_id: str, state: StageState) -> bool:
        """A v1 output: from the twin's edges while it is live (0 resolver calls), else resolve once for the revision
        and keep the snapshot with the state so the other copies settle by key."""
        twin = await self._live_twin(state, copy_id)
        if twin is not None:
            self.counters["from_twin"] += 1
            return await io.copy_from_twin(job, twin, copy_id, "classify")
        # An earlier copy of this revision may have kept the snapshot since this page read the state: read it afresh, so
        # the resolver runs once per revision, not once per copy of the page.
        latest = await self._states.get(state.key)
        if latest is not None and latest.attempt != state.attempt:
            latest = None  # another run's output
        kept_snapshot = _read_key(latest.output or "", RESOLUTION_SNAPSHOT_KEY) if latest is not None else None
        if kept_snapshot is not None and latest is not None:
            self.counters["from_kept_snapshot"] += 1
            return await io.write_classification(job, copy_id, latest.output or "", kept_snapshot)
        snapshot = await io.resolve_snapshot(job, copy_id, state.output or "")
        if snapshot is None:
            raise RuntimeError("no resolution snapshot could be built")
        self.counters["resolved"] += 1
        kept = _with_key(state.output or "{}", RESOLUTION_SNAPSHOT_KEY, snapshot)
        _ = await self._states.cas(
            state.key, expected=ProgressStatus.COMPLETED, new=ProgressStatus.COMPLETED,
            patch=StageStatePatch(output=kept), expected_attempt=state.attempt,
        )
        return await io.write_classification(job, copy_id, kept, snapshot)

    async def _entities_without_snapshot(self, io: FollowerIO, job: StageJob, copy_id: str, state: StageState) -> bool:
        twin = await self._live_twin(state, copy_id)
        if twin is not None:
            self.counters["from_twin"] += 1
            return await io.copy_from_twin(job, twin, copy_id, "entities")
        self.counters["resolved"] += 1
        return await io.persist_for_copy(job, copy_id, state.output or "")

    async def _finish(
        self,
        copy_id: str,
        rev: str,
        stage: str,
        fields: dict[str, Any],
        *,
        keep_marker: bool = False,
        expected_due_ms: int | None = None,
        fence_due: bool = False,
    ) -> SettleResult:
        # Keeping the marker only removes the due time: that removal is fenced on the due value this settle read,
        # so it cannot erase one a follower wrote since (a follower that wrote a due time since is not overwritten). Removing the marker is final.
        if await self._graph.settle_owed_copy(
            copy_id, rev, stage, fields, keep_marker=keep_marker,
            expected_due_ms=expected_due_ms, fence_due=fence_due
        ):
            self.counters["settled"] += 1
            self._logger.info("followers.settled copy=%s stage=%s", copy_id, stage)
            return SettleResult.KEPT if keep_marker else SettleResult.SETTLED
        return SettleResult.SKIPPED_NOOP

    async def _orphan(self, copy_id: str, rev: str) -> SettleResult:
        _ = await self._graph.remove_orphan_owed_markers(copy_id, rev)
        self.counters["marker_orphaned"] += 1
        self._logger.warning("followers.marker_orphaned copy=%s", copy_id)
        return SettleResult.ORPHAN

    async def settle_or_defer(
        self, row: Mapping[str, Any], stage: str, revision: RevisionState, *, legacy: bool = False, group: LegacyGroup | None = None
    ) -> SettleResult:
        """``settle``, with the deferral rule: a copy that cannot be settled is given a due time of now +
        ``DUPLICATE_RECONCILE_GRACE_MS`` (fenced on its marker) and the caller continues. Only a failed due-time
        write raises, which fails the delivery."""
        try:
            if legacy:
                return await self.settle_legacy(row, stage, group)
            return await self.settle(row, stage, revision)
        except PrecisionFlip:
            raise
        except CopyFenceError:
            # Not a failure: the copy or its source moved to another revision while the copy was being made. Nothing was written; the copy is
            # read again against the records as they are then.
            self.counters["copy_fenced"] += 1
            copy_id = str(row.get("id") or row.get("_key") or "")
            self._logger.info("followers.copy_fenced copy=%s stage=%s", copy_id, stage)
            return await self.retry_later(row, stage, SettleResult.SKIPPED_NOOP)
        except Exception as exc:
            self.counters["settle_failed"] += 1
            copy_id = str(row.get("id") or row.get("_key") or "")
            self._logger.warning("followers.settle_failed copy=%s stage=%s error=%s", copy_id, stage, type(exc).__name__)
            return await self.retry_later(row, stage, SettleResult.SKIPPED_NOOP)

    def retry_due(self, row: Mapping[str, Any]) -> int | None:
        """When a copy that cannot be settled now is read again: after as long as it has been retried (since ``owedSince``, else its attach),
        at least the grace period and at most ``OWED_RETRY_CAP_MS``, so the waits double. None once that is ``OWED_GIVE_UP_MS``."""
        now = self._clock_ms()
        since = _clock_of(row.get(OWED_SINCE_FIELD)) or _clock_of(row.get("lastIndexTimestamp"))
        owed_for = now - since if since is not None else 0
        if owed_for >= OWED_GIVE_UP_MS:
            return None
        return now + min(max(DUPLICATE_RECONCILE_GRACE_MS, owed_for), OWED_RETRY_CAP_MS)

    async def _restart_retry_clock(self, row: Mapping[str, Any], stage: str) -> Mapping[str, Any]:
        """A copy with no due time was waiting on a stage that carries it (its due time was removed): that wait is not retry history. Its
        retries start now, fenced on it still waiting on this revision; one that moved meanwhile is left to the fenced due-time write."""
        marker, due_field = OWED_FIELDS[stage]
        now = self._clock_ms()
        expected = {marker: True, due_field: None, "contentRev": row.get("contentRev")}
        key = str(row.get("id") or row.get("_key") or "")
        _ = await self._graph.update_node_fields_if_match(key, CollectionNames.RECORDS.value, {OWED_SINCE_FIELD: now}, expected)
        return {**row, OWED_SINCE_FIELD: now}

    async def retry_later(
        self, row: Mapping[str, Any], stage: str, result: SettleResult, *, fence_due: bool = False, give_up: bool = True
    ) -> SettleResult:
        """Read the copy again at ``retry_due`` (fenced on the due time the caller read, when asked), or give it up. A classification given
        up ends SKIPPED (``OWED_UNSETTLED``) and is re-owed by the revision's next COMPLETED classification (``reowe_finalised_copies``); an
        entities give-up only removes the marker (the copy has no entity status to carry a reason, and nothing re-owes entities), so it is
        final for the revision and logged with its reason. ``give_up=False``: a copy past that time is read again after the longest wait."""
        copy_id = str(row.get("id") or row.get("_key") or "")
        rev = str(row.get("contentRev") or "")
        if _due_of(row, stage) is None:
            row = await self._restart_retry_clock(row, stage)
        due = self.retry_due(row)
        if due is None and not give_up:
            due = self._clock_ms() + OWED_RETRY_CAP_MS
        if due is None:
            self.counters["owed_given_up"] += 1
            self._logger.warning(
                "followers.owed_given_up copy=%s stage=%s reason=%s owed_since=%s", copy_id, stage, OWED_UNSETTLED,
                row.get(OWED_SINCE_FIELD) or row.get("lastIndexTimestamp"),
            )
            return await self._finish(copy_id, rev, stage, self._outcome_fields(stage, ProgressStatus.SKIPPED, OWED_UNSETTLED))
        _ = await self._graph.set_owed_due_time(
            copy_id, rev, stage, due, fence_due=fence_due, expected_due_ms=_due_of(row, stage) if fence_due else None
        )
        return result


class RepresentativePicker:
    """The smallest-key live owed copy whose connector is active and whose record lease is free."""

    def __init__(
        self,
        connector_active: ConnectorActive | None = None,
        lease_free: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        super().__init__()
        self._connector_active = connector_active
        self._lease_free = lease_free

    async def pick(self, rows: Sequence[Mapping[str, Any]], rev: str) -> Representative | None:
        for row in sorted(rows, key=lambda r: str(r.get("id") or r.get("_key") or "")):
            copy_id = str(row.get("id") or row.get("_key") or "")
            if row.get("indexingStatus") != ProgressStatus.COMPLETED.value or row.get("contentRev") != rev:
                continue
            connector_id = str(row.get("connectorId") or "")
            if self._connector_active is not None and not await self._connector_active(connector_id):
                continue
            if self._lease_free is not None and not await self._lease_free(copy_id):
                continue
            return Representative(record_id=copy_id, connector_id=connector_id)
        return None


class RevisionRedriver(Protocol):
    async def redrive_for_followers(
        self, virtual_record_id: str, rev: str, stage: str, representative: Representative, *, org_id: str
    ) -> FollowerRedrive: ...

    async def has_seen_revision(self, virtual_record_id: str, rev: str, *, org_id: str | None = None) -> bool: ...


class FollowerJobHandler:
    """Consumes ``pipeline-followers``: one page of marked copies per delivery, with a continuation."""

    def __init__(
        self,
        graph: IGraphDBProvider,
        states: StageStateStore,
        enrichment: FollowerEnrichment,
        publisher: FollowerPublisher,
        redriver: RevisionRedriver,
        picker: RepresentativePicker,
        *,
        logger: logging.Logger,
        page: int = FOLLOWER_PAGE,
    ) -> None:
        super().__init__()
        self._graph = graph
        self._states = states
        self._enrichment = enrichment
        self._publisher = publisher
        self._redriver = redriver
        self._picker = picker
        self._logger = logger
        self._page = page

    async def __call__(self, message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
        try:
            job = FollowerJob.model_validate(message.payload)
        except ValueError as exc:
            raise FollowerFailed(f"invalid follower job: {exc}") from exc
        await self.handle(job)
        data = PipelineEventData(record_id=f"followers:{job.state_key}:{job.after_key}")
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=data)
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=data)

    async def handle(self, job: FollowerJob) -> None:
        """One page. Raises only when a copy's due-time write failed (the delivery is then not acked)."""
        with for_org(job.org_id, job="followers"):
            await self._handle(job)

    async def _handle(self, job: FollowerJob) -> None:
        state = own_state(await self._states.get(job.state_key), job.org_id)
        revision = RevisionState(state=state, recorded=state is not None)
        after = job.after_key
        row_key: str | None = None
        if job.row:
            # A continuation carries its attempt; one whose attempt is no longer the row's is a no-op: the
            # current attempt's chain owns the row.
            if state is None or isinstance(state.status, ForeignStatus) or state.attempt != job.attempt:
                return
            if not state.followers_due or state.status not in _TERMINAL:
                return
            row_key = state.followers_after_key
            after = max(after, row_key or "")
        not_theirs = await self._enrichment.ended_for_another(state)
        if (
            job.row and job.stage == "classify" and row_key is None and state is not None and not not_theirs
            and not isinstance(state.status, ForeignStatus) and state.status is ProgressStatus.COMPLETED
        ):
            try:
                _ = await self._enrichment.reowe_finalised_copies(
                    job.org_id, job.virtual_record_id, job.rev,
                    giver={"extractionStatus": ProgressStatus.COMPLETED.value, "contentRev": job.rev},
                )
            except Exception:
                # Best effort: the copies stay as the legacy settle left them, which is what they were before this heal existed.
                self._logger.warning("followers.reowe_failed state=%s", job.state_key, exc_info=True)
        # One row more than a page says whether a continuation is needed, so n - 1 copies take
        # exactly ceil((n - 1) / page) deliveries.
        fetched = await self._graph.owed_copies_for_revision(
            job.org_id, job.virtual_record_id, job.rev, job.stage, after, self._page + 1
        )
        more = len(fetched) > self._page
        rows = fetched[: self._page]
        if not_theirs or (
            state is None and not await self._redriver.has_seen_revision(job.virtual_record_id, job.rev, org_id=job.org_id)
        ):
            # Never recorded by the stage runtime for them: nothing to redrive, the copies take their twin's outcome.
            group = await self._enrichment.read_legacy_group(job.virtual_record_id) if rows else None
            finalised = self._enrichment.legacy_finalised()
            for row in rows:
                _ = await self._enrichment.settle_or_defer(row, job.stage, revision, legacy=True, group=group)
            if job.stage == "classify" and self._enrichment.legacy_finalised() != finalised:
                await self._enrichment.heal_after_legacy(job.org_id, job.virtual_record_id, job.rev)
            if state is None:
                if more and not job.row:
                    await self._continue(job, str(rows[-1].get("id") or rows[-1].get("_key")))
                return
            rows_left: Sequence[Mapping[str, Any]] = ()
        elif state is None or isinstance(state.status, ForeignStatus) or (
            state.status is ProgressStatus.SKIPPED and state.superseded
        ):
            await self._redrive(job, rows, state)
            return
        else:
            rows_left = rows
        for row in rows_left:
            result = await self._enrichment.settle_or_defer(row, job.stage, revision)
            if result is SettleResult.REDRIVE:
                await self._redrive(job, rows, state)
                return
        if not job.row:
            if more:
                await self._continue(job, str(rows[-1].get("id") or rows[-1].get("_key")))
            return
        assert state is not None
        if more:
            last = str(rows[-1].get("id") or rows[-1].get("_key"))
            if await self._states.followers_cas(
                job.state_key, expected_attempt=state.attempt, expected_after_key=row_key, after_key=last,
                clear_due=False,
            ):
                await self._continue(job, last)
            return
        _ = await self._states.followers_cas(
            job.state_key, expected_attempt=state.attempt, expected_after_key=row_key, after_key=None, clear_due=True
        )

    async def _continue(self, job: FollowerJob, last: str) -> None:
        if not await self._publisher.publish(job.model_copy(update={"after_key": last})):
            self._logger.warning(
                "followers: the continuation of %s was not published; the sweep resumes it", job.state_key
            )

    async def _redrive(self, job: FollowerJob, rows: Sequence[Mapping[str, Any]], state: StageState | None) -> None:
        """The revision's state is superseded or missing: one representative copy re-runs the stage and the
        others settle from its result. Once per revision: the claim is a CAS."""
        if not rows:
            return
        if state is None and not await self._redriver.has_seen_revision(job.virtual_record_id, job.rev, org_id=job.org_id):
            return
        representative = await self._picker.pick(rows, job.rev)
        if representative is None:
            return
        outcome = await self._redriver.redrive_for_followers(job.virtual_record_id, job.rev, job.stage, representative, org_id=job.org_id)
        if outcome is FollowerRedrive.NOT_APPLICABLE:
            # An unregistered stage: nothing is owed.
            revision = RevisionState(state=None, recorded=False)
            for row in rows:
                _ = await self._enrichment.settle_or_defer(row, job.stage, revision)
        self._enrichment.counters["redriven"] += int(outcome is FollowerRedrive.CLAIMED)
        self._logger.info("followers.redriven vrid=%s stage=%s outcome=%s", job.virtual_record_id, job.stage, outcome.value)


class FollowerSweep:
    """The copy sweep: each marked copy is visited at most once, at its single due time.

    A visit settles the copy, removes its due time when the stage is in flight (the stage's terminal outcome
    carries it), or redrives a representative for a superseded or missing state. A copy whose settle failed is
    given a new due time by ``settle_or_defer``."""

    def __init__(
        self,
        graph: IGraphDBProvider,
        states: StageStateStore,
        enrichment: FollowerEnrichment,
        redriver: RevisionRedriver,
        picker: RepresentativePicker,
        *,
        logger: logging.Logger,
        clock_ms: Callable[[], int] = _now_ms,
        page: int = SWEEP_PAGE,
    ) -> None:
        super().__init__()
        self._graph = graph
        self._states = states
        self._enrichment = enrichment
        self._redriver = redriver
        self._picker = picker
        self._logger = logger
        self._clock_ms = clock_ms
        self._page = page

    async def run_org(self, org_id: str) -> int:
        """One pass for one org (the caller binds it): at most one page of due copies per stage. Returns visits.
        A revision whose visit fails keeps none of the others from theirs: it is logged, its copies get a later due time (they would
        fill the next pass's page again) and the first failure is raised at the end, or after ``SWEEP_FAILURES_IN_A_ROW``."""
        visits = failed_in_a_row = 0
        failure: Exception | None = None
        now = self._clock_ms()
        for stage in FOLLOWER_STAGES:
            rows = await self._graph.owed_copies_due(org_id, stage, now, None, self._page)
            groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
            for row in rows:
                groups.setdefault((str(row.get("virtualRecordId") or ""), str(row.get("contentRev") or "")), []).append(row)
            for (vrid, rev), members in groups.items():
                visits += len(members)
                try:
                    await self._visit_group(org_id, stage, vrid, rev, members)
                    failed_in_a_row = 0
                except Exception as exc:
                    log_failure(self._logger, "followers.visit_failed", exc, include_error_text=False, virtual_record_id=vrid, stage=stage)
                    failure = failure or exc
                    await self._defer_failed(stage, vrid, members)
                    failed_in_a_row += 1
                    if failed_in_a_row >= SWEEP_FAILURES_IN_A_ROW:
                        raise failure from None
        if failure is not None:
            raise failure
        return visits

    async def _defer_failed(self, stage: str, vrid: str, members: list[Mapping[str, Any]]) -> None:
        """A later due time for the copies of a failed visit, fenced on the one this pass read: a copy the visit had already
        settled or handed on keeps what it got. None is given up, however long it has owed: a failed visit looks the same when a
        store is down. Never raises: a copy it cannot write stays due."""
        try:
            for row in members:
                _ = await self._enrichment.retry_later(row, stage, SettleResult.SKIPPED_NOOP, fence_due=True, give_up=False)
        except Exception as exc:
            log_failure(self._logger, "followers.defer_failed", exc, include_error_text=False, virtual_record_id=vrid, stage=stage)

    async def settle_copy(self, copy_id: str, stage: str) -> SettleResult | None:
        """The attach path's inline settle of its own copy, right after its COMPLETED write. A stage still in flight, or a
        superseded or missing state, is left to the stage's terminal follower and to the sweep (the copy's due time)."""
        row = await self._graph.get_document(copy_id, CollectionNames.RECORDS.value, raise_on_error=True)
        if not row or not row.get(OWED_FIELDS[stage][0]):
            return None
        vrid, rev = str(row.get("virtualRecordId") or ""), str(row.get("contentRev") or "")
        org_id = org_of(row) or ""
        state = own_state(await self._states.get(f"{vrid}:{rev}:{stage}"), org_id) if vrid and rev else None
        legacy = await self._enrichment.ended_for_another(state) or (
            state is None and not await self._redriver.has_seen_revision(vrid, rev, org_id=org_id)
        )
        return await self._enrichment.settle_or_defer(
            row, stage, RevisionState(state=state, recorded=state is not None), legacy=legacy
        )

    async def _visit_group(
        self, org_id: str, stage: str, vrid: str, rev: str, members: list[Mapping[str, Any]]
    ) -> None:
        state = own_state(await self._states.get(f"{vrid}:{rev}:{stage}"), org_id) if vrid and rev else None
        revision = RevisionState(state=state, recorded=state is not None)
        if await self._enrichment.ended_for_another(state) or (
            state is None and not await self._redriver.has_seen_revision(vrid, rev, org_id=org_id)
        ):
            # Never recorded by the stage runtime for them (legacy content, or a twin with no revision): each copy takes its
            # twin's outcome. A copy that cannot be settled now is deferred by ``settle_or_defer``.
            group = await self._enrichment.read_legacy_group(vrid)
            finalised = self._enrichment.legacy_finalised()
            for row in members:
                _ = await self._enrichment.settle_or_defer(row, stage, revision, legacy=True, group=group)
            if stage == "classify" and self._enrichment.legacy_finalised() != finalised:
                await self._enrichment.heal_after_legacy(org_id, vrid, rev)
            return
        attempted = covered = False
        for row in members:
            copy_id = str(row.get("id") or row.get("_key") or "")
            result = await self._enrichment.settle_or_defer(row, stage, revision)
            if result is SettleResult.REDRIVE and not attempted:
                attempted = True
                covered = await self._redrive(org_id, stage, vrid, rev, members, state)
            if result in (SettleResult.IN_FLIGHT, SettleResult.REDRIVE):
                # Visited at most once: the stage's terminal outcome (its follower) carries the copy from here. Where no stage took the copy
                # (every candidate's lease is busy), the copy stays owed and is read again later; it is not given up for that.
                if result is SettleResult.REDRIVE and not covered:
                    _ = await self._enrichment.retry_later(row, stage, result, fence_due=True, give_up=False)
                    continue
                _ = await self._graph.set_owed_due_time(
                    copy_id, rev, stage, None, fence_due=True, expected_due_ms=_due_of(row, stage)
                )

    async def _redrive(
        self, org_id: str, stage: str, vrid: str, rev: str, members: list[Mapping[str, Any]], state: StageState | None
    ) -> bool:
        """Whether a stage is now responsible for the copies: False where no representative could be picked (or the revision was never seen)."""
        if state is None and not await self._redriver.has_seen_revision(vrid, rev, org_id=org_id):
            return False
        representative = await self._picker.pick(members, rev)
        if representative is None:
            return False
        outcome = await self._redriver.redrive_for_followers(vrid, rev, stage, representative, org_id=org_id)
        # Only these leave durable work that settles the copies: a stage job (CLAIMED), a SKIPPED state whose follower settles them, or
        # a stage that does not exist (NOT_APPLICABLE). REFUSED (another run owns the state, or it is not claimable) and UNRECORDED create none.
        return outcome in (FollowerRedrive.CLAIMED, FollowerRedrive.SKIPPED, FollowerRedrive.NOT_APPLICABLE)


def _due_of(row: Mapping[str, Any], stage: str) -> int | None:
    """The due time of ``stage`` as the settle read it from the copy's row (the value a removal is fenced on)."""
    value = row.get(OWED_FIELDS[stage][1])
    return value if isinstance(value, int) else None


def _read_key(output: str, key: str) -> dict[str, Any] | None:
    import json

    try:
        data = json.loads(output)
    except ValueError:
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else None


def _with_key(output: str, key: str, value: dict[str, Any]) -> str:
    import json

    try:
        data = json.loads(output)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = value
    return json.dumps(data)
