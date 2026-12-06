"""Confluence Data Center user keys against a real Neo4j and ArangoDB.

Requires the graph stack from deployment/docker-compose/integration/docker-compose.integration.graph-db.yml.
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.

A user key "will never change for a given user"
(https://developer.atlassian.com/server/confluence/renamable-users-in-confluence-5-2/), and a page view
restriction names users by key. When an address is listed on a new key, the person behind it reads what the new
key may read, and nothing a page restricted to the old key gave. Users are listed and linked by the connector's own
``_sync_users``, restrictions are resolved by its own ``_create_permission_from_principal``, and access is read with
PipesHub's access check.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    ConfluenceDataCenterConnector,
)
from app.models.entities import RecordGroupType, RecordType, WebpageRecord
from app.models.permission import PermissionType
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("it.confluence_dc.user_keys")
ARANGO_DB = "confluence_dc_user_keys_it"
PEOPLE = ("alice", "dave")


def _email(name: str, run: str) -> str:
    return f"{name}@{run}.example"


async def _remove(graph: IGraphDBProvider, org_id: str, connector_id: str, user_keys: list[str]) -> None:
    with contextlib.suppress(Exception):
        await graph.delete_connector_instance(connector_id, org_id)
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id IN $ids DETACH DELETE n",
            parameters={"c": connector_id, "ids": [connector_id, org_id, *user_keys]},
        )


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)

        run = uuid.uuid4().hex[:10]
        org_id, connector_id = f"org-cdc-{run}", f"cdc-{run}"
        user_keys = [f"{run}-{name}" for name in PEOPLE]
        cleanup.push_async_callback(_remove, graph, org_id, connector_id, user_keys)
        now = get_epoch_timestamp_in_ms()
        assert await graph.batch_upsert_nodes(
            [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
        assert await graph.batch_upsert_nodes(
            [{"id": connector_id, "orgId": org_id, "name": "Confluence Data Center",
              "type": Connectors.CONFLUENCE_DATA_CENTER.value, "appGroup": "Atlassian", "scope": "team",
              "isActive": True, "isConfigured": True, "isAuthenticated": True, "authType": "API_TOKEN",
              "createdBy": "it-admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.APPS.value)
        user_ids: dict[str, str] = {}
        for name, key in zip(PEOPLE, user_keys):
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
        connector = ConfluenceDataCenterConnector(
            logger, processor, GraphDataStore(logger, graph), config, connector_id, "team", "it-admin")
        yield {"graph": graph, "processor": processor, "connector": connector, "run": run, "org_id": org_id,
               "connector_id": connector_id, "user_ids": user_ids, "pages": {}}


async def _list_users(world: dict[str, Any], keys: dict[str, str]) -> None:
    """One user sync whose /rest/api/user/list names these people (name -> user key)."""
    body = {"results": [{"userKey": key, "displayName": name, "email": _email(name, world["run"])}
                        for name, key in keys.items()], "_links": {}}
    datasource = MagicMock(get_user_list_v1=AsyncMock(return_value=SimpleNamespace(status=200, json=lambda: body)))
    world["connector"]._get_fresh_datasource = AsyncMock(return_value=datasource)
    await world["connector"]._sync_users()


async def _restricted_page(world: dict[str, Any], title: str, key: str) -> None:
    """A page whose view restriction names one user key, written as a sync writes it."""
    connector, run, now = world["connector"], world["run"], get_epoch_timestamp_in_ms()
    permission = await connector._create_permission_from_principal(
        "user", key, PermissionType.READ, create_pseudo_group_if_missing=True)
    assert permission is not None
    page = WebpageRecord(
        org_id=world["org_id"], record_name=title, record_type=RecordType.WEBPAGE,
        external_record_id=f"{title}-{run}", external_revision_id="1", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.CONFLUENCE_DATA_CENTER, connector_id=world["connector_id"],
        external_record_group_id=f"SPACE-{run}", record_group_type=RecordGroupType.CONFLUENCE_SPACES,
        indexing_status=ProgressStatus.COMPLETED.value, created_at=now, updated_at=now,
        source_created_at=now, source_updated_at=now,
    )
    await world["processor"].on_new_records([(page, [permission])])
    world["pages"][title] = page.id


async def _reads(world: dict[str, Any], name: str) -> set[str]:
    pages = world["pages"]
    allowed = set(await world["graph"].filter_accessible_record_ids(
        list(pages.values()), world["user_ids"][name], world["org_id"]))
    return {title for title, record_id in pages.items() if record_id in allowed}


async def _linked_key(world: dict[str, Any], name: str) -> set[str]:
    return {u.source_user_id for u in await world["processor"].get_all_app_users(world["connector_id"])
            if u.email == _email(name, world["run"])}


async def test_an_address_listed_on_a_new_key_reads_nothing_restricted_to_the_old_one(world: dict[str, Any]) -> None:
    """dave reads "old" only through a restriction naming his key. His user is deleted and his address given to a
    new user (a new key): he still reads what the new key is named on, and "old" is not his any more. An unrelated
    user keeps her own restricted page throughout, and two later syncs take nothing more."""
    await _list_users(world, {"alice": "k-alice", "dave": "k-dave"})
    await _restricted_page(world, "old", "k-dave")
    await _restricted_page(world, "alice's", "k-alice")
    # A restriction on the new key before that key is listed: held by its pseudo-group until then.
    await _restricted_page(world, "new, held", "k-dave-new")
    assert await _reads(world, "dave") == {"old"}
    assert await _reads(world, "alice") == {"alice's"}

    await _list_users(world, {"alice": "k-alice", "dave": "k-dave-new"})
    assert await _linked_key(world, "dave") == {"k-dave-new"}, "the person stays linked, through the new key"
    assert await _reads(world, "dave") == {"new, held"}
    assert await _reads(world, "alice") == {"alice's"}

    await _restricted_page(world, "new", "k-dave-new")
    for _ in range(2):
        await _list_users(world, {"alice": "k-alice", "dave": "k-dave-new"})
        assert await _linked_key(world, "dave") == {"k-dave-new"}
        assert await _reads(world, "dave") == {"new, held", "new"}
        assert await _reads(world, "alice") == {"alice's"}


async def test_an_address_on_two_listed_keys_keeps_both_keys_grants(world: dict[str, Any]) -> None:
    """One address can be on two accounts: while the old key is still listed with it, nothing is taken, sync after
    sync, whichever key the link names."""
    await _list_users(world, {"alice": "k-alice", "dave": "k-dave"})
    await _restricted_page(world, "old", "k-dave")
    body_keys = [{"alice": "k-alice", "dave": "k-dave-new"}, {"dave": "k-dave"}]
    run = world["run"]
    rows = [{"userKey": k, "displayName": n, "email": _email(n, run)} for keys in body_keys for n, k in keys.items()]
    body = {"results": rows, "_links": {}}
    datasource = MagicMock(get_user_list_v1=AsyncMock(return_value=SimpleNamespace(status=200, json=lambda: body)))
    world["connector"]._get_fresh_datasource = AsyncMock(return_value=datasource)
    for _ in range(3):
        await world["connector"]._sync_users()
        assert await _reads(world, "dave") == {"old"}
        assert await _reads(world, "alice") == set()
