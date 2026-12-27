"""``{"attached_to": {"ids": [record ids]}}``: the files those records carry. See ``docs/record-query.md``
(``attached_to``)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from app.config.constants.arangodb import RecordRelations
from app.models.entities import ATTACHMENT_CARRIER_TYPES, RecordType
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.extensions import (
    ConditionNotRunnable,
    RecordQueryExtension,
    Resolution,
    ResolveContext,
    Walk,
    WalkSummary,
)
from app.modules.retrieval.record_query.inside import named_roots, plural

logger = logging.getLogger(__name__)


class AttachedToValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str] = Field(min_length=1)


@dataclass(frozen=True)
class AttachmentNote:
    names: tuple[str, ...]


_CARRIERS = frozenset(t.value for t in ATTACHMENT_CARRIER_TYPES)
# What an attachment is: the sync stores every attached file as a file record.
_ATTACHED_TYPES = frozenset({RecordType.FILE.value})
# A folder synced under a page is the page's child (``PARENT_CHILD``), so only the attachment edge names a file it carries.
_ATTACHED_BY = (RecordRelations.ATTACHMENT.value,)


class AttachedTo:
    """``{"attached_to": {"ids": [record ids]}}``: the files those records carry (a ticket's, page's, mail's or
    message's attachments). A walk one level down entering files alone: a carrier holds files only as attachments, so
    its sub-items and comments are never counted. A folder carries no attachments: ``inside`` lists what it holds."""

    name = "attached_to"
    model = AttachedToValue
    description = '{"attached_to": {"ids": [record ids]}} (files attached to a ticket, page or mail)'

    async def resolve(self, value: AttachedToValue, ctx: ResolveContext) -> Resolution:
        ids = list(dict.fromkeys(value.ids))
        rows = await ctx.read_rows(ids)
        by_id = {str(r.get("_key")): r for r in rows}
        roots = [by_id[i] for i in ids if i in by_id]
        if not roots:
            logger.debug("record query id=%s attached_to: no readable root", ctx.query_id)
            return Resolution()
        if other := sorted({str(r.get("recordType") or "") for r in roots} - _CARRIERS):
            raise ConditionNotRunnable(policy.NOT_A_CARRIER_MSG.format(record_type=other[0]))
        keys = tuple(str(r["_key"]) for r in roots)
        logger.debug("record query id=%s attached_to: roots=%d", ctx.query_id, len(keys))
        note = AttachmentNote(tuple(str(r.get("recordName") or r["_key"]) for r in roots))
        return Resolution(walk=Walk(keys, _ATTACHED_TYPES, 1, relations=_ATTACHED_BY), note=note)

    def record_ids(self, value: AttachedToValue) -> list[str]:
        return list(dict.fromkeys(value.ids))

    def with_record_ids(self, value: AttachedToValue, ids: list[str]) -> AttachedToValue:
        return value.model_copy(update={"ids": ids})

    def summary(self, value: AttachedToValue, resolution: Resolution, walk: WalkSummary | None) -> str | None:
        if not isinstance(resolution.note, AttachmentNote) or walk is None:
            return None
        line = f"Attached to {named_roots(resolution.note.names)}: {plural(walk.items, 'file')} found"
        return line + ("; approximate: the walk stopped at its limit." if walk.approximate else ".")


ATTACHED_TO = RecordQueryExtension(conditions=(AttachedTo(),))

__all__ = ["ATTACHED_TO", "AttachedTo", "AttachedToValue"]
