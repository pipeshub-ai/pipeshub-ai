"""Named-entity extraction as a pipeline stage, beside classification.

Dispatched with classify when the record is searchable (both require ``embed``), on its own
topic and permits, so classification never waits on it and neither blocks the other. It
reads the stored record's blocks, extracts the named entities (in process or through the
Extraction service), writes each record's entities and mentions to the graph and the entity
points, and keeps the extraction as its output (``app.modules.named_entities.kept`` reads
it back). It writes neither the stored record nor a record status: ``extractionStatus`` is
classification's.

Its fingerprint is the text plus the extraction model, prompt version, the named-entity
configuration and whether extraction is on, so re-indexing unchanged content costs no
model call, and turning extraction off runs it once more to clear the record's entities.
"""

import hashlib
import json
from typing import Any, ClassVar, Protocol

from app.models.blocks import BlocksContainer
from app.modules.named_entities.domain.models import (
    EXTRACTOR_VERSION,
    NamedEntityExtraction,
    model_failed,
)
from app.modules.pipeline.leases import RecordBusy, RevisionSuperseded
from app.modules.pipeline.models import (
    HeadlineField,
    RecordView,
    StageFailure,
    StageFingerprint,
    StageJob,
    StageOutcome,
    StageResult,
    Workload,
)
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.stage import StageIO
from app.services.llm_gateway.gateway import current_pause_fields

# Bump when the extraction prompt, its strategies or the stored section's shape change.
ENTITIES_PROMPT_VERSION = 1


_PROVIDER_DOWN = "Named-entity model provider unavailable"


def _provider_down(extraction: NamedEntityExtraction) -> bool:
    """Every failed call was the provider not serving: wait without burning attempts. A
    failure of any other kind keeps the run on the retry path, which counts toward its limit."""
    stats = extraction.stats
    return 0 < stats.windows_unavailable == stats.windows_failed


#: The extra top-level key an entities output carries. Older builds read the stored extraction through
#: ``read_stored_extraction``, which drops unknown fields.
MENTION_SNAPSHOT_KEY = "mentionSnapshot"


def entities_output(extraction: NamedEntityExtraction, snapshot: dict[str, Any] | None) -> str:
    if snapshot is None:
        return extraction.model_dump_json()
    return json.dumps({**json.loads(extraction.model_dump_json()), MENTION_SNAPSHOT_KEY: snapshot})


def read_mention_snapshot(output: str | None) -> dict[str, Any] | None:
    """The snapshot in a kept entities output, or None (a v1 output, or no output)."""
    if not output:
        return None
    try:
        data = json.loads(output)
    except ValueError:
        return None
    snapshot = data.get(MENTION_SNAPSHOT_KEY) if isinstance(data, dict) else None
    return snapshot if isinstance(snapshot, dict) else None


class EntitiesIO(StageIO, Protocol):
    async def current_record_ids(self, job: StageJob) -> list[str]:
        """Bound records still on ``job.rev``; empty when every one moved on."""
        ...

    async def names_lost(self, job: StageJob) -> bool:
        """Whether a record on ``job.rev`` lost its named entities since (``derived_data.names_lost``)."""
        ...

    async def enabled(self) -> bool:
        """Whether named-entity extraction is turned on."""
        ...

    async def entities_config(self, job: StageJob) -> dict[str, Any]:
        """What the output depends on beyond the text: model, configuration, the flag. JSON-serializable."""
        ...

    async def load_blocks(self, job: StageJob) -> BlocksContainer | None:
        """The stored record's blocks, or None when no stored record exists."""
        ...

    async def extract(self, job: StageJob, blocks: BlocksContainer) -> NamedEntityExtraction:
        """Never raises for a model failure: it returns a FAILED extraction."""
        ...

    async def save(
        self, job: StageJob, record_ids: list[str], extraction: NamedEntityExtraction, blocks: BlocksContainer,
    ) -> str:
        """Each record's entities and the entity points; the persist outcome. ``blocks`` is
        the content ``extraction`` came from, which the persist also dates an upload by.

        Raises ``RevisionSuperseded`` when the record moved to a newer revision before its
        entities could be written, and ``RecordBusy`` when its lease stayed held."""
        ...


