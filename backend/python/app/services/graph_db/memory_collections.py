"""Memory's own graph collections (memory v2, design 3.3 and 3.13).

They stay out of ``CollectionNames`` so they join no generic transaction, listing, count or explorer view: no
record, neighbour or collection method returns a memory item (test T-10). The stores create them with the
indexes below (ArangoDB collections and Neo4j constraints; PostgreSQL keeps every collection in ``graph.nodes``).
"""

MEMORY_ITEMS = "memoryItems"

# name -> indexes, each a tuple of field names, as ``app.edition.extra_node_collections`` declares them.
MEMORY_NODE_COLLECTIONS: dict[str, tuple[tuple[str, ...], ...]] = {
    MEMORY_ITEMS: (("orgId", "kind", "_key"),),
}


def is_memory_collection(name: str) -> bool:
    return name in MEMORY_NODE_COLLECTIONS
