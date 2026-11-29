"""In process, a JSON or YAML file the typed parser rejects is indexed as text when its bytes are text."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError
from tests.unit.events.test_empty_file_ends_empty import _graph, _processor


async def _run(content: bytes) -> tuple[MagicMock, MagicMock]:
    graph = _graph("c.json", "json", "application/json")
    proc = _processor(graph)
    proc._pipeline = MagicMock(return_value=MagicMock(apply=AsyncMock()))
    async for _ in proc.process_structured_document(
        recordName="c.json", recordId="rec-1", file_content=content, virtual_record_id="vr-1", extension="json",
    ):
        pass
    return proc, graph


@pytest.mark.asyncio
async def test_text_the_json_parser_rejects_is_indexed_as_text() -> None:
    proc, _ = await _run(b'{"a": 1 "b": 2')
    proc._pipeline.return_value.apply.assert_awaited_once()
    ctx = proc._pipeline.return_value.apply.await_args.args[0]
    blocks = ctx.record.block_containers.blocks
    assert any('"a": 1 "b": 2' in str(b.data) for b in blocks)


@pytest.mark.asyncio
async def test_bytes_that_are_not_text_still_fail_the_file() -> None:
    with pytest.raises(DocumentProcessingError):
        await _run(b"\x00\x01\x02\xff" * 64)
