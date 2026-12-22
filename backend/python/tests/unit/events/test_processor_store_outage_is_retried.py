"""A graph or storage outage met while a record is processed is retried, not failed as bad content.

The real processor: its catch-all wraps whatever the graph read or the pipeline raised in a plain
DocumentProcessingError, and the message classifier decides from the error that was wrapped.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.core.db.errors import ConnectionLost
from app.events.processor import Processor
from app.exceptions.graph_db_exceptions import (
    GraphUnavailableError,
    Neo4jUnavailableError,
)
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.transformers.blob_storage import (
    StorageLookupUnavailableError,
    _storage_status_error,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from tests.support.raised import raised_from

classify = MessageErrorClassifier.classify_by_exception


def _processor() -> Processor:
    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        return Processor(
            logger=logging.getLogger("store-outage-proc"), config_service=MagicMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )


async def _index_plain_text(proc: Processor) -> BaseException:
    with pytest.raises(DocumentProcessingError) as raised:
        async for _ in proc.process_plain_text_document("app.log", "rec-1", b"hello world\n", "vr-1"):
            pass
    return raised.value


@pytest.mark.parametrize(
    "outage",
    [
        pytest.param(raised_from(Neo4jUnavailableError("Neo4j reconnection failed"), ServiceUnavailable("x")), id="neo4j_down"),
        pytest.param(ServiceUnavailable("connection lost"), id="neo4j_blip"),
        pytest.param(GraphUnavailableError("Could not read records/rec-1: ArangoDB answered 503"), id="arango_503"),
        pytest.param(ConnectionLost("cannot connect", retry_safe=True), id="postgres_down"),
    ],
)
async def test_a_graph_outage_reading_the_record_is_transient(outage: BaseException) -> None:
    proc = _processor()
    proc.graph_provider.get_document = AsyncMock(side_effect=outage)

    raised = await _index_plain_text(proc)

    assert type(raised) is DocumentProcessingError and raised.__cause__ is outage
    assert classify(raised) == MessageErrorType.TRANSIENT


async def _index_with_pipeline_raising(error: BaseException) -> BaseException:
    proc = _processor()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "rec-1"})
    pipeline = MagicMock(apply=AsyncMock(side_effect=error))
    with patch.object(proc, "_convert_record", return_value=MagicMock()), \
            patch.object(proc, "_create_transform_context", return_value=MagicMock()), \
            patch.object(proc, "_pipeline", return_value=pipeline):
        return await _index_plain_text(proc)


@pytest.mark.parametrize(
    "outage",
    [
        pytest.param(StorageLookupUnavailableError("Storage answered 503 for document d-1"), id="storage_lookup"),
        pytest.param(_storage_status_error(503, "Failed to upload record"), id="storage_503"),
        pytest.param(ConnectionLost("cannot connect", retry_safe=True), id="postgres_down"),
    ],
)
async def test_a_store_outage_in_the_pipeline_is_transient(outage: BaseException) -> None:
    raised = await _index_with_pipeline_raising(outage)

    assert type(raised) is DocumentProcessingError and raised.__cause__ is outage
    assert classify(raised) == MessageErrorType.TRANSIENT


async def test_a_content_error_in_the_pipeline_stays_terminal() -> None:
    raised = await _index_with_pipeline_raising(ValueError("a block the schema refuses"))

    assert classify(raised) == MessageErrorType.TERMINAL


async def test_a_record_upload_storage_keeps_timing_out_is_transient_through_the_real_pipeline() -> None:
    """Storage answers 504 (a MongoDB timeout on its writer token) to every attempt of the record upload. The error
    the upload gives up with crosses the real pipeline, sink and blob store unwrapped, so the processor's catch-all
    wraps the storage error itself and the record is redelivered, not failed as bad content."""
    from contextlib import asynccontextmanager

    from app.modules.transformers import blob_storage as bs_mod
    from app.modules.transformers import pipeline as pipeline_mod
    from app.modules.transformers import sink_orchestrator as sink_mod
    from app.modules.transformers.blob_storage import BlobStorage, TransientStorageError
    from app.modules.transformers.pipeline import IndexingPipeline
    from app.modules.transformers.transformer import STORE_ONLY, TransformContext
    from app.services.featureflag.platform_settings import ArtifactSettings
    from app.services.resource_governor.feedback import (
        DownstreamFeedback,
        set_default_downstream_feedback,
    )
    from tests.unit.modules.transformers.test_sink_orchestrator_artifacts import (
        GENERATION,
        _graph,
        _orchestrator,
        _record,
    )

    posts: list[str] = []

    @asynccontextmanager
    async def _post(url: str, *, data: object, headers: dict):  # noqa: ANN202
        posts.append(headers["Idempotency-Key"])
        response = MagicMock(status=504)
        response.json = AsyncMock(return_value={"error": {"code": "HTTP_GATEWAY_TIMEOUT", "message": "Database timed out"}})
        yield response

    session = MagicMock(post=_post)
    blob = BlobStorage(logging.getLogger("store-outage-blob"), MagicMock(), graph_provider=None)
    blob._get_auth_and_config = AsyncMock(return_value=({}, "http://storage", "local"))
    blob._build_hierarchical_storage_path = AsyncMock(return_value="records/vr-1")
    sink = _orchestrator(_graph(indexingStatus="AUTO_INDEX_OFF"))
    sink.blob_storage = blob
    ctx = TransformContext(record=_record(), settings={STORE_ONLY: True})
    # the real chain under the processor: IndexingPipeline.apply -> SinkOrchestrator.index -> BlobStorage.apply
    pipeline = IndexingPipeline(document_extraction=MagicMock(), sink_orchestrator=sink, stage_ingress=None)

    proc = _processor()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "rec-1"})
    set_default_downstream_feedback(DownstreamFeedback())
    try:
        with patch("app.services.paid_cache.orphan.ensure_record_alive", AsyncMock()), \
                patch.object(pipeline_mod, "ensure_record_alive", AsyncMock()), \
                patch.object(sink_mod, "artifact_settings", AsyncMock(return_value=ArtifactSettings("cow", GENERATION))), \
                patch.object(bs_mod, "get_shared_session", return_value=session), \
                patch.object(bs_mod.asyncio, "sleep", AsyncMock()), \
                patch.object(proc, "_convert_record", return_value=ctx.record), \
                patch.object(proc, "_create_transform_context", return_value=ctx), \
                patch.object(proc, "_pipeline", return_value=pipeline):
            raised = await _index_plain_text(proc)
    finally:
        set_default_downstream_feedback(None)

    assert len(posts) == 3 and len(set(posts)) == 1, "three attempts under one Idempotency-Key"
    assert type(raised) is DocumentProcessingError
    assert type(raised.__cause__) is TransientStorageError, "nothing between the upload and the processor wraps it"
    assert classify(raised) == MessageErrorType.TRANSIENT
