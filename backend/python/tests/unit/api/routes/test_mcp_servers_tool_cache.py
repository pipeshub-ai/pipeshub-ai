"""The server listings and the Discover button with the tool cache."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.mcp.client import ToolListing
from app.api.routes import mcp_servers
from app.api.routes.mcp_servers import get_instance_tools, get_my_mcp_servers
from tests.support.bound_org import bind_test_org
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService, route_request

if TYPE_CHECKING:
    from collections.abc import Iterator

_CREDENTIALS = "/services/mcp/credentials/inst-1/user-1"


def _store(**credential: Any) -> FakeConfigService:  # noqa: ANN401
    return FakeConfigService({
        "/services/mcp/instances/inst-1": {
            "_id": "inst-1", "orgId": "org-1", "createdBy": "admin-1", "name": "Jira", "typeId": None,
            "transport": "streamable_http", "url": "https://mcp.example.com/mcp", "authMode": "api_token",
            "isCustom": True, "createdAt": 1, "updatedAt": 1,
        },
        _CREDENTIALS: {"isAuthenticated": True, "credentials": {"apiToken": "t"}, "connectedAt": 5, **credential},
    })


def _listing(*names: str) -> AsyncMock:
    return AsyncMock(return_value=ToolListing(
        tools=[{"name": name, "description": f"{name} things", "inputSchema": {"type": "object"}} for name in names],
        instructions="Prefer search.",
    ))


@pytest.fixture(autouse=True)
def _not_admin() -> Any:  # noqa: ANN401
    with patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        yield


async def _listed(store: FakeConfigService, discover: AsyncMock) -> dict[str, Any]:
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=discover):
        result = await get_my_mcp_servers(route_request(store, user_id="user-1"), include_tools=True)
    (entry,) = result["instances"]
    return entry


class TestARefusedSignInIsNotListedAsConnected:
    async def test_after_one_refused_refresh_the_listing_asks_for_a_reconnect_not_the_cached_tools(self) -> None:
        store = _store()
        await _listed(store, _listing("search"))
        store.data[_CREDENTIALS] = {**store.data[_CREDENTIALS], "refreshRejections": 1, "lastRejectedAt": 7}

        entry = await _listed(store, AsyncMock(side_effect=AssertionError("must not connect")))

        assert entry["isAuthenticated"] is True
        assert entry["toolsErrorCode"] == "auth_expired"
        assert entry["toolsError"] == mcp_servers._REAUTH_REQUIRED
        assert entry["tools"] == []
        assert entry["deauthReason"] is None

    async def test_a_signed_out_credential_says_why_and_asks_for_a_reconnect(self) -> None:
        store = _store(isAuthenticated=False, deauthReason="refresh_token_invalid")

        entry = await _listed(store, AsyncMock(side_effect=AssertionError("must not connect")))

        assert entry["isAuthenticated"] is False
        assert entry["deauthReason"] == "refresh_token_invalid"
        assert entry["toolsErrorCode"] == "auth_expired"

    async def test_a_credential_never_refused_has_no_reason(self) -> None:
        entry = await _listed(_store(), _listing("search"))

        assert entry["deauthReason"] is None
        assert entry["toolsErrorCode"] is None
        assert [t["name"] for t in entry["tools"]] == ["search"]


class TestARefusedApiTokenIsNotListedAsConnected:
    async def _refresh(self, store: FakeConfigService, discover: AsyncMock) -> None:
        with patch("app.agents.mcp.discovery.discover_tool_listing", new=discover), \
             patch.object(mcp_servers, "_get_org_instance", new=AsyncMock(return_value=store.data["/services/mcp/instances/inst-1"])):
            await get_instance_tools(route_request(store, user_id="user-1"), "inst-1")

    async def test_a_token_the_server_refused_asks_for_a_reconnect_until_it_works_again(self) -> None:
        from app.agents.mcp.errors import MCPHttpStatusError

        store = _store()
        await _listed(store, _listing("search"))

        with pytest.raises(HTTPException) as exc:
            await self._refresh(store, AsyncMock(side_effect=MCPHttpStatusError(401)))
        assert exc.value.status_code == 409

        entry = await _listed(store, AsyncMock(side_effect=AssertionError("must not connect")))
        assert entry["isAuthenticated"] is True
        assert entry["toolsErrorCode"] == "auth_expired"
        assert entry["tools"] == []

        await self._refresh(store, _listing("search"))
        entry = await _listed(store, AsyncMock(side_effect=AssertionError("cached")))
        assert entry["toolsErrorCode"] is None
        assert [t["name"] for t in entry["tools"]] == ["search"]

    async def test_a_new_token_is_not_marked_by_a_refusal_of_the_old_one(self) -> None:
        from app.agents.mcp.discovery import (
            credential_was_refused,
            note_credential_refused,
        )

        store = _store()
        instance = store.data["/services/mcp/instances/inst-1"]
        old = dict(store.data[_CREDENTIALS])
        store.data[_CREDENTIALS] = {**old, "credentials": {"apiToken": "new"}, "connectedAt": 9}

        await note_credential_refused(store, instance, "user-1", old, refused=True)

        assert not await credential_was_refused(store, instance, "user-1", store.data[_CREDENTIALS])
        assert store.data[_CREDENTIALS]["credentials"] == {"apiToken": "new"}

        new = store.data[_CREDENTIALS]
        await note_credential_refused(store, instance, "user-1", new, refused=True)
        await note_credential_refused(store, instance, "user-1", old, refused=True)
        await note_credential_refused(store, instance, "user-1", old, refused=False)

        assert await credential_was_refused(store, instance, "user-1", new)

    async def test_a_mark_the_store_kept_fails_the_refresh_and_a_failed_write_says_so(self) -> None:
        from app.agents.mcp import tool_cache
        from app.config.configuration_service import ConfigKeyNotDeletedError

        class _StuckStore(FakeConfigService):
            async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
                return False

            async def delete_config(self, key: str) -> bool:
                return False

        store = _StuckStore(dict(_store().data))
        instance = store.data["/services/mcp/instances/inst-1"]
        record = store.data[_CREDENTIALS]
        store.data[tool_cache._refused_path(instance, "user-1", record)] = {"refused": True}

        with pytest.raises(ConfigKeyNotDeletedError):
            await tool_cache.set_refused(store, instance=instance, owner_id="user-1", auth=record, refused=False)
        assert not await tool_cache.set_refused(store, instance=instance, owner_id="user-1", auth=record, refused=True)

        class _DownStore(FakeConfigService):
            async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
                self.set_kwargs = kw
                raise ConnectionError("store down")

        down = _DownStore(dict(store.data))
        assert not await tool_cache.set_refused(down, instance=instance, owner_id="user-1", auth=record, refused=True)
        assert down.set_kwargs is not None  # tried: update_config raises a failed write into the handler, never a silent False


class TestTheListingsAnswerFromTheCache:
    async def test_a_live_listing_is_remembered_and_the_next_one_connects_to_nothing(self) -> None:
        store = _store()
        first = await _listed(store, _listing("search"))
        assert first["toolsCachedAt"] is None

        offline = AsyncMock(side_effect=AssertionError("the cached listing must not connect"))
        second = await _listed(store, offline)

        assert [t["name"] for t in second["tools"]] == ["search"]
        assert second["tools"][0]["namespacedName"] == first["tools"][0]["namespacedName"]
        assert isinstance(second["toolsCachedAt"], int) and second["toolsCachedAt"] > 0
        assert second["toolsError"] is None
        offline.assert_not_awaited()

    async def test_a_reconnected_sign_in_lists_live_again(self) -> None:
        store = _store()
        await _listed(store, _listing("search"))
        store.data[_CREDENTIALS] = {**store.data[_CREDENTIALS], "connectedAt": 6}

        entry = await _listed(store, _listing("search", "create_issue"))

        assert [t["name"] for t in entry["tools"]] == ["search", "create_issue"]
        assert entry["toolsCachedAt"] is None

    async def test_the_discover_button_is_always_live_and_replaces_the_cached_tools(self) -> None:
        store = _store()
        await _listed(store, _listing("search"))

        with patch("app.agents.mcp.discovery.discover_tool_listing", new=_listing("search", "create_issue")), \
             patch.object(mcp_servers, "_get_org_instance", new=AsyncMock(return_value=store.data["/services/mcp/instances/inst-1"])):
            result = await get_instance_tools(route_request(store, user_id="user-1"), "inst-1")
        assert [t["name"] for t in result["tools"]] == ["search", "create_issue"]

        entry = await _listed(store, AsyncMock(side_effect=AssertionError("cached")))
        assert [t["name"] for t in entry["tools"]] == ["search", "create_issue"]

    async def test_opening_a_panel_reads_the_cached_tools_and_says_when_they_were_found(self) -> None:
        store = _store()
        await _listed(store, _listing("search"))
        instance = store.data["/services/mcp/instances/inst-1"]

        with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=AssertionError("cached"))),              patch.object(mcp_servers, "_get_org_instance", new=AsyncMock(return_value=instance)):
            result = await get_instance_tools(route_request(store, user_id="user-1"), "inst-1", cached=True)

        assert [t["name"] for t in result["tools"]] == ["search"]
        assert result["tools"][0]["kind"] == "write"
        assert isinstance(result["syncedAt"], int) and result["syncedAt"] > 0

    async def test_with_nothing_cached_a_panel_lists_live(self) -> None:
        store = _store()
        discover = _listing("search")
        with patch("app.agents.mcp.discovery.discover_tool_listing", new=discover),              patch.object(mcp_servers, "_get_org_instance", new=AsyncMock(return_value=store.data["/services/mcp/instances/inst-1"])):
            result = await get_instance_tools(route_request(store, user_id="user-1"), "inst-1", cached=True)

        assert [t["name"] for t in result["tools"]] == ["search"]
        assert discover.await_count == 1
        assert isinstance(result["syncedAt"], int)

    async def test_a_failed_discovery_leaves_the_cached_tools(self) -> None:
        from app.agents.mcp.errors import MCPRequestNotSentError

        store = _store()
        await _listed(store, _listing("search"))
        cached = {k: v for k, v in store.data.items() if "tool-catalogs" in k}

        with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=MCPRequestNotSentError("down"))), \
             patch.object(mcp_servers, "_get_org_instance", new=AsyncMock(return_value=store.data["/services/mcp/instances/inst-1"])):
            with pytest.raises(HTTPException) as exc:
                await get_instance_tools(route_request(store, user_id="user-1"), "inst-1")

        assert exc.value.status_code == 502
        assert {k: v for k, v in store.data.items() if "tool-catalogs" in k} == cached

    async def test_the_kill_switch_lists_live_every_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_TOOL_CACHE_TTL_SECONDS", "0")
        store = _store()
        discover = _listing("search")
        await _listed(store, discover)
        await _listed(store, discover)

        assert discover.await_count == 2
        assert not [k for k in store.data if "tool-catalogs" in k]


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("org-1")
