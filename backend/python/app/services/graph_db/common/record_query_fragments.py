"""The record query's store fragments: one builder per query dialect behind one
protocol. See ``docs/record-query.md``.

A provider asks its dialect's builder for the text of a rule instead of spelling
the rule inline, so the rule reads the same on every store and a store
difference stays a per-dialect constant here, never a store-name branch in
shared code. A builder only builds text; the provider binds parameters and runs
the query.

Two kinds of fragment, by what the query that uses them returns:

- a **key fragment** narrows a scan (candidates, a walk, a prune). The scan runs
  over records the asker may not read, so a query built from key fragments
  returns record ids and sort keys only, never a property of a record;
- a **fact fragment** reads record facts (field values, names, people, links).
  It takes ``admitted: AdmittedIds``, required: the access check's proof for
  exactly the ids it reads, so no fact is read for a record the check has not
  admitted.

Access is decided once, by the access check (``entity_permissions.admit``); no
fragment here re-states who may read what.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.record_visibility import (
    aql_live_record,
    cypher_live_record,
    sql_live_record,
)

if TYPE_CHECKING:
    from app.modules.retrieval.entity_permissions import AdmittedIds
    from app.modules.retrieval.record_query.pushdown import PushedFacts


class Dialect(str, Enum):
    CYPHER = "cypher"
    AQL = "aql"
    SQL = "sql"


class FragmentKind(str, Enum):
    KEYS = "keys"
    FACTS = "facts"


@dataclass(frozen=True)
class FactScope:
    """The clause that binds ``alias`` to each admitted record, and the
    parameters it needs (only the admitted ids)."""

    text: str
    params: dict[str, Any]


@runtime_checkable
class RecordQueryFragments(Protocol):
    """The fragments every dialect builds. ``KINDS`` names each method's kind; a
    fact fragment takes ``admitted`` keyword only, never defaulted."""

    dialect: Dialect
    KINDS: dict[str, FragmentKind]

    def live_record(self, alias: str) -> str:
        """Key fragment: ``alias`` is a record that is not in the trash."""
        ...

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        """Fact fragment: ``alias`` is each admitted record, from the ids bound as ``param``."""
        ...

    def same_family(self, child: str, parent: str, param: str) -> str:
        """Key fragment: ``child`` and ``parent`` are of one record-type family; ``param`` holds the families
        (``record_types.family_type_sets``), each a list of record types."""
        ...

    def stamp_current(self, alias: str, prefix: str) -> str:
        """Key fragment: the stored text shows that ``alias``'s values chunk was read at its current source version.
        ``prefix`` is the parameter bound to ``stamp_prefix(chunk)``. Never null: anything the text does not show
        (a stamp above the version, another number spelling, a property of another type) reads as not current, so a
        prune built on it keeps the record."""
        ...

    def role_missing(self, alias: str, param: str, org_param: str) -> str:
        """Key fragment: ``alias`` has no person-role edge of a type in ``param`` to a person of the org in
        ``org_param``. A prune of known misses for "nobody holds the role": the evaluator decides every record kept."""
        ...


@runtime_checkable
class HierarchyFragments(Protocol):
    """The walk and parent fragments of a dialect whose provider serves the hierarchy."""

    def walk_link_hop(self, root: str, member: str, edge: str, direction: str) -> str:
        """Key fragment: the pattern from ``root`` to ``member`` over one record link ``edge``, in ``direction``
        ("out": root to member, "in": member to root, "any")."""
        ...

    def parent_ids(self, alias: str, param: str, relations: str, content: str, at_most: str, *, admitted: AdmittedIds) -> str:
        """Fact fragment: the ids of the records that contain each admitted record ``alias`` over a relation in
        ``relations`` (the bound ``containment.containment_param()``: a child's parent, an attachment's carrier),
        each once, as many as ``at_most`` holds (``parents_at_most``). A parent counts when ``inside`` it would reach the
        record: it is of the record's own family (``param`` holds the families), or it is of no family (a mail, a message)
        and the record is content (``content`` holds ``record_types.CONTENT_TYPES``). Ids only, so the engine admits each
        before it reads anything of it. As many ids as were asked for may not be all: the engine then asks for more, since
        those it holds may be ones the user cannot open."""
        ...


# Parents a row carries unless more are asked for: a record of a tree has one; more says the source wrote a diamond.
PARENTS_PER_ROW = 5
_DIRECTIONS = ("out", "in", "any")

_HIERARCHY_KINDS: dict[str, FragmentKind] = {
    "live_record": FragmentKind.KEYS, "admitted_records": FragmentKind.FACTS, "same_family": FragmentKind.KEYS,
    "role_missing": FragmentKind.KEYS, "stamp_current": FragmentKind.KEYS,
    "walk_link_hop": FragmentKind.KEYS, "parent_ids": FragmentKind.FACTS,
}


def parents_at_most(facts: PushedFacts) -> int:
    """How many parents a row read with ``facts`` carries at most."""
    return int(facts.get("parents_at_most") or PARENTS_PER_ROW)


def _direction(direction: str) -> str:
    # The direction is spelled into the query text, so only a member of the closed set reaches it.
    for known in _DIRECTIONS:
        if known == direction:
            return known
    raise ValueError(f"not a link direction: {direction!r}")


#: What follows a chunk's stamp in ``claims.encode_map``'s text: the next entry, or the end of the map.
STAMP_ENDS = (",", "}")


def stamp_prefix(chunk: int) -> str:
    """A chunk's entry in the stored ``valuesAsOf`` text, up to its value (``claims.encode_map``: sorted keys, no
    spaces)."""
    return f'"{int(chunk)}":'


def stamp_needles(chunk: int, version: object) -> list[str]:
    """The texts ``stamp_current`` looks for when the record's source version is ``version``, as a store spells a
    number: one of them is in the stored map exactly when the chunk's stamp equals the version."""
    return [f"{stamp_prefix(chunk)}{version}{end}" for end in STAMP_ENDS]


