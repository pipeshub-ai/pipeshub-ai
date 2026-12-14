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
from app.models.entities import AppUser, RecordGroupType, RecordType, WebpageRecord
from app.models.permission import PermissionType
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("it.confluence_dc.user_keys")
ARANGO_DB = "confluence_dc_user_keys_it"
PEOPLE = ("alice", "dave", "dave.new")  # dave.new: a PipesHub user at the address dave moves to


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

        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id = org_id
        processor.messaging_producer = AsyncMock()
        processor.messaging_producer.send_messages.side_effect = lambda _topic, messages, **_: [True] * len(messages)
        config = MagicMock()
        config.get_config = AsyncMock(return_value=None)
        connector = ConfluenceDataCenterConnector(
            logger, processor, GraphDataStore(logger, graph), config, connector_id, "team", "it-admin")
        connector._server_version = (9, 1, 0)  # before the active list: the listings below are /user/list pages
        yield {"graph": graph, "processor": processor, "connector": connector, "run": run, "org_id": org_id,
               "connector_id": connector_id, "user_ids": user_ids, "user_keys": user_keys, "pages": {}}


async def _list_users(world: dict[str, Any], rows: list[tuple[str, str]], *, cut: bool = False) -> None:
    """One user sync whose /rest/api/user/list names these (user key, address) rows; ``cut``: a further page fails."""
    body = {"results": [{"userKey": key, "displayName": key, "email": email} for key, email in rows],
            "_links": {"next": "/more"} if cut else {}}
    pages = [SimpleNamespace(status=200, json=lambda: body)] + ([SimpleNamespace(status=500, json=dict)] if cut else [])
    datasource = MagicMock(get_user_list_v1=AsyncMock(side_effect=pages))
    world["connector"]._get_fresh_datasource = AsyncMock(return_value=datasource)
    await world["connector"]._sync_users()


def _people(world: dict[str, Any], **keys: str) -> list[tuple[str, str]]:
    return [(key, _email(name, world["run"])) for name, key in keys.items()]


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


async def _linked_keys(world: dict[str, Any]) -> dict[str, str]:
    """User node id -> the user key its link names."""
    return {u.id: u.source_user_id for u in await world["processor"].get_all_app_users(world["connector_id"])}


@pytest.mark.parametrize("cut", [False, True], ids=["read_in_full", "read_cut_short"])
async def test_an_address_listed_on_a_new_key_reads_nothing_restricted_to_the_old_one(
    world: dict[str, Any], cut: bool,
) -> None:
    """dave reads "old" only through a restriction naming his key. His user is deleted and his address given to a
    new user (a new key): he still reads what the new key is named on, and "old" is not his any more, nor a page
    restricted to the old key that the same sync reads, on a listing read in full or cut short. An unrelated user
    keeps her own restricted page throughout, and two later syncs take nothing more."""
    dave_node = world["user_keys"][PEOPLE.index("dave")]
    await _list_users(world, _people(world, alice="k-alice", dave="k-dave"))
    await _restricted_page(world, "old", "k-dave")
    await _restricted_page(world, "alice's", "k-alice")
    # A restriction on the new key before that key is listed: held by its pseudo-group until then.
    await _restricted_page(world, "new, held", "k-dave-new")
    assert await _reads(world, "dave") == {"old"}
    assert await _reads(world, "alice") == {"alice's"}

    await _list_users(world, _people(world, alice="k-alice", dave="k-dave-new"), cut=cut)
    assert (await _linked_keys(world))[dave_node] == "k-dave-new", "the person stays linked, through the new key"
    await _restricted_page(world, "old, read this sync", "k-dave")
    assert await world["processor"].get_user_by_source_id("k-dave", world["connector_id"]) is None
    assert await _reads(world, "dave") == {"new, held"}
    assert await _reads(world, "alice") == {"alice's"}

    await _restricted_page(world, "new", "k-dave-new")
    for _ in range(2):
        await _list_users(world, _people(world, alice="k-alice", dave="k-dave-new"))
        assert (await _linked_keys(world))[dave_node] == "k-dave-new"
        assert await _reads(world, "dave") == {"new, held", "new"}
        assert await _reads(world, "alice") == {"alice's"}


