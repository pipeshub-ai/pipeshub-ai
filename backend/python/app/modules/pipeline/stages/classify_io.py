"""``ClassifyIO`` over the indexing service's graph, blob storage and ``SinkOrchestrator``.

The writes are the indexing enrichment (``SinkOrchestrator.prepare_enrichment`` and
``write_enrichment``): taxonomy names resolved to canonical nodes, the classification in
the stored record, the summary point, each record's taxonomy edges and the entity points
they touch. Named entities are the entities stage's; ``extractionStatus`` is the stage
worker's headline.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.location import shown_location, walk_ancestors
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.core.org_context import org_of
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.artifacts.sidecars import ArtifactSidecars, classification_envelope
from app.modules.pipeline.leases import RecordLeases, RevisionSuperseded
from app.modules.pipeline.models import StageJob
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.stage import Deadline
from app.modules.pipeline.stages.record_io import (
    NAMED_ENTITIES_SECTION,
    ConnectorDeleting,
    RecordFromDocument,
    RecordStageIO,
    with_classification,
)
from app.modules.transformers.stored_write import SidecarWrite
from app.services.graph_db.copy_fence import CopyFence
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.indexing_timing import stage
from app.utils.llm import indexing_model_identity, load_ai_models

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator

# (blocks, org id, departments, record name, record type, record context) -> the classification.
Classifier = Callable[[BlocksContainer, str, list[str], str, str, str], Awaitable[SemanticMetadata | None]]

__all__ = ["Classifier", "GraphClassifyIO", "RecordFromDocument"]

_MAX_FOLDER_CHARS = 400


def _one_line(name: str) -> str:
    """A folder name on one line: names come from the source, and a line break in one would start a line of its own."""
    return " ".join(name.split())


class GraphClassifyIO(RecordStageIO):
    def __init__(
        self,
        job: StageJob,
        deadline: Deadline,
        *,
        policy: PipelinePolicy,
        graph: IGraphDBProvider,
        blob_storage: "BlobStorage",
        sink: "SinkOrchestrator",
        classifier: Classifier,
        config_service: ConfigurationService,
        record_from_document: RecordFromDocument,
        record_leases: RecordLeases,
        connector_deleting: ConnectorDeleting | None = None,
        sidecars: ArtifactSidecars | None = None,
    ) -> None:
        super().__init__(
            job,
            deadline,
            policy=policy,
            graph=graph,
            blob_storage=blob_storage,
            record_from_document=record_from_document,
            record_leases=record_leases,
            connector_deleting=connector_deleting,
        )
        self._sink = sink
        self._classifier = classifier
        self._config_service = config_service
        self._sidecars = sidecars
        self._departments: list[str] | None = None
        self._record_context_lines: str | None = None
        self._resolution_snapshot: dict[str, Any] | None = None

    def resolution_snapshot(self) -> dict[str, Any] | None:
        """What this run's save resolved, for the kept output: a settle of another record on the same
        content writes its edges by these keys, with no resolver call."""
        return self._resolution_snapshot

    async def departments(self, org_id: str) -> list[str]:
        if self._departments is None:
            self._departments = list(await self._graph.get_departments(org_id) or [])
        return self._departments

    async def model_identity(self, org_id: str) -> str:
        return indexing_model_identity(await load_ai_models(self._config_service))

    async def _record_header(self, job: StageJob) -> tuple[str, str]:
        """The owner's name and type, which the prompt sends with the content."""
        document = await self._document(job.record_ids[0]) or {}
        return str(document.get("recordName") or ""), str(document.get("recordType") or "")

    async def _record_context(self, job: StageJob) -> str:
        """What the source says about the file beyond its name: the folder it is kept in and its dates, one
        ``Label: value`` line each. They help tell a signed final from a draft of the same document."""
        if self._record_context_lines is None:
            owner = job.record_ids[0]
            document = await self._document(owner) or {}
            lines = []
            # A failed read fails the job, which is retried: the lines are part of the stage's fingerprint, so a
            # trail left out once would read as a changed record the next time.
            adjacency = await self._graph.get_record_parent_adjacency([owner], job.org_id, raise_on_error=True)
            folders = shown_location(walk_ancestors(owner, adjacency)) or []
            if folders:
                lines.append("Folder: " + " / ".join(_one_line(name) for name in folders)[:_MAX_FOLDER_CHARS])
            for label, key in (("Created", "sourceCreatedAtTimestamp"), ("Last modified", "sourceLastModifiedTimestamp")):
                stamp = document.get(key)
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
                    try:
                        day = datetime.fromtimestamp(stamp / 1000, tz=UTC).date().isoformat()
                    except (ValueError, OverflowError, OSError):
                        continue  # a pushed timestamp can lie past the years a date holds: the line is left out
                    lines.append(f"{label}: {day}")
            self._record_context_lines = "".join(f"{line}\n" for line in lines)
        return self._record_context_lines

    async def classify_config(self, job: StageJob) -> dict[str, Any]:
        name, record_type = await self._record_header(job)
        return {
            "record": [name, record_type, await self._record_context(job)],
            "resolution": self._sink.entity_resolution_mode(),
        }

    async def classify(self, blocks: BlocksContainer, org_id: str, departments: list[str]) -> SemanticMetadata | None:
        name, record_type = await self._record_header(self._job)
        if not file_types.classifies(name):
            # The classifier refuses it too; returning here also saves the call to the extraction service.
            return None  # the stage records "nothing to classify"
        with stage("extract"):
            return await self._classifier(
                blocks, org_id, departments, name, record_type, await self._record_context(self._job)
            )

    async def stored_metadata_present(self, job: StageJob) -> bool:
        stored = await self._stored_record(job)
        metadata = stored.get("semantic_metadata") if stored else None
        return isinstance(metadata, dict) and any(
            value for key, value in metadata.items() if key != NAMED_ENTITIES_SECTION
        )

    async def restore_stored_metadata(
        self, job: StageJob, metadata: SemanticMetadata, *, still_current: Callable[[], Awaitable[bool]] | None = None
    ) -> None:
        classification = metadata.model_dump(mode="json")
        owner = job.record_ids[0]
        await self._write_section(
            job,
            owner,
            lambda current: with_classification(current, classification),
            still_current=still_current,
            # Before the classification goes back: once the stored record has it, the job counts
            # as done, so a summary point that failed after that would stay missing.
            before=lambda: self._restore_summary_point(owner, metadata),
            sidecar=self._sidecar(job),
        )

    async def _restore_summary_point(self, record_id: str, metadata: SemanticMetadata) -> None:
        # The re-index of unchanged content that left the stored record without its
        # classification also deleted the record's vectors, its summary point among them.
        # Put that back from the kept classification too; the graph taxonomy survives a re-index.
        ctx = await self._context(record_id, None)
        if ctx is None:
            raise RevisionSuperseded(record_id)
        ctx.record.semantic_metadata = metadata
        await self._sink.write_summary_point(ctx)

    def _sidecar(self, job: StageJob) -> SidecarWrite | None:
        """How the classification is filed beside the revision's set when the write is copy-on-write.

        The sidecar is written before the mapping switches to the stored record that has the same
        classification, at a path named by that write: it never says something the stored record does
        not, and it is invisible to a reader until the switch names it.
        """
        sidecars = self._sidecars
        if sidecars is None:
            return None

        async def write(path: str, stored_run: str | None, semantic_metadata: dict[str, Any]) -> bool:
            # What the stored record now holds, without the entities stage's section.
            payload = {k: v for k, v in semantic_metadata.items() if k != NAMED_ENTITIES_SECTION}
            return await sidecars.write_at(
                job.org_id, job.virtual_record_id, job.rev, path,
                classification_envelope(stored_run, path, payload), stored_run=stored_run,
            )

        return SidecarWrite(job.stage_version, write)

    async def save(self, job: StageJob, record_ids: list[str], metadata: SemanticMetadata) -> None:
        # Content-level outputs are shared by every record on the revision; edges are per record.
        owner = record_ids[0]
        ctx = await self._context(owner, None)
        if ctx is None:
            raise RevisionSuperseded(owner)
        ctx.record.semantic_metadata = metadata
        # Resolution reads the graph (and may ask the model) before anything is written.
        await self._sink.prepare_enrichment(ctx)
        resolution = getattr(ctx, "entity_resolution", None)
        self._resolution_snapshot = resolution.snapshot() if resolution is not None else None
        classification = metadata.model_dump(mode="json")
        # Every output is written under the record's lease with the record still on this
        # revision, so a stale job cannot put its summary or taxonomy on newer content.
        await self._write_section(
            job,
            owner,
            lambda current: with_classification(current, classification),
            sidecar=self._sidecar(job),
            then=lambda: self._sink.write_enrichment(ctx),
        )
        for record_id in record_ids[1:]:
            _ = await self.extend_to(job, record_id, metadata, ctx.entity_resolution)

    async def extend_to(
        self, job: StageJob, record_id: str, metadata: SemanticMetadata, resolution: Any,  # noqa: ANN401
    ) -> bool:
        """Write the revision's classification onto another record bound to it: its taxonomy edges, by the
        canonical keys of ``resolution``, under that record's lease and only while it is still on ``job.rev``.
        No resolver and no model call. False when the record is gone or moved on (nothing written)."""
        other = await self._context(record_id, None)
        if other is None:
            return False
        other.record.semantic_metadata = metadata
        other.entity_resolution = resolution
        return await self._for_bound_record(
            job, record_id, lambda bound=other: self._sink.write_enrichment(bound, index_summary=False)
        )

    async def write_for_copy(
        self, job: StageJob, record_id: str, output: str, snapshot: dict[str, Any] | None,
    ) -> bool:
        """The settle's write: ``output`` is the kept classification (v1 or v2), ``snapshot`` its resolution. Never builds a resolution. No
        snapshot means the save resolved nothing (the output says so, see ``resolution_is_absent``): the copy is written as that save wrote
        its own records, from the raw names."""
        from app.modules.entity_resolution.models import EntityResolution

        document = await self._document(record_id)
        if document is None:
            return False
        metadata = SemanticMetadata.model_validate_json(output)
        resolution = EntityResolution.from_snapshot(org_of(document) or job.org_id, snapshot) if snapshot is not None else None
        if resolution is not None:
            await self._restore_missing_nodes(resolution)
        return await self.extend_to(job, record_id, metadata, resolution)

    async def _restore_missing_nodes(self, resolution: Any) -> None:  # noqa: ANN401
        """A snapshot names canonical nodes by key; one that has been removed since it was kept (a taxonomy node is deleted when no record
        refers to it any more) is written again under the same key, as the resolver wrote it the first time. The copy's links to it are
        written in the same pass, so the node is referred to again. Without this the link is skipped (an edge needs both ends) while the settle
        reports success. A read that fails raises, and the copy stays owed."""
        for entity in resolution.entries.values():
            if await self._graph.get_document(entity.key, entity.kind.collection, raise_on_error=True) is None:
                entity.is_new = True

    async def copy_from_twin(self, job: StageJob, twin_id: str, copy_id: str) -> bool:
        """A revision kept before snapshots existed: the live twin's taxonomy edges onto the copy (0 resolver calls). Both records are
        fenced on the job's revision: a twin or copy that moved on since the settle read them copies nothing and the copy stays owed."""
        async def write() -> None:
            if not await self._graph.copy_document_relationships(
                twin_id, copy_id, fence=CopyFence(target_rev=job.rev, source_rev=job.rev)
            ):
                raise RuntimeError("the twin's relationships could not be copied")

        return await self._for_bound_record(job, copy_id, write)

    async def resolve_for_copy(self, job: StageJob, copy_id: str, output: str) -> dict[str, Any] | None:
        """Resolve once for a revision with no snapshot and no live twin; the snapshot is kept with the state."""
        context = await self._context(copy_id, None)
        if context is None:
            return None
        context.record.semantic_metadata = SemanticMetadata.model_validate_json(output)
        await self._sink.prepare_enrichment(context)
        resolution = getattr(context, "entity_resolution", None)
        return resolution.snapshot() if resolution is not None else None
