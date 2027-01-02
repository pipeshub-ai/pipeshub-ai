"""An address given to a new Confluence Cloud account, against a real Neo4j and PostgreSQL.

Requires the graph stack from deployment/docker-compose/integration/docker-compose.integration.graph-db.yml.
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD; PG_CORE_URL and PG_POOLER=none (scripts/prepare_pg_test_db.sh).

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
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("it.confluence_cloud.recreated_account")
PEOPLE = {"alice": "acc-alice", "bob": "acc-bob", "dave": "acc-dave"}
NEW_DAVE = "acc-dave-new"
TWIN = "acc-dave-twin"
USERS_GROUP = "g-confluence-users"
SPACE = "space-pub"


def _email(name: str, run: str) -> str:
    return f"{name}@{run}.example"


def _resp(body: dict) -> MagicMock:
    return MagicMock(status=200, json=MagicMock(return_value=body))


@pytest.fixture(params=["neo4j", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    run = uuid.uuid4().hex[:10]
    connector_id = f"cfc-{run}"
    user_keys = [f"{run}-{name}" for name in PEOPLE]
    if request.param == "postgres":
        # Its org's rows are removed when the connection closes.
        async with connect_postgres(logger) as (graph, _, org_id):
            yield await _new_world(graph, run, org_id, connector_id, user_keys)
        return
    try:
        graph = await connect_neo4j(logger, monkeypatch)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    org_id = f"org-cfc-{run}"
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


async def _new_world(graph: IGraphDBProvider, run: str, org_id: str, connector_id: str, user_keys: list[str]) -> dict[str, Any]:
    now = get_epoch_timestamp_in_ms()
    assert await graph.batch_upsert_nodes(
        [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": connector_id, "orgId": org_id, "name": "Confluence", "type": Connectors.CONFLUENCE.value,
          "appGroup": "Atlassian", "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True,
          "authType": "API_TOKEN", "createdBy": "it-admin", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.APPS.value)
    assert await graph.batch_create_edges(
        [{"from_id": org_id, "from_collection": CollectionNames.ORGS.value, "to_id": connector_id,
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": now}],
        collection=CollectionNames.ORG_APP_RELATION.value)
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

    # The stored account state (SourceAccounts) is kept in the config store: a mock there fails every link write.
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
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
            "connector_id": connector_id, "user_ids": user_ids, "user_keys": user_keys}


def _confluence(world: dict[str, Any], *, dave: str, cut_short: bool = False, twin: bool = False,
                emails_shown: bool = False, rows: tuple[dict, ...] = (), members: tuple[dict, ...] = ()) -> None:
    """Confluence as the connector reads it: the user search (a deleted account shows as "Former user"), and one
    group, everyone's, whose member list carries emails. ``dave`` holds dave's address. The search hides every email,
    except on a read ``cut_short``, where its first page shows dave's and the next page and the member list fail.
    ``twin``: a second account, the twin's, holds dave's address in other case. ``emails_shown``: the search shows
    the address of dave's account and the twin's. ``rows`` and ``members``: more user search rows and group members."""
    run = world["run"]
    accounts = {**PEOPLE, "dave": dave}
    shown = {"dave"} if cut_short or emails_shown else set()
    listed = [{"user": {"accountId": acc, "displayName": name, **({"email": _email(name, run)} if name in shown else {})}}
              for name, acc in accounts.items()]
    if dave != PEOPLE["dave"]:
        listed.append({"user": {"accountId": PEOPLE["dave"], "displayName": "Former user"}})
    more_members = members
    members = [{"accountId": acc, "email": _email(name, run), "accountStatus": "active"} for name, acc in accounts.items()]
    if twin:
        listed.append({"user": {"accountId": TWIN, "displayName": "twin",
                                **({"email": _email("dave", run).upper()} if emails_shown else {})}})
        members.append({"accountId": TWIN, "email": _email("dave", run).upper(), "accountStatus": "active"})
    listed += [{"user": row} for row in rows]
    members = [*members, *more_members]
    failed = MagicMock(status=500, json=MagicMock(return_value={}))
    ds = MagicMock()
    ds.search_users = AsyncMock(side_effect=[_resp({"results": listed}), failed if cut_short else _resp({"results": []})] * 10)
    ds.get_groups = AsyncMock(return_value=_resp({"results": [{"id": USERS_GROUP, "name": "confluence-users"}]}))
    ds.get_group_members = AsyncMock(return_value=failed if cut_short else _resp({"results": members}))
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


async def _link_everyone(world: dict[str, Any]) -> None:
    """Linked as the Jira lookup links users whose email the user search hides."""
    await world["processor"].on_new_app_users([
        AppUser(app_name=Connectors.CONFLUENCE, connector_id=world["connector_id"], source_user_id=acc,
                org_id=world["org_id"], email=_email(name, world["run"]), full_name=name, is_active=False)
        for name, acc in PEOPLE.items()])


async def _restricted_to_old_dave(world: dict[str, Any], title: str) -> str:
    """A page read in this run whose restriction names dave's old account, resolved as the connector resolves it."""
    connector = world["connector"]
    permission = await connector._create_permission_from_principal(
        "user", PEOPLE["dave"], PermissionType.READ, create_pseudo_group_if_missing=True)
    page = _page(world, title, True)
    await world["processor"].on_new_records([(page, [permission])])
    return page.id


