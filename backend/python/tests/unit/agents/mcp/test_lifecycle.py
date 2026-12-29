"""MCP data goes away with what it belongs to (`app.agents.mcp.lifecycle`)."""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.mcp import lifecycle
from tests.support.mcp_tool_rule_layer import FakeLayer, install
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService


def _instance(instance_id: str, *, org: str = "org-1", owner: str = "admin-1", scope: str | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "_id": instance_id, "orgId": org, "createdBy": owner, "name": instance_id,
        "transport": "streamable_http", "authMode": "oauth", "isCustom": True, "createdAt": 1, "updatedAt": 1,
    }
    if scope:
        record["scope"] = scope
    return record


def _cred(org: str = "org-1") -> dict[str, Any]:
    return {"isAuthenticated": True, "orgId": org, "oauthTokens": {"accessToken": "a", "refreshToken": "r"}}


def _store() -> FakeConfigService:
    return FakeConfigService({
        # org-1: an org server and two personal ones
        "/services/mcp/instances/gh": _instance("gh"),
        "/services/mcp/user-instances/org-1/u-alice/alice-own": _instance("alice-own", owner="u-alice", scope="personal"),
        "/services/mcp/user-instances/org-1/u-bob/bob-own": _instance("bob-own", owner="u-bob", scope="personal"),
        "/services/mcp/credentials/gh/u-alice": _cred(),
        "/services/mcp/credentials/gh/u-alice/dcr-client": {"clientId": "c"},
        "/services/mcp/credentials/gh/u-bob": _cred(),
        "/services/mcp/credentials/gh/_shared": {"isAuthenticated": True},
        "/services/mcp/credentials/gh/agent-1": _cred(),
        "/services/mcp/credentials/alice-own/u-alice": _cred(),
        "/services/mcp/oauth-clients/alice-own": {"clientId": "static"},
        "/services/mcp/logos/alice-own": {"dataUrl": "data:image/png;base64,AA=="},
        "/services/mcp/logos/gh": {"dataUrl": "data:image/png;base64,AA=="},
        "/services/mcp/credentials/bob-own/u-bob": _cred(),
        # org-2: must never be touched
        "/services/mcp/instances/other": _instance("other", org="org-2"),
        "/services/mcp/credentials/other/u-alice": _cred("org-2"),
        "/services/mcp/logos/other": {"dataUrl": "data:image/png;base64,AA=="},
        "/services/mcp/user-instances/org-2/u-zed/zed-own": _instance("zed-own", org="org-2", owner="u-zed", scope="personal"),
    })


@pytest.fixture
def refresh_service() -> Any:  # noqa: ANN401
    service = MagicMock()
    with patch.object(lifecycle, "_refresh_service", return_value=service):
        yield service


class TestRemoveUserMcpData:
    async def test_everything_of_the_deleted_user_goes_and_nothing_else(self, refresh_service: MagicMock) -> None:
        store = _store()

        removed = await lifecycle.remove_user_mcp_data(store, "org-1", "u-alice")

        gone = {
            "/services/mcp/user-instances/org-1/u-alice/alice-own",
            "/services/mcp/credentials/alice-own/u-alice",
            "/services/mcp/oauth-clients/alice-own",
            "/services/mcp/logos/alice-own",
            "/services/mcp/credentials/gh/u-alice",
            "/services/mcp/credentials/gh/u-alice/dcr-client",
        }
        assert gone <= set(removed)
        assert not gone & store.data.keys()
        for kept in (
            "/services/mcp/credentials/gh/u-bob", "/services/mcp/credentials/gh/_shared",
            "/services/mcp/credentials/gh/agent-1", "/services/mcp/credentials/bob-own/u-bob",
            # An org server's logo stays when one of its users goes.
            "/services/mcp/logos/gh",
            # Same user id in another org: not this org's data.
            "/services/mcp/credentials/other/u-alice",
        ):
            assert kept in store.data
        refresh_service.cancel_refresh_task.assert_any_call("/services/mcp/credentials/gh/u-alice")
        refresh_service.cancel_refresh_tasks_for_instance.assert_any_call("alice-own")


    @pytest.mark.parametrize("marked", [False, True])
    async def test_deleting_the_creator_removes_a_credential_at_their_path_even_a_shared_one(
        self, refresh_service: MagicMock, marked: bool,
    ) -> None:
        shared = {**_instance("search"), "authMode": "api_token", "useAdminAuth": True, "createdBy": "u-alice"}
        if marked:
            shared["sharedCredentialSlot"] = True
        store = FakeConfigService({
            "/services/mcp/instances/search": shared,
            "/services/mcp/credentials/search/u-alice": _cred(),
            "/services/mcp/credentials/search/_shared": _cred(),
        })

        await lifecycle.remove_user_mcp_data(store, "org-1", "u-alice")

        # Unmarked, the creator's path holds the old shared credential: it goes with its creator, as the
        # control plane revokes the creator's binding too. The `_shared` slot is the org's and stays.
        assert "/services/mcp/credentials/search/u-alice" not in store.data
        assert "/services/mcp/credentials/search/_shared" in store.data


