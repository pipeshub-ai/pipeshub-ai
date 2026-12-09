"""The indexes the people filter's candidate pages read (``app.modules.retrieval.record_filter``), per store.

People are read from the person's entityRelations edges of the asked types. ArangoDB and PostgreSQL get an (edgeType,
person) index; Neo4j has no index keyed by a relationship property and an end node, so it expands the person node in
windows instead and needs none.

Until a store reports these ready (``IGraphDBProvider.record_filter_indexes_ready``), a filtered search stays on the
enumeration: a page without its index would read every edge of the person's org.
"""
from __future__ import annotations

from app.config.constants.arangodb import CollectionNames

# ArangoDB: (collection, fields), built in the background (no exclusive lock while they build). Vertex-centric: a
# person's edges of one type, from either end.
ARANGO_RECORD_FILTER_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (CollectionNames.ENTITY_RELATIONS.value, ("_to", "edgeType", "_from")),
    (CollectionNames.ENTITY_RELATIONS.value, ("_from", "edgeType", "_to")),
)

# PostgreSQL: the names graph_0039 builds online (``backend/db/versions/graph/0039_record_filter_indexes.py``).
POSTGRES_RECORD_FILTER_INDEXES: tuple[str, ...] = ("edges_er_by_person_out", "edges_er_by_person_in")

__all__ = ["ARANGO_RECORD_FILTER_INDEXES", "POSTGRES_RECORD_FILTER_INDEXES"]