async def _add_dave_twin(world: dict[str, Any]) -> None:
    """A second PipesHub user whose address is dave's in other case, linked to its own key."""
    graph, org_id, run, now = world["graph"], world["org_id"], world["run"], get_epoch_timestamp_in_ms()
    node = f"{run}-dave-twin"
    world["user_keys"].append(node)
    world["user_ids"]["dave-twin"] = f"user-{node}"
    assert await graph.batch_upsert_nodes(
        [{"id": node, "userId": f"user-{node}", "orgId": org_id, "email": _email("dave", run).upper(),
          "fullName": "dave twin", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USERS.value)
    assert await graph.batch_create_edges(
        [{"from_id": node, "from_collection": CollectionNames.USERS.value, "to_id": org_id,
          "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
    assert await graph.batch_create_edges(
        [{"from_id": node, "from_collection": CollectionNames.USERS.value, "to_id": world["connector_id"],
          "to_collection": CollectionNames.APPS.value, "sourceUserId": "k-dave-twin", "syncState": "NOT_STARTED",
          "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USER_APP_RELATION.value)


async def _as_main(world: dict[str, Any], rows: list[tuple[str, str]]) -> None:
    """Main's user sync: every listed user linked, in listing order, then its pseudo-group moved to it."""
    connector, processor = world["connector"], world["processor"]
    users = [u for key, email in rows if (u := connector._transform_to_app_user(
        {"userKey": key, "displayName": key, "email": email}))]
    await processor.on_new_app_users(users)
    for u in users:
        await processor.migrate_group_to_user_by_external_id(
            group_external_id=u.source_user_id, user_email=u.email, connector_id=world["connector_id"])


SHARED = {
    # Two users share dave's address (in other case) and one listed key names it: two stored, one listed.
    "two_stored_one_listed": (True, lambda w: _people(w, alice="k-alice", dave="k-dave-new")),
    # One stored link, two keys listed with the address: the old one still listed, and a new one.
    "one_stored_two_listed": (False, lambda w: [*_people(w, alice="k-alice", dave="k-dave-new"),
                                                ("k-dave", _email("dave", w["run"]))]),
    "two_stored_two_listed": (True, lambda w: [*_people(w, alice="k-alice", dave="k-dave-new"),
                                               ("k-dave-twin", _email("dave", w["run"]).upper())]),
}


@pytest.mark.parametrize("cut", [False, True], ids=["read_in_full", "read_cut_short"])
@pytest.mark.parametrize("shape", list(SHARED))
async def test_an_address_two_accounts_share_is_left_as_it_was(world: dict[str, Any], shape: str, cut: bool) -> None:
    """One address can be on two accounts. While it is, on either side, the sync removes nothing and links as main's
    sync does, over three passes: the same links, and everyone reads what they read under main's linking."""
    twin, listing = SHARED[shape]
    await _list_users(world, _people(world, alice="k-alice", dave="k-dave"))
    if twin:
        await _add_dave_twin(world)
    await _restricted_page(world, "old", "k-dave")
    await _restricted_page(world, "alice's", "k-alice")
    rows = listing(world)
    removed: list[str] = []
    processor = world["processor"]
    processor.remove_user_node_access_to_connector = AsyncMock(side_effect=lambda _c, node: removed.append(node) or 0)
    readers = list(world["user_ids"])
    for _ in range(3):
        before = await _linked_keys(world)
        await _list_users(world, rows, cut=cut)
        after = await _linked_keys(world)
        seen = {n: await _reads(world, n) for n in readers}
        # Main's linking leaves each address on the key listed last with it, whatever was stored before, so
        # running it now changes nothing exactly when this pass linked as main would have.
        await _as_main(world, rows)
        assert await _linked_keys(world) == after
        assert {n: await _reads(world, n) for n in readers} == seen
        assert set(before) <= set(after), "a linked user lost the link"
    assert removed == []


@pytest.mark.parametrize("cut", [False, True], ids=["read_in_full", "read_cut_short"])
async def test_a_key_listed_with_a_new_address_leaves_nothing_at_the_old_one(
    world: dict[str, Any], cut: bool,
) -> None:
    """dave's address is changed to dave.new's (his key stays): whoever holds dave's old address in PipesHub reads
    none of his restricted pages, and a page restricted to his key reaches the new address once it is read. A
    listing cut short changes nothing, and the next one read in full does it. Later syncs remove nothing more and an
    unrelated user keeps her own page throughout."""
    processor, connector_id = world["processor"], world["connector_id"]
    dave_node = world["user_keys"][PEOPLE.index("dave")]
    withdrawn: list[str] = []
    real_withdraw = processor.withdraw_user_from_connector

    async def withdraw(connector: str, node: str) -> int:
        withdrawn.append(node)
        return await real_withdraw(connector, node)

    processor.withdraw_user_from_connector = withdraw
    await _list_users(world, _people(world, alice="k-alice", dave="k-dave"))
    await _restricted_page(world, "dave's", "k-dave")
    await _restricted_page(world, "alice's", "k-alice")
    assert await _reads(world, "dave") == {"dave's"}

    moved = _people(world, alice="k-alice", **{"dave.new": "k-dave"})
    if cut:
        await _list_users(world, moved, cut=True)
        assert withdrawn == [] and (await _linked_keys(world))[dave_node] == "k-dave", "a cut listing changes nothing"
    await _list_users(world, moved)
    assert await _reads(world, "dave") == set()
    assert dave_node not in await _linked_keys(world), "the old address keeps no link"
    assert withdrawn == [dave_node]
    user = await processor.get_user_by_source_id("k-dave", connector_id)
    assert user is not None and user.email == _email("dave.new", world["run"])
    await _restricted_page(world, "dave's, read again", "k-dave")
    assert await _reads(world, "dave.new") == {"dave's, read again"}
    assert await _reads(world, "alice") == {"alice's"}

    for _ in range(2):
        await _list_users(world, moved)
        assert withdrawn == [dave_node]
        assert await _reads(world, "dave") == set()
        assert await _reads(world, "dave.new") == {"dave's, read again"}
        assert await _reads(world, "alice") == {"alice's"}


async def test_an_old_address_two_users_share_keeps_both_links(world: dict[str, Any]) -> None:
    """Two users share dave's old address (in other case): which one held his key is not known, so nothing is
    withdrawn, as on main."""
    await _list_users(world, _people(world, alice="k-alice", dave="k-dave"))
    await _add_dave_twin(world)
    before = await _linked_keys(world)
    processor = world["processor"]
    processor.withdraw_user_from_connector = AsyncMock(side_effect=AssertionError("nothing is withdrawn"))
    for _ in range(2):
        await _list_users(world, _people(world, alice="k-alice", **{"dave.new": "k-dave"}))
    after = await _linked_keys(world)
    assert {node: after.get(node) for node in before} == before


async def test_a_guest_whose_address_goes_to_a_new_key_keeps_nothing_restricted_to_the_old_one(
    world: dict[str, Any],
) -> None:
    """A user linked without org membership (written as a guest, as another connector may write it) holds a page
    through a restriction on its key. Its address goes to a new key: the page is no longer the user's, and the link
    names the new key."""
    processor, connector_id, run = world["processor"], world["connector_id"], world["run"]
    email = _email("guest", run)
    await processor.on_new_app_users([AppUser(
        app_name=Connectors.CONFLUENCE_DATA_CENTER, connector_id=connector_id, source_user_id="k-guest-old",
        org_id=world["org_id"], email=email, full_name="guest", is_guest=True)])
    node = next(link.id for link in await processor.get_app_user_links(connector_id) if link.email == email)
    world["user_keys"].append(node)
    assert node not in {u.id for u in await processor.get_all_app_users(connector_id)}, "not an org member"
    await _restricted_page(world, "guest's", "k-guest-old")

    async def granted() -> set[str]:
        return {r.get("id") or r.get("_key") for r in await processor.get_user_granted_records(connector_id, node)}

    assert world["pages"]["guest's"] in await granted()

    await _list_users(world, [*_people(world, alice="k-alice", dave="k-dave"), ("k-guest-new", email)])
    assert world["pages"]["guest's"] not in await granted()
    assert {link.source_user_id for link in await processor.get_app_user_links(connector_id)
            if link.id == node} == {"k-guest-new"}
