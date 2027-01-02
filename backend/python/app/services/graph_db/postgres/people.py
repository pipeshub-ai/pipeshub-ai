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
from app.core.db.errors import SerializationConflict
from app.core.org_context import current_org_id
from app.models.entities import Person
from app.services.graph_db.common.people_gone import look_up_again
from app.services.graph_db.common.people_merge import (
    MERGED_KEY_PREFIX,
    merged_key,
    merged_prefix,
    plan_mark,
)
from app.services.graph_db.common.record_people_summary import (
    check_people_summary_args,
    pick_people_summary,
)
from app.services.graph_db.common.utils import role_carrier_probes
from app.services.graph_db.postgres.base import _arango, _doc, _ekey, _j
from app.services.graph_db.postgres.identity import IdentityMixin, _soft
from app.services.graph_db.postgres.record_query import _note_role_carriers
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
# Each record's own edges are read by the primary key. Joined plainly, the plan walks every author edge of the org, and with
# from_coll = 'records' written out it picks edges_er_by_person_out, which does not start with from_id.
_PEOPLE_SUMMARY_SQL = """/* pipeshub:graph.get_records_people_summary */ SELECT r.id AS record_id, e.doc->>'edgeType' AS edge_type, p.id, p.coll,
        p.doc->>'fullName' AS full_name, p.doc->>'firstName' AS first_name, p.doc->>'lastName' AS last_name, p.doc->>'email' AS email,
        CASE WHEN jsonb_typeof(e.doc->'sourceTimestamp') = 'number' THEN (e.doc->>'sourceTimestamp')::float8 END AS source_ts
    FROM graph.nodes r
    CROSS JOIN LATERAL (SELECT x.to_coll, x.to_id, x.doc FROM graph.edges x WHERE x.org_id = $1 AND x.coll = 'entityRelations' AND x.from_coll = r.coll
        AND x.from_id = r.id AND x.to_coll IN ('users', 'person') AND x.doc->>'edgeType' = ANY($3::text[]) OFFSET 0) e
    JOIN graph.nodes p ON p.org_id = $1 AND p.coll = e.to_coll AND p.id = e.to_id
    WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'orgId' = $1 AND p.doc->>'orgId' = $1"""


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