def _ids(admitted: AdmittedIds) -> list[str]:
    # Imported here: the access module imports this package's helpers. Whoever holds a proof has it loaded.
    from app.modules.retrieval.entity_permissions import AdmittedIds

    if not isinstance(admitted, AdmittedIds):
        raise TypeError("a fact fragment needs the access check's AdmittedIds")
    return list(admitted.ids)


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SQL_PLACEHOLDER = re.compile(r"\$[1-9][0-9]*")


def _checked(name: str, form: re.Pattern[str] = _IDENTIFIER) -> str:
    """``name`` as a query names an alias or a parameter: the only text a fragment puts into a statement, so it is
    checked here rather than trusted from the caller."""
    if not isinstance(name, str) or not form.fullmatch(name):
        raise ValueError("a fragment's alias or parameter must be a plain identifier")
    return name


# Filled with checked identifiers only (``_checked``); the ids are bound as the parameter, never written in.
_CYPHER_ADMITTED = "UNWIND $<param> AS <alias>_id WITH DISTINCT <alias>_id MATCH (<alias>:Record {id: <alias>_id})"
_CYPHER_ROLE_MISSING = ("NOT EXISTS { MATCH (<alias>)-[rm:ENTITYRELATIONS]-(rp:User|Person) "
                        "WHERE rm.edgeType IN $<param> AND rp.orgId = $<org_param> }")
# Each parent once before the limit: one over both relations never hides a second one.
_CYPHER_PARENTS = ("COLLECT { MATCH (par:Record)-[pr:NODE_RELATION]->(<alias>) WHERE pr.relationshipType IN $<relations> "
                   "AND par.orgId = <alias>.orgId AND <live> AND (<family> OR (none(fam IN $<param> WHERE par.recordType IN fam) "
                   "AND <alias>.recordType IN $<content>)) RETURN DISTINCT par.id LIMIT $<at_most> }")


def cypher_link_hop(root: str, member: str, edge: str, direction: str) -> str:
    """``walk_link_hop`` in Cypher. A function of its own: the check that Neo4j's statement texts are a closed set
    (tests/support/query_vocabulary.py) follows a call by its name, and that one is also the other dialects'."""
    left, right = {"out": ("-", "->"), "in": ("<-", "-"), "any": ("-", "-")}[_direction(direction)]
    return f"({root}){left}[{edge}:RECORD_LINK]{right}({member}:Record)"


