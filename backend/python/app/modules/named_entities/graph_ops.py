"""AQL and Cypher for named entities. Providers execute these; feature code does not."""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import (
    EDGE_COLLECTION_TO_RELATIONSHIP,
    Neo4jLabel,
    Neo4jRelationshipType,
    collection_to_label,
)
from app.modules.named_entities.domain.kinds import VALUE_KINDS, EntityKind
from app.modules.named_entities.keys import alias_partition, value_mention_key
from app.schema.node_validator import NodeSchemaValidator
from app.services.graph_db.common.record_visibility import (
    aql_live_record,
    cypher_live_record,
)
from app.services.graph_db.taxonomy import MAX_MERGE_REDIRECT_HOPS, MERGED_INTO_FIELD
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

_T = TypeVar("_T")

_COLLECTION = CollectionNames.NAMED_ENTITIES.value
_EDGE = CollectionNames.MENTIONS_ENTITY.value
_SAME_AS = CollectionNames.SAME_AS.value
_ORGS = CollectionNames.ORGS.value
_RECORDS = CollectionNames.RECORDS.value
_VALUES = CollectionNames.VALUE_MENTIONS.value
_LABEL = Neo4jLabel.NAMED_ENTITIES.value
_VALUE_LABEL = Neo4jLabel.VALUE_MENTIONS.value
_RETRIES = CollectionNames.NAMED_ENTITY_PERSIST_RETRIES.value
_RETRY_LABEL = Neo4jLabel.NAMED_ENTITY_PERSIST_RETRIES.value
_REL = Neo4jRelationshipType.MENTIONS_ENTITY.value
_SAME_AS_REL = EDGE_COLLECTION_TO_RELATIONSHIP[CollectionNames.SAME_AS.value]
_ORG_LABEL = collection_to_label(CollectionNames.ORGS.value)
_RECORD_LABEL = "Record"
_CAP = 5000
# The most a caller may list by asking for more than _CAP: the agent's value
# lookup lists matches to check them for permission instead of loading every
# record the user can read.
_SCAN_CAP = 20_000
# Record ids bound per restricted lookup.
_WITHIN_CHUNK = 5000
_ALIAS_CAP = 20
_EDGE_MOVE_BATCH = 200

_NODE_FILTERS_AQL = """\
  FILTER LENGTH(@kinds) == 0 OR n.kind IN @kinds
  FILTER @prefix == "" OR STARTS_WITH(LOWER(n.name), @prefix)"""

_NODE_FILTERS_CYPHER = """\
WHERE (size($kinds) = 0 OR n.kind IN $kinds)
  AND ($prefix = "" OR toLower(n.name) STARTS WITH $prefix)"""

# An empty currency or dimension means "any": the filter binds "" when the
# caller gave only a range, and no stored value has an empty unit.
_VALUE_FILTERS_AQL = """\
  FILTER LENGTH(@kinds) == 0 OR v.kind IN @kinds
  FILTER @dateStart == null OR (v.startMs < @dateEnd AND v.endMs > @dateStart)
  FILTER @amountMin == null OR ((@currency == "" OR v.currency == @currency) AND NOT_NULL(v.amountHighFloat, v.amountFloat) >= @amountMin AND v.amountFloat <= @amountMax)
  FILTER @quantityMin == null OR ((@dimension == "" OR v.dimension == @dimension) AND v.siValue >= @quantityMin AND v.siValue <= @quantityMax)
  FILTER @percentMin == null OR (v.kind == "percentage" AND v.numericValue >= @percentMin AND v.numericValue <= @percentMax)"""

_VALUE_FILTERS_CYPHER = """\
WHERE (size($kinds) = 0 OR v.kind IN $kinds)
  AND ($dateStart IS NULL OR (v.startMs < $dateEnd AND v.endMs > $dateStart))
  AND ($amountMin IS NULL OR (($currency = "" OR v.currency = $currency) AND coalesce(v.amountHighFloat, v.amountFloat) >= $amountMin AND v.amountFloat <= $amountMax))
  AND ($quantityMin IS NULL OR (($dimension = "" OR v.dimension = $dimension) AND v.siValue >= $quantityMin AND v.siValue <= $quantityMax))
  AND ($percentMin IS NULL OR (v.kind = "percentage" AND v.numericValue >= $percentMin AND v.numericValue <= $percentMax))"""

# Existing nodes are left untouched: writing a popular node from every record
# that mentions it would serialize those records on its lock.
CREATE_AQL = f"""
FOR doc IN @docs
  INSERT doc INTO {_COLLECTION} OPTIONS {{ overwriteMode: "ignore" }}
"""

# A writer about to link a node takes back its orphan mark first. The clear and
# the sweep's delete write the same node, so they conflict instead of the sweep
# deleting a node mid-link; only marked nodes are written, so hot nodes stay read-only.
RECLAIM_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n._key IN @keys AND n.orphanedAt != null
  UPDATE n WITH {{ orphanedAt: null }} IN {_COLLECTION}
"""

CREATE_CYPHER = f"""
UNWIND $docs AS doc
MERGE (n:{_LABEL} {{id: doc.id}})
ON CREATE SET n += doc
WITH n WHERE n.orphanedAt IS NOT NULL
SET n.orphanedAt = null
"""

FIND_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId AND n.kind == @kind
  FILTER n.normKey IN @keys OR LENGTH(INTERSECTION(NOT_NULL(n.normalizedAliases, []), @keys)) > 0
  RETURN n
"""

FIND_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId, kind: $kind}})
WHERE n.normKey IN $keys
RETURN n
UNION
MATCH (a:TaxonomyAlias {{orgId: $orgId, collection: $partition}})
WHERE a.normalized IN $keys
MATCH (a)-[:ALIAS_OF]->(n:{_LABEL})
WHERE n.orgId = $orgId AND n.kind = $kind
RETURN n
"""

ALIAS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n._key == @key AND n.orgId == @orgId AND n.kind == @kind
  LET rawDisplays = NOT_NULL(n.aliases, [])
  LET rawNorms = NOT_NULL(n.normalizedAliases, [])
  LET storedPairs = IS_ARRAY(n.aliasPairs) ? n.aliasPairs : (
    LENGTH(rawDisplays) == 0 OR LENGTH(rawNorms) == 0 ? [] : (
      FOR idx IN 0..(MIN([LENGTH(rawDisplays), LENGTH(rawNorms)]) - 1)
        RETURN {{ alias: rawDisplays[idx], normalized: rawNorms[idx] }}
    )
  )
  LET storedNorms = UNION_DISTINCT(
    (FOR p IN storedPairs RETURN p.normalized),
    rawNorms
  )
  LET freshPairs = (
    FOR p IN @pairs
      FILTER p.normalized NOT IN storedNorms
      RETURN p
  )
  LET freshNorms = (
    FOR norm IN @normalized
      FILTER norm NOT IN storedNorms
      RETURN norm
  )
  FILTER LENGTH(freshPairs) > 0
    OR LENGTH(freshNorms) > 0
    OR !IS_ARRAY(n.aliasPairs)
    OR LENGTH(rawDisplays) != LENGTH(storedPairs)
  LET nextPairs = SLICE(APPEND(storedPairs, freshPairs), 0, @maxAliases)
  LET nextNorms = SLICE(UNION_DISTINCT(storedNorms, freshNorms), 0, @maxAliases)
  UPDATE n WITH {{
    aliasPairs: nextPairs,
    aliases: (FOR p IN nextPairs RETURN p.alias),
    normalizedAliases: nextNorms,
    updatedAtTimestamp: @now
  }} IN {_COLLECTION}
"""

FIND_UNPAIRED_ALIASES_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER !IS_ARRAY(n.aliasPairs)
    AND (LENGTH(NOT_NULL(n.aliases, [])) > 0 OR LENGTH(NOT_NULL(n.normalizedAliases, [])) > 0)
  LIMIT @batch
  RETURN {{
    _key: n._key,
    kind: n.kind,
    aliases: NOT_NULL(n.aliases, []),
    normalizedAliases: NOT_NULL(n.normalizedAliases, [])
  }}
"""

REPAIR_ALIAS_PAIRS_AQL = f"""
FOR row IN @rows
  LET n = DOCUMENT("{_COLLECTION}", row._key)
  FILTER n != null AND !IS_ARRAY(n.aliasPairs)
  UPDATE n WITH {{
    aliasPairs: row.aliasPairs,
    aliases: row.aliases,
    normalizedAliases: row.normalizedAliases
  }} IN {_COLLECTION}
  RETURN 1
"""

ALIAS_CYPHER = f"""
MATCH (n:{_LABEL} {{id: $key}})
WHERE n.orgId = $orgId AND n.kind = $kind
  AND any(normalized IN $normalized WHERE NOT normalized IN coalesce(n.normalizedAliases, []))
SET n._aliasLock = true
WITH n, coalesce(n.aliases, []) AS displays, coalesce(n.normalizedAliases, []) AS normals
WITH n, displays, normals,
    [i IN range(0, size($normalized) - 1) WHERE NOT $normalized[i] IN normals] AS fresh
SET n.aliases = (displays + [i IN fresh WHERE i < size($aliases) AND $aliases[i] <> "" | $aliases[i]])[0..$maxAliases],
    n.normalizedAliases = (normals + [i IN fresh | $normalized[i]])[0..$maxAliases],
    n.updatedAtTimestamp = $now
REMOVE n._aliasLock
WITH n
UNWIND [normalized IN $normalized WHERE normalized IN n.normalizedAliases] AS normalized
MERGE (a:TaxonomyAlias {{orgId: n.orgId, collection: $partition, normalized: normalized}})
MERGE (a)-[:ALIAS_OF]->(n)
RETURN count(a) AS aliases
"""

REMOVE_ALIAS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n._key == @key AND n.orgId == @orgId AND n.kind == @kind
  LET curAliases = NOT_NULL(n.aliases, [])
  LET curNorms = NOT_NULL(n.normalizedAliases, [])
  FILTER LENGTH(INTERSECTION(curNorms, @normalized)) > 0 OR LENGTH(INTERSECTION(curAliases, @aliases)) > 0
  LET curPairs = IS_ARRAY(n.aliasPairs) ? n.aliasPairs : (
    LENGTH(curAliases) == 0 OR LENGTH(curNorms) == 0 ? [] : (
      FOR idx IN 0..(MIN([LENGTH(curAliases), LENGTH(curNorms)]) - 1)
        RETURN {{ alias: curAliases[idx], normalized: curNorms[idx] }}
    )
  )
  LET dropPairKeys = (FOR p IN @pairs RETURN CONCAT(p.alias, "\u001f", p.normalized))
  LET storedPairNorms = (FOR p IN curPairs RETURN p.normalized)
  LET keptPairs = (
    FOR p IN curPairs
      LET pairKey = CONCAT(p.alias, "\u001f", p.normalized)
      FILTER (LENGTH(@normalized) == 0 OR p.normalized NOT IN @normalized)
        AND (LENGTH(dropPairKeys) > 0
          ? pairKey NOT IN dropPairKeys
          : (LENGTH(@aliases) == 0 OR p.alias NOT IN @aliases))
      RETURN p
  )
  LET keptNorms = UNION_DISTINCT(
    (FOR p IN keptPairs RETURN p.normalized),
    (
      FOR norm IN curNorms
        FILTER norm NOT IN storedPairNorms
          AND (LENGTH(@normalized) == 0 OR norm NOT IN @normalized)
        RETURN norm
    )
  )
  UPDATE n WITH {{
    aliasPairs: keptPairs,
    aliases: (FOR p IN keptPairs RETURN p.alias),
    normalizedAliases: keptNorms,
    updatedAtTimestamp: @now
  }} IN {_COLLECTION}
"""

REMOVE_ALIAS_CYPHER = f"""
MATCH (n:{_LABEL} {{id: $key, orgId: $orgId, kind: $kind}})
WHERE any(norm IN coalesce(n.normalizedAliases, []) WHERE norm IN $normalized)
   OR any(alias IN coalesce(n.aliases, []) WHERE alias IN $aliases)
SET n._aliasLock = true
WITH n, coalesce(n.aliases, []) AS curAliases, coalesce(n.normalizedAliases, []) AS curNorms
WITH n, curAliases, curNorms,
     range(0, CASE WHEN size(curAliases) >= size(curNorms) THEN size(curAliases) ELSE size(curNorms) END - 1) AS idxs
WITH n, curAliases, curNorms,
     [i IN idxs WHERE (i >= size(curAliases) OR NOT curAliases[i] IN $aliases)
                   AND (i >= size(curNorms) OR NOT curNorms[i] IN $normalized)] AS keepIdxs,
     [i IN idxs WHERE i < size(curNorms)
                   AND ((i < size(curAliases) AND curAliases[i] IN $aliases) OR curNorms[i] IN $normalized) | curNorms[i]] + $normalized AS dropNorms
SET n.aliases = [i IN keepIdxs WHERE i < size(curAliases) | curAliases[i]],
    n.normalizedAliases = [i IN keepIdxs WHERE i < size(curNorms) | curNorms[i]],
    n.updatedAtTimestamp = $now
REMOVE n._aliasLock
WITH n, dropNorms
OPTIONAL MATCH (a:TaxonomyAlias {{orgId: n.orgId, collection: $partition}})-[link:ALIAS_OF]->(n)
WHERE a.normalized IN dropNorms
WITH collect(link) AS links, collect(a) AS aliases
FOREACH (link IN links | DELETE link)
WITH aliases
UNWIND aliases AS alias
WITH DISTINCT alias
WHERE alias IS NOT NULL AND NOT (alias)-[:ALIAS_OF]->()
DETACH DELETE alias
RETURN count(alias) AS removed
"""

QUERY_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId
{_NODE_FILTERS_AQL}
  SORT n._key
  LIMIT @skip, @limit
  RETURN n
"""

QUERY_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
{_NODE_FILTERS_CYPHER}
RETURN n
ORDER BY n.id
SKIP $skip LIMIT $limit
"""

# Each predicate of an entity filter yields record ids; the caller intersects them.
# Node ids are a function of org, kind and key (``keys.named_entity_key``), so an
# exact lookup of a name under several kinds is a primary-key read.
ENTITIES_BY_IDS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n._key IN @ids AND n.orgId == @orgId
  RETURN {{ id: n._key, kind: n.kind, name: n.name, normKey: n.normKey, normalizedAliases: n.normalizedAliases }}
"""

ENTITIES_BY_IDS_CYPHER = f"""
MATCH (n:{_LABEL})
WHERE n.id IN $ids AND n.orgId = $orgId
RETURN n.id AS id, n.kind AS kind, n.name AS name, n.normKey AS normKey, n.normalizedAliases AS normalizedAliases
"""

# Nodes that carry ``key`` as an alias without it being their own key ("pinecrest"
# on "Pinecrest Hospitality"), at most ``limit`` per pair, on the alias index.
ALIAS_CARRIERS_AQL = f"""
FOR p IN @pairs
  LET found = (
    FOR n IN {_COLLECTION}
      FILTER n.orgId == @orgId AND n.kind == p.kind AND p.key IN n.normalizedAliases[*]
      FILTER n.normKey != p.key AND n.mergedInto == null
      LIMIT @limit
      RETURN n
  )
  FOR n IN found
    RETURN {{ key: p.key, id: n._key, kind: n.kind, name: n.name, normKey: n.normKey }}
"""

ALIAS_CARRIERS_CYPHER = f"""
UNWIND $pairs AS p
CALL {{
  WITH p
  MATCH (a:TaxonomyAlias {{orgId: $orgId, collection: p.partition, normalized: p.key}})-[:ALIAS_OF]->(n:{_LABEL})
  WHERE n.orgId = $orgId AND n.kind = p.kind AND n.normKey <> p.key AND n.mergedInto IS NULL
  RETURN n
  LIMIT $limit
}}
RETURN p.key AS key, n.id AS id, n.kind AS kind, n.name AS name, n.normKey AS normKey
"""

# A name followed by more words ("sam" -> "sam lee", never "samsung"): keys after
# ``key + " "`` on the (orgId, kind, normKey) index, bounded per prefix. The
# STARTS_WITH keeps the result exact whatever order the index collates in.
KEY_PREFIX_AQL = f"""
FOR p IN @prefixes
  LET found = (
    FOR n IN {_COLLECTION}
      FILTER n.orgId == @orgId AND n.kind == p.kind
      FILTER n.normKey >= p.low AND n.normKey < p.high
      FILTER STARTS_WITH(n.normKey, p.low)
      LIMIT @limit
      RETURN n
  )
  FOR n IN found
    RETURN {{ key: p.key, id: n._key, kind: n.kind, name: n.name, normKey: n.normKey }}
"""

KEY_PREFIX_CYPHER = f"""
UNWIND $prefixes AS p
CALL {{
  WITH p
  MATCH (n:{_LABEL})
  WHERE n.orgId = $orgId AND n.kind = p.kind AND n.normKey STARTS WITH p.low
  RETURN n
  LIMIT $limit
}}
RETURN p.key AS key, n.id AS id, n.kind AS kind, n.name AS name, n.normKey AS normKey
"""

# Mention edges between records a caller already resolved and the given entities,
# from the records' side so the edge index on ``_from`` serves it.
MENTIONS_IN_RECORDS_AQL = f"""
FOR recordId IN @recordIds
  FOR e IN {_EDGE}
    FILTER e._from == CONCAT("{_RECORDS}/", recordId) AND e.orgId == @orgId
    LET entityId = PARSE_IDENTIFIER(e._to).key
    FILTER entityId IN @entityIds
    LET names = LENGTH(
      FOR x IN NOT_NULL(e.extractedNames, [])
        FILTER IS_STRING(x) AND TRIM(x) != ""
        RETURN 1
    ) > 0
      ? e.extractedNames
      : (IS_STRING(e.extractedName) AND TRIM(e.extractedName) != "" ? [e.extractedName] : e.extractedNames)
    RETURN {{
      recordId: recordId, entityId: entityId, blockIndexes: e.blockIndexes,
      extractedNames: names, mentionCount: e.mentionCount
    }}
"""

MENTIONS_IN_RECORDS_CYPHER = f"""
MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL})
WHERE r.id IN $recordIds AND n.id IN $entityIds AND e.orgId = $orgId
RETURN r.id AS recordId, n.id AS entityId, e.blockIndexes AS blockIndexes,
       CASE
         WHEN any(x IN coalesce(e.extractedNames, []) WHERE x IS NOT NULL AND trim(toString(x)) <> '') THEN e.extractedNames
         WHEN e.extractedName IS NOT NULL AND trim(toString(e.extractedName)) <> '' THEN [e.extractedName]
         ELSE e.extractedNames
       END AS extractedNames,
       e.mentionCount AS mentionCount
