"""What a refresh stores when the credential changed while the provider answered.

A sign-in that stored newer credentials is kept; a credential removed is not written back; a refresh whose shared lock
expired stores nothing; and a toolset refresh that waited for another one sends the stored refresh token, not the one
it was asked to spend.
"""
from __future__ import annotations

import copy
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.token_service import (
    oauth_service,
    token_refresh_service,
    toolset_token_refresh_service,
)
from app.connectors.core.base.token_service.oauth_service import OAuthToken
from app.connectors.core.base.token_service.token_refresh_service import (
    CredentialRemovedError,
    TokenRefreshService,
)
from app.connectors.core.base.token_service.toolset_token_refresh_service import (
    ToolsetTokenRefreshService,
)
from app.utils.cluster_refresh_lock import (
    CLUSTER_LOCK_TTL_SECONDS,
    TOKEN_REQUEST_TIMEOUT_SECONDS,
    RefreshLockLostError,
)

CONNECTOR_PATH = "/services/connectors/c1/config"
TOOLSET_PATH = "/services/toolsets/inst-1/user-1"
_REAL_PROVIDER = oauth_service.OAuthProvider
EXPIRED = {"access_token": "at-0", "refresh_token": "rt-1", "expires_in": 1, "created_at": "2020-01-01T00:00:00"}


class _Store:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = copy.deepcopy(data)
        self.writes: list[str] = []

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.data[key]) if key in self.data else default

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self.data[key] = copy.deepcopy(value)
        self.writes.append(key)
        return True

    async def create_config_if_absent(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        if key in self.data:
            return False
        self.data[key] = copy.deepcopy(value)
        return True

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key, None) is not None


class _FlakyRead(_Store):
    """A store whose next read of ``key`` fails, the way ConfigurationService does: raised only with raise_on_error."""

    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self.fail_next: str | None = None

    async def get_config(self, key: str, default: Any = None, *, raise_on_error: bool = False, **kw: Any) -> Any:  # noqa: ANN401
        if key == self.fail_next:
            self.fail_next = None
            if raise_on_error:
                raise ConnectionError("store unreachable")
            return default
        return await super().get_config(key, default, **kw)


class _Provider:
    """The provider; ``meanwhile`` runs while it answers, as another writer would."""

    meanwhile: Any = None
    spent: list[str] = []

    def __init__(self, **_: Any) -> None:  # noqa: ANN401
        pass

    async def refresh_access_token(self, refresh_token: str, *, persist: bool = True) -> OAuthToken:
        type(self).spent.append(refresh_token)
        if type(self).meanwhile is not None:
            type(self).meanwhile()
        return OAuthToken(access_token="at-refreshed", refresh_token="rt-refreshed", expires_in=3600)

    async def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _provider() -> Any:  # noqa: ANN401
    _Provider.meanwhile, _Provider.spent = None, []
    with patch.object(oauth_service, "OAuthProvider", _Provider):
        yield


async def _refresh_connector(store: _Store) -> OAuthToken:
    service = TokenRefreshService(store, MagicMock())
    with patch.object(TokenRefreshService, "_build_complete_oauth_config", AsyncMock(return_value={})), \
         patch.object(token_refresh_service, "carry_oauth_url_settings"), \
         patch.object(token_refresh_service, "pin_oauth_urls"), \
         patch.object(token_refresh_service, "get_oauth_config"):
        return await service.refresh_now("c1", "GITLAB", "rt-1")


async def _refresh_toolset(store: _Store, refresh_token: str = "rt-1") -> OAuthToken:
    service = ToolsetTokenRefreshService(store)
    oauth = {"tokenUrl": "https://auth.example.com/token", "clientId": "c", "clientSecret": "s"}
    with patch.object(ToolsetTokenRefreshService, "_build_complete_oauth_config", AsyncMock(return_value=oauth)), \
         patch.object(toolset_token_refresh_service, "get_oauth_config"):
        return await service._perform_token_refresh(TOOLSET_PATH, "JIRA", refresh_token)


