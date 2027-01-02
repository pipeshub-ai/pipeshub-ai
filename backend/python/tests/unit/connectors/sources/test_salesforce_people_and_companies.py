"""Contacts, leads and accounts are told apart by their Salesforce id: one address or one name twice joins nobody, and
nothing of theirs ends a sync.

The steps and the entities processor are real. Salesforce is an in-memory org that answers their SOQL. The store keeps the
rules every graph store keeps (one person per address and per source key in an organisation, a failed transaction leaves
nothing), answers edges in the two shapes the stores do, and can take its time: Neo4j ends a transaction after two minutes.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import logging
import re
from collections import Counter
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from neo4j.exceptions import Neo4jError

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.sync.run_context import (
    GraphTimeoutBudget,
    bind_timeout_budget,
    reset_timeout_budget,
)
from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.connectors.sources.salesforce.sight import Sight
from app.modules.entity_resolution.organizations import extracted_organization_id
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.conditions import Cond, EdgeSpec, holds
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.log_capture import assert_not_logged
from tests.support.trash_store import LIVE, TrashStore, TrashWorld
from tests.unit.connectors.core.test_graph_write_timeout_retry import _neo4j, _timeout
from tests.unit.connectors.sources.test_connector_workflow_integration import (
    MockDataStoreProvider,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import _Org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from app.models.entities import Person

ACME, GLOBEX, INITECH = "001000000000001AAA", "001000000000002AAA", "001000000000003AAA"      # accounts
ANN, BEN, CAL = "003000000000001AAA", "003000000000002AAA", "003000000000003AAA"      # contacts
LEE, LIA, LOU = "00Q000000000001AAA", "00Q000000000002AAA", "00Q000000000003AAA"      # leads
DEAL, OFFER = "006000000000001AAA", "006000000000002AAA"      # Acme's deal and Globex's
OFFICE = "office@acme.example"

ORGS, PEOPLE, USERS = CollectionNames.ORGS.value, CollectionNames.PEOPLE.value, CollectionNames.USERS.value
RECORDS, GROUPS, APPS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value
CONTACT, LEAD, MEMBER_OF = CollectionNames.CONTACT.value, CollectionNames.LEAD.value, CollectionNames.MEMBER_OF.value
PROSPECT, CUSTOMER, DEAL_OF = CollectionNames.PROSPECT.value, CollectionNames.CUSTOMER.value, CollectionNames.DEAL_OF.value
PERMISSION, ENTITY_RELATIONS = CollectionNames.PERMISSION.value, CollectionNames.ENTITY_RELATIONS.value
LINK = {"Contact": CONTACT, "Lead": LEAD}


class _Crm(_Org):
    """The org, with each account's deals in its row, where the query asks for them, and each contact's account beside its
    id. It answers ``page`` rows at a time, oldest change first, and every edit has a date of its own."""

    page = 2000

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []
        self._ticks = itertools.count(1)
        self._rest: dict[str, list[dict[str, Any]]] = {}

    def edit(self, sobject: str, row_id: str, **fields: object) -> None:
        at = (datetime.now(timezone.utc) + timedelta(seconds=next(self._ticks))).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
        self.rows[sobject][row_id].update(LastModifiedDate=at, SystemModstamp=at, **fields)

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        self.asked.append(q)
        rows = super()._query(re.sub(r"\(SELECT [^()]*\)", "Opportunities", q), deleted=deleted).data["records"]
        for row in rows:
            deals = [d for d in self.rows["Opportunity"].values() if d.get("AccountId") == row["Id"] and not d["IsDeleted"]]
            if "(SELECT" in q:
                row["Opportunities"] = {"records": [dict(d) for d in deals], "done": True, "totalSize": len(deals)} if deals else None
            if row.get("AccountId"):
                row["Account"] = {"Name": self.rows["Account"][row["AccountId"]]["Name"]}
        return self._answer(sorted(rows, key=lambda row: row["SystemModstamp"]))

    def _answer(self, rows: list[dict[str, Any]]) -> SalesforceResponse:
        data: dict[str, Any] = {"records": rows[:self.page], "done": len(rows) <= self.page, "totalSize": len(rows)}
        if not data["done"]:
            data["nextRecordsUrl"] = f"/services/data/v59.0/query/{len(self._rest)}"
            self._rest[data["nextRecordsUrl"]] = rows[self.page:]
        return SalesforceResponse(success=True, data=data)

    async def soql_query_next(self, next_url: str) -> SalesforceResponse:
        await asyncio.sleep(0)      # another connector's sync has its turn here
        return self._answer(self._rest.pop(next_url))

    def times_asked(self) -> Counter[str]:
        """How many queries each object got since the last look."""
        asked = Counter(re.search(r" FROM (\w+)", re.sub(r"\(SELECT [^()]*\)", "", q)).group(1) for q in self.asked)
        self.asked.clear()
        return asked


class _Store(TrashStore):
    """People and organisations as a graph store keeps them: a write merges into the stored node, and takes out what it
    gives as None."""

    shape = "neo4j"
    refuses: Callable[[dict[str, Any]], Exception | None] = staticmethod(lambda _node: None)

    def _merge(self, collection: str, node: dict[str, Any]) -> None:
        if (error := self.refuses(node)) is not None:
            raise error
        stored = self._s.get_node(collection, node["_key"]) or {}
        self._s.upsert_node(collection, {k: v for k, v in {**stored, **node}.items() if v is not None})
        held = Counter((p.get("orgId"), by, p[by]) for p in self._s.collections.get(PEOPLE, {}).values()
                       for by in ("email", "sourceKey") if p.get(by))
        for (_, by, value), times in held.items():
            if times > 1:      # as Neo4j words it
                raise RuntimeError("{neo4j_code: Neo.ClientError.Schema.ConstraintValidationFailed} {message: Node(7) already "
                                   f"exists with label `Person` and properties `orgId` = 'org-1', `{by}` = '{value}'}}")

    async def batch_upsert_people(self, people: list[Person]) -> None:
        for person in people:
            self._merge(PEOPLE, person.to_arango_person())

    async def batch_upsert_orgs(self, orgs: list[dict[str, Any]]) -> None:
        for org in orgs:
            self._merge(ORGS, org)

    async def batch_update_nodes(self, nodes: list[dict[str, Any]], collection: str) -> bool:
        for node in nodes:
            key = node.get("_key") or node["id"]
            if self._s.get_node(collection, key) is not None:
                self._merge(collection, {**node, "_key": key})
        return True

    async def get_all_orgs(
        self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        return [dict(o) for o in self._s.collections[ORGS].values() if bool(o.get("isExternal")) is is_external]

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        return {key for key in keys if self._s.get_node(collection, key) is not None}

    async def get_record_group_organization(self, record_group_id: str, org_id: str, **_: object) -> str | None:
        """The first of them, as every provider answers."""
        linked = [e["_to"].split("/")[1] for e in self._s.get_edges_from_node(f"{GROUPS}/{record_group_id}", DEAL_OF)]
        return min((key for key in linked if self._s.get_node(ORGS, key).get("parentOrgId") == org_id), default=None)

    async def replace_records_entity_relations(
        self, edges_by_record: dict[str, list[dict[str, Any]]], to_collections: list[str], origin: str,
    ) -> None:
        for record_id, edges in edges_by_record.items():
            self._s.edges[ENTITY_RELATIONS] = [
                e for e in self._s.edges.get(ENTITY_RELATIONS, [])
                if not (e["_from"] == f"{RECORDS}/{record_id}" and e["_to"].split("/")[0] in to_collections
                        and e.get("origin") == origin)
            ]
            await self.batch_create_entity_relations(edges)

    async def get_edges_to_node(self, node_id: str, edge_collection: str, *, raise_on_error: bool = False) -> list[dict]:
        found = []
        for edge in self._s.get_edges_to_node(node_id, edge_collection):
            own = {k: v for k, v in edge.items() if k not in ("_from", "_to", "from_id", "from_collection", "to_id", "to_collection")}
            if self.shape == "neo4j":
                for end in ("from", "to"):
                    own[f"{end}_collection"], own[f"{end}_id"] = edge[f"_{end}"].split("/", 1)
            else:
                own.update(_from=edge["_from"], _to=edge["_to"])
            found.append(own)
        return found

    async def get_edges_from_node(self, from_node_id: str, edge_collection: str, *, raise_on_error: bool = False) -> list[dict]:
        return [{k: v for k, v in edge.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")}
                for edge in self._s.get_edges_from_node(from_node_id, edge_collection)]

    async def get_documents_paginated(
        self, collection: str, *, limit: int, sort_field: str, after_key: str, filters: dict[str, Any], conditions: Sequence[Cond],
        return_fields: list[str], raise_on_error: bool,
    ) -> list[dict[str, Any]]:
        assert (sort_field, raise_on_error) == ("_key", True)
        found = [node for key, node in sorted(self._s.collections.get(collection, {}).items())
                 if key > after_key and all(node.get(k) == v for k, v in filters.items()) and all(holds(c, node) for c in conditions)]
        return [{field: node.get(field) for field in return_fields} for node in found[:limit]]

    async def keys_with_edges(
        self, collection: str, keys: list[str], *, match: Sequence[EdgeSpec], ignore: Sequence[EdgeSpec] = (),
    ) -> set[str]:
        def has_one(node: str) -> bool:
            seen = [
                (name, direction, edge[other].split("/")[0], edge.get("relationshipType"))
                for name, edges in self._s.edges.items() for edge in edges
                for me, other, direction in (("_from", "_to", "out"), ("_to", "_from", "in")) if edge[me] == node
            ]
            return any(any(s.matches(*e) for s in match) and not any(s.matches(*e) for s in ignore) for e in seen)

        return {key for key in keys if has_one(f"{collection}/{key}")}

    async def delete_nodes_if(
        self, collection: str, keys: list[str], *, conditions: Sequence[Cond] = (), unless_edges: Sequence[EdgeSpec] = (),
        ignore_edges: Sequence[EdgeSpec] = (),
    ) -> list[str]:
        kept = await self.keys_with_edges(collection, keys, match=unless_edges, ignore=ignore_edges)
        nodes = {key: self._s.get_node(collection, key) for key in keys if key not in kept}
        gone = [key for key, node in nodes.items() if node is not None and all(holds(c, node) for c in conditions)]
        await self.delete_nodes_and_edges(gone, collection)
        return gone


class _LostToAnotherWriter(Exception):
    pass


class _Transaction:
    """A store whose calls take time, which the server ends after two minutes."""

    def __init__(self, store: _Store, stores: _Stores) -> None:
        self._store, self._stores, self._calls = store, stores, 0

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        found = getattr(self._store, name)
        if not callable(found):
            return found

        def call(*args: object, **kwargs: object) -> object:
            self._calls += 1
            self._stores.calls[name] += 1
            self._stores.most_calls = max(self._stores.most_calls, self._calls)
            if self._calls * self._stores.seconds > 120:
                raise _timeout()
            return found(*args, **kwargs)

        return call


class _Stores(MockDataStoreProvider):
    """A transaction that fails leaves nothing. Where ``statements_commit_alone`` (Neo4j can be set so) that holds only for
    one that asked for it. The next ``conflicts`` ones are rolled back once at their end and run again."""

    store: type[_Store] = _Store
    statements_commit_alone = False
    conflicts = 0
    refused = 0      # transactions that failed for what was in them
    seconds = 0.0      # what one call to the store takes
    timed_out = 0
    most_calls = 0      # in one transaction

    def __init__(self, graph: Any) -> None:  # noqa: ANN401
        super().__init__(graph)
        self.calls: Counter[str] = Counter()      # in transactions

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return _neo4j(explicit_transactions=not self.statements_commit_alone).is_transient_error(error, explicit=explicit)

    def is_transaction_timeout(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return _neo4j(explicit_transactions=not self.statements_commit_alone).is_transaction_timeout(error, explicit=explicit)

    @property
    def graph_provider(self) -> _Store:
        return self.store(self._store)

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator[_Transaction]:
        before = copy.deepcopy((self._store.collections, self._store.edges))
        try:
            yield _Transaction(self.store(self._store), self)
        except BaseException as error:
            if explicit or not self.statements_commit_alone:
                self._store.collections, self._store.edges = before
            if self.is_transaction_timeout(error, explicit=True):
                self.timed_out += 1
            else:
                self.refused += not isinstance(error, _LostToAnotherWriter)
            raise

    async def execute_in_transaction(
        self, func: Callable[..., Awaitable[Any]], *args: object, explicit: bool | None = None, **kwargs: object,
    ) -> Any:  # noqa: ANN401
        if self.conflicts:
            self.conflicts -= 1
            with suppress(_LostToAnotherWriter):
                async with self.transaction(explicit=explicit) as tx_store:
                    await func(tx_store, *args, **kwargs)
                    raise _LostToAnotherWriter
        return await super().execute_in_transaction(func, *args, explicit=explicit, **kwargs)


DataStoreProvider.register(_Stores)


class _World:
    """A Salesforce connector and what it stored. ``beside`` another one: in the same store."""

    def __init__(
        self, org: _Crm | None = None, *, beside: _World | None = None, connector_id: str = "salesforce-1", org_id: str = "org-1",
    ) -> None:
        self.org = org or _Crm()
        self.trash = TrashWorld(connector_id, org_id)
        if beside is not None:
            self.trash.graph = beside.trash.graph
        self.graph, self.org_id, self.connector_id = self.trash.graph, org_id, connector_id
        self.graph.upsert_node(ORGS, {"_key": org_id, "name": org_id})
        self.graph.upsert_node(APPS, {"_key": connector_id, "orgId": org_id, "type": "Salesforce"})
        self.stores = _Stores(self.graph)
        self.stores.store = type("_ThisStore", (_Store,), {})
        self.trash.provider = self.trash.processor.data_store_provider = self.stores
        config_service = AsyncMock()
        config_service.get_config.side_effect = AsyncMock(return_value={})
        self.connector = SalesforceConnector(
            logger=logging.getLogger("test.salesforce"), data_entities_processor=self.trash.processor,
            data_store_provider=self.stores, config_service=config_service, connector_id=connector_id,
        )
        self.connector.data_source = self.org
        self.connector.salesforce_instance_url = "https://acme.my.salesforce.com"
        self.connector._get_api_version = AsyncMock(return_value="59.0")
        self.connector._field_rights = AsyncMock(return_value=(frozenset(), frozenset()))
        for name in ("_reinitialize_token_if_needed", "_notify", "_sync_user_list", "_sync_roles", "_sync_user_groups",
                     "_sync_products", "_sync_sold_in_edges", "_sync_permissions_edges"):
            setattr(self.connector, name, AsyncMock())

    # --- Salesforce ---------------------------------------------------------------------------------------------

    def account(self, row_id: str, name: str, deal: str | None = None) -> None:
        self.org.add("Account", row_id, Name=name)
        if deal:
            self.org.add("Opportunity", deal, Name=f"Deal of {row_id}", StageName="Open", AccountId=row_id)

    def contact(self, row_id: str, email: str, account: str | None = None, **fields: object) -> None:
        self.org.add("Contact", row_id, **{"Email": email, "AccountId": account, "LastName": row_id, "Phone": f"tel-{row_id}", **fields})

    def lead(self, row_id: str, email: str, **fields: object) -> None:
        self.org.add("Lead", row_id, **{"Email": email, "LastName": row_id, "Phone": f"tel-{row_id}", **fields})

    def add(self, kind: str, row_id: str, email: str) -> None:
        self.contact(row_id, email, ACME) if kind == "Contact" else self.lead(row_id, email)

    # --- syncing it ---------------------------------------------------------------------------------------------

    @property
    def notices(self) -> list[str]:
        """What the admins were told since the last look."""
        told = [call.args[0].message for call in self.connector._notify.await_args_list]
        self.connector._notify.reset_mock()
        return told

    async def run(self) -> None:
        """One sync, with what a sync run has for transactions that ran out of time."""
        token = bind_timeout_budget(GraphTimeoutBudget())
        try:
            await self.connector.run_sync()
        finally:
            reset_timeout_budget(token)

    async def sync(self) -> None:
        """One that reads everything it should, tells nobody anything, and writes nothing that the store refuses."""
        self.stores.refused = self.stores.timed_out = self.stores.most_calls = 0
        self.stores.calls.clear()
        await self.run()
        assert self.stores.refused == 0
        assert self.notices == []
        assert self.connector.full_sync_coverage().complete

    def refuse(self, last_name: str, error: Exception) -> None:
        """The store takes every person and company but the one of this (last) name."""
        self.stores.store.refuses = staticmethod(lambda node: error if last_name in (node.get("lastName"), node.get("name")) else None)

    # --- what is stored -----------------------------------------------------------------------------------------

    def everything(self) -> dict[str, Any]:
        """But when a company, a record group or a record was written last."""
        stored = copy.deepcopy(self.graph.collections)
        for node in (*stored[ORGS].values(), *stored[GROUPS].values(), *stored[RECORDS].values()):
            for written in ("createdAtTimestamp", "updatedAtTimestamp", "lastSyncTimestamp"):
                node.pop(written, None)
        return {**stored, "links": {
            link: sorted((e["_from"], e["_to"], e.get("externalId") or "") for e in edges)
            for link, edges in self.graph.edges.items() if edges}}

    def _ends(self, link: str, to: str = "_to", **match: str) -> list[str]:
        return [e[to].split("/")[1] for e in self.graph.edges.get(link, []) if all(e.get(k) == v for k, v in match.items())]

    def people(self) -> list[dict[str, Any]]:
        return [p for p in self.graph.collections.get(PEOPLE, {}).values() if p["orgId"] == self.org_id]

    def person(self, row_id: str) -> dict[str, Any] | None:
        """The person a contact or a lead is, by the organisation's link to it, and this connector's when two name its id."""
        keys = [key for link in (CONTACT, LEAD) for key in self._ends(link, externalId=row_id, _from=f"{ORGS}/{self.org_id}")]
        found = [self.graph.get_node(PEOPLE, key) for key in keys]
        if len(found) > 1:
            found = [p for p in found if p.get("sourceKey") == f"{self.connector_id}:{row_id}"]
        assert len(found) <= 1, f"{row_id} is {len(found)} people"
        return found[0] if found else None

    def employers(self, contact: str) -> list[str]:
        """The companies a contact's person is linked to."""
        return self._ends(MEMBER_OF, _from=f"{PEOPLE}/{self.person(contact)['_key']}")

    def group(self, account: str) -> str:
        return next(key for key, g in self.graph.collections[GROUPS].items()
                    if (g["externalGroupId"], g["connectorId"]) == (account, self.connector_id))

    def company(self, account: str) -> str:
        """The one company of an account: its record group's, and the one the organisation's link names it on."""
        companies = self._ends(DEAL_OF, _from=f"{GROUPS}/{self.group(account)}")
        assert len(companies) == 1, f"{account} has {len(companies)} companies"
        assert companies[0] in self._ends(PROSPECT, externalId=account, _from=f"{ORGS}/{self.org_id}")
        return companies[0]

    def companies(self) -> dict[str, str]:
        """key -> name"""
        return {key: o["name"] for key, o in self.graph.collections[ORGS].items() if o.get("parentOrgId") == self.org_id}

    def deal_at(self, deal: str) -> list[str]:
        """The companies a deal is linked to."""
        return self._ends(ENTITY_RELATIONS, _from=f"{RECORDS}/{self.trash.row(deal)['_key']}", edgeType="FOR_ACCOUNT")


