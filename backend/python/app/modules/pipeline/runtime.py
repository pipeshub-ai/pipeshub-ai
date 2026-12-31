"""Assembles the stage runtime the indexing service hosts: registry, state, coordinator,
ingress, worker and the publisher the consumers bind at startup."""

import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import ProgressStatus
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.modules.artifacts.sidecars import ArtifactSidecars
from app.modules.artifacts.store import NodeArtifactStore
from app.modules.pipeline.connector_gate import ConnectorDeletingCheck
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.duplicates import QueuedCopies
from app.modules.pipeline.followers import (
    FOLLOWER_TOPIC,
    FollowerEnrichment,
    FollowerJobHandler,
    FollowerPublisher,
    FollowerSweep,
    RepresentativePicker,
    may_run_for_followers,
)
from app.modules.pipeline.followers_io import GraphFollowerIO
from app.modules.pipeline.ingress import EMBED, StageIngress
from app.modules.pipeline.leases import RecordLeases
from app.modules.pipeline.models import HeadlineField, StageJob
from app.modules.pipeline.pause_judge import PauseJudge, spend_limits_source
from app.modules.pipeline.pause_store import PauseStore
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.publisher import DeferredPublisher
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stage import Deadline, StageIO
from app.modules.pipeline.stage_spec import StageResources, StageSpec, enabled_check
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.pipeline.stages.classify_io import Classifier, GraphClassifyIO
from app.modules.pipeline.stages.entities import EntitiesStage
from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
from app.modules.pipeline.stages.record_io import RecordFromDocument
from app.modules.pipeline.state import GraphHeadlineStatusWriter, GraphStageStateStore
from app.modules.pipeline.worker import StageJobHandler
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.llm_gateway.llm_window import LLMWindow, StageSlots
from app.utils.concurrency import MAX_CONCURRENT_INDEXING_LLM_CALLS

if TYPE_CHECKING:
    from app.modules.pipeline.ai_mode import IndexingModeGate
    from app.modules.transformers.document_extraction import DocumentExtraction
    from app.modules.transformers.sink_orchestrator import SinkOrchestrator
    from app.services.extraction.client import ExtractionClient


class StageHealth(TypedDict):
    topic: str
    limit: int
    outcomes: dict[str, int]


class PipelineHealth(TypedDict):
    publisher_bound: bool
    stages: dict[str, StageHealth]


@dataclass(frozen=True)
class PipelineRuntime:
    registry: StageRegistry
    coordinator: Coordinator
    ingress: StageIngress
    handler: StageJobHandler
    publisher: DeferredPublisher
    # Taken while a stage writes the stored record; bound to the lease manager with the consumers.
    record_leases: RecordLeases
    # Releases a record's QUEUED md5 copies once classification ends; bound to the
    # vector-membership sync when the event processor exists (``queued_copies.bind``).
    queued_copies: QueuedCopies
    # Concurrent jobs per stage consumer. Classification is bounded by the LLM, so it
    # shares the existing indexing LLM cap rather than a knob of its own.
    stage_limits: Mapping[str, int]
    # The ``pipeline-followers`` consumer's handler (not a registered stage), its publisher and the copy sweep of the recovery pass.
    followers: FollowerJobHandler
    follower_publisher: FollowerPublisher
    follower_sweep: FollowerSweep
    follower_enrichment: FollowerEnrichment
    # The stages ``edition_services.extra_pipeline_stages()`` added; each keeps its declared ``concurrency_limit``.
    added_stages: frozenset[str] = frozenset()

    @property
    def follower_topic(self) -> str:
        return FOLLOWER_TOPIC

    def window_stage_slots(self, window: LLMWindow) -> dict[str, StageSlots]:
        """Live permits for the built-in stages, whose jobs wait on the model, so they follow its widest window. An added
        stage is left out: it promises at most ``concurrency_limit`` jobs per consumer, and it may never call a model."""
        return {
            name: StageSlots(limit, window)
            for name, limit in self.stage_limits.items()
            if name not in self.added_stages
        }

    def stats(self) -> PipelineHealth:
        """The ``stages`` block of the indexing service's /health."""
        return {
            "publisher_bound": self.publisher.bound,
            "stages": {
                name: {
                    "topic": self.registry.topic_for(name),
                    "limit": self.stage_limits[name],
                    "outcomes": self.handler.outcomes(name),
                }
                for name in self.registry.names()
            },
        }


