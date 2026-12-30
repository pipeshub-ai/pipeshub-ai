"""An in-memory ``MemoryAuthority`` for the memory index tests: memory's rows, a per-partition change sequence and log.

``on_read`` lets a test act between two fresh reads (erase an item during a slow embed, say); ``feed_from`` makes the
change log forget everything at or below a sequence (a compacted feed), so a catch-up must fall back to a full pass.
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.modules.memory_index.authority import ChangeFeed, PartitionPage
from app.modules.memory_index.node_authority import MemoryAuthorityUnavailable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.memory_index.items import MemoryItem, PartitionKey


class InMemoryMemoryAuthority:
    def __init__(self) -> None:
        self.items: dict[tuple[str, PartitionKey], dict[str, MemoryItem]] = {}
        self.seq: dict[tuple[str, PartitionKey], int] = {}
        self.log: dict[tuple[str, PartitionKey], list[tuple[int, str]]] = {}
        self.gone_owners: set[tuple[str, PartitionKey]] = set()
        self.feed_from: dict[tuple[str, PartitionKey], int] = {}
        self.deleted: set[str] = set()   # the orgs whose record says deleted
        self.reads = 0
        self.on_read: Callable[[int], Awaitable[None]] | None = None

    def _bump(self, org: str, partition: PartitionKey, item_id: str) -> int:
        key = (org, partition)
        self.seq[key] = self.seq.get(key, 0) + 1
        self.log.setdefault(key, []).append((self.seq[key], item_id))
        return self.seq[key]

    # -- writes a test makes ---------------------------------------------------------------------------------

    def put(self, org: str, item: MemoryItem) -> int:
        self.items.setdefault((org, item.partition), {})[item.item_id] = item
        return self._bump(org, item.partition, item.item_id)

    def edit(self, org: str, partition: PartitionKey, item_id: str, **changes: object) -> int:
        current = self.items[(org, partition)][item_id]
        self.items[(org, partition)][item_id] = replace(current, **changes)
        return self._bump(org, partition, item_id)

    def erase(self, org: str, partition: PartitionKey, item_id: str) -> int:
        """A tombstone: the item is gone and its id is in the change log."""
        self.items.get((org, partition), {}).pop(item_id, None)
        return self._bump(org, partition, item_id)

    def erase_owner(self, org: str, partition: PartitionKey) -> None:
        self.items.pop((org, partition), None)
        self.gone_owners.add((org, partition))

    def head(self, org: str, partition: PartitionKey) -> int:
        return self.seq.get((org, partition), 0)

    # -- MemoryAuthority -------------------------------------------------------------------------------------

    async def read(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str]) -> dict[str, MemoryItem]:
        self.reads += 1
        if self.on_read is not None:
            await self.on_read(self.reads)
        self._refuse_deleted(org_id)
        live = self.items.get((org_id, partition), {})
        return {i: live[i] for i in item_ids if i in live}

    async def changes_since(self, org_id: str, partition: PartitionKey, after_seq: int) -> ChangeFeed | None:
        if org_id in self.deleted:
            return ChangeFeed(0, ())  # as Node answers for an org that is not active
        key = (org_id, partition)
        if after_seq < self.feed_from.get(key, 0):
            return None
        ids = tuple(dict.fromkeys(i for s, i in self.log.get(key, []) if s > after_seq))
        return ChangeFeed(self.head(org_id, partition), ids)

    async def list_partition(self, org_id: str, partition: PartitionKey, cursor: str | None, limit: int) -> PartitionPage:
        self._refuse_deleted(org_id)
        ordered = sorted(self.items.get((org_id, partition), {}).values(), key=lambda i: i.item_id)
        remaining = [i for i in ordered if cursor is None or i.item_id > cursor]  # a keyset cursor, as the port requires
        page = remaining[:limit]
        nxt = page[-1].item_id if len(remaining) > limit else None
        return PartitionPage(self.head(org_id, partition), {i.item_id: i.version for i in page}, nxt)

    async def partitions(self, org_id: str) -> list[PartitionKey]:
        return sorted((p for (o, p), items in self.items.items() if o == org_id and items), key=str)

    async def existing(self, org_id: str, partitions: Sequence[PartitionKey]) -> set[PartitionKey]:
        return {p for p in partitions if (org_id, p) not in self.gone_owners}

    def _refuse_deleted(self, org_id: str) -> None:
        if org_id in self.deleted:
            raise MemoryAuthorityUnavailable("Node answered 503")

    async def deleted_orgs(self) -> list[str]:
        return sorted(self.deleted)
