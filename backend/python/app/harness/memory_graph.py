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


def chat_node_key(org_id: str, record_id: str) -> str:
    """A chat node's key: the org's and the record's ids, so one org's write can never take another org's node on a
    store whose keys span orgs (Neo4j, ArangoDB), and all three stores hold one node per org and record."""
    return f"{org_id}:{record_id}"


def _doc(org_id: str, node: ChatNode) -> dict[str, Any]:
    # A date the caller does not know is written as None (removed on Neo4j and PostgreSQL, kept as null on ArangoDB), so a
    # stale date never stays.
    return {"id": chat_node_key(org_id, node.record_id), "orgId": org_id, "kind": CHAT_KIND,
            "createdAt": node.created_at, "lastActivityAt": node.last_activity_at}


class MemoryGraph:
    """Chat nodes of one org, through ``IGraphDBProvider``'s generic node methods. Call inside the org's context."""

    def __init__(self, graph: IGraphDBProvider) -> None:
        self._graph = graph

    async def put_chat_nodes(self, org_id: str, nodes: Sequence[ChatNode]) -> int:
        """Writes the org's chat nodes; how many distinct records (a repeated id is written once, the last wins)."""
        docs = list({n.record_id: _doc(org_id, n) for n in nodes}.values())
        if docs and not await self._graph.batch_upsert_nodes(docs, MEMORY_ITEMS):
            raise MemoryGraphWriteError("chat nodes were not written")
        return len(docs)

    async def remove_chat_nodes(self, org_id: str, record_ids: Sequence[str]) -> int:
        """Removes those of ``record_ids`` that are this org's chat nodes; how many there were."""
        if not record_ids:
            return 0
        wanted = list(dict.fromkeys(chat_node_key(org_id, r) for r in record_ids))
        # The key names the org already; the filter keeps a key another org could have written out of the delete.
        own = await self._graph.get_documents_paginated(
            MEMORY_ITEMS, skip=0, limit=len(wanted), filters={"orgId": org_id, "kind": CHAT_KIND},
            raise_on_error=True, return_fields=["_key"], conditions=(Cond("_key", ONE_OF, wanted),),
        )
        keys = [d["_key"] for d in own]
        await self._delete(org_id, keys)
        return len(keys)

    async def chat_node_ids(self, org_id: str, after: str | None = None, limit: int = MAX_PAGE) -> list[str]:
        """This org's chat record ids in key order, after ``after``. A failed read raises: it is never "no node"."""
        prefix = chat_node_key(org_id, "")
        docs = await self._graph.get_documents_paginated(
            MEMORY_ITEMS, skip=0, limit=min(max(limit, 0), MAX_PAGE), filters={"orgId": org_id, "kind": CHAT_KIND},
            sort_field="_key", raise_on_error=True, after_key=None if after is None else chat_node_key(org_id, after),
            return_fields=["_key"],
        )
        return [d["_key"][len(prefix):] for d in docs if d["_key"].startswith(prefix)]

    async def erase_org_page(self, org_id: str, page: int) -> tuple[int, bool]:
        """One page of a deleted org's chat nodes, which no reconciliation visits any more: how many, and whether more."""
        ids = await self.chat_node_ids(org_id, None, page)
        await self._delete(org_id, [chat_node_key(org_id, i) for i in ids])
        return len(ids), len(ids) >= page

    async def _delete(self, org_id: str, keys: list[str]) -> None:
        if not keys or await self._graph.delete_nodes(keys, MEMORY_ITEMS):
            return
        # Every store answers False when it deleted fewer rows than asked, which a concurrent removal of the same node
        # (a tombstone and a reconciliation) also causes: only a node still there is a failed removal.
        left = await self._graph.get_documents_paginated(
            MEMORY_ITEMS, skip=0, limit=len(keys), filters={"orgId": org_id, "kind": CHAT_KIND},
            raise_on_error=True, return_fields=["_key"], conditions=(Cond("_key", ONE_OF, keys),),
        )
        if left:
            raise MemoryGraphWriteError("chat nodes were not removed")
