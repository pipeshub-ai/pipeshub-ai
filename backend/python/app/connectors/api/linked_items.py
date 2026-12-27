"""The items a record's content links to, as the reader may see them.

Connectors answer ``stream_record`` with the record's blocks as JSON, and a block names the records linked to it (files,
sub-pages, related items). A person, or a tool working for one, gets that answer with only the links they can open.
Indexing reads it as the connector built it.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any, Protocol

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from app.config.constants.arangodb import Connectors, MimeTypes
from app.config.constants.http_status_code import HttpStatusCode
from app.models.blocks import (
    BlockGroupChildren,
    BlockSubType,
    BlockType,
    GroupSubType,
    GroupType,
)
from app.models.entities import Record, RecordType
from app.utils.logger import create_logger
from app.utils.user_messages import action_failed

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

logger = create_logger("connector_service")

_Json = dict[str, Any]


class OpenIds(Protocol):
    async def __call__(self, ids: set[str]) -> set[str]:
        """Of the record ids, those the reader can open."""

    async def source_ids(self, ids: set[str]) -> dict[str, str]:
        """Each record's id at its source; a record that is not there is left out."""


_JSON_TYPES = frozenset({MimeTypes.BLOCKS.value, "application/octet-stream", "application/json"})
_NOTION = (Connectors.NOTION, Connectors.NOTION_PERSONAL)
# What Notion's table rows put between the cells in their text.
_CELL_DELIMITER = "\u200B|\u200B"


async def with_openable_links(
    response: Response | StreamingResponse | None, record: Record, open_ids: OpenIds,
) -> Response | StreamingResponse | None:
    """``response``, its blocks naming only the linked items ``open_ids`` admits. Anything but blocks is returned as it is.

    One question for all the links, and one for the pages of a table's rows. When either cannot be answered nothing is
    served: its error is the answer.
    """
    if not _holds_blocks(response, record):
        return response
    body = await _read(response)
    if not body:
        return _with_body(response, body)
    try:
        container = await asyncio.to_thread(_parse, body)
    except ValueError as exc:
        logger.error("The blocks of record %s could not be read: %s", record.id, type(exc).__name__)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("open this file"),
        ) from exc
    named = _linked_ids(container)
    opened = await open_ids(named) if named else set()
    row_pages = {links[0].get("child_id") for item in _items(container) if _is_page_row(item) and (links := _links(item))} & opened
    source_ids = await open_ids.source_ids(row_pages) if row_pages else {}
    return _with_body(response, await asyncio.to_thread(_rewritten, container, opened, source_ids, body))


def _holds_blocks(response: object, record: Record) -> bool:
    if not isinstance(response, Response):  # a StreamingResponse is one
        return False
    media = (response.media_type or response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if media == MimeTypes.BLOCKS.value:
        return True
    # Notion sends its blocks as application/octet-stream.
    return media in _JSON_TYPES and (
        record.mime_type == MimeTypes.BLOCKS.value
        or (record.connector_name in _NOTION and record.record_type != RecordType.FILE)
    )


async def _read(response: Response | StreamingResponse) -> bytes:
    if not isinstance(response, StreamingResponse):
        return bytes(response.body)
    chunks = [chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk) async for chunk in response.body_iterator]
    return b"".join(chunks)


def _with_body(response: Response | StreamingResponse, body: bytes) -> Response | StreamingResponse:
    """``response`` with ``body`` in place of its own; status, other headers and background task stay."""

    async def once() -> Any:  # noqa: ANN401
        yield body

    if isinstance(response, StreamingResponse):
        response.body_iterator = once()
        if "content-length" in response.headers:
            response.headers["content-length"] = str(len(body))
    elif body != response.body:
        response.body = body
        response.headers["content-length"] = str(len(body))
    return response


def _parse(body: bytes) -> _Json:
    container = json.loads(body)
    if not isinstance(container, dict):
        raise ValueError("not a blocks container")
    for key in ("blocks", "block_groups"):
        items = container.get(key)
        if items is not None and not (isinstance(items, list) and all(isinstance(item, dict) for item in items)):
            raise ValueError("not a blocks container")
    return container


def _rewritten(container: _Json, opened: set[str], source_ids: dict[str, str], body: bytes) -> bytes:
    return json.dumps(container).encode("utf-8") if _keep_open_links(container, opened, source_ids) else body


# --------------------------------------------------------------------------- which records the blocks name


def _items(container: _Json) -> Iterator[_Json]:
    yield from container.get("blocks") or []
    yield from container.get("block_groups") or []


