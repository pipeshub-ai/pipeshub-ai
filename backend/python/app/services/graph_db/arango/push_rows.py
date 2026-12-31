"""``PushRows`` on ArangoDB (``services/graph_db/push_rows.py`` says what each method does)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_client import ARANGO_CONFLICT
from app.services.graph_db.ingest_rows import ExplicitTransactionsRequired
from app.services.graph_db.push_rows import HeldGrant, PersonNode, WaitingRow
from app.utils.db_query_log import expecting

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.connectors.sources.custom_source.model import Entity
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

WAITING = CollectionNames.INGEST_WAITING.value
USERS = CollectionNames.USERS.value
PEOPLE = CollectionNames.PEOPLE.value
_ENTITY = {
    CollectionNames.RECORDS.value: "item",
    CollectionNames.RECORD_GROUPS.value: "container",
    CollectionNames.GROUPS.value: "group",
}

# collection, fields, sparse, name. ``waitsFor`` is the address while the row is not ready, and ``readyFor`` the entry
# once it is: each sparse index holds only the rows it is read for.
INDEXES: tuple[tuple[str, tuple[str, ...], bool, str], ...] = (
    (WAITING, ("orgId", "connectorId", "entryId"), False, "ingest_waiting_entry"),
    (WAITING, ("orgId", "waitsFor", "entryId"), True, "ingest_waiting_waits"),
    (WAITING, ("orgId", "connectorId", "readyFor"), True, "ingest_waiting_ready"),
    (WAITING, ("orgId", "connectorId", "waitsFor"), True, "ingest_waiting_held"),
    (PEOPLE, ("orgId", "pushAddress"), True, "person_push_address"),
)

_PERSON = """MERGE(KEEP(u, "_key", "userId", "email", "pushOpenFor", "pushCheck", "pushOwnerAccount", "pushOwnerLife", "pushAddresses"), {
    leftover: (u.pushOwnerAccount == null OR u.pushOwnerAccount == "") AND LENGTH(
        FOR g IN <<permission>> FILTER g._from == u._id AND g.pushAddress != null LIMIT 1 RETURN 1) > 0})""".replace("<<permission>>", CollectionNames.PERMISSION.value)


def _row(org_id: str, d: Mapping) -> WaitingRow:
    return WaitingRow(org_id, d["connectorId"], d["entryId"], d["entity"], d["address"], d["ready"])


def _person(d: Mapping) -> PersonNode:
    return PersonNode(
        d["_key"], d.get("userId") or "", d.get("email") or "", d.get("pushOpenFor") or "", d.get("pushCheck") or "",
        (d.get("pushOwnerAccount") or "", d.get("pushOwnerLife") or ""), tuple(d.get("pushAddresses") or ()),
        d["leftover"],
    )


def _doc(r: WaitingRow) -> dict[str, Any]:
    return {
        "_key": r.id, "orgId": r.org_id, "connectorId": r.connector_id, "entryId": r.entry_id, "entity": r.entity,
        "address": r.address, "ready": r.ready, **({"readyFor": r.entry_id} if r.ready else {"waitsFor": r.address}),
    }


class ArangoPushRows:
    def __init__(self, provider: ArangoHTTPProvider) -> None:
        self.provider = provider

    def _check(self, org_id: str, connector_id: str | None = None) -> None:
        if not org_id or connector_id == "":
            raise ValueError("org_id and connector_id must not be empty")

    def _in_tx(self, tx: str, org_id: str, connector_id: str | None = None) -> None:
        self._check(org_id, connector_id)
        if not tx or not self.provider.opens_explicit_transaction(True):
            raise ExplicitTransactionsRequired("the rows of a custom source need explicit transactions")

    async def _aql(self, query: str, tx: str | None = None, **bind: object) -> list[Any]:
        with expecting(ARANGO_CONFLICT):      # losing to another writer is an answer here: the caller runs again
            return await self.provider.http_client.execute_aql(query, bind, txn_id=tx)

    async def save_waiting(self, tx: str, org_id: str, rows: Sequence[WaitingRow]) -> None:
        self._in_tx(tx, org_id)
        if any(r.org_id != org_id for r in rows):
            raise ValueError("a row of another org")
        docs = [_doc(r) for r in {r.id: r for r in rows}.values()]
        await self._aql(
            f"""FOR r IN @rows UPSERT {{ _key: r._key }} INSERT r
            REPLACE (OLD.orgId == @org AND OLD.connectorId == r.connectorId ? r : UNSET(OLD, "_id", "_key", "_rev")) IN {WAITING}""",
            tx, rows=docs, org=org_id)

    async def read_waiting(self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str]) -> list[WaitingRow]:
        self._in_tx(tx, org_id, connector_id)
        found = await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.entryId IN @ids
            SORT d.entryId, d.address RETURN d""", tx, org=org_id, connector=connector_id, ids=list(entry_ids))
        return [_row(org_id, d) for d in found]

    async def delete_waiting(
        self, tx: str, org_id: str, connector_id: str, entry_ids: Sequence[str], addresses: Sequence[str] | None = None,
    ) -> int:
        self._in_tx(tx, org_id, connector_id)
        return len(await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.entryId IN @ids
              AND (@addresses == null OR d.address IN @addresses)
            REMOVE d IN {WAITING} RETURN 1""",
            tx, org=org_id, connector=connector_id, ids=list(entry_ids),
            addresses=None if addresses is None else list(addresses)))

    async def waiting_addresses(self, org_id: str, after: str, limit: int) -> list[str]:
        self._check(org_id)
        return await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.waitsFor > @after
            COLLECT address = d.waitsFor SORT address LIMIT @limit RETURN address""", org=org_id, after=after, limit=limit)

    async def page_waiting(self, org_id: str, address: str, after: str, limit: int) -> list[WaitingRow]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.waitsFor == @address AND d.entryId > @after
            SORT d.entryId LIMIT @limit RETURN d""", org=org_id, address=address, after=after, limit=limit)
        return [_row(org_id, d) for d in found]

    async def page_held(self, org_id: str, connector_id: str, after: str, limit: int) -> list[str]:
        self._check(org_id, connector_id)
        return await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.waitsFor > @after
            COLLECT address = d.waitsFor SORT address LIMIT @limit RETURN address""",
            org=org_id, connector=connector_id, after=after, limit=limit)

    async def holds(self, org_id: str, connector_id: str, address: str) -> bool:
        self._check(org_id, connector_id)
        return bool(await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.waitsFor == @address
            LIMIT 1 RETURN 1""", org=org_id, connector=connector_id, address=address))

    async def count_ready(self, org_id: str, connector_id: str) -> int:
        self._check(org_id, connector_id)
        return (await self._aql(
            f"""RETURN LENGTH(FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.readyFor > ""
            COLLECT entry = d.readyFor RETURN 1)""", org=org_id, connector=connector_id))[0]

    async def page_ready(self, org_id: str, connector_id: str, after: str, limit: int) -> list[tuple[str, Entity]]:
        self._check(org_id, connector_id)
        found = await self._aql(
            f"""FOR d IN {WAITING} FILTER d.orgId == @org AND d.connectorId == @connector AND d.readyFor > @after
            COLLECT entry = d.readyFor, entity = d.entity SORT entry LIMIT @limit RETURN [entry, entity]""",
            org=org_id, connector=connector_id, after=after, limit=limit)
        return [tuple(r) for r in found]

    async def persons(self, org_id: str, account_ids: Sequence[str], tx: str | None = None) -> list[PersonNode]:
        self._check(org_id)
        found = await self._aql(
            f"FOR u IN {USERS} FILTER u.userId IN @ids AND u.orgId == @org SORT u._key RETURN {_PERSON}",
            tx, org=org_id, ids=[a for a in account_ids if a])
        return [_person(d) for d in found]

    async def page_unsettled(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR u IN {USERS} FILTER u.orgId == @org AND u._key > @after AND u.userId != null AND u.userId != ""
              FILTER u.pushOpenFor != u.userId OR (u.pushCheck != null AND u.pushCheck != "")
                OR LENGTH(REMOVE_VALUE(u.pushAddresses || [], LOWER(u.email))) > 0
            SORT u._key LIMIT @limit RETURN {_PERSON}""", org=org_id, after=after, limit=limit)
        return [_person(d) for d in found]

    async def page_open(self, org_id: str, after: str, limit: int) -> list[PersonNode]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR u IN {USERS} FILTER u.orgId == @org AND u._key > @after AND u.userId > "" AND u.pushOpenFor == u.userId
            SORT u._key LIMIT @limit RETURN {_PERSON}""", org=org_id, after=after, limit=limit)
        return [_person(d) for d in found]

    async def holders_of(self, org_id: str, addresses: Sequence[str]) -> list[PersonNode]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR u IN {USERS} FILTER u.orgId == @org AND LENGTH(INTERSECTION(u.pushAddresses || [], @addresses)) > 0
            SORT u._key RETURN {_PERSON}""", org=org_id, addresses=list(addresses))
        return [_person(d) for d in found]

    async def page_pens(self, org_id: str, after: str, limit: int) -> list[tuple[str, str]]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR p IN {PEOPLE} FILTER p.orgId == @org AND p.pushAddress > "" AND p.email == null AND p._key > @after
            SORT p._key LIMIT @limit RETURN [p._key, p.pushAddress]""", org=org_id, after=after, limit=limit)
        return [tuple(r) for r in found]

    async def page_grants(
        self, org_id: str, collection: str, node_id: str, after: str, limit: int, *, address: str | None = None,
        entry_ids: Sequence[str] | None = None, tx: str | None = None,
    ) -> list[HeldGrant]:
        self._check(org_id)
        found = await self._aql(
            f"""FOR e IN {CollectionNames.PERMISSION.value} FILTER e._from == @holder AND e.pushAddress != null
              FILTER @address == null OR e.pushAddress == @address
              LET to = PARSE_IDENTIFIER(e._to)
              FILTER to.key > @after AND (@entries == null OR to.key IN @entries)
              LET t = DOCUMENT(e._to)
              FILTER t.orgId == @org
              SORT to.key LIMIT @limit
              RETURN {{collection: to.collection, id: to.key, connector: t.connectorId, address: e.pushAddress}}""",
            tx, holder=f"{collection}/{node_id}", org=org_id, after=after, address=address,
            entries=None if entry_ids is None else list(entry_ids), limit=limit)
        return [HeldGrant(d["connector"], _ENTITY[d["collection"]], d["id"], d["address"]) for d in found]