@pytest.mark.parametrize("cut_short", [False, True], ids=["read_in_full", "read_cut_short"])
async def test_an_address_given_to_a_new_account_takes_nothing_the_old_account_was_granted(
    world: dict[str, Any], cut_short: bool,
) -> None:
    """dave reads "old dave" only through a restriction naming his account. It is deleted and his address given to
    a new account, which a restriction on "new dave" names: the same PipesHub user stays linked, through the new
    account, reads "new dave", and no longer "old dave" (not read again, nothing on it changed) nor a page naming
    the old account read later in that run. bob is untouched, and later syncs take nothing. On a read cut short the
    old account's grants go all the same, its group membership with them, and the group's stored members are kept:
    the space, and so every page in it, waits for the next complete group read to give dave the new account's."""
    processor, connector_id, run = world["processor"], world["connector_id"], world["run"]
    await _link_everyone(world)
    _confluence(world, dave=PEOPLE["dave"])
    await _sync_users_and_groups(world)
    pages = await _write_space_and_pages(world)
    before = {"alice": {"open", "old dave", "new dave"}, "bob": {"open", "bob"}, "dave": {"open", "old dave"}}
    assert await _readers(world, pages) == before

    _confluence(world, dave=NEW_DAVE, cut_short=cut_short)
    await _sync_users_and_groups(world)
    pages["old dave, read after"] = await _restricted_to_old_dave(world, "old dave, read after")

    after = {**before, "dave": {"open", "new dave"}}
    assert await _readers(world, pages) == ({**after, "dave": set()} if cut_short else after)
    links = {u.email: u.source_user_id for u in await processor.get_all_app_users(connector_id)}
    assert links[_email("dave", run)] == NEW_DAVE, "the user stays linked, through the new account"
    assert links[_email("bob", run)] == PEOPLE["bob"]

    # Later syncs, read in full: Confluence still lists the deleted account, but the stored link names the new one.
    remove = processor.remove_user_node_access_to_connector = AsyncMock(
        wraps=processor.remove_user_node_access_to_connector)
    _confluence(world, dave=NEW_DAVE)
    for _ in range(2):
        await _sync_users_and_groups(world)
        assert await _readers(world, pages) == after
    remove.assert_not_awaited()


