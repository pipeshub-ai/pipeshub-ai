"""An address given to a new Confluence Cloud account, against a real Neo4j.

Requires the graph stack from deployment/docker-compose/integration/docker-compose.integration.graph-db.yml.
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD.

An Atlassian account can be deleted and its email given to a new account with a new accountId
(https://support.atlassian.com/user-management/docs/delete-a-managed-account/). Confluence's user search hides
emails; group member lists show them. The user and group syncs run as the connector runs them, against a stubbed
Confluence, and write through the real processor; access is read with PipesHub's access check.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.models.entities import (
    AppUser,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("it.confluence_cloud.recreated_account")
PEOPLE = {"alice": "acc-alice", "bob": "acc-bob", "dave": "acc-dave"}
NEW_DAVE = "acc-dave-new"
USERS_GROUP = "g-confluence-users"
SPACE = "space-pub"


def _email(name: str, run: str) -> str:
    return f"{name}@{run}.example"


def _resp(body: dict) -> MagicMock:
    return MagicMock(status=200, json=MagicMock(return_value=body))


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    try:
        graph = await connect_neo4j(logger, monkeypatch)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    run = uuid.uuid4().hex[:10]
    org_id, connector_id = f"org-cfc-{run}", f"cfc-{run}"
    user_keys = [f"{run}-{name}" for name in PEOPLE]
    try:
        yield await _new_world(graph, run, org_id, connector_id, user_keys)
    finally:
        with contextlib.suppress(Exception):
            await graph.delete_connector_instance(connector_id, org_id)
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id IN $ids DETACH DELETE n",
            parameters={"c": connector_id, "ids": [connector_id, org_id, f"all_{org_id}", *user_keys]},
        )
        await graph.disconnect()


async def _new_world(graph: Neo4jProvider, run: str, org_id: str, connector_id: str, user_keys: list[str]) -> dict[str, Any]:
    now = get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Confluence", "type": Connectors.CONFLUENCE.value,
          "appGroup": "Atlassian", "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True,
          "authType": "API_TOKEN", "createdBy": "it-admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value)
    user_ids: dict[str, str] = {}
    for name, key in zip(PEOPLE, user_keys, strict=True):
        user_ids[name] = f"user-{key}"
        assert await graph.batch_upsert_nodes(
            [{"id": key, "userId": user_ids[name], "orgId": org_id, "email": _email(name, run), "fullName": name,
              "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.USERS.value)
        assert await graph.batch_create_edges(
            [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org_id,
              "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)

    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), MagicMock())
    processor.org_id = org_id
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _topic, messages, **_: [True] * len(messages)
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    connector = ConfluenceConnector(logger, processor, GraphDataStore(logger, graph), config, connector_id, "team",
                                    "it-admin")
    connector.notify = AsyncMock()
    # What a sync around the user and group reads does; not under test here.
    connector._settle_authenticator = AsyncMock()
    connector._jira_user_search_allowed = AsyncMock(return_value=False)
    connector._account_statuses_known = True
    return {"graph": graph, "processor": processor, "connector": connector, "run": run, "org_id": org_id,
            "connector_id": connector_id, "user_ids": user_ids}


def _confluence(world: dict[str, Any], *, dave: str) -> None:
    """Confluence as the connector reads it: the user search with every email hidden (a deleted account shows as
    "Former user"), and one group, everyone's, whose member list carries emails. ``dave`` holds dave's address."""
    run = world["run"]
    listed = [{"user": {"accountId": acc, "displayName": name}} for name, acc in PEOPLE.items() if name != "dave"]
    listed += [{"user": {"accountId": PEOPLE["dave"], "displayName": "Former user" if dave == NEW_DAVE else "dave"}}]
    listed += [{"user": {"accountId": NEW_DAVE, "displayName": "dave"}}] if dave == NEW_DAVE else []
    members = [{"accountId": acc, "email": _email(name, run), "accountStatus": "active"}
               for name, acc in {**PEOPLE, "dave": dave}.items()]
    ds = MagicMock()
    ds.search_users = AsyncMock(side_effect=[_resp({"results": listed}), _resp({"results": []})] * 10)
    ds.get_groups = AsyncMock(return_value=_resp({"results": [{"id": USERS_GROUP, "name": "confluence-users"}]}))
    ds.get_group_members = AsyncMock(return_value=_resp({"results": members}))
    world["connector"]._get_fresh_datasource = AsyncMock(return_value=ds)


async def _sync_users_and_groups(world: dict[str, Any]) -> None:
    connector = world["connector"]
    await connector._sync_users()
    await connector._sync_user_groups()
    await connector._reconcile_inactive_app_users()


def _page(world: dict[str, Any], title: str, restricted: bool) -> WebpageRecord:
    return WebpageRecord(
        org_id=world["org_id"], record_name=title, external_record_id=f"page-{title}",
        record_type=RecordType.CONFLUENCE_PAGE, external_record_group_id=SPACE,
        record_group_type=RecordGroupType.CONFLUENCE_SPACES, version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.CONFLUENCE, connector_id=world["connector_id"], inherit_permissions=True,
        access_rule=AccessRule.RESTRICTED if restricted else AccessRule.STRICT,
    )


async def _write_space_and_pages(world: dict[str, Any]) -> dict[str, str]:
    """The space everyone's group reads, and its pages with their view restrictions resolved the way the
    connector resolves them (``_create_permission_from_principal``): a linked account to its user, an account
    not linked yet to a pseudo-group."""
    connector, processor = world["connector"], world["processor"]
    space = RecordGroup(
        org_id=world["org_id"], name="Public", external_group_id=SPACE, connector_name=Connectors.CONFLUENCE,
        connector_id=world["connector_id"], group_type=RecordGroupType.CONFLUENCE_SPACES, inherit_permissions=True,
        access_rule=AccessRule.RESTRICTED,
    )
    await processor.on_new_record_groups(
        [(space, [Permission(external_id=USERS_GROUP, type=PermissionType.READ, entity_type=EntityType.GROUP)])])

    async def restricted_to(*accounts: str) -> list[Permission]:
        return [await connector._create_permission_from_principal(
            "user", acc, PermissionType.READ, create_pseudo_group_if_missing=True) for acc in accounts]

    pages = {
        "open": (_page(world, "open", False), []),
        "old dave": (_page(world, "old dave", True), await restricted_to(PEOPLE["dave"], PEOPLE["alice"])),
        "new dave": (_page(world, "new dave", True), await restricted_to(NEW_DAVE, PEOPLE["alice"])),
        "bob": (_page(world, "bob", True), await restricted_to(PEOPLE["bob"])),
    }
    await processor.on_new_records(list(pages.values()))
    return {title: record.id for title, (record, _) in pages.items()}


async def _readers(world: dict[str, Any], pages: dict[str, str]) -> dict[str, set[str]]:
    out = {}
    for name, user_id in world["user_ids"].items():
        allowed = set(await world["graph"].filter_accessible_record_ids(list(pages.values()), user_id, world["org_id"]))
        out[name] = {title for title, record_id in pages.items() if record_id in allowed}
    return out


async def test_an_address_given_to_a_new_account_takes_nothing_the_old_account_was_granted(world: dict[str, Any]) -> None:
    """dave reads "old dave" only through a restriction naming his account. It is deleted and his address given to
    a new account, which a restriction on "new dave" names: the same PipesHub user stays linked, through the new
    account, reads "new dave" and the open page, and no longer "old dave" (not read again, nothing on it changed).
    bob is untouched, and later syncs take nothing."""
    processor, connector_id, run = world["processor"], world["connector_id"], world["run"]
    # Linked as the Jira lookup links users whose email the user search hides.
    await processor.on_new_app_users([
        AppUser(app_name=Connectors.CONFLUENCE, connector_id=connector_id, source_user_id=acc, org_id=world["org_id"],
                email=_email(name, run), full_name=name, is_active=False) for name, acc in PEOPLE.items()])
    _confluence(world, dave=PEOPLE["dave"])
    await _sync_users_and_groups(world)
    pages = await _write_space_and_pages(world)
    before = {"alice": {"open", "old dave", "new dave"}, "bob": {"open", "bob"}, "dave": {"open", "old dave"}}
    assert await _readers(world, pages) == before

    _confluence(world, dave=NEW_DAVE)
    await _sync_users_and_groups(world)

    after = {**before, "dave": {"open", "new dave"}}
    assert await _readers(world, pages) == after
    links = {u.email: u.source_user_id for u in await processor.get_all_app_users(connector_id)}
    assert links[_email("dave", run)] == NEW_DAVE, "the user stays linked, through the new account"
    assert links[_email("bob", run)] == PEOPLE["bob"]

    # Later syncs: Confluence still lists the deleted account, but the stored link names the new one.
    remove = processor.remove_user_access_to_connector = AsyncMock(wraps=processor.remove_user_access_to_connector)
    for _ in range(2):
        await _sync_users_and_groups(world)
        assert await _readers(world, pages) == after
    remove.assert_not_awaited()
