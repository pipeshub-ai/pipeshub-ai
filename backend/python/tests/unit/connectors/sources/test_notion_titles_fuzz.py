"""No copy one reader's token made holds a title Notion filled in: seeded page trees, comments, names and tables."""
from __future__ import annotations

import json
import random
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.notion.block_parser import NotionBlockParser
from tests.unit.connectors.sources.test_notion_per_user_access import (
    _EDITED,
    _SECRET,
    _block,
    _mention,
    _ok,
    _reader,
    _streamed,
    _typed,
    _Workspace,
)

_KINDS = ("page", "database", "data_source", "link_mention", "link_preview")
_TEXT = ("paragraph", "heading_1", "heading_2", "heading_3", "bulleted_list_item", "numbered_list_item", "to_do",
         "toggle", "quote", "callout", "code")
_CAPTION = ("image", "video", "file", "pdf", "audio", "bookmark", "embed")


def _any_mention(rng: random.Random) -> dict:
    kind = rng.choice(_KINDS)
    item = _mention("page" if kind == "link_preview" else kind)
    if kind == "link_preview":
        item["mention"] = {"type": kind, kind: {"url": item["href"]}}
    return item


def _words(rng: random.Random) -> list[dict]:
    return [rng.choice((_typed("typed"), _any_mention(rng))) for _ in range(rng.randint(1, 3))]


def _tree(rng: random.Random) -> dict:
    children: dict[str, list[dict]] = {}

    def fill(parent: str, depth: int) -> None:
        children[parent] = []
        for i in range(rng.randint(1, 5)):
            block_id, nested = f"{parent}-{i}", depth < 3 and rng.random() < 0.5
            pick = rng.randrange(6)
            if pick == 0:
                block = _block(block_id, rng.choice(("child_page", "child_database")), {"title": _SECRET}, has_children=True)
                nested = False
            elif pick == 1:
                kind = rng.choice(_CAPTION)
                block = _block(block_id, kind, {"type": "external", "external": {"url": "https://example.com/f"},
                                                "url": "https://example.com/f", "caption": _words(rng)})
                nested = False
            elif pick == 2:
                block = _block(block_id, "table", {"table_width": 1, "has_column_header": rng.random() < 0.5}, has_children=True)
                children[block_id] = [_block(f"{block_id}-r{r}", "table_row", {"cells": [_words(rng)]}) for r in range(2)]
                nested = False
            elif pick == 3:
                block = _block(block_id, "synced_block", {"synced_from": {"type": "block_id", "block_id": f"{block_id}-o"}}, has_children=True)
                children[f"{block_id}-o"] = children[block_id] = [_block(f"{block_id}-s", "paragraph", {"rich_text": [_typed(_SECRET)]})]
                nested = False
            elif pick == 4:
                block = _block(block_id, "link_to_page", {"type": "page_id", "page_id": rng.choice(("stored", "stub", "none"))})
                nested = False
            else:
                block = _block(block_id, rng.choice(_TEXT), {"rich_text": _words(rng), "caption": _words(rng), "language": "x"},
                               has_children=nested)
            children[parent].append(block)
            if nested:
                fill(block_id, depth + 1)

    fill("page", 0)
    return children


@pytest.mark.parametrize("seed", range(60))
async def test_no_title_of_another_page_is_in_a_copy(seed: int) -> None:
    from types import SimpleNamespace

    rng = random.Random(f"titles-{seed}")
    tree = _tree(rng)
    comments = {b["id"]: [{"id": f"c-{b['id']}", "discussion_id": "d", "last_edited_time": _EDITED, "rich_text": _words(rng)}]
                for blocks in tree.values() for b in blocks if rng.random() < 0.3}
    stored = {n: SimpleNamespace(id=f"r-{n}", record_name=_SECRET, is_placeholder=n == "stub") for n in ("stored", "stub")}
    connector = _reader(_Workspace(tree, comments), stored=stored)
    connector._convert_image_blocks_to_base64 = AsyncMock()
    assert _SECRET not in json.dumps(await _streamed(connector))
    connector.data_entities_processor.on_new_records.assert_not_awaited()

    files, _ = await connector._fetch_page_attachments_and_comments("page")
    assert _SECRET not in repr(files)

    prop = {"type": "title", "title": _words(rng)}
    for kind, obj in (("page", {"properties": {"N": prop}}), ("data_source", {"title": _words(rng), "properties": {}})):
        record = await connector._transform_to_webpage_record({"id": "x", "parent": {"type": "workspace"}, **obj}, kind)
        assert _SECRET not in record.record_name


async def test_a_table_and_a_row_show_no_relation_rollup_or_formula() -> None:
    notion = _Workspace({"page": []})
    columns = {"N": {"id": "t", "type": "title", "title": [_mention("page")]},
               "R": {"id": "r", "type": "relation", "relation": [{"id": "elsewhere"}]},
               "U": {"id": "u", "type": "rollup", "rollup": {"type": "array", "array": [{"type": "title", "title": [_typed(_SECRET)]}]}},
               "F": {"id": "f", "type": "formula", "formula": {"type": "string", "string": _SECRET}},
               "X": {"id": "x", "type": "rich_text", "rich_text": [_mention("page"), _typed(_SECRET)]}}
    notion.api.retrieve_page = AsyncMock(return_value=_ok(
        {"id": "page", "parent": {"type": "data_source_id", "data_source_id": "ds"}, "properties": columns}))
    assert _SECRET not in json.dumps(await _streamed(_reader(notion)))
    notion.api.retrieve_data_source_by_id = AsyncMock(return_value=_ok(
        {"title": [_mention("page")], "properties": {k: {**v, "name": k, "description": None} for k, v in columns.items()}}))
    connector = _reader(notion)
    parsed = await connector._fetch_data_source_as_blocks("ds", NotionBlockParser(connector.logger, connector.config_service))
    assert _SECRET not in parsed.model_dump_json()


@pytest.mark.parametrize("synced_from", [{"type": "block_id", "block_id": "orig"}, {"block_id": "orig"}], ids=["typed", "as in Notion's example"])
@pytest.mark.parametrize("nested", [False, True])
async def test_a_copy_of_a_synced_block_is_read_as_empty(synced_from: dict, nested: bool) -> None:
    """Its text is another page's; Notion's own example of a copy names no type."""
    copy = _block("copy", "synced_block", {"synced_from": synced_from}, has_children=True)
    theirs = [_block("theirs", "paragraph", {"rich_text": [_typed(_SECRET)]})]
    top = [_block("t", "toggle", {"rich_text": [_typed("Toggle")]}, has_children=True)] if nested else [copy]
    notion = _Workspace({"page": top, "t": [copy], "copy": theirs, "orig": theirs})
    assert _SECRET not in json.dumps(await _streamed(_reader(notion)))
