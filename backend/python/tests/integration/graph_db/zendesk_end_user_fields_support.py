"""One driver for "a Zendesk requester reads nothing Zendesk hides from them", on every graph store.

A ticket's requester is a PipesHub user granted READ by email; an agent filed the ticket for them. The ticket is first
stored the way the connector stored it before ticket model 3 (tags as labels, the agent-only status label, the assignee
and the submitting agent with their names, emails, id and edges, its folder, named after the agent group, open to a
group of the ticket's customers), and its values projected. Then the connector rewrites the folder and re-reads the ticket once, unchanged at
Zendesk, as a model refresh does, through the production processor; only the Zendesk API is faked. The checks read back
everything the requester can reach: the tickets document, the record's projected values, the person edges, the model
context built from the store, and the folder.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityRelations,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.zendesk.connector import ZendeskConnector
from app.events.processor import convert_record_dict_to_record
from app.models.entities import (
    AppUser,
    AppUserGroup,
    Priority,
    RecordGroup,
    RecordGroupType,
    TicketRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.modules.record_metadata import projection as proj
from app.modules.record_metadata.projection import ScopeUnionCache
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger("zendesk-end-user-fields-it")

DOMAIN = "zendesk-fields-it.example"
GROUP_ID = 7
TICKET_ID = 301
TAGS = ["vip_customer", "churn_risk"]
AGENT_LABEL = "Escalated to tier 3"
END_USER_LABEL = "In progress"
AGENT_NAME = "Agent Smith"
AGENT_GROUP_NAME = "Tier 3 escalations"
HIDDEN_PROJECTED = {"labels", "assignee", "assigneeEmail", "creatorName", "creatorEmail"}
COMMENTS = ({"id": 1, "public": True, "body": "Laptop will not boot", "attachments": []},)


@dataclass
class World:
    graph: IGraphDBProvider
    connector: ZendeskConnector
    org_id: str
    users: dict[str, dict]

    @property
    def connector_id(self) -> str:
        return self.connector.connector_id


def _user(run: str, name: str, org_id: str) -> dict:
    now = get_epoch_timestamp_in_ms()
    return {
        "id": f"{run}-{name}-key", "userId": f"{run}-{name}", "orgId": org_id, "email": f"{name}-{run}@{DOMAIN}",
        "fullName": name, "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now,
    }


def _connector(processor: DataSourceEntitiesProcessor, graph: IGraphDBProvider, connector_id: str) -> ZendeskConnector:
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={
        "auth": {"authType": "OAUTH", "subdomain": "acme"}, "credentials": {"access_token": "tok"},
    })
    with patch("app.connectors.sources.zendesk.connector.ZendeskApp"):
        connector = ZendeskConnector(
            logger=logger, data_entities_processor=processor, data_store_provider=GraphDataStore(logger, graph),
            config_service=config_service, connector_id=connector_id, scope="team", created_by="it",
        )
    connector.external_client = MagicMock()
    connector.external_client.get_subdomain.return_value = "acme"
    connector.data_source = MagicMock()
    connector._rebuild_ticket_edges = False
    connector._fetch_public_comments = AsyncMock(return_value=list(COMMENTS))
    connector._sync_ticket_attachments = AsyncMock()
    return connector


async def build_world(graph: IGraphDBProvider, *, with_org_node: bool, org_id: str | None = None) -> World:
    run = uuid.uuid4().hex[:10]
    org_id, connector_id = org_id or f"org-zdf-{run}", f"zendesk-fields-{run}"
    users = {name: _user(run, name, org_id) for name in ("agent", "requester")}
    now = get_epoch_timestamp_in_ms()
    if with_org_node:
        await graph.batch_upsert_nodes(
            [{"_key": org_id, "accountType": "enterprise", "isActive": True, "name": "Org",
              "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.ORGS.value,
        )
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Zendesk", "type": Connectors.ZENDESK.value,
          "appGroup": "Zendesk", "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value,
    )
    assert await graph.batch_upsert_nodes(list(users.values()), collection=CollectionNames.USERS.value)
    assert await graph.batch_create_edges(
        [{"from_id": user["id"], "from_collection": CollectionNames.USERS.value, "to_id": connector_id,
          "to_collection": CollectionNames.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": now,
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for user in users.values()],
        collection=CollectionNames.USER_APP_RELATION.value,
    )
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org_id
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)
    connector = _connector(processor, graph, connector_id)
    connector._group_id_to_data = {str(GROUP_ID): {"id": GROUP_ID, "name": AGENT_GROUP_NAME}}
    connector._user_id_to_data = {"1": {"id": 1, "role": "agent", "email": users["agent"]["email"], "name": AGENT_NAME}}
    connector._user_id_to_app_user = {"1": AppUser(
        app_name=Connectors.ZENDESK, connector_id=connector_id, source_user_id="1", email=users["agent"]["email"],
        full_name=AGENT_NAME, org_id=org_id,
    )}
    # An end user is never exported: the ticket page that names them carries them.
    connector._sideloaded_users["2"] = {
        "id": 2, "role": "end-user", "email": users["requester"]["email"], "name": "requester",
    }
    connector._custom_status_labels = {"501": END_USER_LABEL}
    return World(graph, connector, org_id, users)


def _ticket() -> dict[str, Any]:
    return {
        "id": TICKET_ID, "subject": "Laptop will not boot", "status": "open", "custom_status_id": 501,
        "group_id": GROUP_ID, "requester_id": 2, "submitter_id": 1, "assignee_id": 1, "tags": TAGS,
        "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-02T00:00:00Z",
    }


class _BuiltinOnly:
    async def get(self, *_a: object, **_k: object) -> None:  # pragma: no cover - a ticket scope reads no registry
        raise AssertionError("a built-in scope reads no registry")


async def _project(world: World, record_id: str) -> proj.Projection:
    doc = await world.graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
    return await proj.project_properties(
        graph=world.graph, registry=_BuiltinOnly(), cache=ScopeUnionCache(), record=convert_record_dict_to_record(doc),
        record_doc=doc, logger=logger, enabled=lambda: True,
    )


def _folder() -> tuple[RecordGroup, list[Permission]]:
    return RecordGroup(
        org_id="", name=AGENT_GROUP_NAME, external_group_id=f"group_{GROUP_ID}", connector_name=Connectors.ZENDESK,
        connector_id="", group_type=RecordGroupType.PROJECT,
    ), [Permission(external_id=f"group_{GROUP_ID}", type=PermissionType.READ, entity_type=EntityType.GROUP)]


async def _write_folders(world: World, folders: list[tuple[RecordGroup, list[Permission]]]) -> None:
    for folder, _ in folders:
        folder.org_id, folder.connector_id = world.org_id, world.connector_id
    await world.connector.data_entities_processor.on_new_record_groups(folders)


async def store_as_the_older_connector(world: World, agent_email: str, *, priority: Priority | None = None) -> str:
    """The ticket and its folder as the connector stored them before model 3, the ticket indexed and projected;
    ``priority`` is what it stored for the ticket's priority, when given. Returns the record id."""
    processor = world.connector.data_entities_processor
    customers = AppUserGroup(
        app_name=Connectors.ZENDESK, connector_id=world.connector_id, source_user_group_id=f"customers_group_{GROUP_ID}",
        name=f"Zendesk: customers of {AGENT_GROUP_NAME}", org_id=world.org_id,
    )
    requester = AppUser(
        app_name=Connectors.ZENDESK, connector_id=world.connector_id, source_user_id="2",
        email=world.users["requester"]["email"], full_name="requester", org_id=world.org_id,
    )
    await processor.on_new_user_groups([(customers, [requester])], replace_members=False)
    folder, staff = _folder()
    await _write_folders(world, [(folder, [
        *staff, Permission(external_id=customers.source_user_group_id, type=PermissionType.READ, entity_type=EntityType.GROUP),
    ])])
    record, permissions = await world.connector._ticket_to_record(_ticket(), comments=list(COMMENTS))
    record.labels = list(TAGS)
    record.source_status = AGENT_LABEL
    record.assignee, record.assignee_email, record.assignee_source_id = AGENT_NAME, agent_email, ["1"]
    record.creator_name, record.creator_email = AGENT_NAME, agent_email
    if priority is not None:
        record.priority = priority
    await processor.on_new_records([(record, permissions)])
    stored = await world.connector.data_entities_processor.get_record_by_external_id(
        connector_id=world.connector_id, external_record_id=str(TICKET_ID)
    )
    # Search returns indexed records only; this stands in for indexing.
    await world.graph.update_node(
        stored.id, CollectionNames.RECORDS.value,
        {"indexingStatus": ProgressStatus.COMPLETED.value, "virtualRecordId": f"vr-{stored.id}"},
    )
    assert (await _project(world, stored.id)).status == proj.WRITTEN
    return stored.id