"""

# Every named entity the given records mention, walked from the records' side of the
# edge index. A merged node is left out: its mentions moved to the node it merged into.
MENTIONS_FROM_RECORDS_AQL = f"""
FOR recordId IN @recordIds
  FOR e IN {_EDGE}
    FILTER e._from == CONCAT("{_RECORDS}/", recordId) AND e.orgId == @orgId
    LET node = DOCUMENT(e._to)
    FILTER node != null AND node.mergedInto == null
    LET names = LENGTH(
      FOR x IN NOT_NULL(e.extractedNames, [])
        FILTER IS_STRING(x) AND TRIM(x) != ""
        RETURN 1
    ) > 0
      ? e.extractedNames
      : (IS_STRING(e.extractedName) AND TRIM(e.extractedName) != "" ? [e.extractedName] : e.extractedNames)
    RETURN {{recordId: recordId, entityId: node._key, kind: node.kind, extractedNames: names}}
"""

MENTIONS_FROM_RECORDS_CYPHER = f"""
MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL})
WHERE r.id IN $recordIds AND e.orgId = $orgId AND n.mergedInto IS NULL
RETURN r.id AS recordId, n.id AS entityId, n.kind AS kind,
       CASE
         WHEN any(x IN coalesce(e.extractedNames, []) WHERE x IS NOT NULL AND trim(toString(x)) <> '') THEN e.extractedNames
         WHEN e.extractedName IS NOT NULL AND trim(toString(e.extractedName)) <> '' THEN [e.extractedName]
         ELSE e.extractedNames
       END AS extractedNames
"""

# ``e._to IN`` is served by the edge index; a key computed from ``_to`` would scan
# every mention edge of every org.
NODE_RECORDS_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._to IN @targets
  FILTER e.orgId == @orgId
  COLLECT recordId = PARSE_IDENTIFIER(e._from).key
  LIMIT @limit
  RETURN recordId
"""

NODE_RECORDS_CYPHER = f"""
MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL})
WHERE n.id IN $keys AND e.orgId = $orgId
RETURN DISTINCT r.id AS recordId
LIMIT $limit
"""

# The same predicate checked from a bounded set of records, over the edge index on
# ``_from``, for when its unrestricted match was too large to list.
NODE_RECORDS_WITHIN_AQL = f"""
FOR recordId IN @candidates
  FOR e IN {_EDGE}
    FILTER e._from == CONCAT("{_RECORDS}/", recordId) AND e.orgId == @orgId
    LET n = DOCUMENT(e._to)
    FILTER n != null
    FILTER LENGTH(@ids) == 0 OR n._key IN @ids
{_NODE_FILTERS_AQL}
    COLLECT matched = recordId
    RETURN matched
"""

NODE_RECORDS_WITHIN_CYPHER = f"""
MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL})
WHERE r.id IN $candidates AND e.orgId = $orgId
  AND (size($ids) = 0 OR n.id IN $ids)
  AND (size($kinds) = 0 OR n.kind IN $kinds)
  AND ($prefix = "" OR toLower(n.name) STARTS WITH $prefix)
RETURN DISTINCT r.id AS recordId
"""

VALUE_RECORDS_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.orgId == @orgId
  FILTER NOT @within OR v.recordId IN @candidates
{_VALUE_FILTERS_AQL}
  COLLECT recordId = v.recordId
  LIMIT @limit
  RETURN recordId
"""

VALUE_RECORDS_CYPHER = f"""
MATCH (v:{_VALUE_LABEL} {{orgId: $orgId}})
{_VALUE_FILTERS_CYPHER}
  AND (NOT $within OR v.recordId IN $candidates)
RETURN DISTINCT v.recordId AS recordId
LIMIT $limit
"""

# For each record among ``recordIds`` with a date value overlapping [dateStart, dateEnd):
# whether one names a date in it (starts in it, spans no more than @maxSpan), and the
# narrowest span of those overlapping it. On the value-mention record index.
DATE_SPANS_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.recordId IN @recordIds AND v.orgId == @orgId
  FILTER v.startMs != null AND v.startMs < @dateEnd AND v.endMs > @dateStart
  COLLECT recordId = v.recordId AGGREGATE
    span = MIN(v.endMs - v.startMs),
    named = MAX(v.startMs >= @dateStart AND v.endMs - v.startMs <= @maxSpan ? 1 : 0)
  RETURN {{ recordId, span, named }}
"""

DATE_SPANS_CYPHER = f"""
MATCH (v:{_VALUE_LABEL})
WHERE v.recordId IN $recordIds AND v.orgId = $orgId
  AND v.startMs IS NOT NULL AND v.startMs < $dateEnd AND v.endMs > $dateStart
RETURN v.recordId AS recordId, min(v.endMs - v.startMs) AS span,
  max(CASE WHEN v.startMs >= $dateStart AND v.endMs - v.startMs <= $maxSpan THEN 1 ELSE 0 END) AS named
"""
# A one-day question still counts a whole-day value as naming it, however its end is written.
_MIN_DATE_SPAN_MS = 86_400_000

# Trashed records never come back from an entity filter.
RECORD_HITS_AQL = f"""
FOR recordId IN @recordIds
  LET r = DOCUMENT("{_RECORDS}", recordId)
  FILTER r != null AND r.isDeleted != true AND r.orgId == @orgId
  RETURN {{
    recordId: r._key, virtualRecordId: r.virtualRecordId, connectorId: r.connectorId,
    recordType: r.recordType, sortTs: r.sourceLastModifiedTimestamp || r.updatedAtTimestamp || 0
  }}
"""

RECORD_HITS_CYPHER = f"""
MATCH (r:{_RECORD_LABEL})
WHERE r.id IN $recordIds AND r.orgId = $orgId AND coalesce(r.isDeleted, false) = false
RETURN r.id AS recordId, r.virtualRecordId AS virtualRecordId, r.connectorId AS connectorId,
       r.recordType AS recordType,
       CASE WHEN coalesce(r.sourceLastModifiedTimestamp, 0) <> 0 THEN r.sourceLastModifiedTimestamp
            ELSE coalesce(r.updatedAtTimestamp, 0) END AS sortTs
"""

# The values of already-checked records that satisfy one value constraint, to
# show why a record matched: a record's largest few (latest, for dates).
VALUES_IN_RECORDS_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.recordId IN @recordIds AND v.orgId == @orgId AND v.name != null
{_VALUE_FILTERS_AQL}
  COLLECT recordId = v.recordId INTO named = {{
    name: v.name, size: NOT_NULL(v.amountHighFloat, v.amountFloat, v.siValue, v.numericValue, v.startMs, 0)
  }}
  RETURN {{
    recordId: recordId,
    names: (FOR value IN named SORT value.size DESC, value.name LIMIT @perRecord RETURN value.name)
  }}
"""

VALUES_IN_RECORDS_CYPHER = f"""
MATCH (v:{_VALUE_LABEL})
WHERE v.recordId IN $recordIds AND v.orgId = $orgId AND v.name IS NOT NULL
WITH v
{_VALUE_FILTERS_CYPHER}
WITH v ORDER BY coalesce(v.amountHighFloat, v.amountFloat, v.siValue, v.numericValue, v.startMs, 0) DESC, v.name
WITH v.recordId AS recordId, collect(v.name) AS named
RETURN recordId, named[0..$perRecord] AS names
"""

DELETE_STALE_VALUES_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.recordId == @recordId AND v._key NOT IN @keys
  REMOVE v IN {_VALUES}
"""

UPSERT_VALUES_AQL = f"""
FOR doc IN @docs
  INSERT doc INTO {_VALUES} OPTIONS {{ overwriteMode: "replace" }}
"""

DELETE_STALE_VALUES_CYPHER = f"""
MATCH (v:{_VALUE_LABEL} {{recordId: $recordId}})
WHERE NOT v.id IN $keys
DETACH DELETE v
"""

UPSERT_VALUES_CYPHER = f"""
UNWIND $docs AS doc
MERGE (v:{_VALUE_LABEL} {{id: doc.id}})
SET v = doc
"""

RECORD_VALUES_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.recordId == @recordId
  RETURN v
"""

RECORD_VALUES_CYPHER = f"""
MATCH (v:{_VALUE_LABEL} {{recordId: $recordId}})
RETURN v {{.*}} AS entity
"""

# Rows of a deleted record: reads already skip them, since every read joins the record.
DANGLING_VALUES_AQL = f"""
FOR v IN {_VALUES}
  FILTER v.orgId == @orgId
  FILTER DOCUMENT("{_RECORDS}", v.recordId) == null
  LIMIT @batch
  REMOVE v IN {_VALUES}
  RETURN 1
"""

DANGLING_VALUES_CYPHER = f"""
MATCH (v:{_VALUE_LABEL} {{orgId: $orgId}})
WHERE NOT EXISTS {{ MATCH (:{_RECORD_LABEL} {{id: v.recordId}}) }}
WITH v LIMIT $batch
DETACH DELETE v
RETURN count(*) AS removed
"""

RECORD_ENTITIES_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._from == CONCAT("{_RECORDS}/", @recordId)
  FOR n IN {_COLLECTION}
    FILTER n._id == e._to
    RETURN MERGE(n, {{ mentionCount: e.mentionCount, blockIndexes: e.blockIndexes }})
"""

RECORD_ENTITIES_CYPHER = f"""
MATCH (r:{_RECORD_LABEL} {{id: $recordId}})-[e:{_REL}]->(n:{_LABEL})
RETURN n {{.*, mentionCount: e.mentionCount, blockIndexes: e.blockIndexes}} AS entity
"""

COPY_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._from == CONCAT("{_RECORDS}/", @source)
  LET target = CONCAT("{_RECORDS}/", @target)
  FILTER DOCUMENT(target).orgId == e.orgId
  UPSERT {{ _from: target, _to: e._to }}
  INSERT MERGE(UNSET(e, "_key", "_id", "_rev", "_from"), {{ _from: target, _to: e._to }})
  UPDATE UNSET(e, "_key", "_id", "_rev", "_from", "_to")
  IN {_EDGE}
  RETURN 1
"""

COPY_CYPHER = f"""
MATCH (src:{_RECORD_LABEL} {{id: $source}})-[e:{_REL}]->(n:{_LABEL})
MATCH (dst:{_RECORD_LABEL} {{id: $target}})
WHERE dst.orgId = e.orgId
MERGE (dst)-[c:{_REL}]->(n)
ON CREATE SET c = properties(e)
ON MATCH SET c += properties(e)
RETURN count(c) AS copied
"""

# A null cutoff matches any orphan at once; a cutoff matches only nodes that were
# marked orphaned at or before it and still have no mention. ``@ids`` narrows the
# delete to candidates found earlier; each one is checked again here. ``@skipKinds``
# leaves out kinds the caller cannot clean up after. A merged node has no mention
# by design and stays: it is the redirect an old key or stored id still follows.
_ORPHAN_FILTER_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId
  FILTER @ids == null OR n._key IN @ids
  FILTER @skipKinds == null OR n.kind NOT IN @skipKinds
  FILTER n.mergedInto == null
  FILTER @cutoff == null OR (n.orphanedAt != null AND n.orphanedAt <= @cutoff)
  FILTER LENGTH(FOR e IN {_EDGE} FILTER e._to == n._id LIMIT 1 RETURN 1) == 0
  LIMIT @batch"""

FIND_ORPHANS_AQL = _ORPHAN_FILTER_AQL + """
  RETURN n._key
"""

ORPHAN_AQL = _ORPHAN_FILTER_AQL + f"""
  REMOVE n IN {_COLLECTION}
  RETURN OLD._key
"""

_ORPHAN_FILTER_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
WHERE ($ids IS NULL OR n.id IN $ids)
  AND ($skipKinds IS NULL OR NOT n.kind IN $skipKinds)
  AND n.mergedInto IS NULL
  AND ($cutoff IS NULL OR (n.orphanedAt IS NOT NULL AND n.orphanedAt <= $cutoff))
  AND NOT (n)<-[:{_REL}]-()
WITH n LIMIT $batch"""

FIND_ORPHANS_CYPHER = _ORPHAN_FILTER_CYPHER + """
RETURN n.id AS id
"""

# Neo4j reads committed data without a snapshot and does not check a match again
# once it holds a lock. So the delete locks each candidate first and then checks
# it again: a writer's claim or link that committed meanwhile is visible under the
# lock, and the node stays. An alias node can name several entities; only this
# node's links go, and the alias only once nothing else uses it.
ORPHAN_CYPHER = _ORPHAN_FILTER_CYPHER + f"""
SET n._sweepLock = true
WITH n, ($cutoff IS NULL OR (n.orphanedAt IS NOT NULL AND n.orphanedAt <= $cutoff))
  AND NOT (n)<-[:{_REL}]-() AS orphaned
REMOVE n._sweepLock
WITH n WHERE orphaned
OPTIONAL MATCH (a:TaxonomyAlias {{orgId: $orgId}})-[link:ALIAS_OF]->(n)
WHERE a.collection STARTS WITH $aliasPrefix
WITH n, n.id AS id, collect(link) AS links, collect(a) AS aliases
FOREACH (link IN links | DELETE link)
DETACH DELETE n
WITH id, aliases
CALL {{
  WITH aliases
  UNWIND aliases AS alias
  WITH DISTINCT alias
  WHERE NOT (alias)-[:ALIAS_OF]->()
  DETACH DELETE alias
}}
RETURN id
"""

MARK_ORPHANS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId AND n.orphanedAt == null AND n.mergedInto == null
  FILTER LENGTH(FOR e IN {_EDGE} FILTER e._to == n._id LIMIT 1 RETURN 1) == 0
  LIMIT @batch
  UPDATE n WITH {{ orphanedAt: @now }} IN {_COLLECTION}
  RETURN 1
"""

MARK_ORPHANS_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
WHERE n.orphanedAt IS NULL AND n.mergedInto IS NULL AND NOT (n)<-[:{_REL}]-()
WITH n LIMIT $batch
SET n.orphanedAt = $now
RETURN count(n) AS marked
"""

CLEAR_ORPHAN_MARKS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId AND n.orphanedAt != null
  FILTER LENGTH(FOR e IN {_EDGE} FILTER e._to == n._id LIMIT 1 RETURN 1) > 0
  LIMIT @batch
  UPDATE n WITH {{ orphanedAt: null }} IN {_COLLECTION}
  RETURN 1
"""

CLEAR_ORPHAN_MARKS_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
WHERE n.orphanedAt IS NOT NULL AND (n)<-[:{_REL}]-()
WITH n LIMIT $batch
SET n.orphanedAt = null
RETURN count(n) AS cleared
"""

# ArangoDB removes a node without its edges, so an edge committed while the node
# was swept points at nothing. The target is checked again: a writer may have
# created the node anew, and its edge is then a live mention. A writer commits the
# node before the edge, so a snapshot holding the new edge also holds the node.
DANGLING_MENTIONS_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._to IN @targets
  FILTER DOCUMENT(e._to) == null
  REMOVE e IN {_EDGE}
  RETURN 1
"""

DANGLING_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  FILTER e._from IN @sources AND e.orgId == @orgId
  FILTER DOCUMENT(e._from) == null
  REMOVE e IN {_SAME_AS}
  RETURN 1
"""

SCAN_DANGLING_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  FILTER e.orgId == @orgId
  FILTER DOCUMENT(e._from) == null
  LIMIT @batch
  REMOVE e IN {_SAME_AS}
  RETURN 1
"""

DEDUPE_MENTIONS_AQL = f"""
FOR e IN {_EDGE}
  COLLECT source = e._from, target = e._to INTO group = e
  FILTER LENGTH(group) > 1
  LET keep = FIRST(FOR g IN group SORT g.updatedAtTimestamp DESC, g._key DESC LIMIT 1 RETURN g._key)
  FOR g IN group
    FILTER g._key != keep
    REMOVE g IN {_EDGE}
"""

DEDUPE_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  COLLECT source = e._from, target = e._to INTO group = e
  FILTER LENGTH(group) > 1
  LET keep = FIRST(FOR g IN group SORT g.updatedAtTimestamp DESC, g._key DESC LIMIT 1 RETURN g._key)
  FOR g IN group
    FILTER g._key != keep
    REMOVE g IN {_SAME_AS}
"""

# A persist that failed is retried with exponential backoff: each failure doubles
# the wait from the base, up to the cap.
SCHEDULE_RETRY_AQL = f"""
LET old = DOCUMENT("{_RETRIES}", @recordId)
LET before = MAX([old == null ? 0 : old.attempts, @attemptsSoFar])
LET due = @now + MIN([@maxBackoffMs, @baseBackoffMs * POW(2, before)])
UPSERT {{ _key: @recordId }}
INSERT {{ _key: @recordId, orgId: @orgId, recordId: @recordId, attempts: before + 1, dueAt: due,
         lastError: @error, createdAtTimestamp: @now, updatedAtTimestamp: @now }}
UPDATE {{ attempts: before + 1, dueAt: due, lastError: @error, updatedAtTimestamp: @now }}
IN {_RETRIES}
RETURN NEW.attempts
"""

SCHEDULE_RETRY_CYPHER = f"""
MERGE (r:{_RETRY_LABEL} {{id: $recordId}})
ON CREATE SET r.orgId = $orgId, r.recordId = $recordId, r.attempts = 0, r.createdAtTimestamp = $now
WITH r, CASE WHEN r.attempts > $attemptsSoFar THEN r.attempts ELSE $attemptsSoFar END AS before
SET r.attempts = before + 1,
    r.dueAt = $now + toInteger(CASE WHEN $baseBackoffMs * (2.0 ^ before) > $maxBackoffMs
                                     THEN $maxBackoffMs ELSE $baseBackoffMs * (2.0 ^ before) END),
    r.lastError = $error,
    r.updatedAtTimestamp = $now
RETURN r.attempts AS attempts
"""

# A re-extraction (``reextract``) is a pending job on the same marker: the record's
# stored extraction left text unread, so its entities are extracted again from its
# stored blocks. It is due now and, like a retry, is dropped by any normal write of
# the record (that write extracted afresh). A pending persist retry it replaces does
# not pass on its failure count: a retry may have more failures than a re-extraction
# is allowed, and the job would be dropped before it ran.
SCHEDULE_REEXTRACT_AQL = f"""
LET old = DOCUMENT("{_RETRIES}", @recordId)
UPSERT {{ _key: @recordId }}
INSERT {{ _key: @recordId, orgId: @orgId, recordId: @recordId, attempts: 0, dueAt: @now, reextract: true,
         createdAtTimestamp: @now, updatedAtTimestamp: @now }}
UPDATE {{ reextract: true, attempts: old.reextract == true ? old.attempts : 0,
          dueAt: MIN([old.dueAt, @now]), updatedAtTimestamp: @now }}
IN {_RETRIES}
RETURN NEW.dueAt
"""

SCHEDULE_REEXTRACT_CYPHER = f"""
MERGE (r:{_RETRY_LABEL} {{id: $recordId}})
ON CREATE SET r.orgId = $orgId, r.recordId = $recordId, r.attempts = 0, r.dueAt = $now,
              r.createdAtTimestamp = $now
SET r.attempts = CASE WHEN coalesce(r.reextract, false) THEN r.attempts ELSE 0 END,
    r.reextract = true,
    r.dueAt = CASE WHEN r.dueAt < $now THEN r.dueAt ELSE $now END,
    r.updatedAtTimestamp = $now
