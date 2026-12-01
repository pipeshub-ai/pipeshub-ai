"""Two processes refresh one stored OAuth credential at once: the provider is called once.

Each refresher runs in its own forked process, so its in-process locks are its own, as in two workers or two pods. The
config store is shared between them (a manager dict with an atomic create-if-absent, the one property the lock needs).
The stub token endpoint holds the first request until a second one arrives (or a few seconds pass), so without a lock
shared by both processes the two requests overlap and both spend the refresh token.
"""
from __future__ import annotations

import asyncio
import copy
import multiprocessing
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agents.mcp.models import OAuthTokens

if TYPE_CHECKING:
    from collections.abc import Callable

# Forked, not spawned: the refreshers run with this module's patches and need no fresh import of the app. The children
# touch only asyncio, logging (reset at fork) and the manager's proxies, none of which a parent thread holds a lock on.
pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
_FORK = multiprocessing.get_context("fork")
HOLD_SECONDS = 3.0
CONNECTOR_PATH = "/services/connectors/c1/config"
TOOLSET_PATH = "/services/toolsets/inst-1/user-1"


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

    async def create_config_if_absent(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:  # noqa: ANN401
        with self._lock:
            if key in self._data:
                return False
            self._data[key] = value
            return True

    async def delete_config(self, key: str) -> bool:
        self._data.pop(key, None)
        return True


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
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert [p.exitcode for p in procs] == [0, 0]


@pytest.fixture
def manager():  # noqa: ANN201
    with _FORK.Manager() as m:
        yield m


class _Provider:
    """`OAuthProvider` as the refreshers build it; the token request goes to the shared stub endpoint."""

    world: _World

    def __init__(self, **_: Any) -> None:  # noqa: ANN401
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
    service = TokenRefreshService(world.config(), MagicMock())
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
        world = _World(manager, {path: stored})
        _race(world, _refresh_api_toolset)

        assert list(world.calls) == ["rt-1"]
        assert dict(world.results) == {0: "at-1", 1: "at-1"}
        assert list(world.writes).count(path) == 1
        assert world.data[path]["oauth"]["refreshToken"] == "rt-2"
