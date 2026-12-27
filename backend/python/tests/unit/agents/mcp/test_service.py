"""Unit tests for app.agents.mcp.service."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.mcp import service as mcp_service
from app.agents.mcp.models import MCPAuthMode
from app.agents.mcp.service import (
    MCPInstancesUnavailable,
    belongs_to_org,
    credentials_to_discovery_dict,
    get_authenticated_mcp_servers,
    get_instance,
    instance_config_from_dict,
    is_effective_auth_authenticated,
    is_mcp_enabled,
    load_org_instances,
    resolve_effective_user_auth,
)


def _instance(**overrides) -> dict:
    base = {
        "_id": "inst-1",
        "orgId": "org-1",
        "createdBy": "user-1",
        "name": "Brave Search",
        "typeId": "brave_search",
        "transport": "stdio",
        "authMode": MCPAuthMode.API_TOKEN.value,
        "useAdminAuth": False,
        "isCustom": False,
        "createdAt": 1,
        "updatedAt": 2,
    }
    base.update(overrides)
    return base


class TestLoadOrgInstances:
    @pytest.mark.asyncio
    async def test_returns_parsed_dicts(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=["/services/mcp/instances/inst-1"])
        cfg.get_config = AsyncMock(return_value=_instance())
        result = await load_org_instances(cfg, "org-1")
        assert len(result) == 1
        assert result[0]["_id"] == "inst-1"

    @pytest.mark.asyncio
    async def test_skips_non_dict_entries(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=["/a", "/b"])
        cfg.get_config = AsyncMock(side_effect=[None, _instance()])
        result = await load_org_instances(cfg, "org-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_list_failure_is_unavailable_never_empty(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("etcd down"))
        with pytest.raises(MCPInstancesUnavailable):
            _ = await load_org_instances(cfg, "org-1")

    @pytest.mark.asyncio
    async def test_skips_keys_that_fail_to_load(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=["/a", "/b"])
        cfg.get_config = AsyncMock(side_effect=[RuntimeError("corrupt key"), _instance()])
        result = await load_org_instances(cfg, "org-1")
        assert len(result) == 1
        assert result[0]["_id"] == "inst-1"

    @pytest.mark.asyncio
    async def test_an_instance_stored_but_unreadable_is_an_error_not_a_hole_in_the_list(self) -> None:
        from app.utils.encryption.encryption_service import SecretUnavailable

        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=["/a", "/b"])
        cfg.get_config = AsyncMock(side_effect=[SecretUnavailable("/a", "tag_failure"), _instance()])
        with pytest.raises(SecretUnavailable):
            await load_org_instances(cfg, "org-1")


class TestBelongsToOrg:
    def test_same_org(self) -> None:
        assert belongs_to_org(_instance(), "org-1") is True

    def test_other_org(self) -> None:
        assert belongs_to_org(_instance(), "org-2") is False

    def test_record_without_org_fails_closed(self) -> None:
        assert belongs_to_org(_instance(orgId=None), "org-1") is False

    def test_empty_caller_org_fails_closed(self) -> None:
        assert belongs_to_org(_instance(), "") is False


class TestLoadOrgInstancesScoping:
    @pytest.mark.asyncio
    async def test_returns_only_the_callers_org(self) -> None:
        records = {
            "/services/mcp/instances/mine": _instance(_id="mine"),
            "/services/mcp/instances/theirs": _instance(_id="theirs", orgId="org-2"),
            "/services/mcp/instances/orphan": _instance(_id="orphan", orgId=None),
        }
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=list(records))
        cfg.get_config = AsyncMock(side_effect=lambda key, **_: records[key])

        result = await load_org_instances(cfg, "org-1")

        assert [r["_id"] for r in result] == ["mine"]


class TestGetInstance:
    @pytest.mark.asyncio
    async def test_another_orgs_instance_is_not_found(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=_instance(orgId="org-2"))
        assert await get_instance("inst-1", cfg, "org-1") is None

    @pytest.mark.asyncio
    async def test_instance_without_org_is_not_found(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=_instance(orgId=None))
        assert await get_instance("inst-1", cfg, "org-1") is None

    @pytest.mark.asyncio
    async def test_returns_dict(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=_instance())
        result = await get_instance("inst-1", cfg, "org-1")
        assert result["_id"] == "inst-1"

    @pytest.mark.asyncio
    async def test_missing_returns_none(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=None)
        assert await get_instance("inst-1", cfg, "org-1") is None


class TestResolveEffectiveUserAuth:
    @pytest.mark.asyncio
    async def test_none_auth_mode_short_circuits(self) -> None:
        instance = _instance(authMode=MCPAuthMode.NONE.value)
        cfg = MagicMock()
        result = await resolve_effective_user_auth(instance, "user-2", cfg)
        assert result == {}
        cfg.get_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_admin_auth_resolves_the_shared_slot_not_the_creator(self) -> None:
        instance = _instance(useAdminAuth=True, createdBy="admin-1")
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value={"isAuthenticated": True})
        await resolve_effective_user_auth(instance, "user-2", cfg)
        called_path = cfg.get_config.await_args.args[0]
        assert called_path.endswith("/inst-1/_shared")

    @pytest.mark.asyncio
    async def test_oauth_ignores_admin_auth_flag(self) -> None:
        instance = _instance(authMode=MCPAuthMode.OAUTH.value, useAdminAuth=True, createdBy="admin-1")
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value={"isAuthenticated": True})
        await resolve_effective_user_auth(instance, "user-2", cfg)
        called = [c.args[0] for c in cfg.get_config.await_args_list]
        assert any(path.endswith("/inst-1/user-2") for path in called)  # the credential read (the OAuth app is read too)

    @pytest.mark.asyncio
    async def test_missing_record_returns_none(self) -> None:
        instance = _instance()
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value=None)
        assert await resolve_effective_user_auth(instance, "user-2", cfg) is None


class TestIsEffectiveAuthAuthenticated:
    def test_empty_dict_is_authenticated(self) -> None:
        assert is_effective_auth_authenticated({}) is True

    def test_none_is_not_authenticated(self) -> None:
        assert is_effective_auth_authenticated(None) is False

    def test_missing_flag_is_not_authenticated(self) -> None:
        assert is_effective_auth_authenticated({"credentials": {}}) is False

    def test_true_flag_is_authenticated(self) -> None:
        assert is_effective_auth_authenticated({"isAuthenticated": True}) is True


class TestInstanceConfigFromDict:
    def test_builds_typed_config(self) -> None:
        cfg = instance_config_from_dict(_instance())
        assert cfg.id == "inst-1"
        assert cfg.type_id == "brave_search"
        assert cfg.is_custom is False


class TestCredentialsToDiscoveryDict:
    def test_oauth_extracts_access_token(self) -> None:
        result = credentials_to_discovery_dict(MCPAuthMode.OAUTH.value, {"oauthTokens": {"accessToken": "tok"}})
        assert result == {"accessToken": "tok"}

    def test_non_oauth_returns_credentials(self) -> None:
        result = credentials_to_discovery_dict(MCPAuthMode.API_TOKEN.value, {"credentials": {"apiToken": "x"}})
        assert result == {"apiToken": "x"}


class TestGetAuthenticatedMcpServers:
    @pytest.mark.asyncio
    async def test_filters_to_authenticated_only(self) -> None:
        authenticated = _instance(_id="inst-1", typeId="brave_search")
        unauthenticated = _instance(_id="inst-2", typeId="exa", name="Exa")
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(
            return_value=["/services/mcp/instances/inst-1", "/services/mcp/instances/inst-2"]
        )

        async def _get_config_side_effect(path, default=None, use_cache=False, raise_on_error=False):
            if path.endswith("/inst-1"):
                return authenticated
            if path.endswith("/inst-2"):
                return unauthenticated
            if "/credentials/inst-1/" in path:
                return {"isAuthenticated": True}
            if "/credentials/inst-2/" in path:
                return {"isAuthenticated": False}
            return None

        cfg.get_config = AsyncMock(side_effect=_get_config_side_effect)
        result = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")
        assert [r["instanceId"] for r in result] == ["inst-1"]

    @pytest.mark.asyncio
    async def test_two_instances_of_one_type_are_both_returned(self) -> None:
        """Tool names stay unique per request (`MCPToolProvider` tags the newer instance),
        so the assistant no longer hides a second instance of a type."""
        first = _instance(_id="inst-1", typeId="brave_search", name="Brave A")
        second = _instance(_id="inst-2", typeId="brave_search", name="Brave B")
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(
            return_value=["/services/mcp/instances/inst-1", "/services/mcp/instances/inst-2"]
        )

        async def _get_config_side_effect(path: str, default: object = None, use_cache: bool = False, raise_on_error: bool = False) -> object:
            if path.endswith("/inst-1"):
                return first
            if path.endswith("/inst-2"):
                return second
            if "/credentials/" in path:
                return {"isAuthenticated": True}
            return None

        cfg.get_config = AsyncMock(side_effect=_get_config_side_effect)
        result = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")
        assert [r["instanceId"] for r in result] == ["inst-1", "inst-2"]

    @pytest.mark.asyncio
    async def test_without_instances_or_org_returns_empty_without_reading(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=["/services/mcp/instances/inst-1"])
        result = await get_authenticated_mcp_servers("user-1", cfg)
        assert result == []
        cfg.list_keys_in_directory.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_loads_only_the_callers_org(self) -> None:
        records = {
            "/services/mcp/instances/mine": _instance(_id="mine"),
            "/services/mcp/instances/theirs": _instance(_id="theirs", orgId="org-2", typeId="exa"),
        }
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=list(records))

        async def _get_config(path: str, default: object = None, use_cache: bool = False, raise_on_error: bool = False) -> object:
            if path in records:
                return records[path]
            return {"isAuthenticated": True}

        cfg.get_config = AsyncMock(side_effect=_get_config)
        result = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")
        assert [r["instanceId"] for r in result] == ["mine"]

    @pytest.mark.asyncio
    async def test_no_instances_returns_empty(self) -> None:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=[])
        result = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_a_store_that_cannot_be_listed_is_unavailable_not_empty(self) -> None:
        """CPD-7 FB-3: an outage must not read as "no MCP servers"."""
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(MCPInstancesUnavailable):
            _ = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")

    @pytest.mark.asyncio
    async def test_load_org_instances_raising_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Defensive path: if load_org_instances ever propagates, callers still get []."""
        async def _raise(*_args, **_kwargs):
            raise RuntimeError("unexpected")

        monkeypatch.setattr("app.agents.mcp.service.load_org_instances", _raise)
        result = await get_authenticated_mcp_servers("user-1", MagicMock(), org_id="org-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_skips_instances_whose_auth_resolution_fails(self) -> None:
        good = _instance(_id="inst-1", typeId="brave_search")
        bad = _instance(_id="inst-2", typeId="exa", name="Exa")
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(
            return_value=["/services/mcp/instances/inst-1", "/services/mcp/instances/inst-2"]
        )

        async def _get_config_side_effect(path, default=None, use_cache=False, raise_on_error=False):
            if path.endswith("/inst-1"):
                return good
            if path.endswith("/inst-2"):
                return bad
            if "/credentials/inst-1/" in path:
                return {"isAuthenticated": True}
            if "/credentials/inst-2/" in path:
                raise RuntimeError("etcd read failed")
            return None

        cfg.get_config = AsyncMock(side_effect=_get_config_side_effect)
        result = await get_authenticated_mcp_servers("user-1", cfg, org_id="org-1")
        assert [r["instanceId"] for r in result] == ["inst-1"]


class _FailingSettingsStore:
    """Mirrors `ConfigurationService.get_config`: a failed read answers `default`
    (so "store down" looks like "key absent") unless `raise_on_error` is passed."""

    def __init__(self, settings: dict[str, object] | None = None, *, fail: bool = False) -> None:
        self._settings = settings
        self._fail = fail

    async def get_config(
        self, key: str, default: object = None, use_cache: bool = False, *, raise_on_error: bool = False,
    ) -> object:
        if self._fail:
            if raise_on_error:
                raise RuntimeError("store unreachable")
            return default
        return self._settings if self._settings is not None else default


class TestIsMcpEnabled:
    """No env override exists anymore — resolution is `config_service` (via
    the shared `read_platform_feature_flag` helper) -> `FeatureFlagService`
    fallback. An absent flag is on; a saved value that cannot be read is off."""

    @pytest.mark.asyncio
    async def test_reads_platform_settings_flag(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(
            return_value={"featureFlags": {"enable_mcp": True}}
        )
        assert await is_mcp_enabled(cfg) is True

    @pytest.mark.asyncio
    async def test_stored_false_disables(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(
            return_value={"featureFlags": {"ENABLE_MCP": False}}
        )
        assert await is_mcp_enabled(cfg) is False

    @pytest.mark.asyncio
    async def test_platform_settings_flag_absent_defaults_true(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value={"featureFlags": {}})
        assert await is_mcp_enabled(cfg) is True

    @pytest.mark.asyncio
    async def test_platform_settings_read_failure_disables(self) -> None:
        cfg = MagicMock()
        cfg.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        assert await is_mcp_enabled(cfg) is False

    @pytest.mark.asyncio
    async def test_store_outage_does_not_undo_a_saved_opt_out(self) -> None:
        """The store answers `default` for a failed read unless asked to raise, so a
        helper that does not ask would read the outage as "flag absent" -> on."""
        store = _FailingSettingsStore({"featureFlags": {"ENABLE_MCP": False}}, fail=True)
        assert await is_mcp_enabled(store) is False  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_store_outage_with_no_saved_value_disables(self) -> None:
        assert await is_mcp_enabled(_FailingSettingsStore(fail=True)) is False  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_healthy_store_without_settings_is_enabled(self) -> None:
        assert await is_mcp_enabled(_FailingSettingsStore()) is True  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_healthy_store_with_saved_opt_out_is_disabled(self) -> None:
        store = _FailingSettingsStore({"featureFlags": {"ENABLE_MCP": False}})
        assert await is_mcp_enabled(store) is False  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_falls_back_to_feature_flag_service(self) -> None:
        mock_ffs = MagicMock()
        mock_ffs.is_feature_enabled.return_value = True
        with patch(
            "app.services.featureflag.featureflag.FeatureFlagService.get_service",
            return_value=mock_ffs,
        ):
            assert await is_mcp_enabled(None) is True

    @pytest.mark.asyncio
    async def test_feature_flag_service_unavailable_disables(self) -> None:
        with patch(
            "app.services.featureflag.featureflag.FeatureFlagService.get_service",
            side_effect=RuntimeError("unwired"),
        ):
            assert await is_mcp_enabled(None) is False


class TestPrefixReadsAreBounded:
    async def test_no_more_than_the_limit_are_read_at_once(self) -> None:
        in_flight = peak = 0

        class _SlowStore:
            async def list_keys_in_directory(self, prefix: str) -> list[str]:
                return [f"{prefix}inst-{i}" for i in range(40)]

            async def get_config(self, key: str, default: object = None, use_cache: bool = False, raise_on_error: bool = False) -> object:
                nonlocal in_flight, peak
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0)
                in_flight -= 1
                return {"_id": key.rsplit("/", 1)[-1]}

        records = await mcp_service._load_prefix(_SlowStore(), "/services/mcp/instances/")

        assert len(records) == 40
        assert 1 < peak <= mcp_service._PREFIX_READ_CONCURRENCY


class TestPopularOrgServers:
    """`/popular` counts the people signed in to each org server, from one listing of every
    server's credentials: on Redis each listing costs a scan of the whole keyspace."""

    PERSON_A = "6b058936c3f8aa3127858410"
    PERSON_B = "6b057e88c3f8aa31278573aa"

    def _cfg(self, keys: list[str]) -> MagicMock:
        cfg = MagicMock()
        cfg.list_keys_in_directory = AsyncMock(return_value=keys)
        return cfg

    @pytest.mark.asyncio
    async def test_counts_every_server_from_one_listing(self) -> None:
        a, b = self.PERSON_A, self.PERSON_B
        cfg = self._cfg([
            f"/services/mcp/credentials/inst-1/{a}",
            f"/services/mcp/credentials/inst-1/{a}/oauth-tokens",
            f"/services/mcp/credentials/inst-1/{b}",
            f"/services/mcp/credentials/inst-2/{b}",
        ])
        visible = [_instance(_id="inst-1", name="Atlassian"), _instance(_id="inst-2", name="Slack"), _instance(_id="inst-3", name="Zoom")]

        rows = await mcp_service.popular_org_servers(cfg, visible)

        cfg.list_keys_in_directory.assert_awaited_once_with("/services/mcp/credentials/")
        assert [(r["instanceId"], r["people"]) for r in rows] == [("inst-1", 2), ("inst-2", 1)]

    @pytest.mark.asyncio
    async def test_counts_only_people(self) -> None:
        # An agent's credential is keyed by its UUID and the shared one by `_shared`.
        cfg = self._cfg([
            "/services/mcp/credentials/inst-1/_shared",
            "/services/mcp/credentials/inst-1/0f7d6c1e-8a49-4f0b-9a3e-2b1c5d6e7f80",
            f"/services/mcp/credentials/inst-1/{self.PERSON_A}/dcr-client",
        ])
        rows = await mcp_service.popular_org_servers(cfg, [_instance(_id="inst-1")])
        assert [(r["instanceId"], r["people"]) for r in rows] == [("inst-1", 1)]

    @pytest.mark.asyncio
    async def test_reads_keys_under_an_org_scope(self) -> None:
        # A store scoped to one org returns its keys with the scope in front.
        cfg = self._cfg([f"/orgs/org-1/services/mcp/credentials/inst-1/{self.PERSON_A}"])
        rows = await mcp_service.popular_org_servers(cfg, [_instance(_id="inst-1")])
        assert [(r["instanceId"], r["people"]) for r in rows] == [("inst-1", 1)]

    @pytest.mark.asyncio
    async def test_leaves_out_personal_servers_and_sorts_by_people_then_name(self) -> None:
        a, b = self.PERSON_A, self.PERSON_B
        cfg = self._cfg([
            f"/services/mcp/credentials/zeta/{a}",
            f"/services/mcp/credentials/alpha/{a}",
            f"/services/mcp/credentials/most/{a}",
            f"/services/mcp/credentials/most/{b}",
            f"/services/mcp/credentials/mine/{a}",
        ])
        visible = [
            _instance(_id="zeta", name="Zeta"), _instance(_id="alpha", name="alpha"),
            _instance(_id="most", name="Most"), _instance(_id="mine", name="Mine", scope="personal"),
        ]
        rows = await mcp_service.popular_org_servers(cfg, visible)
        assert [r["instanceId"] for r in rows] == ["most", "alpha", "zeta"]

    @pytest.mark.asyncio
    async def test_no_listing_without_org_servers_and_nothing_when_it_fails(self) -> None:
        cfg = self._cfg([])
        assert await mcp_service.popular_org_servers(cfg, []) == []
        cfg.list_keys_in_directory.assert_not_awaited()

        cfg.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("redis down"))
        assert await mcp_service.popular_org_servers(cfg, [_instance(_id="inst-1")]) == []