# A key longer than the vetted read of graph_0006 takes.
_PERSON_ID_BY_LONG_KEY = "/* pipeshub:graph.upsert_person_source_find */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'person' AND doc->>'sourceKey' = $2 ORDER BY id LIMIT 1"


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
                rows = await self._id_rows(_PERSON_ID_BY_LONG_KEY, [org, person.source_key], tid)
            if rows:
                return rows[0]["id"]
            return node["_key"] if await self.create_node_if_absent(node["_key"], "person", node, tid) else None

    @staticmethod
    def _person_row(r: Mapping[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "sourceKey": r["sourceKey"], "email": r["email"], "createdAtTimestamp": _created(r["createdAtTimestamp"]),
                "updatedAtTimestamp": _created(r["updatedAtTimestamp"])}

    async def get_people_by_source_key_range(self, org_id: str, prefix: str, *, after_key: str = "", limit: int = 500) -> list[dict[str, Any]]:
        """See ``IGraphDBProvider.get_people_by_source_key_range``. Not a range seek here: the ``nodes_person_source_key`` index follows the
        database's collation, under which a key prefix is not one range, so this reads the org's persons through the index's org column and
        filters by prefix (a background job's page; a seek needs a "C"-collated index, a migration of its own). Nothing in the store keeps a key to
        one person, so a page ends with every holder of its last key: the next one starts after that key."""
        self._require_org(org_id)
        if not prefix:
            raise ValueError("a source key range needs a prefix")
        rows = await self._id_rows("""/* pipeshub:graph.people_by_source_key_range */ SELECT n.id, n.doc->>'sourceKey' AS "sourceKey", n.doc->>'email' AS email,
                n.doc->'createdAtTimestamp' AS "createdAtTimestamp", n.doc->'updatedAtTimestamp' AS "updatedAtTimestamp"
            FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = 'person' AND starts_with(n.doc->>'sourceKey', $2) AND (n.doc->>'sourceKey') COLLATE "C" > $3
            ORDER BY (n.doc->>'sourceKey') COLLATE "C" FETCH FIRST ($4::bigint) ROWS WITH TIES""", [current_org_id(), prefix, max(after_key or "", prefix), max(1, limit)], None)
        return [self._person_row(r) for r in rows]

    async def get_people_by_source_keys(self, org_id: str, source_keys: list[str]) -> list[dict[str, Any]]:
        """See ``IGraphDBProvider.get_people_by_source_keys``: each key through the vetted read of graph_0006, which seeks
        ``nodes_person_source_key``; a condition on the key in a statement of its own reads every person of the org under row security. A key names
        one person (``upsert_person_by_source_key`` creates under the key's lock); of two written past that lock the lowest id is answered, and the
        merge job adds the one its page met."""
        self._require_org(org_id)
        keys = sorted({k for k in source_keys if k})
        if not keys:
            return []
        found = await self._id_rows("/* pipeshub:graph.people_by_source_keys */ SELECT p.node_id AS id FROM unnest($1::text[]) k CROSS JOIN LATERAL graph.person_by_source_key(k) p",
                                    [[k for k in keys if len(k) <= 400]], None)
        for key in (k for k in keys if len(k) > 400):
            found += await self._id_rows(_PERSON_ID_BY_LONG_KEY, [current_org_id(), key], None)
        rows = await self._id_rows("""/* pipeshub:graph.people_by_ids */ SELECT n.id, n.doc->>'sourceKey' AS "sourceKey", n.doc->>'email' AS email,
                n.doc->'createdAtTimestamp' AS "createdAtTimestamp", n.doc->'updatedAtTimestamp' AS "updatedAtTimestamp"
            FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'person' AND n.id = ANY($2::text[]) ORDER BY n.id COLLATE "C" """,
                                   [current_org_id(), [r["id"] for r in found]], None)
        return [self._person_row(r) for r in rows]

    async def get_connector_accounts(self, org_id: str, connector_id: str, *, node_ids: list[str] | None = None,
                                     source_ids: list[str] | None = None, source_keys: list[str] | None = None) -> list[dict[str, str]]:
        """See ``IGraphDBProvider.get_connector_accounts``. A user's or a person's links by the node are a seek of the edges' primary key; by the
        account, the app's links by ``edges_by_target``, as ``get_user_by_source_id`` reads one (row security keeps the link's field out of any index). An
        outsider by id is a seek of the nodes' primary key; by key, the vetted read ``get_people_by_source_keys`` uses."""
        ids = sorted({str(i) for i in node_ids or () if i})
        accounts = sorted({str(i) for i in source_ids or () if i})
        keys = sorted({str(k) for k in source_keys or () if k})
        if not self._named_org(org_id) or not connector_id or not (ids or accounts or keys):
            return []
        org = current_org_id()
        holders = [CollectionNames.USERS.value, CollectionNames.PEOPLE.value]
        out: list[dict[str, str]] = []
        if ids:
            rows = await self._id_rows("""/* pipeshub:graph.connector_accounts_of_nodes */ SELECT e.from_coll AS coll, e.from_id AS id, e.doc->>'sourceUserId' AS sid
                FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_id = ANY($2::text[]) AND e.from_coll = ANY($4::text[])
                  AND e.to_id = $3 AND e.to_coll = 'apps' AND e.ekey = '' AND e.doc->>'sourceUserId' IS NOT NULL""", [org, ids, connector_id, holders], None)
            out += [{"collection": r["coll"], "id": r["id"], "sourceUserId": r["sid"]} for r in rows]
            rows = await self._id_rows("""/* pipeshub:graph.connector_accounts_of_people */ SELECT n.id, n.doc->>'sourceKey' AS key
                FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'person' AND n.id = ANY($2::text[]) AND n.doc->>'sourceKey' IS NOT NULL""", [org, ids], None)
            out += [{"collection": CollectionNames.PEOPLE.value, "id": r["id"], "sourceKey": r["key"]} for r in rows]
        if accounts:
            rows = await self._id_rows("""/* pipeshub:graph.connector_accounts_by_source_id */ SELECT e.from_coll AS coll, e.from_id AS id, e.doc->>'sourceUserId' AS sid
                FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.to_id = $2 AND e.to_coll = 'apps' AND e.from_coll = ANY($4::text[])
                  AND e.ekey = '' AND e.doc->>'sourceUserId' = ANY($3::text[])""", [org, connector_id, accounts, holders], None)
            out += [{"collection": r["coll"], "id": r["id"], "sourceUserId": r["sid"]} for r in rows]
        if keys:
            out += [{"collection": CollectionNames.PEOPLE.value, "id": str(p["id"]), "sourceKey": str(p["sourceKey"])}
                    for p in await self.get_people_by_source_keys(org_id, keys) if p.get("sourceKey")]
        unique = {(r["collection"], r["id"], r.get("sourceUserId", ""), r.get("sourceKey", "")): r for r in out}
        return [unique[k] for k in sorted(unique)]

    async def mark_people_merged(self, org_id: str, into_id: str, from_ids: list[str], *, source_key: str, holder_id: str | None) -> dict[str, Any] | None:
        """See ``IGraphDBProvider.mark_people_merged``: one transaction. It takes the key's lock that ``upsert_person_by_source_key`` takes (there is no
        unique constraint on the key here), then locks the persons' rows, so it serialises with a creator of the key and with another merge."""
        self._require_org(org_id)
        org = current_org_id()
        ids = sorted({into_id, *(f for f in from_ids if f)})

        async def go(tx: Tx) -> dict[str, Any] | None:
            await tx.fetch("/* pipeshub:graph.upsert_person_source_lock */ SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"person_source:{org}:{source_key}")
            rows = await tx.fetch("""/* pipeshub:graph.mark_people_merged_lock */ SELECT n.id, n.doc->>'email' AS email, n.doc->>'sourceKey' AS "sourceKey",
                    EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll <> 'entityRelations'
                            AND ((e.from_coll = 'person' AND e.from_id = n.id) OR (e.to_coll = 'person' AND e.to_id = n.id))) AS other_edges
                FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'person' AND (n.id = ANY($2::text[]) OR n.doc->>'sourceKey' = $3)
                ORDER BY n.id COLLATE "C" FOR UPDATE OF n""", org, ids, source_key)
            plan = plan_mark(into_id, from_ids, source_key=source_key, holder_id=holder_id, persons={r["id"]: dict(r) for r in rows})
            if plan is None or not plan.writes:
                return None if plan is None else plan.result()
            now = get_epoch_timestamp_in_ms()
            if plan.marked:
                await tx.execute("""/* pipeshub:graph.mark_people_merged */ UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('sourceKey', $3::text || $4::text || ':' || n.id,
                        'updatedAtTimestamp', $5::bigint)
                    WHERE n.org_id = $1 AND n.coll = 'person' AND n.id = ANY($2::text[])""", org, plan.marked, MERGED_KEY_PREFIX, into_id, now)
                # Folded earlier into one now folded: their survivor is ours.
                await tx.execute("""/* pipeshub:graph.mark_people_merged_repoint */ UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('sourceKey', $3::text || $4::text || ':' || n.id)
                    WHERE n.org_id = $1 AND n.coll = 'person' AND EXISTS (SELECT 1 FROM unnest($2::text[]) AS pre(p) WHERE starts_with(n.doc->>'sourceKey', pre.p))""",
                                 org, [merged_prefix(f) for f in plan.marked], MERGED_KEY_PREFIX, into_id)
            if plan.rekey:
                await tx.execute("""/* pipeshub:graph.mark_people_merged_key */ UPDATE graph.nodes SET doc = doc || jsonb_build_object('sourceKey', $3::text, 'updatedAtTimestamp', $4::bigint)
                    WHERE org_id = $1 AND coll = 'person' AND id = $2""", org, into_id, source_key, now)
            return plan.result()

        return await self._q(go, None, write=True)

    async def move_merged_person_relations(self, org_id: str, from_id: str, into_id: str, *, limit: int) -> int | None:
        """See ``IGraphDBProvider.move_merged_person_relations``: one transaction. Both persons' rows are locked, then the records of the batch,
        which every writer of a record's links locks. A record another writer holds is skipped, so this never waits for a record while it holds one and
        cannot deadlock with a save; its edges stay on ``from_id``, which keeps that person, and the next run moves them. An edge whose record is gone
        has no other writer and moves too."""
        self._require_org(org_id)
        org = current_org_id()

        async def go(tx: Tx) -> int | None:
            rows = await tx.fetch("""/* pipeshub:graph.move_merged_person_lock */ SELECT id, doc->>'sourceKey' AS "sourceKey" FROM graph.nodes
                WHERE org_id = $1 AND coll = 'person' AND id = ANY($2::text[]) ORDER BY id COLLATE "C" FOR UPDATE""", org, [from_id, into_id])
            keys = {r["id"]: r["sourceKey"] or "" for r in rows}
            if keys.get(from_id) != merged_key(into_id, from_id) or into_id not in keys or keys[into_id].startswith(MERGED_KEY_PREFIX):
                return None
            free = await tx.fetch("""/* pipeshub:graph.move_merged_person_records */ WITH named AS MATERIALIZED (SELECT DISTINCT e.from_id AS id FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_coll = 'person' AND e.to_id = $2)
                SELECT n.id FROM named JOIN graph.nodes n ON n.org_id = $1 AND n.coll = 'records' AND n.id = named.id
                ORDER BY n.id LIMIT $3 FOR NO KEY UPDATE OF n SKIP LOCKED""", org, from_id, max(1, limit))
            moved = await tx.fetchval("""/* pipeshub:graph.move_merged_person_relations */ WITH b AS (
                    SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, e.ekey, e.doc FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND ((e.from_coll = 'person' AND e.from_id = $2) OR (e.to_coll = 'person' AND e.to_id = $2))
                      AND (e.from_coll <> 'records' OR e.from_id = ANY($5::text[])
                           OR NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = e.from_id))
                    ORDER BY e.from_coll, e.from_id, e.to_coll, e.to_id, e.ekey LIMIT $4 FOR UPDATE),
                m AS (SELECT b.*, CASE WHEN b.from_coll = 'person' AND b.from_id = $2 THEN $3 ELSE b.from_id END AS nf,
                             CASE WHEN b.to_coll = 'person' AND b.to_id = $2 THEN $3 ELSE b.to_id END AS nt FROM b),
                ins AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                    SELECT $1, 'entityRelations', m.from_coll, m.nf, m.to_coll, m.nt, m.ekey, m.doc FROM m
                    WHERE NOT (m.from_coll = m.to_coll AND m.nf = m.nt)
                    ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING),
                del AS (DELETE FROM graph.edges e USING b WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = b.from_coll
                    AND e.from_id = b.from_id AND e.to_coll = b.to_coll AND e.to_id = b.to_id AND e.ekey = b.ekey RETURNING 1)
                SELECT count(*) FROM del""", org, from_id, into_id, max(1, limit), [r["id"] for r in free])
            return int(moved or 0)

        return await self._q(go, None, write=True)

    async def delete_merged_person(self, org_id: str, person_id: str) -> bool:
        """See ``IGraphDBProvider.delete_merged_person``: one statement."""
        self._require_org(org_id)
        org = current_org_id()
        rows = await self._id_rows("""/* pipeshub:graph.delete_merged_person */ DELETE FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = 'person' AND n.id = $2 AND starts_with(n.doc->>'sourceKey', $3)
              AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1
                              AND ((e.from_coll = 'person' AND e.from_id = $2) OR (e.to_coll = 'person' AND e.to_id = $2)))
            RETURNING n.id""", [org, person_id, MERGED_KEY_PREFIX], None, write=True)
        return bool(rows)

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
        type is missing, or whose end is not a node, is skipped. Every edge is checked against the schema before the first is written; the record types and
        roles they bring are noted on their connectors first (``get_role_carriers``). True."""
        if not edges:
            return True
        rows = self._entity_relation_rows(edges)
        if not rows:
            return True

        async def go(tx: Tx) -> None:
            await _note_role_carriers(tx, current_org_id(), role_carrier_probes(edges))
            await tx.execute("""/* pipeshub:graph.batch_create_entity_relations */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'entityRelations', x.fc, x.fi, x.tc, x.ti, x.k, jsonb_strip_nulls(x.doc)
            FROM jsonb_to_recordset($2::jsonb) AS x(fc text, fi text, tc text, ti text, k text, doc jsonb)
            WHERE EXISTS (SELECT 1 FROM graph.nodes f WHERE f.org_id = $1 AND f.coll = x.fc AND f.id = x.fi)
              AND EXISTS (SELECT 1 FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = x.tc AND t.id = x.ti)
            ORDER BY x.fc, x.fi, x.tc, x.ti, x.k
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc""", current_org_id(), _j(rows))
        await self._q(go, transaction, write=True)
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

    async def _lock_named_records(self, tx: Tx, record_ids: list[str]) -> None:
        """Locks the records' rows, for a writer of their ``entityRelations`` edges. A statement of its own: the next one then reads what the writer it
        waited for has written, where a delete that waited for an edge would miss the copy the other writer made of it. ``NO KEY``: a grant that
        only needs the record to exist does not wait. In id order, as the other writers of records lock them; a record not stored yet locks nothing."""
        await tx.fetch("""/* pipeshub:graph.entity_relation_records_lock */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])
            ORDER BY id FOR NO KEY UPDATE""", current_org_id(), record_ids)

    async def replace_record_entity_relations(self, record_id: str, to_collections: list[str], origin: str, edges: list[dict],
                                              transaction: str | None = None, *, keep_edge_types: Collection[str] = ()) -> frozenset[str]:
        """Replaces the record's ``entityRelations`` edges of this ``origin`` (an edge without one is INFERRED) to nodes of ``to_collections`` with ``edges``;
        no edges clears them, except those of ``keep_edge_types``. The record is locked, then one statement: the new edges are written and only the record's other edges of that origin go, so a failed write leaves the old
        links, in or out of a transaction, and an edge of another origin stays. Every row is scoped to the ambient org."""
        return (await self._replace_entity_relations({record_id: edges}, to_collections, origin, transaction, keep_edge_types)).get(record_id, frozenset())

    async def replace_records_entity_relations(self, edges_by_record: Mapping[str, list[dict]], to_collections: list[str], origin: str,
                                               transaction: str | None = None, *, keep_edge_types: Collection[str] = ()) -> dict[str, frozenset[str]]:
        """``replace_record_entity_relations`` for every record of ``edges_by_record`` in one statement, after a lock on them."""
        return await self._replace_entity_relations(edges_by_record, to_collections, origin, transaction, keep_edge_types)

    async def _replace_entity_relations(self, edges_by_record: Mapping[str, list[dict]], to_collections: list[str], origin: str,
                                        transaction: str | None, keep_edge_types: Collection[str]) -> dict[str, frozenset[str]]:
        if not edges_by_record or not all(edges_by_record) or not to_collections or not origin:
            raise ValueError("replacing a record's entity relations needs a record, collections and an origin")
        rows = {}       # one row per edge across the records: an ON CONFLICT statement may not touch a row twice
        for edges in edges_by_record.values():
            for r in self._entity_relation_rows(edges) if edges else []:
                rows[(r["fc"], r["fi"], r["tc"], r["ti"], r["k"])] = r

        async def go(tx: Tx) -> dict[str, frozenset[str]]:
            await self._lock_named_records(tx, list(edges_by_record))
            missing: dict[str, set[str]] = {}
            if people := {r["ti"] for r in rows.values() if r["tc"] == CollectionNames.PEOPLE.value}:
                # Held until the commit, so the delete of a connector waits and then sees the links (``_remove_lone_people``); two writers do not wait for each other.
                held = await tx.fetch("""/* pipeshub:graph.hold_linked_people */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])
                    ORDER BY id FOR KEY SHARE""", current_org_id(), CollectionNames.PEOPLE.value, sorted(people))
                if gone := people - {r["id"] for r in held}:      # removed since the caller found them: it runs again on a conflict, from the look-up on
                    if look_up_again({(r["fi"], r["ti"]) for r in rows.values() if r["ti"] in gone}):
                        raise SerializationConflict("a person to link was removed meanwhile")
                    self.logger.warning("%d people to link are missing; their records are saved without them", len(gone))
                    for r in rows.values():
                        if r["tc"] == CollectionNames.PEOPLE.value and r["ti"] in gone:
                            missing.setdefault(r["fi"], set()).add(f"{CollectionNames.PEOPLE.value}/{r['ti']}")
            await _note_role_carriers(tx, current_org_id(), role_carrier_probes(e for edges in edges_by_record.values() for e in edges))
            await tx.execute("""/* pipeshub:graph.replace_record_entity_relations */ WITH ins AS (INSERT INTO graph.edges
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
                             EntityOrigin.INFERRED.value, origin, list(keep_edge_types))
            return {rid: frozenset(ids) for rid, ids in missing.items()}

        return await self._q(go, transaction, write=True) or {}

    async def delete_record_entity_relations(self, record_id: str, to_collection: str, origin: str, transaction: str | None = None) -> int:
        """Deletes the record's ``entityRelations`` edges to nodes of ``to_collection`` of this ``origin`` (an edge without one is INFERRED); how many went."""
        if not record_id or not to_collection or not origin:
            raise ValueError("deleting a record's entity relations needs a record, a collection and an origin")

        async def go(tx: Tx) -> int:
            await self._lock_named_records(tx, [record_id])
            return int(await tx.fetchval("""/* pipeshub:graph.delete_record_entity_relations */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations'
            AND from_coll = 'records' AND from_id = $2 AND to_coll = $3 AND coalesce(doc->>'origin', $4) = $5 RETURNING 1) SELECT count(*) FROM d""",
                                         current_org_id(), record_id, to_collection, EntityOrigin.INFERRED.value, origin))

        return int(await self._q(go, transaction, write=True))

    async def get_record_people(self, record_id: str, org_id: str) -> list[dict[str, Any]]:
        """The users and outside people (``person`` nodes) of ``org_id`` linked to the record of ``org_id`` by an ``entityRelations`` edge either way, each once, by id: ``{"id", "name", "email"}``."""
        if not record_id or not org_id or not self._mine(org_id):
            return []
        # The record's collection is k.coll, never the constant 'records': no partial index on records or on their edges
        # then qualifies, and none is walked over the whole org for one record. The edges from it are asked for in the
        # primary key's order, so the index led by to_id is not taken for them.
        rows = await self._id_rows("""/* pipeshub:graph.get_record_people */ WITH rec AS MATERIALIZED (SELECT r.id, r.coll FROM (SELECT 'records'::text AS coll OFFSET 0) k
                CROSS JOIN LATERAL (SELECT n.id, n.coll FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = k.coll AND n.id = $2
                    AND n.doc->>'orgId' = $3 OFFSET 0) r),
            linked AS (SELECT e.to_coll AS coll, e.to_id AS id FROM rec CROSS JOIN LATERAL (SELECT e.to_coll, e.to_id FROM graph.edges e
                           WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = rec.coll AND e.from_id = rec.id AND e.to_coll IN ('users', 'person') ORDER BY e.to_id, e.to_coll, e.ekey OFFSET 0) e
                       UNION SELECT e.from_coll, e.from_id FROM rec CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e
                           WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = rec.coll AND e.to_id = rec.id AND e.from_coll IN ('users', 'person') OFFSET 0) e)
            SELECT u.id, u.doc FROM linked l CROSS JOIN LATERAL (SELECT u.id, u.coll, u.doc FROM graph.nodes u
                WHERE u.org_id = $1 AND u.coll = l.coll AND u.id = l.id AND u.doc->>'orgId' = $3 OFFSET 0) u ORDER BY u.id COLLATE "C", u.coll""",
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