RETURN r.dueAt AS dueAt
"""

# A reprojection (an operator writing every stored extraction again) is a persist
# retry that nothing failed: due now, no failure counted. A record that already has
# a pending retry or re-extraction keeps it, since that writes the record anyway.
SCHEDULE_REPROJECT_AQL = f"""
INSERT {{ _key: @recordId, orgId: @orgId, recordId: @recordId, attempts: 0, dueAt: @now,
         lastError: "reproject", createdAtTimestamp: @now, updatedAtTimestamp: @now }}
INTO {_RETRIES} OPTIONS {{ overwriteMode: "ignore" }}
"""

SCHEDULE_REPROJECT_CYPHER = f"""
MERGE (r:{_RETRY_LABEL} {{id: $recordId}})
ON CREATE SET r.orgId = $orgId, r.recordId = $recordId, r.attempts = 0, r.dueAt = $now,
              r.lastError = "reproject", r.createdAtTimestamp = $now, r.updatedAtTimestamp = $now
"""

DUE_RETRIES_AQL = f"""
FOR r IN {_RETRIES}
  FILTER r.dueAt <= @now AND (r.reextract == true) == @reextract
  SORT r.dueAt
  LIMIT @limit
  RETURN {{ recordId: r._key, orgId: r.orgId, attempts: r.attempts, dueAt: r.dueAt }}
"""

DUE_RETRIES_CYPHER = f"""
MATCH (r:{_RETRY_LABEL})
WHERE r.dueAt <= $now AND coalesce(r.reextract, false) = $reextract
RETURN r.id AS recordId, r.orgId AS orgId, r.attempts AS attempts, r.dueAt AS dueAt
ORDER BY r.dueAt
LIMIT $limit
"""

# Only while the due time is the one the caller read: a failure rescheduled
# meanwhile keeps its retry.
CLEAR_RETRY_AQL = f"""
FOR r IN {_RETRIES}
  FILTER r._key == @recordId AND (@dueAt == null OR r.dueAt == @dueAt)
  REMOVE r IN {_RETRIES}
  RETURN 1
"""

CLEAR_RETRY_CYPHER = f"""
MATCH (r:{_RETRY_LABEL} {{id: $recordId}})
WHERE $dueAt IS NULL OR r.dueAt = $dueAt
DELETE r
RETURN 1 AS removed
"""

_validator = NodeSchemaValidator()

PERSIST_RETRY_BASE_MS = 60_000
PERSIST_RETRY_MAX_MS = 6 * 60 * 60 * 1000

REDIRECTS_AQL = f"""
FOR id IN @ids
  LET n = DOCUMENT("{_COLLECTION}", id)
  FILTER n != null AND n.orgId == @orgId AND n.{MERGED_INTO_FIELD} != null
  RETURN {{ id: n._key, mergedInto: n.{MERGED_INTO_FIELD} }}
"""

REDIRECTS_CYPHER = f"""
MATCH (n:{_LABEL})
WHERE n.id IN $ids AND n.orgId = $orgId AND n.{MERGED_INTO_FIELD} IS NOT NULL
RETURN n.id AS id, n.{MERGED_INTO_FIELD} AS mergedInto
"""

MATCHED_KEYS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId
  FILTER LENGTH(@ids) == 0 OR n._key IN @ids
{_NODE_FILTERS_AQL}
  LIMIT @limit
  RETURN n._key
"""

MATCHED_KEYS_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
{_NODE_FILTERS_CYPHER}
  AND (size($ids) = 0 OR n.id IN $ids)
RETURN n.id AS id
LIMIT $limit
"""

PAGE_CONSOLIDATION_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId AND n.{MERGED_INTO_FIELD} == null
  FILTER LENGTH(@kinds) == 0 OR n.kind IN @kinds
  FILTER @afterKey == "" OR n._key > @afterKey
  SORT n._key
  LIMIT @limit
  RETURN {{
    id: n._key, kind: n.kind, name: n.name, normKey: n.normKey,
    aliases: NOT_NULL(n.aliases, []),
    normalizedAliases: NOT_NULL(n.normalizedAliases, []),
    createdAtTimestamp: NOT_NULL(n.createdAtTimestamp, 0)
  }}
"""

PAGE_CONSOLIDATION_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
WHERE n.{MERGED_INTO_FIELD} IS NULL
  AND (size($kinds) = 0 OR n.kind IN $kinds)
  AND ($afterKey = "" OR n.id > $afterKey)
RETURN n.id AS id, n.kind AS kind, n.name AS name, n.normKey AS normKey,
       coalesce(n.aliases, []) AS aliases,
       coalesce(n.normalizedAliases, []) AS normalizedAliases,
       coalesce(n.createdAtTimestamp, 0) AS createdAtTimestamp
ORDER BY n.id
LIMIT $limit
"""

SHARED_RECORDS_AQL = f"""
FOR p IN @pairs
  LET leftNode = DOCUMENT("{_COLLECTION}", p.left)
  LET rightNode = DOCUMENT("{_COLLECTION}", p.right)
  LET rows = (
    leftNode != null AND rightNode != null
    AND leftNode.orgId == @orgId AND rightNode.orgId == @orgId
    AND leftNode.{MERGED_INTO_FIELD} == null AND rightNode.{MERGED_INTO_FIELD} == null
  ) ? (
    FOR e1 IN {_EDGE}
      FILTER e1._to == CONCAT("{_COLLECTION}/", p.left) AND e1.orgId == @orgId
      FOR e2 IN {_EDGE}
        FILTER e2._from == e1._from AND e2._to == CONCAT("{_COLLECTION}/", p.right) AND e2.orgId == @orgId
        LET r = DOCUMENT(e1._from)
        FILTER r != null AND r.orgId == @orgId AND {aql_live_record("r")}
        SORT NOT_NULL(r.sourceLastModifiedTimestamp, r.updatedAtTimestamp, 0) DESC, r._key ASC
        LIMIT @limit
        RETURN {{
          recordId: r._key,
          recordName: NOT_NULL(r.recordName, ""),
          leftNames: NOT_NULL(e1.extractedNames, []),
          rightNames: NOT_NULL(e2.extractedNames, [])
        }}
  ) : []
  FOR row IN rows
    RETURN MERGE(row, {{ leftId: p.left, rightId: p.right }})
"""

SHARED_RECORDS_CYPHER = f"""
UNWIND $pairs AS p
CALL {{
  WITH p
  MATCH (r:{_RECORD_LABEL})-[e1:{_REL}]->(n1:{_LABEL} {{id: p.left, orgId: $orgId}})
  MATCH (r)-[e2:{_REL}]->(n2:{_LABEL} {{id: p.right, orgId: $orgId}})
  WHERE r.orgId = $orgId AND {cypher_live_record("r")}
    AND e1.orgId = $orgId AND e2.orgId = $orgId
    AND n1.{MERGED_INTO_FIELD} IS NULL AND n2.{MERGED_INTO_FIELD} IS NULL
  WITH r, e1, e2
  ORDER BY coalesce(r.sourceLastModifiedTimestamp, r.updatedAtTimestamp, 0) DESC, r.id ASC
  LIMIT $limit
  RETURN r.id AS recordId, coalesce(r.recordName, "") AS recordName,
         coalesce(e1.extractedNames, []) AS leftNames, coalesce(e2.extractedNames, []) AS rightNames
}}
RETURN p.left AS leftId, p.right AS rightId, recordId, recordName, leftNames, rightNames
"""

SAMPLE_RECORDS_AQL = f"""
FOR eid IN @entityIds
  LET entity = DOCUMENT("{_COLLECTION}", eid)
  FILTER entity != null AND entity.orgId == @orgId AND entity.{MERGED_INTO_FIELD} == null
  LET rows = (
    FOR e IN {_EDGE}
      FILTER e._to == CONCAT("{_COLLECTION}/", eid) AND e.orgId == @orgId
      LET r = DOCUMENT(e._from)
      FILTER r != null AND r.orgId == @orgId AND {aql_live_record("r")}
      SORT NOT_NULL(r.sourceLastModifiedTimestamp, r.updatedAtTimestamp, 0) DESC, r._key ASC
      LIMIT @limit
      RETURN {{
        entityId: eid,
        recordId: r._key,
        recordName: NOT_NULL(r.recordName, ""),
        names: NOT_NULL(e.extractedNames, [])
      }}
  )
  FOR row IN rows
    RETURN row
"""

SAMPLE_RECORDS_CYPHER = f"""
UNWIND $entityIds AS eid
CALL {{
  WITH eid
  MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL} {{id: eid, orgId: $orgId}})
  WHERE r.orgId = $orgId AND e.orgId = $orgId AND {cypher_live_record("r")} AND n.{MERGED_INTO_FIELD} IS NULL
  WITH r, e
  ORDER BY coalesce(r.sourceLastModifiedTimestamp, r.updatedAtTimestamp, 0) DESC, r.id ASC
  LIMIT $limit
  RETURN r.id AS recordId, coalesce(r.recordName, "") AS recordName,
         coalesce(e.extractedNames, []) AS names
}}
RETURN eid AS entityId, recordId, recordName, names
"""

RECORD_COMENTIONS_AQL = f"""
FOR rid IN @recordIds
  LET rec = DOCUMENT(CONCAT("{_RECORDS}/", rid))
  FILTER rec != null AND rec.orgId == @orgId AND {aql_live_record("rec")}
  LET checkedKeys = (
    FOR se IN {_EDGE}
      FILTER se._from == rec._id AND se.orgId == @orgId
      LET sn = DOCUMENT(se._to)
      FILTER sn != null AND sn.orgId == @orgId AND sn.{MERGED_INTO_FIELD} == null AND sn._key IN @sampleKeys
      RETURN DISTINCT sn._key
  )
  FOR e IN {_EDGE}
    FILTER e._from == CONCAT("{_RECORDS}/", rid) AND e.orgId == @orgId
    LET c = DOCUMENT(e._to)
    FILTER c != null AND c.orgId == @orgId AND c.{MERGED_INTO_FIELD} == null
    FILTER LENGTH(
      FOR deg IN {_EDGE}
        FILTER deg._to == c._id AND deg.orgId == @orgId
        LIMIT @bridgeLimit
        RETURN 1
    ) <= @maxBridgeDegree
    RETURN {{ recordId: rid, id: c._key, kind: c.kind, name: c.name, checkedKeys: checkedKeys }}
"""

RECORD_COMENTIONS_CYPHER = f"""
UNWIND $recordIds AS rid
MATCH (r:{_RECORD_LABEL} {{id: rid, orgId: $orgId}})-[e:{_REL}]->(c:{_LABEL})
WHERE r.orgId = $orgId AND {cypher_live_record("r")} AND e.orgId = $orgId AND c.orgId = $orgId AND c.{MERGED_INTO_FIELD} IS NULL
CALL {{
  WITH c
  MATCH (:{_RECORD_LABEL})-[deg:{_REL}]->(c)
  WHERE deg.orgId = $orgId
  WITH deg LIMIT $bridgeLimit
  RETURN count(deg) AS degCount
}}
WITH r, rid, c, degCount
WHERE degCount <= $maxBridgeDegree
CALL {{
  WITH r
  MATCH (r)-[se:{_REL}]->(sn:{_LABEL})
  WHERE se.orgId = $orgId AND sn.orgId = $orgId AND sn.{MERGED_INTO_FIELD} IS NULL AND sn.id IN $sampleKeys
  RETURN collect(DISTINCT sn.id) AS checkedKeys
}}
RETURN rid AS recordId, c.id AS id, c.kind AS kind, c.name AS name, checkedKeys AS checkedKeys
"""

FLATTEN_REDIRECTS_AQL = f"""
FOR n IN {_COLLECTION}
  FILTER n.orgId == @orgId AND n.{MERGED_INTO_FIELD} == @loserKey AND n._key != @winnerKey
  UPDATE n WITH {{ {MERGED_INTO_FIELD}: @winnerKey, updatedAtTimestamp: @now }} IN {_COLLECTION}
  RETURN 1
"""

FLATTEN_REDIRECTS_CYPHER = f"""
MATCH (n:{_LABEL} {{orgId: $orgId}})
WHERE n.{MERGED_INTO_FIELD} = $loserKey AND n.id <> $winnerKey
SET n.{MERGED_INTO_FIELD} = $winnerKey, n.updatedAtTimestamp = $now
RETURN count(n) AS updated
"""

MEMBERSHIP_AQL = f"""
FOR eid IN @entityIds
  LET recs = (
    FOR e IN {_EDGE}
      FILTER e._to == CONCAT("{_COLLECTION}/", eid) AND e.orgId == @orgId
      LET r = DOCUMENT(e._from)
      FILTER r != null AND r.orgId == @orgId AND {aql_live_record("r")}
      RETURN r
  )
  RETURN {{
    id: eid,
    connectorIds: UNIQUE(FOR r IN recs FILTER r.connectorId != null AND r.connectorId != "" SORT r.connectorId RETURN r.connectorId),
    recordGroupIds: UNIQUE(FOR r IN recs FILTER r.recordGroupId != null AND r.recordGroupId != "" SORT r.recordGroupId RETURN r.recordGroupId)
  }}
"""

MEMBERSHIP_CYPHER = f"""
UNWIND $entityIds AS eid
CALL {{
  WITH eid
  OPTIONAL MATCH (r:{_RECORD_LABEL})-[e:{_REL}]->(n:{_LABEL} {{id: eid, orgId: $orgId}})
  WHERE e.orgId = $orgId AND r.orgId = $orgId AND {cypher_live_record("r")}
  RETURN collect(DISTINCT CASE WHEN r.connectorId IS NOT NULL AND r.connectorId <> "" THEN r.connectorId END) AS connectorIds,
         collect(DISTINCT CASE WHEN r.recordGroupId IS NOT NULL AND r.recordGroupId <> "" THEN r.recordGroupId END) AS recordGroupIds
}}
RETURN eid AS id, connectorIds, recordGroupIds
"""

SYNC_SAME_AS_AQL = f"""
FOR link IN @links
  LET ne = DOCUMENT("{_COLLECTION}", link.entityId)
  LET org = DOCUMENT("{_ORGS}", link.organizationId)
  FILTER ne != null AND ne.orgId == @orgId AND ne.{MERGED_INTO_FIELD} == null
  FILTER org != null AND org.isExternal == true AND org.parentOrgId == @orgId
  UPSERT {{ _from: ne._id, _to: org._id }}
  INSERT {{
    _from: ne._id, _to: org._id, orgId: @orgId,
    normalizedName: link.normalizedName, linkSource: link.linkSource,
    createdAtTimestamp: @now, updatedAtTimestamp: @now
  }}
  UPDATE {{ normalizedName: link.normalizedName, linkSource: link.linkSource, updatedAtTimestamp: @now }}
  IN {_SAME_AS}
  RETURN CONCAT(ne._key, "\x1f", org._key)
"""

PRUNE_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  FILTER e._from IN @sources AND e.orgId == @orgId
  LET eid = PARSE_IDENTIFIER(e._from).key
  LET oid = PARSE_IDENTIFIER(e._to).key
  FILTER CONCAT(eid, "\x1f", oid) NOT IN @keepPairs
  REMOVE e IN {_SAME_AS}
  RETURN 1
"""

SYNC_SAME_AS_CYPHER = f"""
UNWIND $links AS link
MATCH (ne:{_LABEL} {{id: link.entityId, orgId: $orgId}})
MATCH (org:{_ORG_LABEL} {{id: link.organizationId}})
WHERE ne.{MERGED_INTO_FIELD} IS NULL AND org.isExternal = true AND org.parentOrgId = $orgId
MERGE (ne)-[r:{_SAME_AS_REL}]->(org)
ON CREATE SET r.orgId = $orgId, r.normalizedName = link.normalizedName,
              r.linkSource = link.linkSource, r.createdAtTimestamp = $now, r.updatedAtTimestamp = $now
ON MATCH SET r.normalizedName = link.normalizedName, r.linkSource = link.linkSource, r.updatedAtTimestamp = $now
RETURN collect(DISTINCT ne.id + "\x1f" + org.id) AS keepPairs
"""

PRUNE_SAME_AS_CYPHER = f"""
UNWIND $pruneIds AS eid
MATCH (ne:{_LABEL} {{id: eid, orgId: $orgId}})-[r:{_SAME_AS_REL}]->(org:{_ORG_LABEL})
WHERE r.orgId = $orgId AND NOT (ne.id + "\x1f" + org.id) IN $keepPairs
DELETE r
RETURN count(r) AS pruned
"""

LINKED_ORGS_AQL = f"""
FOR eid IN @entityIds
  LET ne = DOCUMENT("{_COLLECTION}", eid)
  FILTER ne != null AND ne.orgId == @orgId AND ne.{MERGED_INTO_FIELD} == null
  FOR org, e IN 1..1 OUTBOUND ne {_SAME_AS}
    FILTER e.orgId == @orgId AND org != null AND org.isExternal == true AND org.parentOrgId == @orgId
    SORT eid ASC, org._key ASC
    RETURN {{
      entityId: eid,
      organizationId: org._key,
      name: org.name,
      normalizedName: org.normalizedName
    }}
"""

LINKED_ORGS_CYPHER = f"""
UNWIND $entityIds AS eid
MATCH (ne:{_LABEL} {{id: eid, orgId: $orgId}})-[e:{_SAME_AS_REL}]->(org:{_ORG_LABEL})
WHERE ne.{MERGED_INTO_FIELD} IS NULL AND e.orgId = $orgId
  AND org.isExternal = true AND org.parentOrgId = $orgId
RETURN eid AS entityId, org.id AS organizationId, org.name AS name, org.normalizedName AS normalizedName
ORDER BY entityId, organizationId
"""

LINKED_NAMED_ENTITIES_AQL = f"""
FOR oid IN @orgIds
  LET org = DOCUMENT("{_ORGS}", oid)
  FILTER org != null AND org.isExternal == true AND org.parentOrgId == @orgId
  FOR ne, e IN 1..1 INBOUND org {_SAME_AS}
    FILTER e.orgId == @orgId AND ne != null AND ne.orgId == @orgId AND ne.{MERGED_INTO_FIELD} == null
    SORT oid ASC, ne._key ASC
    RETURN {{
      organizationId: oid,
      entityId: ne._key,
      kind: ne.kind,
      name: ne.name,
      normKey: ne.normKey
    }}
"""

LINKED_NAMED_ENTITIES_CYPHER = f"""
UNWIND $orgIds AS oid
MATCH (ne:{_LABEL})-[e:{_SAME_AS_REL}]->(org:{_ORG_LABEL} {{id: oid}})
WHERE org.isExternal = true AND org.parentOrgId = $orgId
  AND e.orgId = $orgId AND ne.orgId = $orgId AND ne.{MERGED_INTO_FIELD} IS NULL
RETURN oid AS organizationId, ne.id AS entityId, ne.kind AS kind, ne.name AS name, ne.normKey AS normKey
ORDER BY organizationId, entityId
"""

MOVE_MENTIONS_COUNT_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  LET rec = DOCUMENT(e._from)
  FILTER rec != null AND rec.orgId == @orgId
  COLLECT WITH COUNT INTO n
  RETURN n
