"""Payload fields of the memory collection (``CollectionType.MEMORY``, MEM-V2 V1.3).

Kept apart from ``const.const``: every ``*_FIELD`` there is a reserved record property name (``record_metadata``), and
these fields exist only on memory points.
"""

# The memory index's payload (MEM-V2 V1.3). Every call names the partition key (``person:<id>``, ``team:<id>``); the owner and
# the item id are promoted to columns on pgvector; the scope is rewritten by filter when a conversation moves.
MEMORY_PARTITION_KEY_FIELD = "metadata.partitionKey"
MEMORY_OWNER_ID_FIELD = "metadata.ownerId"
MEMORY_ITEM_ID_FIELD = "metadata.itemId"
MEMORY_ITEM_KIND_FIELD = "metadata.itemKind"
MEMORY_ITEM_VERSION_FIELD = "metadata.itemVersion"
MEMORY_SCOPE_FIELD = "metadata.scope"
MEMORY_STATUS_FIELD = "metadata.status"
MEMORY_RECORD_ID_FIELD = "metadata.recordId"
# OW-17: an item has a point per span; ``itemLayout`` names the item's version and spans, so a write removes the item's points
# of any other layout (a span dropped by a new version or a new split) by filter.
MEMORY_ITEM_LAYOUT_FIELD = "metadata.itemLayout"
# When the part was said, epoch milliseconds UTC: the time filter of memory search is a closed-open range on it.
MEMORY_SAID_AT_FIELD = "metadata.saidAt"

# The memory collection's indexes on top of the managed ones (Redis refuses a filter on a field its index lacks).
MEMORY_PAYLOAD_INDEXES = (
    *((name, {"type": "keyword"}) for name in (
        MEMORY_PARTITION_KEY_FIELD, MEMORY_OWNER_ID_FIELD, MEMORY_ITEM_ID_FIELD, MEMORY_ITEM_KIND_FIELD,
        MEMORY_ITEM_VERSION_FIELD, MEMORY_SCOPE_FIELD, MEMORY_STATUS_FIELD, MEMORY_RECORD_ID_FIELD, MEMORY_ITEM_LAYOUT_FIELD,
    )),
    (MEMORY_SAID_AT_FIELD, {"type": "integer"}),
)
