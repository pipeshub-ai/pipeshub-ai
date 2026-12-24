"""The graph reads of the version-time runner, per store: a connector's records by key (the one-time marking scan), and
the records that owe a version-time read, newest marker first, from the index only they are in."""

from __future__ import annotations

# What the marking scan reads of each record.
VERSION_TIME_PAGE_FIELDS = (
    "_key", "externalRevisionId", "sourceVersionTimestamp", "sourceVersionRevisionId", "sourceVersionPendingAt",
    "sourceLastModifiedTimestamp", "createdAtTimestamp", "isDeleted",
)
# Only a record that owes a read carries the marker. The index holds those records alone on PostgreSQL (partial) and Neo4j (a composite
# index leaves out a node without the property); on ArangoDB it is dense, and a seek reads only the entries that carry a marker.
# ArangoDB: the name it is built with. An install that already holds an index of PENDING_INDEX_FIELDS keeps that one's name, so the reads
# bind the name found by definition (``@index``).
PENDING_INDEX_NAME = "records_version_time_pending"
PENDING_INDEX_FIELDS = ["connectorId", "sourceVersionPendingAt", "_key"]
NEO4J_PENDING_INDEX_NAME = "record_version_time_pending"
NEO4J_PENDING_HINT = "USING INDEX SEEK r:Record(connectorId, sourceVersionPendingAt, id)"
NEO4J_PENDING_INDEX = (
    "CREATE INDEX record_version_time_pending IF NOT EXISTS "
    "FOR (n:Record) ON (n.connectorId, n.sourceVersionPendingAt, n.id)"
)
# The largest page a pending read answers (the PostgreSQL function's p_limit range).
PENDING_PAGE_MAX = 1000


def aql_page_for_marking(*, has_after_key: bool) -> str:
    after = "FILTER r._key > @after_key" if has_after_key else ""
    fields = ", ".join(f"{f}: r.{f}" for f in VERSION_TIME_PAGE_FIELDS)
    return f"""
    FOR r IN records
        FILTER r.connectorId == @connector_id
        {after}
        SORT r._key
        LIMIT @limit
        RETURN {{ {fields} }}
    """


def aql_pending_page(*, has_before: bool) -> str:
    # The bound on the marker is a range on the index; a tie on it is cut by key after the seek, as one array comparison (an OR here
    # became two index ranges, whose union the optimizer then sorted).
    before = "FILTER r.sourceVersionPendingAt <= @before_at FILTER [r.sourceVersionPendingAt, r._key] < [@before_at, @before_key]" if has_before else ""
    return f"""
    FOR r IN records OPTIONS {{ indexHint: @index, forceIndexHint: true }}
        FILTER r.connectorId == @connector_id AND r.sourceVersionPendingAt != null
        {before}
        SORT r.connectorId DESC, r.sourceVersionPendingAt DESC, r._key DESC
        LIMIT @limit
        RETURN r
    """


AQL_PENDING_COUNT = """
    FOR r IN records OPTIONS { indexHint: @index, forceIndexHint: true }
        FILTER r.connectorId == @connector_id AND r.sourceVersionPendingAt != null
        COLLECT WITH COUNT INTO n
        RETURN n
"""


def cypher_page_for_marking(*, has_after_key: bool) -> str:
    after = "AND r.id > $after_key" if has_after_key else ""
    fields = ", ".join(f"{f}: r.{'id' if f == '_key' else f}" for f in VERSION_TIME_PAGE_FIELDS)
    return f"""
    MATCH (r:Record) WHERE r.connectorId = $connector_id {after}
    RETURN {{ {fields} }} AS row ORDER BY r.id LIMIT $limit
    """


# A page after a cursor (marker, key) is two seeks, each one range on the index with its own LIMIT: the rest of the cursor's
# marker (keys below the cursor's), then the markers below it. One statement with an OR between the two was planned as a union of
# both ranges and a sort of every owed record below the cursor. Each statement names a predicate on every index column and nothing
# the seek does not need, so the only seek the planner can pick is the bounded one: a redundant IS NOT NULL beside the range let it
# seek on the existence of the columns and filter the range afterwards, reading every owed record of the connector.
_PENDING_PAGE = {
    None: "r.sourceVersionPendingAt IS NOT NULL AND r.id IS NOT NULL",
    "tie": "r.sourceVersionPendingAt = $before_at AND r.id < $before_key",
    "below": "r.sourceVersionPendingAt < $before_at AND r.id IS NOT NULL",
}


def cypher_pending_page(*, after: str | None = None, hint: str = "") -> str:
    """``after``: None for the first page, ``"tie"`` or ``"below"`` for the two seeks of a page after a cursor."""
    return f"""
    MATCH (r:Record) {hint} WHERE r.connectorId = $connector_id AND {_PENDING_PAGE[after]}
    RETURN r ORDER BY r.connectorId DESC, r.sourceVersionPendingAt DESC, r.id DESC LIMIT $limit
    """


def cypher_pending_count(hint: str = "") -> str:
    return f"""
    MATCH (r:Record) {hint} WHERE r.connectorId = $connector_id AND r.sourceVersionPendingAt IS NOT NULL AND r.id IS NOT NULL
    RETURN count(r) AS n
    """
