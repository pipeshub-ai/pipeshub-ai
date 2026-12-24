"""One chat-node contract every graph store meets (memory v2 CHAT-05, and the graph part of CHAT-01 / T-10).

A chat record's node lives in memory's own collection (``memoryItems``), holds its id, kind, org and dates only (no
content field), has no edge, and no generic record, collection or explorer read returns it. Used by the Neo4j and
ArangoDB cases in ``test_memory_chat_nodes_real_backends.py`` and the PostgreSQL case in
``postgres/test_memory_chat_nodes.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.harness.memory_graph import ChatNode, MemoryGraph, chat_node_key
from app.services.graph_db.memory_collections import MEMORY_ITEMS

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

STORE_KEYS = {"_key", "id", "_id", "_rev"}
NODE_FIELDS = {"orgId", "kind", "createdAt", "lastActivityAt"}


def _fields(doc: dict) -> set[str]:
    """The node's own fields that hold a value: ArangoDB keeps a field written as None, the other stores drop it."""
    return {k for k, v in doc.items() if v is not None} - STORE_KEYS


async def assert_chat_nodes_are_memory_items(provider: IGraphDBProvider, org: str, other: str, run: str) -> None:
    """``org`` and ``other`` must be new orgs; ``run`` makes the session ids unique."""
    graph = MemoryGraph(provider)
    a, b, c = (f"chat:{run}{n}" for n in ("a", "b", "c"))
    node = lambda record_id: chat_node_key(org, record_id)  # noqa: E731
    with for_org(org, job="test"):
        # A repeated id is one node.
        assert await graph.put_chat_nodes(org, [ChatNode(a, 1000, 2000), ChatNode(b, 1001, None), ChatNode(c), ChatNode(c)]) == 3
    with for_org(other, job="test"):
        await graph.put_chat_nodes(other, [ChatNode(f"chat:{run}z", 5, 6)])
        # Another org writing an id this org holds takes nothing of this org's node (QA-C34-2).
        await graph.put_chat_nodes(other, [ChatNode(a, 7, 8)])
        assert await graph.chat_node_ids(other) == sorted([a, f"chat:{run}z"])

    with for_org(org, job="test"):
        doc = await provider.get_document(node(a), MEMORY_ITEMS, raise_on_error=True)
        assert doc is not None, "the chat node is not in memory's collection"
        assert _fields(doc) == NODE_FIELDS, f"a chat node holds only its kind, org and dates: {doc}"
        assert (doc["orgId"], doc["kind"], doc["createdAt"], doc["lastActivityAt"]) == (org, "chat", 1000, 2000)
        assert _fields(await provider.get_document(node(c), MEMORY_ITEMS, raise_on_error=True)) == {"orgId", "kind"}

        # Never a row of the shared records collection, and no edge to or from it.
        for key in (a, node(a)):
            assert await provider.get_document(key, CollectionNames.RECORDS.value) is None
        for edges in (CollectionNames.PERMISSION.value, CollectionNames.BELONGS_TO.value):
            assert await provider.get_edges_to_node(f"{MEMORY_ITEMS}/{node(a)}", edges, raise_on_error=True) == []
            assert await provider.get_edges_from_node(f"{MEMORY_ITEMS}/{node(a)}", edges, raise_on_error=True) == []

        # T-10: no generic collection, record or explorer read names it.
        assert MEMORY_ITEMS not in await provider.list_node_collections()
        assert MEMORY_ITEMS not in (await provider.explorer_collection_counts(org, cap=100))["nodes"]
        assert await provider.page_record_ids_by_type(org, ["CHAT"]) == []
        with pytest.raises(ValueError, match="unknown collection"):
            await provider.explorer_find_nodes(org, MEMORY_ITEMS, field="id", value=node(a))
        with pytest.raises(ValueError, match="unknown collection"):
            await provider.explorer_edge_counts(org, MEMORY_ITEMS, node(a), cap=10)
        with pytest.raises(ValueError, match="unknown collection"):
            await provider.explorer_neighbours(org, MEMORY_ITEMS, node(a), edge_collection=CollectionNames.PERMISSION.value,
                                               direction="in")

        # The org's ids in key order, a page at a time; another org's never.
        assert await graph.chat_node_ids(org) == sorted([a, b, c])
        first = await graph.chat_node_ids(org, limit=2)
        assert first == sorted([a, b, c])[:2]
        assert await graph.chat_node_ids(org, after=first[-1]) == sorted([a, b, c])[2:]

        # A second put moves the dates (reconciliation is idempotent), and one without dates leaves none behind.
        await graph.put_chat_nodes(org, [ChatNode(a, 1000, 3000)])
        assert (await provider.get_document(node(a), MEMORY_ITEMS, raise_on_error=True))["lastActivityAt"] == 3000
        await graph.put_chat_nodes(org, [ChatNode(b)])
        assert _fields(await provider.get_document(node(b), MEMORY_ITEMS, raise_on_error=True)) == {"orgId", "kind"}

        # Removal: only this org's nodes, and a missing id is no error.
        assert await graph.remove_chat_nodes(org, [a, f"chat:{run}z", f"chat:{run}missing"]) == 1
        assert await provider.get_document(node(a), MEMORY_ITEMS) is None
        assert await graph.chat_node_ids(org) == sorted([b, c])

    with for_org(other, job="test"):
        assert await graph.chat_node_ids(other) == sorted([a, f"chat:{run}z"]), "another org's removal reached this org"
        # A deleted org's erasure takes its nodes a page at a time.
        assert await graph.erase_org_page(other, 1) == (1, True)
        assert await graph.erase_org_page(other, 1) == (1, True)
        assert await graph.erase_org_page(other, 1) == (0, False)
    with for_org(org, job="test"):
        await graph.remove_chat_nodes(org, [b, c])
        assert await graph.chat_node_ids(org) == []
