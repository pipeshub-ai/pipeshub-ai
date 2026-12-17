"""The verifier's reads of an indexed record: its graph node and its stored blocks, for one org."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.modules.citation_verifier.verifier import RecordState, SourceBlock
from app.utils.citation_fields import block_hash

if TYPE_CHECKING:
    from app.modules.artifacts.reader import RecordArtifactReader
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


class StoredContentMissing(Exception):
    """A record the graph says is indexed has no stored content: unread, not empty."""


def _text(block: dict[str, Any]) -> str | None:
    """A block's own words, as the answer path cites them (text: `data`; code: `data["text"]`)."""
    data = block.get("data")
    if block.get("type") == "code" and isinstance(data, dict):
        data = data.get("text")
    return data if isinstance(data, str) else None


class GraphRecordSource:
    """`RecordSource` over `IGraphDBProvider` and the record artifact reader. Call under `org_context.for_org`."""

    def __init__(self, graph: IGraphDBProvider, reader: RecordArtifactReader, org_id: str) -> None:
        self._graph = graph
        self._reader = reader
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

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        virtual_id = self._virtual_ids.get(record_id)
        stored = await self._reader.read_record(virtual_id, self._org_id) if virtual_id else None
        if not stored:
            raise StoredContentMissing
        containers = stored.get("block_containers") or {}
        return [
            SourceBlock(
                id=block["id"], type=str(block.get("type") or ""), hash=block_hash(block.get("content_hash")),
                text=_text(block),
            )
            for block in (containers.get("blocks") or [])
            if isinstance(block, dict) and isinstance(block.get("id"), str)
        ]
