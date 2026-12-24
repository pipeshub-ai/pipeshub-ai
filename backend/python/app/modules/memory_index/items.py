"""What the memory index holds: the points of each memory item, keyed by its partition (MEM-V2 V1.3, design 3.4 and 3.9).

The authority (memory's own rows, in Node's stores) decides what exists; a point is a projection of one span of one item
at one version, written under one epoch of the collection. An item has one or more spans (OW-17: a part and passages of
it), so readers group points by ``partId``. Nothing here decides who may read an item: the serve gate does.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from harness_core.contracts.canonical_json import canonical_sha256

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
    ``said_at_ms`` is when the part was said, epoch milliseconds UTC. ``spans`` are the ``[start, end)`` character ranges of
    ``canonical_line`` that get a point each (they may overlap); none means one span over the whole line.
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
    said_at_ms: int = field(kw_only=True)
    spans: tuple[tuple[int, int], ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if not self.item_id or not self.version:
            raise ValueError("a memory item has an id and a version")
        if self.kind not in ITEM_KINDS:
            raise ValueError("unknown memory item kind")
        if type(self.said_at_ms) is not int or self.said_at_ms < 0:
            raise ValueError("a memory item says when it was said, in epoch ms")
        spans = tuple(tuple(s) for s in self.spans)
        if len(set(spans)) != len(spans) or not all(
            len(s) == 2 and all(type(x) is int for x in s) and 0 <= s[0] < s[1] <= len(self.canonical_line) for s in spans
        ):
            raise ValueError("a span is a unique, non-empty [start, end) range of the canonical line")

    def point_spans(self) -> tuple[tuple[int, int], ...]:
        return tuple(tuple(s) for s in self.spans) or ((0, len(self.canonical_line)),)  # type: ignore[return-value]

    def layout(self) -> str:
        """The item's set of points at this version: a point of the item under another layout is stale."""
        return canonical_sha256([self.item_id, self.version, [list(span) for span in self.point_spans()]])[:32]


def base_point_id(org_id: str, partition: PartitionKey, item_id: str, span: tuple[int, int]) -> str:
    """A span's point id before the epoch is applied (``Fence.point_id``): one point per span of an item per epoch."""
    # A structured identity: no delimiter in an id can make two (partition, item, span) triples share a point.
    return str(uuid.uuid5(_POINT_NAMESPACE, json.dumps([org_id, partition.kind, partition.owner_id, item_id, *span])))


def payload_of(
    org_id: str, item: MemoryItem, span: tuple[int, int], fence: Fence, model: str | None, exact: ExactField, generation: int = 0,
) -> dict:
    """One span's payload. ``metadata.orgId`` on every point (stores refuse a write or delete that does not pin it)."""
    start, end = span
    text = item.canonical_line[start:end]
    metadata = {
        "orgId": org_id,
        "partitionKey": str(item.partition),
        "ownerId": item.partition.owner_id,
        "itemId": item.item_id,
        # The part the point is a span of (for every kind, the item itself): readers group and dedupe hits by it.
        "partId": item.item_id,
        "spanStart": start,
        "spanEnd": end,
        "spanCount": len(item.point_spans()),
        "itemLayout": item.layout(),
        "saidAt": item.said_at_ms,
        "itemKind": item.kind,
        "itemVersion": item.version,
        "scope": item.scope,
        "status": item.status,
        "embedEpoch": fence.token,
        # The org's projection generation the point was written under: a point of an older one (a pass that outlived an
        # org-scoped reset) is not current, and the next full pass writes it again.
        "memoryGeneration": generation,
        **exact.fields(text),
    }
    if model:
        metadata["embeddingModel"] = model
    if item.record_id:
        metadata["recordId"] = item.record_id
    if item.block_id:
        metadata["blockId"] = item.block_id
    return {"page_content": text, "metadata": metadata}
