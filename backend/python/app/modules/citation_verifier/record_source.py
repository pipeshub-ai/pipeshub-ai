"""The verifier's reads of an indexed record: its graph node and its stored blocks, for one org."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.modules.citation_verifier.verifier import (
    ContentMoved,
    ContentUnavailable,
    RecordState,
    SourceBlock,
)
from app.utils.citation_fields import block_hash

if TYPE_CHECKING:
    from app.modules.artifacts.reader import RecordArtifactReader
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

def _text(block: dict[str, Any]) -> str | None:
    """A block's own words, as the answer path cites them (text: `data`; code: `data["text"]`)."""
    data = block.get("data")
    if block.get("type") == "code" and isinstance(data, dict):
        data = data.get("text")
    return data if isinstance(data, str) else None


def _basis(node: dict[str, Any]) -> tuple[object, ...]:
    """What a record's stored blocks are of, as its graph node says: an index run or a sync moves one of these."""
    return (
        node.get("indexingStatus"), bool(node.get("isDeleted")), node.get("externalRevisionId"),
        node.get("virtualRecordId"), node.get("contentRev") or None,
    )


class GraphRecordSource:
    """`RecordSource` over `IGraphDBProvider` and the record artifact reader. Call under `org_context.for_org`, and
    `state` before `blocks` (it needs the record's virtual record id)."""

    def __init__(self, graph: IGraphDBProvider, reader: RecordArtifactReader, org_id: str) -> None:
        self._graph = graph
        self._reader = reader
        self._org_id = org_id
        self._bases: dict[str, tuple[object, ...]] = {}

    async def state(self, record_id: str) -> RecordState | None:
        node = await self._graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        # Neo4j and ArangoDB do not scope a read by the bound org: another org's record is not this org's.
        if not node or org_of(node) != self._org_id:
            return None
        virtual_id = node.get("virtualRecordId")
        self._bases[record_id] = _basis(node)
        ids = (record_id, virtual_id, node.get("externalRecordId"))
        return RecordState(
            indexing_status=node.get("indexingStatus"),
            deleted=bool(node.get("isDeleted")),
            revision=node.get("externalRevisionId"),
            connector=node.get("connectorName"),
            placeholders=frozenset(i for i in ids if isinstance(i, str) and i),
        )

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        """The blocks stored under the virtual record id the state named, only while they are still the content that
        state describes. Storage and the graph are written apart (an index run stores its blocks before the graph
        says COMPLETED at the new revision), so the blocks are bound after they are read: the graph node must be as
        `state` read it, and the stored record of the revision it names. Else `ContentMoved`: check again later."""
        basis = self._bases.get(record_id)
        virtual_id = basis[3] if basis else None
        if not isinstance(virtual_id, str) or not virtual_id:
            raise ContentUnavailable
        stored = await self._reader.read_record(virtual_id, self._org_id)
        mappings, now = await asyncio.gather(
            self._reader.lookup_many([virtual_id]),
            self._graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True),
        )
        # A mapping written before stored revisions were recorded names none; the graph re-read still binds it.
        stored_rev = (mappings.get(virtual_id) or {}).get("storedRev")
        if not now or org_of(now) != self._org_id or _basis(now) != basis or (stored_rev and stored_rev != basis[4]):
            raise ContentMoved
        containers = stored.get("block_containers") if isinstance(stored, dict) else None
        # A read of another shape (a head, a format this version cannot parse) is unread, not an empty record.
        if not isinstance(containers, dict) or not isinstance(containers.get("blocks"), list):
            raise ContentUnavailable
        groups = containers.get("block_groups")
        # A block group (a table, a container) is citable by id and hash; its words are its children's.
        return [
            SourceBlock(id=group["id"], type="group", hash=block_hash(group.get("content_hash")), text=None)
            for group in (groups if isinstance(groups, list) else [])
            if isinstance(group, dict) and isinstance(group.get("id"), str)
        ] + [
            SourceBlock(
                id=block["id"], type=str(block.get("type") or ""), hash=block_hash(block.get("content_hash")),
                text=_text(block),
                index=block.get("index") if type(block.get("index")) is int else None,
            )
            for block in containers["blocks"]
            if isinstance(block, dict) and isinstance(block.get("id"), str)
        ]
