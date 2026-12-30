"""One GitLab project with a stored confidential issue, written by the production processor to a real graph store,
and the connector's check of its author and assignee grants run against it.

bob wrote the issue and carol is assigned; both hold a grant on it. erin is assigned too, but had no grant when it was
written. The check is the connector's own permission code; only the member listing is handed to it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.ee.permission_sync.gitlab import GitLabProjectsPermissionsMixin
from app.models.entities import RecordGroup, RecordGroupType, RecordType, TicketRecord
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    import logging

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PROJECT_ID = 11
DOMAIN = "gitlab-rejudge-it.example"
# GitLab ids of the people, and the token account the connector signs in as.
GITLAB_IDS = {"bob": "3", "erin": "6", "carol": "7"}
TOKEN_ID = "1"


@dataclass
class World:
    run: str
    # bob's user node carries no orgId: a store or an old write may leave one so.
    bob_without_org: bool = False
    # A grant to the organization on the issue: one the check cannot name.
    org_grant: bool = False
    users: dict[str, dict] = field(default_factory=dict)
    record_id: str = ""

    @property
    def org_id(self) -> str:
        # 24 lowercase hex characters: the graph schema's org id form (PostgreSQL rejects any other).
        return hashlib.sha256(f"gitlab-rejudge-{self.run}".encode()).hexdigest()[:24]

    @property
    def connector_id(self) -> str:
        return f"gitlab-{self.run}"

    def email(self, name: str) -> str:
        return f"{name}-{self.run}@{DOMAIN}"

    def user_keys(self) -> list[str]:
        return [u["id"] for u in self.users.values()]

    def node_ids(self) -> list[str]:
        return [self.connector_id, self.org_id, *self.user_keys()]


class Rejudge(GitLabProjectsPermissionsMixin):
    """The connector's permission half, with just the connector state the check reads."""

    def __init__(self, graph: IGraphDBProvider, world: World, processor: DataSourceEntitiesProcessor,
                 logger: logging.Logger) -> None:
        self.graph = graph
        self.world = world
        self.logger = logger
        self.problems: list[str] = []
        self.c = SimpleNamespace(
            connector_id=world.connector_id,
            data_store_provider=GraphDataStore(logger, graph),
            data_entities_processor=processor,
            _is_admin=False,
            _is_auditor=False,
            _remembered_token_ids={TOKEN_ID},
            current_token_ids=lambda: {TOKEN_ID},
            token_ids_known=lambda: True,
            retired_token_ids=set,
            retired_token_addresses=lambda _id: set(),
            note_sync_problem=self.problems.append,
            record_sync_point=SimpleNamespace(read_sync_point=AsyncMock(return_value=None),
                                              update_sync_point=AsyncMock()),
            notify=AsyncMock(),
            _notification_title=lambda event: event,
        )

    async def run(self, members: list[str]) -> None:
        """One run's check, with ``members`` the people the project lists (Developer, active)."""
        project = SimpleNamespace(id=PROJECT_ID, path_with_namespace="acme/web")
        listed = [SimpleNamespace(id=int(GITLAB_IDS[n]), access_level=30, state="active", membership_state="active")
                  for n in members]
        await self._rejudge_project(project, listed)

    async def grants(self) -> set[tuple[str, str]]:
        """The issue's direct grants as (``<collection>/<key>`` of the principal, role), read the store's own way."""
        edges = await self.graph.get_edges_to_node(
            f"{CollectionNames.RECORDS.value}/{self.world.record_id}", CollectionNames.PERMISSION.value,
            raise_on_error=True,
        )
        return {(_principal(e), str(e.get("role"))) for e in edges}

    async def edges_from_issue(self, collection: str) -> list[str]:
        edges = await self.graph.get_edges_from_node(
            f"{CollectionNames.RECORDS.value}/{self.world.record_id}", collection, raise_on_error=True,
        )
        return sorted(_target(e) for e in edges)

    def user(self, name: str) -> str:
        return f"{CollectionNames.USERS.value}/{self.world.users[name]['id']}"


def _principal(edge: dict[str, Any]) -> str:
    # Read independently of the code under test: the check's own reading is what is being tested.
    if edge.get("from_collection") and edge.get("from_id"):
        return f"{edge['from_collection']}/{edge['from_id']}"
    return str(edge.get("_from"))


