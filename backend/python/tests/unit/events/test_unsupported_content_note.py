"""A Notion page with blocks Notion's API does not provide says so on its record, on both indexing paths."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.sources.notion.block_parser import NotionBlockParser
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.parsers.blocks.blocks_parser import BlocksParser
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    is_clearable_parse_note,
)
from app.utils.user_errors import unsupported_content_note
from tests.unit.connectors.sources.test_notion_streaming_security import _connector
from tests.unit.events.test_processor import (
    _base_record_dict,
    _collect,
    _make_processor,
)

NOTE = unsupported_content_note("Notion")


def _paragraph(block_id: str, text: str, *, has_children: bool = False) -> dict:
    rich_text = [{"type": "text", "text": {"content": text}, "plain_text": text, "annotations": {}}]
    return {"id": block_id, "type": "paragraph", "paragraph": {"rich_text": rich_text}, "has_children": has_children}


UNSUPPORTED = {"id": "u1", "type": "unsupported", "unsupported": {}, "has_children": True}
EMPTY_TOGGLE = {"id": "t1", "type": "toggle", "toggle": {"rich_text": []}, "has_children": True}


@pytest.mark.parametrize(("pages", "source"), [
    ({"page-1": [_paragraph("p1", "kept"), UNSUPPORTED]}, "Notion"),
    ({"page-1": [_paragraph("p1", "kept", has_children=True)], "p1": [UNSUPPORTED]}, "Notion"),
    ({"page-1": [_paragraph("p1", "kept"), EMPTY_TOGGLE], "t1": [UNSUPPORTED]}, "Notion"),
    ({"page-1": [_paragraph("p1", "kept")]}, None),
    # In the trash: not on the page any more, so nothing is missing.
    ({"page-1": [_paragraph("p1", "kept"), {**UNSUPPORTED, "in_trash": True}]}, None),
])
async def test_the_connector_marks_a_page_with_unsupported_blocks(pages: dict[str, list[dict]], source: str | None) -> None:
    conn = _connector()
    conn._fetch_block_children_recursive = AsyncMock(side_effect=lambda block_id: pages.get(block_id, []))
    container = await conn._fetch_page_as_blocks("page-1", NotionBlockParser(logger=MagicMock()))
    assert [b.data for b in container.blocks] == ["kept"]
    assert container.unsupported_content_source == source


def _payload(source: str | None) -> bytes:
    block = Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="kept")
    container = BlocksContainer(blocks=[block], block_groups=[], unsupported_content_source=source)
    return container.model_dump_json(exclude_none=True).encode()


@pytest.mark.parametrize("source", ["Notion", None])
async def test_the_in_process_path_notes_the_record(source: str | None) -> None:
    proc, _, graph, _ = _make_processor()
    graph.get_document.return_value = _base_record_dict()
    graph.update_node = AsyncMock(return_value=True)
    with patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value = MagicMock(apply=AsyncMock())
        events = await _collect(proc.process_blocks("Page", "rec-1", 1, "NOTION", "org-1", _payload(source), "vr-1"))
        stored = pipeline.return_value.apply.await_args.args[0].record.block_containers
    assert [e.event for e in events] == ["parsing_complete", "indexing_complete"]
    notes = [c.args[2]["indexingNote"] for c in graph.update_node.await_args_list if "indexingNote" in c.args[2]]
    assert notes == ([NOTE] if source else [])
    assert ("rec-1" in proc.fallback_noted) is bool(source)  # so the end of the run keeps the note it just wrote
    assert stored.unsupported_content_source is None


@pytest.mark.parametrize("source", ["Notion", None])
async def test_the_service_parser_hands_over_the_note(source: str | None) -> None:
    result = await BlocksParser(MagicMock(), MagicMock()).parse(_payload(source), "Page")
    assert result.metadata.get(INDEXING_NOTE_KEY) == (NOTE if source else None)
    assert result.block_container.unsupported_content_source is None


def test_a_dump_carries_the_marker_only_when_it_is_set() -> None:
    assert BlocksContainer().model_dump_json() == '{"block_groups":[],"blocks":[],"code_facts_version":null}'
    marked = BlocksContainer(unsupported_content_source="Notion").model_dump_json()
    assert BlocksContainer.model_validate_json(marked).unsupported_content_source == "Notion"


def test_the_note_names_the_source_and_a_later_parse_may_clear_it() -> None:
    assert NOTE == (
        "Some content on this page is of a type Notion's API does not provide, so it is missing from search and chat. "
        "Open the page in Notion to see it."
    )
    assert is_clearable_parse_note(NOTE)
