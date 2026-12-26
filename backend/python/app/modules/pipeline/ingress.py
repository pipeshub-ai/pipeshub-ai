"""Hands a record to the stage runtime once the legacy indexer has made it searchable.

Until parse and embed become stages, the indexer's "vectors written" moment is the
external ``embed`` prerequisite: this records it for the record's content revision and
lets the coordinator dispatch what follows (classification).
"""

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.core.org_context import org_of
from app.exceptions.indexing_exceptions import RecordDeletedError
from app.models.entities import Record
from app.modules.indexing.record_diagnostics import write_with_revision_rule
from app.modules.pipeline.ai_mode import (
    IMAGE_DESCRIPTION,
    KNOWLEDGE,
    TABLE_LLM,
    indexing_mode,
    skipped_steps,
)
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.fingerprint import content_facts
from app.modules.pipeline.models import Priority, RecordView
from app.modules.pipeline.policy import ai_mode_reason
from app.modules.transformers.transformer import EXTRACTION_DEFERRED_FIELD
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.resource_governor.tiers import classify as classify_tier

EMBED = "embed"
# ClassifyStage.name; the stage module imports the extraction stack, so not imported here.
CLASSIFY = "classify"


class StageIngress:
    def __init__(self, coordinator: Coordinator, graph: IGraphDBProvider, logger: logging.Logger) -> None:
        super().__init__()
        self._coordinator = coordinator
        self._graph = graph
        self._logger = logger
        # Records whose event asked for a forced reindex, while that event is processed.
        self._forced: set[str] = set()
        # Records whose event asked that its indexing outcome be reported (``recordEvents``), while it is processed.
        self._record_events: set[str] = set()

    def mark_forced(self, record_id: str) -> None:
        """The record's current event is a forced reindex; its stages ignore fingerprints."""
        self._forced.add(record_id)

    def clear_forced(self, record_id: str) -> None:
        self._forced.discard(record_id)

    def mark_record_events(self, record_id: str) -> None:
        """The record's current event asked that its outcome be reported; its stage jobs carry ``record_events``."""
        self._record_events.add(record_id)

    def clear_record_events(self, record_id: str) -> None:
        self._record_events.discard(record_id)

    async def redrive(
        self,
        virtual_record_id: str | None,
        rev: str | None,
        stages: Sequence[str],
        *,
        force: bool = True,
    ) -> list[str] | None:
        """Re-run ``stages`` for a record's current revision because someone asked to.

        ``force=False`` (a record's first use) lets a stage whose output is
        already current finish without work. None when the runtime holds no
        state for that revision (content indexed before the runtime existed); a
        full reindex covers that case."""
        if not virtual_record_id or not rev:
            return None
        return await self._coordinator.redrive_revision(
            virtual_record_id, rev, stages, priority=Priority.INTERACTIVE, force=force
        )

    async def redrive_unchanged(
        self, virtual_record_id: str, rev: str, record: Mapping[str, Any] | None = None, *, record_events: bool = False
    ) -> list[str] | None:
        """Re-dispatch the stages after embed that did not finish, for a revision whose content did not change.

        Only a failed, paused or never-started stage is claimed: a finished one is left alone, so the record's statuses
        and `reason` stay as they are and its queued copies are not held. Unforced and at bulk priority,
        so the claim keeps the stage's pause budget (only a forced claim resets it). A refused publish leaves the
        claim QUEUED for the sweep, which republishes it once per pass. None when the
        runtime holds no state for the revision, which the caller treats as "run the record in full".
        A stage with no state whose prerequisites are done is a hand-off the process stopped in the middle
        of: it is recorded SKIPPED when it does not apply and dispatched otherwise. Classification is the
        exception unless the record is still QUEUED for it: a deferred one stays deferred to first use."""
        queued = record is not None and record.get("extractionStatus") == ProgressStatus.QUEUED.value
        defer = frozenset() if queued else frozenset({CLASSIFY})
        return await self._coordinator.redrive_revision(
            virtual_record_id, rev, self._coordinator.stage_names(), priority=Priority.BULK, force=False,
            only_unfinished=True,
            recover_missing=True,
            defer=defer,
            keep_claim_on_publish_failure=True,
            record_events=record_events,
        )

    async def handoff_lost(self, record: Mapping[str, Any]) -> bool:
        """An indexed record still QUEUED for classification whose revision the runtime
        never recorded: the indexer stopped between the indexed write and the hand-off,
        and only re-running the record path dispatches its stages. So does one whose id has
        a stage held by another organization: that run gives it an id of its own."""
        if record.get("indexingStatus") != ProgressStatus.COMPLETED.value:
            return False
        extraction = record.get("extractionStatus")
        # NOT_STARTED is final unless the indexed write deferred classification.
        deferred = extraction == ProgressStatus.NOT_STARTED.value and record.get(EXTRACTION_DEFERRED_FIELD) is True
        if extraction != ProgressStatus.QUEUED.value and not deferred:
            return False
        vrid, rev = record.get("virtualRecordId"), record.get("contentRev")
        if not vrid or not rev:
            return True
        if await self.held_by_another(str(vrid), str(rev), org_of(record)):
            return True
        return not await self._coordinator.has_seen_revision(str(vrid), str(rev))

    async def held_by_another(self, virtual_record_id: str | None, rev: str | None, org_id: str | None) -> bool:
        """Whether a stage of this revision is held by an organization that is not ``org_id`` (``Coordinator``)."""
        if not virtual_record_id or not rev or not org_id:
            return False
        return await self._coordinator.held_by_another(virtual_record_id, rev, org_id) is True

    async def on_indexed(
        self, record: Record, *, trigger: str | None, defer_classify: bool = False
    ) -> list[str]:
        """Record ``embed`` for the record's revision and dispatch its successors;
        with ``defer_classify``, all but classification, which the record's first
        use asks for (``first_use``)."""
        container = record.block_containers
        facts = content_facts(container)
        document = await self._graph.get_document(
            record.id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if document is None or not is_live_record(document):
            raise RecordDeletedError(record.id)
        rev = document.get("contentRev")
        if not isinstance(rev, str) or not rev:
            # Paths that never saw the source bytes (re-index from a stored blob) still
            # need a revision: the blocks are that content's identity.
            rev = facts.blocks_digest[:16]
            # The record held no revision, so a count it carries belongs to content of unknown identity: it goes with the new revision.
            await write_with_revision_rule(self._graph, record.id, CollectionNames.RECORDS.value, {"contentRev": rev})
        extension = getattr(record, "extension", None)
        view = RecordView(
            org_id=record.org_id,
            virtual_record_id=record.virtual_record_id or "",
            rev=rev,
            record_ids=(record.id,),
            connector_id=record.connector_id or "",
            tier=classify_tier(extension if isinstance(extension, str) else None, record.mime_type),
            mime_type=record.mime_type,
            text_digest=facts.text_digest,
            blocks_digest=facts.blocks_digest,
            text_chars=facts.text_chars,
            has_tables=facts.has_tables,
            has_images=facts.has_images,
        )
        # A person waiting on an upload outranks a connector backfill.
        priority = Priority.INTERACTIVE if record.connector_name == Connectors.KNOWLEDGE_BASE else Priority.BULK
        skipped = await self._skipped_by_ai_mode(view)
        return await self._coordinator.on_external_done(
            EMBED,
            view,
            priority=priority,
            trigger=trigger or "index",
            force=record.id in self._forced,
            # The record is already searchable; a broker hiccup must not fail it.
            keep_claim_on_publish_failure=True,
            defer=frozenset({CLASSIFY}) if defer_classify else frozenset(),
            record_events=record.id in self._record_events,
            **({"reason": ai_mode_reason(skipped)} if skipped else {}),
        )

    async def _skipped_by_ai_mode(self, view: RecordView) -> tuple[str, ...]:
        """The steps of this content that the org's AI mode turned off while it was parsed and embedded, kept on the
        embed state so they can be found and run later. Best effort: the record is already searchable, so a mode
        that cannot be read here names nothing (the steps themselves refused where they would have run)."""
        try:
            mode = await indexing_mode(view.org_id)
        except Exception as exc:
            self._logger.debug("ai_mode.skipped_steps_unknown error_type=%s", type(exc).__name__)
            return ()
        candidates = [
            *([IMAGE_DESCRIPTION] if view.has_images else []),
            *([TABLE_LLM] if view.has_tables else []),
            # Taxonomy names are merged inside classification: only a mode that classifies can skip the merge.
            *([KNOWLEDGE] if mode.allows(CLASSIFY) else []),
        ]
        return skipped_steps(mode, candidates)
