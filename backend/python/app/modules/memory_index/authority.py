"""The authority the memory index projects: memory's own rows (Node's stores), read fresh from the primary.

Every read is a fresh primary read: the projector decides deletes from it, so a cached or replica answer could keep an
erased item. A read that fails raises; it is never read as "absent" (an outage is not an absence).

``seq`` is the partition's change sequence: it grows with every change to an item of the partition (write, edit,
status change, move, tombstone). A projection watermark at ``seq`` means every change up to it is in the index.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.memory_index.items import MemoryItem, PartitionKey


@dataclass(frozen=True)
class ChangeFeed:
    """The items changed after a watermark (tombstones included), and the partition's ``seq`` the answer is as of."""

    seq: int
    item_ids: tuple[str, ...]


@dataclass(frozen=True)
class PartitionPage:
    """A page of a partition's live items, id to version; ``seq`` is the partition's sequence when the listing began."""

    seq: int
    versions: dict[str, str] = field(default_factory=dict)
    next_cursor: str | None = None


class MemoryAuthority(Protocol):
    async def read(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str]) -> dict[str, MemoryItem]:
        """The live items among ``item_ids`` (an erased, removed or tombstoned item is absent)."""
        ...

    async def changes_since(self, org_id: str, partition: PartitionKey, after_seq: int) -> ChangeFeed | None:
        """The items changed after ``after_seq``, or None when the feed no longer reaches back that far."""
        ...

    async def list_partition(
        self, org_id: str, partition: PartitionKey, cursor: str | None, limit: int,
    ) -> PartitionPage:
        """Live items in ``item_id`` order. The cursor is a keyset (the last item id returned): a page resumes after it, so an
        item deleted earlier in the order cannot shift a surviving one past the cursor (an offset would skip it)."""
        ...

    async def partitions(self, org_id: str) -> list[PartitionKey]:
        """Every partition of the org that holds a live item."""
        ...

    async def existing(self, org_id: str, partitions: Sequence[PartitionKey]) -> set[PartitionKey]:
        """Of ``partitions``, those whose owner still exists (a gone owner's partition is swept)."""
        ...