class EntitiesStage:
    name: ClassVar[str] = "entities"
    version: ClassVar[int] = 1
    # A sibling of classify, not its successor: neither reads the other's output.
    requires: ClassVar[frozenset[str]] = frozenset({"embed"})
    workload: ClassVar[Workload] = Workload.LLM
    headline: ClassVar[HeadlineField | None] = None
    budget_s: ClassVar[float] = 900.0

    # A redrive runs it even where `applies` is false, so an install that turned extraction off still clears the
    # entities it wrote; the other stages end SKIPPED there.
    runs_when_not_applicable: ClassVar[bool] = True

    def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
        # Images carry no text the recognizers read. Whether extraction is on is read when the
        # job runs: an install that turns it off must still clear the entities it wrote.
        return policy.named_entities and view.text_chars > 0

    async def fingerprint(self, job: StageJob, io: EntitiesIO) -> StageFingerprint:
        config = json.dumps(
            {"prompt": ENTITIES_PROMPT_VERSION, "extractor": EXTRACTOR_VERSION, **(await io.entities_config(job))}, sort_keys=True, default=str
        )
        return StageFingerprint(
            stage=self.name,
            stage_version=self.version,
            input_digest=job.text_digest,
            config_digest=hashlib.sha256(config.encode("utf-8")).hexdigest()[:32],
        )

    async def output_lost(self, job: StageJob, io: EntitiesIO, output: str | None) -> bool:
        """Whether the graph no longer holds the names this output says were written, so that the stage has to run again. A
        text with no names in it stays finished."""
        written = read_mention_snapshot(output)
        return written is not None and any(written.values()) and await io.names_lost(job)

    async def run(self, job: StageJob, io: EntitiesIO) -> StageResult:
        record_ids = await io.current_record_ids(job)
        if not record_ids:
            return StageResult(outcome=StageOutcome.STALE)
        blocks = await io.load_blocks(job)
        if blocks is None:
            return StageResult(outcome=StageOutcome.RETRY, reason="the stored record is not readable yet")
        try:
            extraction = await io.extract(job, blocks)
        except RevisionSuperseded:
            return StageResult(outcome=StageOutcome.STALE)
        if extraction.termination_reason == "too_large":
            # The record keeps its last good entities; a retry would be refused the same way.
            return StageResult(
                outcome=StageOutcome.FAILED, reason="The document is too large for named-entity extraction",
                failure=StageFailure.TOO_LARGE,
            )
        if extraction.status == "FAILED":
            # The model failed; the record keeps its last good entities meanwhile.
            if _provider_down(extraction):
                return StageResult.paused_for(extraction.pause_cause, _PROVIDER_DOWN, traced=current_pause_fields())
            return StageResult(
                outcome=StageOutcome.RETRY,
                reason=f"Named-entity extraction failed ({extraction.termination_reason})",
            )
        try:
            outcome = await io.save(job, record_ids, extraction, blocks)
        except RevisionSuperseded:
            return StageResult(outcome=StageOutcome.STALE)
        except RecordBusy as exc:
            return StageResult(outcome=StageOutcome.RETRY, reason=str(exc))
        if outcome == "disabled":
            return StageResult(
                outcome=StageOutcome.SKIPPED, reason="Named-entity extraction is turned off", record_view=job.view
            )
        if extraction.status == "SKIPPED":
            return StageResult(outcome=StageOutcome.SKIPPED, reason="nothing to extract", record_view=job.view)
        if model_failed(extraction):
            # What was found is saved, or the last good entities kept; settling now would store
            # the fingerprint, and the record would never get the names the model missed.
            if _provider_down(extraction):
                return StageResult.paused_for(
                    extraction.pause_cause, f"{_PROVIDER_DOWN}; saved what was found", traced=current_pause_fields()
                )
            return StageResult(
                outcome=StageOutcome.RETRY,
                reason=f"Named-entity model call failed ({extraction.termination_reason}); saved what was found",
            )
        return StageResult(
            outcome=StageOutcome.COMPLETED,
            items=len(record_ids),
            record_view=job.view,
            output=entities_output(extraction, getattr(io, "mention_snapshot", lambda: None)()),
        )
