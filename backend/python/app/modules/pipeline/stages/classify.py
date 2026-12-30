"""Classification as a pipeline stage: runs after the record is searchable, on its own permits.

It reads the stored record's blocks, asks the configured extractor (in process or the
Extraction service) for departments, categories, topics, languages and a summary, and
runs the indexing enrichment on it: taxonomy names resolved to canonical nodes, the
classification in the stored record, the summary point, the record's taxonomy edges and
the entity points they touch. Named entities are the ``entities`` stage's, dispatched
beside this one, so classification never waits on them.

Its fingerprint is the classification input plus the model, prompt, the org's department
list, the record's name and type (sent with the content) and the entity-resolution mode,
so re-indexing unchanged content costs no LLM call.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, Protocol

from app.config.constants.arangodb import DepartmentNames
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    EntityLookupStoreUnavailableError,
    EntityLookupUnavailableError,
)
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.pipeline.leases import RecordBusy, RevisionSuperseded
from app.modules.pipeline.models import (
    HeadlineField,
    RecordView,
    StageFingerprint,
    StageJob,
    StageOutcome,
    StageResult,
    Workload,
)
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.stage import StageIO
from app.modules.pipeline.stages.record_io import StoredRecordMissing
from app.modules.transformers.document_extraction import (
    ExtractionContentFilteredError,
    ExtractionLLMError,
    ExtractionTooLargeError,
)
from app.services.base_client import (
    TRANSIENT_STATUS_CODES,
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.extraction.client import ExtractionClientError
from app.services.llm_gateway.gateway import current_job_trace, current_pause_fields
from app.services.llm_gateway.wire import refused_by_allowance
from app.services.messaging.error_classifier import is_budget_refusal
from app.utils.concurrency import indexing_llm_job
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError

# Bump when the classification prompt or its output mapping changes. 2: cacheable instructions
# with the record's name and type, natural languages only, and entity resolution.
# 3: at most 2 departments (main first), reusable topics that are never names.
CLASSIFY_PROMPT_VERSION = 3


#: The extra top-level key a classification output carries (additive: an older release parses the
#: same JSON with ``SemanticMetadata`` and ignores it).
RESOLUTION_SNAPSHOT_KEY = "resolutionSnapshot"


def _paused_with_sends_used(classified: str) -> StageResult:
    """The pause of a save that had a request (an embedding) refused before it left: the run has used the failed sends its
    pause budget allows, so nothing more of it can be sent. The job waits for its next run like one whose model call was
    refused the same way, with the run's own counts, and keeps the classification already paid for so that run only saves
    it. Raised instead, the delivery was retried from the model call."""
    trace = current_job_trace()
    if trace is not None:
        trace.note_unavailable(None, None, None)  # the sends were used: the pause carries the run's counts
    paused = StageResult.paused_for(
        None, "Classification save deferred: this job has used the sends its pause budget allows",
        traced=current_pause_fields(),
    )
    return paused.model_copy(update={"output": classified})


def classification_output(metadata: SemanticMetadata, snapshot: dict[str, Any] | None) -> str:
    """The kept output: the ``SemanticMetadata`` dump at the top level (as before), plus the resolution snapshot.
    A save that resolved nothing (resolution off, or shadow) carries ``null`` under the key: the output says that no
    resolution applies, which a copy settles from without a resolver, unlike an output of an earlier release that has
    no key at all. Old readers must see a superset of what they read today."""
    return json.dumps({**json.loads(metadata.model_dump_json()), RESOLUTION_SNAPSHOT_KEY: snapshot})


def resolution_is_absent(output: str | None) -> bool:
    """Whether a kept output says its save resolved nothing (the key is there and null), as opposed to a v1 output with no key."""
    if not output:
        return False
    try:
        data = json.loads(output)
    except ValueError:
        return False
    return isinstance(data, dict) and RESOLUTION_SNAPSHOT_KEY in data and data[RESOLUTION_SNAPSHOT_KEY] is None


def read_resolution_snapshot(output: str | None) -> dict[str, Any] | None:
    """The snapshot in a kept classification output, or None (a v1 output, or no output)."""
    if not output:
        return None
    try:
        data = json.loads(output)
    except ValueError:
        return None
    snapshot = data.get(RESOLUTION_SNAPSHOT_KEY) if isinstance(data, dict) else None
    return snapshot if isinstance(snapshot, dict) else None


class ClassifyIO(StageIO, Protocol):
    async def current_record_ids(self, job: StageJob) -> list[str]:
        """Bound records still on ``job.rev``; empty when every one moved on."""
        ...

    async def departments(self, org_id: str) -> list[str]: ...

    async def model_identity(self, org_id: str) -> str:
        """Which model classifies for this org, without building it."""
        ...

    async def classify_config(self, job: StageJob) -> dict[str, Any]:
        """Everything else the output depends on: the record header the prompt carries and
        the entity-resolution mode. JSON-serializable."""
        ...

    async def load_blocks(self, job: StageJob) -> BlocksContainer | None:
        """The stored record's blocks, or None when no stored record exists."""
        ...

    async def classify(self, blocks: BlocksContainer, org_id: str, departments: list[str]) -> SemanticMetadata | None:
        """None when the document has nothing to classify."""
        ...

    async def stored_metadata_present(self, job: StageJob) -> bool:
        """Whether the stored record still carries a classification (a re-index rewrites it)."""
        ...

    async def labels_lost(self, job: StageJob) -> bool:
        """Whether a record on ``job.rev`` lost its labels since (``derived_data.labels_lost``)."""
        ...

    async def restore_stored_metadata(
        self, job: StageJob, metadata: SemanticMetadata, *, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> None:
        """Put a kept classification back into the stored record; raises like ``save``, and
        ``RevisionSuperseded`` when ``still_current`` fails under the record lease."""
        ...

    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        """The enrichment: resolved names in the stored record, summary vector, each record's
        taxonomy edges and entity points. ``metadata`` is resolved in place.

        Raises ``RevisionSuperseded`` when the record moved to a newer revision before the
        stored record could be written, ``RecordBusy`` when its lease stayed held, and
        ``EntityLookupUnavailableError`` when resolution could not read the graph.
        """
        ...


class ClassifyStage:
    name: ClassVar[str] = "classify"
    version: ClassVar[int] = 1
    # "embed" is produced by the legacy indexer until it becomes a stage.
    requires: ClassVar[frozenset[str]] = frozenset({"embed"})
    workload: ClassVar[Workload] = Workload.LLM
    headline: ClassVar[HeadlineField | None] = HeadlineField.EXTRACTION
    budget_s: ClassVar[float] = 900.0

    def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
        return policy.classification and (view.text_chars > 0 or view.has_images)

    async def fingerprint(self, job: StageJob, io: ClassifyIO) -> StageFingerprint:
        config = json.dumps(
            {
                "model": await io.model_identity(job.org_id),
                "prompt": CLASSIFY_PROMPT_VERSION,
                # The list the prompt offers: an org with none gets the defaults (DocumentExtraction), so seeding them leaves an org's
                # digest as it is. A digest stored before this hashed the empty list, so such a record is classified once more on its
                # next reindex.
                "departments": sorted(await io.departments(job.org_id) or [d.value for d in DepartmentNames]),
                **(await io.classify_config(job)),
            },
            sort_keys=True,
        )
        return StageFingerprint(
            stage=self.name,
            stage_version=self.version,
            input_digest=job.text_digest,
            config_digest=hashlib.sha256(config.encode("utf-8")).hexdigest()[:32],
        )

    async def output_lost(self, job: StageJob, io: ClassifyIO, output: str | None) -> bool:
        """Whether the graph no longer holds the labels ``output`` names, so that the stage has to run again. A text that gave
        none stays finished. So does one whose only labels are departments the organization does not have: they are never written."""
        kept = SemanticMetadata.model_validate_json(output) if output else None
        if kept is None:
            return False
        written = any((kept.topics, kept.categories, kept.languages)) or (
            bool(kept.departments) and not set(kept.departments).isdisjoint(await io.departments(job.org_id))
        )
        return written and await io.labels_lost(job)

    async def output_present(self, job: StageJob, io: ClassifyIO) -> bool:
        """Whether this revision's classification is still in the stored record."""
        return await io.stored_metadata_present(job)

    async def restore_output(
        self, job: StageJob, io: ClassifyIO, output: str, *, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> bool:
        """Put a kept classification, and its summary point, back without a model call; False when it cannot be, or when
        ``still_current`` (checked under the record lease) says the kept output was superseded."""
        try:
            await io.restore_stored_metadata(
                job, SemanticMetadata.model_validate_json(output), still_current=still_current
            )
        except (RevisionSuperseded, RecordBusy, StoredRecordMissing, ValueError):
            return False
        # An IndexingError (the summary point was not stored, even after its re-send) is left to reach the consumer, which retries the delivery:
        # the kept output is still in the state, so the retry restores again. Returning False instead would run the stage and call the model.
        return True

    async def run(self, job: StageJob, io: ClassifyIO) -> StageResult:
        # The consumer admits as many jobs as the model call cap may grow to; as many work as it lets through now.
        async with indexing_llm_job():
            return await self._run(job, io)

    async def _run(self, job: StageJob, io: ClassifyIO) -> StageResult:
        record_ids = await io.current_record_ids(job)
        if not record_ids:
            return StageResult(outcome=StageOutcome.STALE)
        blocks = await io.load_blocks(job)
        if blocks is None:
            return StageResult(outcome=StageOutcome.RETRY, reason="the stored record is not readable yet")
        try:
            metadata = await io.classify(blocks, job.org_id, await io.departments(job.org_id))
        except LLMNotConfiguredError as exc:
            return StageResult(outcome=StageOutcome.SKIPPED, reason=f"Extraction skipped: {exc}", record_view=job.view)
        except AISettingsUnavailableError as exc:
            # In process: the settings store is down, so no model was picked and nothing was sent. The job waits as it
            # does when the Extraction service answers the same outage (a 424 that sent nothing); ``waited_for`` keeps
            # the pause wall's reason from blaming the model provider.
            return StageResult(
                outcome=StageOutcome.PAUSED, reason=f"Classification deferred: {exc}", sent=False,
                waited_for="AI settings store",
            )
        except LLMUnavailableError as exc:
            # The model provider is down, not the document: wait without burning attempts.
            return StageResult.paused_for(exc, f"Model provider unavailable: {exc}", traced=current_pause_fields())
        except (ServiceUnavailableError, ServiceBackpressureError) as exc:
            # The Extraction service is down, its breaker is open, or it asked callers to slow down. Its 429 comes
            # before any model work (the slot wait), and an open circuit or a refused connection sent nothing; a request
            # it may have received and never answered may have reached the model, so it counts as one failed send,
            # never charged (whether the provider failed is not known here).
            # The client has charged the job for a request the service may have received (``_charge_lost_reply``).
            reason = f"Extraction service unavailable: {exc}"
            if getattr(exc, "delivered", False):
                traced = current_pause_fields()
                if traced:
                    return StageResult.paused_for(None, reason, traced=traced)
                return StageResult(outcome=StageOutcome.PAUSED, reason=reason, sent=True, requests=1)
            return StageResult(outcome=StageOutcome.PAUSED, reason=reason, sent=False)
        except (ExtractionContentFilteredError, ExtractionTooLargeError) as exc:
            return StageResult(outcome=StageOutcome.FAILED, reason=str(exc))
        except (ExtractionLLMError, ExtractionClientError) as exc:
            if is_budget_refusal(exc):
                # The gateway refused the model call for budget: no retry count helps. The job waits for the budget.
                return StageResult.paused_for_budget()
            return StageResult(outcome=StageOutcome.RETRY, reason=f"Classification failed: {exc}")
        except ServiceCallError as exc:
            if exc.status_code is None or exc.status_code in TRANSIENT_STATUS_CODES:
                return StageResult(outcome=StageOutcome.RETRY, reason=f"Extraction service failed: {exc}")
            return StageResult(outcome=StageOutcome.FAILED, reason=f"Extraction service rejected the document: {exc}")
        if metadata is None:
            return StageResult(outcome=StageOutcome.SKIPPED, reason="nothing to classify", record_view=job.view)
        return await self._save(job, io, record_ids, metadata)

    async def resume_paused(self, job: StageJob, io: ClassifyIO, output: str) -> StageResult | None:
        """Save the classification a store outage paused (``ResumesPaused``), without calling the model again; None
        when the kept output does not parse, so the stage runs from the start."""
        try:
            metadata = SemanticMetadata.model_validate_json(output)
        except ValueError:
            return None
        record_ids = await io.current_record_ids(job)
        if not record_ids:
            return StageResult(outcome=StageOutcome.STALE)
        return await self._save(job, io, record_ids, metadata)

    async def _save(
        self, job: StageJob, io: ClassifyIO, record_ids: list[str], metadata: SemanticMetadata
    ) -> StageResult:
        # ``save`` resolves names in place, so what a paused save keeps is the classification as the model gave it.
        classified = metadata.model_dump_json()
        try:
            await io.save(job, record_ids, metadata)
        except RevisionSuperseded:
            return StageResult(outcome=StageOutcome.STALE)
        except RecordBusy as exc:
            return StageResult(outcome=StageOutcome.RETRY, reason=str(exc))
        except EntityLookupStoreUnavailableError as exc:
            if refused_by_allowance(exc):
                # The names' embedding failed at the model provider and the lookup's second try was refused: no store is down.
                return _paused_with_sends_used(classified)
            # The vector or graph store is down or timing out, not the document: wait with the stage's growing delay
            # and spend no attempt. Retried at once, every job ran the same slow searches against the failing store again.
            # The model call answered, so this outcome is not a send (failed requests before it are the worker's to commit
            # from the run's trace), and its classification is kept with the pause (``output``): the next wake only saves
            # it (``resume_paused``) instead of paying for the model call again.
            return StageResult(
                outcome=StageOutcome.PAUSED, reason=f"Entity resolution deferred: {exc}", sent=False,
                waited_for="vector or graph database", output=classified,
            )
        except EntityLookupUnavailableError as exc:
            if is_budget_refusal(exc):
                # The lookup embeds the names first, and the gateway refused that call for budget (``run_lookup`` raises
                # this error from the refusal). A retry is refused the same way and spends an attempt: wait for the budget
                # as below, keeping the classification already paid for.
                return StageResult.paused_for_budget(output=classified)
            # Nothing is written yet; resolution runs again on the retry.
            return StageResult(outcome=StageOutcome.RETRY, reason=f"Entity resolution could not run: {exc}")
        except StoredRecordMissing:
            return StageResult(outcome=StageOutcome.RETRY, reason="the stored record is not readable yet")
        except Exception as exc:
            if refused_by_allowance(exc):
                return _paused_with_sends_used(classified)
            if not is_budget_refusal(exc):
                raise
            # Entity resolution called the model during the save and the gateway refused: wait for the budget, keeping the
            # classification already paid for so the next wake only saves it.
            return StageResult.paused_for_budget(output=classified)
        return StageResult(
            outcome=StageOutcome.COMPLETED,
            items=len(record_ids),
            record_view=job.view,
            output=classification_output(metadata, getattr(io, "resolution_snapshot", lambda: None)()),
        )