def _link_holders(item: _Json) -> list[_Json]:
    row = item.get("table_row_metadata")
    return [holder for holder in (item, row) if isinstance(holder, dict) and holder.get("children_records")]


def _links(item: _Json) -> list[_Json]:
    return [link for holder in _link_holders(item) for link in holder["children_records"]]


def _attachment_holders(item: _Json) -> list[_Json]:
    """The comments on an item, and an item that is a comment itself (its ``data`` holds the comment)."""
    comments = [comment for thread in item.get("comments") or [] for comment in thread or []]
    if item.get("sub_type") == GroupSubType.COMMENT.value:
        comments.append(item.get("data"))
    return [comment for comment in comments if isinstance(comment, dict) and comment.get("attachments")]


def _linked_ids(container: _Json) -> set[str]:
    ids = {
        link.get(key)
        for item in _items(container)
        for links, key in (
            (_links(item), "child_id"),
            ([a for holder in _attachment_holders(item) for a in holder["attachments"]], "id"),
        )
        for link in links
    }
    return {i for i in ids if isinstance(i, str) and i}


# --------------------------------------------------------------------------- the blocks without the closed ones


def _keep_open_links(container: _Json, opened: set[str], source_ids: dict[str, str]) -> bool:
    """Drop every link that is not in ``opened``, with its name where the block repeats it. True when anything changed."""
    changed = False
    gone_blocks: set[int] = set()
    gone_groups: set[int] = set()
    tables: set[int] = set()
    for key, gone in (("blocks", gone_blocks), ("block_groups", gone_groups)):
        for position, item in enumerate(container.get(key) or []):
            if _stands_for_closed(item, opened, source_ids):
                gone.add(position)
            elif not _clean(item, opened):
                continue
            changed = True
            if item.get("type") == BlockType.TABLE_ROW.value and isinstance(item.get("parent_index"), int):
                tables.add(item["parent_index"])
    for position, group in enumerate(container.get("block_groups") or []):
        # The whole table once more as text: its rows say the same.
        if position in tables and group.get("type") == GroupType.TABLE.value and isinstance(group.get("data"), dict):
            if group["data"].get("table_markdown"):
                group["data"]["table_markdown"] = ""
            group.pop("content_hash", None)
    if gone_blocks or gone_groups:
        _remove(container, gone_blocks, gone_groups)
    return changed


def _stands_for_closed(item: _Json, opened: set[str], source_ids: dict[str, str]) -> bool:
    """Whether the item is nothing but a closed record: a reference to one, or a table row that is a page of its own."""
    links = _links(item)
    if item.get("sub_type") in (BlockSubType.CHILD_RECORD.value, GroupSubType.CHILD_RECORD.value):
        return all(link.get("child_id") not in opened for link in links)
    if page_id := _row(item).get("page_id"):
        # The row's own page is its first link, before the pages it relates to. A row whose page was not found when it was
        # built starts with one of those instead: nobody can be said to open it.
        own = links[0].get("child_id") if links else None
        return own not in opened or source_ids.get(own) != page_id
    return False


def _row(item: _Json) -> _Json:
    data = item.get("data")
    if item.get("type") != BlockType.TABLE_ROW.value or not isinstance(data, dict) or not isinstance(data.get("row"), str):
        return {}
    try:
        row = json.loads(data["row"])
    except ValueError:
        return {}
    return row if isinstance(row, dict) else {}


def _is_page_row(item: _Json) -> bool:
    return bool(_row(item).get("page_id"))


def _clean(item: _Json, opened: set[str]) -> bool:
    changed = False
    for holder in _attachment_holders(item):
        kept = [a for a in holder["attachments"] if a.get("id") in opened]
        if len(kept) != len(holder["attachments"]):
            holder["attachments"] = kept or None
            changed = True
    links = _links(item)
    kept_links = [link for link in links if link.get("child_id") in opened]
    if len(kept_links) != len(links):
        closed = [link for link in links if link.get("child_id") not in opened]
        for holder in _link_holders(item):
            holder["children_records"] = [
                link for link in holder["children_records"] if link.get("child_id") in opened
            ] or None
        _clean_text(item, links, kept_links, [link["child_name"] for link in closed if link.get("child_name")])
        changed = True
    if changed:
        item.pop("content_hash", None)
    return changed


