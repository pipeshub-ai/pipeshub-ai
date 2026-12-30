"""``PushRows`` on Neo4j (``services/graph_db/push_rows.py`` says what each method does)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label
from app.services.graph_db.ingest_rows import ExplicitTransactionsRequired
from app.services.graph_db.neo4j.ingest_rows import _check, _index
from app.services.graph_db.neo4j.statements import fill, known_label
from app.services.graph_db.push_rows import HeldGrant, PersonNode, WaitingRow

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.connectors.sources.custom_source.model import Entity
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

WAITING = collection_to_label(CollectionNames.INGEST_WAITING.value)
USER = collection_to_label(CollectionNames.USERS.value)
PERSON = collection_to_label(CollectionNames.PEOPLE.value)
_ENTITY = {
    collection_to_label(CollectionNames.RECORDS.value): "item",
    collection_to_label(CollectionNames.RECORD_GROUPS.value): "container",
    collection_to_label(CollectionNames.GROUPS.value): "group",
}

# ``waitsFor`` is the address while the row is not ready, and ``readyFor`` the entry once it is: each index holds only
# the rows it is read for.
INDEXES = (
    _index(WAITING, "ingestwaiting_entry", "orgId", "connectorId", "entryId"),
    _index(WAITING, "ingestwaiting_waits", "orgId", "waitsFor", "entryId"),
    _index(WAITING, "ingestwaiting_ready", "orgId", "connectorId", "readyFor"),
    _index(WAITING, "ingestwaiting_held", "orgId", "connectorId", "waitsFor"),
    _index(PERSON, "person_push_address", "orgId", "pushAddress"),
)


def _row(org_id: str, p: Mapping) -> WaitingRow:
    return WaitingRow(org_id, p["connectorId"], p["entryId"], p["entity"], p["address"], p["ready"])


def _person(p: Mapping) -> PersonNode:
    return PersonNode(
        p["id"], p.get("userId") or "", p.get("email") or "", p.get("pushOpenFor") or "", p.get("pushCheck") or "",
        (p.get("pushOwnerAccount") or "", p.get("pushOwnerLife") or ""), tuple(p.get("pushAddresses") or ()),
        p["leftover"],
    )


_PERSON_FIELDS = """u {.id, .userId, .email, .pushOpenFor, .pushCheck, .pushOwnerAccount, .pushOwnerLife, .pushAddresses,
    leftover: coalesce(u.pushOwnerAccount, '') = '' AND EXISTS { (u)-[g:PERMISSION]->() WHERE g.pushAddress IS NOT NULL }} AS p"""


class Neo4jPushRows:
    def __init__(self, provider: Neo4jProvider) -> None:
        self.provider = provider

    async def _run(self, query: str, tx: str | None = None, **params: object) -> list[dict[str, Any]]:
        return await self.provider.client.execute_query(query, parameters=params, txn_id=tx)

    def _in_tx(self, tx: str, org_id: str, connector_id: str | None = None) -> None:
        _check(org_id, connector_id)
        if not tx or not self.provider.opens_explicit_transaction(True):
            raise ExplicitTransactionsRequired("the rows of a custom source need explicit transactions")

    async def save_waiting(self, tx: str, org_id: str, rows: Sequence[WaitingRow]) -> None:
        self._in_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        docs = sorted((
            {"id": r.id, "orgId": org_id, "connectorId": r.connector_id, "entryId": r.entry_id, "entity": r.entity,
             "address": r.address, "ready": r.ready, "waitsFor": None if r.ready else r.address,
             "readyFor": r.entry_id if r.ready else None}
            for r in {r.id: r for r in rows}.values()), key=lambda d: d["id"])
        await self._run(
            fill("""UNWIND $rows AS r MERGE (n:<<waiting>> {id: r.id}) ON CREATE SET n = r
            WITH n, r WHERE n.orgId = r.orgId AND n.connectorId = r.connectorId SET n = r""", waiting=known_label(WAITING)), tx, rows=docs)

    async def read_waiting(self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str]) -> list[WaitingRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.entryId IN $ids
            RETURN properties(n) AS p ORDER BY n.entryId, n.address""", waiting=known_label(WAITING)),
            tx, org=org_id, connector=connector_id, ids=list(entry_ids))
        return [_row(org_id, r["p"]) for r in found]

    async def delete_waiting(
        self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str], addresses: Sequence[str] | None = None,
    ) -> int:
        self._in_tx(tx, org_id, connector_id)
        gone = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.entryId IN $ids
              AND ($addresses IS NULL OR n.address IN $addresses)
            DELETE n RETURN count(*) AS n""", waiting=known_label(WAITING)),
            tx, org=org_id, connector=connector_id, ids=list(entry_ids),
            addresses=None if addresses is None else list(addresses))
        return gone[0]["n"]

    async def waiting_addresses(self, org_id: str, after: str, limit: int) -> list[str]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.waitsFor > $after
            RETURN DISTINCT n.waitsFor AS address ORDER BY address LIMIT $limit""", waiting=known_label(WAITING)), org=org_id, after=after, limit=limit)
        return [r["address"] for r in found]

    async def page_waiting(self, org_id: str, address: str, after: str, limit: int) -> list[WaitingRow]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.waitsFor = $address AND n.entryId > $after
            RETURN properties(n) AS p ORDER BY n.entryId LIMIT $limit""", waiting=known_label(WAITING)),
            org=org_id, address=address, after=after, limit=limit)
        return [_row(org_id, r["p"]) for r in found]

    async def page_held(self, org_id: str, connector_id: str, after: str, limit: int) -> list[str]:
        _check(org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.waitsFor > $after
            RETURN DISTINCT n.waitsFor AS address ORDER BY address LIMIT $limit""", waiting=known_label(WAITING)),
            org=org_id, connector=connector_id, after=after, limit=limit)
        return [r["address"] for r in found]

    async def holds(self, org_id: str, connector_id: str, address: str) -> bool:
        _check(org_id, connector_id)
        return bool(await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.waitsFor = $address
            RETURN n.id LIMIT 1""", waiting=known_label(WAITING)), org=org_id, connector=connector_id, address=address))

    async def count_ready(self, org_id: str, connector_id: str) -> int:
        _check(org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.readyFor IS NOT NULL
            RETURN count(DISTINCT n.readyFor) AS n""", waiting=known_label(WAITING)), org=org_id, connector=connector_id)
        return found[0]["n"]

    async def page_ready(self, org_id: str, connector_id: str, after: str, limit: int) -> list[tuple[str, Entity]]:
        _check(org_id, connector_id)
        found = await self._run(
            fill("""MATCH (n:<<waiting>>) WHERE n.orgId = $org AND n.connectorId = $connector AND n.readyFor > $after
            RETURN DISTINCT n.readyFor AS id, n.entity AS entity ORDER BY id LIMIT $limit""", waiting=known_label(WAITING)),
            org=org_id, connector=connector_id, after=after, limit=limit)
        return [(r["id"], r["entity"]) for r in found]

    async def persons(self, org_id: str, account_ids: Sequence[str], tx: str | None = None) -> list[PersonNode]:
        _check(org_id)
        found = await self._run(
            fill("MATCH (u:<<user>>) WHERE u.userId IN $ids AND u.orgId = $org RETURN <<person_fields>> ORDER BY u.id", user=known_label(USER), person_fields=_PERSON_FIELDS),
            tx, org=org_id, ids=[a for a in account_ids if a])
        return [_person(r["p"]) for r in found]

    async def page_unsettled(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (u:<<user>>) WHERE u.orgId = $org AND u.id > $after AND coalesce(u.userId, '') <> ''
              AND (coalesce(u.pushOpenFor, '') <> u.userId OR coalesce(u.pushCheck, '') <> ''
                OR any(a IN coalesce(u.pushAddresses, []) WHERE a <> toLower(coalesce(u.email, ''))))
            RETURN <<person_fields>> ORDER BY u.id LIMIT $limit""", user=known_label(USER), person_fields=_PERSON_FIELDS), org=org_id, after=after, limit=limit)
        return [_person(r["p"]) for r in found]

    async def page_open(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (u:<<user>>) WHERE u.orgId = $org AND u.id > $after AND coalesce(u.userId, '') <> '' AND u.pushOpenFor = u.userId
            RETURN <<person_fields>> ORDER BY u.id LIMIT $limit""", user=known_label(USER), person_fields=_PERSON_FIELDS), org=org_id, after=after, limit=limit)
        return [_person(r["p"]) for r in found]

    async def holders_of(self, org_id: str, addresses: Sequence[str]) -> list[PersonNode]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (u:<<user>>) WHERE u.orgId = $org AND any(a IN coalesce(u.pushAddresses, []) WHERE a IN $addresses)
            RETURN <<person_fields>> ORDER BY u.id""", user=known_label(USER), person_fields=_PERSON_FIELDS), org=org_id, addresses=list(addresses))
        return [_person(r["p"]) for r in found]

    async def page_pens(self, org_id: str, after: str, limit: int) -> list[tuple[str, str]]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (p:<<person>>) WHERE p.orgId = $org AND p.pushAddress IS NOT NULL AND p.email IS NULL AND p.id > $after
            RETURN p.id AS id, p.pushAddress AS address ORDER BY id LIMIT $limit""", person=known_label(PERSON)), org=org_id, after=after, limit=limit)
        return [(r["id"], r["address"]) for r in found]

    async def page_grants(
        self, org_id: str, collection: str, node_id: str, after: str, limit: int, *, address: str | None = None,
        entry_ids: Sequence[str] | None = None, tx: str | None = None,
    ) -> list[HeldGrant]:
        _check(org_id)
        found = await self._run(
            fill("""MATCH (h:<<holder>> {id: $id})-[r:PERMISSION]->(t)
            WHERE h.orgId = $org AND t.orgId = $org AND r.pushAddress IS NOT NULL AND t.id > $after
              AND ($address IS NULL OR r.pushAddress = $address) AND ($entries IS NULL OR t.id IN $entries)
            RETURN labels(t) AS labels, t.id AS id, t.connectorId AS connector, r.pushAddress AS address
            ORDER BY id LIMIT $limit""", holder=known_label(collection_to_label(collection))),
            tx, id=node_id, org=org_id, after=after, address=address,
            entries=None if entry_ids is None else list(entry_ids), limit=limit)
        return [
            HeldGrant(r["connector"], next(_ENTITY[label] for label in r["labels"] if label in _ENTITY), r["id"], r["address"])
            for r in found
        ]
