"""A stored credential is sent only to the target it was obtained for, whatever order an edit's save and purge ran
in or whether the purge ran at all. A legacy credential (no stamp) is adopted only by a target that has not changed since."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.agents.credential_target import (
    FINGERPRINT_FIELD,
    fingerprint,
    judge,
    normalise_url,
)
from app.agents.mcp import service as mcp_service
from app.api.routes import mcp_servers
from app.api.routes.mcp_servers import authenticate_instance, update_instance
from tests.support.bound_org import bind_test_org
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService, route_request

if TYPE_CHECKING:
    from collections.abc import Iterator

PATH = "/services/mcp/instances/inst-1"
CRED = "/services/mcp/credentials/inst-1/admin-1"
CLIENT = "/services/mcp/oauth-clients/inst-1"
INSTANCE = {
    "_id": "inst-1",
    "orgId": "org-1",
    "createdBy": "admin-1",
    "name": "Docs",
    "typeId": None,
    "isCustom": True,
    "transport": "streamable_http",
    "url": "https://old.example.com/mcp",
    "authMode": "api_token",
    "useAdminAuth": False,
    "createdAt": 1,
    "updatedAt": 1,
}


@pytest.fixture(autouse=True)
def _caller_is_admin() -> Iterator[str]:
    with (
        patch.object(
            mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=True)
        ),
        patch.object(mcp_servers, "_assert_can_write_credentials", new=AsyncMock()),
    ):
        yield from bind_test_org()


def _payload(**fields: Any) -> Any:  # noqa: ANN401
    from app.agents.mcp.models import MCPAuthMode, MCPServerInstanceConfig, MCPTransport

    return MCPServerInstanceConfig(
        **{
            "name": "Docs",
            "transport": MCPTransport.STREAMABLE_HTTP,
            "auth_mode": MCPAuthMode.API_TOKEN,
            "url": "https://old.example.com/mcp",
            **fields,
        }
    )


async def _resolve(store: FakeConfigService) -> Any:  # noqa: ANN401
    return await mcp_service.resolve_effective_user_auth(
        store.data[PATH], "admin-1", store
    )


class TestJudge:
    def test_a_stamped_credential_matches_only_its_own_target(self) -> None:
        assert (
            judge("a", "a", target_changed_at=None, credential_obtained_at=None)
            == "match"
        )
        assert (
            judge("a", "b", target_changed_at=None, credential_obtained_at=None)
            == "refuse"
        )

    def test_a_legacy_credential_is_adopted_only_by_a_target_unchanged_since(
        self,
    ) -> None:
        assert (
            judge(None, "b", target_changed_at=None, credential_obtained_at=None)
            == "adopt"
        )
        assert (
            judge(None, "b", target_changed_at=5, credential_obtained_at=9) == "adopt"
        )
        assert (
            judge(None, "b", target_changed_at=9, credential_obtained_at=5) == "refuse"
        )
        assert (
            judge(None, "b", target_changed_at=9, credential_obtained_at=None)
            == "refuse"
        )

    def test_urls_compare_by_their_normalised_form(self) -> None:
        assert normalise_url("HTTPS://Example.com:443/mcp/") == normalise_url(
            "https://example.com/mcp"
        )
        assert normalise_url("https://example.com/a") != normalise_url(
            "https://example.com/b"
        )
        assert (
            normalise_url("https://example.com/a?x=1", origin_only=True)
            == "https://example.com"
        )
        assert fingerprint(["a"], None) != fingerprint(["a"], "client")

    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ("https://faß.de/mcp", "https://fass.de/mcp"),
            ("https://σίσυφος.gr/mcp", "https://σίσυφοσ.gr/mcp"),
        ],
    )
    def test_hosts_that_are_different_targets_on_the_wire_never_compare_equal(
        self, a: str, b: str
    ) -> None:
        """The host is the one httpx sends (IDNA 2008 / UTS 46): IDNA 2003 would fold ß to ss and final sigma to sigma."""
        assert (httpx.URL(a).raw_host == httpx.URL(b).raw_host) is False
        assert normalise_url(a) != normalise_url(b)
        assert normalise_url(a) == f"https://{httpx.URL(a).raw_host.decode()}/mcp"

    def test_the_host_is_what_httpx_sends_for_an_upper_case_final_sigma(self) -> None:
        url = "https://ΣΊΣΥΦΟΣ.gr/mcp"
        assert normalise_url(url) == f"https://{httpx.URL(url).raw_host.decode()}/mcp"
        assert normalise_url("https://[::1]:8443/mcp") == "https://[::1]:8443/mcp"


class TestMcp:
    async def _connected(self) -> FakeConfigService:
        store = FakeConfigService({PATH: dict(INSTANCE)})
        await authenticate_instance(route_request(store), "inst-1", _auth_body())
        assert store.data[CRED][FINGERPRINT_FIELD]
        return store

    async def test_a_normal_use_is_unchanged(self) -> None:
        store = await self._connected()
        record = await _resolve(store)
        assert (
            record["isAuthenticated"] is True
            and record["credentials"]["apiToken"] == "tok-1"
        )

    async def test_a_failed_purge_saves_nothing_and_the_credential_still_works(
        self,
    ) -> None:
        store = await self._connected()
        with patch.object(
            mcp_servers,
            "_purge_instance_credentials",
            new=AsyncMock(side_effect=RuntimeError("crash")),
        ):
            with pytest.raises(RuntimeError):
                await update_instance(
                    route_request(store),
                    "inst-1",
                    _payload(url="https://new.example.com/mcp"),
                )
        assert store.data[PATH]["url"] == INSTANCE["url"] and CRED in store.data
        assert (await _resolve(store))["isAuthenticated"] is True

    async def test_a_target_saved_without_the_purge_never_sends_the_old_credential(
        self,
    ) -> None:
        store = await self._connected()
        with patch.object(mcp_servers, "_purge_instance_credentials", new=AsyncMock()):  # the purge is lost
            await update_instance(
                route_request(store),
                "inst-1",
                _payload(url="https://new.example.com/mcp"),
            )
        assert (
            store.data[PATH]["url"] == "https://new.example.com/mcp"
            and CRED in store.data
        )  # purge never ran
        assert await _resolve(store) is None  # never sent: as if absent
        assert CRED not in store.data  # and cleaned up lazily

    async def test_a_new_sign_in_after_the_edit_is_used(self) -> None:
        store = await self._connected()
        await update_instance(
            route_request(store), "inst-1", _payload(url="https://new.example.com/mcp")
        )
        await authenticate_instance(route_request(store), "inst-1", _auth_body())
        assert (await _resolve(store))["isAuthenticated"] is True

    async def test_a_legacy_credential_is_adopted_when_the_target_never_changed(
        self,
    ) -> None:
        store = FakeConfigService(
            {
                PATH: dict(INSTANCE),
                CRED: {
                    "isAuthenticated": True,
                    "credentials": {"apiToken": "tok-1"},
                    "updatedAt": 5,
                },
            }
        )
        assert (await _resolve(store))["isAuthenticated"] is True
        assert store.data[CRED][FINGERPRINT_FIELD]  # stamped on first use

    async def test_a_legacy_credential_is_refused_after_the_target_changed(
        self,
    ) -> None:
        store = FakeConfigService(
            {
                PATH: {
                    **INSTANCE,
                    "url": "https://new.example.com/mcp",
                    "targetChangedAt": 9,
                },
                CRED: {
                    "isAuthenticated": True,
                    "credentials": {"apiToken": "tok-1"},
                    "updatedAt": 5,
                    "connectedAt": 5,
                },
            }
        )
        assert await _resolve(store) is None

    async def test_an_edit_that_moves_the_target_records_when(self) -> None:
        store = await self._connected()
        await update_instance(
            route_request(store), "inst-1", _payload(url="https://new.example.com/mcp")
        )
        assert isinstance(store.data[PATH]["targetChangedAt"], int)
        await update_instance(
            route_request(store),
            "inst-1",
            _payload(url="https://new.example.com/mcp", description="x"),
        )
        changed = store.data[PATH]["targetChangedAt"]
        await update_instance(
            route_request(store),
            "inst-1",
            _payload(url="https://new.example.com/mcp", name="Other"),
        )
        assert store.data[PATH]["targetChangedAt"] == changed  # a rename is not a move

    async def test_an_oauth_client_or_issuer_change_refuses_the_credential(
        self,
    ) -> None:
        oauth = {
            **INSTANCE,
            "authMode": "oauth",
            "tokenUrl": "https://auth.example.com/token",
        }
        store = FakeConfigService({PATH: oauth, CLIENT: {"clientId": "c1"}})
        fp = await mcp_service.current_target_fingerprint(oauth, store)
        store.data[CRED] = {
            "isAuthenticated": True,
            "oauthTokens": {"accessToken": "a"},
            FINGERPRINT_FIELD: fp,
        }
        assert (await _resolve(store))["isAuthenticated"] is True
        store.data[CLIENT] = {"clientId": "c2"}  # another OAuth app
        assert await _resolve(store) is None
        store.data[CLIENT] = {"clientId": "c1"}
        store.data[CRED] = {
            "isAuthenticated": True,
            "oauthTokens": {"accessToken": "a"},
            FINGERPRINT_FIELD: fp,
        }
        store.data[PATH] = {
            **oauth,
            "tokenUrl": "https://other-auth.example.com/token",
        }  # another issuer
        assert await _resolve(store) is None


def _auth_body() -> Any:  # noqa: ANN401
    from app.api.routes.mcp_servers import AuthenticateRequest

    return AuthenticateRequest(api_token="tok-1")


class TestRefresh:
    """A credential bound to an old target is not refreshed: refreshing it would only keep alive what can never be used."""

    OAUTH = {
        **INSTANCE,
        "authMode": "oauth",
        "tokenUrl": "https://auth.example.com/token",
        "orgId": "org-1",
    }

    async def _store(self, **instance: Any) -> FakeConfigService:  # noqa: ANN401
        store = FakeConfigService(
            {PATH: {**self.OAUTH, **instance}, CLIENT: {"clientId": "c1"}}
        )
        fp = await mcp_service.current_target_fingerprint(self.OAUTH, store)
        store.data[CRED] = {
            "isAuthenticated": True,
            "orgId": "org-1",
            FINGERPRINT_FIELD: fp,
            "oauthTokens": {
                "accessToken": "a",
                "refreshToken": "r",
                "tokenUrl": "https://auth.example.com/token",
                "clientId": "c1",
            },
        }
        return store

    async def _refresh(self, store: FakeConfigService) -> AsyncMock:
        from app.agents.mcp import oauth_client, token_refresh
        from app.agents.mcp.models import OAuthTokens

        answer = AsyncMock(
            return_value=OAuthTokens(access_token="a2", refresh_token="r2")
        )
        with patch.object(oauth_client, "refresh_access_token", new=answer):
            try:
                await token_refresh.refresh_credential_record(
                    "inst-1", "admin-1", store
                )
            finally:
                self.sent = answer
        return answer

    async def test_a_credential_for_the_current_target_is_refreshed(self) -> None:
        store = await self._store()
        answer = await self._refresh(store)
        answer.assert_awaited_once()

    async def test_a_credential_for_an_old_target_is_not_refreshed_and_is_purged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from app.agents.mcp.token_refresh import MCPTokenRefreshError

        store = await self._store(tokenUrl="https://new-auth.example.com/token")
        caplog.set_level(logging.INFO)
        with pytest.raises(MCPTokenRefreshError) as refused:
            await self._refresh(store)
        assert refused.value.refresh_reason == "target_changed"
        self.sent.assert_not_awaited()
        assert CRED not in store.data
        assert any(
            r.levelno == logging.INFO and "another target" in r.getMessage()
            for r in caplog.records
        )

    async def test_a_credential_whose_instance_cannot_be_found_is_not_refreshed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from app.agents.mcp.token_refresh import MCPTokenRefreshError

        store = await self._store()
        del store.data[PATH]  # orphaned: nothing to judge it against
        caplog.set_level(logging.INFO)
        with pytest.raises(MCPTokenRefreshError) as refused:
            await self._refresh(store)
        assert refused.value.refresh_reason == "target_changed"
        self.sent.assert_not_awaited()
        assert CRED in store.data  # not purged: it may only be unreadable
        assert any(
            r.levelno == logging.INFO and "cannot be found" in r.getMessage()
            for r in caplog.records
        )


class TestInheritedInstance:
    """The OAuth app of an inherited instance lives with the org that owns it; a child org may override it."""

    OAUTH = {
        **INSTANCE,
        "authMode": "oauth",
        "tokenUrl": "https://auth.example.com/token",
    }

    async def _setup(self) -> tuple[FakeConfigService, FakeConfigService, Any]:
        child = FakeConfigService({PATH: dict(self.OAUTH)})
        owner = FakeConfigService({CLIENT: {"clientId": "owner-app"}})

        async def owner_of(_instance_id: str, _svc: Any) -> Any:  # noqa: ANN401
            return owner

        patcher = patch(
            "app.edition_config.resolve_instance_owner_config_service", new=owner_of
        )
        patcher.start()
        fp = await mcp_service.current_target_fingerprint(self.OAUTH, child)
        child.data[CRED] = {
            "isAuthenticated": True,
            "oauthTokens": {"accessToken": "a"},
            FINGERPRINT_FIELD: fp,
        }
        return child, owner, patcher

    async def test_an_unchanged_client_still_works_and_a_changed_one_refuses(
        self,
    ) -> None:
        child, owner, patcher = await self._setup()
        try:
            assert (await _resolve(child))["isAuthenticated"] is True
            owner.data[CLIENT] = {"clientId": "owner-app-2"}  # the owner's app changed
            assert await _resolve(child) is None
        finally:
            patcher.stop()

    async def test_the_childs_own_client_wins_and_a_change_to_it_refuses(self) -> None:
        child, owner, patcher = await self._setup()
        try:
            child.data[CLIENT] = {"clientId": "child-app"}
            child.data[CRED] = {
                "isAuthenticated": True,
                "oauthTokens": {"accessToken": "a"},
                FINGERPRINT_FIELD: await mcp_service.current_target_fingerprint(
                    self.OAUTH, child
                ),
            }
            owner.data[CLIENT] = {
                "clientId": "owner-app-3"
            }  # the owner's app is not the one in use
            assert (await _resolve(child))["isAuthenticated"] is True
            child.data[CLIENT] = {"clientId": "child-app-2"}
            assert await _resolve(child) is None
        finally:
            patcher.stop()