def _clean_text(item: _Json, links: list[_Json], kept: list[_Json], names: list[str]) -> None:
    data = item.get("data")
    if item.get("sub_type") == BlockSubType.CHILD_RECORD.value:
        # Built from the links when the text is only their names: an open one may share a closed one's name.
        listed, left = (", ".join(link["child_name"] for link in some if link.get("child_name")) for some in (links, kept))
        for key in ("data", "source_name"):
            if isinstance(item.get(key), str):
                item[key] = left if item[key] == listed else _without_names(item[key], names)
    elif isinstance(data, str):
        item["data"] = data.replace(_attachments_line(links), _attachments_line(kept))
    elif isinstance(data, dict) and isinstance(data.get("cells"), list):
        cells = [_without_names(cell, names) if isinstance(cell, str) else cell for cell in data["cells"]]
        if cells != data["cells"]:
            data["cells"] = cells
            data["row_natural_language_text"] = _CELL_DELIMITER.join(str(cell) for cell in cells)
            data["row"] = json.dumps({**_row(item), "cells": cells})


def _attachments_line(links: list[_Json]) -> str:
    """The line a Slack message block ends its text with, for these links."""
    if not links:
        return ""
    parts = [f"{link.get('child_name') or 'attachment'} (record_id: {link.get('child_id')})" for link in links]
    return f"\n\nAttachments: {', '.join(parts)}"


def _without_names(text: str, names: Iterable[str]) -> str:
    """``text``, a list of names joined with ", ", without ``names``."""
    left = text
    for name in sorted(set(names), key=len, reverse=True):
        if name not in left:
            continue
        left = re.sub(rf"(?:\A|(?<=, )){re.escape(name)}(?:, |\Z)", "", left)
    return left if left == text else left.removesuffix(", ")


def _remove(container: _Json, gone_blocks: set[int], gone_groups: set[int]) -> None:
    """Take the items at these positions out. Blocks refer to each other by position, so every reference is moved."""
    blocks, groups = container.get("blocks") or [], container.get("block_groups") or []
    # What lies under a removed item goes with it.
    grew = True
    while grew:
        under_groups = {i for i, g in enumerate(groups) if g.get("parent_index") in gone_groups} - gone_groups
        gone_groups |= under_groups
        under_blocks = {
            i for i, b in enumerate(blocks)
            if b.get("parent_index") in gone_groups or b.get("parent_block_index") in gone_blocks
        } - gone_blocks
        gone_blocks |= under_blocks
        grew = bool(under_groups or under_blocks)

    _renumber_rows(blocks, groups, gone_blocks)
    new_block = {old: new for new, old in enumerate(i for i in range(len(blocks)) if i not in gone_blocks)}
    new_group = {old: new for new, old in enumerate(i for i in range(len(groups)) if i not in gone_groups)}
    for items, new_place in ((blocks, new_block), (groups, new_group)):
        for old, new in new_place.items():
            item = items[old]
            item["index"] = new
            for key, moved in (("parent_index", new_group), ("parent_block_index", new_block)):
                if item.get(key) is not None:
                    item[key] = moved.get(item[key])
            children = item.get("children")
            if isinstance(children, dict):
                item["children"] = BlockGroupChildren.from_indices(
                    _moved(children.get("block_ranges"), new_block), _moved(children.get("block_group_ranges"), new_group),
                ).model_dump()
    container["blocks"] = [blocks[old] for old in new_block]
    container["block_groups"] = [groups[old] for old in new_group]


def _moved(ranges: list[_Json] | None, new_place: dict[int, int]) -> list[int]:
    return [new_place[i] for r in ranges or [] for i in range(r["start"], r["end"] + 1) if i in new_place]


def _renumber_rows(blocks: list[_Json], groups: list[_Json], gone: set[int]) -> None:
    """Row numbers and the table's size, as if the removed rows had not been there."""
    removed: dict[int, int] = {}
    for position, block in enumerate(blocks):
        table = block.get("parent_index")
        if block.get("type") != BlockType.TABLE_ROW.value or not isinstance(table, int):
            continue
        if position in gone:
            removed[table] = removed.get(table, 0) + 1
            continue
        for holder in (block.get("data"), block.get("table_row_metadata")):
            if removed.get(table) and isinstance(holder, dict) and isinstance(holder.get("row_number"), int):
                holder["row_number"] -= removed[table]
    for table, count in removed.items():
        size = groups[table].get("table_metadata") if table < len(groups) else None
        if not isinstance(size, dict) or not isinstance(size.get("num_of_rows"), int):
            continue
        size["num_of_rows"] -= count
        if isinstance(size.get("num_of_cells"), int) and isinstance(size.get("num_of_cols"), int):
            size["num_of_cells"] = size["num_of_rows"] * size["num_of_cols"]
