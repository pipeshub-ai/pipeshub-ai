"""What a refresh stores when the credential changed while the provider answered.

A sign-in that stored newer credentials is kept; a credential removed is not written back; a refresh whose shared lock
expired stores nothing; and a toolset refresh that waited for another one sends the stored refresh token, not the one
it was asked to spend.
"""
from __future__ import annotations

import asyncio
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
from tests.support.config_double import bridge_cas_class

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


bridge_cas_class(_Store)


def _note_lock_requests(config: _Store) -> asyncio.Event:
    """Set once a refresh lock is asked for while it is taken (a second holder waits for it)."""
    asked = asyncio.Event()
    create = config.create_config_if_absent

    async def create_noting_a_wait(key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        created = await create(key, value, **kw)
        if not created and "refresh-lock" in key:
            asked.set()
        return created

    config.create_config_if_absent = create_noting_a_wait  # type: ignore[method-assign]
    return asked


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
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "c1"})  # a live connector: the save refuses a deleted one
    service = TokenRefreshService(store, graph)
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
        lock_asked = _note_lock_requests(config)
        reads = 0
        deletion: asyncio.Task | None = None
        read = source._load

        async def load_then_disconnect() -> Any:  # noqa: ANN401
            nonlocal reads, deletion
            stored = await read()
            reads += 1
            if reads == 2:  # the read just before the save
                deletion = asyncio.create_task(store.delete_credentials("inst-1", "user-1"))
                # Until the delete either asked for the renewal's lock or (without one) finished.
                await asyncio.wait({deletion, asyncio.ensure_future(lock_asked.wait())}, return_when=asyncio.FIRST_COMPLETED)
            return stored

        source._load = load_then_disconnect

        async def endpoint(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
            return OAuthTokens(access_token="at-refreshed", refresh_token="rt-2", expires_in=3600)

        with patch.object(auth_module, "refresh_access_token", endpoint):
            await source.access_token()
        assert deletion is not None
        await deletion

        assert path not in config.data


class TestASignInWithoutARefreshToken:
    """A sign-in to a provider that grants no refresh token lands while a refresh of the old grant runs: it is kept."""

    SIGNED_IN = {"access_token": "at-signin", "expires_in": 3600}

    async def test_connector(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED}})
        _Provider.meanwhile = lambda: store.data[CONNECTOR_PATH].update(credentials=dict(self.SIGNED_IN))

        token = await _refresh_connector(store)

        assert store.data[CONNECTOR_PATH]["credentials"] == self.SIGNED_IN
        assert token.access_token == "at-signin"

    async def test_toolset(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": EXPIRED}})
        _Provider.meanwhile = lambda: store.data[TOOLSET_PATH].update(credentials=dict(self.SIGNED_IN))

        token = await _refresh_toolset(store)

        assert store.data[TOOLSET_PATH]["credentials"] == self.SIGNED_IN
        assert token.access_token == "at-signin"


class TestLockLost:
    """Another process took the lock (it expired) while the provider answered: nothing is stored."""

    async def test_toolset(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": EXPIRED}})
        lock_key = "/services/oauths/toolsets/refresh-locks/inst-1/user-1"
        _Provider.meanwhile = lambda: store.data.update({lock_key: {"owner": "successor"}})

        with pytest.raises(RefreshLockLostError):
            await _refresh_toolset(store)

        assert store.data[TOOLSET_PATH]["credentials"] == EXPIRED
        assert store.data[lock_key] == {"owner": "successor"}

    async def test_api_action(self) -> None:
        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi import auth as auth_module
        from app.agents.openapi.executor import ApiCallError

        store, config = TestApiAction._seeded()
        lock_key = "/services/api-toolsets/refresh-locks/inst-1/user-1"
        before = copy.deepcopy(config.data["/services/api-toolsets/credentials/inst-1/user-1"])

        async def endpoint(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
            config.data[lock_key] = {"owner": "successor"}
            return OAuthTokens(access_token="at-refreshed", refresh_token="rt-2", expires_in=3600)

        with patch.object(auth_module, "refresh_access_token", endpoint), pytest.raises(ApiCallError):
            await TestApiAction._source(store).access_token()

        assert config.data["/services/api-toolsets/credentials/inst-1/user-1"] == before

    async def test_notion_connection(self) -> None:
        from app.connectors.core.base.user_access import UserConnection, connection_path
        from app.connectors.sources.notion import per_user

        path = connection_path("c1", "u1")
        connection = UserConnection(user_id="u1", email="u@example.com", token="at-0", source_user_id="n1",
                                    source_email="u@example.com", connected_at=5, refresh_token="rt-1", method="oauth")
        store = _Store({path: connection.to_dict()})
        store.list_keys_in_directory = AsyncMock(return_value=[])  # type: ignore[attr-defined]
        lock_key = per_user.connection_refresh_lock_key("c1", "u1")
        _Provider.meanwhile = lambda: store.data.update({lock_key: {"owner": "successor"}})

        with patch.object(per_user, "user_oauth_config", AsyncMock(return_value=MagicMock())), \
             patch.object(per_user, "OAuthProvider", _Provider):
            refreshed = await per_user.refresh_connection(
                connection, connector_id="c1", config_service=store, org_id="o1", logger=MagicMock())

        assert refreshed is None
        assert store.data[path] == connection.to_dict()

    async def test_mcp(self) -> None:
        from app.agents.mcp import oauth_client as oauth_client_module
        from app.agents.mcp.models import OAuthTokens
        from app.agents.mcp.token_refresh import (
            MCPTokenRefreshError,
            refresh_credential_record,
        )

        cred_path, lock_key = "/services/mcp/credentials/inst-1/user-1", "/services/mcp/refresh-locks/inst-1/user-1"
        record = {"isAuthenticated": True, "oauthTokens": {"accessToken": "at-0", "refreshToken": "rt-1", "expiresIn": 3600,
                                                          "tokenUrl": "https://auth.example.com/token"}}
        store = _Store({cred_path: record, "/services/mcp/dcr-clients/inst-1": {"clientId": "client"}})

        async def endpoint(**_: Any) -> OAuthTokens:  # noqa: ANN401
            store.data[lock_key] = {"owner": "successor"}
            return OAuthTokens(access_token="at-1", refresh_token="rt-2", expires_in=3600, token_url="https://auth.example.com/token")

        with patch.object(oauth_client_module, "refresh_access_token", new=endpoint), \
             pytest.raises(MCPTokenRefreshError, match="expired before the new token was stored"):
            await refresh_credential_record("inst-1", "user-1", store)

        assert store.data[cred_path] == record


class TestApiActionClientCredentials:
    async def test_a_credential_deleted_during_a_renewal_stays_deleted(self) -> None:
        """A client-credentials renewal takes the shared lock too, so a delete between its last read and its save waits."""
        import asyncio

        from app.agents.mcp.models import OAuthTokens
        from app.agents.openapi import auth as auth_module
        from app.agents.openapi.auth import OAuthTokenSource
        from app.agents.openapi.models import (
            ApiToolsetCredentials,
            AuthScheme,
            AuthType,
        )
        from app.agents.openapi.store import ApiToolsetStore

        path = "/services/api-toolsets/credentials/inst-1/user-1"
        config = _Store({path: {"clientId": "cid", "clientSecret": "secret"}})
        store = ApiToolsetStore(config)
        lock_asked = _note_lock_requests(config)
        scheme = AuthScheme(name="cc", type=AuthType.OAUTH2_CLIENT_CREDENTIALS, token_url="https://auth.example.com/token")
        reads = 0
        deletion: asyncio.Task | None = None

        async def load() -> Any:  # noqa: ANN401
            nonlocal reads, deletion
            stored = await store.get_credentials("inst-1", "user-1")
            reads += 1
            if reads == 2:  # the read just before the save
                deletion = asyncio.create_task(store.delete_credentials("inst-1", "user-1"))
                # Until the delete either asked for the renewal's lock or (without one) finished.
                await asyncio.wait({deletion, asyncio.ensure_future(lock_asked.wait())}, return_when=asyncio.FIRST_COMPLETED)
            return stored

        async def save(updated: ApiToolsetCredentials) -> None:
            await store.save_credentials("inst-1", "user-1", updated)

        source = OAuthTokenSource(scheme, ApiToolsetCredentials(client_id="cid", client_secret="secret"),
                                  token_url="https://auth.example.com/token", allow_private=True, save=save, load=load,
                                  lock_key="inst-1/user-1", shared_lock=lambda: store.refresh_lock("inst-1", "user-1"))

        async def token(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
            return OAuthTokens(access_token="at-cc", expires_in=3600)

        with patch.object(auth_module, "request_client_credentials_token", token):
            await source.access_token()
        assert deletion is not None
        await deletion

        assert path not in config.data


class TestSignIn:
    """The OAuth callback's save of new credentials, against a refresh that holds the credential's lock."""

    @staticmethod
    def _provider(store: _Store) -> Any:  # noqa: ANN401
        config = oauth_service.OAuthConfig(client_id="c", client_secret="s", redirect_uri="https://app.example/cb",
                                           authorize_url="https://idp.example/a", token_url="https://idp.example/t")
        provider = _REAL_PROVIDER(config, store, CONNECTOR_PATH)
        provider.exchange_code_for_token = AsyncMock(  # type: ignore[method-assign]
            return_value=OAuthToken(access_token="at-signin", refresh_token="rt-signin", expires_in=3600))
        return provider

    @staticmethod
    def _store() -> _Store:
        return _Store({CONNECTOR_PATH: {"auth": {}, "credentials": EXPIRED, "oauth": {"state": "s1", "code_verifier": "v"}}})

    async def test_it_waits_out_a_refresh_holding_the_lock_and_then_stores(self) -> None:
        import asyncio

        store = self._store()
        lock_key = "/services/connectors/c1/refresh-lock"
        store.data[lock_key] = {"owner": "refresh"}

        async def the_refresh_ends() -> None:
            await asyncio.sleep(0.3)
            store.data[CONNECTOR_PATH]["credentials"] = {"access_token": "at-refreshed", "refresh_token": "rt-2"}
            del store.data[lock_key]

        ends = asyncio.create_task(the_refresh_ends())
        token = await self._provider(store).handle_callback("code-1", "s1")
        await ends

        assert token.access_token == "at-signin"
        assert store.data[CONNECTOR_PATH]["credentials"]["access_token"] == "at-signin"

    @pytest.mark.timeout(60)
    async def test_a_sign_in_that_cannot_get_the_lock_stores_nothing_and_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.utils import cluster_refresh_lock as refresh_locks

        monkeypatch.setattr(refresh_locks, "CLUSTER_LOCK_TTL_SECONDS", 0.2)
        monkeypatch.setattr(oauth_service, "SIGN_IN_LOCK_MARGIN_SECONDS", 0.1, raising=False)
        store = self._store()
        store.data["/services/connectors/c1/refresh-lock"] = {"owner": "someone, forever"}

        with pytest.raises(oauth_service.OAuthStoreUnavailableError):
            await self._provider(store).handle_callback("code-1", "s1")

        assert store.data[CONNECTOR_PATH]["credentials"] == EXPIRED


async def test_a_sign_in_whose_save_fails_writes_nothing_else() -> None:
    """The exchange worked but storing its credentials failed: nothing else is written, so a settings change made during
    the callback is not reverted (the code's claim stops a replay). The failure surfaces as the store being unavailable,
    which the callback route answers without marking the connector signed out."""
    store = TestSignIn._store()
    set_config = store.set_config
    saves = 0

    async def failing_save(key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        nonlocal saves
        if key == CONNECTOR_PATH:
            saves += 1
            raise ConnectionError("store unreachable")
        return await set_config(key, value, **kw)

    store.set_config = failing_save  # type: ignore[method-assign]
    with pytest.raises(oauth_service.OAuthStoreUnavailableError):
        await TestSignIn._provider(store).handle_callback("code-1", "s1")

    assert saves == 1
    assert store.data[CONNECTOR_PATH]["credentials"] == EXPIRED


async def test_an_api_action_delete_during_a_renewal_answers_503_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from app.agents.openapi.models import ApiToolsetInstance, AuthScheme, AuthType
    from app.api.routes import api_toolsets as routes
    from app.utils import cluster_refresh_lock as refresh_locks

    monkeypatch.setattr(refresh_locks, "CLUSTER_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(refresh_locks, "CLUSTER_LOCK_POLL_SECONDS", 0.01)
    store, config = TestApiAction._seeded()
    config.data["/services/api-toolsets/refresh-locks/inst-1/user-1"] = {"owner": "a renewal"}
    instance = ApiToolsetInstance(
        id="inst-1", org_id="org-1", created_by="user-1", name="Acme", spec_title="Acme", openapi_version="3.0.0",
        spec_hash="h", base_url="https://api.example.com", timeout_seconds=30, operations=[], created_at=1, updated_at=1,
        auth_scheme=AuthScheme(name="oauth", type=AuthType.OAUTH2_AUTHORIZATION_CODE, token_url="https://auth.example.com/token"),
    )

    with pytest.raises(HTTPException) as answered:
        await routes._delete_credentials(store, instance, "user-1")

    assert answered.value.status_code == 503
    assert answered.value.headers == {"Retry-After": "5"}
    assert "/services/api-toolsets/credentials/inst-1/user-1" in config.data


class TestWhatTheWaitingRefreshFinds:
    """What is stored when a refresh that waited for the lock starts, before it calls the provider."""

    SIGNED_IN = {"access_token": "at-signin", "expires_in": 3600}  # a provider that grants no refresh token

    async def test_connector_a_sign_in_without_a_refresh_token_is_kept_and_nothing_is_refreshed(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": dict(self.SIGNED_IN)}})

        token = await _refresh_connector(store)

        assert token.access_token == "at-signin"
        assert _Provider.spent == []
        assert store.data[CONNECTOR_PATH]["credentials"] == self.SIGNED_IN

    async def test_connector_a_cleared_credential_is_not_refreshed(self) -> None:
        store = _Store({CONNECTOR_PATH: {"auth": {}, "credentials": {}}})

        with pytest.raises(CredentialRemovedError):
            await _refresh_connector(store)

        assert _Provider.spent == []
        assert store.data[CONNECTOR_PATH]["credentials"] == {}

    async def test_toolset_a_sign_in_without_a_refresh_token_is_kept_and_nothing_is_refreshed(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": dict(self.SIGNED_IN)}})

        token = await _refresh_toolset(store)

        assert token.access_token == "at-signin"
        assert _Provider.spent == []
        assert store.data[TOOLSET_PATH]["credentials"] == self.SIGNED_IN

    async def test_toolset_a_cleared_credential_is_not_refreshed(self) -> None:
        store = _Store({TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True, "credentials": None}})

        with pytest.raises(CredentialRemovedError):
            await _refresh_toolset(store)

        assert _Provider.spent == []


async def test_a_sign_in_keeps_a_settings_change_made_during_its_exchange() -> None:
    store = TestSignIn._store()
    provider = TestSignIn._provider(store)

    async def exchange(**_: Any) -> OAuthToken:  # noqa: ANN401
        store.data[CONNECTOR_PATH]["filters"] = {"sync": {"folders": ["legal"]}}  # an admin saves filters meanwhile
        return OAuthToken(access_token="at-signin", refresh_token="rt-signin", expires_in=3600)

    provider.exchange_code_for_token = exchange  # type: ignore[method-assign]
    await provider.handle_callback("code-1", "s1")

    saved = store.data[CONNECTOR_PATH]
    assert saved["credentials"]["access_token"] == "at-signin"
    assert saved["filters"] == {"sync": {"folders": ["legal"]}}


async def test_a_sign_in_stores_its_credentials_fields_in_the_same_write_as_its_tokens() -> None:
    """An agent's sign-in replaces tokens an admin set and an admin confirmed: the record must never hold the new
    tokens beside the old ``setByAdmin`` and version, not even between this write and the route's next one."""
    config = oauth_service.OAuthConfig(client_id="c", client_secret="s", redirect_uri="https://app.example/cb",
                                       authorize_url="https://idp.example/a", token_url="https://idp.example/t")
    store = _Store({CONNECTOR_PATH: {
        "credentials": EXPIRED, "oauth": {"state": "s1"}, "setByAdmin": True, "credentialVersion": "v-old",
    }})
    provider = _REAL_PROVIDER(
        config, store, CONNECTOR_PATH, sign_in_fields={"setByAdmin": False, "credentialVersion": "v-new"},
    )
    provider.exchange_code_for_token = AsyncMock(  # type: ignore[method-assign]
        return_value=OAuthToken(access_token="at-signin", refresh_token="rt-signin", expires_in=3600))
    writes: list[dict[str, Any]] = []
    update = store.update_config

    async def recording(key: str, change: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        done = await update(key, change, **kwargs)
        if key == CONNECTOR_PATH:
            writes.append(copy.deepcopy(store.data[CONNECTOR_PATH]))
        return done

    store.update_config = recording  # type: ignore[method-assign]
    await provider.handle_callback("code-1", "s1")

    (saved,) = [w for w in writes if (w.get("credentials") or {}).get("access_token") == "at-signin"]
    assert (saved["setByAdmin"], saved["credentialVersion"]) == (False, "v-new")


async def test_an_api_action_renewal_keeps_a_client_secret_changed_meanwhile() -> None:
    from app.agents.mcp.models import OAuthTokens
    from app.agents.openapi import auth as auth_module
    from app.agents.openapi.auth import OAuthTokenSource
    from app.agents.openapi.models import ApiToolsetCredentials, AuthScheme, AuthType
    from app.agents.openapi.store import ApiToolsetStore

    path = "/services/api-toolsets/credentials/inst-1/user-1"
    config = _Store({path: {"clientId": "cid", "clientSecret": "old-secret"}})
    store = ApiToolsetStore(config)
    scheme = AuthScheme(name="cc", type=AuthType.OAUTH2_CLIENT_CREDENTIALS, token_url="https://auth.example.com/token")

    async def save(updated: ApiToolsetCredentials) -> None:
        await store.save_credentials("inst-1", "user-1", updated)

    async def load() -> Any:  # noqa: ANN401
        return await store.get_credentials("inst-1", "user-1")

    source = OAuthTokenSource(scheme, ApiToolsetCredentials(client_id="cid", client_secret="old-secret"),
                              token_url="https://auth.example.com/token", allow_private=True, save=save, load=load,
                              lock_key="inst-1/user-1", shared_lock=lambda: store.refresh_lock("inst-1", "user-1"))

    async def token(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
        config.data[path]["clientSecret"] = "new-secret"  # the admin rotates the secret while the server answers
        return OAuthTokens(access_token="at-cc", expires_in=3600)

    with patch.object(auth_module, "request_client_credentials_token", token):
        assert await source.access_token() == "at-cc"

    assert config.data[path]["clientSecret"] == "new-secret"
    assert config.data[path]["oauth"]["accessToken"] == "at-cc"



async def test_an_api_action_renewal_whose_lock_expires_while_it_reloads_stores_nothing() -> None:
    """The lock is lost after the server answered, while the record is read again (another process may have taken it
    and removed the sign-in): the renewal stores nothing, so a removed sign-in does not come back."""
    from app.agents.mcp.models import OAuthTokens
    from app.agents.openapi import auth as auth_module
    from app.agents.openapi.auth import ApiCallError, OAuthTokenSource
    from app.agents.openapi.models import ApiToolsetCredentials, AuthScheme, AuthType
    from app.agents.openapi.store import ApiToolsetStore
    from app.utils.cluster_refresh_lock import HeldLock

    path = "/services/api-toolsets/credentials/inst-1/user-1"
    config = _Store({path: {"clientId": "cid", "clientSecret": "secret"}})
    store = ApiToolsetStore(config)
    scheme = AuthScheme(name="cc", type=AuthType.OAUTH2_CLIENT_CREDENTIALS, token_url="https://auth.example.com/token")
    answered = False
    lost = False
    saves = 0

    async def save(updated: ApiToolsetCredentials) -> None:
        nonlocal saves
        saves += 1
        await store.save_credentials("inst-1", "user-1", updated)

    async def load() -> Any:  # noqa: ANN401
        nonlocal lost
        lost = lost or answered  # the reload after the server answered is where the lock runs out
        return await store.get_credentials("inst-1", "user-1")

    async def held(_self: HeldLock) -> bool:
        return not lost

    source = OAuthTokenSource(scheme, ApiToolsetCredentials(client_id="cid", client_secret="secret"),
                              token_url="https://auth.example.com/token", allow_private=True, save=save, load=load,
                              lock_key="inst-1/user-1", shared_lock=lambda: store.refresh_lock("inst-1", "user-1"))

    async def token(*_: Any, **__: Any) -> OAuthTokens:  # noqa: ANN401
        nonlocal answered
        answered = True
        return OAuthTokens(access_token="at-cc", expires_in=3600)

    with patch.object(auth_module, "request_client_credentials_token", token), patch.object(HeldLock, "held", held):
        with pytest.raises(ApiCallError):
            await source.access_token()

    assert saves == 0
    assert "oauth" not in config.data[path]
