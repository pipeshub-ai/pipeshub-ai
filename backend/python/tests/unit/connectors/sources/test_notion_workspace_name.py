"""Naming the Notion workspace wherever someone has to pick it on Notion's sign-in page."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.core.base.token_service import oauth_service
from app.connectors.core.base.user_access import (
    STATUS_REVOKED,
    clean_workspace_name,
    create_link,
    delete_all_connections,
    forget_workspace_name,
    get_workspace_name,
    save_workspace_name,
    workspace_path,
)
from app.connectors.core.base.user_access_invites import (
    ConnectRequest,
    send_connect_request,
)
from app.connectors.core.sync.run_context import SyncRunStats, bind_run_stats
from app.connectors.sources.notion.per_user import (
    NotionAccessError,
    check_token_workspace,
    verify_token,
)
from app.sources.client.notion.notion import (
    NotionRESTClientViaOAuth,
    NotionRESTClientViaToken,
)
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.connectors.sources.test_notion_connect_invites import (
    CONFIG_C1,
    _connection,
    _routes,
    _Store,
    _user,
)
from tests.unit.connectors.sources.test_notion_per_user_access import _bot, _connector

_PER_USER = "app.connectors.sources.notion.per_user"
_INVITES = "app.connectors.core.base.user_access_invites"
_CONNECTOR = "app.connectors.sources.notion.connector"


@pytest.mark.parametrize(("given", "shown"), [
    ("  Acme   Inc ", "Acme Inc"),
    ("Acme\r\nBcc: someone", "Acme Bcc: someone"),
    ("Ac\x00me\x1b[31m\u202ecorp", "Acme[31mcorp"),
    ("\u200b\x00 \n", None),
    ("\u200d", None),
    ("\u200c \u200d", None),
    ("\u3164\u3164", None),
    ("\u2800 \u2800", None),
    ("\U0001f469\u200d\U0001f4bb", "\U0001f469\u200d\U0001f4bb"),
    ("x" * 500, "x" * 100),
    (None, None),
    ({"name": "Acme"}, None),
])
def test_a_name_is_one_short_line_without_control_characters(given: object, shown: str | None) -> None:
    assert clean_workspace_name(given) == shown


class TestStoredName:
    async def test_a_name_saved_while_the_connector_is_deleted_is_not_left_behind(self) -> None:
        store = _Store()
        store.connector_deleted = True
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        assert workspace_path("c1") not in store.data

    async def test_kept_until_the_source_names_the_workspace_again(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        await save_workspace_name(store, "c1", "ws-1", None)  # /users/me of a person's sign-in names none
        assert await get_workspace_name(store, "c1") == "Acme"
        await save_workspace_name(store, "c1", "ws-1", "Acme Renamed")
        assert store.data[workspace_path("c1")] == {"workspaceId": "ws-1", "name": "Acme Renamed"}

    async def test_another_workspace_without_a_name_drops_the_old_name(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        assert await get_workspace_name(store, "c1", workspace_id="ws-2") is None
        await save_workspace_name(store, "c1", "ws-2", None)
        assert await get_workspace_name(store, "c1") is None

    async def test_nothing_is_stored_without_a_name_or_a_workspace(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", None)
        await save_workspace_name(store, "c1", None, "Acme")
        assert store.data == {}

    async def test_a_store_outage_reads_as_unknown_and_fails_nobody(self) -> None:
        store = MagicMock(get_config=AsyncMock(side_effect=ConnectionError), update_config=AsyncMock(side_effect=ConnectionError))
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        assert await get_workspace_name(store, "c1") is None

    async def test_it_is_dropped_when_the_sign_in_is_replaced_even_if_the_store_is_down(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        await forget_workspace_name(store, "c1")
        assert store.data == {}
        await forget_workspace_name(MagicMock(delete_config=AsyncMock(side_effect=ConnectionError)), "c1")

    async def test_a_name_the_store_would_not_delete_is_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        store.delete_config = AsyncMock(return_value=False)
        await forget_workspace_name(store, "c1")
        logged_line(caplog.records, logging.WARNING, "kept the workspace name of connector c1")
        assert_not_logged(caplog.records, "Acme")

    async def test_it_goes_with_the_connector(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        assert await delete_all_connections(store, "c1") is True
        assert workspace_path("c1") not in store.data


def test_the_token_response_keeps_the_workspace_and_the_stored_credentials_do_not() -> None:
    token = oauth_service.OAuthToken.from_dict({"access_token": "at", "workspace_id": "ws-1", "workspace_name": "Acme"})
    assert (token.workspace_id, token.workspace_name) == ("ws-1", "Acme")
    assert "workspace_name" not in token.to_dict() and "workspace_id" not in token.to_dict()


class TestConnectRequest:
    async def _send(self, store: _Store, *, source: str = "Notion", connector: str = "Team Notion",
                    reconnect: bool = False, sign_in: bool = True) -> tuple[dict, dict]:
        notifications = MagicMock(publish_notification=AsyncMock(return_value=True))
        with patch(f"{_INVITES}.get_configured_frontend_base_url", new=AsyncMock(return_value="https://ph.example")), \
                patch(f"{_INVITES}._send_email", new=AsyncMock(return_value=True)) as mail:
            await send_connect_request(
                ConnectRequest(org_id="org-1", connector_id="c1", connector_name=connector, source_name=source,
                               user_id="u1", email="u1@acme.com", reconnect=reconnect, sign_in=sign_in),
                config_service=store, notification_service=notifications, logger=MagicMock(), now_ms=0,
            )
        return notifications.publish_notification.await_args.kwargs, mail.await_args.kwargs

    @pytest.mark.parametrize("reconnect", [False, True])
    async def test_the_notification_and_the_email_name_the_workspace(self, reconnect: bool) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        note, mail = await self._send(store, reconnect=reconnect)
        verb = "Reconnect" if reconnect else "Connect"
        assert note["title"] == f"{verb} your Notion account for the Acme workspace"
        assert note["message"].endswith("Choose the Acme workspace when Notion asks.")
        assert mail["subject"] == f"{verb} your Notion account to PipesHub: Acme workspace"
        assert mail["template_data"]["workspaceName"] == "Acme" and mail["template_data"]["asksForWorkspace"] is True

    async def test_an_unknown_name_says_who_can_tell(self) -> None:
        note, mail = await self._send(_Store())
        assert note["title"] == "Connect your Notion account for the Team Notion connector"
        assert note["message"].endswith(
            "Notion may ask which workspace to choose. Your admin can tell you which one the Team Notion connector uses.")
        assert "Notion workspace" not in note["message"]  # the connector's stand-in name is never shown
        assert mail["template_data"]["workspaceName"] is None

    @pytest.mark.parametrize(("name", "ending"), [
        ("Acme", "Create the token in the Acme workspace."),
        (None, "Your admin can tell you which Notion workspace the Team Notion connector uses."),
    ])
    async def test_a_token_connector_never_says_notion_will_ask(self, name: str | None, ending: str) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", name)
        note, mail = await self._send(store, sign_in=False)
        assert note["message"].endswith(ending) and "asks" not in note["message"]
        assert mail["template_data"]["pastesToken"] is True

    async def test_a_name_that_says_workspace_or_connector_is_not_doubled(self) -> None:
        store = _Store()
        note, mail = await self._send(store, connector="Notion connector")
        assert note["title"] == "Connect your Notion account for Notion connector"
        assert note["message"].endswith("Your admin can tell you which one Notion connector uses.")
        assert mail["template_data"]["connectorPhrase"] == "Notion connector"
        await save_workspace_name(store, "c1", "ws-1", "Acme Workspace")
        note, mail = await self._send(store)
        assert note["title"] == "Connect your Notion account for Acme Workspace"
        assert note["message"].endswith("Choose Acme Workspace when Notion asks.")
        assert mail["subject"].endswith(": Acme Workspace") and mail["template_data"]["addNoun"] is False

    async def test_a_stored_name_cannot_break_the_subject(self) -> None:
        store = _Store()
        store.data[workspace_path("c1")] = {"workspaceId": "ws-1", "name": "Acme\r\nBcc: x" + "y" * 500}
        _, mail = await self._send(store)
        assert "\r" not in mail["subject"] and "\n" not in mail["subject"] and len(mail["subject"]) < 200

    async def test_a_source_without_workspaces_is_unchanged(self) -> None:
        note, mail = await self._send(_Store(), source="Other")
        assert note["title"] == "Connect your Other account"
        assert note["message"] == "Connect your Other account to see your Other pages in PipesHub search and chat."
        assert mail["subject"] == "Connect your Other account to PipesHub"
        assert mail["template_data"]["asksForWorkspace"] is False


class TestWrongWorkspace:
    @pytest.mark.parametrize(("name", "signed_in", "message"), [
        ("Acme", True, "You chose a different Notion workspace. Try again and choose the Acme workspace when Notion asks."),
        (None, True, "You chose a different Notion workspace from the one the Eng connector uses. "
                     "Ask your admin which one to choose, then try again."),
        ("Acme", False, "This token belongs to a different Notion workspace. "
                        "Create a token in the Acme workspace and try again."),
        (None, False, "This token belongs to a different Notion workspace from the one the Eng connector uses. "
                      "Ask your admin which one it is, then try again."),
    ])
    def test_the_message_names_the_right_workspace(self, name: str | None, signed_in: bool, message: str) -> None:
        with pytest.raises(NotionAccessError) as refused:
            check_token_workspace(_bot("ws-2"), connector_workspace_id="ws-1", connector_id="c1", logger=MagicMock(),
                                  workspace_name=name, connector_name="Eng", signed_in=signed_in)
        assert str(refused.value) == message


    def test_a_name_that_says_workspace_or_connector_is_not_doubled(self) -> None:
        for name, message in (
            ("Acme Workspace", "choose Acme Workspace when Notion asks"),
            (None, "from the one Notion connector uses"),
        ):
            with pytest.raises(NotionAccessError, match=message):
                check_token_workspace(_bot("ws-2"), connector_workspace_id="ws-1", connector_id="c1",
                                      logger=MagicMock(), workspace_name=name, connector_name="Notion connector",
                                      signed_in=True)


class TestVerifyToken:
    async def _verify(self, store: _Store, me: dict, admin: dict, sign_in: object = None):  # noqa: ANN202
        def answer(body: dict) -> SimpleNamespace:
            return SimpleNamespace(status_code=200, success=True, error=None, data=SimpleNamespace(json=lambda: body))

        user_client, admin_client = MagicMock(), MagicMock()
        user_client.get_client.return_value.close = admin_client.get_client.return_value.close = AsyncMock()
        sources = {
            user_client: MagicMock(retrieve_bot_user=AsyncMock(return_value=answer(me))),
            admin_client: MagicMock(retrieve_bot_user=AsyncMock(return_value=answer(admin))),
        }
        client = MagicMock(return_value=user_client, build_from_services=AsyncMock(return_value=admin_client))
        with patch(f"{_PER_USER}.NotionClient", client), patch(f"{_PER_USER}.NotionRESTClientViaToken"), \
                patch(f"{_PER_USER}.NotionDataSource", side_effect=sources.__getitem__):
            return await verify_token("tok", connector_id="c1", config_service=store, logger=MagicMock(),
                                      connector_name="Eng", sign_in=sign_in)

    async def test_a_persons_sign_in_fills_in_a_name_never_stored(self) -> None:
        """A connector signed in before the name was kept: the first matching sign-in provides it."""
        store = _Store()
        sign_in = SimpleNamespace(workspace_id="ws-1", workspace_name="Acme")
        await self._verify(store, _bot("ws-1"), _bot("ws-1"), sign_in)
        assert await get_workspace_name(store, "c1") == "Acme"

    async def test_the_integrations_own_name_wins_and_is_kept_current(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Old")
        admin = _bot("ws-1")
        admin["bot"]["workspace_name"] = "New"
        await self._verify(store, _bot("ws-1"), admin)
        assert await get_workspace_name(store, "c1") == "New"

    async def test_a_name_an_admin_reconnect_just_stored_is_not_replaced_by_the_old_one(self) -> None:
        """The workspace checked was read before an admin signed the connector in to another one."""
        store = _Store()
        await save_workspace_name(store, "c1", "ws-2", "Newly chosen")
        admin = _bot("ws-1")
        admin["bot"]["workspace_name"] = "Left behind"
        await self._verify(store, _bot("ws-1"), admin)
        assert store.data[workspace_path("c1")] == {"workspaceId": "ws-2", "name": "Newly chosen"}

    async def test_the_wrong_workspace_is_refused_by_name_and_leaves_no_trace(self) -> None:
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        wrong = _bot("ws-2")
        wrong["bot"]["workspace_name"] = "Personal"
        with pytest.raises(NotionAccessError, match="choose the Acme workspace"):
            await self._verify(store, wrong, _bot("ws-1"), SimpleNamespace(workspace_id="ws-2", workspace_name="Personal"))
        assert store.data == {workspace_path("c1"): {"workspaceId": "ws-1", "name": "Acme"}}


async def test_the_sync_stores_the_name_notion_gives_and_never_the_stand_in() -> None:
    connector = _connector()
    connector.config_service = _Store()
    connector.connector_id = "c1"
    bot = _bot("ws-1")
    bot["bot"]["workspace_name"] = None
    response = SimpleNamespace(success=True, data=SimpleNamespace(json=lambda: bot))
    datasource = MagicMock(retrieve_bot_user=AsyncMock(return_value=response))
    with patch.object(connector, "_get_fresh_datasource", new=AsyncMock(return_value=datasource)):
        await connector._ensure_workspace_from_bot(refresh=True)
        assert connector.config_service.data == {}  # the record group's stand-in name is not a name
        bot["bot"]["workspace_name"] = "Acme"
        await connector._ensure_workspace_from_bot(refresh=True)
    assert await get_workspace_name(connector.config_service, "c1") == "Acme"


class TestWhoIsTold:
    async def test_the_connect_link_page_is_told_the_name(self) -> None:
        routes = _routes()
        store = _Store()
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        link = SimpleNamespace(org_id="org-1", user_id="u1", connector_id="c1", expires_at=1)
        app = {"name": "Eng", "type": "Notion", "config": {}}
        with patch.object(routes, "_config_service", return_value=store), \
                patch.object(routes, "_open_link", new=AsyncMock(return_value=link)), \
                patch.object(routes, "_link_target", new=AsyncMock(return_value=(_user("u1"), app))):
            info = await routes.connect_link_info(MagicMock(), token="t", graph_provider=AsyncMock())
        assert info["workspaceName"] == "Acme"

    async def test_the_members_list_is_told_the_name(self) -> None:
        routes = _routes()
        store = _Store()
        store.data["/services/connectors/c1/config"] = {"sync": {"accessMode": "per_user"}}
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        graph = AsyncMock()
        graph.get_filtered_connector_instances.return_value = ([{"_key": "c1", "name": "Eng", "type": "Notion"}], 1)
        request = MagicMock()
        request.state.user = {"userId": "u1"}
        with patch.object(routes, "current_org_id", return_value="org-1"), \
                patch.object(routes, "get_user_or_503", new=AsyncMock(return_value=_user("u1"))), \
                patch.object(routes, "_config_service", return_value=store):
            result = await routes.list_my_per_user_connectors(request, graph_provider=graph)
        assert [c["workspaceName"] for c in result["connectors"]] == ["Acme"]


class TestTheSync:
    async def _pass(self, workspace_id: str) -> tuple:
        connector = _connector()
        connector.config_service = _Store()
        connector.config_service.data["/services/connectors/notion-1/config"] = {"sync": {"accessMode": "per_user"}}
        await save_workspace_name(connector.config_service, "notion-1", "ws-1", "Acme")
        response = SimpleNamespace(status_code=200, success=True,
                                   data=SimpleNamespace(json=lambda: _bot(workspace_id)))
        datasource = MagicMock(retrieve_bot_user=AsyncMock(return_value=response))
        connector._get_fresh_datasource = AsyncMock(return_value=datasource)
        connector._sync_objects_by_type = AsyncMock()
        connector._reconcile_user_view = AsyncMock(return_value=True)
        connector._refresh_touched_data_sources = connector._sweep_placeholder_records = AsyncMock()
        connector._ask_to_connect = AsyncMock()
        connection = _connection()
        bind_run_stats(SyncRunStats())
        with patch(f"{_CONNECTOR}.save_connection", new=AsyncMock(return_value=True)), \
                patch(f"{_CONNECTOR}.get_connection", new=AsyncMock(return_value=_connection())), \
                patch(f"{_CONNECTOR}.get_workspace_name", new=AsyncMock(wraps=get_workspace_name)) as read:
            await connector._run_user_pass(connection, SimpleNamespace(id="user-node"))
        return connector, connection, read

    async def test_the_name_is_kept_for_the_person_and_out_of_the_log(self) -> None:
        connector, connection, _ = await self._pass("ws-2")
        assert connection.status == STATUS_REVOKED and "Acme workspace" in connection.last_error
        assert "Acme" not in str(connector.logger.mock_calls)

    async def test_the_name_is_read_only_for_a_token_of_another_workspace(self) -> None:
        _, connection, read = await self._pass("ws-1")
        assert connection.active
        read.assert_not_awaited()


@pytest.mark.parametrize(("client", "sign_in"), [(NotionRESTClientViaOAuth, True), (NotionRESTClientViaToken, False)])
async def test_the_syncs_own_invite_says_whether_notion_will_ask(client: type, sign_in: bool) -> None:
    connector = _connector()
    connector.config_service = _Store()  # the connector's config cannot be read: get_config answers None
    connector.notion_client.get_client.return_value = MagicMock(spec=client)
    with patch(f"{_CONNECTOR}.send_connect_request", new=AsyncMock(return_value=(True, True))) as send:
        await connector._ask_to_connect("u1", "u1@acme.com", reconnect=False)
    assert send.await_args.args[0].sign_in is sign_in


class TestAConnectLinkThatNoLongerOpens:
    """The real checks: only the stores are stand-ins."""

    async def _info(self, *, created_at: int = 10**13, member: bool = True, limit: list | None = None) -> dict:
        routes = _routes()
        store = _Store()
        store.data[CONFIG_C1] = {"sync": {"accessMode": "per_user"}, "auth": {"authType": "OAUTH"}}
        await save_workspace_name(store, "c1", "ws-1", "Acme")
        token = await create_link(store, "c1", "u1", "org-1", now_ms=created_at)
        app = {"_key": "c1", "name": "Eng", "type": "Notion", "scope": "team",
               **({"accessLimit": {"users": ["someone"]}} if limit is not None else {})}
        graph = AsyncMock()
        graph.get_document.return_value = app
        graph.get_user_by_user_id.return_value = _user("u1", **({} if member else {"isActive": False}))
        graph.get_user_connector_instances.return_value = limit or []
        request = MagicMock()
        request.app.container.config_service.return_value = store
        request.app.state.connector_registry.belongs_to_org = AsyncMock(return_value=True)
        return await routes.connect_link_info(request, token=token, graph_provider=graph)

    async def test_a_live_link_is_given_the_name(self) -> None:
        assert (await self._info())["workspaceName"] == "Acme"
        assert (await self._info(limit=[{"id": "c1"}]))["workspaceName"] == "Acme"

    @pytest.mark.parametrize("why", [{"created_at": 0}, {"member": False}, {"limit": []}],
                             ids=["expired", "removed member", "outside the access limit"])
    async def test_it_is_told_nothing(self, why: dict) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._info(**why)
        assert refused.value.status_code == 404 and "Acme" not in str(refused.value.detail)