"""

MOVE_MENTIONS_COUNT_CYPHER = f"""
MATCH (r:{_RECORD_LABEL} {{orgId: $orgId}})-[e:{_REL} {{orgId: $orgId}}]->(:{_LABEL} {{id: $fromKey, orgId: $orgId}})
WHERE $onlyMergedFrom IS NULL OR e.mergedFrom = $onlyMergedFrom
RETURN count(e) AS moved
"""

MOVE_MENTIONS_TARGET_AQL = "LET t = DOCUMENT(@toId) RETURN t == null ? null : { orgId: t.orgId, mergedInto: t.mergedInto }"

MOVE_MENTIONS_TARGET_CYPHER = f"""
MATCH (t:{_LABEL} {{id: $toKey}})
RETURN count(t) AS n, head(collect(t.orgId)) AS orgId, head(collect(t.{MERGED_INTO_FIELD})) AS mergedInto
"""

MOVE_MENTIONS_FIND_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  LET rec = DOCUMENT(e._from)
  FILTER rec != null AND rec.orgId == @orgId
  LIMIT @batch
  RETURN e._key
"""

MOVE_MENTIONS_FIND_CYPHER = f"""
MATCH (r:{_RECORD_LABEL} {{orgId: $orgId}})-[e:{_REL} {{orgId: $orgId}}]->(:{_LABEL} {{id: $fromKey, orgId: $orgId}})
WHERE $onlyMergedFrom IS NULL OR e.mergedFrom = $onlyMergedFrom
RETURN elementId(e) AS id
LIMIT $batch
"""

# AQL runtime arithmetic yields a double, which strict mentionsEntity schema validation
# rejects on integer mentionCount. Compute pair sums inside the stream transaction first
# and bind Python ints to the fold update.
MOVE_MENTIONS_FOLD_COUNTS_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._key IN @keys AND e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  LET existing = FIRST(FOR d IN {_EDGE} FILTER d._from == e._from AND d._to == @toId LIMIT 1 RETURN d)
  FILTER existing != null
  RETURN {{
    key: e._key,
    mentionCount: TO_NUMBER(NOT_NULL(existing.mentionCount, 0)) + TO_NUMBER(NOT_NULL(e.mentionCount, 0))
  }}
"""

MOVE_MENTIONS_FOLD_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._key IN @keys AND e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  LET existing = FIRST(FOR d IN {_EDGE} FILTER d._from == e._from AND d._to == @toId LIMIT 1 RETURN d)
  FILTER existing != null
  LET updated = MERGE(
    {{
      mentionCount: HAS(@mentionCounts, e._key)
        ? @mentionCounts[e._key]
        : TO_NUMBER(NOT_NULL(existing.mentionCount, 0)) + TO_NUMBER(NOT_NULL(e.mentionCount, 0)),
      extractors: UNION_DISTINCT(NOT_NULL(existing.extractors, []), NOT_NULL(e.extractors, [])),
      extractedNames: UNION_DISTINCT(NOT_NULL(existing.extractedNames, []), NOT_NULL(e.extractedNames, [])),
      blockIndexes: (
        FOR idx IN UNION_DISTINCT(NOT_NULL(existing.blockIndexes, []), NOT_NULL(e.blockIndexes, []))
          SORT idx
          RETURN idx
      ),
      blockIds: UNION_DISTINCT(NOT_NULL(existing.blockIds, []), NOT_NULL(e.blockIds, [])),
      updatedAtTimestamp: MAX([NOT_NULL(existing.updatedAtTimestamp, 0), NOT_NULL(e.updatedAtTimestamp, 0)])
    }},
    existing.maxEvidence != null OR e.maxEvidence != null
      ? {{ maxEvidence: MAX([NOT_NULL(existing.maxEvidence, 0), NOT_NULL(e.maxEvidence, 0)]) }}
      : {{}}
  )
  UPDATE existing WITH updated IN {_EDGE}
  RETURN e._key
"""

MOVE_MENTIONS_FOLD_REMOVE_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._key IN @foldedKeys AND e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  REMOVE e IN {_EDGE}
  RETURN 1
"""

MOVE_MENTIONS_REPOINT_AQL = f"""
FOR e IN {_EDGE}
  FILTER e._key IN @keys AND e._to == @fromId AND e.orgId == @orgId
  FILTER @onlyMergedFrom == null OR e.mergedFrom == @onlyMergedFrom
  LET nextFrom = @onlyMergedFrom == null ? NOT_NULL(e.mergedFrom, @setMergedFrom) : @setMergedFrom
  UPDATE e WITH MERGE(
    {{ _to: @toId }},
    nextFrom == null ? {{ mergedFrom: null }} : {{ mergedFrom: nextFrom }}
  ) IN {_EDGE}
  RETURN 1
"""

MOVE_MENTIONS_CYPHER = f"""
MATCH ()-[e:{_REL}]->() WHERE elementId(e) IN $ids
WITH e, startNode(e) AS r, endNode(e) AS from
WHERE r:{_RECORD_LABEL} AND from:{_LABEL} AND from.id = $fromKey AND r.orgId = $orgId AND e.orgId = $orgId
  AND ($onlyMergedFrom IS NULL OR e.mergedFrom = $onlyMergedFrom)
MATCH (target:{_LABEL} {{id: $toKey, orgId: $orgId}})
OPTIONAL MATCH (r)-[ex:{_REL}]->(target)
WITH e, r, target, head(collect(ex)) AS existing
FOREACH (_ IN CASE WHEN existing IS NULL THEN [1] ELSE [] END |
  CREATE (r)-[n:{_REL}]->(target)
  SET n = properties(e),
      n.mergedFrom = CASE WHEN $onlyMergedFrom IS NULL
                          THEN coalesce(e.mergedFrom, $setMergedFrom)
                          ELSE $setMergedFrom END
)
FOREACH (_ IN CASE WHEN existing IS NOT NULL THEN [1] ELSE [] END |
  SET existing.mentionCount = toInteger(coalesce(existing.mentionCount, 0)) + toInteger(coalesce(e.mentionCount, 0)),
      existing.extractors = reduce(acc = coalesce(existing.extractors, []), x IN coalesce(e.extractors, []) |
                                   CASE WHEN x IN acc THEN acc ELSE acc + x END),
      existing.extractedNames = reduce(acc = coalesce(existing.extractedNames, []), x IN coalesce(e.extractedNames, []) |
                                       CASE WHEN x IN acc THEN acc ELSE acc + x END),
      existing.blockIndexes = reduce(acc = coalesce(existing.blockIndexes, []), x IN coalesce(e.blockIndexes, []) |
                                     CASE WHEN x IN acc THEN acc ELSE acc + x END),
      existing.blockIds = reduce(acc = coalesce(existing.blockIds, []), x IN coalesce(e.blockIds, []) |
                                 CASE WHEN x IN acc THEN acc ELSE acc + x END),
      existing.updatedAtTimestamp = CASE
        WHEN coalesce(existing.updatedAtTimestamp, 0) >= coalesce(e.updatedAtTimestamp, 0)
        THEN coalesce(existing.updatedAtTimestamp, 0) ELSE e.updatedAtTimestamp END,
      existing.maxEvidence = CASE
        WHEN existing.maxEvidence IS NULL AND e.maxEvidence IS NULL THEN null
        WHEN existing.maxEvidence IS NULL THEN e.maxEvidence
        WHEN e.maxEvidence IS NULL THEN existing.maxEvidence
        WHEN existing.maxEvidence >= e.maxEvidence THEN existing.maxEvidence
        ELSE e.maxEvidence END
)
DELETE e
RETURN count(*) AS moved
"""

RESTORE_MENTIONS_AQL = f"""
FOR row IN @edges
  LET rec = DOCUMENT(row._from)
  LET ent = DOCUMENT(row._to)
  FILTER rec != null AND ent != null
    AND rec.orgId == @orgId AND ent.orgId == @orgId
  LET doc = MERGE(row.props, {{ _from: row._from, _to: row._to }})
  UPSERT {{ _from: row._from, _to: row._to }}
  INSERT doc
  REPLACE UNSET(doc, "_key")
  IN {_EDGE}
  RETURN 1
"""

RESTORE_MENTIONS_CYPHER = f"""
UNWIND $edges AS row
MATCH (r:{_RECORD_LABEL} {{id: row.recordId, orgId: $orgId}})
MATCH (n:{_LABEL} {{id: row.entityId, orgId: $orgId}})
MERGE (r)-[e:{_REL}]->(n)
SET e = row.props
RETURN count(e) AS restored
"""

_RESTORE_META_KEYS = frozenset({
    "from_id",
    "from_collection",
    "to_id",
    "to_collection",
    "_from",
    "_to",
    "_key",
    "_id",
    "_rev",
    "recordId",
    "entityId",
})


def _restore_endpoint(
    edge: dict[str, Any],
    key_fields: tuple[str, ...],
    arango_field: str,
    expected_collection: str,
) -> str:
    for field in key_fields:
        val = edge.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    raw_ref = edge.get(arango_field)
    if isinstance(raw_ref, str) and "/" in raw_ref:
        coll, ident = raw_ref.split("/", 1)
        if coll != expected_collection or not ident.strip():
            raise ValueError(
                f"restore_named_entity_mentions {arango_field} must target {expected_collection}",
            )
        return ident.strip()
    raise ValueError(
        f"restore_named_entity_mentions requires {' or '.join(key_fields)} ({expected_collection})",
    )


def mention_edge_props(edge: dict[str, Any], org_id: str) -> dict[str, Any]:
    """Normalize a stored ``mentionsEntity`` document to schema payload fields."""
    props = {k: v for k, v in edge.items() if k not in _RESTORE_META_KEYS and v is not None}
    props.setdefault("orgId", org_id)
    return props


_MENTION_EXACT_SCALAR_KEYS = ("orgId", "mergedFrom", "migratedFrom", "extractorVersion")
_MENTION_INT_KEYS = ("mentionCount", "createdAtTimestamp", "updatedAtTimestamp")
_MENTION_STR_SET_KEYS = ("extractors", "extractedNames", "blockIds")
_MENTION_COMPARED_KEYS = frozenset({
    *_MENTION_EXACT_SCALAR_KEYS,
    *_MENTION_INT_KEYS,
    *_MENTION_STR_SET_KEYS,
    "blockIndexes",
    "maxEvidence",
})


def mention_edges_match(actual: dict[str, Any], expected: dict[str, Any], org_id: str) -> bool:
    """Compare stored ``mentionsEntity`` fields ignoring driver array order differences."""
    left = mention_edge_props(actual, org_id)
    right = mention_edge_props(expected, org_id)
    for key in _MENTION_EXACT_SCALAR_KEYS:
        if left.get(key) != right.get(key):
            return False
    for key in _MENTION_INT_KEYS:
        if int(left.get(key) or 0) != int(right.get(key) or 0):
            return False
    for set_key in _MENTION_STR_SET_KEYS:
        if {str(x) for x in left.get(set_key) or ()} != {str(x) for x in right.get(set_key) or ()}:
            return False
    if {int(x) for x in left.get("blockIndexes") or ()} != {int(x) for x in right.get("blockIndexes") or ()}:
        return False
    left_max = left.get("maxEvidence")
    right_max = right.get("maxEvidence")
    if (left_max is None) != (right_max is None):
        return False
    if left_max is not None and abs(float(left_max) - float(right_max)) > 1e-9:
        return False
    return all(left.get(key) == right.get(key) for key in (set(left) | set(right)) - _MENTION_COMPARED_KEYS)


def prepare_restore_mention_edges(
    org_id: str,
    edges: list[dict[str, Any]],
    *,
    validator: NodeSchemaValidator | None = None,
    validate_schema: bool = True,
    allow_absent: bool = False,
) -> list[tuple[str, str, dict[str, Any] | None]]:
    """Validate and deduplicate ``mentionsEntity`` snapshots for full edge replacement."""
    if not org_id:
        raise ValueError("restoring named-entity mentions requires org_id")
    check = validator or _validator
    dedup: dict[tuple[str, str], dict[str, Any] | None] = {}
    for raw in edges or ():
        if not isinstance(raw, dict):
            raise ValueError("restore_named_entity_mentions expects edge dicts")
        from_coll = raw.get("from_collection")
        if from_coll is not None and from_coll != _RECORDS:
            raise ValueError(f"restore_named_entity_mentions from_collection must be {_RECORDS}")
        to_coll = raw.get("to_collection")
        if to_coll is not None and to_coll != _COLLECTION:
            raise ValueError(f"restore_named_entity_mentions to_collection must be {_COLLECTION}")
        record_id = _restore_endpoint(raw, ("from_id", "recordId"), "_from", _RECORDS)
        entity_id = _restore_endpoint(raw, ("to_id", "entityId"), "_to", _COLLECTION)
        if allow_absent and not validate_schema and bool(raw.get("expectedAbsent")):
            raw_org = raw.get("orgId")
            if raw_org is not None and raw_org != org_id:
                raise ValueError("edge document orgId does not match target org_id")
            dedup[(record_id, entity_id)] = None
            continue
        props = {k: v for k, v in raw.items() if k not in _RESTORE_META_KEYS and v is not None}
        prop_org = props.get("orgId")
        if prop_org is not None and prop_org != org_id:
            raise ValueError("edge document orgId does not match target org_id")
        props.setdefault("orgId", org_id)
        if validate_schema:
            check.validate_edge(
                _EDGE,
                {"_from": f"{_RECORDS}/{record_id}", "_to": f"{_COLLECTION}/{entity_id}", **props},
            )
        dedup[(record_id, entity_id)] = props
    return [(rid, eid, props) for (rid, eid), props in sorted(dedup.items())]


def verify_expected_mention_edges(
    org_id: str,
    expected: list[tuple[str, str, dict[str, Any] | None]],
    live_by_pair: dict[tuple[str, str], dict[str, Any]],
) -> None:
    """Fail closed when any expected pre-restore mention edge changed, vanished, or unexpectedly exists."""
    for rid, eid, want in expected:
        actual = live_by_pair.get((rid, eid))
        if want is None:
            if actual is not None:
                raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")
            continue
        if actual is None or not mention_edges_match(actual, want, org_id):
            raise ValueError(f"cannot safely reconstruct mention edge for record {rid!r}")

DEDUPE_MOVE_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  FILTER e._from == @fromId AND e.orgId == @orgId
  FILTER LENGTH(FOR d IN {_SAME_AS} FILTER d._from == @toId AND d._to == e._to LIMIT 1 RETURN 1) > 0
  REMOVE e IN {_SAME_AS}
"""

REPOINT_MOVE_SAME_AS_AQL = f"""
FOR e IN {_SAME_AS}
  FILTER e._from == @fromId AND e.orgId == @orgId
  UPDATE e WITH {{ _from: @toId, updatedAtTimestamp: @now }} IN {_SAME_AS}
"""

MOVE_SAME_AS_CYPHER = f"""
MATCH (from:{_LABEL} {{id: $fromKey, orgId: $orgId}})-[e:{_SAME_AS_REL} {{orgId: $orgId}}]->(org:{_ORG_LABEL})
MATCH (target:{_LABEL} {{id: $toKey, orgId: $orgId}})
MERGE (target)-[n:{_SAME_AS_REL}]->(org)
ON CREATE SET n = properties(e), n.updatedAtTimestamp = $now
DELETE e
RETURN count(e) AS moved
"""


def check_named_entity_move(
    org_id: str,
    from_key: str,
    to_key: str,
    set_merged_from: str | None,
    only_merged_from: str | None,
) -> None:
    if not org_id or not from_key or not to_key:
        raise ValueError("moving named-entity mentions requires org_id, from_key and to_key")
    if from_key == to_key:
        raise ValueError(f"cannot move named-entity mentions from {from_key!r} to itself")
    if only_merged_from is None and not set_merged_from:
        raise ValueError("forward move requires set_merged_from")


def check_named_entity_move_target(
    to_key: str,
    org_id: str,
    *,
    found: bool,
    target_org: str | None,
    target_merged_into: str | None,
    only_merged_from: str | None,
) -> None:
    if not found or target_org != org_id:
        raise ValueError(f"target named entity {to_key!r} does not exist in org {org_id!r}")
    if only_merged_from is None and target_merged_into:
        raise ValueError(f"target named entity {to_key!r} is already merged into {target_merged_into!r}")


