"""Memory's graph projection of chat records (memory v2, design 3.13; slice CHAT-3).

A chat record's node is one of memory's own items: kind ``chat`` in ``memoryItems``, with its id, its org and its
dates. No content, no permission edge, never a row of the shared ``records`` collection. The conversation store is
the authority; Node's reconciliation decides which nodes exist and calls this through the connectors service.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.graph_db.conditions import ONE_OF, Cond
from app.services.graph_db.memory_collections import MEMORY_ITEMS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

CHAT_KIND = "chat"
MAX_PAGE = 1000


class MemoryGraphWriteError(RuntimeError):
    """The store did not confirm a write; the caller tries again (the next reconciliation does)."""


@dataclass(frozen=True)
class ChatNode:
    record_id: str
    created_at: int | None = None
    last_activity_at: int | None = None


def _doc(org_id: str, node: ChatNode) -> dict[str, Any]:
    doc: dict[str, Any] = {"id": node.record_id, "orgId": org_id, "kind": CHAT_KIND}
    # An unknown date is left out rather than written as null: stores differ on a stored null.
    if node.created_at is not None:
        doc["createdAt"] = node.created_at
    if node.last_activity_at is not None:
        doc["lastActivityAt"] = node.last_activity_at
    return doc


class MemoryGraph:
    """Chat nodes of one org, through ``IGraphDBProvider``'s generic node methods. Call inside the org's context."""

    def __init__(self, graph: IGraphDBProvider) -> None:
        self._graph = graph

    async def put_chat_nodes(self, org_id: str, nodes: Sequence[ChatNode]) -> int:
        if not nodes:
            return 0
        if not await self._graph.batch_upsert_nodes([_doc(org_id, n) for n in nodes], MEMORY_ITEMS):
            raise MemoryGraphWriteError("chat nodes were not written")
        return len(nodes)

    async def remove_chat_nodes(self, org_id: str, record_ids: Sequence[str]) -> int:
        """Removes those of ``record_ids`` that are this org's chat nodes; how many there were."""
        if not record_ids:
            return 0
        # Neo4j and ArangoDB do not scope by the bound org: only this org's nodes are named to the delete.
        own = await self._graph.get_documents_paginated(
            MEMORY_ITEMS, 0, len(record_ids), filters={"orgId": org_id, "kind": CHAT_KIND},
            raise_on_error=True, return_fields=["_key"], conditions=(Cond("_key", ONE_OF, list(record_ids)),),
        )
        keys = [d["_key"] for d in own]
        if keys and not await self._graph.delete_nodes(keys, MEMORY_ITEMS):
            raise MemoryGraphWriteError("chat nodes were not removed")
        return len(keys)

    async def chat_node_ids(self, org_id: str, after: str | None = None, limit: int = MAX_PAGE) -> list[str]:
        """This org's chat node ids in key order, after ``after``. A failed read raises: it is never "no node"."""
        docs = await self._graph.get_documents_paginated(
            MEMORY_ITEMS, 0, min(max(limit, 0), MAX_PAGE), filters={"orgId": org_id, "kind": CHAT_KIND},
            sort_field="_key", raise_on_error=True, after_key=after, return_fields=["_key"],
        )
        return [d["_key"] for d in docs]

    async def erase_org_page(self, org_id: str, page: int) -> tuple[int, bool]:
        """One page of a deleted org's chat nodes, which no reconciliation visits any more: how many, and whether more."""
        ids = await self.chat_node_ids(org_id, None, page)
        if ids and not await self._graph.delete_nodes(ids, MEMORY_ITEMS):
            raise MemoryGraphWriteError("chat nodes were not removed")
        return len(ids), len(ids) >= page