class TestRemoveOwnerCredentials:
    async def test_a_deleted_agent_loses_only_its_own_credentials(self, refresh_service: MagicMock) -> None:
        store = _store()

        removed = await lifecycle.remove_owner_credentials(store, "org-1", "agent-1")

        assert removed == ["/services/mcp/credentials/gh/agent-1"]
        assert "/services/mcp/credentials/gh/u-bob" in store.data
        refresh_service.cancel_refresh_task.assert_called_once_with("/services/mcp/credentials/gh/agent-1")


class TestRemoveOrgMcpData:
    async def test_every_server_of_the_org_goes_and_other_orgs_stay(self, refresh_service: MagicMock) -> None:
        store = _store()

        await lifecycle.remove_org_mcp_data(store, "org-1")

        assert not [k for k in store.data if "/gh" in k or "alice-own" in k or "bob-own" in k]
        assert "/services/mcp/instances/other" in store.data
        assert "/services/mcp/credentials/other/u-alice" in store.data
        assert "/services/mcp/logos/other" in store.data
        assert "/services/mcp/user-instances/org-2/u-zed/zed-own" in store.data


def _with_unreadable(store: FakeConfigService, *keys: str) -> FakeConfigService:
    """Reads of `keys` raise as an undecryptable value does while it is stored; deletes and listings work (they read
    nothing)."""
    from app.utils.encryption.encryption_service import SecretUnavailable

    real_get = store.get_config

    async def get_config(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if key in keys and key in store.data:
            raise SecretUnavailable(key, "tag_failure")
        return await real_get(key, *args, **kwargs)

    store.get_config = get_config  # type: ignore[method-assign]
    return store


_BROKEN = "/services/mcp/instances/broken"


class _RecoverableUnreadable(FakeConfigService):
    """`_BROKEN` can't be read; the unreadable-record recovery removes it and leaves every other record."""

    async def delete_unreadable_config(self, key: str, *, impact: Any) -> bool:  # noqa: ANN401
        if key != _BROKEN:
            return False
        await impact()
        self.data.pop(key)
        return True


class TestUnreadableRecords:
    """A deleted user's or org's data goes even when some records cannot be read: the readable ones as usual, an
    unreadable personal one (its path names its owner) outright with its credentials. An unreadable org-wide record,
    whose key does not name its org, is kept."""

    async def test_a_user_with_an_unreadable_personal_server_loses_everything(self, refresh_service: MagicMock) -> None:
        store = _store()
        store.data["/services/mcp/instances/broken"] = _instance("broken")
        _with_unreadable(store, "/services/mcp/user-instances/org-1/u-alice/alice-own", "/services/mcp/instances/broken")

        await lifecycle.remove_user_mcp_data(store, "org-1", "u-alice")

        for gone in ("/services/mcp/user-instances/org-1/u-alice/alice-own", "/services/mcp/credentials/alice-own/u-alice",
                     "/services/mcp/oauth-clients/alice-own", "/services/mcp/logos/alice-own",
                     "/services/mcp/credentials/gh/u-alice"):
            assert gone not in store.data, gone
        assert "/services/mcp/instances/broken" in store.data
        assert "/services/mcp/credentials/other/u-alice" in store.data

    async def test_an_org_with_unreadable_records_loses_every_readable_and_personal_one(self, refresh_service: MagicMock) -> None:
        store = _store()
        store.data["/services/mcp/instances/broken"] = _instance("broken")
        _with_unreadable(store, "/services/mcp/user-instances/org-1/u-bob/bob-own", "/services/mcp/instances/broken")

        await lifecycle.remove_org_mcp_data(store, "org-1")

        assert not [k for k in store.data if "/gh" in k or "alice-own" in k or "bob-own" in k]
        assert "/services/mcp/instances/broken" in store.data
        assert "/services/mcp/user-instances/org-2/u-zed/zed-own" in store.data


class TestUnreadableOrgWideRecords:
    """A deleted org's unreadable org-wide record goes when its key names the org (an org-scoped store), or names no
    org and the org is the only one; another org's never does."""

    async def test_an_org_scoped_unreadable_record_goes_and_another_orgs_stays(self, refresh_service: MagicMock) -> None:
        from tests.support.org_scoped_config import OrgScopedConfig

        raw = FakeConfigService({
            "org-1/services/mcp/instances/broken": _instance("broken"),
            "org-1/services/mcp/credentials/broken/u-alice": _cred(),
            "org-1/services/mcp/oauth-clients/broken": {"clientId": "static"},
            "org-1/services/mcp/instances/gh": _instance("gh"),
            "org-2/services/mcp/instances/theirs": _instance("theirs", org="org-2"),
            "org-2/services/mcp/credentials/theirs/u-zed": _cred("org-2"),
        })
        _with_unreadable(raw, "org-1/services/mcp/instances/broken", "org-2/services/mcp/instances/theirs")

        await lifecycle.remove_org_mcp_data(OrgScopedConfig(raw, "org-1"), "org-1")

        assert sorted(raw.data) == ["org-2/services/mcp/credentials/theirs/u-zed", "org-2/services/mcp/instances/theirs"]

    async def test_an_unscoped_unreadable_record_goes_only_when_the_org_is_the_only_one(self, refresh_service: MagicMock) -> None:
        store = _store()
        del store.data["/services/mcp/instances/other"]
        store.data["/services/mcp/instances/broken"] = _instance("broken")
        store.data["/services/mcp/credentials/broken/u-alice"] = _cred()
        _with_unreadable(store, "/services/mcp/instances/broken")

        await lifecycle.remove_org_mcp_data(store, "org-1")
        assert "/services/mcp/instances/broken" in store.data  # not known to be this org's

        await lifecycle.remove_org_mcp_data(store, "org-1", sole_org=True)
        assert "/services/mcp/instances/broken" not in store.data
        assert "/services/mcp/credentials/broken/u-alice" not in store.data


class TestUserToolRules:
    def _with_rules(self) -> FakeConfigService:
        store = _store()
        store.data.update({
            "/services/mcp/user-tool-rules/u-alice/gh": {"rules": {}},
            "/services/mcp/user-tool-rules/u-alice/other": {"rules": {}},
            "/services/mcp/user-tool-rules/u-bob/gh": {"rules": {}},
            "/services/mcp/user-tool-rules/u-bob/bob-own": {"rules": {}},
        })
        return store

    async def test_server_delete_removes_every_users_rules_for_it(self, refresh_service: MagicMock) -> None:
        store = self._with_rules()

        removed = await lifecycle.delete_instance_data(store, _instance("gh"))

        assert "/services/mcp/user-tool-rules/u-alice/gh" in removed
        assert "/services/mcp/user-tool-rules/u-bob/gh" in removed
        assert "/services/mcp/user-tool-rules/u-alice/other" in store.data
        assert "/services/mcp/user-tool-rules/u-bob/bob-own" in store.data

    async def test_user_delete_removes_the_users_rules_only(self, refresh_service: MagicMock) -> None:
        store = self._with_rules()

        await lifecycle.remove_user_mcp_data(store, "org-1", "u-alice")

        assert not [k for k in store.data if k.startswith("/services/mcp/user-tool-rules/u-alice/")]
        assert "/services/mcp/user-tool-rules/u-bob/gh" in store.data
        assert "/services/mcp/user-tool-rules/u-bob/bob-own" in store.data


class TestBestEffort:
    async def test_one_failing_delete_does_not_stop_the_rest(self, refresh_service: MagicMock) -> None:
        store = _store()
        real_delete = store.delete_config

        async def _delete(key: str) -> bool:
            if key.endswith("/gh/u-alice"):
                raise RuntimeError("store hiccup")
            return await real_delete(key)

        store.delete_config = _delete  # type: ignore[method-assign]
        removed = await lifecycle.remove_user_mcp_data(store, "org-1", "u-alice")

        assert "/services/mcp/credentials/gh/u-alice" not in removed
        assert "/services/mcp/credentials/gh/u-alice/dcr-client" in removed
        assert "/services/mcp/user-instances/org-1/u-alice/alice-own" not in store.data


class TestExtraRuleLayer:
    """An extra rule layer's rules for a server go with the server, and only with it."""

    async def test_a_server_delete_has_the_layer_forget_it(self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)

        await lifecycle.delete_instance_data(_store(), _instance("gh"))

        assert layer.forgotten == ["gh"]

    async def test_an_org_delete_forgets_each_of_its_servers(self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)

        await lifecycle.remove_org_mcp_data(_store(), "org-1")

        assert sorted(layer.forgotten) == ["alice-own", "bob-own", "gh"]

    async def test_an_org_delete_forgets_its_unreadable_server(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _store()
        del store.data["/services/mcp/instances/other"]
        store.data["/services/mcp/instances/broken"] = _instance("broken")
        _with_unreadable(store, "/services/mcp/instances/broken")

        await lifecycle.remove_org_mcp_data(store, "org-1", sole_org=True)

        assert "/services/mcp/instances/broken" not in store.data
        assert "broken" in layer.forgotten

    async def test_the_unreadable_record_recovery_has_the_layer_forget_it(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _RecoverableUnreadable({**_store().data, _BROKEN: _instance("broken")})

        deleted = await lifecycle.delete_unreadable_instances(store, "org-1", AsyncMock(return_value=[]))

        assert [entry["instanceId"] for entry in deleted] == ["broken"]
        assert layer.forgotten == ["broken"]

    async def test_the_recovery_forgets_even_when_a_credential_cant_be_removed(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _RecoverableUnreadable({**_store().data, _BROKEN: _instance("broken")})

        with patch.object(lifecycle, "purge_instance_credentials", AsyncMock(side_effect=ConnectionError("store down"))), \
                pytest.raises(ConnectionError):
            await lifecycle.delete_unreadable_instances(store, "org-1", AsyncMock(return_value=[]))

        assert _BROKEN not in store.data
        assert layer.forgotten == ["broken"]

    async def test_a_layer_that_cant_forget_doesnt_stop_the_delete(self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = FakeLayer()
        layer.forget_fails = True
        install(monkeypatch, layer)
        store = _store()

        removed = await lifecycle.delete_instance_data(store, _instance("alice-own", owner="u-alice"))

        assert layer.forgotten == ["alice-own"]
        assert {"/services/mcp/oauth-clients/alice-own", "/services/mcp/logos/alice-own"} <= set(removed)
        assert "/services/mcp/logos/alice-own" not in store.data

    async def test_a_delete_stopped_during_the_purge_has_still_forgotten(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The record is gone before the purge, so a retried delete finds nothing to start from."""
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _store()

        with patch.object(lifecycle, "purge_instance_credentials", AsyncMock(side_effect=asyncio.CancelledError)), \
                pytest.raises(asyncio.CancelledError):
            await lifecycle.delete_instance_data(store, _instance("gh"))

        assert "/services/mcp/instances/gh" not in store.data
        assert layer.forgotten == ["gh"]

    async def test_a_record_the_delete_route_already_removed_is_forgotten(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The route deletes the record first, so the cleanup's own delete of it answers False (nothing there)."""
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _store()
        real_delete = store.delete_config

        async def _delete(key: str) -> bool:
            present = key in store.data
            await real_delete(key)
            return present

        store.delete_config = _delete  # type: ignore[method-assign]
        del store.data["/services/mcp/instances/gh"]

        await lifecycle.delete_instance_data(store, _instance("gh"))

        assert layer.forgotten == ["gh"]

    @pytest.mark.parametrize("refusal", ["kept", "raised"])
    async def test_a_server_whose_record_stays_keeps_the_layers_rules(
        self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch, refusal: str,
    ) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)
        store = _store()
        real_delete = store.delete_config

        async def _delete(key: str) -> bool:
            if key == "/services/mcp/instances/gh":
                if refusal == "raised":
                    raise ConnectionError("store down")
                return False
            return await real_delete(key)

        store.delete_config = _delete  # type: ignore[method-assign]
        await lifecycle.remove_org_mcp_data(store, "org-1")

        assert "/services/mcp/instances/gh" in store.data
        assert sorted(layer.forgotten) == ["alice-own", "bob-own"]

    async def test_a_new_target_keeps_the_layers_rules(self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = FakeLayer()
        install(monkeypatch, layer)

        await lifecycle.purge_instance_credentials(_store(), _instance("gh"))

        assert layer.forgotten == []

    async def test_without_a_layer_a_delete_is_unchanged(self, refresh_service: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, None)
        store = _store()

        removed = await lifecycle.delete_instance_data(store, _instance("gh"))

        assert "/services/mcp/logos/gh" in removed and "/services/mcp/instances/gh" not in store.data


class TestCredentialHasInstance:
    async def test_an_org_or_personal_server_that_exists(self) -> None:
        store = _store()
        assert await lifecycle.credential_has_instance(store, "/services/mcp/credentials/gh/u-bob") is True
        assert await lifecycle.credential_has_instance(store, "/services/mcp/credentials/bob-own/u-bob") is True

    async def test_a_server_that_is_gone(self) -> None:
        store = _store()
        store.data["/services/mcp/credentials/deleted-inst/u-bob"] = _cred()
        assert await lifecycle.credential_has_instance(store, "/services/mcp/credentials/deleted-inst/u-bob") is False

    async def test_unknown_when_the_store_fails_or_the_record_names_no_org(self) -> None:
        store = _store()
        store.data["/services/mcp/credentials/deleted-inst/u-bob"] = {"isAuthenticated": True}
        assert await lifecycle.credential_has_instance(store, "/services/mcp/credentials/deleted-inst/u-bob") is None

        failing = MagicMock()
        failing.get_config = AsyncMock(side_effect=RuntimeError("store down"))
        assert await lifecycle.credential_has_instance(failing, "/services/mcp/credentials/gh/u-bob") is None

    async def test_a_path_that_is_not_a_credential_record(self) -> None:
        assert await lifecycle.credential_has_instance(_store(), "/services/mcp/credentials/gh/u-alice/dcr-client") is None


class TestDeletionEventsCleanUp:
    def _service(self, store: FakeConfigService) -> Any:  # noqa: ANN401
        from app.services.messaging.kafka.handlers.entity import EntityEventService

        graph = MagicMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key", "orgId": "org-1", "email": "alice@example.com"})
        graph.get_user_by_email = AsyncMock(return_value=MagicMock(id="user-key", user_id="u-alice"))
        graph.get_document = AsyncMock(return_value={"_key": "user-key", "orgId": "org-1", "userId": "u-alice", "email": "alice@example.com"})
        graph.batch_upsert_nodes = AsyncMock()
        graph.close_push_doors = AsyncMock(return_value=0)
        # The harness also hands a deleted user's skills on (SLASH1); none here.
        graph.get_nodes_by_filters = AsyncMock(return_value=[])
        container = MagicMock()
        container.config_service.return_value = store
        # The org-deleted handler also disables the org's connectors; none here.
        graph.get_org_apps = AsyncMock(return_value=[])
        # The org-deleted handler publishes a delayed purge: a real producer's send_event is a coroutine.
        container.messaging_producer = AsyncMock()
        service = EntityEventService(MagicMock(), graph, container)
        service._unlink_source_accounts = AsyncMock()      # the graph's own step, not what these tests check
        return service

    async def test_user_deleted_removes_their_mcp_data(self, refresh_service: MagicMock) -> None:
        store = _store()

        ok = await self._service(store).process_event(
            "userDeleted", {"orgId": "org-1", "userId": "u-alice", "email": "alice@example.com"},
        )

        assert ok is True
        assert "/services/mcp/credentials/gh/u-alice" not in store.data
        assert "/services/mcp/user-instances/org-1/u-alice/alice-own" not in store.data

    async def test_org_deleted_removes_its_mcp_data(self, refresh_service: MagicMock) -> None:
        store = _store()

        ok = await self._service(store).process_event("orgDeleted", {"orgId": "org-1"})

        assert ok is True
        assert "/services/mcp/instances/gh" not in store.data
        assert "/services/mcp/instances/other" in store.data

    @pytest.mark.parametrize(("orgs", "removed"), [(["org-1"], True), (["org-1", "org-2"], False), (None, False)])
    async def test_org_deleted_removes_unreadable_org_wide_records_only_when_it_is_the_only_org(
        self, refresh_service: MagicMock, orgs: list[str] | None, removed: bool,
    ) -> None:
        unreadable = ("/services/mcp/instances/broken", "/services/api-toolsets/instances/broken-api")
        store = FakeConfigService({key: {"orgId": "org-1"} for key in unreadable})
        store.data["/services/mcp/credentials/broken/u-alice"] = _cred()
        store.data["/services/api-toolsets/credentials/broken-api/u-alice"] = {"apiKey": "k"}
        _with_unreadable(store, *unreadable)
        service = self._service(store)
        service.graph_provider.get_all_orgs = (
            AsyncMock(return_value=[{"_key": org} for org in orgs]) if orgs else AsyncMock(side_effect=RuntimeError("down"))
        )

        assert await service.process_event("orgDeleted", {"orgId": "org-1"}) is True

        assert (store.data == {}) is removed
        if not removed:
            assert set(unreadable) <= set(store.data)

    async def test_a_failing_cleanup_does_not_fail_the_event(self) -> None:
        service = self._service(_store())
        with patch.object(lifecycle, "remove_user_mcp_data", new=AsyncMock(side_effect=RuntimeError("down"))):
            ok = await service.process_event(
                "userDeleted", {"orgId": "org-1", "userId": "u-alice", "email": "alice@example.com"},
            )

        assert ok is True


class TestRefreshPassSkipsOrphans:
    async def test_a_credential_whose_server_is_gone_is_removed_not_refreshed(self) -> None:
        from app.connectors.core.base.token_service.mcp_token_refresh_service import (
            MCPTokenRefreshService,
        )

        store = _store()
        store.data["/services/mcp/credentials/deleted-inst/u-bob"] = _cred()
        service = MCPTokenRefreshService(store)
        refreshed: list[str] = []

        async def _record(path: str) -> None:
            refreshed.append(path)

        with patch.object(service, "_refresh_credential", new=_record):
            await service._refresh_all_tokens_internal()

        assert "/services/mcp/credentials/deleted-inst/u-bob" not in store.data
        assert "/services/mcp/credentials/deleted-inst/u-bob" not in refreshed
        assert "/services/mcp/credentials/gh/u-bob" in refreshed