def _target(edge: dict[str, Any]) -> str:
    if edge.get("to_collection") and edge.get("to_id"):
        return f"{edge['to_collection']}/{edge['to_id']}"
    return str(edge.get("_to"))


def _user(world: World, name: str) -> dict:
    now = get_epoch_timestamp_in_ms()
    user = {
        "id": f"{world.run}-{name}-key", "userId": f"{world.run}-{name}", "orgId": world.org_id,
        "email": world.email(name), "fullName": name, "isActive": True,
        "createdAtTimestamp": now, "updatedAtTimestamp": now,
    }
    if name == "bob" and world.bob_without_org:
        del user["orgId"]
    return user


async def seed_world(graph: IGraphDBProvider, world: World, logger: logging.Logger) -> Rejudge:
    now = get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": world.org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.ORGS.value,
    )
    assert await graph.batch_upsert_nodes(
        [{"id": world.connector_id, "orgId": world.org_id, "name": "GitLab", "type": Connectors.GITLAB.value,
          "appGroup": "GitLab", "scope": "team", "isActive": True, "createdAtTimestamp": now,
          "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value,
    )
    world.users = {name: _user(world, name) for name in GITLAB_IDS}
    assert await graph.batch_upsert_nodes(list(world.users.values()), collection=CollectionNames.USERS.value)
    assert await graph.batch_create_edges(
        [{"from_id": user["id"], "from_collection": CollectionNames.USERS.value, "to_id": world.connector_id,
          "to_collection": CollectionNames.APPS.value, "sourceUserId": GITLAB_IDS[name], "syncState": "COMPLETED",
          "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}
         for name, user in world.users.items()],
        collection=CollectionNames.USER_APP_RELATION.value,
    )

    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = world.org_id
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages: [True] * len(messages)

    group = f"{PROJECT_ID}-confidential-work-items"
    await processor.on_new_record_groups([(RecordGroup(
        org_id=world.org_id, name="acme/web confidential", group_type=RecordGroupType.PROJECT.value,
        connector_name=Connectors.GITLAB, connector_id=world.connector_id, external_group_id=group,
    ), [])])
    ticket = TicketRecord(
        record_name="secret", external_record_id=f"{PROJECT_ID}001", record_type=RecordType.TICKET.value,
        connector_name=Connectors.GITLAB, connector_id=world.connector_id, origin=OriginTypes.CONNECTOR.value,
        version=0, external_record_group_id=group, org_id=world.org_id,
        record_group_type=RecordGroupType.PROJECT.value, mime_type=MimeTypes.BLOCKS.value,
        weburl="https://gitlab.example/acme/web/-/issues/1", is_email_hidden=True, inherit_permissions=True,
        reporter_source_id=GITLAB_IDS["bob"], assignee_source_id=[GITLAB_IDS["carol"], GITLAB_IDS["erin"]],
    )
    holders = ["carol"] if world.bob_without_org else ["bob", "carol"]
    await processor.on_new_records([(ticket, [
        Permission(email=world.email(n), type=PermissionType.OWNER, entity_type=EntityType.USER) for n in holders
    ])])
    stored = await processor.get_record_by_external_id(
        connector_id=world.connector_id, external_record_id=ticket.external_record_id,
    )
    assert stored is not None
    world.record_id = stored.id

    extra = []
    if world.bob_without_org:
        # Written while bob's node still named his org: the processor no longer resolves his address to him.
        extra.append(_grant(world, CollectionNames.USERS.value, world.users["bob"]["id"], now))
    if world.org_grant:
        extra.append(_grant(world, CollectionNames.ORGS.value, world.org_id, now))
    if extra:
        assert await graph.batch_create_edges(extra, collection=CollectionNames.PERMISSION.value)
    return Rejudge(graph, world, processor, logger)


def _grant(world: World, collection: str, key: str, now: int) -> dict:
    return {
        "from_id": key, "from_collection": collection, "to_id": world.record_id,
        "to_collection": CollectionNames.RECORDS.value, "role": PermissionType.OWNER.value
        if collection == CollectionNames.USERS.value else PermissionType.READ.value,
        "type": "ORG" if collection == CollectionNames.ORGS.value else "USER",
        "createdAtTimestamp": now, "updatedAtTimestamp": now,
    }