class CypherFragments:
    dialect = Dialect.CYPHER
    KINDS = _HIERARCHY_KINDS

    def live_record(self, alias: str) -> str:
        return cypher_live_record(_checked(alias))  # vocabulary: closed (an alias the callers write; _checked refuses anything but a plain name)

    def stamp_current(self, alias: str, prefix: str) -> str:
        r, p = _checked(alias), _checked(prefix)
        stamps = f"coalesce({r}.valuesAsOf, '')"
        at = " OR ".join(f"{stamps} CONTAINS (${p} + toStringOrNull({r}.sourceVersion) + '{end}')" for end in STAMP_ENDS)
        return (f"coalesce(({r}.sourceVersion IS NULL AND ({stamps} = '' OR {stamps} CONTAINS ${p})) "
                f"OR ({r}.sourceVersion IS NOT NULL AND ({at})), false)")

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        text = _CYPHER_ADMITTED.replace("<param>", _checked(param)).replace("<alias>", _checked(alias))
        return FactScope(text, {param: ids})

    def same_family(self, child: str, parent: str, param: str) -> str:
        return f"any(fam IN ${param} WHERE {child}.recordType IN fam AND {parent}.recordType IN fam)"

    def role_missing(self, alias: str, param: str, org_param: str) -> str:
        return (_CYPHER_ROLE_MISSING.replace("<alias>", _checked(alias)).replace("<param>", _checked(param))
                .replace("<org_param>", _checked(org_param)))

    def walk_link_hop(self, root: str, member: str, edge: str, direction: str) -> str:
        return cypher_link_hop(root, member, edge, direction)

    def parent_ids(self, alias: str, param: str, relations: str, content: str, at_most: str, *, admitted: AdmittedIds) -> str:
        _ids(admitted)
        alias, param, relations, content, at_most = (_checked(name) for name in (alias, param, relations, content, at_most))
        filled = _CYPHER_PARENTS.replace("<live>", cypher_live_record("par")).replace("<family>", self.same_family(alias, "par", param))
        return (filled.replace("<alias>", alias).replace("<param>", param).replace("<relations>", relations)
                .replace("<content>", content).replace("<at_most>", at_most))


class AqlFragments:
    dialect = Dialect.AQL
    KINDS = _HIERARCHY_KINDS

    def live_record(self, alias: str) -> str:
        return aql_live_record(_checked(alias))

    def stamp_current(self, alias: str, prefix: str) -> str:
        r, p = _checked(alias), _checked(prefix)
        stamps = f'TO_STRING(NOT_NULL({r}.valuesAsOf, ""))'
        at = " OR ".join(f'CONTAINS({stamps}, CONCAT(@{p}, TO_STRING({r}.sourceVersion), "{end}"))'
                         for end in STAMP_ENDS)
        return (f'(({r}.sourceVersion == null AND ({stamps} == "" OR CONTAINS({stamps}, @{p}))) '
                f"OR ({r}.sourceVersion != null AND ({at})))")

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        alias, param = _checked(alias), _checked(param)
        return FactScope(f"FOR {alias}_id IN @{param} "
                         f"LET {alias} = DOCUMENT({CollectionNames.RECORDS.value}, {alias}_id) "
                         f"FILTER {alias} != null", {param: ids})

    def same_family(self, child: str, parent: str, param: str) -> str:
        return (f"LENGTH(FOR fam IN @{param} FILTER {child}.recordType IN fam AND {parent}.recordType IN fam "
                "LIMIT 1 RETURN 1) > 0")

    def role_missing(self, alias: str, param: str, org_param: str) -> str:
        return (f"LENGTH(FOR rp, rm IN 1..1 ANY {alias} {CollectionNames.ENTITY_RELATIONS.value} "
                f'FILTER (IS_SAME_COLLECTION("{CollectionNames.USERS.value}", rp) '
                f'OR IS_SAME_COLLECTION("{CollectionNames.PEOPLE.value}", rp)) '
                f"AND rm.edgeType IN @{param} AND rp.orgId == @{org_param} LIMIT 1 RETURN 1) == 0")

    def walk_link_hop(self, root: str, member: str, edge: str, direction: str) -> str:
        keyword = {"out": "OUTBOUND", "in": "INBOUND", "any": "ANY"}[_direction(direction)]
        return f"FOR {member}, {edge} IN 1..1 {keyword} {root} {CollectionNames.RECORD_LINKS.value}"

    def parent_ids(self, alias: str, param: str, relations: str, content: str, at_most: str, *, admitted: AdmittedIds) -> str:
        _ids(admitted)
        alias, param, relations, content, at_most = (_checked(name) for name in (alias, param, relations, content, at_most))
        # COLLECT before the limit: a parent over both relations is one entry and never hides a second parent.
        return (f"(FOR par, pr IN 1..1 INBOUND {alias} {CollectionNames.NODE_RELATIONS.value} "
                f"FILTER pr.relationshipType IN @{relations} "
                f'AND IS_SAME_COLLECTION("{CollectionNames.RECORDS.value}", par) AND par.orgId == {alias}.orgId '
                f"AND {aql_live_record('par')} AND ({self.same_family(alias, 'par', param)} "
                f"OR (LENGTH(FOR fam IN @{param} FILTER par.recordType IN fam LIMIT 1 RETURN 1) == 0 "
                f"AND {alias}.recordType IN @{content})) "
                f"COLLECT parent = par._key LIMIT @{at_most} RETURN parent)")


