"""``{"inside": {"id": record id, "depth": 1-8}}``: the records within a record,
at any depth up to ``depth``. See ``docs/record-query.md`` (Hierarchy).

What "within" means depends on the root:

- a folder, page or any other record outside the work family: the content
  it contains, its children and its attachments (Drive, OneDrive and
  SharePoint folders, Confluence and Notion page trees and their attached
  files, knowledge-base folders, a mail's attachments), entering only
  content: a comment, message or ticket below a page is not inside it, and
  the walk does not go through one. An attachment is one level below the
  record that carries it, and a record reached twice counts once;
- a work record (an epic, a story, a project, an iteration, a release): the
  membership its connector declared for that record type (``membership``), or
  the record-type registry's fallback when it declared none. A root with
  neither is refused rather than walked to a zero. The walk follows
  attachments too, and stays off a work record's attached files only because
  it enters work types alone and files are the only attached records.

``{"field": "parent", "in": [ids]}`` runs as this condition at depth 1, so the
two always give the same records. The roots are read through the access check,
and the engine prunes the walk at every record the user cannot open: a root
they cannot open reads as an id that names nothing, and a record they cannot
open hides what lies below it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.extensions import (
    MAX_WALK_DEPTH,
    ConditionNotRunnable,
    RecordQueryExtension,
    Resolution,
    ResolveContext,
    Walk,
    WalkSummary,
)
from app.modules.retrieval.record_query.membership import (
    Membership,
    Source,
    Verdict,
    membership_for,
)
from app.modules.retrieval.record_types import (
    CONTENT_TYPES,
    Family,
    MembershipKind,
    family_of,
    types_in,
)
from app.services.graph_db.common.record_query_rows import LINKED_PER_ROW

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.evaluate import Row

logger = logging.getLogger(__name__)

CONTENT_RECORD_TYPES = CONTENT_TYPES
# Root names a summary lists before it says how many more.
_NAMED_ROOTS = 3


class InsideValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    depth: int = Field(default=MAX_WALK_DEPTH, ge=1, le=MAX_WALK_DEPTH)
    # The other roots of a ``parent in [ids]`` condition, which runs as this one; never offered to the model.
    more_ids: list[str] = Field(default_factory=list, exclude=True)

    def root_ids(self) -> list[str]:
        return list(dict.fromkeys([self.id, *self.more_ids]))


@dataclass(frozen=True)
class HierarchyNote:
    """What the summary and the zero guard need about the roots: their names, how membership was read, and, of a
    root read alone, its id and its own record links (ids only; the engine admits them before it counts any)."""

    names: tuple[str, ...]
    content: bool
    kind: MembershipKind
    link_root: str = ""
    link_ids: tuple[str, ...] = ()
    links_complete: bool = True


def _work_root(row: Row) -> bool:
    return family_of(row.get("recordType")) is Family.WORK


async def _verdicts(roots: list[Row], ctx: ResolveContext) -> list[Verdict]:
    connector_ids = sorted({str(r.get("connectorId") or "") for r in roots})
    declared = await ctx.declarations(connector_ids) if ctx.declarations is not None else {}
    out = []
    for root in roots:
        verdict = membership_for(root.get("recordType"), declared.get(str(root.get("connectorId") or "")))
        if verdict is None:
            raise ConditionNotRunnable(policy.UNDECLARED_ROOT_MSG.format(record_type=root.get("recordType")))
        out.append(verdict)
    return out


def _walk_for(membership: Membership, roots: tuple[str, ...], depth: int) -> Walk:
    work = types_in(Family.WORK)
    if membership.kind is MembershipKind.LINK:
        return Walk(roots, work, depth, link_relations=(str(membership.relation),),
                    link_direction=membership.direction.value, root_children=False)
    return Walk(roots, work, depth)


async def resolve_hierarchy(roots: list[Row], depth: int, ctx: ResolveContext) -> Resolution:
    """What lies within ``roots`` (rows the access check admitted), ``depth`` levels down."""
    ids = tuple(str(r["_key"]) for r in roots)
    names = tuple(str(r.get("recordName") or r["_key"]) for r in roots)
    links = [str(link["id"]) for link in roots[0].get("links") or []] if len(roots) == 1 else []
    note_links = {"link_root": ids[0], "link_ids": tuple(dict.fromkeys(links)),
                  "links_complete": len(links) < LINKED_PER_ROW}
    work = [_work_root(r) for r in roots]
    if any(work) and not all(work):
        raise ConditionNotRunnable(policy.MIXED_MEMBERSHIP_MSG)
    if not any(work):
        note = HierarchyNote(names, content=True, kind=MembershipKind.PARENT_CHILD, **note_links)
        return Resolution(walk=Walk(ids, CONTENT_RECORD_TYPES, depth), note=note)
    verdicts = await _verdicts(roots, ctx)
    if len({v.membership for v in verdicts}) > 1:
        raise ConditionNotRunnable(policy.MIXED_MEMBERSHIP_MSG)
    membership = verdicts[0].membership
    qualifier, when_empty = None, False
    if any(v.stale for v in verdicts):
        qualifier = policy.STALE_MEMBERSHIP
    elif any(v.source is Source.FALLBACK for v in verdicts):
        qualifier, when_empty = policy.UNDECLARED_ZERO, True
    note = HierarchyNote(names, content=False, kind=membership.kind, **note_links)
    logger.debug("record query id=%s inside: roots=%d kind=%s depth=%d declared=%d stale=%s", ctx.query_id,
                 len(roots), membership.kind.value, depth, sum(v.source is Source.DECLARED for v in verdicts),
                 qualifier == policy.STALE_MEMBERSHIP)
    if membership.kind is MembershipKind.PROPERTY:
        # Imported here: the query model imports the extension registry, which loads this module.
        from app.modules.retrieval.record_query.model import FieldCondition

        external = [str(r["externalRecordId"]) for r in roots if r.get("externalRecordId")]
        if not external:
            return Resolution(note=note)
        condition = FieldCondition.model_validate({"field": membership.field, "in": external})
        return Resolution(conditions=(condition,), note=note, qualifier=qualifier)
    return Resolution(walk=_walk_for(membership, ids, depth), note=note, qualifier=qualifier, when_empty=when_empty)


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def named_roots(names: tuple[str, ...]) -> str:
    shown = ", ".join(names[:_NAMED_ROOTS])
    return shown if len(names) <= _NAMED_ROOTS else f"{shown} and {len(names) - _NAMED_ROOTS} more"


class Inside:
    name = "inside"
    model = InsideValue
    description = ('{"inside": {"id": record id, "depth": 1-8}} (what lies within a folder, page, epic or story; '
                   "depth 1 is directly inside)")

    async def resolve(self, value: InsideValue, ctx: ResolveContext) -> Resolution:
        ids = value.root_ids()
        rows = await ctx.read_rows(ids)
        by_id = {str(r.get("_key")): r for r in rows}
        roots = [by_id[i] for i in ids if i in by_id]
        if not roots:
            logger.debug("record query id=%s inside: no readable root", ctx.query_id)
            return Resolution()
        return await resolve_hierarchy(roots, value.depth, ctx)

    def record_ids(self, value: InsideValue) -> list[str]:
        return value.root_ids()

    def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
        return value.model_copy(update={"id": ids[0], "more_ids": ids[1:]})

    def summary(self, value: InsideValue, resolution: Resolution, walk: WalkSummary | None) -> str | None:
        note = resolution.note
        if not isinstance(note, HierarchyNote):
            return None
        if note.kind is MembershipKind.PROPERTY:
            return f"Within {named_roots(note.names)}: members are the records whose own field names it."
        if walk is None:
            return None
        if note.content:
            parts = [f"Inside {named_roots(note.names)}: {plural(walk.items, 'record')} found, "
                     f"{plural(walk.levels, 'level')} down"]
            if walk.deeper:
                parts.append(f"content more than {plural(walk.depth, 'level')} down is not counted")
        else:
            parts = [f"Within {named_roots(note.names)}: {plural(walk.items, 'sub-item')} found, "
                     f"{plural(walk.levels, 'level')} down"]
            if walk.deeper:
                parts.append(f"sub-items more than {plural(walk.depth, 'level')} down are not counted")
        if walk.approximate:
            parts.append("approximate: the walk stopped at its limit")
        if value.depth > 1:
            parts.append(policy.DEPTH_SENTENCE)
        tail = " (comments, messages and tickets are not content and are not counted)." if note.content else "."
        return "; ".join(parts) + tail


INSIDE = RecordQueryExtension(conditions=(Inside(),))

__all__ = ["CONTENT_RECORD_TYPES", "INSIDE", "HierarchyNote", "Inside", "InsideValue", "resolve_hierarchy"]
