"""link_new_users runs each connector's own user steps and leaves a sync's bookkeeping alone."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    ConfluenceDataCenterConnector,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)


@pytest.mark.asyncio
async def test_no_steps_is_a_noop() -> None:
    c = MagicMock(user_link_steps=())
    assert await BaseConnector.link_new_users(c) is None


def _linking(steps: tuple[str, ...]) -> MagicMock:
    from functools import partial

    c = MagicMock(user_link_steps=steps, scope="team", _user_listing=None)
    c.drop_authenticator_link_if_listed = AsyncMock()
    c.removing_listed_authenticator_link_on_failure = partial(
        BaseConnector.removing_listed_authenticator_link_on_failure, c,
    )
    return c


@pytest.mark.asyncio
async def test_steps_run_in_order() -> None:
    calls: list[str] = []
    c = _linking(("a", "b"))
    c.a = AsyncMock(side_effect=lambda: calls.append("a"))
    c.b = AsyncMock(side_effect=lambda: calls.append("b"))
    await BaseConnector.link_new_users(c)
    assert calls == ["a", "b"]


@pytest.mark.asyncio
async def test_an_authenticator_the_steps_listed_loses_their_link() -> None:
    # As after a full sync's user step: otherwise the link would stay until the next full sync.
    listing = object()
    c = _linking(("a",))
    c.a = AsyncMock(side_effect=lambda: setattr(c, "_user_listing", listing))

    await BaseConnector.link_new_users(c)

    c.drop_authenticator_link_if_listed.assert_awaited_once_with(listing)


@pytest.mark.asyncio
async def test_a_failing_step_still_applies_what_was_listed_and_fails() -> None:
    listing = object()
    c = _linking(("a", "b"))

    def fail() -> None:
        c._user_listing = listing
        raise RuntimeError("page 2 failed")

    c.a = AsyncMock(side_effect=fail)
    c.b = AsyncMock()

    with pytest.raises(RuntimeError):
        await BaseConnector.link_new_users(c)

    c.b.assert_not_awaited()
    c.drop_authenticator_link_if_listed.assert_awaited_once_with(listing)


@pytest.mark.asyncio
async def test_personal_connector_never_links_other_users() -> None:
    # Jira Cloud/DC Personal inherit the team steps; their records inherit the app, so a
    # link pass would give every matched Jira user the creator's personal records.
    from app.connectors.core.registry.connector_builder import ConnectorScope
    c = MagicMock(user_link_steps=("a",), scope=ConnectorScope.PERSONAL.value)
    c.a = AsyncMock()
    await BaseConnector.link_new_users(c)
    c.a.assert_not_awaited()


def test_confluence_data_center_links_with_its_user_and_group_steps() -> None:
    assert ConfluenceDataCenterConnector.user_link_steps == ("_sync_users", "_sync_user_groups")


def test_confluence_cloud_withdraws_inactive_users_as_its_last_link_step() -> None:
    assert ConfluenceConnector.user_link_steps == ("_sync_users", "_sync_user_groups", "_reconcile_inactive_app_users")


def _jira(cls: type) -> MagicMock:
    c = MagicMock()
    c._keep_sync_state = lambda *names: BaseConnector._keep_sync_state(c, *names)
    c._SYNC_STATE = cls._SYNC_STATE
    c._kept_unread_access = True
    c.kept_unread_access = False
    c._kept_after_refusal = [("projects", "")]
    c._user_read_unfinished = True
    c._user_bulk_forbidden = True
    c._group_bulk_forbidden = False
    c._app_roles_unread = True
    c._projects_naming_unread_roles = {"P"}
    c._dc_name_to_source_id = {"x": "y"}
    c.data_entities_processor.get_app_user_links = AsyncMock(side_effect=lambda _cid: [
        SimpleNamespace(id=u.id, source_user_id=u.source_user_id, email=u.email) for u in c._stored_app_users])

    async def fetch() -> list:
        c._kept_unread_access = c._user_read_unfinished = False  # what a fetch does to the flags
        c.kept_unread_access = True
        c._kept_after_refusal.append(("x", "y"))
        return ["u"]

    c._fetch_users = fetch
    c._app_roles_mapping = None
    c._fetch_application_roles_to_groups_mapping = AsyncMock(return_value={"jira-software": []})

    async def licensed(users: list, mapping: dict) -> list:
        return [u for u in users if u == "u"]

    c._keep_licensed_users = licensed
    c._sync_user_groups = AsyncMock(return_value={"g": ["u"]})
    c._project_keys_filter = lambda: (None, None)
    c._list_projects_with_filter = AsyncMock(return_value=[{"key": "P"}])
    c._fetch_filtered_projects = AsyncMock(return_value=([(MagicMock(short_name="P"), None)], [{"key": "P"}]))
    c._sync_project_roles = AsyncMock()
    c._sync_project_lead_roles = AsyncMock()
    c.data_entities_processor.on_new_app_users = AsyncMock()
    c._link_app_users = lambda users, *_links: c.data_entities_processor.on_new_app_users(users)
    c._without_unproven_handovers = AsyncMock(side_effect=lambda users: (users, []))
    c._note_newly_listed = AsyncMock(return_value=[])
    c._read_server_version = AsyncMock()
    return c


@pytest.mark.asyncio
async def test_jira_cloud_pass_writes_users_groups_roles_and_keeps_the_sync_state() -> None:
    c = _jira(JiraConnector)
    await JiraConnector._link_users_groups_and_roles(c)
    c.data_entities_processor.on_new_app_users.assert_awaited_once_with(["u"])
    c._sync_user_groups.assert_awaited_once_with(["u"])
    c._sync_project_roles.assert_awaited_once_with(["P"], ["u"], {"g": ["u"]})
    c._sync_project_lead_roles.assert_awaited_once_with([{"key": "P"}], ["u"])
    c._fetch_filtered_projects.assert_not_awaited()  # no permission scheme reads in a link pass
    assert (c._kept_unread_access, c._user_read_unfinished, c._app_roles_unread) == (True, True, True)
    assert c.kept_unread_access is False
    assert c._kept_after_refusal == [("projects", "")]
    assert c._projects_naming_unread_roles == {"P"}
    assert c._app_roles_mapping is None  # the pass leaves the full sync's mapping as it found it


@pytest.mark.asyncio
async def test_jira_cloud_pass_takes_the_old_accounts_grants_before_linking_a_new_account_with_its_address() -> None:
    """A link pass between syncs is the first to see a deleted account's address on a new account: it, not the next
    sync (which finds the new account already linked), removes what the old account was granted."""
    from functools import partial

    from app.config.constants.arangodb import Connectors
    from app.models.entities import AppUser

    old = AppUser(id="n", app_name=Connectors.JIRA, connector_id="c", source_user_id="old", email="d@x.com", full_name="d")
    new = AppUser(app_name=Connectors.JIRA, connector_id="c", source_user_id="new", email="d@x.com", full_name="d")
    c = _jira(JiraConnector)
    c.connector_id = "c"
    c._stored_app_users = [old]
    c._fetch_users = AsyncMock(return_value=[new])
    c._keep_licensed_users = AsyncMock(side_effect=lambda users, _mapping: users)
    order = MagicMock()
    order.attach_mock(AsyncMock(), "remove")
    order.attach_mock(AsyncMock(), "link")
    c.data_entities_processor.remove_user_node_access_to_connector = order.remove
    c.data_entities_processor.on_new_app_users = order.link
    c._link_app_users = partial(JiraConnector._link_app_users, c)

    await JiraConnector._link_users_groups_and_roles(c)

    assert [m[0] for m in order.mock_calls] == ["remove", "link"]
    order.remove.assert_awaited_once_with("c", "n")


@pytest.mark.asyncio
async def test_jira_cloud_pass_queues_a_new_holder_already_linked_elsewhere_for_the_next_syncs_reread() -> None:
    """The link pass between syncs moves an address to an account linked at another address: that account is saved
    for the next sync's reread before the old holder's grants go, and the address it left (y@x.com, listed with
    nobody after a complete read) is withdrawn."""
    import json
    from functools import partial

    from app.config.constants.arangodb import Connectors
    from app.models.entities import AppUser

    a = AppUser(id="nx", app_name=Connectors.JIRA, connector_id="c", source_user_id="A", email="x@x.com", full_name="a")
    b_before = AppUser(id="ny", app_name=Connectors.JIRA, connector_id="c", source_user_id="B", email="y@x.com", full_name="b")
    b_now = AppUser(app_name=Connectors.JIRA, connector_id="c", source_user_id="B", email="x@x.com", full_name="b")
    c = _jira(JiraConnector)
    c.connector_id = "c"
    c._stored_app_users = [a, b_before]
    c._fetch_users = AsyncMock(return_value=[b_now])
    c._keep_licensed_users = AsyncMock(side_effect=lambda users, _mapping: users)
    order = MagicMock()
    order.attach_mock(AsyncMock(return_value={}), "read")
    order.attach_mock(AsyncMock(), "save")
    order.attach_mock(AsyncMock(), "remove")
    order.attach_mock(AsyncMock(), "link")
    order.attach_mock(AsyncMock(), "withdraw")
    c._directory_read_complete = lambda: True
    c.issues_sync_point.read_sync_point = order.read
    c.issues_sync_point.update_sync_point = order.save
    c.data_entities_processor.remove_user_node_access_to_connector = order.remove
    c.data_entities_processor.on_new_app_users = order.link
    c.data_entities_processor.withdraw_user_from_connector = order.withdraw
    c._note_people_to_reread = partial(JiraConnector._note_people_to_reread, c)
    c._link_app_users = partial(JiraConnector._link_app_users, c)

    await JiraConnector._link_users_groups_and_roles(c)

    assert [m[0] for m in order.mock_calls if m[0] != "read"] == ["save", "remove", "withdraw", "link"]
    order.save.assert_awaited_once_with("people_reread", {"accounts": json.dumps(["B"]), "generation": 1, "base": 0})
    order.withdraw.assert_awaited_once_with("c", "ny")


@pytest.mark.asyncio
async def test_jira_cloud_pass_links_only_users_with_product_access() -> None:
    c = _jira(JiraConnector)
    c._fetch_users = AsyncMock(return_value=["u", "unlicensed"])
    await JiraConnector._link_users_groups_and_roles(c)
    c.data_entities_processor.on_new_app_users.assert_awaited_once_with(["u"])
    c._sync_user_groups.assert_awaited_once_with(["u"])


@pytest.mark.asyncio
async def test_jira_cloud_pass_keeps_stored_roles_when_groups_were_unreadable() -> None:
    c = _jira(JiraConnector)
    c._sync_user_groups = AsyncMock(return_value=None)
    await JiraConnector._link_users_groups_and_roles(c)
    c._sync_project_roles.assert_not_awaited()


@pytest.mark.asyncio
async def test_jira_data_center_pass_keeps_the_sync_state() -> None:
    c = _jira(JiraDataCenterConnector)
    c._fetch_users = AsyncMock(return_value=["u", "unlicensed"])
    c._eligible_users = AsyncMock(side_effect=lambda users: [u for u in users if u == "u"])
    await JiraDataCenterConnector._link_users_and_groups(c)
    c.data_entities_processor.on_new_app_users.assert_awaited_once_with(["u"])
    c._sync_user_groups.assert_awaited_once_with(["u"])
    assert (c._kept_unread_access, c._user_read_unfinished, c._app_roles_unread) == (True, True, True)
    assert c.kept_unread_access is False
    assert c._kept_after_refusal == [("projects", "")]
    assert c._dc_name_to_source_id == {"x": "y"}
    assert c._projects_naming_unread_roles == {"P"}


@pytest.mark.asyncio
async def test_personal_sync_withdraws_every_app_user_but_the_creator() -> None:
    c = MagicMock(creator_email="Alice@x.com", connector_id="c1")
    alice, bob = MagicMock(email="alice@x.com"), MagicMock(email="bob@x.com")
    c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[alice, bob])
    c.data_entities_processor.withdraw_app_user_access = AsyncMock()
    await BaseConnector.withdraw_app_users_except_creator(c)
    c.data_entities_processor.withdraw_app_user_access.assert_awaited_once_with("c1", [bob])


@pytest.mark.asyncio
async def test_personal_cleanup_without_a_creator_email_withdraws_everyone() -> None:
    c = MagicMock(creator_email=None, connector_id="c1")
    bob = MagicMock(email="bob@x.com")
    c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[bob])
    c.data_entities_processor.withdraw_app_user_access = AsyncMock()
    await BaseConnector.withdraw_app_users_except_creator(c)
    c.data_entities_processor.withdraw_app_user_access.assert_awaited_once_with("c1", [bob])


@pytest.mark.asyncio
async def test_a_failed_personal_cleanup_stops_the_sync() -> None:
    # Content written after it would reach the links it could not remove.
    c = MagicMock(creator_email="alice@x.com", connector_id="c1")
    c.data_entities_processor.get_all_app_users = AsyncMock(side_effect=RuntimeError("graph down"))
    with pytest.raises(RuntimeError, match="graph down"):
        await BaseConnector.withdraw_app_users_except_creator(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
@pytest.mark.parametrize(("refused", "kept"), [([("user_groups", "")], True), ([], False)])
async def test_access_kept_after_a_refusal_keeps_an_access_limit(cls: type, refused: list, kept: bool) -> None:
    """Kept, not read: the full sync is complete for the unlink, but it does not end an access limit."""
    c = MagicMock(_kept_after_refusal=refused, kept_unread_access=False, _keep_stored_user_groups=AsyncMock())
    await cls._note_kept_after_refusal(c, [])
    assert c.kept_unread_access is kept