async def test_an_address_two_users_share_loses_only_the_replaced_accounts_grant(world: dict[str, Any]) -> None:
    """A second PipesHub user, the twin, holds dave's address in other case, linked to its own account, and dave's
    account is replaced, with the real ``on_new_app_users`` (the search shows the new account and the twin's with the
    address). The address changed hands, so the grant written for the replaced account ("old dave", which only its
    restriction gives) goes, as in the Jira Cloud suite. Every user linked before stays linked, nothing else is taken
    away, and the later passes of three change nothing more."""
    processor, graph, connector_id, run = world["processor"], world["graph"], world["connector_id"], world["run"]
    now = get_epoch_timestamp_in_ms()
    twin_key = f"{run}-dave-twin"
    world["user_keys"].append(twin_key)
    assert await graph.batch_upsert_nodes(
        [{"id": twin_key, "userId": f"user-{twin_key}", "orgId": world["org_id"], "email": _email("dave", run).upper(),
          "fullName": "twin", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USERS.value)
    assert await graph.batch_create_edges(
        [{"from_id": twin_key, "from_collection": CollectionNames.USERS.value, "to_id": world["org_id"],
          "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
    assert await graph.batch_create_edges(
        [{"from_id": twin_key, "from_collection": CollectionNames.USERS.value, "to_id": connector_id,
          "to_collection": CollectionNames.APPS.value, "sourceUserId": TWIN, "syncState": "NOT_STARTED",
          "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USER_APP_RELATION.value)
    world["user_ids"]["twin"] = f"user-{twin_key}"
    await _link_everyone(world)
    _confluence(world, dave=PEOPLE["dave"], twin=True)
    await _sync_users_and_groups(world)
    pages = await _write_space_and_pages(world)
    # A grant to dave's address goes to whichever of the two users the email lookup returns: compare with what was.
    as_main = await _readers(world, pages)
    assert "old dave" in as_main["dave"] | as_main["twin"]

    linked_before = {u.id for u in await processor.get_all_app_users(connector_id)}
    remove = processor.remove_user_node_access_to_connector = AsyncMock(return_value=0)
    removed: list[str] = []
    remove_by_address = processor.remove_user_access_to_connector

    async def spy(c: str, email: str, **kw: Any) -> int:  # noqa: ANN401
        removed.append(email.lower())
        return await remove_by_address(c, email, **kw)

    processor.remove_user_access_to_connector = AsyncMock(side_effect=spy)
    expected = {name: pages_read - {"old dave"} if name in ("dave", "twin") else pages_read
                for name, pages_read in as_main.items()}
    _confluence(world, dave=NEW_DAVE, twin=True, emails_shown=True)
    for _ in range(3):
        await _sync_users_and_groups(world)
        assert linked_before <= {u.id for u in await processor.get_all_app_users(connector_id)}, "a link was lost"
        remove.assert_not_awaited()
        after = await _readers(world, pages)
        # Linking the new account moves "new dave" (its pseudo-group) to the user the lookup returns for the address.
        assert {name: after[name] ^ want for name, want in expected.items()
                if after[name] != want} in ({"dave": {"new dave"}}, {"twin": {"new dave"}})
    assert removed == [_email("dave", run)], "the replaced account's grants go once, on the first pass"


async def _add_user(world: dict[str, Any], name: str, email: str, account: str | None = None) -> None:
    """A PipesHub user at ``email``; with ``account``, linked to it as the connector links one."""
    graph, org_id, now = world["graph"], world["org_id"], get_epoch_timestamp_in_ms()
    key = f"{world['run']}-{name}"
    world["user_keys"].append(key)
    world["user_ids"][name] = f"user-{key}"
    assert await graph.batch_upsert_nodes(
        [{"id": key, "userId": f"user-{key}", "orgId": org_id, "email": email, "fullName": name, "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.USERS.value)
    assert await graph.batch_create_edges(
        [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org_id,
          "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
    if account:
        assert await graph.batch_create_edges(
            [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": world["connector_id"],
              "to_collection": CollectionNames.APPS.value, "sourceUserId": account, "syncState": "NOT_STARTED",
              "lastSyncUpdate": now, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.USER_APP_RELATION.value)


def _dave_moved(world: dict[str, Any], *, shown_by: str, cut_short: bool = False, twin: bool = False) -> None:
    """Confluence after dave's account changed its email to dave.new's (the accountId stays). ``shown_by``: the user
    search shows his new address ("search"), or only the group member list does ("group"). ``twin``: the search also
    lists the twin's account, its email hidden."""
    run = world["run"]
    email = {**{n: _email(n, run) for n in PEOPLE}, "dave": _email("dave.new", run)}
    listed = [{"user": {"accountId": acc, "displayName": name,
                        **({"email": email[name]} if name == "dave" and shown_by == "search" else {})}}
              for name, acc in PEOPLE.items()] + ([{"user": {"accountId": TWIN, "displayName": "twin"}}] if twin else [])
    members = [{"accountId": acc, "email": email[name], "accountStatus": "active"} for name, acc in PEOPLE.items()]
    failed = MagicMock(status=500, json=MagicMock(return_value={}))
    ds = MagicMock()
    ds.search_users = AsyncMock(side_effect=[_resp({"results": listed}), failed if cut_short else _resp({"results": []})] * 10)
    ds.get_groups = AsyncMock(return_value=_resp({"results": [{"id": USERS_GROUP, "name": "confluence-users"}]}))
    ds.get_group_members = AsyncMock(return_value=_resp({"results": members}))
    world["connector"]._get_fresh_datasource = AsyncMock(return_value=ds)


@pytest.mark.parametrize("shown_by", ["search", "group"])
async def test_an_account_whose_address_changed_leaves_nothing_at_the_old_address(
    world: dict[str, Any], shown_by: str,
) -> None:
    """dave's account changes its email to dave.new's address. Whoever holds dave's old address in PipesHub reads
    nothing any more and keeps no link; a page restricted to the account reaches the new address once it is read (when
    the search shows the new address, which links it). A user search cut short changes nothing, and the next complete
    one does it. Later syncs withdraw nothing more, and alice and bob keep what they read."""
    processor, connector_id, run = world["processor"], world["connector_id"], world["run"]
    await _link_everyone(world)
    _confluence(world, dave=PEOPLE["dave"])
    await _sync_users_and_groups(world)
    pages = await _write_space_and_pages(world)
    # The space also names dave's account directly, so what his restriction gives does not hang on the group alone.
    space = RecordGroup(
        org_id=world["org_id"], name="Public", external_group_id=SPACE, connector_name=Connectors.CONFLUENCE,
        connector_id=connector_id, group_type=RecordGroupType.CONFLUENCE_SPACES, inherit_permissions=True,
        access_rule=AccessRule.RESTRICTED,
    )
    await processor.on_new_record_groups([(space, [
        Permission(external_id=USERS_GROUP, type=PermissionType.READ, entity_type=EntityType.GROUP),
        await world["connector"]._create_permission_from_principal("user", PEOPLE["dave"], PermissionType.READ)])])
    await _add_user(world, "dave.new", _email("dave.new", run))
    before = await _readers(world, pages)
    assert before["dave"] == {"open", "old dave"} and before["dave.new"] == set()
    withdraw = processor.withdraw_user_from_connector = AsyncMock(wraps=processor.withdraw_user_from_connector)

    _dave_moved(world, shown_by=shown_by, cut_short=True)
    await _sync_users_and_groups(world)
    withdraw.assert_not_awaited()

    _dave_moved(world, shown_by=shown_by)
    await _sync_users_and_groups(world)
    now = await _readers(world, pages)
    assert now["dave"] == set(), "the old address reads nothing"
    assert _email("dave", run) not in {u.email for u in await processor.get_all_app_users(connector_id)}
    assert withdraw.await_count == 1
    assert {n: now[n] for n in ("alice", "bob")} == {n: before[n] for n in ("alice", "bob")}

    pages["old dave, read again"] = await _restricted_to_old_dave(world, "old dave, read again")
    want_new = {"open", "old dave, read again"} if shown_by == "search" else set()
    for _ in range(2):
        _dave_moved(world, shown_by=shown_by)
        await _sync_users_and_groups(world)
        later = await _readers(world, pages)
        assert later["dave"] == set() and later["dave.new"] == want_new
        assert {n: later[n] - {"old dave, read again"} for n in ("alice", "bob")} == {
            n: before[n] for n in ("alice", "bob")}
    assert withdraw.await_count == 1


async def test_an_old_address_two_users_share_keeps_both_links(world: dict[str, Any]) -> None:
    """dave's old address is also the twin's (in other case), linked to its own account: which user held the moved
    account's grants is not known, so nothing is withdrawn, as on main."""
    processor, connector_id, run = world["processor"], world["connector_id"], world["run"]
    await _link_everyone(world)
    _confluence(world, dave=PEOPLE["dave"])
    await _sync_users_and_groups(world)
    await _add_user(world, "twin", _email("dave", run).upper(), TWIN)
    linked_before = {u.id for u in await processor.get_all_app_users(connector_id)}
    processor.withdraw_user_from_connector = AsyncMock(side_effect=AssertionError("nothing is withdrawn"))
    for _ in range(2):
        _dave_moved(world, shown_by="search", twin=True)
        await _sync_users_and_groups(world)
    assert linked_before <= {u.id for u in await processor.get_all_app_users(connector_id)}


@pytest.mark.parametrize("shown_by", ["user search", "group member list"])
async def test_an_external_collaborators_address_given_to_a_new_account_takes_nothing_the_old_account_was_granted(
    world: dict[str, Any], shown_by: str,
) -> None:
    """An external collaborator is saved as a guest, with no org membership, so ``get_all_app_users`` leaves it out.
    Its address passes to a new account, shown by the user search or only by a group's member list: the page
    restricted to the old account is no longer theirs, and their link names the new account."""
    processor, graph, connector_id, run = world["processor"], world["graph"], world["connector_id"], world["run"]
    email = _email("guest", run)
    await _link_everyone(world)
    await processor.on_new_app_users([AppUser(
        app_name=Connectors.CONFLUENCE, connector_id=connector_id, source_user_id="acc-guest", org_id=world["org_id"],
        email=email, full_name="guest", is_active=False, is_guest=True)])
    (guest,) = [link for link in await processor.get_app_user_links(connector_id) if link.email == email]
    world["user_keys"].append(guest.id)
    assert guest.id not in {u.id for u in await processor.get_all_app_users(connector_id)}, "a guest, not a member"
    _confluence(world, dave=PEOPLE["dave"])
    await _sync_users_and_groups(world)
    page = _page(world, "guest page", True)
    await processor.on_new_records([(page, [await world["connector"]._create_permission_from_principal(
        "user", "acc-guest", PermissionType.READ, create_pseudo_group_if_missing=True)])])

    async def guest_holds_page() -> bool:
        return await graph.get_edge(guest.id, CollectionNames.USERS.value, page.id, CollectionNames.RECORDS.value,
                                    CollectionNames.PERMISSION.value, raise_on_error=True) is not None

    assert await guest_holds_page()

    search = shown_by == "user search"
    _confluence(world, dave=PEOPLE["dave"],
                rows=({"accountId": "acc-guest-new", "displayName": "guest", **({"email": email} if search else {})},),
                members=() if search else ({"accountId": "acc-guest-new", "email": email, "accountStatus": "active"},))
    await _sync_users_and_groups(world)

    assert not await guest_holds_page()
    links = {link.id: link.source_user_id for link in await processor.get_app_user_links(connector_id)}
    assert links[guest.id] == "acc-guest-new"