def assemble_pair_evidence(
    pairs: list[tuple[str, str]],
    shared_rows: list[dict[str, Any]],
    sample_rows: list[dict[str, Any]],
    comention_rows: list[dict[str, Any]],
    max_shared_records: int,
    max_shared_comentions: int,
    *,
    valid_entity_ids: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Combine direct shared-record hits and sampled co-mentions per candidate pair."""
    samples_by_entity: dict[str, list[dict[str, Any]]] = {}
    for row in sample_rows or []:
        eid = str(row.get("entityId") or "")
        if eid:
            samples_by_entity.setdefault(eid, []).append({
                "recordId": str(row.get("recordId") or ""),
                "recordName": str(row.get("recordName") or ""),
                "names": [str(n) for n in row.get("names") or [] if n],
            })

    valid_ids = set(valid_entity_ids) if valid_entity_ids is not None else set(samples_by_entity)

    shared_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in shared_rows or []:
        left_id = str(row.get("leftId") or "")
        right_id = str(row.get("rightId") or "")
        if left_id not in valid_ids or right_id not in valid_ids:
            continue
        pair_key = (left_id, right_id)
        bucket = shared_by_pair.setdefault(pair_key, [])
        if len(bucket) < max_shared_records:
            bucket.append({
                "recordId": str(row.get("recordId") or ""),
                "recordName": str(row.get("recordName") or ""),
                "leftNames": [str(n) for n in row.get("leftNames") or [] if n],
                "rightNames": [str(n) for n in row.get("rightNames") or [] if n],
            })

    comentions_by_record: dict[str, list[dict[str, Any]]] = {}
    verified_by_record: dict[str, set[str]] = {}
    for row in comention_rows or []:
        rid = str(row.get("recordId") or "")
        cid = str(row.get("id") or "")
        if rid and cid:
            if "checkedKeys" in row:
                raw_checked = row.get("checkedKeys") or ()
                verified_by_record.setdefault(rid, set()).update(str(k) for k in raw_checked if k)
            comentions_by_record.setdefault(rid, []).append({
                "id": cid,
                "kind": str(row.get("kind") or ""),
                "name": str(row.get("name") or ""),
            })

    out: list[dict[str, Any]] = []
    for left_id, right_id in dict.fromkeys(pairs):
        if not left_id or not right_id or left_id == right_id:
            continue
        if left_id not in valid_ids or right_id not in valid_ids:
            continue
        shared = shared_by_pair.get((left_id, right_id), [])
        left_recs = samples_by_entity.get(left_id, [])
        right_recs = samples_by_entity.get(right_id, [])

        left_counts: dict[str, tuple[dict[str, Any], int]] = {}
        for rec in left_recs:
            rid = rec["recordId"]
            checked = verified_by_record.get(rid)
            if checked is not None and left_id not in checked:
                continue
            for item in comentions_by_record.get(rid, []):
                cid = item["id"]
                if cid in (left_id, right_id):
                    continue
                prev = left_counts.get(cid)
                left_counts[cid] = (item, (prev[1] if prev else 0) + 1)

        right_counts: dict[str, tuple[dict[str, Any], int]] = {}
        for rec in right_recs:
            rid = rec["recordId"]
            checked = verified_by_record.get(rid)
            if checked is not None and right_id not in checked:
                continue
            for item in comentions_by_record.get(rid, []):
                cid = item["id"]
                if cid in (left_id, right_id):
                    continue
                prev = right_counts.get(cid)
                right_counts[cid] = (item, (prev[1] if prev else 0) + 1)

        common_ids = sorted(
            left_counts.keys() & right_counts.keys(),
            key=lambda cid: (
                -min(left_counts[cid][1], right_counts[cid][1]),
                -(left_counts[cid][1] + right_counts[cid][1]),
                left_counts[cid][0]["name"].casefold(),
                cid,
            ),
        )[:max_shared_comentions]
        shared_comentions = [left_counts[cid][0] for cid in common_ids]
        if not shared and not shared_comentions:
            continue
        out.append({
            "leftId": left_id,
            "rightId": right_id,
            "sharedRecords": shared,
            "sharedCoMentions": shared_comentions,
            "leftRecords": left_recs[:max_shared_records],
            "rightRecords": right_recs[:max_shared_records],
        })
    return out


def named_entity_neo4j_indexes() -> list[str]:
    label = _LABEL
    rel = EDGE_COLLECTION_TO_RELATIONSHIP[CollectionNames.MENTIONS_ENTITY.value]
    return [
        f"CREATE INDEX named_entity_org_kind_norm IF NOT EXISTS FOR (n:{label}) ON (n.orgId, n.kind, n.normKey)",
        f"CREATE INDEX named_entity_org_orphaned IF NOT EXISTS FOR (n:{label}) ON (n.orgId, n.orphanedAt)",
        f"CREATE INDEX mentions_entity_org IF NOT EXISTS FOR ()-[r:{rel}]-() ON (r.orgId)",
        f"CREATE INDEX same_as_org IF NOT EXISTS FOR ()-[r:{_SAME_AS_REL}]-() ON (r.orgId)",
        f"CREATE INDEX value_mention_record IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.recordId)",
        # Kind-only lookups and the dangling sweep filter on orgId alone: a composite
        # range index needs every property predicated, and `size($kinds) = 0 OR ...`
        # leaves kind unusable to the planner.
        f"CREATE INDEX value_mention_org IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.orgId)",
        f"CREATE INDEX value_mention_org_kind_start IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.orgId, v.kind, v.startMs)",
        f"CREATE INDEX value_mention_org_currency_amount IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.orgId, v.currency, v.amountFloat)",
        f"CREATE INDEX value_mention_org_dimension_si IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.orgId, v.dimension, v.siValue)",
        f"CREATE INDEX value_mention_org_kind_numeric IF NOT EXISTS FOR (v:{_VALUE_LABEL}) ON (v.orgId, v.kind, v.numericValue)",
        f"CREATE INDEX named_entity_persist_retry_due IF NOT EXISTS FOR (r:{_RETRY_LABEL}) ON (r.dueAt)",
    ]


async def ensure_named_entity_indexes(http_client) -> bool:
    col = _COLLECTION
    await http_client.ensure_persistent_index(col, ["orgId", "kind", "normKey"])
    await http_client.ensure_persistent_index(col, ["orgId", "kind", "normalizedAliases[*]"])
    await http_client.ensure_persistent_index(col, ["orgId", "orphanedAt"], sparse=True)
    await http_client.ensure_persistent_index(_VALUES, ["recordId"])
    # Not sparse: the sparse ones below skip rows missing their third field, so they
    # cannot serve kind-only lookups or the orgId-only dangling sweep.
    await http_client.ensure_persistent_index(_VALUES, ["orgId", "kind"])
    await http_client.ensure_persistent_index(_VALUES, ["orgId", "kind", "startMs"], sparse=True)
    await http_client.ensure_persistent_index(_VALUES, ["orgId", "currency", "amountFloat"], sparse=True)
    await http_client.ensure_persistent_index(_VALUES, ["orgId", "dimension", "siValue"], sparse=True)
    await http_client.ensure_persistent_index(_VALUES, ["orgId", "kind", "numericValue"], sparse=True)
    await http_client.ensure_persistent_index(_RETRIES, ["dueAt"])
    await http_client.ensure_persistent_index(_SAME_AS, ["orgId", "_to"])
    mentions_ok = bool(await ensure_unique_mentions(http_client))
    same_as_ok = bool(await ensure_unique_same_as(http_client))
    return mentions_ok and same_as_ok


def _pair_legacy_aliases(kind_raw: str, raw_aliases: object, raw_norms: object) -> tuple[list[dict[str, str]], list[str], list[str]]:
    from app.modules.named_entities.normalizers.names import norm_key_for

    displays = [str(a) for a in (raw_aliases if isinstance(raw_aliases, list) else ()) if isinstance(a, str) and a]
    norms = [str(n) for n in (raw_norms if isinstance(raw_norms, list) else ()) if isinstance(n, str) and n]
    try:
        kind = EntityKind(kind_raw)
    except ValueError:
        kind = None

    remaining_norms = list(norms)
    pairs: list[dict[str, str]] = []
    unmatched_displays: list[str] = []
    seen_norms: set[str] = set()
    for disp in displays:
        expected_norm = norm_key_for(kind, disp, None) if kind is not None else disp.casefold()
        if expected_norm in remaining_norms:
            remaining_norms.remove(expected_norm)
            if expected_norm not in seen_norms:
                seen_norms.add(expected_norm)
                pairs.append({"alias": disp, "normalized": expected_norm})
        else:
            unmatched_displays.append(disp)
    paired_unmatched = 0
    for disp, norm in zip(unmatched_displays, remaining_norms, strict=False):
        paired_unmatched += 1
        if norm not in seen_norms:
            seen_norms.add(norm)
            pairs.append({"alias": disp, "normalized": norm})
    extra_norms: list[str] = []
    for norm in remaining_norms[paired_unmatched:]:
        if norm not in seen_norms:
            seen_norms.add(norm)
            extra_norms.append(norm)
    capped = pairs[:_ALIAS_CAP]
    aliases_out = [p["alias"] for p in capped]
    norms_out = [p["normalized"] for p in capped]
    if len(norms_out) < _ALIAS_CAP and extra_norms:
        norms_out.extend(extra_norms[: _ALIAS_CAP - len(norms_out)])
    return capped, aliases_out, norms_out


async def repair_diverged_named_entity_aliases(http_client) -> int:
    """Repair existing ArangoDB named-entity rows whose alias arrays lack pair metadata."""
    execute_aql = getattr(http_client, "execute_aql", None)
    if not callable(execute_aql):
        return 0
    total = 0
    while True:
        rows = await execute_aql(FIND_UNPAIRED_ALIASES_AQL, {"batch": _EDGE_MOVE_BATCH})
        if not isinstance(rows, list) or not rows:
            break
        updates: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("_key"):
                continue
            alias_pairs, aliases, norms = _pair_legacy_aliases(
                str(row.get("kind") or ""), row.get("aliases"), row.get("normalizedAliases"),
            )
            updates.append({
                "_key": str(row["_key"]),
                "aliasPairs": alias_pairs,
                "aliases": aliases,
                "normalizedAliases": norms,
            })
        if not updates:
            break
        repaired = await execute_aql(REPAIR_ALIAS_PAIRS_AQL, {"rows": updates})
        total += len(repaired) if isinstance(repaired, list) else len(updates)
        if len(rows) < _EDGE_MOVE_BATCH:
            break
    return total


async def ensure_unique_mentions(http_client) -> bool:
    """One edge per (record, entity). UPSERT is not atomic, so only a unique index
    stops two concurrent writers from each inserting. A collection that already
    holds duplicates cannot take the index, so those are collapsed once and the
    index is retried."""
    fields = ["_from", "_to"]
    if await http_client.ensure_persistent_index(_EDGE, fields, True):
        return True
    await http_client.execute_aql(DEDUPE_MENTIONS_AQL)
    return bool(await http_client.ensure_persistent_index(_EDGE, fields, True))


async def ensure_unique_same_as(http_client: ArangoHTTPClient) -> bool:
    """One edge per (named entity, organization)."""
    fields = ["_from", "_to"]
    if await http_client.ensure_persistent_index(_SAME_AS, fields, True):
        return True
    await http_client.execute_aql(DEDUPE_SAME_AS_AQL)
    return bool(await http_client.ensure_persistent_index(_SAME_AS, fields, True))


def _bind(query: NamedEntityQueryLike, *, skip: int, limit: int) -> dict[str, Any]:
    return {
        "kinds": list(query.kinds or []),
        "prefix": (query.name_prefix or "").strip().lower(),
        "dateStart": query.date_start_ms,
        "dateEnd": query.date_end_ms,
        "amountMin": query.amount_min,
        "amountMax": query.amount_max,
        "currency": query.currency or "",
        "quantityMin": query.quantity_min,
        "quantityMax": query.quantity_max,
        "dimension": query.dimension or "",
        "percentMin": query.percent_min,
        "percentMax": query.percent_max,
        "skip": skip,
        "limit": limit,
    }


@dataclass
class NamedEntityQuery:
    kinds: list[str] | None = None
    name_prefix: str = ""
    date_start_ms: int | None = None
    date_end_ms: int | None = None
    amount_min: float | None = None
    amount_max: float | None = None
    currency: str = ""
    quantity_min: float | None = None
    quantity_max: float | None = None
    dimension: str = ""
    percent_min: float | None = None
    percent_max: float | None = None
    limit: int = 50
    cursor: str = ""


NamedEntityQueryLike = NamedEntityQuery


def arango_node(doc: dict[str, Any]) -> dict[str, Any]:
    stored = dict(doc)
    stored["_key"] = doc["id"]
    stored.pop("id", None)
    return stored


def neo4j_node(doc: dict[str, Any]) -> dict[str, Any]:
    return dict(doc)


async def _no_retry(write):
    return await write()


_UNIQUE_VIOLATION = re.compile(r'"errorNum":\s*1210|\[1210\]')
# Neo4j raises this when the sweep deleted a node this transaction had matched.
_NODE_GONE = re.compile(r"Neo\.ClientError\.Statement\.EntityNotFound")
_AQL_BIND = re.compile(r"@(\w+)")


class NamedEntityStateChangedError(ValueError):
    """Raised when a target named entity's identity or merge state changed concurrently."""


def prepare_sync_org_links(
    org_id: str,
    links: list[dict[str, Any]],
    *,
    validator: NodeSchemaValidator | None = None,
    now: int,
    expected_entity_states: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, str]], dict[str, tuple[str, tuple[str, ...]]]]:
    """Validate/deduplicate ``sameAs`` link payloads and collect expected entity ``(name, aliases)`` snapshots."""
    check = validator or _validator
    clean_links: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    expected_by_id: dict[str, tuple[str, tuple[str, ...]]] = {}

    if expected_entity_states:
        for eid, state in expected_entity_states.items():
            clean_id = str(eid or "").strip()
            if not clean_id or not isinstance(state, dict):
                continue
            exp_name = str(state.get("name") or "")
            exp_aliases = tuple(str(a) for a in state.get("aliases") or () if a)
            expected_by_id[clean_id] = (exp_name, exp_aliases)

    for link in links or []:
        entity_id = str(link.get("entityId") or "").strip()
        organization_id = str(link.get("organizationId") or "").strip()
        if not entity_id or not organization_id:
            continue
        if "expectedName" in link or "expectedAliases" in link:
            raw_exp_name = link.get("expectedName")
            raw_exp_aliases = link.get("expectedAliases")
            if raw_exp_name is not None and not isinstance(raw_exp_name, str):
                raise ValueError("expectedName must be a string")
            if raw_exp_aliases is not None and not isinstance(raw_exp_aliases, list | tuple):
                raise ValueError("expectedAliases must be a sequence")
            link_state = (
                str(raw_exp_name or ""),
                tuple(str(a) for a in (raw_exp_aliases or ()) if a),
            )
            prev_state = expected_by_id.get(entity_id)
            if prev_state is not None and prev_state != link_state:
                raise NamedEntityStateChangedError(
                    f"conflicting expected state for named entity {entity_id!r}",
                )
            expected_by_id[entity_id] = link_state
        if (entity_id, organization_id) in seen_pairs:
            continue
        seen_pairs.add((entity_id, organization_id))
        raw_normalized = link.get("normalizedName")
        raw_source = link.get("linkSource")
        edge_doc = {
            "_from": f"{_COLLECTION}/{entity_id}",
            "_to": f"{_ORGS}/{organization_id}",
            "orgId": org_id,
            "normalizedName": "" if raw_normalized is None else raw_normalized,
            "linkSource": "normalized_name" if raw_source in (None, "") else raw_source,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        check.validate_edge(_SAME_AS, edge_doc)
        clean_links.append({
            "entityId": entity_id,
            "organizationId": organization_id,
            "normalizedName": str(edge_doc["normalizedName"]),
            "linkSource": str(edge_doc["linkSource"]),
        })
    return clean_links, expected_by_id


class NamedEntityGraph:
    def __init__(
        self,
        execute,  # noqa: ANN001
        dialect: str,
        retry=None,  # noqa: ANN001
        *,
        begin_txn: Callable[[list[str], list[str]], Awaitable[str]] | None = None,
        commit_txn: Callable[[str], Awaitable[None]] | None = None,
        rollback_txn: Callable[[str], Awaitable[None]] | None = None,
        opens_txn: Callable[[bool | None], bool] | None = None,
    ) -> None:
        self._raw_execute = execute
        self._dialect = dialect
        # ArangoDB fails concurrent writes to one key with errorNum 1200 instead of waiting.
        self._retry = retry or _no_retry
        self._begin_txn = begin_txn
        self._commit_txn = commit_txn
        self._rollback_txn = rollback_txn
        self._opens_txn = opens_txn

    async def _in_txn(
        self,
        read: list[str],
        write: list[str],
        fn: Callable[[str | None], Awaitable[_T]],
        transaction: str | None = None,
    ) -> _T:
        if transaction is not None or self._begin_txn is None:
            return await fn(transaction)
        if self._dialect == "neo4j" and self._opens_txn is not None and not self._opens_txn(True):
            return await fn(None)

        async def _attempt() -> _T:
            if self._dialect == "neo4j":
                txn = await self._begin_txn(read, write, explicit=True)  # type: ignore[call-arg]
            else:
                txn = await self._begin_txn(read, write)
            committed = False
            try:
                result = await fn(txn)
                if self._commit_txn is not None:
                    await self._commit_txn(txn)
                committed = True
                return result
            finally:
                if not committed and self._rollback_txn is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(self._rollback_txn(txn))

        return await self._retry(_attempt)

    async def _in_arango_txn(
        self,
        read: list[str],
        write: list[str],
        fn: Callable[[str | None], Awaitable[_T]],
        transaction: str | None = None,
    ) -> _T:
        if self._dialect != "arango":
            return await fn(transaction)
        return await self._in_txn(read, write, fn, transaction)

    async def _execute(self, statement: str, binds: dict[str, Any], transaction: str | None = None):
        if self._dialect == "arango":
            # AQL rejects a bind variable the statement does not declare (errorNum 1552).
            declared = set(_AQL_BIND.findall(statement))
            binds = {name: value for name, value in binds.items() if name in declared}
        if transaction is None:
            return await self._raw_execute(statement, binds)
        return await self._raw_execute(statement, binds, transaction=transaction)

    async def _write(self, statement: str, binds: dict[str, Any], transaction: str | None = None):
        if transaction is not None:
            # A conflict aborts the whole transaction, so only its owner can retry it.
            return await self._execute(statement, binds, transaction)
        return await self._retry(lambda: self._execute(statement, binds))

    async def create_if_absent(self, docs: list[dict[str, Any]]) -> None:
        if not docs:
            return
        # The whole batch first, so a bad node writes none. Full: each is created when absent.
        for doc in docs:
            _validator.validate_node(_COLLECTION, doc)
        if self._dialect == "arango":
            payload = [arango_node(doc) for doc in docs]
            await self._write(RECLAIM_AQL, {"keys": [doc["_key"] for doc in payload]})
            await self._write(CREATE_AQL, {"docs": payload})
            return
        await self._write(CREATE_CYPHER, {"docs": [neo4j_node(doc) for doc in docs]})

    async def find(self, org_id: str, kind: str, norm_keys: list[str]) -> list[dict]:
        if not norm_keys:
            return []
        if self._dialect == "arango":
            rows = await self._execute(FIND_AQL, {"orgId": org_id, "kind": kind, "keys": norm_keys})
            return rows or []
        rows = await self._execute(
            FIND_CYPHER,
            {"orgId": org_id, "kind": kind, "keys": norm_keys, "partition": alias_partition(kind)},
        )
        return _unwrap(rows)

    async def by_ids(self, org_id: str, ids: list[str]) -> list[dict]:
        if not ids:
            return []
        statement = ENTITIES_BY_IDS_AQL if self._dialect == "arango" else ENTITIES_BY_IDS_CYPHER
        return _unwrap(await self._execute(statement, {"orgId": org_id, "ids": list(dict.fromkeys(ids))}))

    async def by_key_prefix(self, org_id: str, prefixes: list[tuple[str, str]], limit: int) -> list[dict]:
        """Nodes whose key is ``key`` followed by more words, for each ``(kind, key)``;
        at most ``limit`` per pair, each row tagged with the ``key`` it extends."""
        if not prefixes:
            return []
        binds = {
            "orgId": org_id,
            "limit": max(1, limit),
            "prefixes": [
                {"kind": kind, "key": key, "low": f"{key} ", "high": f"{key} \uffff"}
                for kind, key in dict.fromkeys(prefixes)
            ],
        }
        statement = KEY_PREFIX_AQL if self._dialect == "arango" else KEY_PREFIX_CYPHER
        return _unwrap(await self._execute(statement, binds))

    async def alias_carriers(self, org_id: str, pairs: list[tuple[str, str]], limit: int) -> list[dict]:
        """Nodes carrying each ``(kind, key)``'s key as an alias other than their own key;
        at most ``limit`` per pair, each row tagged with the ``key``."""
        if not pairs:
            return []
        binds = {
            "orgId": org_id,
            "limit": max(1, limit),
            "pairs": [
                {"kind": kind, "key": key, "partition": alias_partition(kind)} for kind, key in dict.fromkeys(pairs)
            ],
        }
        statement = ALIAS_CARRIERS_AQL if self._dialect == "arango" else ALIAS_CARRIERS_CYPHER
        return _unwrap(await self._execute(statement, binds))

    async def mentions_in_records(self, org_id: str, entity_ids: list[str], record_ids: list[str]) -> list[dict]:
        if not entity_ids or not record_ids:
            return []
        binds = {
            "orgId": org_id,
            "entityIds": list(dict.fromkeys(entity_ids)),
            "recordIds": list(dict.fromkeys(record_ids)),
        }
        statement = MENTIONS_IN_RECORDS_AQL if self._dialect == "arango" else MENTIONS_IN_RECORDS_CYPHER
        return _unwrap(await self._execute(statement, binds))

    async def mentions_from_records(self, org_id: str, record_ids: list[str]) -> list[dict]:
        if not record_ids:
            return []
        binds = {"orgId": org_id, "recordIds": list(dict.fromkeys(record_ids))}
        statement = MENTIONS_FROM_RECORDS_AQL if self._dialect == "arango" else MENTIONS_FROM_RECORDS_CYPHER
        return _unwrap(await self._execute(statement, binds))

    async def values_in_records(
        self, org_id: str, query: NamedEntityQueryLike | None, record_ids: list[str], per_record: int,
    ) -> dict[str, list[str]]:
        """Each record's value names (up to ``per_record``, largest first) that satisfy
        one of the query's value constraints; entity-node constraints are skipped."""
        if query is None or not record_ids:
            return {}
        found: dict[str, list[str]] = {}
        statement = VALUES_IN_RECORDS_AQL if self._dialect == "arango" else VALUES_IN_RECORDS_CYPHER
        for parts in filter_constraints(None, query):
            for part in parts:
                if part.source != "value":
                    continue
                binds = {
                    **part.binds, "orgId": org_id,
                    "recordIds": list(dict.fromkeys(record_ids)), "perRecord": per_record,
                }
                for row in _unwrap(await self._execute(statement, binds)):
                    names = found.setdefault(str(row["recordId"]), [])
                    names.extend(n for n in row.get("names") or [] if n and n not in names)
        return {record_id: names[:per_record] for record_id, names in found.items()}

    async def add_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str], now: int
    ) -> None:
        trimmed_aliases = list(aliases[:_ALIAS_CAP]) if aliases else []
        trimmed_normalized = list(normalized[:_ALIAS_CAP]) if normalized else []
        if not trimmed_aliases and not trimmed_normalized:
            return
        # Partial: only these fields of an existing node change.
        _validator.validate_node_update(_COLLECTION, {
            "aliases": trimmed_aliases, "normalizedAliases": trimmed_normalized, "updatedAtTimestamp": now,
        })
        pairs = [
            {"alias": str(a), "normalized": str(norm)}
            for a, norm in zip(trimmed_aliases, trimmed_normalized, strict=False)
            if a and norm
        ]
        norm_values = list(dict.fromkeys([
            *(p["normalized"] for p in pairs),
            *(str(norm) for norm in trimmed_normalized if norm),
        ]))[:_ALIAS_CAP]
        if not pairs and not norm_values:
            return
        binds = {
            "orgId": org_id,
            "kind": kind,
            "key": key,
            "aliases": [p["alias"] for p in pairs],
            "normalized": norm_values,
            "pairs": pairs,
            "maxAliases": _ALIAS_CAP,
            "now": now,
            "partition": alias_partition(kind),
        }
        query = ALIAS_AQL if self._dialect == "arango" else ALIAS_CYPHER
        await self._write(query, binds)

    async def remove_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str], now: int
    ) -> None:
        raw_aliases = list(aliases or ())
        raw_norm = list(normalized or ())
        if raw_aliases or raw_norm:
            for start in range(0, max(len(raw_aliases), len(raw_norm)), _ALIAS_CAP):
                _validator.validate_node_update(
                    _COLLECTION,
                    {
                        "aliases": raw_aliases[start : start + _ALIAS_CAP],
                        "normalizedAliases": raw_norm[start : start + _ALIAS_CAP],
                        "updatedAtTimestamp": now,
                    },
                )
        else:
            _validator.validate_node_update(_COLLECTION, {"aliases": [], "normalizedAliases": [], "updatedAtTimestamp": now})
        clean_aliases = [str(a) for a in raw_aliases if a]
        clean_norm = [str(n) for n in raw_norm if n]
        if not clean_aliases and not clean_norm:
            return
        pairs = (
            [
                {"alias": a, "normalized": n}
                for a, n in zip(clean_aliases, clean_norm, strict=False)
                if a and n
            ]
            if len(clean_aliases) == len(clean_norm) and clean_aliases
            else []
        )
        binds = {
            "orgId": org_id,
            "kind": kind,
            "key": key,
            "aliases": clean_aliases,
            "normalized": clean_norm,
            "pairs": pairs,
            "now": now,
            "partition": alias_partition(kind),
        }
        query = REMOVE_ALIAS_AQL if self._dialect == "arango" else REMOVE_ALIAS_CYPHER
        await self._write(query, binds)

    async def query(self, org_id: str, query: NamedEntityQueryLike) -> dict[str, Any]:
        skip = int(query.cursor or 0)
        limit = max(1, min(int(query.limit or 50), 200))
        binds = {**_bind(query, skip=skip, limit=limit), "orgId": org_id}
        statement = QUERY_AQL if self._dialect == "arango" else QUERY_CYPHER
        rows = await self._execute(statement, binds) or []
        entities = rows if self._dialect == "arango" else _unwrap(rows)
        cursor = str(skip + limit) if len(entities) == limit else ""
        return {"entities": entities, "cursor": cursor}

    async def records_for(
        self,
        org_id: str,
        entity_ids: list[str] | None,
        query: NamedEntityQueryLike | None,
        limit: int,
        within: list[str] | None = None,
    ) -> dict[str, Any]:
        """Records that satisfy every constraint of the filter. Each constraint is
        matched on its own and the record sets intersected, so "an amount and a date"
        is a record mentioning both, not one entity that is both. A constraint too
        broad to list is checked within the narrowest one that could be listed; only
        when none can be listed is the filter too broad."""
        cap = min(max(1, limit), _SCAN_CAP)
        if entity_ids:
            # A stored id keeps working after a merge: its survivor's mentions count too.
            survivors = await self.resolve_redirects(org_id, list(entity_ids))
            entity_ids = list(dict.fromkeys([*entity_ids, *survivors.values()]))
        predicates = filter_constraints(entity_ids, query)
        if not predicates:
            return {"hits": [], "truncated": False}
        if within is not None:
            return await self._records_within(org_id, predicates, within, cap)
        found = [await self._match(org_id, parts, cap) for parts in predicates]
        listed = [ids for ids in found if ids is not None]
        if not listed:
            return {"hits": [], "truncated": True}
        selected = set(min(listed, key=len))
        for parts, ids in zip(predicates, found):
            if not selected:
                break
            matched = ids if ids is not None else await self._match_within(org_id, parts, sorted(selected))
            selected &= set(matched)
        if not selected:
            return {"hits": [], "truncated": False}
        statement = RECORD_HITS_AQL if self._dialect == "arango" else RECORD_HITS_CYPHER
        rows = await self._execute(statement, {"orgId": org_id, "recordIds": sorted(selected)}) or []
        return {"hits": rows, "truncated": False}

    async def date_spans(
        self, org_id: str, record_ids: list[str], start_ms: int, end_ms: int,
    ) -> dict[str, tuple[bool, int]]:
        """Each record among ``record_ids`` with a date overlapping [start_ms, end_ms): whether
        it names a date in it (one that starts in it and is no longer than it, or than a day),
        and the narrowest span of its dates overlapping it."""
        found: dict[str, tuple[bool, int]] = {}
        ids = list(dict.fromkeys(record_ids))
        statement = DATE_SPANS_AQL if self._dialect == "arango" else DATE_SPANS_CYPHER
        for at in range(0, len(ids), _WITHIN_CHUNK):
            binds = {
                "orgId": org_id, "recordIds": ids[at:at + _WITHIN_CHUNK], "dateStart": start_ms, "dateEnd": end_ms,
                "maxSpan": max(end_ms - start_ms, _MIN_DATE_SPAN_MS),
            }
            for row in _unwrap(await self._execute(statement, binds)):
                if row.get("recordId"):
                    found[str(row["recordId"])] = (bool(row.get("named")), int(row.get("span") or 0))
        return found

    async def resolve_redirects(self, org_id: str, ids: list[str]) -> dict[str, str]:
        """Each id mapped to the node it was finally merged into; an id with no
        redirect maps to itself. A chain stops at a cycle or after the hop cap,
        and never leaves the org."""
        final = {node_id: node_id for node_id in ids}
        current = dict(final)
        visited = {node_id: {node_id} for node_id in ids}
        for _ in range(MAX_MERGE_REDIRECT_HOPS):
            pending = sorted(set(current.values()))
            statement = REDIRECTS_AQL if self._dialect == "arango" else REDIRECTS_CYPHER
            rows = await self._execute(statement, {"orgId": org_id, "ids": pending}) or []
            hops = {str(row["id"]): str(row["mergedInto"]) for row in rows if row.get("mergedInto")}
            moved = False
            for origin, node in current.items():
                target = hops.get(node)
                if target and target not in visited[origin]:
                    visited[origin].add(target)
                    current[origin] = target
                    moved = True
            if not moved:
                break
        final.update(current)
        return final

    async def page_consolidation_entities(
        self,
        org_id: str,
        kinds: list[str],
        limit: int,
        after_key: str | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        if not org_id:
            return []
        binds = {
            "orgId": org_id,
            "kinds": list(dict.fromkeys(kinds or [])),
            "afterKey": after_key or "",
            "limit": max(1, min(int(limit or 200), 1000)),
        }
        statement = PAGE_CONSOLIDATION_AQL if self._dialect == "arango" else PAGE_CONSOLIDATION_CYPHER
        rows = await self._execute(statement, binds, transaction) or []
        return [
            {
                "id": str(row.get("id") or row.get("_key") or ""),
                "kind": str(row.get("kind") or ""),
                "name": str(row.get("name") or ""),
                "normKey": str(row.get("normKey") or ""),
                "aliases": [str(a) for a in row.get("aliases") or [] if a],
                "normalizedAliases": [str(a) for a in row.get("normalizedAliases") or [] if a],
                "createdAtTimestamp": int(row.get("createdAtTimestamp") or 0),
            }
            for row in rows
            if row.get("id") or row.get("_key")
        ]

    async def pair_evidence(
        self,
        org_id: str,
        pairs: list[tuple[str, str]],
        max_shared_records: int = 5,
        max_shared_comentions: int = 5,
        max_record_sample: int = 100,
        max_bridge_degree: int = 500,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        clean = [(str(left), str(right)) for left, right in dict.fromkeys(pairs) if left and right and left != right]
        if not org_id or not clean:
            return []
        entity_ids = sorted({eid for pair in clean for eid in pair})
        shared_stmt = SHARED_RECORDS_AQL if self._dialect == "arango" else SHARED_RECORDS_CYPHER
        sample_stmt = SAMPLE_RECORDS_AQL if self._dialect == "arango" else SAMPLE_RECORDS_CYPHER
        comention_stmt = RECORD_COMENTIONS_AQL if self._dialect == "arango" else RECORD_COMENTIONS_CYPHER
        pair_binds = [{"left": left, "right": right} for left, right in clean]

        async def _read_all(txn: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
            shared_rows = await self._execute(
                shared_stmt,
                {"orgId": org_id, "pairs": pair_binds, "limit": max(1, int(max_shared_records))},
                txn,
            ) or []
            sample_rows = await self._execute(
                sample_stmt,
                {"orgId": org_id, "entityIds": entity_ids, "limit": max(1, int(max_record_sample))},
                txn,
            ) or []
            sample_record_ids = sorted({str(row.get("recordId") or "") for row in sample_rows if row.get("recordId")})
            comention_rows = (
                await self._execute(
                    comention_stmt,
                    {
                        "orgId": org_id,
                        "recordIds": sample_record_ids,
                        "sampleKeys": entity_ids,
                        "maxBridgeDegree": max(1, int(max_bridge_degree)),
                        "bridgeLimit": max(1, int(max_bridge_degree)) + 1,
                    },
                    txn,
                ) or []
                if sample_record_ids else []
            )
            return shared_rows, sample_rows, comention_rows

        shared_rows, sample_rows, comention_rows = await self._in_txn(
            [_RECORDS, _COLLECTION, _EDGE], [], _read_all, transaction,
        )
        return assemble_pair_evidence(
            clean,
            shared_rows,
            sample_rows,
            comention_rows,
            max(1, int(max_shared_records)),
            max(1, int(max_shared_comentions)),
            valid_entity_ids=entity_ids,
        )

    async def move_mentions(
        self,
        org_id: str,
        from_key: str,
        to_key: str,
        *,
        set_merged_from: str | None = None,
        only_merged_from: str | None = None,
        dry_run: bool = False,
        transaction: str | None = None,
    ) -> int:
        check_named_entity_move(org_id, from_key, to_key, set_merged_from, only_merged_from)
        from_id = f"{_COLLECTION}/{from_key}" if self._dialect == "arango" else from_key
        to_id = f"{_COLLECTION}/{to_key}" if self._dialect == "arango" else to_key
        base_binds: dict[str, Any] = {
            "orgId": org_id,
            "fromId": from_id,
            "toId": to_id,
            "fromKey": from_key,
            "toKey": to_key,
            "setMergedFrom": set_merged_from,
            "onlyMergedFrom": only_merged_from,
        }
        if dry_run:
            stmt = MOVE_MENTIONS_COUNT_AQL if self._dialect == "arango" else MOVE_MENTIONS_COUNT_CYPHER
            rows = await self._execute(stmt, base_binds, transaction) or []
            if self._dialect == "arango":
                return int(rows[0] or 0) if rows else 0
            return int(rows[0].get("moved") or 0) if rows else 0

        if self._dialect == "arango":
            found = await self._execute(MOVE_MENTIONS_TARGET_AQL, {"toId": to_id}, transaction) or []
            target = found[0] if found else None
            check_named_entity_move_target(
                to_key,
                org_id,
                found=target is not None,
                target_org=(target or {}).get("orgId"),
                target_merged_into=(target or {}).get(MERGED_INTO_FIELD),
                only_merged_from=only_merged_from,
            )
            total = 0

            async def apply_batch(txn: str | None) -> int:
                keys = await self._execute(
                    MOVE_MENTIONS_FIND_AQL, {**base_binds, "batch": _EDGE_MOVE_BATCH}, txn,
                ) or []
                batch = [str(k) for k in keys if k]
                if not batch:
                    return 0
                fold_rows = await self._execute(
                    MOVE_MENTIONS_FOLD_COUNTS_AQL, {**base_binds, "keys": batch}, txn,
                ) or []
                fold_counts = {
                    str(row["key"]): int(row.get("mentionCount") or 0)
                    for row in fold_rows
                    if isinstance(row, dict) and row.get("key")
                }
                folded_keys = (
                    await self._write(
                        MOVE_MENTIONS_FOLD_AQL,
                        {**base_binds, "keys": list(fold_counts), "mentionCounts": fold_counts},
                        txn,
                    ) or []
                    if fold_counts
                    else []
                )
                clean_folded = [str(k) for k in folded_keys if k]
                if clean_folded:
                    await self._write(
                        MOVE_MENTIONS_FOLD_REMOVE_AQL,
                        {**base_binds, "foldedKeys": clean_folded},
                        txn,
                    )
                folded_set = set(clean_folded)
                remaining = [k for k in batch if k not in folded_set]
                repointed = (
                    await self._write(
                        MOVE_MENTIONS_REPOINT_AQL, {**base_binds, "keys": remaining}, txn,
                    ) or []
                    if remaining
                    else []
                )
                return len(clean_folded) + len(repointed)

            while True:
                moved = await self._in_arango_txn(
                    [_COLLECTION, _RECORDS], [_EDGE], apply_batch, transaction,
                )
                total += moved
                if not moved:
                    break
            if only_merged_from is None:
                now = get_epoch_timestamp_in_ms()

                async def move_same_as(txn: str | None) -> None:
                    await self._write(DEDUPE_MOVE_SAME_AS_AQL, {**base_binds, "now": now}, txn)
                    await self._write(REPOINT_MOVE_SAME_AS_AQL, {**base_binds, "now": now}, txn)

                await self._in_arango_txn([], [_SAME_AS], move_same_as, transaction)
            return total

        found = await self._execute(MOVE_MENTIONS_TARGET_CYPHER, {"toKey": to_key}, transaction) or []
        target = found[0] if found else {}
        check_named_entity_move_target(
            to_key,
            org_id,
            found=bool(target.get("n")),
            target_org=target.get("orgId"),
            target_merged_into=target.get("mergedInto"),
            only_merged_from=only_merged_from,
        )
        total = 0
        while True:
            rows = await self._execute(
                MOVE_MENTIONS_FIND_CYPHER, {**base_binds, "batch": _EDGE_MOVE_BATCH}, transaction,
            ) or []
            ids = [row["id"] for row in rows if row.get("id")]
            if not ids:
                break
            res = await self._write(MOVE_MENTIONS_CYPHER, {**base_binds, "ids": ids}, transaction) or []
            moved = int((res[0] or {}).get("moved") or 0) if res else 0
            total += moved
            if not moved:
                break
        if only_merged_from is None:
            now = get_epoch_timestamp_in_ms()
            await self._write(MOVE_SAME_AS_CYPHER, {**base_binds, "now": now}, transaction)
        return total

    async def _verify_restore_expected(
        self,
        org_id: str,
        expected: list[tuple[str, str, dict[str, Any] | None]],
        txn: str | None,
    ) -> None:
        if not expected:
            return
        if self._dialect == "arango":
            pair_binds = [
                {"_from": f"{_RECORDS}/{rid}", "_to": f"{_COLLECTION}/{eid}"}
                for rid, eid, _ in expected
            ]
            if txn is not None:
                stmt = f"""FOR p IN @pairs
                      LET e = FIRST(FOR x IN {_EDGE} FILTER x._from == p._from AND x._to == p._to LIMIT 1 RETURN x)
                      FILTER e != null
                      UPDATE e WITH {{}} IN {_EDGE}
                      RETURN NEW"""
                live_rows = await self._write(stmt, {"pairs": pair_binds}, txn) or []
            else:
                stmt = f"""FOR p IN @pairs
                      LET e = FIRST(FOR x IN {_EDGE} FILTER x._from == p._from AND x._to == p._to LIMIT 1 RETURN x)
                      FILTER e != null
                      RETURN e"""
                live_rows = await self._execute(stmt, {"pairs": pair_binds}, txn) or []
            live_by_pair = {
                (
                    str(r.get("_from") or "").split("/", 1)[-1],
                    str(r.get("_to") or "").split("/", 1)[-1],
                ): r
                for r in live_rows
                if isinstance(r, dict)
            }
            verify_expected_mention_edges(org_id, expected, live_by_pair)
            return

        pair_binds = [{"recordId": rid, "entityId": eid} for rid, eid, _ in expected]
        absent_record_ids = sorted({rid for rid, _, want in expected if want is None})
        live_rows = await self._write(
            f"""UNWIND $pairs AS p
                OPTIONAL MATCH (r:{_RECORD_LABEL} {{id: p.recordId, orgId: $orgId}})
                FOREACH (_ IN CASE WHEN p.recordId IN $absentRecordIds AND r IS NOT NULL THEN [1] ELSE [] END | SET r.orgId = r.orgId)
                WITH p, r
                MATCH (r)-[e:{_REL}]->(n:{_LABEL} {{id: p.entityId, orgId: $orgId}})
                SET e.orgId = e.orgId
                WITH p, e
                MATCH (:{_RECORD_LABEL} {{id: p.recordId, orgId: $orgId}})-[cur:{_REL}]->(:{_LABEL} {{id: p.entityId, orgId: $orgId}})
                RETURN p.recordId AS recordId, p.entityId AS entityId, properties(cur) AS props""",
            {"orgId": org_id, "pairs": pair_binds, "absentRecordIds": absent_record_ids},
            txn,
        ) or []
        live_by_pair = {
            (str(r["recordId"]), str(r["entityId"])): dict(r.get("props") or {})
            for r in live_rows
            if isinstance(r, dict) and r.get("recordId") and r.get("entityId")
        }
        verify_expected_mention_edges(org_id, expected, live_by_pair)

    async def restore_mentions(
        self,
        org_id: str,
        edges: list[dict[str, Any]],
        transaction: str | None = None,
        *,
        expected_edges: list[dict[str, Any]] | None = None,
    ) -> int:
        prepared = prepare_restore_mention_edges(org_id, edges)
        raw_expected = (
            prepare_restore_mention_edges(
                org_id, expected_edges, validate_schema=False, allow_absent=True,
            )
            if expected_edges
            else []
        )
        expected_map = {(rid, eid): want for rid, eid, want in raw_expected}
        if raw_expected:
            for rid, eid, _ in prepared:
                if (rid, eid) not in expected_map:
                    expected_map[(rid, eid)] = None
        expected = [(rid, eid, expected_map[(rid, eid)]) for (rid, eid) in sorted(expected_map)]
        if not prepared:
            return 0

        uses_single_txn = transaction is not None or (
            self._begin_txn is not None
            and (self._dialect != "neo4j" or self._opens_txn is None or self._opens_txn(True))
        )

        async def _apply_all(txn: str | None) -> int:
            total = 0
            if uses_single_txn:
                await self._verify_restore_expected(org_id, expected, txn)
            prepared_pairs = {(rid, eid) for rid, eid, _ in prepared}
            unpaired_expected = [item for item in expected if (item[0], item[1]) not in prepared_pairs]
            expected_by_pair = {(rid, eid): props for rid, eid, props in expected}

            for idx in range(0, len(prepared), _EDGE_MOVE_BATCH):
                chunk = prepared[idx : idx + _EDGE_MOVE_BATCH]
                if not uses_single_txn and expected:
                    chunk_expected = [
                        (rid, eid, expected_by_pair[(rid, eid)])
                        for rid, eid, _ in chunk
                        if (rid, eid) in expected_by_pair
                    ]
                    if idx == 0 and unpaired_expected:
                        chunk_expected = [*unpaired_expected, *chunk_expected]
                    await self._verify_restore_expected(org_id, chunk_expected, txn)

                if self._dialect == "arango":
                    payload = [
                        {"_from": f"{_RECORDS}/{rid}", "_to": f"{_COLLECTION}/{eid}", "props": props}
                        for rid, eid, props in chunk
                    ]
                    rows = await self._write(
                        RESTORE_MENTIONS_AQL,
                        {"orgId": org_id, "edges": payload},
                        txn,
                    )
                    total += len(rows or [])
                else:
                    payload = [
                        {"recordId": rid, "entityId": eid, "props": props}
                        for rid, eid, props in chunk
                    ]
                    rows = await self._write(
                        RESTORE_MENTIONS_CYPHER,
                        {"orgId": org_id, "edges": payload},
                        txn,
                    ) or []
                    total += int((rows[0] or {}).get("restored") or 0) if rows else 0
            return total

        return await self._in_txn([_RECORDS, _COLLECTION], [_EDGE], _apply_all, transaction)

    async def flatten_redirects(
        self,
        org_id: str,
        loser_key: str,
        winner_key: str,
        transaction: str | None = None,
    ) -> int:
        if not org_id or not loser_key or not winner_key or loser_key == winner_key:
            return 0
        now = get_epoch_timestamp_in_ms()
        _validator.validate_node_update(_COLLECTION, {MERGED_INTO_FIELD: winner_key, "updatedAtTimestamp": now})
        binds = {"orgId": org_id, "loserKey": loser_key, "winnerKey": winner_key, "now": now}
        if self._dialect == "arango":
            return len(await self._write(FLATTEN_REDIRECTS_AQL, binds, transaction) or [])
        rows = await self._write(FLATTEN_REDIRECTS_CYPHER, binds, transaction) or []
        return int((rows[0] or {}).get("updated") or 0) if rows else 0

    async def membership(
        self,
        org_id: str,
        entity_ids: list[str],
        transaction: str | None = None,
    ) -> dict[str, dict[str, list[str]]]:
        ids = list(dict.fromkeys(str(i) for i in entity_ids or [] if i))
        if not org_id or not ids:
            return {}
        out: dict[str, dict[str, list[str]]] = {
            eid: {"connectorIds": [], "recordGroupIds": []} for eid in ids
        }
        statement = MEMBERSHIP_AQL if self._dialect == "arango" else MEMBERSHIP_CYPHER
        rows = await self._execute(statement, {"orgId": org_id, "entityIds": ids}, transaction) or []
        for row in rows:
            eid = str(row.get("id") or "")
            if eid in out:
                out[eid] = {
                    "connectorIds": sorted({str(c) for c in row.get("connectorIds") or [] if c}),
                    "recordGroupIds": sorted({str(g) for g in row.get("recordGroupIds") or [] if g}),
                }
        return out

    async def sync_org_links(
        self,
        org_id: str,
        links: list[dict[str, Any]],
        prune_entity_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        expected_entity_states: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        if not org_id:
            return 0
        now = get_epoch_timestamp_in_ms()
        clean_links, expected_by_id = prepare_sync_org_links(
            org_id, links, validator=_validator, now=now, expected_entity_states=expected_entity_states,
        )
        prune_ids = list(dict.fromkeys(str(i) for i in prune_entity_ids or [] if i))
        if not clean_links and not prune_ids and not expected_by_id:
            return 0

        async def _apply(txn: str | None) -> int:
            if expected_by_id:
                lock_ids = sorted({*expected_by_id, *prune_ids})
                if self._dialect == "arango":
                    if txn is not None:
                        stmt = f"""FOR n IN {_COLLECTION}
                            FILTER n._key IN @ids AND n.orgId == @orgId
                            UPDATE n WITH {{}} IN {_COLLECTION}
                            RETURN {{ id: NEW._key, name: NEW.name, aliases: NOT_NULL(NEW.aliases, []), mergedInto: NEW.{MERGED_INTO_FIELD} }}"""
                        rows = await self._write(stmt, {"orgId": org_id, "ids": lock_ids}, txn) or []
                    else:
                        stmt = f"""FOR n IN {_COLLECTION}
                            FILTER n._key IN @ids AND n.orgId == @orgId
                            RETURN {{ id: n._key, name: n.name, aliases: NOT_NULL(n.aliases, []), mergedInto: n.{MERGED_INTO_FIELD} }}"""
                        rows = await self._execute(stmt, {"orgId": org_id, "ids": lock_ids}, txn) or []
                else:
                    stmt = f"""MATCH (n:{_LABEL})
                        WHERE n.orgId = $orgId AND n.id IN $ids
                        SET n.orgId = n.orgId
                        WITH n
                        MATCH (cur:{_LABEL} {{id: n.id, orgId: $orgId}})
                        RETURN cur.id AS id, cur.name AS name, coalesce(cur.aliases, []) AS aliases, cur.{MERGED_INTO_FIELD} AS mergedInto"""
                    rows = await self._write(stmt, {"orgId": org_id, "ids": lock_ids}, txn) or []
                live_by_id = {
                    str(r["id"]): (
                        str(r.get("name") or ""),
                        tuple(str(a) for a in r.get("aliases") or () if a),
                        r.get(MERGED_INTO_FIELD),
                    )
                    for r in rows
                    if isinstance(r, dict) and r.get("id")
                }
                for eid, expected_state in expected_by_id.items():
                    live = live_by_id.get(eid)
                    if live is None or live[2] is not None or (live[0], live[1]) != expected_state:
                        raise NamedEntityStateChangedError(f"named entity {eid!r} changed concurrently")

            keep_pairs: list[str] = []
            written = 0
            if clean_links:
                if self._dialect == "arango":
                    rows = await self._write(
                        SYNC_SAME_AS_AQL, {"orgId": org_id, "links": clean_links, "now": now}, txn,
                    ) or []
                    keep_pairs = [str(row) for row in rows if isinstance(row, str) and "\x1f" in row]
                    written = len(keep_pairs) if keep_pairs else len(rows)
                else:
                    rows = await self._write(
                        SYNC_SAME_AS_CYPHER, {"orgId": org_id, "links": clean_links, "now": now}, txn,
                    ) or []
                    first = rows[0] if rows else {}
                    if isinstance(first, dict) and isinstance(first.get("keepPairs"), list):
                        keep_pairs = [str(pair) for pair in first["keepPairs"] if pair]
                        written = len(keep_pairs)
                    else:
                        written = int((first or {}).get("linked") or 0) if isinstance(first, dict) else 0

            if prune_ids:
                if self._dialect == "arango":
                    sources = [f"{_COLLECTION}/{eid}" for eid in prune_ids]
                    await self._write(
                        PRUNE_SAME_AS_AQL,
                        {"orgId": org_id, "sources": sources, "keepPairs": keep_pairs},
                        txn,
                    )
                else:
                    await self._write(
                        PRUNE_SAME_AS_CYPHER,
                        {"orgId": org_id, "pruneIds": prune_ids, "keepPairs": keep_pairs},
                        txn,
                    )
            return written

        write_colls = [_COLLECTION, _SAME_AS] if expected_by_id else [_SAME_AS]
        return await self._in_txn([_ORGS, _COLLECTION], write_colls, _apply, transaction)

    async def linked_orgs(
        self,
        org_id: str,
        entity_ids: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(i) for i in entity_ids or [] if i))
        if not org_id or not ids:
            return []
        stmt = LINKED_ORGS_AQL if self._dialect == "arango" else LINKED_ORGS_CYPHER
        rows = await self._execute(stmt, {"orgId": org_id, "entityIds": ids}, transaction) or []
        return [dict(row) for row in rows if row.get("entityId") and row.get("organizationId")]

    async def linked_named_entities(
        self,
        org_id: str,
        organization_ids: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(i) for i in organization_ids or [] if i))
        if not org_id or not ids:
            return []
        stmt = LINKED_NAMED_ENTITIES_AQL if self._dialect == "arango" else LINKED_NAMED_ENTITIES_CYPHER
        rows = await self._execute(stmt, {"orgId": org_id, "orgIds": ids}, transaction) or []
        return [dict(row) for row in rows if row.get("organizationId") and row.get("entityId")]

    async def _records_within(
        self, org_id: str, predicates: list[list[_Part]], within: list[str], cap: int
    ) -> dict[str, Any]:
        """The filter evaluated only over ``within`` (the records a caller may read),
        so neither the hits nor "too broad" depend on records outside it."""
        selected = list(dict.fromkeys(within))
        for parts in predicates:
            matched: set[str] = set()
            for start in range(0, len(selected), _WITHIN_CHUNK):
                matched.update(await self._match_within(org_id, parts, selected[start:start + _WITHIN_CHUNK]))
            selected = [record_id for record_id in selected if record_id in matched]
            if not selected:
                return {"hits": [], "truncated": False}
        if len(selected) > cap:
            return {"hits": [], "truncated": True}
        statement = RECORD_HITS_AQL if self._dialect == "arango" else RECORD_HITS_CYPHER
        rows = await self._execute(statement, {"orgId": org_id, "recordIds": selected}) or []
        return {"hits": rows, "truncated": False}

    async def _match(self, org_id: str, parts: list[_Part], cap: int) -> list[str] | None:
        """Record ids for one constraint, or None when there are more than ``cap``."""
        matched: set[str] = set()
        for part in parts:
            ids = await (self._node_records(org_id, part, cap) if part.source == "node" else self._value_records(org_id, part, cap))
            if ids is None:
                return None
            matched.update(ids)
            if len(matched) > cap:
                return None
        return sorted(matched)

    async def _node_records(self, org_id: str, part: _Part, cap: int) -> list[str] | None:
        keys = list(part.binds["ids"])
        if part.binds["kinds"] or part.binds["prefix"] or not keys:
            binds = {**part.binds, "orgId": org_id, "limit": cap + 1}
            statement = MATCHED_KEYS_AQL if self._dialect == "arango" else MATCHED_KEYS_CYPHER
            rows = await self._execute(statement, binds) or []
            keys = [row if isinstance(row, str) else (row.get("_key") or row.get("id") or "") for row in rows]
            keys = [key for key in keys if key]
            if len(keys) > cap:
                return None
        if not keys:
            return []
        binds = {"orgId": org_id, "keys": keys, "targets": [f"{_COLLECTION}/{key}" for key in keys], "limit": cap + 1}
        statement = NODE_RECORDS_AQL if self._dialect == "arango" else NODE_RECORDS_CYPHER
        ids = _record_ids(await self._execute(statement, binds))
        return None if len(ids) > cap else ids

    async def _value_records(self, org_id: str, part: _Part, cap: int) -> list[str] | None:
        binds = {**part.binds, "orgId": org_id, "within": False, "candidates": [], "limit": cap + 1}
        statement = VALUE_RECORDS_AQL if self._dialect == "arango" else VALUE_RECORDS_CYPHER
        ids = _record_ids(await self._execute(statement, binds))
        return None if len(ids) > cap else ids

    async def _match_within(self, org_id: str, parts: list[_Part], candidates: list[str]) -> list[str]:
        matched: set[str] = set()
        for part in parts:
            if part.source == "node":
                binds = {**part.binds, "orgId": org_id, "candidates": candidates}
                statement = NODE_RECORDS_WITHIN_AQL if self._dialect == "arango" else NODE_RECORDS_WITHIN_CYPHER
            else:
                binds = {**part.binds, "orgId": org_id, "within": True, "candidates": candidates, "limit": len(candidates) + 1}
                statement = VALUE_RECORDS_AQL if self._dialect == "arango" else VALUE_RECORDS_CYPHER
            matched.update(_record_ids(await self._execute(statement, binds)))
        return sorted(matched)

    async def entities_for_record(self, record_id: str) -> list[dict]:
        binds = {"recordId": record_id}
        if self._dialect == "arango":
            nodes = await self._execute(RECORD_ENTITIES_AQL, binds) or []
            values = await self._execute(RECORD_VALUES_AQL, binds) or []
            return [*nodes, *values]
        nodes = await self._execute(RECORD_ENTITIES_CYPHER, binds) or []
        values = await self._execute(RECORD_VALUES_CYPHER, binds) or []
        return [row.get("entity", row) for row in (*nodes, *values)]

    async def replace_values(self, record_id: str, docs: list[dict[str, Any]], transaction: str | None = None) -> None:
        """Make ``docs`` the record's value mentions. Rows belong to one record, so
        this never waits on another record's write."""
        keys = [doc["id"] for doc in docs]
        # Before the stale rows are deleted. Full: each row is replaced whole.
        for doc in docs:
            _validator.validate_node(_VALUES, doc)
        if any(doc.get("recordId") != record_id for doc in docs):
            raise ValueError("a value row names a record other than the one being replaced")
        if self._dialect == "arango":
            await self._write(DELETE_STALE_VALUES_AQL, {"recordId": record_id, "keys": keys}, transaction)
            if docs:
                await self._write(UPSERT_VALUES_AQL, {"docs": [arango_node(doc) for doc in docs]}, transaction)
            return
        await self._write(DELETE_STALE_VALUES_CYPHER, {"recordId": record_id, "keys": keys}, transaction)
        if docs:
            await self._write(UPSERT_VALUES_CYPHER, {"docs": [neo4j_node(doc) for doc in docs]}, transaction)

    async def copy_mentions(self, source_key: str, target_key: str) -> int:
        if self._dialect == "arango":
            copied = len(await self._execute(COPY_AQL, {"source": source_key, "target": target_key}) or [])
            rows = await self._execute(RECORD_VALUES_AQL, {"recordId": source_key}) or []
        else:
            edges = await self._execute(COPY_CYPHER, {"source": source_key, "target": target_key}) or []
            copied = int(edges[0].get("copied") or 0) if edges and isinstance(edges[0], dict) else len(edges)
            rows = [row.get("entity", row) for row in await self._execute(RECORD_VALUES_CYPHER, {"recordId": source_key}) or []]
        org_id = next((row_org for row in rows if (row_org := row.get("orgId"))), None)
        if not org_id:
            return copied
        statement = RECORD_HITS_AQL if self._dialect == "arango" else RECORD_HITS_CYPHER
        if not await self._execute(statement, {"orgId": org_id, "recordIds": [target_key]}):
            return copied
        docs = [_copied_value(row, target_key) for row in rows if row.get("orgId") == org_id]
        await self.replace_values(target_key, docs)
        return copied + len(docs)

    async def schedule_persist_retry(
        self, org_id: str, record_id: str, error: str, now: int, base_backoff_ms: int, max_backoff_ms: int,
        attempts_so_far: int = 0,
    ) -> int:
        # The marker this creates or rewrites; the statement computes attempts and dueAt.
        self._validate_retry({
            "orgId": org_id, "recordId": record_id, "attempts": attempts_so_far + 1, "dueAt": now,
            "lastError": error[:200], "createdAtTimestamp": now, "updatedAtTimestamp": now,
        })
        binds = {
            "orgId": org_id, "recordId": record_id, "error": error[:200], "now": now,
            "baseBackoffMs": base_backoff_ms, "maxBackoffMs": max_backoff_ms, "attemptsSoFar": attempts_so_far,
        }
        if self._dialect == "arango":
            rows = await self._write(SCHEDULE_RETRY_AQL, binds) or []
            return int(rows[0]) if rows else 0
        rows = await self._write(SCHEDULE_RETRY_CYPHER, binds) or []
        return int(rows[0].get("attempts") or 0) if rows else 0

    @staticmethod
    def _validate_retry(marker: dict[str, Any]) -> None:
        # Full: the statements create the marker when absent and every field below is set on both paths.
        _validator.validate_node(_RETRIES, marker)

    async def schedule_reextract(self, org_id: str, record_id: str, now: int) -> None:
        self._validate_retry({
            "orgId": org_id, "recordId": record_id, "attempts": 0, "dueAt": now, "reextract": True,
            "createdAtTimestamp": now, "updatedAtTimestamp": now,
        })
        binds = {"orgId": org_id, "recordId": record_id, "now": now}
        await self._write(SCHEDULE_REEXTRACT_AQL if self._dialect == "arango" else SCHEDULE_REEXTRACT_CYPHER, binds)

    async def schedule_reproject(self, org_id: str, record_id: str, now: int) -> None:
        self._validate_retry({
            "orgId": org_id, "recordId": record_id, "attempts": 0, "dueAt": now, "lastError": "reproject",
            "createdAtTimestamp": now, "updatedAtTimestamp": now,
        })
        binds = {"orgId": org_id, "recordId": record_id, "now": now}
        await self._write(SCHEDULE_REPROJECT_AQL if self._dialect == "arango" else SCHEDULE_REPROJECT_CYPHER, binds)

    async def due_persist_retries(self, now: int, limit: int, *, reextract: bool = False) -> list[dict[str, Any]]:
        binds = {"now": now, "limit": max(1, limit), "reextract": reextract}
        statement = DUE_RETRIES_AQL if self._dialect == "arango" else DUE_RETRIES_CYPHER
        return list(await self._execute(statement, binds) or [])

    async def clear_persist_retry(self, record_id: str, due_at: int | None, transaction: str | None = None) -> bool:
        """With ``due_at``, only while the retry is still the one due then; without,
        whatever is pending (a newer write supersedes it)."""
        binds = {"recordId": record_id, "dueAt": due_at}
        statement = CLEAR_RETRY_AQL if self._dialect == "arango" else CLEAR_RETRY_CYPHER
        return bool(await self._write(statement, binds, transaction))

    async def delete_dangling_values(self, org_id: str, batch_size: int) -> int:
        binds = {"orgId": org_id, "batch": max(1, batch_size)}
        return await self._count(DANGLING_VALUES_AQL, DANGLING_VALUES_CYPHER, "removed", binds)

    def _orphan_binds(
        self,
        org_id: str,
        batch_size: int,
        marked_before_ms: int | None,
        entity_ids: list[str] | None,
        skip_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "orgId": org_id,
            "ids": entity_ids,
            "skipKinds": skip_kinds,
            "batch": max(1, batch_size),
            "cutoff": marked_before_ms,
            "aliasPrefix": alias_partition(""),
        }

    async def find_orphans(
        self, org_id: str, batch_size: int, marked_before_ms: int | None, skip_kinds: list[str] | None = None
    ) -> list[str]:
        binds = self._orphan_binds(org_id, batch_size, marked_before_ms, None, skip_kinds)
        if self._dialect == "arango":
            rows = await self._execute(FIND_ORPHANS_AQL, binds) or []
            return [row if isinstance(row, str) else str(row) for row in rows]
        rows = await self._execute(FIND_ORPHANS_CYPHER, binds) or []
        return [row if isinstance(row, str) else str(row.get("id") or "") for row in rows]

    async def delete_orphans(
        self,
        org_id: str,
        batch_size: int,
        marked_before_ms: int | None = None,
        entity_ids: list[str] | None = None,
    ) -> list[str]:
        if entity_ids is not None and not entity_ids:
            return []
        binds = self._orphan_binds(org_id, batch_size, marked_before_ms, entity_ids)
        if self._dialect == "arango":
            async def _delete_arango(txn: str | None) -> list[str]:
                rows = await self._write(ORPHAN_AQL, binds, txn) or []
                removed = [row if isinstance(row, str) else str(row) for row in rows]
                if removed:
                    sources = [f"{_COLLECTION}/{key}" for key in removed]
                    await self._write(DANGLING_SAME_AS_AQL, {"orgId": org_id, "sources": sources}, txn)
                await self._write(
                    SCAN_DANGLING_SAME_AS_AQL,
                    {"orgId": org_id, "batch": max(1, batch_size)},
                    txn,
                )
                return removed

            return await self._in_arango_txn([], [_COLLECTION, _SAME_AS], _delete_arango)
        rows = await self._write(ORPHAN_CYPHER, binds) or []
        return [row if isinstance(row, str) else str(row.get("id") or "") for row in rows]

    async def mark_orphans(self, org_id: str, now_ms: int, batch_size: int) -> int:
        _validator.validate_node_update(_COLLECTION, {"orphanedAt": now_ms})
        binds = {"orgId": org_id, "now": now_ms, "batch": max(1, batch_size)}
        return await self._count(MARK_ORPHANS_AQL, MARK_ORPHANS_CYPHER, "marked", binds)

    async def clear_orphan_marks(self, org_id: str, batch_size: int) -> int:
        binds = {"orgId": org_id, "batch": max(1, batch_size)}
        return await self._count(CLEAR_ORPHAN_MARKS_AQL, CLEAR_ORPHAN_MARKS_CYPHER, "cleared", binds)

    async def delete_dangling_mentions(self, entity_ids: list[str]) -> int:
        if self._dialect != "arango" or not entity_ids:
            return 0
        targets = [f"{_COLLECTION}/{key}" for key in entity_ids]
        return len(await self._write(DANGLING_MENTIONS_AQL, {"targets": targets}) or [])

    async def _count(self, aql: str, cypher: str, column: str, binds: dict[str, Any]) -> int:
        if self._dialect == "arango":
            return len(await self._write(aql, binds) or [])
        rows = await self._write(cypher, binds) or []
        if rows and isinstance(rows[0], dict):
            return int(rows[0].get(column) or 0)
        return 0


class NamedEntityGraphMixin:
    """Provider methods. ``_ner_dialect`` is ``arango`` or ``neo4j``."""

    _ner_dialect: str = ""

    def _named_entity_graph(self) -> NamedEntityGraph:
        execute = self.execute_query  # type: ignore[attr-defined]
        retry_conflicts = getattr(self, "_retry_write_conflicts", None)
        retry = (lambda write: retry_conflicts(write, None)) if retry_conflicts else None
        return NamedEntityGraph(
            execute,
            self._ner_dialect,
            retry,
            begin_txn=getattr(self, "begin_transaction", None),
            commit_txn=getattr(self, "commit_transaction", None),
            rollback_txn=getattr(self, "rollback_transaction", None),
            opens_txn=getattr(self, "opens_explicit_transaction", None),
        )

    def is_named_entity_write_retryable(self, error: BaseException) -> bool:
        """A deadlock, lock timeout or write conflict; on ArangoDB a unique-index
        violation from two writers inserting the same edge, where the loser retries
        and finds the edge; on Neo4j a node the sweep deleted under the write,
        which the retry creates again."""
        if self.is_write_conflict(error) or self.is_transient_error(error):  # type: ignore[attr-defined]
            return True
        pattern = _UNIQUE_VIOLATION if self._ner_dialect == "arango" else _NODE_GONE
        return bool(pattern.search(str(error)))

    async def create_named_entities_if_absent(self, nodes: list[dict]) -> None:
        await self._named_entity_graph().create_if_absent(nodes)

    async def find_named_entities(self, org_id: str, kind: str, norm_keys: list[str]) -> list[dict]:
        return await self._named_entity_graph().find(org_id, kind, norm_keys)

    async def get_named_entities_by_ids(self, org_id: str, ids: list[str]) -> list[dict]:
        return await self._named_entity_graph().by_ids(org_id, ids)

    async def find_named_entities_by_alias(
        self, org_id: str, pairs: list[tuple[str, str]], limit: int = 3
    ) -> list[dict]:
        return await self._named_entity_graph().alias_carriers(org_id, pairs, limit)

    async def find_named_entities_by_key_prefix(
        self, org_id: str, prefixes: list[tuple[str, str]], limit: int = 21
    ) -> list[dict]:
        return await self._named_entity_graph().by_key_prefix(org_id, prefixes, limit)

    async def get_named_entity_mentions_in_records(
        self, org_id: str, entity_ids: list[str], record_ids: list[str]
    ) -> list[dict]:
        return await self._named_entity_graph().mentions_in_records(org_id, entity_ids, record_ids)

    async def get_named_entity_date_spans(
        self, org_id: str, record_ids: list[str], start_ms: int, end_ms: int,
    ) -> dict[str, tuple[bool, int]]:
        return await self._named_entity_graph().date_spans(org_id, record_ids, start_ms, end_ms)

    async def get_named_entity_values_in_records(
        self, org_id: str, query: NamedEntityQueryLike | None, record_ids: list[str], per_record: int = 10,
    ) -> dict[str, list[str]]:
        return await self._named_entity_graph().values_in_records(org_id, query, record_ids, per_record)

    async def get_named_entity_mentions_from_records(self, org_id: str, record_ids: list[str]) -> list[dict]:
        return await self._named_entity_graph().mentions_from_records(org_id, record_ids)

    async def add_named_entity_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str]
    ) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        await self._named_entity_graph().add_aliases(
            org_id, kind, key, aliases, normalized, get_epoch_timestamp_in_ms()
        )

    async def remove_named_entity_aliases(
        self, org_id: str, kind: str, key: str, aliases: list[str], normalized: list[str]
    ) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        await self._named_entity_graph().remove_aliases(
            org_id, kind, key, aliases, normalized, get_epoch_timestamp_in_ms()
        )

    async def query_named_entities(self, org_id: str, query) -> dict:
        return await self._named_entity_graph().query(org_id, query)

    async def get_records_for_named_entities(
        self,
        org_id: str,
        entity_ids: list[str] | None = None,
        query=None,
        limit: int = 5000,
        within: list[str] | None = None,
    ) -> dict:
        return await self._named_entity_graph().records_for(org_id, entity_ids, query, limit, within)

    async def get_named_entities_for_record(self, record_id: str) -> list[dict]:
        return await self._named_entity_graph().entities_for_record(record_id)

    async def copy_named_entity_mentions(self, source_key: str, target_key: str) -> int:
        return await self._named_entity_graph().copy_mentions(source_key, target_key)

    async def resolve_named_entity_redirects(self, org_id: str, ids: list[str]) -> dict[str, str]:
        return await self._named_entity_graph().resolve_redirects(org_id, ids)

    async def page_named_entities_for_consolidation(
        self,
        org_id: str,
        kinds: list[str],
        limit: int,
        after_key: str | None = None,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._named_entity_graph().page_consolidation_entities(
            org_id, kinds, limit, after_key, transaction,
        )

    async def get_named_entity_pair_evidence(
        self,
        org_id: str,
        pairs: list[tuple[str, str]],
        max_shared_records: int = 5,
        max_shared_comentions: int = 5,
        max_record_sample: int = 100,
        max_bridge_degree: int = 500,
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._named_entity_graph().pair_evidence(
            org_id,
            pairs,
            max_shared_records=max_shared_records,
            max_shared_comentions=max_shared_comentions,
            max_record_sample=max_record_sample,
            max_bridge_degree=max_bridge_degree,
            transaction=transaction,
        )

    async def move_named_entity_mentions(
        self,
        org_id: str,
        from_key: str,
        to_key: str,
        *,
        set_merged_from: str | None = None,
        only_merged_from: str | None = None,
        dry_run: bool = False,
        transaction: str | None = None,
    ) -> int:
        return await self._named_entity_graph().move_mentions(
            org_id,
            from_key,
            to_key,
            set_merged_from=set_merged_from,
            only_merged_from=only_merged_from,
            dry_run=dry_run,
            transaction=transaction,
        )

    async def restore_named_entity_mentions(
        self,
        org_id: str,
        edges: list[dict[str, Any]],
        transaction: str | None = None,
        *,
        expected_edges: list[dict[str, Any]] | None = None,
    ) -> int:
        return await self._named_entity_graph().restore_mentions(
            org_id, edges, transaction, expected_edges=expected_edges,
        )

    async def flatten_named_entity_redirects(
        self,
        org_id: str,
        loser_key: str,
        winner_key: str,
        transaction: str | None = None,
    ) -> int:
        return await self._named_entity_graph().flatten_redirects(
            org_id, loser_key, winner_key, transaction,
        )

    async def get_named_entity_membership(
        self,
        org_id: str,
        entity_ids: list[str],
        transaction: str | None = None,
    ) -> dict[str, dict[str, list[str]]]:
        return await self._named_entity_graph().membership(org_id, entity_ids, transaction)

    async def sync_named_entity_org_links(
        self,
        org_id: str,
        links: list[dict[str, Any]],
        prune_entity_ids: list[str] | None = None,
        transaction: str | None = None,
        *,
        expected_entity_states: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        return await self._named_entity_graph().sync_org_links(
            org_id,
            links,
            prune_entity_ids=prune_entity_ids,
            transaction=transaction,
            expected_entity_states=expected_entity_states,
        )

    async def get_linked_organizations_for_named_entities(
        self,
        org_id: str,
        entity_ids: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._named_entity_graph().linked_orgs(org_id, entity_ids, transaction)

    async def get_named_entities_for_organizations(
        self,
        org_id: str,
        organization_ids: list[str],
        transaction: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._named_entity_graph().linked_named_entities(org_id, organization_ids, transaction)

    async def schedule_named_entity_persist_retry(
        self, org_id: str, record_id: str, error: str, attempts_so_far: int = 0,
    ) -> int:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        return await self._named_entity_graph().schedule_persist_retry(
            org_id, record_id, error, get_epoch_timestamp_in_ms(), PERSIST_RETRY_BASE_MS, PERSIST_RETRY_MAX_MS,
            attempts_so_far,
        )

    async def schedule_named_entity_reproject(self, org_id: str, record_id: str) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        await self._named_entity_graph().schedule_reproject(org_id, record_id, get_epoch_timestamp_in_ms())

    async def get_due_named_entity_persist_retries(self, limit: int, *, reextract: bool = False) -> list[dict]:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        return await self._named_entity_graph().due_persist_retries(
            get_epoch_timestamp_in_ms(), limit, reextract=reextract,
        )

    async def schedule_named_entity_reextract(self, org_id: str, record_id: str) -> None:
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        await self._named_entity_graph().schedule_reextract(org_id, record_id, get_epoch_timestamp_in_ms())

    async def clear_named_entity_persist_retry(
        self, record_id: str, due_at: int | None, transaction: str | None = None,
    ) -> bool:
        return await self._named_entity_graph().clear_persist_retry(record_id, due_at, transaction)

    async def replace_named_entity_values(
        self, record_id: str, docs: list[dict], transaction: str | None = None,
    ) -> None:
        await self._named_entity_graph().replace_values(record_id, docs, transaction)

    async def delete_dangling_named_entity_values(self, org_id: str, batch_size: int = 200) -> int:
        return await self._named_entity_graph().delete_dangling_values(org_id, batch_size)

    async def find_orphan_named_entities(
        self,
        org_id: str,
        batch_size: int = 200,
        marked_before_ms: int | None = None,
        skip_kinds: list[str] | None = None,
    ) -> list[str]:
        return await self._named_entity_graph().find_orphans(org_id, batch_size, marked_before_ms, skip_kinds)

    async def delete_orphan_named_entities(
        self,
        org_id: str,
        batch_size: int = 200,
        marked_before_ms: int | None = None,
        entity_ids: list[str] | None = None,
    ) -> list[str]:
        return await self._named_entity_graph().delete_orphans(org_id, batch_size, marked_before_ms, entity_ids)

    async def mark_orphan_named_entities(self, org_id: str, now_ms: int, batch_size: int = 200) -> int:
        return await self._named_entity_graph().mark_orphans(org_id, now_ms, batch_size)

    async def clear_orphan_named_entity_marks(self, org_id: str, batch_size: int = 200) -> int:
        return await self._named_entity_graph().clear_orphan_marks(org_id, batch_size)

    async def delete_dangling_named_entity_mentions(self, entity_ids: list[str]) -> int:
        return await self._named_entity_graph().delete_dangling_mentions(entity_ids)


_DATE_KINDS = frozenset({EntityKind.DATE.value, EntityKind.DATE_RANGE.value, EntityKind.DATE_TIME.value})
_VALUE_KIND_NAMES = frozenset(kind.value for kind in VALUE_KINDS)
# A kind that names a typed constraint's own kind narrows that constraint; any
# other kind in the filter is a constraint of its own ("mentions some such entity").
_TYPED_CONSTRAINT_KINDS = {
    "date": _DATE_KINDS,
    "amount": frozenset({EntityKind.CURRENCY.value}),
    "quantity": frozenset({EntityKind.DIMENSION.value, EntityKind.AGE.value, EntityKind.DURATION.value}),
    "percent": frozenset({EntityKind.PERCENTAGE.value}),
}
_NO_VALUE = {
    "kinds": [], "dateStart": None, "dateEnd": None, "amountMin": None, "amountMax": None, "currency": "",
    "quantityMin": None, "quantityMax": None, "dimension": "", "percentMin": None, "percentMax": None,
}


@dataclass(frozen=True)
class _Part:
    """One way to satisfy a constraint: entity nodes or value rows."""

    source: str
    binds: dict[str, Any]


def filter_constraints(entity_ids: list[str] | None, query: NamedEntityQueryLike | None) -> list[list[_Part]]:
    """The filter's constraints, each a union of parts; every constraint must hold."""
    kinds = [str(kind) for kind in ((query.kinds if query else None) or [])]
    prefix = ((query.name_prefix if query else "") or "").strip().lower()
    ids = [str(item) for item in (entity_ids or []) if item]
    node_kinds = [kind for kind in kinds if kind not in _VALUE_KIND_NAMES]
    consumed: set[str] = set()
    constraints: list[list[_Part]] = []
    if ids or prefix:
        # A name or an id only ever matches an entity node, so only node kinds narrow it;
        # a value kind is a constraint of its own below ("records about Acme that state an
        # amount": entity_ids with kinds=["currency"]).
        consumed.update(node_kinds)
        constraints.append([_Part("node", {"ids": ids, "kinds": node_kinds, "prefix": prefix})])
    if query is not None:
        typed = {
            "date": query.date_start_ms is not None and {"dateStart": query.date_start_ms, "dateEnd": query.date_end_ms},
            "amount": query.amount_min is not None and {
                "amountMin": query.amount_min, "amountMax": query.amount_max, "currency": query.currency or "",
            },
            "quantity": query.quantity_min is not None and {
                "quantityMin": query.quantity_min, "quantityMax": query.quantity_max, "dimension": query.dimension or "",
            },
            "percent": query.percent_min is not None and {"percentMin": query.percent_min, "percentMax": query.percent_max},
        }
        for name, binds in typed.items():
            if not binds:
                continue
            own = [kind for kind in kinds if kind in _TYPED_CONSTRAINT_KINDS[name]]
            consumed.update(own)
            constraints.append([_Part("value", {**_NO_VALUE, **binds, "kinds": own})])
    rest = [kind for kind in kinds if kind not in consumed]
    if rest:
        parts = []
        rest_nodes = [kind for kind in rest if kind not in _VALUE_KIND_NAMES]
        rest_values = [kind for kind in rest if kind in _VALUE_KIND_NAMES]
        if rest_nodes:
            parts.append(_Part("node", {"ids": [], "kinds": rest_nodes, "prefix": ""}))
        if rest_values:
            parts.append(_Part("value", {**_NO_VALUE, "kinds": rest_values}))
        constraints.append(parts)
    return constraints


def _record_ids(rows: list | None) -> list[str]:
    ids = []
    for row in rows or []:
        value = row if isinstance(row, str) else (row.get("recordId") or row.get("matched") if isinstance(row, dict) else None)
        if value:
            ids.append(str(value))
    return list(dict.fromkeys(ids))


def _copied_value(row: dict[str, Any], target_key: str) -> dict[str, Any]:
    doc = {key: value for key, value in row.items() if key not in ("_key", "_id", "_rev", "id")}
    doc["recordId"] = target_key
    doc["id"] = value_mention_key(target_key, str(row.get("kind") or ""), str(row.get("normKey") or ""))
    return doc


def _unwrap(rows: list | None) -> list[dict]:
    out = []
    for row in rows or []:
        if isinstance(row, dict) and "n" in row and isinstance(row["n"], dict):
            out.append(row["n"])
        elif isinstance(row, dict):
            out.append(row)
    return out
