"""The verifier's reads of an indexed record: its graph node, its block index and its stored blocks, for one org."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.modules.citation_verifier.verifier import (
    ContentUnavailable,
    RecordState,
    SourceBlock,
)
from app.utils.citation_fields import block_hash

if TYPE_CHECKING:
    from app.modules.artifacts.reader import RecordArtifactReader
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# `BlobStorage.get_reconciliation_metadata(vrid, org, raise_on_error=True)`: None when the record has none.
MetadataReader = Callable[[str, str], Awaitable[dict[str, Any] | None]]


def _text(block: dict[str, Any]) -> str | None:
    """A block's own words, as the answer path cites them (text: `data`; code: `data["text"]`)."""
    data = block.get("data")
    if block.get("type") == "code" and isinstance(data, dict):
        data = data.get("text")
    return data if isinstance(data, str) else None


class GraphRecordSource:
    """`RecordSource` over `IGraphDBProvider`, the record artifact reader and the reconciliation metadata. Call under
    `org_context.for_org`, and `state` before the other reads of a record (they need its virtual record id)."""

    def __init__(
        self, graph: IGraphDBProvider, reader: RecordArtifactReader, org_id: str, *, metadata: MetadataReader | None = None,
    ) -> None:
        self._graph = graph
        self._reader = reader
        self._metadata = metadata
        self._org_id = org_id
        self._virtual_ids: dict[str, str | None] = {}

    async def state(self, record_id: str) -> RecordState | None:
        node = await self._graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        # Neo4j and ArangoDB do not scope a read by the bound org: another org's record is not this org's.
        if not node or org_of(node) != self._org_id:
            return None
        virtual_id = node.get("virtualRecordId")
        self._virtual_ids[record_id] = virtual_id
        ids = (record_id, virtual_id, node.get("externalRecordId"))
        return RecordState(
            indexing_status=node.get("indexingStatus"),
            deleted=bool(node.get("isDeleted")),
            revision=node.get("externalRevisionId"),
            connector=node.get("connectorName"),
            placeholders=frozenset(i for i in ids if isinstance(i, str) and i),
        )

    async def block_hashes(self, record_id: str) -> dict[str, str | None] | None:
        virtual_id = self._virtual_ids.get(record_id)
        if self._metadata is None or not virtual_id:
            return None
        metadata = await self._metadata(virtual_id, self._org_id)
        hashes = metadata.get("hash_to_block_ids") if isinstance(metadata, dict) else None
        if not isinstance(hashes, dict):
            return None
        return {
            block_id: block_hash(content_hash)
            for content_hash, block_ids in hashes.items() if isinstance(block_ids, list)
            for block_id in block_ids if isinstance(block_id, str)
        }

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        virtual_id = self._virtual_ids.get(record_id)
        stored = await self._reader.read_record(virtual_id, self._org_id) if virtual_id else None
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
            )
            for block in containers["blocks"]
            if isinstance(block, dict) and isinstance(block.get("id"), str)
        ]
