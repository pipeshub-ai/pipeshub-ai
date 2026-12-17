"""``{"inside": {"id": record id, "depth": 1-8}}``: the records within a
folder or page, at any depth up to ``depth``.

Folders, document libraries and page trees are stored as PARENT_CHILD edges
between records (Drive, OneDrive and SharePoint folders, Confluence and
Notion page trees, knowledge-base folders, a mail's attachments). The
condition names one such record and counts what lies within it, so "how many
PDFs are in the Contracts folder" is one find_records call.

Only content enters the walk: files, folders, pages, lists and code files.
A comment, message, ticket or any other record below a page is not inside
it, and the walk does not go through one. The root is read through the
access check, and the engine prunes the walk at every record the user cannot
open: a root they cannot open reads as an id that names nothing, and a
sub-folder they cannot open hides what lies within it.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field

from app.models.entities import RecordType
from app.modules.retrieval.record_query.extensions import (
    MAX_WALK_DEPTH,
    RecordQueryExtension,
    Resolution,
    ResolveContext,
    Walk,
    WalkSummary,
)

logger = logging.getLogger(__name__)

CONTENT_RECORD_TYPES = frozenset(t.value for t in (
    RecordType.FILE, RecordType.WEBPAGE, RecordType.LINK, RecordType.CODE_FILE, RecordType.DATABASE,
    RecordType.DATASOURCE, RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST, RecordType.SHAREPOINT_PAGE,
    RecordType.SHAREPOINT_LIST, RecordType.SHAREPOINT_LIST_ITEM, RecordType.SHAREPOINT_DOCUMENT_LIBRARY,
))


class InsideValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    depth: int = Field(default=MAX_WALK_DEPTH, ge=1, le=MAX_WALK_DEPTH)


class Inside:
    name = "inside"
    model = InsideValue
    description = ('{"inside": {"id": folder or page record id, "depth": 1-8}} (files, folders and pages '
                   "within it; depth 1 is directly inside)")

    async def resolve(self, value: InsideValue, ctx: ResolveContext) -> Resolution:
        rows = await ctx.read_rows([value.id])
        root = next((r for r in rows if str(r.get("_key")) == value.id), None)
        if root is None:
            logger.debug("record query id=%s inside: no readable root", ctx.query_id)
            return Resolution()
        logger.debug("record query id=%s inside: root type=%s depth=%d", ctx.query_id,
                     root.get("recordType"), value.depth)
        return Resolution(walk=Walk((value.id,), CONTENT_RECORD_TYPES, value.depth),
                          note=str(root.get("recordName") or value.id))

    def record_ids(self, value: InsideValue) -> list[str]:
        return [value.id]

    def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
        return value.model_copy(update={"id": ids[0]})

    def summary(self, value: InsideValue, resolution: Resolution, walk: WalkSummary | None) -> str | None:
        if walk is None or resolution.note is None:
            return None
        parts = [f"Inside {resolution.note}: {walk.items} {'record' if walk.items == 1 else 'records'}"
                 f" found, {walk.levels} {'level' if walk.levels == 1 else 'levels'} down"]
        if walk.deeper:
            parts.append(f"content more than {walk.depth} {'level' if walk.depth == 1 else 'levels'} down is not counted")
        if walk.approximate:
            parts.append("approximate: the walk stopped at its limit")
        return "; ".join(parts) + " (comments, messages and tickets are not content and are not counted)."


INSIDE = RecordQueryExtension(conditions=(Inside(),))

__all__ = ["CONTENT_RECORD_TYPES", "INSIDE", "Inside", "InsideValue"]