def _use_extraction_service() -> bool:
    # Same switch as EventProcessor._use_service_pipeline: one extractor per deployment.
    return os.environ.get("USE_PARSING_SERVICE", "false").lower() == "true"


def build_stage_registry() -> StageRegistry:
    """The stages the indexing service runs; their names are also listed in ``registry.STAGE_NAMES``."""
    registry = StageRegistry()
    registry.register_external(EMBED)
    # Siblings: both run once the record is searchable, and classification never waits on entities.
    registry.register(ClassifyStage())
    registry.register(EntitiesStage())
    return registry


def build_pipeline_runtime(
    *,
    logger: logging.Logger,
    config_service: ConfigurationService,
    graph: IGraphDBProvider,
    sink: "SinkOrchestrator",
    document_extraction: "DocumentExtraction",
    extraction_client: "ExtractionClient | None",
    record_from_document: RecordFromDocument,
    classifier: Classifier | None = None,
    extra_stages: Sequence[StageSpec] | None = None,
    ai_mode_gate: "IndexingModeGate | None" = None,
) -> PipelineRuntime:
    """``classifier`` replaces the default (the Extraction service with ``USE_PARSING_SERVICE``,
    else ``document_extraction`` in process). ``extra_stages`` replaces the added stages
    that ``edition_services.extra_pipeline_stages()`` gives. ``ai_mode_gate`` applies the org's AI mode: stages it
    turns off are dispatched as SKIPPED, and every job reads the mode again before it runs; without one every stage
    runs."""
    use_service = _use_extraction_service() and extraction_client is not None

    async def default_classifier(
        blocks: BlocksContainer, org_id: str, departments: list[str], record_name: str, record_type: str,
        record_id: str,
    ) -> SemanticMetadata | None:
        if use_service and extraction_client is not None:
            return await extraction_client.classify(
                block_container=blocks,
                org_id=org_id,
                departments=departments,
                record_name=record_name,
                record_type=record_type,
                record_id=record_id,
            )
        return await document_extraction.classify(
            blocks.blocks, org_id, departments, record_name, record_type, block_groups=blocks.block_groups,
            shard_key=record_id,
        )

    classify = classifier or default_classifier
    registry = build_stage_registry()
    # Both are bounded by the LLM, so each shares the existing indexing LLM cap rather
    # than a knob of its own.
    stage_limits = {
        ClassifyStage.name: MAX_CONCURRENT_INDEXING_LLM_CALLS,
        EntitiesStage.name: MAX_CONCURRENT_INDEXING_LLM_CALLS,
    }
    extra = register_extra_stages(registry, stage_limits, extra_stages)
    stage_enabled = enabled_check(extra, logger)

    states = GraphStageStateStore(graph)
    headlines = GraphHeadlineStatusWriter(graph)
    publisher = DeferredPublisher()
    record_leases = RecordLeases()
    connector_deleting = ConnectorDeletingCheck(graph, logger)
    sidecars = ArtifactSidecars(NodeArtifactStore(sink.blob_storage, logger), config_service, logger)
    queued_copies = QueuedCopies(graph, sink, logger)

    async def _named_entities_enabled() -> bool:
        from app.services.featureflag.platform_settings import named_entities_owed

        return await named_entities_owed(config_service)

    queued_copies.bind_named_entities_enabled(_named_entities_enabled)
    # The pause budget lives in the fleet Redis the indexing service binds at start-up (lazily read).
    pause_store = PauseStore()
    follower_publisher = FollowerPublisher(publisher, states, logger=logger)
    coordinator = Coordinator(
        registry, states, headlines, publisher,
        policy_for=ai_mode_gate.dispatch_policy if ai_mode_gate is not None else lambda _org: DEFAULT_POLICY,
        logger=logger,
        pause_store=pause_store, stage_enabled=stage_enabled, followers=follower_publisher,
        may_run_for_followers=lambda: may_run_for_followers(graph, logger),
    )
    resources = StageResources(
        graph=graph, sink=sink, config_service=config_service, record_leases=record_leases,
        connector_deleting=connector_deleting, sidecars=sidecars, logger=logger,
    )

    def io_for(job: StageJob, deadline: Deadline) -> StageIO:
        added = extra.get(job.stage)
        if added is not None:
            return added.io_factory(job, deadline, resources)
        if job.stage == EntitiesStage.name:
            return GraphEntitiesIO(
                job,
                deadline,
                policy=DEFAULT_POLICY,
                graph=graph,
                blob_storage=sink.blob_storage,
                sink=sink,
                config_service=config_service,
                record_from_document=record_from_document,
                record_leases=record_leases,
                connector_deleting=connector_deleting,
                extraction_client=extraction_client if use_service else None,
                logger=logger,
                sidecars=sidecars,
            )
        return GraphClassifyIO(
            job,
            deadline,
            policy=DEFAULT_POLICY,
            graph=graph,
            blob_storage=sink.blob_storage,
            sink=sink,
            classifier=classify,
            config_service=config_service,
            record_from_document=record_from_document,
            record_leases=record_leases,
            connector_deleting=connector_deleting,
            sidecars=sidecars,
        )

    def follower_io(job: StageJob) -> GraphFollowerIO:
        return GraphFollowerIO(lambda stage_job: io_for(stage_job, Deadline(300.0)), graph)

    async def connector_active(connector_id: str) -> bool:
        return not await connector_deleting(connector_id)

    async def lease_free(record_id: str) -> bool:
        holder = await record_leases.claim(record_id)
        if holder is None:
            # No lease manager means nobody to contend with; a live holder means busy.
            return not record_leases.bound
        await record_leases.release(record_id, holder)
        return True

    follower_enrichment = FollowerEnrichment(
        graph, states, follower_io, logger=logger, stage_registered=registry.has,
        sync_entities=sink.sync_entities_for_duplicate, record_leases=record_leases,
        entities_owed=_named_entities_enabled,
    )
    picker = RepresentativePicker(connector_active, lease_free)
    follower_handler = FollowerJobHandler(
        graph, states, follower_enrichment, follower_publisher, coordinator, picker, logger=logger
    )
    follower_sweep = FollowerSweep(graph, states, follower_enrichment, coordinator, picker, logger=logger)

    async def on_headline_settled(job: StageJob, record_ids: Sequence[str], status: ProgressStatus) -> None:
        stage = registry.get(job.stage) if registry.has(job.stage) else None
        if stage is not None and stage.headline is HeadlineField.EXTRACTION:
            await queued_copies.release(record_ids)

    return PipelineRuntime(
        registry=registry,
        record_leases=record_leases,
        queued_copies=queued_copies,
        coordinator=coordinator,
        ingress=StageIngress(coordinator, graph, logger),
        handler=StageJobHandler(
            registry, states, headlines, coordinator, io_for, logger=logger, on_headline_settled=on_headline_settled,
            pause_judge=PauseJudge(pause_store, logger=logger, limits_source=spend_limits_source(config_service)),
            stage_enabled=stage_enabled,
            policy_for=ai_mode_gate.pipeline_policy if ai_mode_gate is not None else None,
            followers=follower_publisher,
        ),
        publisher=publisher,
        stage_limits=stage_limits,
        followers=follower_handler,
        follower_publisher=follower_publisher,
        follower_sweep=follower_sweep,
        follower_enrichment=follower_enrichment,
        added_stages=frozenset(extra),
    )


