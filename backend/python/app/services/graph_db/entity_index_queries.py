"""AQL and Cypher for the entity index rebuild
(``app.modules.indexing.entity_index_rebuild``).

Every source is keyset-paged by node key within one scope (a connector or an
org), so a crash resumes from the last key. Sources, collections, labels and
fields come only from ``ENTITY_INDEX_SOURCES``; nothing from a caller is
interpolated into a query. Rows are filtered (indexed, named, not deleted) by
the caller, not here, so each query stays on its scope index and a page
shorter than the limit always means the source is exhausted.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label

_APPS = CollectionNames.APPS.value
_ORGS = CollectionNames.ORGS.value
APP_STATUS_DELETING = "DELETING"

ENTITY_INDEX_STATE_FIELD = "entityIndexState"
# An app's payload-only facet backfill (``entity_index_rebuild``), done apart
# from the projection so adding facets re-embeds nothing.
ENTITY_FACETS_STATE_FIELD = "entityFacetsState"
ENTITY_INDEX_SWEPT_AT_FIELD = "entityIndexSweptAt"
ENTITY_INDEX_CANDIDATE_COLLECTIONS = frozenset({_APPS, _ORGS})
ENTITY_INDEX_STATE_FIELDS = frozenset({ENTITY_INDEX_STATE_FIELD, ENTITY_FACETS_STATE_FIELD})


@dataclass(frozen=True)
class EntityIndexSource:
    """How one projected source is read.

    ``scope_field`` is ``connectorId`` for connector-owned sources,
    ``orgId`` for taxonomy and people, and ``parentOrgId`` for external
    organisations. ``canonical_only`` keeps legacy taxonomy nodes
    (no ``normalizedName``) and merged-away ones (``mergedInto``) out; ``include_global`` admits nodes without an
    org (departments are seeded globally)."""

    collection: str
    scope_field: str
    name_field: str
    # Read when name_field is missing, as on the index path.
    name_fallback: str | None = None
    # A whitespace-only name falls back too (people: ``name.strip() or email``);
    # groups keep ``groupName or name``, which a blank groupName does not pass.
    blank_name_falls_back: bool = False
    fields: tuple[str, ...] = ()
    list_fields: tuple[str, ...] = ()
    canonical_only: bool = False
    include_global: bool = False
    # Boolean fields a node must have set to true (``isExternal``: a CRM
    # account, never the org itself).
    required_true: tuple[str, ...] = ()


def _taxonomy(collection: str) -> EntityIndexSource:
    return EntityIndexSource(
        collection, "orgId", "name", fields=("createdAtTimestamp",), list_fields=("aliases",),
        canonical_only=True,
    )


ENTITY_INDEX_SOURCES: dict[str, EntityIndexSource] = {
    source.collection: source
    for source in (
        EntityIndexSource(
            CollectionNames.RECORDS.value, "connectorId", "recordName",
            fields=("orgId", "recordGroupId", "indexingStatus", "hasIndexedCopy", "isDeleted",
                    "isInternal", "isPlaceholder", "mimeType", "recordType"),
        ),
        EntityIndexSource(
            CollectionNames.RECORD_GROUPS.value, "connectorId", "groupName",
            name_fallback="name", fields=("orgId", "groupType"),
        ),
        EntityIndexSource(
            CollectionNames.DEPARTMENTS.value, "orgId", "departmentName", include_global=True,
        ),
        # Named as on the index path (SinkOrchestrator._sync_record_linked_entities).
        EntityIndexSource(
            CollectionNames.USERS.value, "orgId", "fullName", name_fallback="email", blank_name_falls_back=True,
        ),
        # Outsiders record_people named, projected as people the same way.
        EntityIndexSource(
            CollectionNames.PEOPLE.value, "orgId", "fullName", name_fallback="email", blank_name_falls_back=True,
        ),
        EntityIndexSource(
            CollectionNames.ORGS.value, "parentOrgId", "name", required_true=("isExternal",),
        ),
        # Merged and non-embeddable nodes are read too: the rebuild deletes their points.
        EntityIndexSource(
            CollectionNames.NAMED_ENTITIES.value, "orgId", "name", fields=("kind", "mergedInto"),
        ),
        *(
            _taxonomy(c.value)
            for c in (
                CollectionNames.CATEGORIES,
                CollectionNames.SUBCATEGORIES1,
                CollectionNames.SUBCATEGORIES2,
                CollectionNames.SUBCATEGORIES3,
                CollectionNames.TOPICS,
                CollectionNames.LANGUAGES,
            )
        ),
    )
}


def entity_index_source(source: str) -> EntityIndexSource:
    spec = ENTITY_INDEX_SOURCES.get(source)
    if spec is None:
        raise ValueError(f"{source!r} is not an entity index source")
    return spec


def _check_candidate_collection(collection: str, state_field: str = ENTITY_INDEX_STATE_FIELD) -> None:
    if collection not in ENTITY_INDEX_CANDIDATE_COLLECTIONS:
        raise ValueError(f"{collection!r} does not carry entity index state")
    if state_field not in ENTITY_INDEX_STATE_FIELDS or (state_field == ENTITY_FACETS_STATE_FIELD and collection != _APPS):
        raise ValueError(f"{collection!r} does not carry {state_field!r}")


def build_entity_index_candidate_aql(
    collection: str, *, with_sweep: bool, state_field: str = ENTITY_INDEX_STATE_FIELD,
) -> str:
    _check_candidate_collection(collection, state_field)
    # A CRM account lives among the orgs (isExternal) but is a document of its org, not an org to index.
    excluded = (
        f'FILTER doc.status != "{APP_STATUS_DELETING}"' if collection == _APPS else "FILTER doc.isExternal != true"
    )
    due = f"doc.{state_field} != @marker"
    if with_sweep:
        swept = f"doc.{ENTITY_INDEX_SWEPT_AT_FIELD}"
        due = f"{due} OR {swept} == null OR {swept} < @sweep_before"
    return f"""
    FOR doc IN {collection}
        {excluded}
        FILTER {due}
        LIMIT 1
        RETURN doc
    """


def build_entity_index_candidate_cypher(
    collection: str, *, with_sweep: bool, state_field: str = ENTITY_INDEX_STATE_FIELD,
) -> str:
    _check_candidate_collection(collection, state_field)
    label = collection_to_label(collection)
    excluded = (
        f"AND coalesce(n.status, '') <> '{APP_STATUS_DELETING}'" if collection == _APPS
        else "AND coalesce(n.isExternal, false) <> true"
    )
    due = f"coalesce(n.{state_field}, '') <> $marker"
    if with_sweep:
        swept = f"n.{ENTITY_INDEX_SWEPT_AT_FIELD}"
        due = f"{due} OR {swept} IS NULL OR {swept} < $sweep_before"
    return f"""
    MATCH (n:{label})
    WHERE ({due})
      {excluded}
    RETURN n
    LIMIT 1
    """


def _aql_name(spec: EntityIndexSource) -> str:
    name, fallback = f"n.{spec.name_field}", f"n.{spec.name_fallback}"
    if not spec.name_fallback:
        return name
    if spec.blank_name_falls_back:
        return f'TRIM({name}) != "" ? {name} : {fallback}'
    return f"{name} || {fallback}"


def build_entity_index_source_page_aql(source: str, *, has_after_key: bool) -> str:
    spec = entity_index_source(source)
    scope = f"n.{spec.scope_field} == @scope_id"
    if spec.include_global:
        scope = f"({scope} OR n.{spec.scope_field} == null)"
    filters = [f"FILTER {scope}"]
    if spec.canonical_only:
        filters.append("FILTER n.normalizedName != null AND n.mergedInto == null")
    filters.extend(f"FILTER n.{f} == true" for f in spec.required_true)
    if has_after_key:
        filters.append("FILTER n._key > @after_key")
    projection = ", ".join(
        [
            "_key: n._key",
            f"name: {_aql_name(spec)}",
            *(f"{f}: n.{f}" for f in spec.fields),
            *(f"{f}: n.{f} || []" for f in spec.list_fields),
        ]
    )
    newline = "\n        "
    return f"""
    FOR n IN {spec.collection}
        {newline.join(filters)}
        SORT n._key
        LIMIT @limit
        RETURN {{ {projection} }}
    """


def _name_test(spec: EntityIndexSource) -> str:
    if spec.blank_name_falls_back:
        return f"trim(coalesce(toStringOrNull(n.{spec.name_field}), ''))"
    return f"coalesce(n.{spec.name_field}, '')"


def build_entity_index_source_page_cypher(source: str, *, has_after_key: bool) -> str:
    """Two variants, like ``build_page_records_for_vector_membership_backfill_cypher``:
    an ``$after_key IS NULL OR`` predicate would stop the planner range-scanning
    on ``id``."""
    spec = entity_index_source(source)
    label = collection_to_label(spec.collection)
    scope = f"n.{spec.scope_field} = $scope_id"
    if spec.include_global:
        scope = f"({scope} OR n.{spec.scope_field} IS NULL)"
    predicates = [scope]
    if spec.canonical_only:
        predicates.append("n.normalizedName IS NOT NULL AND n.mergedInto IS NULL")
    predicates.extend(f"n.{f} = true" for f in spec.required_true)
    if has_after_key:
        predicates.append("n.id > $after_key")
    projection = ", ".join(
        [
            "n.id AS _key",
            # An empty name falls back too, as AQL's ``||`` does.
            f"CASE WHEN {_name_test(spec)} <> '' THEN n.{spec.name_field} "
            f"ELSE n.{spec.name_fallback} END AS name"
            if spec.name_fallback else f"n.{spec.name_field} AS name",
            *(f"n.{f} AS {f}" for f in spec.fields),
            *(f"coalesce(n.{f}, []) AS {f}" for f in spec.list_fields),
        ]
    )
    return f"""
    MATCH (n:{label})
    WHERE {" AND ".join(predicates)}
    RETURN {projection}
    ORDER BY n.id
    LIMIT $limit
    """


__all__ = [
    "ENTITY_FACETS_STATE_FIELD",
    "ENTITY_INDEX_CANDIDATE_COLLECTIONS",
    "ENTITY_INDEX_STATE_FIELDS",
    "ENTITY_INDEX_SOURCES",
    "EntityIndexSource",
    "build_entity_index_candidate_aql",
    "build_entity_index_candidate_cypher",
    "build_entity_index_source_page_aql",
    "build_entity_index_source_page_cypher",
    "entity_index_source",
]
