"""The runtime's adapters: the deferred publisher, classify's graph-backed IO, and assembly."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.events.processor import convert_record_dict_to_record
from app.models.blocks import SemanticMetadata
from app.models.entities import Record
from app.modules.artifacts.sidecars import ArtifactSidecars
from app.modules.pipeline.leases import RecordLeases
from app.modules.pipeline.models import RETRYABLE_STAGES, Priority, StageJob
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.publisher import DeferredPublisher, PublisherNotBoundError
from app.modules.pipeline.runtime import PipelineRuntime, build_pipeline_runtime
from app.modules.pipeline.stage import Deadline
from app.modules.pipeline.stages.classify_io import GraphClassifyIO
from app.services.resource_governor.models import ParseTier
from tests.support.loop_topology import worker_loop


def _job(**overrides: object) -> StageJob:
    fields: dict[str, object] = {
        "stage": "classify", "stage_version": 1, "org_id": "org-1", "virtual_record_id": "vr-1",
        "rev": "rev-a", "record_ids": ("rec-1", "rec-2"), "connector_id": "conn-1", "tier": ParseTier.LIGHT,
        "priority": Priority.BULK, "trigger": "embed", "text_digest": "t", "blocks_digest": "b",
        "text_chars": 10, "has_tables": False, "has_images": False,
    }
    fields.update(overrides)
    return StageJob.model_validate(fields)


class TestDeferredPublisher:
    @pytest.mark.asyncio
    async def test_refuses_to_publish_before_it_is_bound(self) -> None:
        with pytest.raises(PublisherNotBoundError):
            await DeferredPublisher().send_event("pipeline.classify", "stageJob", {})

    @pytest.mark.asyncio
    async def test_publishes_on_the_producers_loop(self) -> None:
        seen: list[asyncio.AbstractEventLoop] = []

        async def send_event(topic: str, event_type: str, payload: dict[str, object], key: str | None = None) -> bool:
            seen.append(asyncio.get_running_loop())
            return True

        producer = MagicMock()
        producer.send_event = send_event
        publisher = DeferredPublisher()
        with worker_loop() as producer_loop:
            publisher.bind(producer, producer_loop)
            assert await publisher.send_event("pipeline.classify", "stageJob", {"a": 1}, key="c") is True
            assert seen == [producer_loop]


def _record(document: dict[str, object]) -> Record:
    return convert_record_dict_to_record({
        "orgId": "org-1", "recordName": "a.txt", "externalRecordId": "x", "connectorId": "conn-1",
        "mimeType": "text/plain", **document,
    })


def _io(**services: object) -> GraphClassifyIO:
    graph = services.get("graph") or AsyncMock()
    return GraphClassifyIO(
        _job(),
        Deadline(60),
        policy=DEFAULT_POLICY,
        graph=graph,  # type: ignore[arg-type]
        blob_storage=services.get("blob") or AsyncMock(),  # type: ignore[arg-type]
        sink=services.get("sink") or AsyncMock(),  # type: ignore[arg-type]
        classifier=services.get("classifier") or AsyncMock(),  # type: ignore[arg-type]
        config_service=AsyncMock(),
        record_from_document=_record,
        record_leases=RecordLeases(),
    )


class TestGraphClassifyIO:
    @pytest.mark.asyncio
    async def test_only_records_still_on_the_revision_are_current(self) -> None:
        graph = AsyncMock()
        docs = {"rec-1": {"_key": "rec-1", "orgId": "org-1", "contentRev": "rev-a"}, "rec-2": {"_key": "rec-2", "orgId": "org-1", "contentRev": "rev-b"}}
        graph.get_document = AsyncMock(side_effect=lambda rid, _c, **_: docs.get(rid))
        assert await _io(graph=graph).current_record_ids(_job()) == ["rec-1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [{"orgId": "org-2"}, {}])
    async def test_only_records_of_the_jobs_organization_are_current(self, org: dict[str, str]) -> None:
        graph = AsyncMock()
        docs = {"rec-1": {"_key": "rec-1", "orgId": "org-1", "contentRev": "rev-a"}, "rec-2": {"_key": "rec-2", **org, "contentRev": "rev-a"}}
        graph.get_document = AsyncMock(side_effect=lambda rid, _c, **_: docs.get(rid))
        io = _io(graph=graph)
        assert await io.current_record_ids(_job()) == ["rec-1"]
        assert [await io._on_revision(_job(), rid) for rid in docs] == [True, False]

    @pytest.mark.asyncio
    async def test_departments_are_read_once_per_job(self) -> None:
        graph = AsyncMock()
        graph.get_departments = AsyncMock(return_value=["Engineering"])
        io = _io(graph=graph)
        assert await io.departments("org-1") == ["Engineering"]
        assert await io.departments("org-1") == ["Engineering"]
        graph.get_departments.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blocks_come_from_the_stored_record(self) -> None:
        blob = AsyncMock()
        blob.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [], "block_groups": []}})
        blocks = await _io(blob=blob).load_blocks(_job())
        assert blocks is not None and blocks.blocks == []
        blob.get_record_from_storage = AsyncMock(return_value=None)
        assert await _io(blob=blob).load_blocks(_job()) is None

    @pytest.mark.asyncio
    async def test_save_writes_content_once_and_edges_per_record(self) -> None:
        graph, blob, sink = AsyncMock(), AsyncMock(), MagicMock()
        sink.prepare_enrichment = AsyncMock()
        sink.write_enrichment = AsyncMock()
        graph.get_document = AsyncMock(side_effect=lambda rid, _c: {"_key": rid, "orgId": "org-1", "contentRev": "rev-a"})
        blob.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [], "block_groups": []}})
        blob.config_service.get_config = AsyncMock(return_value={})
        blob.rewrite_semantic_metadata = AsyncMock(return_value={"semantic_metadata": {}})
        metadata = SemanticMetadata(summary="A VPN plan.", categories=["Security"])
        await _io(graph=graph, blob=blob, sink=sink).save(_job(), ["rec-1", "rec-2"], metadata)
        blob.rewrite_semantic_metadata.assert_awaited_once()
        assert blob.rewrite_semantic_metadata.await_args.args[:3] == ("org-1", "rec-1", "vr-1")
        sink.prepare_enrichment.assert_awaited_once()
        calls = sink.write_enrichment.await_args_list
        assert [call.args[0].record.id for call in calls] == ["rec-1", "rec-2"]
        # One summary point for the content: only the owner writes it.
        assert [call.kwargs.get("index_summary", True) for call in calls] == [True, False]


def _runtime() -> PipelineRuntime:
    sink = MagicMock()
    sink.blob_storage = AsyncMock()
    return build_pipeline_runtime(
        logger=MagicMock(),
        config_service=AsyncMock(),
        graph=AsyncMock(),
        sink=sink,
        document_extraction=AsyncMock(),  # type: ignore[arg-type]
        extraction_client=None,
        record_from_document=MagicMock(),
    )


def test_the_runtime_registers_classification_and_entities_after_the_indexer() -> None:
    runtime = _runtime()
    assert runtime.registry.names() == ("classify", "entities")
    assert runtime.registry.is_external("embed")
    # Siblings: entities never waits on classification, and the reverse.
    assert {stage.name for stage in runtime.registry.successors("embed")} == {"classify", "entities"}
    assert runtime.registry.successors("classify") == ()
    assert runtime.registry.topic_for("classify") == "pipeline.classify"
    assert runtime.registry.topic_for("entities") == "pipeline.entities"
    assert runtime.stage_limits["classify"] >= 1 and runtime.stage_limits["entities"] >= 1
    assert not runtime.publisher.bound


def test_the_legacy_settle_of_the_followers_holds_the_record_lease_of_the_runtime() -> None:
    """The settle of a copy of an unrecorded revision serialises on the copy's record lease; on ArangoDB the fenced edge copy relies on that
    (its removal of what it created is safe only while no other writer of the same copy is inside the window)."""
    runtime = _runtime()
    assert runtime.follower_enrichment._record_leases is runtime.record_leases


def test_health_reports_each_stage_with_zeroed_outcomes() -> None:
    stats = _runtime().stats()
    assert stats["publisher_bound"] is False
    classify = stats["stages"]["classify"]
    assert classify["topic"] == "pipeline.classify"
    assert classify["limit"] >= 1
    assert set(classify["outcomes"]) >= {"completed", "unchanged", "retry", "paused", "failed", "abandoned"}
    assert not any(classify["outcomes"].values())


def test_every_retryable_stage_is_registered_with_the_status_field_the_api_selects_on() -> None:
    registry = _runtime().registry
    for name, field in RETRYABLE_STAGES.items():
        assert registry.get(name).headline is field


def test_both_stages_file_their_sidecars_through_one_store() -> None:
    runtime = _runtime()
    classify = runtime.handler._io_for(_job(), Deadline(30))
    entities = runtime.handler._io_for(_job(stage="entities"), Deadline(30))
    assert isinstance(classify._sidecars, ArtifactSidecars)  # type: ignore[attr-defined]
    assert classify._sidecars is entities._sidecars  # type: ignore[attr-defined]