async def refresh(world: World) -> None:
    """A sync after the upgrade: the folders written as every sync writes them, then every ticket re-read once,
    unchanged at Zendesk, as the model refresh does."""
    await _write_folders(world, await world.connector._prepare_ticket_folders([_folder()]))
    world.connector._refresh_ticket_grants = True
    world.connector._clear_ticket_projections = True
    stored, _, failed = await world.connector._process_ticket_batch([_ticket()])
    assert (stored, failed) == (1, [])


async def requester_can_read(world: World, record_id: str) -> bool:
    reachable = await world.graph.get_accessible_virtual_record_ids(
        world.users["requester"]["userId"], world.org_id, raise_on_error=True
    )
    return f"vr-{record_id}" in reachable


async def requester_opens_the_folder(world: World) -> bool:
    folder = await world.connector.data_entities_processor.get_record_group_by_external_id(
        world.connector_id, f"group_{GROUP_ID}"
    )
    assert folder is not None
    return await world.graph.get_knowledge_hub_node_access(
        folder.id, world.users["requester"]["id"], world.org_id, folder_mime_types=[]
    ) is not None


async def what_the_requester_reaches(world: World, record_id: str) -> dict[str, Any]:
    graph = world.graph
    record_doc = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
    ticket_doc = await graph.get_document(record_id, CollectionNames.TICKETS.value, raise_on_error=True)
    edges = await graph.get_edges_from_node(
        f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.ENTITY_RELATIONS.value, raise_on_error=True
    )
    return {
        "ticket": ticket_doc,
        "projected": {name: proj_value(record_doc, name) for name in proj.existing_names(record_doc)},
        "edge_types": sorted(e.get("edgeType") or e.get("relationshipType") or "" for e in edges),
        "context": TicketRecord.from_arango_record(ticket_doc, record_doc).to_llm_context(),
    }


