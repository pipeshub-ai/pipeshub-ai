"""Image descriptions follow the org's AI mode: none in a mode that turns them off, today's otherwise."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.models.entities import MimeTypes, OriginTypes, Record, RecordType
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.modules.transformers.transformer import TransformContext
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate


async def _described(mode: str | None) -> int:
    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    orchestrator = SinkOrchestrator(
        graphdb=AsyncMock(), blob_storage=AsyncMock(), vector_store=AsyncMock(),
        graph_provider=AsyncMock(), logger=logging.getLogger("test"), config_service=MagicMock(),
    )
    orchestrator.image_describer.annotate = AsyncMock(return_value=1)
    record = Record(
        id="rec-1", org_id="org-1", virtual_record_id="vr-1", record_name="deck.pptx",
        record_type=RecordType.FILE, external_record_id="ext-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.KNOWLEDGE_BASE,
        connector_id="conn-1", mime_type=MimeTypes.HTML.value,
        block_containers=BlocksContainer(
            blocks=[Block(index=0, type=BlockType.IMAGE, format=DataFormat.BASE64, data={"uri": "data:image/png;base64,AA"})],
            block_groups=[],
        ),
    )
    await orchestrator._describe_images(TransformContext(record=record, settings={}))
    return orchestrator.image_describer.annotate.await_count


async def test_cpu_describes_no_image() -> None:
    assert await _described("cpu") == 0


@pytest.mark.parametrize("mode", ["no gate", None, "cloud", "gpu_large"])
async def test_cloud_describes_images_as_today(mode: str | None) -> None:
    assert await _described(mode) == 1


async def test_cpu_still_holds_the_images_to_the_record_image_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """No description in cpu mode, but the inlined images still meet the sink's limits before they are stored."""
    from app.modules.transformers import sink_orchestrator

    fitted: list[int] = []
    monkeypatch.setattr(sink_orchestrator, "_fit_images", lambda images: fitted.append(len(images)) or 0)

    assert await _described("cpu") == 0
    assert fitted == [1]


async def test_a_mode_that_cannot_be_read_is_retried_not_indexed_without_descriptions() -> None:
    """An outage of the settings store is not "descriptions off": the record goes back to be retried."""
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError

    config = FakeAiConfig("cloud")
    config.fail = ConnectionError("store down")
    use_gate(config)
    orchestrator = SinkOrchestrator(
        graphdb=AsyncMock(), blob_storage=AsyncMock(), vector_store=AsyncMock(),
        graph_provider=AsyncMock(), logger=logging.getLogger("test"), config_service=MagicMock(),
    )
    orchestrator.image_describer.annotate = AsyncMock(return_value=1)
    record = Record(
        id="rec-1", org_id="org-1", virtual_record_id="vr-1", record_name="deck.pptx",
        record_type=RecordType.FILE, external_record_id="ext-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.KNOWLEDGE_BASE,
        connector_id="conn-1", mime_type=MimeTypes.HTML.value,
        block_containers=BlocksContainer(
            blocks=[Block(index=0, type=BlockType.IMAGE, format=DataFormat.BASE64, data={"uri": "data:image/png;base64,AA"})],
            block_groups=[],
        ),
    )

    with pytest.raises(AISettingsUnavailableError):
        await orchestrator._describe_images(TransformContext(record=record, settings={}))
    orchestrator.image_describer.annotate.assert_not_awaited()

