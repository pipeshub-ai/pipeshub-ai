"""What the memory index holds: one point per memory item, keyed by its partition (MEM-V2 V1.3, design 3.4 and 3.9).

The authority (memory's own rows, in Node's stores) decides what exists; a point is a projection of one item at one
version, written under one epoch of the collection. Nothing here decides who may read an item: the serve gate does.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.modules.memory_index.exact_field import ExactField
    from app.services.vector_db.collection_epoch import Fence

PARTITION_KINDS = frozenset({"person", "team"})
ITEM_KINDS = frozenset({"part", "claim", "kept"})
_POINT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "pipeshub:memory-index-point")


class InvalidPartitionKey(ValueError):
    """A partition key that is not ``<kind>:<id>`` with a known kind."""


@dataclass(frozen=True)
class PartitionKey:
    """``person:<author>`` for a person's own entries; ``team:<id>`` for a shared group's authored entries."""

    kind: str
    owner_id: str

    def __post_init__(self) -> None:
        # The same rule as parse: a key built directly must read back from the payload (the owner sweep lists by parsing).
        if self.kind not in PARTITION_KINDS or not isinstance(self.owner_id, str) or not self.owner_id.strip() or self.owner_id != self.owner_id.strip():
            raise InvalidPartitionKey("a partition key is <person|team>:<id>")

    @classmethod
    def parse(cls, raw: object) -> PartitionKey:
        if not isinstance(raw, str):
            raise InvalidPartitionKey("a partition key is a string")
        kind, sep, owner = raw.partition(":")
        if not sep:
            raise InvalidPartitionKey("a partition key is <person|team>:<id>")
        return cls(kind, owner)

    def __str__(self) -> str:
        return f"{self.kind}:{self.owner_id}"


@dataclass(frozen=True)
class MemoryItem:
    """One item as the authority holds it now.

    ``version`` changes whenever anything projected changes (the authority's content hash of the item). ``record_id`` is
    the chat record of the conversation the item came from, ``block_id`` its block there (both absent for a kept memory
    not said in a chat). ``scope`` is rewritten by filter when the conversation moves; ``status`` is the one status enum.
    """

    item_id: str
    partition: PartitionKey
    kind: str
    version: str
    canonical_line: str
    scope: str
    status: str
    record_id: str | None = None
    block_id: str | None = None

    def __post_init__(self) -> None:
        if not self.item_id or not self.version:
            raise ValueError("a memory item has an id and a version")
        if self.kind not in ITEM_KINDS:
            raise ValueError("unknown memory item kind")


def base_point_id(org_id: str, partition: PartitionKey, item_id: str) -> str:
    """The item's point id before the epoch is applied (``Fence.point_id``): one point per item per epoch."""
    # A structured identity: no delimiter in an id can make two (partition, item) pairs share a point.
    return str(uuid.uuid5(_POINT_NAMESPACE, json.dumps([org_id, partition.kind, partition.owner_id, item_id])))


def payload_of(org_id: str, item: MemoryItem, fence: Fence, model: str | None, exact: ExactField, generation: int = 0) -> dict:
    """The point's payload. ``metadata.orgId`` on every point (stores refuse a write or delete that does not pin it)."""
    metadata = {
        "orgId": org_id,
        "partitionKey": str(item.partition),
        "ownerId": item.partition.owner_id,
        "itemId": item.item_id,
        "itemKind": item.kind,
        "itemVersion": item.version,
        "scope": item.scope,
        "status": item.status,
        "embedEpoch": fence.token,
        # The org's projection generation the point was written under: a point of an older one (a pass that outlived an
        # org-scoped reset) is not current, and the next full pass writes it again.
        "memoryGeneration": generation,
        **exact.fields(item.canonical_line),
    }
    if model:
        metadata["embeddingModel"] = model
    if item.record_id:
        metadata["recordId"] = item.record_id
    if item.block_id:
        metadata["blockId"] = item.block_id
    return {"page_content": item.canonical_line, "metadata": metadata}