def proj_value(record_doc: dict[str, Any], name: str) -> object:
    held = record_doc.get(proj.RECORD_PROPS)
    if isinstance(held, dict) and name in held:
        return held[name]
    return record_doc.get(f"{proj.NEO4J_PREFIX}{name}")


def hidden_values_reached(reached: dict[str, Any], agent_email: str) -> list[str]:
    """Each hidden value, and where the requester reaches it."""
    text = {
        "tickets document": json.dumps(reached["ticket"], default=str),
        "projected values": json.dumps(reached["projected"], default=str),
        "model context": reached["context"],
    }
    found = [
        f"{hidden!r} in the {surface}"
        for surface, body in text.items()
        for hidden in (*TAGS, AGENT_LABEL, AGENT_NAME, agent_email)
        if hidden in body
    ]
    found += [
        f"edge {edge_type}" for edge_type in (EntityRelations.ASSIGNED_TO.value, EntityRelations.CREATED_BY.value)
        if edge_type in reached["edge_types"]
    ]
    if reached["ticket"].get("assignee_source_id") or reached["ticket"].get("assigneeSourceId"):
        found.append("the assignee's Zendesk id in the tickets document")
    return found


async def check_refresh_clears_what_zendesk_hides(world: World) -> None:
    """The agent is a PipesHub member, so the older edges reach their user."""
    await _check_refresh_clears(world, world.users["agent"]["email"])


async def check_refresh_clears_an_outside_agents_person_edges(world: World) -> None:
    """The agent is not a PipesHub member, so the older edges reach a person node kept by their email."""
    await _check_refresh_clears(world, f"outside.agent.{world.connector_id}@example.com")


async def check_refresh_stores_no_priority_where_zendesk_has_none(world: World) -> None:
    """The ticket has no priority at Zendesk. The older connector stored UNKNOWN for it; the re-read stores none."""
    record_id = await store_as_the_older_connector(world, world.users["agent"]["email"], priority=Priority.UNKNOWN)
    ticket = await world.graph.get_document(record_id, CollectionNames.TICKETS.value, raise_on_error=True)
    assert ticket["priority"] == Priority.UNKNOWN.value, "the older form was not stored, so this test proves nothing"

    await refresh(world)

    ticket = await world.graph.get_document(record_id, CollectionNames.TICKETS.value, raise_on_error=True)
    assert ticket.get("priority") is None


async def _check_refresh_clears(world: World, agent_email: str) -> None:
    record_id = await store_as_the_older_connector(world, agent_email)
    assert await requester_can_read(world, record_id), "the requester holds no READ on the ticket"
    before = hidden_values_reached(await what_the_requester_reaches(world, record_id), agent_email)
    assert {"edge ASSIGNED_TO", "edge CREATED_BY", "the assignee's Zendesk id in the tickets document"} <= set(before), before
    assert before, "the older connector's values were not stored, so this test proves nothing"
    assert await requester_opens_the_folder(world), "the older folder grant was not stored, so this test proves nothing"

    await refresh(world)

    assert await requester_can_read(world, record_id), "the refresh revoked the requester"
    assert not await requester_opens_the_folder(world), f"the requester reads the folder named {AGENT_GROUP_NAME!r}"
    assert await world.connector.data_entities_processor.get_user_group_by_external_id(
        world.connector_id, f"customers_group_{GROUP_ID}", raise_on_error=True
    ) is None, "the customer group named after the agent group was kept"
    reached = await what_the_requester_reaches(world, record_id)
    assert hidden_values_reached(reached, agent_email) == []
    assert reached["ticket"]["sourceStatus"] == END_USER_LABEL
    assert reached["projected"] == {}, "the projection the older values made was kept"

    assert (await _project(world, record_id)).status == proj.WRITTEN
    reprojected = await what_the_requester_reaches(world, record_id)
    assert not HIDDEN_PROJECTED & set(reprojected["projected"])
    assert reprojected["projected"]["sourceStatus"] == END_USER_LABEL
    assert hidden_values_reached(reprojected, agent_email) == []