# A record's node as ``sql_node`` takes its collection.
SQL_RECORDS = f"(SELECT '{CollectionNames.RECORDS.value}'::text)"


def sql_record_link(edge: str) -> str:
    """The ``graph.edges`` row ``edge`` is a record link. A link is stored in either collection: the pair's hierarchy edge is
    the ``nodeRelations`` row with no ``ekey``."""
    e = _checked(edge)
    links, relations = CollectionNames.RECORD_LINKS.value, CollectionNames.NODE_RELATIONS.value
    return f"{e}.coll IN ('{relations}', '{links}') AND ({e}.coll = '{links}' OR {e}.ekey <> '')"


def sql_node(alias: str, collection: str, key: str) -> str:
    """A ``FROM`` item: ``alias`` is the ``graph.nodes`` row of ``collection`` and id ``key`` in the org ``$1``.

    ``collection`` is a column of an item before this one or a subselect, never a constant: the planner takes a partial index
    of a collection only for a condition it can read, and with the statistics of before a first sync it took one led by the org
    alone, which reads every record of the organisation for each one looked up. So only the primary key is left."""
    return (f"LATERAL (SELECT sn.org_id, sn.coll, sn.id, sn.doc FROM graph.nodes sn "
            f"WHERE sn.org_id = $1 AND sn.coll = {collection} AND sn.id = {key} OFFSET 0) {_checked(alias)}")


def sql_edges_at(edge: str, end: str, key: str, where: str, *, joined: str = "", links: bool = False) -> str:
    """The rest of a select over the edges ``edge`` of the org ``$1`` with the record ``key`` at their ``end`` (``from`` or
    ``to``), from its ``FROM`` on: ``joined`` holds more ``FROM`` items and ``where`` the edge's collection and more conditions.
    ``links``: record links, read by the index of a record's neighbours.

    The id is asked for as a range and in its order: with sorts switched off (as the statements of the record query run) only
    an index led by that end answers. An equality makes the order redundant, and with old statistics the planner then read every
    edge of the organisation for each record."""
    e = _checked(edge)
    column, kind = (f'{e}.{end}_id COLLATE "C"', f"{sql_record_link(e)} AND ") if links else (f"{e}.{end}_id", "")
    return (f"FROM graph.edges {e}{joined} WHERE {e}.org_id = $1 AND {e}.{end}_coll = '{CollectionNames.RECORDS.value}' "
            f"AND {column} >= {key} AND {column} <= {key} AND {kind}{where} ORDER BY {column} OFFSET 0")


