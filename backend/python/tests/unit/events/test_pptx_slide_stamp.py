"""Both indexing paths stamp a deck's slide on its blocks: in process (``process_pptx_document``) and
through the parsing service (``ParsingClient`` builds the blocks from Docling's document)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.models.blocks import (
    Block,
    BlocksContainer,
    BlockType,
    CitationMetadata,
    DataFormat,
)
from app.services.parsing.client import ParsingClient
from app.services.parsing.interface import ParserProvider

DECK_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _container() -> BlocksContainer:
    return BlocksContainer(
        blocks=[
            Block(index=i, type=BlockType.TEXT, format=DataFormat.TXT, data=f"text {page}",
                  citation_metadata=CitationMetadata(page_number=page))
            for i, page in enumerate([1, 3])
        ],
        block_groups=[],
    )


def _slides(container: BlocksContainer) -> list[int | None]:
    return [b.citation_metadata.slide_number for b in container.blocks]


async def test_in_process_indexing_stamps_each_block_with_its_slide() -> None:
    from app.events.processor import Processor

    with patch("app.events.processor.DoclingClient"), patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=logging.getLogger(__name__), config_service=AsyncMock(), indexing_pipeline=MagicMock(),
            graph_provider=AsyncMock(), parsers={}, document_extractor=MagicMock(), sink_orchestrator=MagicMock(),
        )
    container = _container()
    proc.docling_processor = MagicMock(
        parse_document=AsyncMock(return_value=MagicMock()), create_blocks=AsyncMock(return_value=container)
    )
    proc.graph_provider.get_document = AsyncMock(return_value={
        "_key": "r1", "orgId": "o1", "recordName": "deck.pptx", "recordType": "FILE", "indexingStatus": "NOT_STARTED",
        "externalRecordId": "e1", "connectorId": "c1", "mimeType": DECK_MIME, "createdAtTimestamp": 1,
        "updatedAtTimestamp": 2, "version": 1,
    })
    indexed: list[BlocksContainer] = []

    async def apply(ctx: object) -> None:
        indexed.append(ctx.record.block_containers)  # type: ignore[attr-defined]

    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value.apply = apply
        async for _ in proc.process_pptx_document("deck.pptx", "r1", "1", "src", "o1", b"pptx", "vr1"):
            pass

    assert [_slides(c) for c in indexed] == [[1, 3]]


def _service_answer() -> httpx.Response:
    body = {"success": True, "block_container": None, "raw_document": "{}", "provider_used": "docling", "metadata": {}}
    return httpx.Response(200, json=body, request=httpx.Request("POST", "http://parsing/api/v1/parse"))


@pytest.mark.parametrize(
    ("mimetype", "expected"),
    [
        (DECK_MIME, [1, 3]),
        ("application/vnd.openxmlformats-officedocument.presentationml.template", [1, 3]),
        ("application/pdf", [None, None]),
    ],
)
async def test_the_parsing_service_path_stamps_slides_for_a_deck_only(mimetype: str, expected: list[int | None]) -> None:
    client = ParsingClient(service_url="http://parsing:8092", max_retries=1)
    container = _container()
    docling_doc = SimpleNamespace(origin=SimpleNamespace(mimetype=mimetype))
    with (
        patch.object(client, "_post_multipart", new=AsyncMock(return_value=_service_answer())),
        patch.object(client, "_get_docling_processor", return_value=MagicMock(create_blocks=AsyncMock(return_value=container))),
        patch("app.services.parsing.client.DoclingDocument") as document,
    ):
        document.model_validate_json.return_value = docling_doc
        result = await client.parse(file_content=b"x", record_name="deck.pptx", provider=ParserProvider.DOCLING)

    assert _slides(result.block_container) == expected