def register_extra_stages(
    registry: StageRegistry, stage_limits: dict[str, int], specs: Sequence[StageSpec] | None = None,
) -> dict[str, StageSpec]:
    """Register the added stages (``edition_services.extra_pipeline_stages()`` unless ``specs`` is given) after the
    built-in ones, with their limits. Every registered stage must then have a limit: the consumers read one per
    stage at start, so a stage without one fails here, by name, instead of there."""
    if specs is None:
        from app.edition_services import extra_pipeline_stages

        specs = tuple(extra_pipeline_stages())
    added: dict[str, StageSpec] = {}
    for spec in specs:
        if not isinstance(spec, StageSpec):
            raise TypeError(f"an added pipeline stage must be a StageSpec, not {type(spec).__name__}")
        if spec.stage.headline is not None:
            # Each record status field has one built-in writer; a second would report it done while the first runs.
            raise ValueError(
                f"added pipeline stage {spec.stage.name!r} may not write the record field {spec.stage.headline.value!r}"
            )
        registry.register(spec.stage)
        added[spec.stage.name] = spec
        stage_limits[spec.stage.name] = spec.concurrency_limit
    missing = sorted(set(registry.names()) - stage_limits.keys())
    if missing:
        raise ValueError(f"pipeline stages {missing} have no concurrency limit")
    return added
