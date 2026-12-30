"""Two processes refresh one stored OAuth credential at once: the provider is called once.

Each refresher runs in its own forked process, so its in-process locks are its own, as in two workers or two pods. The
config store is shared between them (a manager dict with an atomic create-if-absent, the one property the lock needs).
The stub token endpoint holds the first request until a second one arrives (or a few seconds pass), so without a lock
shared by both processes the two requests overlap and both spend the refresh token.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import multiprocessing
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agents.mcp.models import OAuthTokens
from app.config.configuration_service import NO_CHANGE

if TYPE_CHECKING:
    from collections.abc import Callable

# Forked, not spawned: the refreshers run with this module's patches and need no fresh import of the app. The children
# touch only asyncio, logging (reset at fork) and the manager's proxies, none of which a parent thread holds a lock on.
pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
_FORK = multiprocessing.get_context("fork")
HOLD_SECONDS = 3.0
CONNECTOR_PATH = "/services/connectors/c1/config"
TOOLSET_PATH = "/services/toolsets/inst-1/user-1"



def _live_graph() -> MagicMock:
    """A graph that finds the connector live: a refresh does not store into a deleted or deleting one."""
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "c1"})
    return graph

class _SharedConfig:
    """The ConfigurationService calls the refreshers make, on a dict every process sees."""

    def __init__(self, data: Any, lock: Any, writes: Any) -> None:  # noqa: ANN401
        self._data, self._lock, self._writes = data, lock, writes

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, **_: Any) -> Any:  # noqa: ANN401
        value = self._data.get(key)
        return copy.deepcopy(value) if value is not None else default

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self._data[key] = copy.deepcopy(value)
        self._writes.append(key)
        return True

    async def update_config(self, key: str, mutate: Any, *, default: Any = None, **_: Any) -> bool:  # noqa: ANN401
        # Atomic, as the store's compare-and-set: a read-then-write here lets both processes stamp a legacy credential.
        with self._lock:
            current = self._data.get(key)
            updated = mutate(copy.deepcopy(current) if current is not None else default)
            if inspect.isawaitable(updated):
                updated = await updated
            if updated is NO_CHANGE:
                return True
            self._data[key] = copy.deepcopy(updated)
            self._writes.append(key)
            return True

    async def create_config_if_absent(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:  # noqa: ANN401
        with self._lock:
            if key in self._data:
                return False
            self._data[key] = value
            return True

    async def delete_config(self, key: str) -> bool:
        self._data.pop(key, None)
        return True

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        return [key for key in list(self._data.keys()) if key.startswith(prefix)]


class _World:
    def __init__(self, manager: Any, data: dict[str, Any]) -> None:  # noqa: ANN401
        self.data = manager.dict(data)
        self.writes = manager.list()
        self.calls = manager.list()
        self.results = manager.dict()
        self.lock = manager.Lock()
        self.second_call = manager.Event()
        self.start = _FORK.Barrier(2)

    def config(self) -> _SharedConfig:
        return _SharedConfig(self.data, self.lock, self.writes)

    async def token_request(self, spent: str) -> int:
        """Record a call to the provider; the first waits for a second (or HOLD_SECONDS). Returns its number."""
        with self.lock:
            self.calls.append(spent)
            n = len(self.calls)
        if n == 1:
            await asyncio.to_thread(self.second_call.wait, HOLD_SECONDS)
        else:
            self.second_call.set()
        return n


def _race(world: _World, refresh: Callable[[_World, int], Any]) -> None:
    def child(index: int) -> None:
        async def main() -> None:
            world.start.wait(10)
            try:
                world.results[index] = await refresh(world, index)
            except Exception as e:  # reported to the parent, which fails the test
                world.results[index] = f"error: {type(e).__name__}: {e}"

        asyncio.run(main())

    procs = [_FORK.Process(target=child, args=(i,)) for i in range(2)]
    try:
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        assert [p.exitcode for p in procs] == [0, 0]
    finally:
        for p in procs:
            if p.is_alive():
                p.terminate()
                p.join(5)


@pytest.fixture
def manager():  # noqa: ANN201
    with _FORK.Manager() as m:
        yield m


class _Provider:
    """`OAuthProvider` as the refreshers build it; the token request goes to the shared stub endpoint."""

    world: _World

    def __init__(self, *_: Any, **__: Any) -> None:  # noqa: ANN401
        pass

    async def refresh_access_token(self, refresh_token: str, *, persist: bool = True) -> Any:  # noqa: ANN401
        from app.connectors.core.base.token_service.oauth_service import OAuthToken

        n = await self.world.token_request(refresh_token)
        return OAuthToken(access_token=f"at-{n}", refresh_token=f"rt-{n + 1}", expires_in=3600)

    async def close(self) -> None:
        return None


def _expired_credentials() -> dict[str, Any]:
    return {"access_token": "at-0", "refresh_token": "rt-1", "expires_in": 1, "created_at": "2020-01-01T00:00:00"}


async def _refresh_connector(world: _World, _index: int) -> str:
    from app.connectors.core.base.token_service import (
        oauth_service,
        token_refresh_service,
    )
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    _Provider.world = world
    service = TokenRefreshService(world.config(), _live_graph())
    with patch.object(TokenRefreshService, "_build_complete_oauth_config", AsyncMock(return_value={})), \
         patch.object(token_refresh_service, "carry_oauth_url_settings"), \
         patch.object(token_refresh_service, "pin_oauth_urls"), \
         patch.object(token_refresh_service, "get_oauth_config"), \
         patch.object(oauth_service, "OAuthProvider", _Provider):
        token = await service.refresh_now("c1", "GITLAB", "rt-1")
    return token.access_token


async def _refresh_toolset(world: _World, _index: int) -> str:
    from app.connectors.core.base.token_service import (
        oauth_service,
        toolset_token_refresh_service,
    )
    from app.connectors.core.base.token_service.toolset_token_refresh_service import (
        ToolsetTokenRefreshService,
    )

    _Provider.world = world
    service = ToolsetTokenRefreshService(world.config())
    oauth = {"tokenUrl": "https://auth.example.com/token", "clientId": "c", "clientSecret": "s"}
    with patch.object(ToolsetTokenRefreshService, "_build_complete_oauth_config", AsyncMock(return_value=oauth)), \
         patch.object(toolset_token_refresh_service, "get_oauth_config"), \
         patch.object(oauth_service, "OAuthProvider", _Provider):
        token = await service._perform_token_refresh(TOOLSET_PATH, "JIRA", "rt-1")
    return token.access_token


class TestConnectorToken:
    def test_one_provider_call_and_the_other_process_takes_the_new_token(self, manager: Any) -> None:  # noqa: ANN401
        world = _World(manager, {CONNECTOR_PATH: {"auth": {}, "credentials": _expired_credentials()}})
        _race(world, _refresh_connector)

        assert list(world.calls) == ["rt-1"]
        assert dict(world.results) == {0: "at-1", 1: "at-1"}
        assert list(world.writes).count(CONNECTOR_PATH) == 1
        assert world.data[CONNECTOR_PATH]["credentials"]["refresh_token"] == "rt-2"
        assert "/services/connectors/c1/refresh-lock" not in world.data


class TestToolsetToken:
    def test_one_provider_call_and_the_other_process_takes_the_new_token(self, manager: Any) -> None:  # noqa: ANN401
        world = _World(manager, {TOOLSET_PATH: {"auth": {"type": "OAUTH"}, "isAuthenticated": True,
                                                "credentials": _expired_credentials()}})
        _race(world, _refresh_toolset)

        assert list(world.calls) == ["rt-1"]
        assert dict(world.results) == {0: "at-1", 1: "at-1"}
        assert list(world.writes).count(TOOLSET_PATH) == 1
        assert world.data[TOOLSET_PATH]["credentials"]["refresh_token"] == "rt-2"


async def _refresh_api_toolset(world: _World, _index: int) -> str:
    from app.agents.openapi import auth as auth_module
    from app.agents.openapi.models import ApiToolsetInstance, AuthScheme, AuthType
    from app.agents.openapi.service import build_executor
    from app.agents.openapi.store import ApiToolsetStore

    async def endpoint(_token_url: str, _client_id: str, _secret: Any, refresh_token: str, **_: Any) -> OAuthTokens:  # noqa: ANN401
        n = await world.token_request(refresh_token)
        return OAuthTokens(access_token=f"at-{n}", refresh_token=f"rt-{n + 1}", expires_in=3600)

    instance = ApiToolsetInstance(
        id="inst-1", org_id="org-1", created_by="user-1", name="Acme", spec_title="Acme", openapi_version="3.0.0",
        spec_hash="h", base_url="https://api.example.com", timeout_seconds=30, operations=[], created_at=1, updated_at=1,
        auth_scheme=AuthScheme(name="oauth", type=AuthType.OAUTH2_AUTHORIZATION_CODE, token_url="https://auth.example.com/token"),
    )
    with patch.object(auth_module, "refresh_access_token", endpoint):
        executor = await build_executor(ApiToolsetStore(world.config()), instance, "user-1")
        request = httpx.Request("GET", "https://api.example.com/things")
        await executor._auth.apply(request)
    return request.headers["Authorization"].removeprefix("Bearer ")


class TestApiToolsetToken:
    def test_one_provider_call_and_the_other_process_takes_the_new_token(self, manager: Any) -> None:  # noqa: ANN401
        path = "/services/api-toolsets/credentials/inst-1/user-1"
        stored = {"oauth": {"accessToken": "at-0", "refreshToken": "rt-1", "expiresIn": 1,
                            "createdAt": "2020-01-01T00:00:00Z", "tokenUrl": "https://auth.example.com/token"}}
        # A sign-in action always has its OAuth app; executors are refused without it.
        app = {"clientId": "app", "clientSecret": "app-secret"}
        world = _World(manager, {path: stored, "/services/api-toolsets/oauth-clients/inst-1": app})
        _race(world, _refresh_api_toolset)

        assert list(world.calls) == ["rt-1"]
        assert dict(world.results) == {0: "at-1", 1: "at-1"}
        # One write of the refreshed tokens; the other is the stamp of the target the stored credential was found for.
        assert list(world.writes).count(path) == 2
        assert world.data[path]["oauth"]["refreshToken"] == "rt-2"


async def _refresh_notion(world: _World, _index: int) -> str:
    from app.connectors.core.base.user_access import UserConnection
    from app.connectors.sources.notion import per_user

    _Provider.world = world
    connection = UserConnection(user_id="u1", email="u@example.com", token="at-0", source_user_id="n1",
                                source_email="u@example.com", connected_at=5, refresh_token="rt-1", method="oauth")
    with patch.object(per_user, "user_oauth_config", AsyncMock(return_value=MagicMock())), \
         patch.object(per_user, "OAuthProvider", _Provider):
        refreshed = await per_user.refresh_connection(
            connection, connector_id="c1", config_service=world.config(), org_id="o1", logger=MagicMock())
    return connection.token if refreshed else f"not refreshed: {refreshed}"


class TestNotionConnection:
    def test_one_provider_call_and_the_other_process_takes_the_new_token(self, manager: Any) -> None:  # noqa: ANN401
        from app.connectors.core.base.user_access import UserConnection, connection_path

        path = connection_path("c1", "u1")
        stored = UserConnection(user_id="u1", email="u@example.com", token="at-0", source_user_id="n1",
                                source_email="u@example.com", connected_at=5, refresh_token="rt-1", method="oauth")
        # A live connector: a connection saved under a connector whose config is gone is undone.
        world = _World(manager, {path: stored.to_dict(), "/services/connectors/c1/config": {"auth": {}}})
        _race(world, _refresh_notion)

        assert list(world.calls) == ["rt-1"]
        assert dict(world.results) == {0: "at-1", 1: "at-1"}
        assert world.data[path]["refreshToken"] == "rt-2"


class _StallingTokenEndpoint:
    """A token endpoint on this host: the first request hangs until the endpoint closes, the rest answer at once."""

    def __init__(self) -> None:
        import http.server
        import json
        import threading
        import time

        arrivals: list[float] = []
        self.arrivals = arrivals
        released = self.released = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # the http.server hook name
                arrivals.append(time.monotonic())
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if len(arrivals) == 1:
                    released.wait(30)  # a bound, not a timing: close() releases it
                body = json.dumps({"access_token": f"at-{len(arrivals)}", "refresh_token": f"rt-{len(arrivals) + 1}",
                                   "expires_in": 3600, "token_type": "Bearer"}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client gave up first

            def log_message(self, *_: Any) -> None:  # noqa: ANN401
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/token"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.released.set()
        self.server.shutdown()
        self.server.server_close()


class TestStalledTokenRequest:
    """The first process's token request hangs. It must fail at the request timeout, inside the lock's TTL, and only then
    may the second process send its request: the two never overlap."""

    @pytest.mark.timeout(60)
    def test_a_stalled_request_fails_cleanly_and_the_next_one_starts_after_it(
        self, manager: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        from app.connectors.core.base.token_service import oauth_service

        endpoint = _StallingTokenEndpoint()
        monkeypatch.setattr(oauth_service, "TOKEN_REQUEST_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(oauth_service, "guarded_session_kwargs", lambda **_: {})  # this host, for the test only
        config = oauth_service.OAuthConfig(client_id="c", client_secret="s", redirect_uri="https://app.example/cb",
                                           authorize_url="https://idp.example/a", token_url=endpoint.url)

        async def refresh(world: _World, _index: int) -> str:
            from app.connectors.core.base.token_service import token_refresh_service
            from app.connectors.core.base.token_service.token_refresh_service import (
                TokenRefreshService,
            )

            service = TokenRefreshService(world.config(), _live_graph())
            with patch.object(TokenRefreshService, "_build_complete_oauth_config", AsyncMock(return_value={})), \
                 patch.object(token_refresh_service, "carry_oauth_url_settings"), \
                 patch.object(token_refresh_service, "pin_oauth_urls"), \
                 patch.object(token_refresh_service, "get_oauth_config", return_value=config):
                token = await service.refresh_now("c1", "GITLAB", "rt-1")
            return token.access_token

        try:
            world = _World(manager, {CONNECTOR_PATH: {"auth": {}, "credentials": _expired_credentials()}})
            _race(world, refresh)
        finally:
            endpoint.close()

        first, second = endpoint.arrivals[:2]
        assert second - first >= 0.45, endpoint.arrivals
        assert sorted(str(r)[:6] for r in world.results.values()) == ["at-2", "error:"]
        assert world.data[CONNECTOR_PATH]["credentials"]["refresh_token"] == "rt-3"

