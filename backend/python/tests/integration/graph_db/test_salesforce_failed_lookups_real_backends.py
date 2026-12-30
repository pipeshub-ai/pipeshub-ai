"""Salesforce on real Neo4j, ArangoDB and PostgreSQL: a lookup that fails once opens no file, and closes none for good.

The stores do not fail alike: a lookup of nodes answers with nothing on Neo4j and ArangoDB unless the caller asks for the
error, and raises on PostgreSQL; one of edges is quiet on all three. The connector, the processor and the graph are real.
Salesforce is in memory. The failure is made below the provider's own handling, so the connector gets what it answers then,
and who reads a file is the product's own access check.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, and PG_CORE_URL with PG_POOLER=none
(scripts/prepare_pg_test_db.sh); a store that is not configured is skipped.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.models.entities import AppUser, RecordGroup, RecordGroupType
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.sources.test_salesforce_field_security import _OrgWithRights
from tests.unit.connectors.sources.test_salesforce_files_follow_their_record import (
    ACME,
    FILES,
    _World,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "salesforce_lookups_it"
API = "59.0"
logger = logging.getLogger("salesforce-lookups-it")
# Where each provider sends a query.
SENDS = {"neo4j": ("client", "execute_query"), "arango": ("http_client", "execute_aql"), "postgres": (None, "_q")}


@dataclass
class _Env:
    """A deal with a file in "Unlinked Deals", which everybody reads. Ana reads the deal and Bo the account it gets; Cy
    neither."""

    store: str
    graph: IGraphDBProvider
    processor: DataSourceEntitiesProcessor
    connector_id: str
    world: _World = field(default_factory=_World)
    people: dict[str, str] = field(default_factory=dict)      # name -> PipesHub user id

    def another_connector(self) -> SalesforceConnector:
        """The connector as one process holds it."""
        settings = InMemoryConfigService()
        # One without saved settings does not sync.
        settings.values[f"/services/connectors/{self.connector_id}/config"] = {"auth": {}}
        connector = SalesforceConnector(
            logger=logger, data_entities_processor=self.processor, data_store_provider=GraphDataStore(logger, self.graph),
            config_service=settings, connector_id=self.connector_id,
        )
        connector.data_source, connector.salesforce_instance_url = self.world.org, "https://acme.my.salesforce.com"
        connector._get_api_version = AsyncMock(return_value=API)
        for name in (
            "_reinitialize_token_if_needed", "_notify", "_sync_user_list", "_sync_roles", "_sync_user_groups", "_sync_contacts",
            "_sync_leads", "_sync_products", "_sync_sold_in_edges", "_sync_permissions_edges", "_sync_accounts",
        ):
            setattr(connector, name, AsyncMock(return_value=set()))
        connector._field_rights = AsyncMock(return_value=(frozenset(), frozenset()))
        return connector

    async def record_id(self, external_id: str) -> str:
        return (await self.processor.get_record_by_external_id(self.connector_id, external_id, raise_on_error=True)).id

    async def readers(self, external_id: str) -> set[str]:
        record_id = await self.record_id(external_id)
        return {name for name, user_id in self.people.items()
                if record_id in await self.graph.filter_accessible_record_ids([record_id], user_id, self.processor.org_id)}

    @contextlib.contextmanager
    def lookup_fails(self, inside: str, name: str, *, by: str = "", nth: int = 1) -> Iterator[list[str]]:
        """The ``nth`` call of the provider's ``name`` made inside the connector's ``inside`` loses its connection. ``by``:
        of those that look by this field."""
        connector, provider = self.world.connector, getattr(self.graph, "_p", self.graph)
        asks, lookup = getattr(connector, inside), getattr(provider, name)
        holder, sends = SENDS[self.store]
        client = getattr(provider, holder) if holder else provider
        depth, calls, failed = 0, 0, []

        async def asked(*args: object, **kwargs: object) -> object:
            nonlocal depth
            depth += 1
            try:
                return await asks(*args, **kwargs)
            finally:
                depth -= 1

        async def looked_up(*args: object, **kwargs: object) -> object:
            nonlocal calls
            counts = bool(depth) and (not by or by in args)
            calls += counts
            if not counts or calls != nth:
                return await lookup(*args, **kwargs)
            failed.append(name)
            with pytest.MonkeyPatch.context() as m:
                m.setattr(client, sends, AsyncMock(side_effect=ConnectionError("the store went away")))
                return await lookup(*args, **kwargs)

        with pytest.MonkeyPatch.context() as m:
            m.setattr(connector, inside, asked)
            m.setattr(provider, name, looked_up)
            yield failed

    async def sync_that_ends_somehow(self) -> None:
        """A normal sync that Salesforce lets see no file."""
        self.world.org.refused = {FILES}
        with contextlib.suppress(Exception):
            await self.world.connector.run_sync()
        self.world.org.refused = set()


@contextlib.asynccontextmanager
async def _store(name: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    if name == "postgres":
        async with connect_postgres(logger) as (graph, _, org_id):
            yield graph, org_id
        return
    try:
        graph = await (connect_neo4j(logger, monkeypatch) if name == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(name, exc)
    try:
        yield graph, uuid.uuid4().hex[:24]
    finally:
        await graph.disconnect()


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    async with _store(request.param, monkeypatch) as (graph, org_id):
        run, now = uuid.uuid4().hex[:10], get_epoch_timestamp_in_ms()
        connector_id = f"salesforce-{run}"
        stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        await graph.batch_upsert_nodes([{"id": org_id, "name": "Acme", "accountType": "individual", "isActive": True, **stamps}],
                                       collection=CollectionNames.ORGS.value)
        await graph.batch_upsert_nodes(
            [{"id": connector_id, "orgId": org_id, "name": "Salesforce", "type": "Salesforce", "appGroup": "Salesforce",
              "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True, "authType": "OAUTH",
              "createdBy": "it-admin", **stamps}], collection=CollectionNames.APPS.value)
        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id, processor.messaging_producer = org_id, AsyncMock()
        processor.messaging_producer.send_messages.side_effect = lambda _topic, messages, **_: [True] * len(messages)
        environment = _Env(request.param, graph, processor, connector_id)
        for name in ("ana", "bo", "cy"):
            key, email, environment.people[name] = f"{run}-{name}", f"{name}-{run}@example.com", f"user-{run}-{name}"
            await graph.batch_upsert_nodes(
                [{"id": key, "userId": environment.people[name], "orgId": org_id, "email": email, "fullName": name, "isActive": True,
                  **stamps}], collection=CollectionNames.USERS.value)
            await graph.batch_create_edges(
                [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org_id, "entityType": "ORGANIZATION",
                  "to_collection": CollectionNames.ORGS.value, **stamps}], collection=CollectionNames.BELONGS_TO.value)
        await processor.on_new_app_users([
            AppUser(app_name=Connectors.SALESFORCE, connector_id=connector_id, source_user_id=name, full_name=name,
                    email=f"{name}-{run}@example.com") for name in environment.people])

        def reads(name: str) -> Permission:
            return Permission(email=f"{name}-{run}@example.com", type=PermissionType.READ, entity_type=EntityType.USER)

        world = environment.world
        world.connector = environment.another_connector()
        await world.sync()
        await processor.on_new_record_groups([(RecordGroup(
            name="Acme", external_group_id=ACME, group_type=RecordGroupType.SALESFORCE_ORG, connector_name=Connectors.SALESFORCE,
            connector_id=connector_id), [reads("bo")])])
        deal = await processor.get_typed_record_by_external_id(connector_id, DEAL, raise_on_error=True)
        deal.inherit_permissions = False
        await processor.on_updated_record_permissions(deal, [reads("ana")])
        assert await environment.readers(world.item) == await environment.readers(DEAL) == {"ana"}
        yield environment


@pytest.mark.parametrize(("inside", "lookup", "by", "nth"), [
    ("_sync_opportunities", "get_nodes_by_field_in", "externalRecordId", 1),
    ("_takes_access_from_record", "get_edges_from_node", "", 1),
    ("_takes_access_from_record", "get_edges_from_node", "", 2),
], ids=["whether the deal is stored", "whether the file is private, before the deal moves", "the same, after it moved"])
async def test_a_file_moves_with_its_deal_though_a_lookup_fails(env: _Env, inside: str, lookup: str, by: str, nth: int) -> None:
    world = env.world
    world.put_under(ACME, "Opportunity", DEAL)
    with env.lookup_fails(inside, lookup, by=by, nth=nth) as failed:
        await env.sync_that_ends_somehow()
    assert failed == [lookup]
    assert await env.readers(world.item) <= {"ana"}, "never open to all who read the group it is in"

    await world.sync_without(FILES)

    assert await env.readers(world.item) == {"ana"}


async def test_a_file_keeps_its_readers_when_it_is_indexed_again(env: _Env) -> None:
    file = await env.processor.get_record_by_external_id(env.connector_id, env.world.item)
    with env.lookup_fails("_takes_access_from_record", "get_edges_from_node") as failed, contextlib.suppress(ConnectionError):
        await env.world.connector.reindex_records([file])
    assert failed

    assert await env.readers(env.world.item) == {"ana"}


async def test_files_an_earlier_version_left_open_close_though_the_first_look_failed(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """The earlier version moved the deal alone, long ago: no sync owes its files."""
    world, connector = env.world, env.world.connector

    async def the_deal_alone(record: Any, _stored: dict[str, Any]) -> None:  # noqa: ANN401
        await env.processor.on_record_content_update(record)

    world.put_under(ACME, "Opportunity", DEAL)
    with monkeypatch.context() as m:
        m.setattr(connector, "_write_with_its_files", the_deal_alone)
        await env.sync_that_ends_somehow()
    await connector.records_sync_point.update_sync_point("files_layout", {"withRecords": None})
    await connector.records_sync_point.update_sync_point("owed_parent_backfill", {"ContentVersion": None})
    assert await env.readers(world.item) == {"ana", "bo", "cy"}

    with env.lookup_fails("_file_with_their_records", "get_nodes_by_field_in", by="externalRecordId") as failed:
        await env.sync_that_ends_somehow()
    assert failed
    await world.sync_without(FILES)

    assert await env.readers(world.item) == {"ana"}


async def test_every_process_leaves_out_what_the_last_sync_found_hidden(env: _Env) -> None:
    syncs, serves = env.another_connector(), env.another_connector()
    org = _OrgWithRights()
    for connector in (syncs, serves):
        connector.data_source = org
        del connector._field_rights
    org.hide("Opportunity.Description")
    await syncs._since(API, "Opportunity", {})
    org.refused = {"PermissionSetAssignment": (503, "SERVER_UNAVAILABLE")}
    assert await serves._hidden_fields(API, "Opportunity") == {"opportunity.description"}

    await env.graph.delete_sync_points_by_connector_id(connector_id=env.connector_id)
    assert await serves._hidden_fields(API, "Opportunity") == {"opportunity.description"}, "a full sync keeps it"

    org.refused, syncs._field_security = {}, None
    org.show("Opportunity.Description")
    await syncs._since(API, "Opportunity", {})
    org.refused = {"PermissionSetAssignment": (503, "SERVER_UNAVAILABLE")}
    assert await serves._hidden_fields(API, "Opportunity") == frozenset(), "that nothing is hidden is an answer too"