class SqlFragments:
    """Over ``graph.nodes`` rows; ``param`` is the caller's placeholder (``$2``), and ``$1`` is the org in every statement."""

    dialect = Dialect.SQL
    KINDS = _HIERARCHY_KINDS

    def live_record(self, alias: str) -> str:
        return sql_live_record(_checked(alias))

    def stamp_current(self, alias: str, prefix: str) -> str:
        r, p = _checked(alias), _checked(prefix, _SQL_PLACEHOLDER)
        stamps, version = f"coalesce({r}.doc->>'valuesAsOf', '')", f"({r}.doc->>'sourceVersion')"
        at = " OR ".join(f"strpos({stamps}, {p}::text || {version} || '{end}') > 0" for end in STAMP_ENDS)
        return (f"coalesce(({version} IS NULL AND ({stamps} = '' OR strpos({stamps}, {p}::text) > 0)) "
                f"OR ({version} IS NOT NULL AND ({at})), false)")

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        alias, param = _checked(alias), _checked(param, _SQL_PLACEHOLDER)
        return FactScope(f"unnest({param}::text[]) AS {alias}_id(id) CROSS JOIN {sql_node(alias, SQL_RECORDS, f'{alias}_id.id')}",
                         {param: ids})

    def role_missing(self, alias: str, param: str, org_param: str) -> str:
        """``param`` is a text[] of edge types; a person edge is an entity-relations row with the record on one side
        and a user or person node on the other. Each side is a probe of its own: no index serves an OR of the two."""
        r = _checked(alias)
        types, org = _checked(param, _SQL_PLACEHOLDER), _checked(org_param, _SQL_PLACEHOLDER)
        people = f"('{CollectionNames.USERS.value}', '{CollectionNames.PEOPLE.value}')"

        def held(near: str, far: str) -> str:
            return "EXISTS (SELECT 1 " + sql_edges_at(
                "rm", near, f"{r}.id",
                f"rm.coll = '{CollectionNames.ENTITY_RELATIONS.value}' AND rm.{far}_coll IN {people} "
                f"AND rm.doc->>'edgeType' = ANY({types}::text[]) AND rp.doc->>'orgId' = {org}",
                joined=f" CROSS JOIN {sql_node('rp', f'rm.{far}_coll', f'rm.{far}_id')}") + ")"

        return f"NOT ({held('from', 'to')} OR {held('to', 'from')})"

    def same_family(self, child: str, parent: str, param: str) -> str:
        """``param`` is a jsonb array of arrays of record types."""
        return (f"EXISTS (SELECT 1 FROM jsonb_array_elements({param}::jsonb) AS fam(types) "
                f"WHERE fam.types ? ({child}.doc->>'recordType') AND fam.types ? ({parent}.doc->>'recordType'))")

    def walk_link_hop(self, root: str, member: str, edge: str, direction: str) -> str:
        """The ``FROM`` items that bind ``edge`` (its ``far`` end and ``relation``) and the node row ``member`` to each
        record link of the node row ``root``. Each direction is a read of its own, by the end that names ``root``."""
        root, edge = _checked(root), _checked(edge)

        def arm(near: str, far: str) -> str:
            return (f"(SELECT x.{far}_id AS far, x.doc->>'relationshipType' AS relation "
                    + sql_edges_at("x", near, f"{root}.id", f"x.{far}_coll = '{CollectionNames.RECORDS.value}'", links=True) + ")")

        arms = {"out": [arm("from", "to")], "in": [arm("to", "from")],
                "any": [arm("from", "to"), arm("to", "from")]}[_direction(direction)]
        return (f"CROSS JOIN LATERAL ({' UNION ALL '.join(arms)}) {edge} "
                f"CROSS JOIN {sql_node(member, SQL_RECORDS, f'{edge}.far')}")

    def parent_ids(self, alias: str, param: str, relations: str, content: str, at_most: str, *, admitted: AdmittedIds) -> str:
        """``param`` is a jsonb array of arrays of record types, ``relations`` and ``content`` are text[]. A pair holds one
        containment edge (the row with no ``ekey``), so a parent is one row."""
        _ids(admitted)
        r = _checked(alias)
        families, kinds, contents, limit = (_checked(p, _SQL_PLACEHOLDER) for p in (param, relations, content, at_most))
        return "ARRAY(SELECT par.id " + sql_edges_at(
            "pr", "to", f"{r}.id",
            f"pr.coll = '{CollectionNames.NODE_RELATIONS.value}' AND pr.ekey = '' AND pr.from_coll = '{CollectionNames.RECORDS.value}' "
            f"AND pr.doc->>'relationshipType' = ANY({kinds}::text[]) AND par.doc->>'orgId' = $1 AND {sql_live_record('par')} "
            f"AND ({self.same_family(r, 'par', families)} OR (NOT EXISTS (SELECT 1 FROM jsonb_array_elements({families}::jsonb) AS fam(types) "
            f"WHERE fam.types ? (par.doc->>'recordType')) AND {r}.doc->>'recordType' = ANY({contents}::text[])))",
            joined=f" CROSS JOIN {sql_node('par', SQL_RECORDS, 'pr.from_id')}") + f" LIMIT {limit})"


FRAGMENTS: dict[Dialect, RecordQueryFragments] = {
    b.dialect: b for b in (CypherFragments(), AqlFragments(), SqlFragments())
}


def fragments_for(dialect: Dialect) -> RecordQueryFragments:
    """The builder for ``dialect``."""
    return FRAGMENTS[Dialect(dialect)]


def hierarchy_fragments_for(dialect: Dialect) -> HierarchyFragments:
    """The walk and parent builder for ``dialect``; a TypeError for a dialect whose provider does not serve them."""
    builder = FRAGMENTS[Dialect(dialect)]
    if not isinstance(builder, HierarchyFragments):
        raise TypeError(f"{dialect} builds no hierarchy fragments")
    return builder


__all__ = [
    "FRAGMENTS",
    "PARENTS_PER_ROW",
    "SQL_RECORDS",
    "AqlFragments",
    "CypherFragments",
    "Dialect",
    "FactScope",
    "FragmentKind",
    "HierarchyFragments",
    "RecordQueryFragments",
    "STAMP_ENDS",
    "SqlFragments",
    "fragments_for",
    "hierarchy_fragments_for",
    "parents_at_most",
    "sql_edges_at",
    "sql_node",
    "sql_record_link",
    "stamp_needles",
    "stamp_prefix",
]
