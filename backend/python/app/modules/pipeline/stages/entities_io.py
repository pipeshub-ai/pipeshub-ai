"""``EntitiesIO`` over the indexing service's graph, blob storage and ``SinkOrchestrator``.

Extraction and the graph/vector writes are the indexing named-entity path
(``SinkOrchestrator.extract_named_entities`` and ``persist_named_entities``, which also
queue persist retries and re-extractions), each record's under its lease. The extraction is
kept in the stage state's output (``app.modules.named_entities.kept``), not in the stored
record, which classification alone writes.
"""

import logging
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.models.blocks import BlocksContainer
from app.modules.artifacts.sidecars import ENTITIES, ArtifactSidecars
from app.modules.indexing.derived_data import names_lost, text_of
from app.modules.named_entities.domain.config import load_named_entity_config
from app.modules.named_entities.domain.models import NamedEntityExtraction
from app.modules.pipeline.leases import RecordLeases, RevisionSuperseded
from app.modules.pipeline.models import StageJob
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.stage import Deadline
from app.modules.pipeline.stages.record_io import (
    ConnectorDeleting,
    RecordFromDocument,
    RecordStageIO,
)
from app.services.featureflag.platform_settings import (
    is_named_entity_extraction_enabled,
)
from app.services.graph_db.copy_fence import CopyFence
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.indexing_timing import stage
from app.utils.llm import indexing_model_identity, load_ai_models

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator
    from app.services.extraction.client import ExtractionClient

__all__ = ["GraphEntitiesIO"]