class TestConnector:
    async def test_a_sign_in_stored_while_refreshing_is_kept(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED}})
        signed_in = {"access_token": "at-signin", "refresh_token": "rt-signin", "expires_in": 3600}
        _Provider.meanwhile = lambda: store.data[CONNECTOR_PATH].update(credentials=dict(signed_in))

        token = await _refresh_connector(store)

        assert store.data[CONNECTOR_PATH]["credentials"] == signed_in
        assert token.access_token == "at-signin"

    async def test_a_connector_removed_while_refreshing_is_not_written_back(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED}})
        _Provider.meanwhile = lambda: store.data.pop(CONNECTOR_PATH)

        with pytest.raises(CredentialRemovedError):
            await _refresh_connector(store)

        assert CONNECTOR_PATH not in store.data

    async def test_a_refresh_whose_lock_expired_stores_nothing(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED}})
        _Provider.meanwhile = lambda: store.data.update({"/services/connectors/c1/refresh-lock": {"owner": "successor"}})

        with pytest.raises(RefreshLockLostError):
            await _refresh_connector(store)

        assert store.data[CONNECTOR_PATH]["credentials"] == EXPIRED
        assert store.data["/services/connectors/c1/refresh-lock"] == {"owner": "successor"}


class TestToolset:
    async def test_a_waiter_sends_the_stored_refresh_token_not_the_one_it_was_given(self) -> None:
        """Another refresh rotated the token, and its access token has expired since: the stored refresh token is the
        live one."""
        rotated = {**EXPIRED, "refresh_token": "rt-2"}
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": rotated}})

        await _refresh_toolset(store, refresh_token="rt-1")

        assert _Provider.spent == ["rt-2"]

    async def test_a_sign_in_stored_while_refreshing_is_kept(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": EXPIRED}})
        signed_in = {"access_token": "at-signin", "refresh_token": "rt-signin", "expires_in": 3600}
        _Provider.meanwhile = lambda: store.data[TOOLSET_PATH].update(credentials=dict(signed_in))

        token = await _refresh_toolset(store)

        assert store.data[TOOLSET_PATH]["credentials"] == signed_in
        assert token.access_token == "at-signin"

    async def test_a_credential_removed_while_refreshing_is_not_written_back(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": EXPIRED}})
        _Provider.meanwhile = lambda: store.data.pop(TOOLSET_PATH)

        with pytest.raises(CredentialRemovedError):
            await _refresh_toolset(store)

        assert TOOLSET_PATH not in store.data


def test_a_token_request_ends_well_inside_the_lock_it_runs_under() -> None:
    assert TOKEN_REQUEST_TIMEOUT_SECONDS * 3 <= CLUSTER_LOCK_TTL_SECONDS


async def test_the_provider_session_carries_the_token_request_timeout() -> None:
    config = oauth_service.OAuthConfig(client_id="c", client_secret="s", redirect_uri="https://app.example/cb",
                                       authorize_url="https://idp.example/a", token_url="https://idp.example/t")
    provider = _REAL_PROVIDER(config, MagicMock(), CONNECTOR_PATH)
    try:
        session = await provider.session
        assert session.timeout.total == TOKEN_REQUEST_TIMEOUT_SECONDS
    finally:
        await provider.close()


class TestAFailedReadIsNotARemoval:
    async def test_connector_a_failed_read_while_storing_retries_and_keeps_a_newer_sign_in(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The read before the save fails once: that is retried, never answered from the copy read before the refresh."""
        monkeypatch.setattr(token_refresh_service, "CREDENTIAL_SAVE_RETRY_DELAY_SECONDS", 0)
        store = _FlakyRead({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED}})
        signed_in = {"access_token": "at-signin", "refresh_token": "rt-signin", "expires_in": 3600}

        def meanwhile() -> None:
            store.data[CONNECTOR_PATH]["credentials"] = dict(signed_in)
            store.fail_next = CONNECTOR_PATH

        _Provider.meanwhile = meanwhile
        token = await _refresh_connector(store)

        assert store.data[CONNECTOR_PATH]["credentials"] == signed_in
        assert token.access_token == "at-signin"

    async def test_toolset_a_failed_read_while_storing_is_retried_not_taken_for_a_removal(self) -> None:
        store = _FlakyRead({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": EXPIRED}})

        def meanwhile() -> None:
            store.fail_next = TOOLSET_PATH

        _Provider.meanwhile = meanwhile
        token = await _refresh_toolset(store)

        assert token.access_token == "at-refreshed"
        assert store.data[TOOLSET_PATH]["credentials"]["refresh_token"] == "rt-refreshed"


async def test_toolset_an_adopted_token_ends_the_run_of_rejections() -> None:
    """Two rejections, then a refresh that finds the token another process stored: the next rejection starts a new count."""
    live = {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}
    store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": live}})
    service = ToolsetTokenRefreshService(store)
    service._invalid_refresh_failures[TOOLSET_PATH] = 2
    with patch.object(toolset_token_refresh_service, "get_oauth_config"):
        token = await service._perform_token_refresh(TOOLSET_PATH, "JIRA", "rt-1")
    assert token.access_token == "at-2"
    assert TOOLSET_PATH not in service._invalid_refresh_failures


class TestApiAction:
    """An API action's OAuth sign-in, renewed in the query service."""

    @staticmethod
    def _source(store: Any, instance_id: str = "inst-1", owner_id: str = "user-1") -> Any:  # noqa: ANN401
        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi.auth import OAuthTokenSource
        from app.agents.openapi.models import (
            ApiToolsetCredentials,
            AuthScheme,
            AuthType,
        )

        creds = ApiToolsetCredentials(oauth=OAuthTokens(access_token="at-0", refresh_token="rt-1", expires_in=1,
                                                        created_at="2020-01-01T00:00:00Z", token_url="https://auth.example.com/token"))
        scheme = AuthScheme(name="oauth", type=AuthType.OAUTH2_AUTHORIZATION_CODE, token_url="https://auth.example.com/token")

        async def save(updated: ApiToolsetCredentials) -> None:
            await store.save_credentials(instance_id, owner_id, updated)

        async def load() -> Any:  # noqa: ANN401
            return await store.get_credentials(instance_id, owner_id)

        return OAuthTokenSource(scheme, creds, token_url="https://auth.example.com/token", allow_private=True, save=save,
                                load=load, lock_key=f"{instance_id}/{owner_id}",
                                shared_lock=lambda: store.refresh_lock(instance_id, owner_id))

    @staticmethod
    def _seeded() -> tuple[Any, _Store]:
        from app.agents.openapi.store import ApiToolsetStore

        config = _Store({"/services/api-toolsets/credentials/inst-1/user-1": {"oauth": {
            "accessToken": "at-0", "refreshToken": "rt-1", "expiresIn": 1, "createdAt": "2020-01-01T00:00:00Z",
            "tokenUrl": "https://auth.example.com/token"}}})
        return ApiToolsetStore(config), config

    async def test_a_new_sign_in_without_a_refresh_token_is_kept(self) -> None:
        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi import auth as auth_module

        store, config = self._seeded()
        path = "/services/api-toolsets/credentials/inst-1/user-1"

        async def endpoint(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
            # The user signs in again meanwhile, to an API that grants no offline access: no refresh token.
            config.data[path] = {"oauth": {"accessToken": "at-signin", "expiresIn": 3600}}
            return OAuthTokens(access_token="at-refreshed", refresh_token="rt-2", expires_in=3600)

        with patch.object(auth_module, "refresh_access_token", endpoint):
            token = await self._source(store).access_token()

        assert token == "at-signin"
        assert config.data[path]["oauth"]["accessToken"] == "at-signin"
        assert "refreshToken" not in config.data[path]["oauth"]

    async def test_a_credential_deleted_during_a_renewal_stays_deleted(self) -> None:
        """The user disconnects right after the renewal's last read of the credential and before its save."""
        import asyncio

        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi import auth as auth_module

        store, config = self._seeded()
        path = "/services/api-toolsets/credentials/inst-1/user-1"
        source = self._source(store)
        reads = 0
        deletion: asyncio.Task | None = None
        read = source._load

        async def load_then_disconnect() -> Any:  # noqa: ANN401
            nonlocal reads, deletion
            stored = await read()
            reads += 1
            if reads == 2:  # the read just before the save
                deletion = asyncio.create_task(store.delete_credentials("inst-1", "user-1"))
                await asyncio.sleep(0.05)  # done by now, unless it waits for the renewal's lock
            return stored

        source._load = load_then_disconnect

        async def endpoint(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
            return OAuthTokens(access_token="at-refreshed", refresh_token="rt-2", expires_in=3600)

        with patch.object(auth_module, "refresh_access_token", endpoint):
            await source.access_token()
        assert deletion is not None
        await deletion

        assert path not in config.data
