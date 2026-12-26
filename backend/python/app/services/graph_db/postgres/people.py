"""People a record names: persons keyed by a source's own user id, the promotion of a person to a user, the lookup of a principal by email, and the
``entityRelations`` edges between records and the people (and organisations) they name.

The rules are those of ``Neo4jProvider``, in the ambient org (``current_org_id()``): an ``org_id`` argument is only checked against it (another org reads
nothing, a write refuses it). An ``entityRelations`` edge is one per pair and ``edgeType`` (``_ekey``), as Neo4j's ``MERGE ... {edgeType}``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    PERSON_CRM_EDGES,
    PERSON_TRANSFERABLE_EDGES,
    CollectionNames,
    EntityOrigin,
    PersonMigrationMode,
)
from app.core.org_context import current_org_id
from app.models.entities import Person
from app.services.graph_db.common.record_people_summary import (
    check_people_summary_args,
    pick_people_summary,
)
from app.services.graph_db.postgres.base import _arango, _doc, _ekey, _j
from app.services.graph_db.postgres.identity import IdentityMixin, _soft
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from app.core.db import Tx

_ER = CollectionNames.ENTITY_RELATIONS.value
_ENDS = ("_from", "_to", "from_id", "to_id", "from_collection", "to_collection")
# A principal found by email: (collection, the permission type a grant to it carries), in the order an address is resolved (a member before a group
# before a person), as the Arango provider reads them one after the other; Neo4j's unordered match leaves the order open.
_BY_EMAIL = ((CollectionNames.USERS.value, "USER"), (CollectionNames.GROUPS.value, "GROUP"), (CollectionNames.PEOPLE.value, "USER"))
_BY_EMAIL_COLLS = [c for c, _ in _BY_EMAIL]

# $1 org, $2 record ids, $3 edge types. Both ends belong to the org: the record and the user or person node it points at.
_PEOPLE_SUMMARY_SQL = """/* pipeshub:graph.get_records_people_summary */ SELECT e.from_id AS record_id, e.doc->>'edgeType' AS edge_type, p.id, p.coll,
        p.doc->>'fullName' AS full_name, p.doc->>'firstName' AS first_name, p.doc->>'lastName' AS last_name, p.doc->>'email' AS email,
        CASE WHEN jsonb_typeof(e.doc->'sourceTimestamp') = 'number' THEN (e.doc->>'sourceTimestamp')::float8 END AS source_ts
    FROM graph.nodes r
    JOIN graph.edges e ON e.org_id = r.org_id AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.from_id = r.id
    JOIN graph.nodes p ON p.org_id = e.org_id AND p.coll = e.to_coll AND p.id = e.to_id
    WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'orgId' = $1
      AND e.to_coll IN ('users', 'person') AND e.doc->>'edgeType' = ANY($3::text[]) AND p.doc->>'orgId' = $1"""


def _created(value: Any) -> int | None:  # noqa: ANN401
    """A stored creation time as an int (a jsonb number arrives as text or a number)."""
    try:
        return int(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _relation_ends(e: dict) -> tuple[str, str, str, str] | None:
    """(from_coll, from_id, to_coll, to_id) of an edge in either shape, or None when an end is missing (Neo4j skips such an edge)."""
    if "_from" in e and "_to" in e:
        fc, _, fi = str(e["_from"] or "").partition("/")
        tc, _, ti = str(e["_to"] or "").partition("/")
    elif "from_id" in e and "to_id" in e:
        fc, fi, tc, ti = e.get("from_collection") or "", e["from_id"] or "", e.get("to_collection") or "", e["to_id"] or ""
    else:
        return None
    return (fc, fi, tc, ti) if fc and fi and tc and ti else None



class PeopleMixin(IdentityMixin):
    # ---- persons a source names by its own user id --------------------------------------------------------------------------------
    @_soft(None, flag=True)
    async def get_person_by_source_key(self, source_key: str, org_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> Person | None:
        """The person of this org with this source key (``"<connector id>:<source user id>"``); as ``get_person_by_email``, a document field with no index."""
        if not self._mine(org_id):
            return None
        org = current_org_id()
        if isinstance(source_key, str) and 0 < len(source_key) <= 400:      # the vetted read of graph_0006
            d = await self._one("/* pipeshub:graph.person_by_source_key */ SELECT node_id, doc FROM graph.person_by_source_key($1)", source_key, transaction=transaction)
        else:
            d = await self._one("/* pipeshub:graph.get_person_by_source_key */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'sourceKey' = $2 ORDER BY id LIMIT 1",
                                org, source_key, transaction=transaction)
        return Person.from_arango_person(_arango(d, "person")) if d else None

    @_soft(None, flag=True)
    async def upsert_person_by_source_key(self, person: Person, transaction: str | None = None, *, raise_on_error: bool = False) -> str | None:
        """The id of the person of this org with this source key, created when there is none; an existing one is never changed. Two creators of one key are
        serialised by a lock on it, so both answer the one node. A person of another org is refused, one without a source key fails."""
        org = current_org_id()
        node = person.to_arango_person()
        self._require_org(person.org_id)
        if not person.source_key:
            raise ValueError("a person keyed by source needs a source key")
        self._validator.validate_node(CollectionNames.PEOPLE.value, node)
        async with self._atomic(transaction) as tid:
            await self._id_rows("/* pipeshub:graph.upsert_person_source_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", [f"person_source:{org}:{person.source_key}"],
                                tid, write=True)
            if len(person.source_key) <= 400:      # the vetted read of graph_0006
                rows = await self._id_rows("/* pipeshub:graph.person_by_source_key */ SELECT node_id AS id FROM graph.person_by_source_key($1)", [person.source_key], tid)
            else:
                rows = await self._id_rows("/* pipeshub:graph.upsert_person_source_find */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'sourceKey' = $2 ORDER BY id LIMIT 1",
                                           [org, person.source_key], tid)
            if rows:
                return rows[0]["id"]
            return node["_key"] if await self.create_node_if_absent(node["_key"], "person", node, tid) else None

    async def get_people_by_source_key_prefixes(self, org_id: str, prefixes: list[str], *, after_id: str = "", limit: int = 500) -> list[dict[str, Any]]:
        """See ``IGraphDBProvider.get_people_by_source_key_prefixes``: a background job's page, so a plain statement over the org's persons."""
        self._require_org(org_id)
        if not prefixes:
            return []
        rows = await self._id_rows("""/* pipeshub:graph.people_by_source_key_prefixes */ SELECT n.id, n.doc->>'sourceKey' AS "sourceKey",
                n.doc->'createdAtTimestamp' AS "createdAtTimestamp" FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = 'person' AND n.id COLLATE "C" > $2 AND n.doc->>'sourceKey' IS NOT NULL
              AND EXISTS (SELECT 1 FROM unnest($3::text[]) AS pre(p) WHERE starts_with(n.doc->>'sourceKey', pre.p))
            ORDER BY n.id COLLATE "C" LIMIT $4""", [current_org_id(), after_id or "", list(prefixes), max(1, limit)], None)
        return [{"id": r["id"], "sourceKey": r["sourceKey"], "createdAtTimestamp": _created(r["createdAtTimestamp"])} for r in rows]

    async def merge_people(self, org_id: str, into_id: str, from_ids: list[str], *, source_key: str) -> list[str]:
        """See ``IGraphDBProvider.merge_people``: one transaction; the persons' rows are locked first, so two merges of one group serialise."""
        self._require_org(org_id)
        org = current_org_id()
        wanted = sorted({f for f in from_ids if f and f != into_id})

        async def go(tx: Tx) -> list[str]:
            locked = await tx.fetch("""/* pipeshub:graph.merge_people_lock */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'person'
                AND id = ANY($2::text[]) AND doc->>'orgId' = $1 ORDER BY id COLLATE "C" FOR UPDATE""", org, [into_id, *wanted])
            ids = {r["id"] for r in locked}
            if into_id not in ids:
                return []
            folded = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.merge_people_foldable */ SELECT p.id FROM unnest($2::text[]) AS p(id)
                WHERE NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll <> 'entityRelations'
                                  AND ((e.from_coll = 'person' AND e.from_id = p.id) OR (e.to_coll = 'person' AND e.to_id = p.id)))
                ORDER BY p.id COLLATE "C"
                """, org, [i for i in wanted if i in ids])]
            if folded:
                await tx.execute("""/* pipeshub:graph.merge_people_move_relations */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                    SELECT $1, 'entityRelations', e.from_coll, e.from_id, 'person', $3, e.ekey, e.doc FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'person' AND e.to_id = ANY($2::text[])
                      AND NOT (e.from_coll = 'person' AND (e.from_id = $3 OR e.from_id = ANY($2::text[])))
                    ORDER BY e.from_coll, e.from_id, e.ekey, e.to_id COLLATE "C"
                    ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING""", org, folded, into_id)
                # The few roles stored from the person (``EDGES_FROM_PERSON``) move too.
                await tx.execute("""/* pipeshub:graph.merge_people_move_relations_from */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                    SELECT $1, 'entityRelations', 'person', $3, e.to_coll, e.to_id, e.ekey, e.doc FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'person' AND e.from_id = ANY($2::text[])
                      AND NOT (e.to_coll = 'person' AND (e.to_id = $3 OR e.to_id = ANY($2::text[])))
                    ORDER BY e.to_coll, e.to_id, e.ekey, e.from_id COLLATE "C"
                    ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING""", org, folded, into_id)
                await tx.execute("""/* pipeshub:graph.merge_people_drop_edges */ DELETE FROM graph.edges WHERE org_id = $1
                    AND ((from_coll = 'person' AND from_id = ANY($2::text[])) OR (to_coll = 'person' AND to_id = ANY($2::text[])))""", org, folded)
                await tx.execute("/* pipeshub:graph.merge_people_drop_nodes */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND id = ANY($2::text[])",
                                 org, folded)
            await tx.execute("""/* pipeshub:graph.merge_people_key */ UPDATE graph.nodes SET doc = doc || jsonb_build_object('sourceKey', $3::text, 'updatedAtTimestamp', $4::bigint)
                WHERE org_id = $1 AND coll = 'person' AND id = $2""", org, into_id, source_key, get_epoch_timestamp_in_ms())
            return folded

        return await self._q(go, None, write=True)

    async def migrate_person_to_user(self, email: str, user_key: str, org_id: str, transaction: str | None = None) -> str | None:
        """Moves the person's grants and app memberships, and the entity relations that point at it, onto the user, in one transaction; a person with a CRM
        edge (``memberOf``, ``lead``, ``contact``, either direction) keeps it and stays (SPLIT), any other goes with its edges (MIGRATED). An edge the user already
        has (to the same node; for an entity relation, from the same node with the same type) stays and the person's copy goes. None when the org has no person
        with the email or no such user; every person with the email is moved, SPLIT if any stays. Serialised with the creators of the email, so a second run finds nothing to move. A failure raises."""
        self._require_org(org_id)
        org, low = current_org_id(), email.lower()

        async def move(tx: Tx, pid: str) -> str:
            is_crm = await tx.fetchval("""/* pipeshub:graph.migrate_person_crm */ SELECT EXISTS (SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($3::text[]) AND from_coll = 'person' AND from_id = $2)
                OR EXISTS (SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($3::text[]) AND to_coll = 'person' AND to_id = $2)""", org, pid, list(PERSON_CRM_EDGES))
            # one grant and one membership per node (a MERGE without properties): the person's first, and none where the user has one
            moved = await tx.fetchval("""/* pipeshub:graph.migrate_person_move_grants */ WITH s AS (SELECT DISTINCT ON (e.coll, e.to_coll, e.to_id) e.coll, e.to_coll, e.to_id, e.ekey, e.doc
                  FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($4::text[]) AND e.from_coll = 'person' AND e.from_id = $2 ORDER BY e.coll, e.to_coll, e.to_id, e.ekey),
                i AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                  SELECT $1, s.coll, 'users', $3, s.to_coll, s.to_id, s.ekey, s.doc FROM s
                  WHERE NOT EXISTS (SELECT 1 FROM graph.edges x WHERE x.org_id = $1 AND x.coll = s.coll AND x.from_coll = 'users' AND x.from_id = $3 AND x.to_coll = s.to_coll AND x.to_id = s.to_id)
                  ORDER BY s.coll, s.to_coll, s.to_id ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING RETURNING 1)
                SELECT count(*) FROM i""", org, pid, user_key, list(PERSON_TRANSFERABLE_EDGES))
            await tx.execute("""/* pipeshub:graph.migrate_person_drop_grants */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = ANY($3::text[]) AND from_coll = 'person' AND from_id = $2""",
                             org, pid, list(PERSON_TRANSFERABLE_EDGES))
            # the records naming the person follow it to the user whether or not it splits: authorship is the human's, not the CRM contact's
            named = await tx.fetchval("""/* pipeshub:graph.migrate_person_move_relations */ WITH i AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                  SELECT $1, 'entityRelations', e.from_coll, e.from_id, 'users', $3, e.ekey, e.doc FROM graph.edges e
                  WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'person' AND e.to_id = $2
                    AND NOT EXISTS (SELECT 1 FROM graph.edges x WHERE x.org_id = $1 AND x.coll = 'entityRelations' AND x.from_coll = e.from_coll AND x.from_id = e.from_id
                                      AND x.to_coll = 'users' AND x.to_id = $3 AND x.doc->'edgeType' IS NOT DISTINCT FROM e.doc->'edgeType')
                  ORDER BY e.from_coll, e.from_id, e.ekey ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING RETURNING 1)
                SELECT count(*) FROM i""", org, pid, user_key)
            await tx.execute("/* pipeshub:graph.migrate_person_drop_relations */ DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND to_coll = 'person' AND to_id = $2",
                             org, pid)
            if not is_crm:      # DETACH DELETE: whatever else the person held goes with it
                await tx.execute("""/* pipeshub:graph.migrate_person_drop_edges */ DELETE FROM graph.edges WHERE org_id = $1
                    AND ((from_coll = 'person' AND from_id = $2) OR (to_coll = 'person' AND to_id = $2))""", org, pid)
                await tx.execute("/* pipeshub:graph.migrate_person_drop_node */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND id = $2", org, pid)
            mode = PersonMigrationMode.SPLIT if is_crm else PersonMigrationMode.MIGRATED
            self.logger.info("Person -> user %s: %s (%s grant and membership, %s entity relation edges moved)", user_key, mode, moved, named)
            return mode

        async def go(tx: Tx) -> str | None:
            await tx.fetchval("/* pipeshub:graph.migrate_person_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"person:{org}:{low}")
            # every match, as Neo4j's MATCH: a Salesforce contact is written without this lock, so an external share can make a second person with the address
            persons = await tx.fetch("/* pipeshub:graph.migrate_person_find */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'email' = $2 ORDER BY id FOR UPDATE",
                                     org, low)
            # Neo4j matches the user too: no user, nothing moves. Its row is locked, so two persons moving onto it never both find a node free.
            if not persons or await tx.fetchval("/* pipeshub:graph.migrate_person_user */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2 FOR NO KEY UPDATE",
                                                org, user_key) is None:
                return None
            modes = [await move(tx, r["id"]) for r in persons]
            return PersonMigrationMode.SPLIT if PersonMigrationMode.SPLIT in modes else PersonMigrationMode.MIGRATED

        try:
            return await self._q(go, transaction, write=True)
        except Exception:
            raise

    # ---- a principal by email -------------------------------------------------------------------------------------------------------
    @_soft(None)
    async def get_entity_id_by_email(self, email: str, transaction: str | None = None, *, org_id: str) -> str | None:
        """The id of the user, else the group, else the person of the org with this email (case-insensitive). A failed read answers None."""
        if not self._named_org(org_id):
            return None
        found = await self._principals_by_email(_BY_EMAIL_COLLS, [email], transaction)
        if found is not None:      # the vetted read of graph_0006: the user, else the group, else the person; the lowest id (byte order, as COLLATE "C") of a kind
            return min(found, key=lambda r: (_BY_EMAIL_COLLS.index(r["coll"]), r["node_id"]))["node_id"] if found else None
        rows = await self._id_rows("""/* pipeshub:graph.get_entity_id_by_email */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = ANY($2::text[]) AND lower(doc->>'email') = lower($3)
            ORDER BY array_position($2::text[], coll), id COLLATE "C" LIMIT 1""", [current_org_id(), _BY_EMAIL_COLLS, email], transaction)
        return rows[0]["id"] if rows else None

    @_soft(dict)
    async def bulk_get_entity_ids_by_email(self, emails: list[str], transaction: str | None = None, *, org_id: str) -> dict[str, tuple[str, str, str]]:
        """``{stored email: (id, collection, permission type)}`` of the users, groups and persons of the org whose email is one of ``emails`` (case-insensitive),
        keyed by the address as stored, as on Neo4j; an address held by more than one is the user's, else the group's. A failed read answers ``{}``."""
        wanted = sorted({e for e in emails if e})
        if not self._named_org(org_id) or not wanted:
            return {}
        found = await self._principals_by_email(_BY_EMAIL_COLLS, wanted, transaction)      # the vetted read of graph_0006
        if found is not None and all(isinstance(_doc(r["doc"]).get("email"), str) for r in found):
            best: dict[str, tuple[int, str]] = {}      # per stored address the least (kind, id): ids in byte order, as COLLATE "C"
            for r in found:
                at, e = (_BY_EMAIL_COLLS.index(r["coll"]), r["node_id"]), _doc(r["doc"])["email"]
                if e not in best or at < best[e]:
                    best[e] = at
            return {e: (k, _BY_EMAIL_COLLS[i], dict(_BY_EMAIL)[_BY_EMAIL_COLLS[i]]) for e, (i, k) in best.items()}
        rows = await self._id_rows("""/* pipeshub:graph.bulk_get_entity_ids_by_email */ SELECT DISTINCT ON (doc->>'email') doc->>'email' AS email, id, coll FROM graph.nodes
            WHERE org_id = $1 AND coll = ANY($2::text[]) AND lower(doc->>'email') IN (SELECT lower(x) FROM unnest($3::text[]) x)
            ORDER BY doc->>'email', array_position($2::text[], coll), id COLLATE "C" """, [current_org_id(), _BY_EMAIL_COLLS, wanted], transaction)
        kinds = dict(_BY_EMAIL)
        return {r["email"]: (r["id"], r["coll"], kinds[r["coll"]]) for r in rows}

    async def get_people_by_emails(self, emails: list[str], org_id: str, transaction: str | None = None) -> dict[str, list[str]]:
        """``{email: [person id, ...]}``, every match in id order, of the org's people with these (lowercased) emails: the vetted read of graph_0006, a thousand addresses at a time, since row
        security keeps a plain statement from the email index; the statement only for addresses out of the function's bounds. Another org than the bound
        one reads nothing. A failed read raises."""
        if not self._named_org(org_id):
            return {}
        wanted = sorted({e for e in emails if e})
        found: dict[str, set[str]] = {}
        for start in range(0, len(wanted), 1000):
            chunk = wanted[start:start + 1000]
            rows = await self._principals_by_email(["person"], chunk, transaction)
            if rows is None:
                rows = await self._id_rows("""/* pipeshub:graph.get_people_by_emails */ SELECT id AS node_id, doc FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'person' AND doc->>'email' = ANY($2::text[])""", [current_org_id(), chunk], transaction)
            for r in rows:
                email = _doc(r["doc"]).get("email")
                if isinstance(email, str) and email in chunk:
                    found.setdefault(email, set()).add(r["node_id"])
        return {email: sorted(ids) for email, ids in found.items()}

    # ---- the entity relations of a record -------------------------------------------------------------------------------------------------
    async def batch_create_entity_relations(self, edges: list[dict], transaction: str | None = None) -> bool:
        """Writes each edge between two nodes of the org, one per pair and ``edgeType`` (an existing one takes the new properties); an edge whose end or
        type is missing, or whose end is not a node, is skipped. Every edge is checked against the schema before the first is written. True."""
        if not edges:
            return True
        rows = self._entity_relation_rows(edges)
        if not rows:
            return True
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.batch_create_entity_relations */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'entityRelations', x.fc, x.fi, x.tc, x.ti, x.k, jsonb_strip_nulls(x.doc)
            FROM jsonb_to_recordset($2::jsonb) AS x(fc text, fi text, tc text, ti text, k text, doc jsonb)
            WHERE EXISTS (SELECT 1 FROM graph.nodes f WHERE f.org_id = $1 AND f.coll = x.fc AND f.id = x.fi)
              AND EXISTS (SELECT 1 FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = x.tc AND t.id = x.ti)
            ORDER BY x.fc, x.fi, x.tc, x.ti, x.k
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc""", current_org_id(), _j(rows)),
                      transaction, write=True)
        return True

    def _entity_relation_rows(self, edges: list[dict]) -> list[dict]:
        """The edges as rows to store, one per pair and ``edgeType`` (the last of a duplicate wins, as SET after MERGE); each is checked against the schema first."""
        for e in edges:
            self._validator.validate_edge(_ER, e)
        rows: dict[tuple, dict] = {}
        for e in edges:
            ends = _relation_ends(e)
            if ends is None or not e.get("edgeType"):
                self.logger.warning("Skipping invalid entity relation edge (an end or the edgeType is missing): %s", e)
                continue
            props = {k: v for k, v in e.items() if k not in _ENDS}
            fc, fi, tc, ti = ends
            k = _ekey(_ER, props)
            rows[(fc, fi, tc, ti, k)] = {"fc": fc, "fi": fi, "tc": tc, "ti": ti, "k": k, "doc": props}
        return list(rows.values())

    # a failed statement aborts its transaction, so no caller retries one record's write alone (IGraphDBProvider)
    defers_writes = True

    async def replace_record_entity_relations(self, record_id: str, to_collections: list[str], origin: str, edges: list[dict],
                                              transaction: str | None = None, *, keep_edge_types: Collection[str] = ()) -> None:
        """Replaces the record's ``entityRelations`` edges of this ``origin`` (an edge without one is INFERRED) to nodes of ``to_collections`` with ``edges``;
        no edges clears them, except those of ``keep_edge_types``. One statement: the new edges are written and only the record's other edges of that origin go, so a failed write leaves the old
        links, in or out of a transaction, and an edge of another origin stays. Every row is scoped to the ambient org."""
        await self._replace_entity_relations({record_id: edges}, to_collections, origin, transaction, keep_edge_types)

    async def replace_records_entity_relations(self, edges_by_record: Mapping[str, list[dict]], to_collections: list[str], origin: str,
                                               transaction: str | None = None, *, keep_edge_types: Collection[str] = ()) -> None:
        """``replace_record_entity_relations`` for every record of ``edges_by_record`` in one statement."""
        await self._replace_entity_relations(edges_by_record, to_collections, origin, transaction, keep_edge_types)

    async def _replace_entity_relations(self, edges_by_record: Mapping[str, list[dict]], to_collections: list[str], origin: str,
                                        transaction: str | None, keep_edge_types: Collection[str]) -> None:
        if not edges_by_record or not all(edges_by_record) or not to_collections or not origin:
            raise ValueError("replacing a record's entity relations needs a record, collections and an origin")
        rows = {}       # one row per edge across the records: an ON CONFLICT statement may not touch a row twice
        for edges in edges_by_record.values():
            for r in self._entity_relation_rows(edges) if edges else []:
                rows[(r["fc"], r["fi"], r["tc"], r["ti"], r["k"])] = r
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.replace_record_entity_relations */ WITH ins AS (INSERT INTO graph.edges
                (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'entityRelations', x.fc, x.fi, x.tc, x.ti, x.k, jsonb_strip_nulls(x.doc)
            FROM jsonb_to_recordset($2::jsonb) AS x(fc text, fi text, tc text, ti text, k text, doc jsonb)
            WHERE EXISTS (SELECT 1 FROM graph.nodes f WHERE f.org_id = $1 AND f.coll = x.fc AND f.id = x.fi)
              AND EXISTS (SELECT 1 FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = x.tc AND t.id = x.ti)
            ORDER BY x.fc, x.fi, x.tc, x.ti, x.k
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc
            RETURNING from_coll, from_id, to_coll, to_id, ekey),
            gone AS (DELETE FROM graph.edges d WHERE d.org_id = $1 AND d.coll = 'entityRelations' AND d.from_coll = 'records' AND d.from_id = ANY($3::text[])
                AND d.to_coll = ANY($4::text[]) AND coalesce(d.doc->>'origin', $5) = $6 AND NOT (coalesce(d.doc->>'edgeType', '') = ANY($7::text[]))
                AND NOT EXISTS (SELECT 1 FROM ins i WHERE (i.from_coll, i.from_id, i.to_coll, i.to_id, i.ekey) = (d.from_coll, d.from_id, d.to_coll, d.to_id, d.ekey)))
            SELECT count(*) FROM ins""", current_org_id(), _j(list(rows.values())), list(edges_by_record), list(to_collections),
                                            EntityOrigin.INFERRED.value, origin, list(keep_edge_types)),
                      transaction, write=True)

    async def delete_record_entity_relations(self, record_id: str, to_collection: str, origin: str, transaction: str | None = None) -> int:
        """Deletes the record's ``entityRelations`` edges to nodes of ``to_collection`` of this ``origin`` (an edge without one is INFERRED); how many went."""
        if not record_id or not to_collection or not origin:
            raise ValueError("deleting a record's entity relations needs a record, a collection and an origin")
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_record_entity_relations */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations'
            AND from_coll = 'records' AND from_id = $2 AND to_coll = $3 AND coalesce(doc->>'origin', $4) = $5 RETURNING 1) SELECT count(*) FROM d""",
                                                         current_org_id(), record_id, to_collection, EntityOrigin.INFERRED.value, origin), transaction, write=True))

    async def get_record_people(self, record_id: str, org_id: str) -> list[dict[str, Any]]:
        """The users of ``org_id`` linked to the record of ``org_id`` by an ``entityRelations`` edge either way, each once, by id: ``{"id", "name", "email"}``."""
        if not record_id or not org_id or not self._mine(org_id):
            return []
        rows = await self._id_rows("""/* pipeshub:graph.get_record_people */ WITH rec AS (SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2 AND doc->>'orgId' = $3),
            linked AS (SELECT e.to_id AS id FROM graph.edges e JOIN rec ON e.from_id = rec.id WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_coll = 'users'
                       UNION SELECT e.from_id FROM graph.edges e JOIN rec ON e.to_id = rec.id WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.from_coll = 'users')
            SELECT u.id, u.doc FROM graph.nodes u JOIN linked l ON l.id = u.id WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'orgId' = $3 ORDER BY u.id COLLATE "C" """,
                                   [current_org_id(), record_id, org_id], None)
        return [{"id": r["id"], "name": (d := _doc(r["doc"])).get("fullName"), "email": d.get("email")} for r in rows]

    async def get_records_people_summary(self, record_ids: Sequence[str], org_id: str, *, author_edges: Sequence[str],
                                         modifier_edges: Sequence[str], name_from_email: bool = False) -> dict[str, dict[str, dict[str, Any] | None]]:
        """See :meth:`IGraphDBProvider.get_records_people_summary`: one statement, the pick in ``pick_people_summary``."""
        ids, edges = check_people_summary_args(record_ids, org_id, author_edges, modifier_edges)
        if not self._named_org(org_id) or not ids or not edges:
            return {}
        rows = await self._id_rows(_PEOPLE_SUMMARY_SQL, [current_org_id(), ids, edges], None)
        return pick_people_summary(({"recordId": r["record_id"], "edgeType": r["edge_type"], "id": r["id"], "collection": r["coll"],
                                     "fullName": r["full_name"], "firstName": r["first_name"], "lastName": r["last_name"],
                                     "email": r["email"], "sourceTimestamp": r["source_ts"]} for r in rows),
                                   author_edges, modifier_edges, name_from_email=name_from_email)