@pytest.fixture
def world() -> _World:
    """Acme and Globex, with a deal each."""
    world = _World()
    world.account(ACME, "Acme", DEAL)
    world.account(GLOBEX, "Globex", OFFER)
    return world


class TestOneAddressTwice:
    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in two pages"])
    @pytest.mark.parametrize("address", [OFFICE, OFFICE.upper()], ids=["as it is", "in capitals"])
    async def test_two_contacts_each_keep_their_company(self, world: _World, page: int, address: str) -> None:
        world.org.page = page
        world.contact(ANN, OFFICE, ACME)
        world.contact(BEN, address, GLOBEX)

        await world.sync()

        ann, ben = world.person(ANN), world.person(BEN)
        assert ann["_key"] != ben["_key"]
        assert (ann["email"], ann["phone"], ben["phone"]) == (OFFICE, f"tel-{ANN}", f"tel-{BEN}")
        assert "email" not in ben, "the store holds one person for an address"
        assert world.employers(ANN) == [world.company(ACME)]
        assert world.employers(BEN) == [world.company(GLOBEX)]
        assert [world.trash.where(deal) for deal in (DEAL, OFFER)] == [LIVE, LIVE], "the steps after it ran"

    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in two pages"])
    @pytest.mark.parametrize(("first", "second"), [(("Lead", LEE), ("Lead", LIA)), (("Contact", ANN), ("Lead", LEE))],
                             ids=["two leads", "a contact and a lead"])
    async def test_leads_are_people_of_their_own_too(
        self, world: _World, page: int, first: tuple[str, str], second: tuple[str, str],
    ) -> None:
        world.org.page = page
        world.add(*first, OFFICE)
        world.add(*second, OFFICE)

        await world.sync()

        one, other = world.person(first[1]), world.person(second[1])
        assert one["_key"] != other["_key"]
        assert (one["phone"], other["phone"]) == (f"tel-{first[1]}", f"tel-{second[1]}")
        assert [world.trash.where(deal) for deal in (DEAL, OFFER)] == [LIVE, LIVE]

    async def test_a_change_to_one_is_written_though_the_other_did_not_change(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        world.contact(BEN, OFFICE, GLOBEX)
        await world.sync()
        ann = dict(world.person(ANN))

        world.org.edit("Contact", BEN, AccountId=ACME, Phone="a new one")
        await world.sync()

        assert world.person(BEN)["phone"] == "a new one"
        assert world.employers(BEN) == world.employers(ANN) == [world.company(ACME)]
        assert world.person(ANN) == ann

    @pytest.mark.parametrize("kind", ["Contact", "Lead"])
    async def test_one_that_gets_the_address_of_another_later_takes_nothing_from_it(self, world: _World, kind: str) -> None:
        first, second = (ANN, BEN) if kind == "Contact" else (LEE, LIA)
        world.add(kind, first, OFFICE)
        world.add(kind, second, "other@acme.example")
        await world.sync()
        before = dict(world.person(first))

        world.org.edit(kind, second, Email=OFFICE)
        await world.sync()

        assert world.person(first) == before
        after = world.person(second)
        assert (after.get("email"), after["phone"]) == (None, f"tel-{second}")
        if kind == "Contact":
            assert world.employers(first) == world.employers(second) == [world.company(ACME)]
        assert len(world.people()) == 2, "nobody is left at the address it had"

    @pytest.mark.parametrize(("gone", "stays"), [(ANN, BEN), (BEN, ANN)], ids=["the one with the address", "the other"])
    async def test_deleting_one_takes_only_its_own_link(self, world: _World, gone: str, stays: str) -> None:
        world.contact(ANN, OFFICE, ACME)
        world.contact(BEN, OFFICE, GLOBEX)
        await world.sync()
        before, company = dict(world.person(stays)), world.employers(stays)

        world.org.set_deleted(gone, deleted=True)
        await world.sync()

        assert world.person(gone) is None
        assert (world.people(), world.employers(stays)) == ([before], company)

        world.org.set_deleted(gone, deleted=False)
        await world.sync()

        assert world.person(gone)["phone"] == f"tel-{gone}", "restored from the recycle bin it is back"
        assert world.employers(gone) == [world.company(ACME if gone == ANN else GLOBEX)]
        assert (world.person(stays), world.employers(stays)) == (before, company)

    async def test_one_that_changes_its_address_takes_only_its_own_link(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        world.contact(BEN, OFFICE, GLOBEX)
        world.lead(LEE, OFFICE)
        await world.sync()
        others = dict(world.person(BEN)), dict(world.person(LEE))

        world.org.edit("Contact", ANN, Email="ann@acme.example")
        await world.sync()

        assert world.person(ANN)["email"] == "ann@acme.example"
        assert (world.person(BEN), world.person(LEE)) == others
        assert (world.employers(ANN), world.employers(BEN)) == ([world.company(ACME)], [world.company(GLOBEX)])

        world.graph.sync_points.clear()
        await world.sync()

        assert world.person(BEN)["email"] == OFFICE, "the address is free since, and a full sync reads also who did not change"
        assert world.employers(BEN) == [world.company(GLOBEX)]

    @pytest.mark.parametrize("change", ["deleted", "another address"])
    async def test_who_may_read_a_record_still_may_when_the_contact_goes(self, world: _World, change: str) -> None:
        """A record shared with somebody outside goes by the address."""
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        ann = world.person(ANN)["_key"]
        world.graph.add_edge(PERMISSION, {"_from": f"{PEOPLE}/{ann}", "_to": f"{RECORDS}/shared", "role": "READER"})

        if change == "deleted":
            world.org.set_deleted(ANN, deleted=True)
        else:
            world.org.edit("Contact", ANN, Email="ann@acme.example")
        await world.sync()

        reader = world.graph.get_node(PEOPLE, ann)
        assert (reader["email"], reader.get("phone")) == (OFFICE, None), "without what only the contact said of them"
        assert world.graph.get_edges_from_node(f"{PEOPLE}/{ann}", PERMISSION)
        assert (world.person(ANN) or {}).get("_key") != ann
        assert world._ends(MEMBER_OF, _from=f"{PEOPLE}/{ann}") == []

    async def test_a_member_with_the_address_is_left_as_they_are(self, world: _World) -> None:
        member = world.trash.add_user(OFFICE)
        await world.sync()
        world.trash.grant(DEAL, OFFICE)
        before = copy.deepcopy((world.graph.get_node(USERS, member), world.graph.get_edges_from_node(f"{USERS}/{member}", PERMISSION)))
        assert before[1]

        world.contact(ANN, OFFICE, ACME)
        world.lead(LEE, OFFICE)
        world.org.edit("Contact", ANN)
        world.org.edit("Lead", LEE)
        await world.sync()
        assert world.person(ANN)["_key"] != world.person(LEE)["_key"]
        world.org.set_deleted(ANN, deleted=True)
        await world.sync()

        assert (world.graph.get_node(USERS, member), world.graph.get_edges_from_node(f"{USERS}/{member}", PERMISSION)) == before
        assert list(world.graph.collections[USERS]) == [member]


class TestAnAddressThatBecomesFree:
    """In the sync that reads who has it now, and in whatever order Salesforce sends them."""

    PAIRS = [("Contact", ANN, BEN, CAL), ("Lead", LEE, LIA, LOU)]

    @staticmethod
    async def _assert_it_stays_so(world: _World) -> None:
        before = world.everything()
        await world.sync()
        assert world.everything() == before
        world.graph.sync_points.clear()
        await world.sync()
        assert world.everything() == before

    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in two pages"])
    @pytest.mark.parametrize("stays_first", [True, False], ids=["the one that stays first", "the one that goes first"])
    @pytest.mark.parametrize(("kind", "one", "other", "_"), PAIRS, ids=["contacts", "leads"])
    async def test_of_two_that_are_merged_the_one_that_stays_has_it(
        self, world: _World, kind: str, one: str, other: str, _: str, stays_first: bool, page: int,
    ) -> None:
        """Salesforce deletes the one and edits the other."""
        world.org.page = page
        world.add(kind, one, OFFICE)
        world.add(kind, other, OFFICE)
        await world.sync()
        assert (world.person(one)["email"], world.person(other).get("email")) == (OFFICE, None)

        world.org.set_deleted(one, deleted=True)
        for row_id in (other, one) if stays_first else (one, other):
            world.org.edit(kind, row_id, Phone="a new one")
        await world.sync()

        assert (world.person(other)["email"], world.person(other)["phone"]) == (OFFICE, "a new one")
        assert len(world.people()) == 1
        await self._assert_it_stays_so(world)

    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in three pages"])
    @pytest.mark.parametrize(("kind", "one", "two", "three"), PAIRS, ids=["contacts", "leads"])
    async def test_so_has_each_of_three_that_swap_theirs_in_a_circle(
        self, world: _World, kind: str, one: str, two: str, three: str, page: int,
    ) -> None:
        world.org.page = page
        addresses = {one: "one@acme.example", two: "two@acme.example", three: "three@acme.example"}
        for row_id, address in addresses.items():
            world.add(kind, row_id, address)
        await world.sync()

        swapped = {one: addresses[two], two: addresses[three], three: addresses[one]}
        for row_id, address in swapped.items():
            world.org.edit(kind, row_id, Email=address)
        await world.sync()

        assert {row_id: world.person(row_id).get("email") for row_id in swapped} == swapped
        assert len(world.people()) == 3
        await self._assert_it_stays_so(world)

    @pytest.mark.parametrize(("kind", "one", "other", "third"), PAIRS, ids=["contacts", "leads"])
    async def test_it_goes_to_one_of_those_who_wait_for_it(
        self, world: _World, kind: str, one: str, other: str, third: str,
    ) -> None:
        for row_id in (one, other, third):
            world.add(kind, row_id, OFFICE)
        await world.sync()

        for row_id in (other, third):
            world.org.edit(kind, row_id)
        world.org.set_deleted(one, deleted=True)
        await world.sync()

        assert sorted(str(world.person(row_id).get("email")) for row_id in (other, third)) == ["None", OFFICE]
        await self._assert_it_stays_so(world)

    async def test_it_stays_with_whoever_may_read_something_by_it(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        world.contact(BEN, OFFICE, GLOBEX)
        await world.sync()
        reader = world.person(ANN)["_key"]
        world.graph.add_edge(PERMISSION, {"_from": f"{PEOPLE}/{reader}", "_to": f"{RECORDS}/shared", "role": "READER"})

        world.org.edit("Contact", BEN)
        world.org.set_deleted(ANN, deleted=True)
        await world.sync()

        assert world.graph.get_node(PEOPLE, reader)["email"] == OFFICE
        assert world.person(BEN)["_key"] != reader
        assert world.person(BEN).get("email") is None
        await self._assert_it_stays_so(world)


class TestCompanies:
    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in two pages"])
    async def test_two_accounts_of_one_name_are_two_companies_for_good(self, world: _World, page: int) -> None:
        world.org.page = page
        for account in (ACME, GLOBEX):
            world.org.rows["Account"][account]["Name"] = "Samename"
        world.contact(ANN, "ann@acme.example", ACME)
        world.contact(BEN, "ben@globex.example", GLOBEX)
        await world.sync()
        acme, globex = world.company(ACME), world.company(GLOBEX)
        assert acme != globex

        for edited in ((ACME, GLOBEX), (ACME,), (GLOBEX,)):
            for account in edited:
                world.org.edit("Account", account)
                world.org.edit("Opportunity", DEAL if account == ACME else OFFER, StageName=f"Edited with {len(edited)}")
                world.org.edit("Contact", ANN if account == ACME else BEN)
            await world.sync()

            assert (world.company(ACME), world.company(GLOBEX)) == (acme, globex)
            assert (world.deal_at(DEAL), world.deal_at(OFFER)) == ([acme], [globex])
            assert (world.employers(ANN), world.employers(BEN)) == ([acme], [globex])

        world.account(INITECH, INITECH)
        world.org.edit("Account", INITECH, Name="Samename")
        await world.sync()

        third = world.company(INITECH)
        assert (world.company(ACME), world.company(GLOBEX)) == (acme, globex), "nor does a later one take theirs"
        assert world.companies() == {acme: "Samename", globex: "Samename", third: "Samename"}

    @pytest.mark.parametrize("name", ["Newname", "Globex"], ids=["a name of its own", "the name of another account"])
    async def test_a_renamed_account_is_the_same_company(self, world: _World, name: str) -> None:
        world.contact(ANN, "ann@acme.example", ACME)
        world.lead(LEE, "lee@acme.example")
        await world.sync()
        acme, globex, lee = world.company(ACME), world.company(GLOBEX), dict(world.person(LEE))

        world.org.edit("Account", ACME, Name=name)
        await world.sync()

        assert (world.company(ACME), world.company(GLOBEX)) == (acme, globex)
        assert world.companies() == {acme: name, globex: "Globex"}
        assert (world.deal_at(DEAL), world.deal_at(OFFER), world.employers(ANN)) == ([acme], [globex], [acme])
        assert world.person(LEE) == lee

    async def test_what_a_merged_account_had_goes_to_the_one_that_stays(self, world: _World) -> None:
        """Nobody edited the contact: its LastModifiedDate can stay as it was."""
        world.contact(BEN, "ben@globex.example", GLOBEX)
        await world.sync()
        edited = world.org.rows["Contact"][BEN]["LastModifiedDate"]

        world.org.edit("Contact", BEN, AccountId=ACME)
        world.org.rows["Contact"][BEN]["LastModifiedDate"] = edited
        world.org.edit("Opportunity", OFFER, AccountId=ACME)
        world.org.set_deleted(GLOBEX, deleted=True)
        await world.sync()

        assert world.employers(BEN) == world.deal_at(DEAL) == world.deal_at(OFFER) == [world.company(ACME)]

    async def test_a_deleted_account_takes_its_contacts_along_and_brings_them_back(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        company = world.company(ACME)

        for deleted in (True, False):
            for row_id in (ACME, DEAL, ANN):      # as Salesforce does
                world.org.set_deleted(row_id, deleted=deleted)
            await world.sync()
            assert (world.person(ANN) is None, world.trash.where(DEAL) != LIVE) == (deleted, deleted)

        assert world.employers(ANN) == world.deal_at(DEAL) == [world.company(ACME)] == [company]

    async def test_a_customer_stays_one_while_its_deals_are_out_of_sight(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Salesforce then gives the account without its deals, which does not say that it won none."""
        async def look(*_: object) -> None:
            world.connector._sight = Sight(now_ms=1, refused={"Opportunity"})

        world.org.edit("Opportunity", DEAL, IsWon=True, IsClosed=True, CloseDate="2024-04-01")
        await world.sync()
        assert world._ends(CUSTOMER, externalId=ACME) == [world.company(ACME)]

        world.org.edit("Account", ACME, Name="Acme Ltd")
        with monkeypatch.context() as no_deals:
            no_deals.setattr(world.connector, "_look_around", look)
            await world.connector.run_sync()

        assert world.companies()[world.company(ACME)] == "Acme Ltd", "it was written"
        assert world._ends(CUSTOMER, externalId=ACME) == [world.company(ACME)]

    @pytest.mark.parametrize("key", [extracted_organization_id("org-1", "Acme"), "of-a-name-alike"], ids=["its key", "another key"])
    async def test_a_company_a_document_named_first_becomes_the_accounts(self, world: _World, key: str) -> None:
        """Only while no account has it."""
        world.graph.upsert_node(ORGS, {"_key": key, "name": "Acme", "isExternal": True, "parentOrgId": "org-1"})
        world.account(INITECH, "Acme")

        await world.sync()

        first = {world.company(ACME), world.company(INITECH)}
        assert len(first) == 2
        assert key in first

        later = "001000000000004AAA", "001000000000005AAA"
        for account in later:
            world.account(account, "Acme")
            world.org.edit("Account", account)
        world.graph.upsert_node(ORGS, {"_key": "named-since", "name": "Acme", "isExternal": True, "parentOrgId": "org-1"})
        stored = world.graph.collections[ORGS]
        world.graph.collections[ORGS] = {"named-since": stored.pop("named-since"), **stored}      # a store lists them in any order
        await world.sync()

        assert {world.company(ACME), world.company(INITECH)} == first
        since = {world.company(account) for account in later}
        assert len(since - first) == 2
        assert "named-since" in since
        assert sorted(world.companies().values()) == ["Acme"] * 4 + ["Globex"]


class TestWhatTheVersionBeforeStored:
    """It matched by name and by address. Its people have no source key, its links name no connector, and its checkpoints
    do not say how they were matched."""

    @staticmethod
    def _older(world: _World) -> None:
        for person in world.people():
            del person["sourceKey"]
        for edge in (e for link in (PROSPECT, CUSTOMER) for e in world.graph.edges.get(link, [])):
            edge.pop("connectorId")
        for point in world.graph.sync_points.values():
            point.pop("matchedById", None)
        world.org.times_asked()

    @pytest.mark.parametrize("shape", ["neo4j", "arangodb"])
    async def test_it_is_taken_over_without_doubles_or_a_full_sync(self, world: _World, shape: str) -> None:
        world.stores.store.shape = shape
        world.contact(ANN, OFFICE, ACME)
        world.lead(LEE, "lee@acme.example")
        await world.sync()
        before = world.everything()
        self._older(world)

        await world.sync()

        assert world.everything() == before
        incremental = [q for q in world.org.asked if "SystemModstamp >=" in q]
        assert not any(f" FROM {kind} " in q for q in incremental for kind in ("Account", "Contact", "Lead")), "read once more"
        assert any(" FROM Opportunity" in q for q in incremental), "and nothing else"

        world.org.times_asked()
        await world.sync()

        assert world.everything() == before
        for kind in ("Account", "Contact", "Lead"):
            assert [q for q in world.org.asked if f" FROM {kind} WHERE SystemModstamp >=" in q], "only what changed, from then on"

    def _joined(self, world: _World, accounts: Sequence[str]) -> str:
        """The accounts have one name and share the company of the last one, which a document names."""
        shared, lost = world.company(accounts[-1]), {f"{ORGS}/{world.company(account)}" for account in accounts[:-1]}
        self._older(world)
        for account in accounts:
            world.org.rows["Account"][account]["Name"] = "Samename"
        world.graph.get_node(ORGS, shared)["name"] = "Samename"
        for company in lost:
            world.graph.delete_node(ORGS, company.split("/")[1])
        for link, edges in world.graph.edges.items():
            # One link from the organisation to a company: the last account's.
            world.graph.edges[link] = [e for e in edges if not (link in (PROSPECT, CUSTOMER) and e["_to"] in lost)]
            for edge in edges:
                if edge["_to"] in lost:
                    edge.update(_to=f"{ORGS}/{shared}", to_id=shared)
        world.graph.add_edge(ENTITY_RELATIONS, {"_from": f"{RECORDS}/a-document", "_to": f"{ORGS}/{shared}", "edgeType": "MENTIONS"})
        return shared

    async def _with_one_company(self, world: _World) -> str:
        """Acme and Globex share one, Initech has its own."""
        world.contact(ANN, "ann@acme.example", ACME)
        world.contact(BEN, "ben@globex.example", GLOBEX)
        world.account(INITECH, "Initech")
        await world.sync()
        shared = self._joined(world, (ACME, GLOBEX))
        assert world.deal_at(DEAL) == world.deal_at(OFFER) == world.employers(ANN) == world.employers(BEN) == [shared]
        return shared

    async def test_very_many_that_shared_one_are_told_apart_in_a_few_reads(self, world: _World) -> None:
        """Each account used to read every link of the company, and of its other accounts, again."""
        accounts = [f"001{n:012d}AAA" for n in range(100, 140)]
        deals = {account: f"006{account[3:]}" for account in accounts}
        for account, deal in deals.items():
            world.account(account, f"Company {account}", deal)
        await world.sync()
        shared = self._joined(world, accounts)
        assert {tuple(world.deal_at(deal)) for deal in deals.values()} == {(shared,)}

        await world.sync()

        at = {account: world.company(account) for account in accounts}
        assert len(set(at.values())) == len(accounts)
        assert shared in at.values()
        assert {account: world.deal_at(deal) for account, deal in deals.items()} == {account: [at[account]] for account in accounts}
        assert world._ends(ENTITY_RELATIONS, _from=f"{RECORDS}/a-document") == [shared]
        assert world.stores.calls["get_edges_to_node"] <= len(accounts) + 3, "one for each, not one for each pair of them"
        assert world.stores.calls["replace_records_entity_relations"] == 1

    @staticmethod
    def _assert_one_each(world: _World, shared: str) -> None:
        acme, globex = world.company(ACME), world.company(GLOBEX)
        assert acme != globex
        assert shared in (acme, globex), "it stays with one of them, with what the document linked to it"
        assert (world.deal_at(DEAL), world.deal_at(OFFER)) == ([acme], [globex])
        assert (world.employers(ANN), world.employers(BEN)) == ([acme], [globex])
        assert sorted(world.companies().values()) == ["Initech", "Samename", "Samename"]

    @pytest.mark.parametrize("page", [2000, 1], ids=["in one page", "in two pages"])
    async def test_accounts_that_shared_a_company_get_one_each(self, world: _World, page: int) -> None:
        """Nothing of them changes in Salesforce."""
        world.org.page = page
        shared = await self._with_one_company(world)

        await world.sync()

        self._assert_one_each(world, shared)

    async def test_they_do_too_when_the_store_refuses_another_account_of_their_page(self, world: _World) -> None:
        """What was done for them before it refused the page must be undone, or their deals stay where they were."""
        shared = await self._with_one_company(world)
        world.stores.statements_commit_alone = True
        world.refuse("Initech", RuntimeError("cannot store that"))

        await world.connector.run_sync()

        assert len(world.notices) == 1
        self._assert_one_each(world, shared)

    @pytest.mark.parametrize("named", [False, True], ids=["nobody names the old one", "a document names the old one"])
    async def test_an_account_that_got_a_second_company_when_it_was_renamed_has_one_again(self, world: _World, named: bool) -> None:
        world.contact(ANN, "ann@acme.example", ACME)
        world.org.rows["Opportunity"][DEAL].update(IsWon=True, IsClosed=True, CloseDate="2024-04-01")
        await world.sync()
        first = world.company(ACME)
        self._older(world)
        world.org.rows["Account"][ACME]["Name"] = "Newname"
        world.graph.upsert_node(ORGS, {**world.graph.get_node(ORGS, first), "_key": "second", "name": "Newname"})
        for link in (PROSPECT, CUSTOMER, DEAL_OF):
            edge = next(e for e in world.graph.edges[link] if e["_to"] == f"{ORGS}/{first}")
            world.graph.add_edge(link, {**edge, "_to": f"{ORGS}/second", "to_id": "second"})
        if named:
            for company in (first, "second"):
                world.graph.add_edge(ENTITY_RELATIONS, {
                    "_from": f"{RECORDS}/about-{company}", "_to": f"{ORGS}/{company}", "edgeType": "MENTIONS"})
        assert world.deal_at(DEAL) == [first]

        await world.sync()

        kept = world.company(ACME)
        assert kept == "second", "the one that has the account's name: documents name it so"
        assert world.companies()[kept] == "Newname"
        assert world.deal_at(DEAL) == world.employers(ANN) == [kept]
        others = world.companies().keys() - {kept, world.company(GLOBEX)}
        assert others == (({first, "second"} - {kept}) if named else set())
        for other in others:
            assert not any(world._ends(link, "_from", _to=f"{ORGS}/{other}") for link in (PROSPECT, CUSTOMER, DEAL_OF)), "no account's"

    async def test_a_contact_keeps_its_company_while_the_account_cannot_be_stored_again(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        acme = world.company(ACME)
        self._older(world)
        world.refuse("Acme", RuntimeError("cannot store that"))

        await world.connector.run_sync()

        assert len(world.notices) == 1
        assert world.employers(ANN) == [acme]

    @pytest.mark.parametrize("second", [("Contact", BEN), ("Lead", LEE)], ids=["two contacts", "a contact and a lead"])
    async def test_two_that_shared_a_person_are_two_people(self, world: _World, second: tuple[str, str]) -> None:
        kind, other = second
        world.contact(ANN, OFFICE, ACME)
        world.add(kind, other, "other@acme.example")
        await world.sync()
        shared, lost = world.person(ANN)["_key"], world.person(other)["_key"]
        self._older(world)
        world.org.rows[kind][other]["Email"] = OFFICE
        world.graph.delete_node(PEOPLE, lost)
        world.graph.edges[MEMBER_OF] = [e for e in world.graph.edges[MEMBER_OF] if e["_from"] != f"{PEOPLE}/{lost}"]
        # The last one read had the person: of two contacts, its link took the place of the first one's.
        edge = next(e for e in world.graph.edges[LINK[kind]] if e["externalId"] == other)
        world.graph.edges[LINK[kind]].remove(edge)
        world.graph.add_edge(LINK[kind], {**edge, "_to": f"{PEOPLE}/{shared}", "to_id": shared})
        assert world.person(other)["_key"] == shared

        await world.sync()

        assert world.person(ANN)["_key"] != world.person(other)["_key"]
        assert shared in (world.person(ANN)["_key"], world.person(other)["_key"])
        assert len(world._ends(CONTACT) + world._ends(LEAD)) == 2, "one link each"
        assert (world.person(ANN)["phone"], world.person(other)["phone"]) == (f"tel-{ANN}", f"tel-{other}")
        assert world.employers(ANN) == [world.company(ACME)]
        assert len(world.people()) == 2

    def _with_a_former_address(self, world: _World, kind: str, one: str, person: str = "former") -> None:
        """``one`` had another address before: that version gave it a second person and left the first one linked."""
        if world.graph.get_node(PEOPLE, person) is None:
            world.graph.upsert_node(PEOPLE, {"_key": person, "orgId": "org-1", "email": f"{person}@acme.example", "phone": f"tel-{one}"})
        world.graph.add_edge(LINK[kind], {"_from": f"{ORGS}/org-1", "_to": f"{PEOPLE}/{person}", "externalId": one})
        if kind == "Contact":
            world.graph.add_edge(MEMBER_OF, {"_from": f"{PEOPLE}/{person}", "_to": f"{ORGS}/{world.company(ACME)}"})

    @pytest.mark.parametrize(("kind", "one"), [("Contact", ANN), ("Lead", LEE)], ids=["Contact", "Lead"])
    async def test_one_that_changed_its_address_before_is_one_person(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, kind: str, one: str,
    ) -> None:
        monkeypatch.setattr("app.connectors.sources.salesforce.people_companies._PAGE", 1)
        world.add(kind, one, OFFICE)
        await world.sync()
        self._older(world)
        world.graph.upsert_node(PEOPLE, {"_key": "a-mail-correspondent", "orgId": "org-1", "email": "x@example.com"})
        self._with_a_former_address(world, kind, one)
        self._with_a_former_address(world, kind, one, "former-too")
        world.graph.add_edge(PERMISSION, {"_from": f"{PEOPLE}/former-too", "_to": f"{RECORDS}/a-document"})

        await world.sync()

        assert world._ends(LINK[kind]) == [world.person(one)["_key"]]
        assert world.person(one)["email"] == OFFICE
        assert {p["_key"] for p in world.people()} == {world.person(one)["_key"], "a-mail-correspondent", "former-too"}
        who_may_read = world.graph.get_node(PEOPLE, "former-too")
        assert (who_may_read["email"], "phone" in who_may_read) == ("former-too@acme.example", False)
        assert world._ends(MEMBER_OF, "_from") == ([world.person(one)["_key"]] if kind == "Contact" else [])

        world.stores.store.get_documents_paginated = AsyncMock(side_effect=AssertionError("once is enough"))
        world.org.edit(kind, one, Phone="a new one")
        await world.sync()

    @pytest.mark.parametrize(
        ("moved", "since"), [(("Contact", ANN), ("Lead", LEE)), (("Lead", LEE), ("Contact", ANN))],
        ids=["a contact's that a lead has now", "a lead's that a contact has now"],
    )
    async def test_its_former_address_is_that_of_the_one_who_has_it_now(
        self, world: _World, moved: tuple[str, str], since: tuple[str, str],
    ) -> None:
        world.add(*moved, OFFICE)
        world.add(*since, "former@acme.example")
        await world.sync()
        former = world.person(since[1])["_key"]
        self._older(world)
        self._with_a_former_address(world, *moved, former)

        await world.sync()

        assert (world.person(since[1])["_key"], world.person(since[1])["phone"]) == (former, f"tel-{since[1]}")
        assert len(world._ends(CONTACT) + world._ends(LEAD)) == len(world.people()) == 2, "one link each"
        assert world.employers(ANN) == [world.company(ACME)]
        assert world._ends(MEMBER_OF, "_from") == [world.person(ANN)["_key"]], "a lead is at no company"

    @pytest.mark.parametrize(("kind", "moved", "since"), [("Contact", ANN, BEN), ("Lead", LEE, LIA)], ids=["Contact", "Lead"])
    async def test_a_former_address_is_free_for_the_one_who_has_it_now(
        self, world: _World, kind: str, moved: str, since: str,
    ) -> None:
        """Somebody new in Salesforce."""
        world.add(kind, moved, OFFICE)
        await world.sync()
        self._older(world)
        self._with_a_former_address(world, kind, moved)
        world.add(kind, since, "former@acme.example")

        await world.sync()

        assert (world.person(moved)["email"], world.person(since)["email"]) == (OFFICE, "former@acme.example")
        assert len(world.people()) == 2

    async def test_one_that_salesforce_does_not_show_stays(self, world: _World) -> None:
        """It may be hidden from the connected user, or another connector's."""
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        self._older(world)
        self._with_a_former_address(world, "Contact", CAL, "unseen")
        before = dict(world.graph.get_node(PEOPLE, "unseen"))

        await world.sync()

        assert world.graph.get_node(PEOPLE, "unseen") == before
        assert world._ends(CONTACT, externalId=CAL) == ["unseen"]
        assert world._ends(MEMBER_OF, _from=f"{PEOPLE}/unseen") == [world.company(ACME)]


class TestOthersWithTheSameNamesAndAddresses:
    @pytest.mark.parametrize("org_id", ["org-1", "org-2"], ids=["another connector", "another organisation"])
    async def test_nothing_is_joined_with_theirs(self, world: _World, org_id: str) -> None:
        """Both connected to the same Salesforce: the ids are the same too."""
        world.contact(ANN, OFFICE, ACME)
        world.lead(LEE, "lee@acme.example")
        theirs = _World(world.org, beside=world, connector_id="salesforce-2", org_id=org_id)
        await theirs.sync()

        def stored(one: _World) -> tuple[Any, ...]:
            return copy.deepcopy((one.person(ANN), one.person(LEE), one.employers(ANN), one.company(ACME), one.company(GLOBEX),
                                  one.deal_at(DEAL), one.deal_at(OFFER)))

        before = stored(theirs)
        await world.sync()
        world.org.edit("Account", ACME)
        world.org.edit("Contact", ANN)
        world.org.edit("Lead", LEE)
        world.org.edit("Opportunity", DEAL)
        await world.sync()

        assert stored(theirs) == before
        mine = stored(world)
        assert {p["_key"] for p in mine[:2]}.isdisjoint(p["_key"] for p in before[:2])
        assert {mine[3], mine[4]}.isdisjoint(before[3:5])
        assert (mine[2], mine[5], mine[6]) == ([mine[3]], [mine[3]], [mine[4]])
        assert mine[0].get("email") == (OFFICE if org_id == "org-2" else None), "one person for an address in each organisation"

        await theirs.sync()
        assert theirs.company(ACME) == before[3]
        assert stored(world) == mine

    async def test_nor_while_both_read_their_accounts_at_the_same_time(self, world: _World) -> None:
        """Each its own Salesforce, with accounts of the same names."""
        theirs = _World(beside=world, connector_id="salesforce-2")
        mine, others = [[f"001{prefix}{n:011d}AAA" for n in range(8)] for prefix in "12"]
        for one, accounts, name in ((world, mine, "ann"), (theirs, others, "zoe")):
            one.org.page = 2
            for n, account in enumerate(accounts):
                one.account(account, f"Company {n}", f"006{account[3:]}")
                one.contact(f"003{account[3:]}", f"{name}-{n}@acme.example", account)
        pages: list[str] = []
        for one, place in ((world, world.connector._sync_accounts), (theirs, theirs.connector._sync_accounts)):
            async def noted(account_pages: AsyncIterator[list[Any]], one: _World = one, place: Any = place) -> set[str]:  # noqa: ANN401
                async def each() -> AsyncIterator[list[Any]]:
                    async for page in account_pages:
                        pages.append(one.connector_id)
                        yield page
                return await place(each())
            one.connector._sync_accounts = noted

        await asyncio.gather(world.sync(), theirs.sync())

        assert pages[:6] == ["salesforce-1", "salesforce-2"] * 3, "they took turns"
        for one, accounts in ((world, mine), (theirs, others)):
            at = {account: one.company(account) for account in accounts}
            assert {account: one.deal_at(f"006{account[3:]}") for account in accounts} == {a: [c] for a, c in at.items()}
            assert {account: one.employers(f"003{account[3:]}") for account in accounts} == {a: [c] for a, c in at.items()}
        assert {world.company(a) for a in mine}.isdisjoint(theirs.company(a) for a in others)

    async def test_a_contact_is_not_linked_to_a_company_that_only_they_have(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        theirs = _World(world.org, beside=world, connector_id="salesforce-2")
        await theirs.sync()
        world.refuse("Acme", RuntimeError("cannot store that"))

        await world.connector.run_sync()

        assert len(world.notices) == 1
        assert world.employers(ANN) == []
        assert theirs.employers(ANN) == [theirs.company(ACME)]

    @pytest.mark.parametrize("joined", [False, True], ids=["never joined", "joined by the version before"])
    async def test_a_person_another_source_stored_keeps_their_name(self, world: _World, joined: bool) -> None:
        """People pick an author by it."""
        author = {"_key": "author", "orgId": "org-1", "email": OFFICE, "fullName": "Ann One", "sourceKey": "jira-1:557058",
                  "updatedAtTimestamp": 5}
        world.graph.upsert_node(PEOPLE, dict(author))
        world.contact(ANN, OFFICE, ACME)
        world.lead(LEE, OFFICE)
        for link, row_id in ((CONTACT, ANN), (LEAD, LEE)) if joined else ():
            world.graph.add_edge(link, {"_from": f"{ORGS}/org-1", "_to": f"{PEOPLE}/author", "externalId": row_id})

        await world.sync()

        assert world.graph.get_node(PEOPLE, "author") == {**author, "id": "author"}
        assert "author" not in world._ends(CONTACT) + world._ends(LEAD)
        assert len({"author", world.person(ANN)["_key"], world.person(LEE)["_key"]}) == 3
        assert world.employers(ANN) == [world.company(ACME)]

    async def test_so_does_one_a_contact_stored(self, world: _World) -> None:
        """Another source finds them by the address and adds the name."""
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        world.person(ANN)["fullName"] = "Ann One"

        world.org.edit("Contact", ANN, Phone="a new one")
        await world.sync()

        assert (world.person(ANN)["fullName"], world.person(ANN)["phone"]) == ("Ann One", "a new one")

    @pytest.mark.parametrize("gone", [True, False], ids=["is gone", "is still being deleted"])
    async def test_a_new_connector_takes_over_what_a_deleted_one_left(self, world: _World, gone: bool) -> None:
        """The same Salesforce connected again: what somebody still uses was kept. The app of one that is being deleted goes
        last, after its records and record groups."""
        world.contact(ANN, OFFICE, ACME)
        world.lead(LEE, "lee@acme.example")
        await world.sync()
        ann, lee, acme, globex = world.person(ANN)["_key"], world.person(LEE)["_key"], world.company(ACME), world.company(GLOBEX)
        world.graph.add_edge(ENTITY_RELATIONS, {"_from": f"{RECORDS}/a-document", "_to": f"{ORGS}/{acme}", "edgeType": "MENTIONS"})

        async def delete_the_old_one() -> None:
            world.graph.delete_node(APPS, world.connector_id)
            for group in [key for key, g in world.graph.collections[GROUPS].items() if g["connectorId"] == world.connector_id]:
                await world.stores.graph_provider.delete_nodes_and_edges([group], GROUPS)

        world.graph.get_node(APPS, world.connector_id)["status"] = "DELETING"
        if gone:
            await delete_the_old_one()

        again = _World(world.org, beside=world, connector_id="salesforce-2")
        for finished in (False, True):
            await again.sync()

            assert (again.person(ANN)["_key"], again.person(LEE)["_key"]) == (ann, lee)
            assert (again.company(ACME), again.company(GLOBEX)) == (acme, globex)
            assert again.person(ANN)["sourceKey"] == f"salesforce-2:{ANN}"
            assert (again.person(ANN)["email"], again.employers(ANN)) == (OFFICE, [acme])
            assert (again.deal_at(DEAL), again.deal_at(OFFER)) == ([acme], [globex])
            assert (len(again.people()), sorted(again.companies().values())) == (2, ["Acme", "Globex"])
            if not finished and not gone:
                await delete_the_old_one()


class TestWhatTheStoreRefuses:
    SCHEMA = SchemaValidationError("people", "a field of it is not as it should be")
    ODD = RuntimeError(f"cannot store the value of {OFFICE}")
    OUTAGE = ConnectionError("the store went away")
    KINDS = ("Account", "Contact", "Lead")

    @staticmethod
    def _three(world: _World) -> None:
        world.account(INITECH, INITECH)
        for contact in (ANN, BEN, CAL):
            world.contact(contact, f"{contact}@acme.example", ACME)
        for lead in (LEE, LIA, LOU):
            world.lead(lead, f"{lead}@acme.example")

    def _stored(self, world: _World, kind: str) -> set[str]:
        if kind == "Account":
            return {a for a in (ACME, GLOBEX, INITECH) if self._has_company(world, a)}
        return {row_id for row_id in ((ANN, BEN, CAL) if kind == "Contact" else (LEE, LIA, LOU)) if world.person(row_id)}

    @staticmethod
    def _has_company(world: _World, account: str) -> bool:
        return bool(world._ends(DEAL_OF, _from=f"{GROUPS}/{world.group(account)}"))

    @pytest.mark.parametrize("error", [SCHEMA, ODD], ids=["against the schema", "for an odd reason"])
    @pytest.mark.parametrize(("kind", "refused"), zip(KINDS, (INITECH, BEN, LIA)), ids=KINDS)
    async def test_one_row_holds_up_nothing_else(
        self, world: _World, kind: str, refused: str, error: Exception, caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._three(world)
        world.refuse(refused, error)

        with caplog.at_level(logging.DEBUG):
            await world.connector.run_sync()

        told, = world.notices
        assert "1 Salesforce record(s) could not be read and were skipped" in told
        assert OFFICE not in told
        assert_not_logged(caplog.records, OFFICE)
        for other in self.KINDS:
            assert len(self._stored(world, other)) == (2 if other == kind else 3), other
        assert refused not in self._stored(world, kind)
        assert [world.trash.where(deal) for deal in (DEAL, OFFER)] == [LIVE, LIVE], "the steps after it ran"

        world.refuse("nobody", error)
        await world.sync()

        assert refused in self._stored(world, kind), "read again though it did not change"

    async def test_the_contacts_of_an_account_that_came_later_are_linked_by_a_full_sync(self, world: _World) -> None:
        """Nobody edited them since."""
        world.contact(ANN, OFFICE, ACME)
        world.refuse("Acme", self.ODD)
        await world.connector.run_sync()
        assert len(world.notices) == 1
        assert world.employers(ANN) == []
        world.refuse("nobody", self.ODD)
        await world.sync()

        world.graph.sync_points.clear()
        await world.sync()

        assert world.employers(ANN) == [world.company(ACME)]
        assert world.deal_at(DEAL) == [world.company(ACME)]

    async def test_nor_when_it_is_all_that_changed(self, world: _World) -> None:
        world.contact(ANN, OFFICE, ACME)
        await world.sync()
        world.refuse(ANN, self.ODD)
        world.org.edit("Contact", ANN, Phone="a new one")
        world.org.edit("Opportunity", DEAL, Name="A deal signed meanwhile")

        await world.connector.run_sync()

        assert len(world.notices) == 1
        assert world.person(ANN)["phone"] == f"tel-{ANN}"
        assert world.trash.row(DEAL)["recordName"] == "A deal signed meanwhile"

    @pytest.mark.parametrize("kind", KINDS)
    async def test_a_store_that_does_not_answer_still_stops_the_sync(self, world: _World, kind: str) -> None:
        self._three(world)
        world.refuse({"Account": INITECH, "Contact": BEN, "Lead": LIA}[kind], self.OUTAGE)

        with pytest.raises(ConnectionError):
            await world.connector.run_sync()

        assert world.trash.where(DEAL) is None
        world.refuse("nobody", self.OUTAGE)
        world.connector._notify.reset_mock()
        await world.sync()
        assert [len(self._stored(world, each)) for each in self.KINDS] == [3, 3, 3]

    async def test_a_look_up_that_fails_stops_it_whatever_the_store_says(self, world: _World) -> None:
        """No row is to blame for it, and it is not tried again for a part of the page."""
        self._three(world)
        odd = RuntimeError("cannot answer that")
        looked_up: list[str] = []

        async def look_up(collection: str, *_: object, **__: object) -> list[dict[str, Any]]:
            looked_up.append(collection)
            raise odd

        world.stores.store.get_nodes_by_field_in = staticmethod(look_up)

        with pytest.raises(RuntimeError) as raised:
            await world.connector.run_sync()

        assert raised.value is odd
        assert looked_up.count(PEOPLE) == 1
        assert not any("skipped" in told for told in world.notices)
        assert [len(self._stored(world, kind)) for kind in self.KINDS] == [3, 0, 0], "the contacts are looked up first"


class TestAStoreThatTakesItsTime:
    """A page has up to 2,000 rows, and a row takes several calls."""

    @pytest.fixture(autouse=True)
    def _nobody_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(graph_data_store, "_timeout_delay", lambda: 0.0)

    @staticmethod
    async def _stored_by_the_version_before(world: _World, kind: str, count: int = 200) -> dict[str, Any]:
        """So many more of the kind. Returns what is to be stored in the end."""
        for n in range(count):
            row_id = f"{ {'Account': '001', 'Contact': '003', 'Lead': '00Q'}[kind]}{n + 100:012d}AAA"
            world.account(row_id, f"Company {n}") if kind == "Account" else world.add(kind, row_id, f"person-{n}@acme.example")
        await world.sync()
        stored = world.everything()
        TestWhatTheVersionBeforeStored._older(world)
        return stored

    @pytest.mark.parametrize("kind", ["Contact", "Lead"])
    async def test_what_the_version_before_stored_is_taken_over(self, world: _World, kind: str) -> None:
        stored = await self._stored_by_the_version_before(world, kind)
        world.stores.seconds = 0.15

        await world.sync()

        assert world.everything() == stored
        assert world.stores.timed_out == 0
        assert world.stores.most_calls < 650, "those of 100 rows, not of the page"

    async def test_a_part_of_the_page_that_takes_too_long_is_saved_in_halves(self, world: _World) -> None:
        stored = await self._stored_by_the_version_before(world, "Account")
        world.stores.seconds = 0.2

        await world.sync()

        assert world.everything() == stored
        assert world.stores.timed_out == 1, "the parts after it are as small"
        assert world.stores.calls["get_all_orgs"] == 1, "the list of all companies is read once for a page"

    async def test_one_that_stays_too_slow_still_stops_the_sync(self, world: _World) -> None:
        """A sync may write again twice, and no row is to blame."""
        stored = await self._stored_by_the_version_before(world, "Contact")
        world.stores.seconds = 4

        with pytest.raises(Neo4jError):
            await world.run()

        assert world.stores.timed_out == 3
        assert not any("skipped" in told for told in world.notices)

        world.stores.seconds = 0
        await world.sync()
        assert world.everything() == stored


async def test_a_page_that_lost_to_another_writer_is_written_again(world: _World) -> None:
    world.contact(ANN, OFFICE, ACME)
    world.contact(BEN, OFFICE, GLOBEX)
    world.stores.conflicts = 1000
    await world.sync()
    acme, globex, ann, ben = world.company(ACME), world.company(GLOBEX), world.person(ANN)["_key"], world.person(BEN)["_key"]
    assert len(world.companies()) == len(world.people()) == 2

    world.org.edit("Account", ACME, Name="Globex")
    world.org.edit("Contact", BEN, Email="ben@globex.example")
    await world.sync()

    assert world.stores.conflicts < 1000
    assert (world.company(ACME), world.company(GLOBEX)) == (acme, globex)
    assert world.person(ANN)["_key"] == ann
    assert (world.person(BEN)["_key"], world.person(BEN)["email"]) == (ben, "ben@globex.example")
    assert (world.employers(ANN), world.employers(BEN)) == ([acme], [globex])


async def test_a_sync_asks_salesforce_no_more_than_once_for_each(world: _World) -> None:
    """Once for the ids of the accounts that changed, and once for the accounts when there are any."""
    world.contact(ANN, OFFICE, ACME)
    world.lead(LEE, OFFICE)
    await world.sync()
    first = world.org.times_asked()
    assert [first[kind] for kind in ("Account", "Contact", "Lead")] == [1, 1, 1]

    await world.sync()
    quiet = world.org.times_asked()
    assert [quiet[kind] for kind in ("Account", "Contact", "Lead")] == [1, 1, 1]

    world.org.edit("Account", ACME)
    world.org.edit("Contact", ANN)
    await world.sync()
    busy = world.org.times_asked()
    assert [busy[kind] for kind in ("Account", "Contact", "Lead")] == [2, 1, 1]