class GraphEntitiesIO(RecordStageIO):
    def __init__(
        self,
        job: StageJob,
        deadline: Deadline,
        *,
        policy: PipelinePolicy,
        graph: IGraphDBProvider,
        blob_storage: "BlobStorage",
        sink: "SinkOrchestrator",
        config_service: ConfigurationService,
        record_from_document: RecordFromDocument,
        record_leases: RecordLeases,
        connector_deleting: ConnectorDeleting | None = None,
        extraction_client: "ExtractionClient | None" = None,
        logger: logging.Logger | None = None,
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
        self._config_service = config_service
        self._extraction_client = extraction_client
        self._sidecars = sidecars
        self._logger = logger or logging.getLogger(__name__)
        self._enabled: bool | None = None
        self._mention_snapshot: dict[str, Any] | None = None

    async def _stored_run(self, job: StageJob) -> str | None:
        """The stored write holding the job's revision now: the sidecar goes into its set. None when the
        stored record holds another revision (nothing of this one would read it)."""
        mapping = await self._graph.get_document(
            job.virtual_record_id, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value,
        ) or {}
        return mapping.get("storedRun") if mapping.get("storedRev") == job.rev else None

    async def names_lost(self, job: StageJob) -> bool:
        return await names_lost(self._graph, await self._current(job))

    async def enabled(self) -> bool:
        if self._enabled is None:
            self._enabled = await is_named_entity_extraction_enabled(self._config_service)
        return self._enabled

    async def entities_config(self, job: StageJob) -> dict[str, Any]:
        config = await load_named_entity_config(self._config_service)
        document = await self._document(job.record_ids[0]) or {}
        return {
            "enabled": await self.enabled(),
            "model": indexing_model_identity(await load_ai_models(self._config_service)),
            "kinds": sorted(kind.value for kind in config.enabled()),
            "tz": config.tz,
            "budgets": config.budgets.model_dump(mode="json"),
            # Dates are normalized against the record's own times; its name and type go to the model.
            "record": [
                document.get("recordName"),
                document.get("recordType"),
                document.get("sourceLastModifiedTimestamp") or document.get("sourceCreatedAtTimestamp"),
            ],
            "service": self._extraction_client is not None,
        }

    async def extract(self, job: StageJob, blocks: BlocksContainer) -> NamedEntityExtraction:
        """Never raises for a model failure: that is a FAILED extraction."""
        ctx = await self._context(job.record_ids[0], blocks)
        if ctx is None:
            raise RevisionSuperseded(job.record_ids[0])
        with stage("entities.extract"):
            return await self._sink.extract_named_entities(ctx, client=self._extraction_client)

    async def save(
        self, job: StageJob, record_ids: list[str], extraction: NamedEntityExtraction, blocks: BlocksContainer,
    ) -> str:
        """Each record's entities in the graph and the entity points, under its lease. Returns
        the owner's persist outcome (``written``, ``kept``, ``disabled``, ...)."""
        owner = record_ids[0]
        outcomes: dict[str, str] = {}

        async def persist(record_id: str) -> None:
            ctx = await self._context(record_id, blocks)
            if ctx is None:
                return
            with stage("entities.persist"):
                snapshot: dict[str, Any] = {}
                outcomes[record_id] = await self._sink.persist_named_entities(ctx, extraction, snapshot_out=snapshot)
                if record_id == owner and outcomes[record_id] == "written":
                    self._mention_snapshot = snapshot

        # Each record's entities are written under its lease, on this revision; the owner's
        # moving on is the job's (RevisionSuperseded), a bound record's is skipped.
        async with self._holding(job, owner):
            await persist(owner)
            # Only an extraction the graph now holds: a kept, failed or turned-off run leaves
            # the revision's entities as they were, so it has no new output to file.
            if outcomes.get(owner) == "written" and self._sidecars is not None:
                _ = await self._sidecars.write(
                    job.org_id, job.virtual_record_id, job.rev, ENTITIES, job.stage_version,
                    extraction.model_dump(mode="json"), stored_run=await self._stored_run(job),
                )
        for record_id in record_ids[1:]:
            _ = await self._for_bound_record(job, record_id, lambda rid=record_id: persist(rid))
        return outcomes.get(owner, "kept")

    def mention_snapshot(self) -> dict[str, Any] | None:
        """The mentions the last ``save`` wrote for the owner (``mention_snapshot``), for the kept output."""
        return self._mention_snapshot

    async def write_for_copy(self, job: StageJob, record_id: str, snapshot: dict[str, Any]) -> bool:
        """The settle's write: the owner's mentions onto a copy by key (no resolver, no model), then the copy's
        entity points, under the copy's lease and only while it is still on ``job.rev``. False when it moved on."""
        from app.modules.named_entities.graph_writer import NamedEntityGraphWriter

        document = await self._document(record_id)
        if document is None or org_of(document) != job.org_id:
            return False
        writer = NamedEntityGraphWriter(self._graph, self._sink.graphdb.graph_data_store, self._logger)

        async def write() -> None:
            await writer.write_snapshot(
                job.org_id, record_id, snapshot,
                text=text_of(document.get("connectorName"), document.get("externalRevisionId")),
            )
            await self._sync_points(document)

        return await self._for_bound_record(job, record_id, write)

    async def _sync_points(self, document: dict[str, Any]) -> None:
        """The copy's entity points. A point that was not written raises, so the copy keeps its owed marker (as the reconcile keeps its pending flag)."""
        if not await self._sink.sync_entities_for_duplicate(document):
            raise RuntimeError("entity points of the copy were not all written")

    async def copy_from_twin(self, job: StageJob, twin_id: str, copy_id: str) -> bool:
        """A revision kept before snapshots existed: the live twin's mentions onto the copy (0 resolver calls)."""
        document = await self._document(copy_id)
        if document is None or org_of(document) != job.org_id:
            return False

        async def write() -> None:
            await self._graph.copy_named_entity_mentions(twin_id, copy_id, fence=CopyFence(target_rev=job.rev, source_rev=job.rev))
            await self._sync_points(document)

        return await self._for_bound_record(job, copy_id, write)

    async def persist_for_copy(self, job: StageJob, copy_id: str, output: str) -> bool:
        """No snapshot and no live twin: write the kept extraction for the copy (the resolver runs for it)."""
        import json

        from app.modules.named_entities.domain.models import read_stored_extraction

        extraction = read_stored_extraction(json.loads(output))
        if extraction is None:
            return False
        blocks = await self.load_blocks(job)
        context = await self._context(copy_id, blocks)
        if context is None:
            return False

        async def write() -> None:
            outcome = await self._sink.persist_named_entities(context, extraction)
            if outcome in ("failed", "superseded"):
                raise RuntimeError(f"entities of the copy were not written ({outcome})")

        return await self._for_bound_record(job, copy_id, write)
