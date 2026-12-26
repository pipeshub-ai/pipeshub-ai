"""An indexing prompt's cache shard is chosen by the record's id, never by its name.

The shard is part of the cache key a provider receives. A name would put every same-type copy (whose prompt sends
only ``file.pdf``) on one shard, and a rename would move a record to another; the id does neither."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.blocks import BlocksContainer

NAME = "Confidential reorg plan Lisbon.pdf"


class _Stop(Exception):
    pass


def _record() -> MagicMock:
    record = MagicMock(record_name=NAME, md5_hash="5d41402a", org_id="org-1", id="rec-1")
    record.record_type.value = "FILE"
    record.block_containers.blocks = [MagicMock()]
    return record


def _entity_config() -> MagicMock:
    config = MagicMock()
    config.budgets.model_copy.return_value = config.budgets
    config.budgets.model_dump.return_value = {}
    return config


@pytest.mark.asyncio
async def test_the_entity_extractor_shards_by_record_id_in_process() -> None:
    from app.modules.named_entities import stage

    llm = AsyncMock(side_effect=_Stop)
    with patch.object(stage, "load_named_entity_config", AsyncMock(return_value=_entity_config())), \
            patch.object(stage, "indexing_llm_or_none", llm), pytest.raises(_Stop):
        await stage.extract_named_entities(MagicMock(record=_record()), config_service=AsyncMock(), enabled=True)
    assert llm.await_args.kwargs["shard_key"] == "rec-1"


@pytest.mark.asyncio
async def test_the_entity_extractor_sends_the_record_id_to_the_service() -> None:
    from app.modules.named_entities import stage

    client = MagicMock(extract_entities=AsyncMock())
    with patch.object(stage, "load_named_entity_config", AsyncMock(return_value=_entity_config())):
        await stage.extract_named_entities(MagicMock(record=_record()), config_service=AsyncMock(), client=client,
                                           enabled=True)
    assert client.extract_entities.await_args.kwargs["record_id"] == "rec-1"


@pytest.mark.asyncio
async def test_in_process_classification_shards_by_record_id() -> None:
    from app.modules.transformers.document_extraction import DocumentExtraction

    extraction = DocumentExtraction(logger=MagicMock(), graph_provider=AsyncMock(), config_service=AsyncMock())
    extraction.process_document = AsyncMock()  # type: ignore[method-assign]
    await extraction.apply(MagicMock(record=_record()))
    assert extraction.process_document.await_args.kwargs["shard_key"] == "rec-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["process_document", "classify"])
async def test_the_classification_prompt_cache_takes_the_shard_it_is_given(entry: str) -> None:
    from app.modules.transformers import document_extraction as module

    extraction = module.DocumentExtraction(logger=MagicMock(), graph_provider=AsyncMock(), config_service=AsyncMock())
    extraction.graph_provider.get_departments = AsyncMock(return_value=["Engineering"])
    cache = MagicMock(side_effect=_Stop)
    with patch.object(module, "get_llm_for_role", AsyncMock(return_value=(MagicMock(), {}))), \
            patch.object(module, "indexing_mode", AsyncMock(return_value=MagicMock(budget=MagicMock()))), \
            patch.object(module, "_bounded_context", return_value=1000), \
            patch.object(module.DocumentExtraction, "_prepare_content", return_value=[{"type": "text", "text": "x"}]), \
            patch.object(module, "family_cache_strategy", cache), pytest.raises(_Stop):
        if entry == "classify":
            await extraction.classify([MagicMock()], "org-1", ["Engineering"], "file.pdf", "FILE", shard_key="rec-1")
        else:
            await extraction.process_document([MagicMock()], "org-1", record_name="file.pdf", record_type="FILE",
                                              allow_remote_image_uri=False, shard_key="rec-1")
    assert cache.call_args.kwargs["shard_key"] == "rec-1"


@pytest.mark.asyncio
async def test_the_classify_stage_hands_the_classifier_its_record_id() -> None:
    from app.modules.pipeline.stages.classify_io import GraphClassifyIO

    io = GraphClassifyIO.__new__(GraphClassifyIO)
    io._job = MagicMock(record_ids=["rec-1"])
    io._document = AsyncMock(return_value={"recordName": NAME, "recordType": "FILE", "md5Checksum": "5d41402a"})
    io._classifier = AsyncMock(return_value=None)
    await io.classify(BlocksContainer(blocks=[], block_groups=[]), "org-1", ["Engineering"])
    assert io._classifier.await_args.args[3:] == ("file.pdf", "FILE", "rec-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("use_service", [False, True], ids=["in-process", "service"])
async def test_the_default_classifier_forwards_the_record_id(use_service: bool, monkeypatch) -> None:
    from app.modules.pipeline import runtime
    from app.modules.pipeline.models import StageJob
    from app.modules.pipeline.stage import Deadline

    monkeypatch.setattr(runtime, "_use_extraction_service", lambda: use_service)
    document_extraction = MagicMock(classify=AsyncMock())
    extraction_client = MagicMock(classify=AsyncMock())
    sink = MagicMock(blob_storage=AsyncMock())
    built = runtime.build_pipeline_runtime(
        logger=MagicMock(), config_service=AsyncMock(), graph=AsyncMock(), sink=sink,
        document_extraction=document_extraction, extraction_client=extraction_client,
        record_from_document=MagicMock(),
    )
    job = StageJob.model_construct(stage="classify", org_id="org-1", virtual_record_id="vr-1", record_ids=("rec-1",))
    classifier = built.handler._io_for(job, Deadline(30))._classifier  # type: ignore[attr-defined]
    await classifier(BlocksContainer(blocks=[], block_groups=[]), "org-1", [], "file.pdf", "FILE", "rec-1")
    if use_service:
        assert extraction_client.classify.await_args.kwargs["record_id"] == "rec-1"
    else:
        assert document_extraction.classify.await_args.kwargs["shard_key"] == "rec-1"


@pytest.mark.asyncio
async def test_the_extraction_client_sends_the_record_id() -> None:
    import httpx

    from app.services.extraction.client import ExtractionClient

    client = ExtractionClient(service_url="http://fake-extraction:8093", max_retries=1)
    post = AsyncMock(return_value=httpx.Response(200, json={"success": True, "classification": None}))
    with patch.object(client, "_post_json", new=post):
        await client.classify(BlocksContainer(blocks=[], block_groups=[]), "org-1", record_name="file.pdf",
                              record_type="FILE", record_id="rec-1")
    assert post.await_args.args[1]["record_id"] == "rec-1"
    post = AsyncMock(return_value=httpx.Response(200, json={"success": True, "extraction": {}}))
    with patch.object(client, "_post_json", new=post):
        await client.extract_entities(BlocksContainer(blocks=[], block_groups=[]), "org-1", record_id="rec-1")
    assert post.await_args.args[1]["record_id"] == "rec-1"
