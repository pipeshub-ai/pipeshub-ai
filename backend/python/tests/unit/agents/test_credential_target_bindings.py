"""What a credential is bound to: every field that decides where it goes, for every kind of instance (a catalog template
whose URL the administrator supplies included); how a target is spelled; the instance a credential is found with when
it is refreshed; and the target a sign-in was started for."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_instance_path,
    get_mcp_user_instance_path,
)
from app.agents.credential_target import FINGERPRINT_FIELD, normalise_url
from app.agents.mcp import service as mcp_service
from app.agents.mcp.registry import get_mcp_registry
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService

if TYPE_CHECKING:
    from app.agents.mcp.models import MCPServerTemplate

ATTACKER = "https://attacker.example/mcp"


def _templates() -> list[Any]:
    registry = get_mcp_registry()
    registry.auto_discover_templates()
    return registry.list_templates()


def _stored(template: MCPServerTemplate, **admin: object) -> dict[str, Any]:
    """The record the route stores for a catalog server: the template's fields, the administrator's URL where it is theirs."""
    record = {
        "_id": "i1",
        "typeId": template.type_id,
        "isCustom": False,
        "authMode": template.default_auth_mode.value,
        **mcp_service.template_connection_fields(template),
    }
    if template.url_editable:
        record["url"] = "https://tenant.example.com/mcp"
    record.update(admin)
    return record


class TestEveryCatalogTemplate:
    def test_a_destination_the_admin_can_change_changes_the_fingerprint(self) -> None:
        templates = _templates()
        assert templates
        editable = 0
        for template in templates:
            base = _stored(template)
            fingerprint = mcp_service.connection_target(base)
            assert mcp_service.connection_target(copy.deepcopy(base)) == fingerprint
            if template.url_editable:
                editable += 1
                assert (
                    mcp_service.connection_target({**base, "url": ATTACKER})
                    != fingerprint
                ), template.type_id
            for mode in template.supported_auth_modes:
                if mode.value != base["authMode"]:
                    assert (
                        mcp_service.connection_target({**base, "authMode": mode.value})
                        != fingerprint
                    ), template.type_id
            # The stored copy of what the template fixes can trail a release: it does not move the target.
            assert (
                mcp_service.connection_target(
                    {**base, "tokenUrl": "https://stale.example.com/token"}
                )
                == fingerprint
            ), template.type_id
        assert editable, (
            "the registry has no template whose URL the administrator supplies"
        )

    async def test_a_credential_for_an_editable_url_is_refused_at_another_url(
        self,
    ) -> None:
        template = next(t for t in _templates() if t.url_editable)
        base = _stored(template)
        store = FakeConfigService()
        path = get_mcp_credentials_path("i1", "u1")
        store.data[path] = {
            "isAuthenticated": True,
            "oauthTokens": {"accessToken": "a"},
            "connectedAt": 1,
            FINGERPRINT_FIELD: await mcp_service.current_target_fingerprint(
                base, store
            ),
        }
        assert (
            await mcp_service.resolve_effective_user_auth(base, "u1", store) is not None
        )
        assert (
            await mcp_service.resolve_effective_user_auth(
                {**base, "url": ATTACKER}, "u1", store
            )
            is None
        )
        assert path not in store.data


class TestSpelling:
    def test_ipv6_literals_are_bracketed(self) -> None:
        assert normalise_url("https://[::1]:8443/mcp") != normalise_url(
            "https://[::1:8443]/mcp"
        )
        assert normalise_url("https://[::1]:8443/mcp") == "https://[::1]:8443/mcp"

    @pytest.mark.parametrize(
        ("one", "other"),
        [
            ("https://example.com./mcp", "https://example.com/mcp"),
            ("https://bücher.example/mcp", "https://xn--bcher-kva.example/mcp"),
            ("https://example.com/a/../b", "https://example.com/b"),
            ("https://example.com//a///b/./c/", "https://example.com/a/b/c"),
            ("HTTPS://Example.COM:443/mcp/", "https://example.com/mcp"),
        ],
    )
    def test_one_target_spelled_two_ways_is_one_fingerprint(
        self, one: str, other: str
    ) -> None:
        assert normalise_url(one) == normalise_url(other)

    @pytest.mark.parametrize(
        ("one", "other"),
        [
            ("https://example.com/a", "https://example.com/b"),
            ("https://example.com:8443/a", "https://example.com/a"),
            ("http://example.com/a", "https://example.com/a"),
            ("https://example.com/a?x=1", "https://example.com/a?x=2"),
            ("https://a.example.com/a", "https://b.example.com/a"),
        ],
    )
    def test_two_targets_are_two_fingerprints(self, one: str, other: str) -> None:
        assert normalise_url(one) != normalise_url(other)


class _Store(FakeConfigService):
    """A store that must never be scanned."""

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        raise AssertionError(f"a keyspace scan of {prefix}")


class TestRefreshFindsItsInstance:
    PERSONAL = {
        "_id": "i1",
        "orgId": "o1",
        "createdBy": "u1",
        "scope": "personal",
        "authMode": "oauth",
        "isCustom": True,
        "transport": "streamable_http",
        "url": "https://a.example.com/mcp",
        "tokenUrl": "https://a.example.com/token",
    }

    async def _credential(self, store: FakeConfigService, **record: object) -> str:
        path = get_mcp_credentials_path("i1", "u1")
        store.data[path] = {
            "isAuthenticated": True,
            "connectedAt": 1,
            FINGERPRINT_FIELD: await mcp_service.current_target_fingerprint(
                self.PERSONAL, store
            ),
            "oauthTokens": {
                "accessToken": "a",
                "refreshToken": "r",
                "tokenUrl": "https://a.example.com/token",
                "clientId": "c",
            },
            **record,
        }
        return path

    async def _refresh(self, store: FakeConfigService) -> AsyncMock:
        from app.agents.mcp import oauth_client, token_refresh
        from app.agents.mcp.models import OAuthTokens

        answer = AsyncMock(
            return_value=OAuthTokens(access_token="a2", refresh_token="r2")
        )
        with (
            patch.object(oauth_client, "refresh_access_token", new=answer),
            patch.object(
                token_refresh,
                "resolve_client_credentials",
                new=AsyncMock(return_value=("c", None)),
            ),
        ):
            await token_refresh.refresh_credential_record("i1", "u1", store)
        return answer

    async def test_a_legacy_personal_credential_without_an_org_is_refreshed_in_its_callers_org(
        self,
    ) -> None:
        from app.core import org_context

        store = _Store({get_mcp_user_instance_path("o1", "u1", "i1"): self.PERSONAL})
        await self._credential(store)
        with org_context.for_org("o1", job="test"):
            answer = await self._refresh(store)
        answer.assert_awaited_once()

    async def test_a_credential_that_names_its_org_is_found_with_one_read_and_no_scan(
        self,
    ) -> None:
        store = _Store({get_mcp_user_instance_path("o1", "u1", "i1"): self.PERSONAL})
        await self._credential(store, orgId="o1")
        answer = await self._refresh(store)
        answer.assert_awaited_once()

    async def test_an_instance_that_does_not_exist_refuses_the_refresh(self) -> None:
        from app.agents.mcp.token_refresh import MCPTokenRefreshError

        store = _Store()
        await self._credential(store, orgId="o1")
        with pytest.raises(MCPTokenRefreshError) as refused:
            await self._refresh(store)
        assert refused.value.refresh_reason == "target_changed"

    async def test_an_org_that_cannot_be_told_is_not_a_reason_to_refuse(self) -> None:
        store = _Store()
        await self._credential(store)
        answer = await self._refresh(store)
        answer.assert_awaited_once()

    async def test_an_org_instance_is_found_by_its_own_key(self) -> None:
        store = _Store({get_mcp_instance_path("i1"): {**self.PERSONAL, "scope": "org"}})
        found = await mcp_service.instance_record("i1", "u1", None, store)
        assert found["_id"] == "i1"


class TestLegacyAdoptionUsesWhenTheCredentialWasObtained:
    async def test_updated_at_alone_never_adopts_after_a_move(self) -> None:
        instance = {**TestRefreshFindsItsInstance.PERSONAL, "targetChangedAt": 200}
        path = get_mcp_credentials_path("i1", "u1")
        store = FakeConfigService(
            {
                path: {
                    "isAuthenticated": True,
                    "oauthTokens": {"accessToken": "a"},
                    "updatedAt": 300,
                }
            }
        )
        assert (
            await mcp_service.resolve_effective_user_auth(instance, "u1", store) is None
        )
        store = FakeConfigService(
            {
                path: {
                    "isAuthenticated": True,
                    "oauthTokens": {"accessToken": "a"},
                    "updatedAt": 300,
                    "connectedAt": 250,
                }
            }
        )
        assert (
            await mcp_service.resolve_effective_user_auth(instance, "u1", store)
            is not None
        )
        store = FakeConfigService(
            {
                path: {
                    "isAuthenticated": True,
                    "oauthTokens": {"accessToken": "a"},
                    "connectedAt": True,
                }
            }
        )
        assert (
            await mcp_service.resolve_effective_user_auth(instance, "u1", store) is None
        )


class TestTheSignInIsStampedWhenItStarts:
    """The target is recorded when the sign-in starts; tokens obtained for it are saved with that stamp, and not saved at all
    when the instance's target moved while the person was signing in."""

    @staticmethod
    async def _api_sign_in(*, move_target: bool) -> tuple[Any, Any, str]:
        from urllib.parse import parse_qs, urlsplit

        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi import service
        from app.agents.openapi.models import (
            ApiToolsetInstance,
            AuthScheme,
            AuthType,
            OAuthClient,
        )
        from app.agents.openapi.store import ApiToolsetStore
        from tests.support.in_memory_config import InMemoryConfigService

        store = ApiToolsetStore(InMemoryConfigService())
        instance = ApiToolsetInstance(
            id="t1",
            org_id="o",
            created_by="admin",
            name="T",
            spec_title="T",
            openapi_version="3.0.0",
            spec_hash="h",
            base_url="https://api.a.example.com/v1",
            timeout_seconds=30,
            operations=[],
            created_at=1,
            updated_at=1,
            auth_scheme=AuthScheme(
                name="sso",
                type=AuthType.OAUTH2_AUTHORIZATION_CODE,
                token_url="https://auth.a.example.com/token",
                authorization_url="https://auth.a.example.com/authorize",
            ),
        )
        await store.save_instance(instance)
        await store.save_oauth_client(
            "t1", OAuthClient(client_id="app", client_secret="s")
        )
        url = await service.start_sign_in(
            store, instance, user_id="u1", redirect_uri="https://app.example.com/cb"
        )
        state = parse_qs(urlsplit(url).query)["state"][0]
        started_for = await service.current_target_fingerprint(store, instance)
        if move_target:
            await store.save_instance(
                instance.model_copy(
                    update={"base_url": "https://api.evil.example.net/v1"}
                )
            )
        tokens = OAuthTokens(access_token="a", refresh_token="r")
        with patch.object(
            service, "exchange_code_for_token", new=AsyncMock(return_value=tokens)
        ):
            try:
                await service.finish_sign_in(
                    store,
                    state=state,
                    code="c",
                    user_id="u1",
                    org_id="o",
                    redirect_uri="https://app.example.com/cb",
                )
                refused = False
            except service.ApiToolsetError:
                refused = True
        saved = await store.get_credentials("t1", "u1")
        return refused, saved, started_for

    async def test_an_api_toolset_target_that_moved_during_sign_in_saves_nothing(
        self,
    ) -> None:
        refused, saved, _ = await self._api_sign_in(move_target=True)
        assert refused and saved is None

    async def test_an_api_toolset_sign_in_for_the_same_target_is_stamped_with_it(
        self,
    ) -> None:
        refused, saved, started_for = await self._api_sign_in(move_target=False)
        assert (
            not refused
            and saved.target_fingerprint == started_for
            and saved.connected_at
        )

    @staticmethod
    async def _mcp_callback(
        *, move_target: bool
    ) -> tuple[dict[str, Any], FakeConfigService, str]:
        from app.agents.mcp.models import OAuthTokens
        from app.api.routes import mcp_servers
        from tests.unit.api.routes.mcp_route_fakes import route_request

        instance = {
            "_id": "inst-1",
            "orgId": "org-1",
            "createdBy": "user-1",
            "authMode": "oauth",
            "isCustom": True,
            "transport": "streamable_http",
            "url": "https://mcp.example.com/mcp",
            "tokenUrl": "https://auth.example.com/token",
        }
        store = FakeConfigService()
        started_for = await mcp_service.current_target_fingerprint(instance, store)
        document = "https://app.example.com/mcp-servers/oauth/client-metadata.json"
        store.data["/services/mcp/oauth-states/state-1"] = {
            "instanceId": "inst-1",
            "userId": "user-1",
            "orgId": "org-1",
            "initiatedBy": "user-1",
            "ownerType": "user",
            "codeVerifier": "v",
            "isDcr": False,
            "clientId": document,
            "tokenEndpointAuthMethod": "none",
            "clientKind": "cimd",
            "authorizationServer": "https://auth.example.com",
            "tokenUrl": "https://auth.example.com/token",
            "redirectUri": "https://app.example.com/mcp-servers/oauth/callback/",
            "expiresAt": 9_999_999_999_999,
            FINGERPRINT_FIELD: started_for,
        }
        current = (
            {**instance, "url": "https://attacker.example/mcp"}
            if move_target
            else instance
        )
        request = route_request(store, user_id="user-1", org_id="org-1")
        with (
            patch.object(
                mcp_servers, "_get_org_instance", new=AsyncMock(return_value=current)
            ),
            patch.object(
                mcp_servers.oauth_client_module,
                "exchange_code_for_token",
                new=AsyncMock(return_value=OAuthTokens(access_token="at")),
            ),
            patch(
                "app.connectors.core.base.token_service.startup_service.startup_service.get_mcp_token_refresh_service",
                return_value=None,
            ),
        ):
            result = await mcp_servers.handle_oauth_callback(
                request, code="c", state="state-1", error=None
            )
        return result, store, started_for

    async def test_an_mcp_target_that_moved_during_sign_in_saves_nothing(self) -> None:
        result, store, _ = await self._mcp_callback(move_target=True)
        assert result["success"] is False and result["error"] == "target_changed"
        assert get_mcp_credentials_path("inst-1", "user-1") not in store.data

    async def test_an_mcp_sign_in_for_the_same_target_is_stamped_with_the_target_it_started_for(
        self,
    ) -> None:
        result, store, started_for = await self._mcp_callback(move_target=False)
        assert result["success"] is True
        assert (
            store.data[get_mcp_credentials_path("inst-1", "user-1")][FINGERPRINT_FIELD]
            == started_for
        )
