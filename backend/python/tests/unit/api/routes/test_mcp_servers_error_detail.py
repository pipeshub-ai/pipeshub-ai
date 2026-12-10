"""Who gets to see a STDIO server's stderr in `app.api.routes.mcp_servers` responses."""
from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp import url_guard
from app.agents.mcp.errors import (
    MCPConnectionError,
    MCPHttpStatusError,
    MCPInsufficientScopeError,
    MCPUrlBlockedError,
)
from app.api.routes import mcp_servers
from app.api.routes.mcp_servers import get_instance_tools, get_my_mcp_servers
from app.utils.user_messages import action_failed
from harness_core.mcp_hub.errors import MCPHubRefused
from harness_core.sandbox.mcp_runner.errors import MCPRunnerRefused
from tests.support.bound_org import bind_test_org
from tests.unit.agents.mcp.refresh_failures import (
    BODY_SECRET,
    TOKEN_HOST,
    lock_contention_error,
    token_endpoint_error,
)
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService, route_request

_PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy")


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy in the developer's environment changes how a failed lookup is reported."""
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


if TYPE_CHECKING:
    from collections.abc import Iterator

_STDERR = "server: EXA_API_KEY=sk-live-123 rejected"
_UNREACHABLE_FOR_MEMBERS = "The MCP server couldn't be reached. An administrator can see the details."


def _store() -> FakeConfigService:
    return FakeConfigService({
        "/services/mcp/instances/inst-1": {
            "_id": "inst-1", "orgId": "org-1", "createdBy": "admin-1", "name": "Exa", "typeId": None,
            "transport": "stdio", "command": "npx", "authMode": "none", "isCustom": True,
            "createdAt": 1, "updatedAt": 1,
        },
    })


def _discovery_fails() -> Any:  # noqa: ANN401
    return patch(
        "app.agents.mcp.discovery.discover_tool_listing",
        new=AsyncMock(side_effect=MCPConnectionError("Connection closed", stderr_tail=_STDERR)),
    )


@pytest.mark.parametrize(("is_admin", "shows_stderr"), [(False, False), (True, True)])
async def test_tools_error_shows_stderr_to_admins_only(is_admin: bool, shows_stderr: bool) -> None:
    with _discovery_fails(), patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=is_admin)):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=True)

    tools_error = result["instances"][0]["toolsError"]
    if shows_stderr:
        assert tools_error.startswith("Connection closed")
        assert _STDERR in tools_error
    else:
        assert tools_error == _UNREACHABLE_FOR_MEMBERS


async def test_instance_tools_502_shows_nobody_the_stderr() -> None:
    """The gateway answers every 5xx with its own sentence anyway; admins read the stderr in
    the listing above."""
    with _discovery_fails():
        with pytest.raises(HTTPException) as exc:
            await get_instance_tools(route_request(_store()), "inst-1")

    assert exc.value.status_code == 502
    assert _STDERR not in str(exc.value.detail)


async def test_listing_without_tools_checks_the_admin_once() -> None:
    # Whether connection details are listed depends on it, with or without tools.
    admin_check = AsyncMock(return_value=True)
    with patch.object(mcp_servers, "_check_user_is_admin", new=admin_check):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=False)

    admin_check.assert_awaited_once()
    assert result["instances"][0]["command"] == "npx"


def _unauthorized() -> MCPConnectionError:
    import httpx

    request = httpx.Request("POST", "https://mcp.example.com/mcp")
    try:
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(401, request=request))
    except httpx.HTTPStatusError as e:
        error = MCPConnectionError("HTTP 401")
        error.__cause__ = e
        return error


@pytest.mark.parametrize(("failure", "code"), [
    (MCPConnectionError("Connection refused"), "unreachable"),
    (_unauthorized(), "unauthorized"),
    (MCPUrlBlockedError("That address is on a private network."), "blocked"),
    (RuntimeError("bug"), "error"),
])
async def test_tools_error_carries_a_code_the_ui_can_act_on(failure: Exception, code: str) -> None:
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=True)

    assert result["instances"][0]["toolsErrorCode"] == code


async def test_an_expired_sign_in_is_coded_for_reconnect() -> None:
    from app.agents.mcp.token_refresh import MCPTokenRefreshError

    with patch.object(mcp_servers, "discover_tools_for_owner", new=AsyncMock(side_effect=MCPTokenRefreshError("gone"))), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=True)

    assert result["instances"][0]["toolsErrorCode"] == "auth_expired"


def _token_store() -> FakeConfigService:
    return FakeConfigService({
        "/services/mcp/instances/inst-1": {
            "_id": "inst-1", "orgId": "org-1", "createdBy": "admin-1", "name": "Jira", "typeId": None,
            "transport": "streamable_http", "url": "https://mcp.example.com/mcp", "authMode": "api_token",
            "isCustom": True, "createdAt": 1, "updatedAt": 1,
        },
        "/services/mcp/credentials/inst-1/admin-1": {"isAuthenticated": True, "credentials": {"apiToken": "t"}},
    })


def _raw_insufficient_scope() -> MCPHttpStatusError:
    # Discovery only turns this into MCPInsufficientScopeError for an OAuth sign-in it can widen.
    return MCPHttpStatusError(403, challenge={"error": "insufficient_scope", "scope": "repo:read"})


_ASKS_FOR_SIGN_IN = [
    _unauthorized(),
    MCPInsufficientScopeError("needs repo:read", scopes=["repo:read"]),
    _raw_insufficient_scope(),
]


@pytest.mark.parametrize("failure", _ASKS_FOR_SIGN_IN)
@pytest.mark.parametrize("is_admin", [False, True])
async def test_a_no_auth_server_asking_for_a_sign_in_says_so_in_the_listing(failure: Exception, is_admin: bool) -> None:
    # Reported: members were offered Reconnect, which asked for an API token the server can't take.
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=is_admin)):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=True)

    entry = result["instances"][0]
    assert entry["toolsError"] == "This server asks for a sign-in, but it's set to No authentication."
    assert entry["toolsErrorCode"] in {"unauthorized", "needs_permission"}


async def test_a_rejected_token_on_an_org_server_is_coded_without_its_address() -> None:
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=_unauthorized())), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_token_store()), include_tools=True)

    assert result["instances"][0]["toolsError"] == _UNREACHABLE_FOR_MEMBERS
    assert result["instances"][0]["toolsErrorCode"] == "unauthorized"


@pytest.mark.parametrize("is_admin", [False, True])
async def test_the_listing_masks_the_token_a_server_echoes(is_admin: bool) -> None:
    raw_key = "q7Rz2mXv9LpT4wKsN3bY"
    store = _token_store()
    store.data["/services/mcp/credentials/inst-1/admin-1"]["credentials"]["apiToken"] = raw_key
    failure = MCPConnectionError(f"key {raw_key} has no access", stderr_tail=f"auth {raw_key} refused")
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=is_admin)):
        result = await get_my_mcp_servers(route_request(store), include_tools=True)

    tools_error = result["instances"][0]["toolsError"]
    assert raw_key not in tools_error
    # A member of an org server gets only the fixed text, which has nothing to mask.
    assert tools_error.startswith("key [REDACTED] has no access" if is_admin else _UNREACHABLE_FOR_MEMBERS)


@pytest.mark.parametrize("failure", _ASKS_FOR_SIGN_IN)
async def test_instance_tools_says_a_no_auth_server_asks_for_a_sign_in(failure: Exception) -> None:
    """409, whose reason the gateway passes on; a 502 would reach the panel as "Server error"."""
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)):
        with pytest.raises(HTTPException) as exc:
            await get_instance_tools(route_request(_store()), "inst-1")

    assert exc.value.status_code == 409
    assert exc.value.detail == "This server asks for a sign-in, but it's set to No authentication."


async def test_instance_tools_asks_for_a_reconnect_when_the_token_is_rejected() -> None:
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=_unauthorized())):
        with pytest.raises(HTTPException) as exc:
            await get_instance_tools(route_request(_token_store()), "inst-1")

    assert exc.value.status_code == 409
    assert exc.value.detail == "Authentication with this MCP server has expired. Reconnect it to continue."


async def test_a_token_server_refusing_a_scope_is_not_sent_to_sign_in_again() -> None:
    # A new token sign-in can't widen what the token is allowed: that refusal stays a server error.
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=_raw_insufficient_scope())):
        with pytest.raises(HTTPException) as exc:
            await get_instance_tools(route_request(_token_store()), "inst-1")

    assert exc.value.status_code == 502


async def test_a_healthy_listing_has_no_code() -> None:
    with patch.object(mcp_servers, "discover_tools_for_owner", new=AsyncMock(return_value=([], {}))), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_store()), include_tools=True)

    assert result["instances"][0]["toolsErrorCode"] is None


# An org server's address can carry a key in its path; members are never shown it.
_KEYED_HOST = "mcp.keyed.example"
_PATH_KEY = "key-in-path-SECRET123"
_KEYED_URL = f"https://{_KEYED_HOST}/{_PATH_KEY}/mcp"


def _keyed_store(*, scope: str = "org") -> FakeConfigService:
    path = (
        "/services/mcp/user-instances/org-1/admin-1/inst-1" if scope == "personal"
        else "/services/mcp/instances/inst-1"
    )
    return FakeConfigService({
        path: {
            "_id": "inst-1", "orgId": "org-1", "createdBy": "admin-1", "name": "Keyed", "typeId": None,
            "transport": "streamable_http", "url": _KEYED_URL, "authMode": "none", "scope": scope,
            "isCustom": True, "createdAt": 1, "updatedAt": 1,
        },
    })


_ADDRESS_NAMING_FAILURES = [
    MCPHttpStatusError(403, f"The MCP server answered HTTP 403 at {_KEYED_URL}"),
    MCPHttpStatusError(404, f"The MCP server answered 404 Not Found at {_KEYED_URL}. Check the URL."),
    MCPConnectionError(f"HTTP 502 Bad Gateway from {_KEYED_URL}"),
]


async def _listing(store: FakeConfigService, failure: Exception, *, is_admin: bool) -> dict[str, Any]:
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=is_admin)):
        result = await get_my_mcp_servers(route_request(store), include_tools=True)
    return result["instances"][0]


@pytest.mark.parametrize("failure", _ADDRESS_NAMING_FAILURES)
async def test_a_member_never_sees_an_org_servers_address(failure: Exception) -> None:
    entry = await _listing(_keyed_store(), failure, is_admin=False)

    assert _KEYED_HOST not in entry["toolsError"]
    assert _PATH_KEY not in entry["toolsError"]
    assert "url" not in entry
    assert entry["toolsErrorCode"] == "unreachable"


@pytest.mark.parametrize("status", [403, 404])
async def test_a_member_still_learns_the_http_status(status: int) -> None:
    entry = await _listing(_keyed_store(), MCPHttpStatusError(status, f"HTTP {status} at {_KEYED_URL}"), is_admin=False)

    assert entry["toolsError"] == f"The MCP server answered HTTP {status}. An administrator can see the details."


@pytest.mark.parametrize("failure", _ADDRESS_NAMING_FAILURES)
async def test_an_admin_still_sees_the_full_text(failure: Exception) -> None:
    entry = await _listing(_keyed_store(), failure, is_admin=True)

    assert entry["toolsError"] == str(failure)


@pytest.mark.parametrize("failure", _ADDRESS_NAMING_FAILURES)
async def test_the_owner_of_a_personal_server_still_sees_the_full_text(failure: Exception) -> None:
    entry = await _listing(_keyed_store(scope="personal"), failure, is_admin=False)

    assert entry["toolsError"] == str(failure)


async def test_a_member_keeps_the_blocked_url_text() -> None:
    failure = MCPUrlBlockedError("The MCP server URL is not allowed: it must be a public http(s) URL.")
    entry = await _listing(_keyed_store(), failure, is_admin=False)

    assert entry["toolsError"] == str(failure)
    assert entry["toolsErrorCode"] == "blocked"


async def test_a_member_is_not_told_the_host_a_proxy_refused() -> None:
    from app.agents.mcp.url_guard import ProxyNameRefusedError

    failure = ProxyNameRefusedError(f"The server name {_KEYED_HOST!r} can't be looked up on this server.")
    entry = await _listing(_keyed_store(), failure, is_admin=False)

    assert _KEYED_HOST not in entry["toolsError"]
    assert entry["toolsError"] == _UNREACHABLE_FOR_MEMBERS


async def test_a_member_keeps_the_insufficient_scope_text() -> None:
    # An api_token server: on a No-authentication one, the listing asks for a sign-in instead.
    failure = MCPInsufficientScopeError("needs repo:read. Reconnect it to grant it.", scopes=["repo:read"])
    entry = await _listing(_token_store(), failure, is_admin=False)

    assert entry["toolsError"] == str(failure)


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("org-1")


# A refresh the sign-in provider or another process stopped: no Reconnect, which wouldn't help.
_RENEWAL_UNAVAILABLE = (
    "The sign-in couldn't be renewed because this server's sign-in provider is down or busy. Try again in a few minutes."
)


def _oauth_store() -> FakeConfigService:
    return FakeConfigService({
        "/services/mcp/instances/inst-1": {
            "_id": "inst-1", "orgId": "org-1", "createdBy": "admin-1", "name": "Jira", "typeId": None,
            "transport": "streamable_http", "url": "https://mcp.example.com/mcp", "authMode": "oauth",
            "isCustom": True, "createdAt": 1, "updatedAt": 1,
        },
        "/services/mcp/credentials/inst-1/admin-1": {
            "isAuthenticated": True,
            "oauthTokens": {"accessToken": "a", "refreshToken": "r", "tokenUrl": f"https://{TOKEN_HOST}/token"},
        },
    })


async def _outage() -> Exception:
    return await token_endpoint_error(503, {"error": "temporarily_unavailable", "trace": BODY_SECRET})


async def _rate_limited() -> Exception:
    return await token_endpoint_error(429, {"error": "slow_down", "trace": BODY_SECRET})


_REFRESH_COULDNT_RUN = [
    pytest.param(_outage, id="provider-503"),
    pytest.param(_rate_limited, id="provider-429"),
    pytest.param(lock_contention_error, id="lock-held"),
]


def _refresh_fails(failure: Exception) -> Any:  # noqa: ANN401
    return patch.object(mcp_servers, "discover_tools_for_owner", new=AsyncMock(side_effect=failure))


@pytest.mark.parametrize("make_failure", _REFRESH_COULDNT_RUN)
async def test_the_listing_says_the_sign_in_couldnt_be_renewed(make_failure: Any) -> None:  # noqa: ANN401
    with _refresh_fails(await make_failure()), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_oauth_store()), include_tools=True)

    entry = result["instances"][0]
    assert entry["toolsErrorCode"] == "unreachable"
    assert entry["toolsError"] == _RENEWAL_UNAVAILABLE


async def test_the_listing_masks_a_token_refreshed_for_its_retry() -> None:
    from app.agents.mcp.models import OAuthTokens

    new_token = "q7Rz2mXv9LpT4wKsN3bY"
    store = _oauth_store()

    async def refresh(*_args: Any, **_kwargs: Any) -> OAuthTokens:  # noqa: ANN401
        path = "/services/mcp/credentials/inst-1/admin-1"
        # A new record, as the store writes it: the one the listing read keeps the old token.
        store.data[path] = {**store.data[path], "oauthTokens": {**store.data[path]["oauthTokens"], "accessToken": new_token}}
        return OAuthTokens(access_token=new_token)

    retry_fails = MCPConnectionError(f"Couldn't reach the MCP server: proxy refused Bearer-token {new_token}")
    listing = AsyncMock(side_effect=[MCPHttpStatusError(401), retry_fails])
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=listing), \
         patch("app.agents.mcp.discovery.refresh_credential_record", new=AsyncMock(side_effect=refresh)), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=True)):
        result = await get_my_mcp_servers(route_request(store), include_tools=True)

    assert listing.await_count == 2
    tools_error = result["instances"][0]["toolsError"]
    assert new_token[:6] not in tools_error
    assert tools_error == "Couldn't reach the MCP server: proxy refused Bearer-token [REDACTED]"


async def test_the_listing_still_asks_for_a_reconnect_when_the_refresh_is_refused() -> None:
    with _refresh_fails(await token_endpoint_error(400, {"error": "invalid_grant"})), \
         patch.object(mcp_servers, "_check_user_is_admin", new=AsyncMock(return_value=False)):
        result = await get_my_mcp_servers(route_request(_oauth_store()), include_tools=True)

    entry = result["instances"][0]
    assert entry["toolsErrorCode"] == "auth_expired"
    assert entry["toolsError"] == "Authentication with this MCP server has expired. Reconnect it to continue."


@pytest.mark.parametrize("make_failure", _REFRESH_COULDNT_RUN)
async def test_instance_tools_answers_a_refresh_that_couldnt_run_as_a_server_error(make_failure: Any) -> None:  # noqa: ANN401
    """502, as for a server error: a 409 is read as "reauthenticate" by the panel."""
    with _refresh_fails(await make_failure()), pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_oauth_store()), "inst-1")

    assert exc.value.status_code == 502
    assert exc.value.detail == {"reasonCode": "unreachable", "message": action_failed("load this MCP server's tools")}


async def test_instance_tools_still_asks_for_a_reconnect_when_the_refresh_is_refused() -> None:
    with _refresh_fails(await token_endpoint_error(400, {"error": "invalid_grant"})), \
         pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_oauth_store()), "inst-1")

    assert exc.value.status_code == 409
    assert exc.value.detail == "Authentication with this MCP server has expired. Reconnect it to continue."


# A 502 of the tools listing names its reason (`reasonCode`): the browser tells the server's failure from ours.
@pytest.mark.parametrize(("failure", "reason", "message"), [
    pytest.param(MCPConnectionError("Connection closed", stderr_tail=_STDERR), "unreachable",
                 action_failed("load this MCP server's tools"), id="server-down"),
    pytest.param(MCPRunnerRefused("no", reason="runner_unpinned"), "refused", "MCP runner refused: runner_unpinned",
                 id="runner-refused"),
    pytest.param(MCPHubRefused("no"), "refused", "MCP hub refused: mcp_hub_refused", id="hub-refused"),
])
async def test_instance_tools_502_names_its_reason(failure: Exception, reason: str, message: str) -> None:
    with _refresh_fails(failure), pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_store()), "inst-1")

    assert exc.value.status_code == 502
    assert exc.value.detail == {"reasonCode": reason, "message": message}


# --- a URL the guard refuses ---------------------------------------------------------------------------------------

_BLOCKED_ADDRESS = (
    "This MCP server's address points to a private or internal network and is blocked. "
    "Ask an admin to change the server URL."
)
_REFUSED_IP = "10.0.0.5"


def _resolves_to(address: str) -> Any:  # noqa: ANN401
    def _getaddrinfo(*_args: object, **_kwargs: object) -> list:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]
    return _getaddrinfo


def _dns_down(*_args: object, **_kwargs: object) -> list:
    raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")


async def _guard_refusal(getaddrinfo: Any) -> MCPUrlBlockedError:  # noqa: ANN401
    with patch("socket.getaddrinfo", getaddrinfo), pytest.raises(MCPUrlBlockedError) as exc:
        await url_guard.assert_mcp_url_allowed("https://mcp.example.com/mcp", allow_private=False)
    return exc.value


async def _token_request_refused(getaddrinfo: Any) -> Exception:  # noqa: ANN401
    with patch("socket.getaddrinfo", getaddrinfo), pytest.raises(oauth_client_module.MCPOAuthError) as exc:
        await oauth_client_module.refresh_access_token(
            "https://auth.example.com/token", "client", None, "r", allow_private=False,
        )
    return exc.value


async def test_instance_tools_answers_a_blocked_address_with_a_403_the_gateway_passes_on() -> None:
    failure = await _guard_refusal(_resolves_to(_REFUSED_IP))
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_token_store()), "inst-1")

    assert exc.value.status_code == 403
    assert exc.value.detail == _BLOCKED_ADDRESS
    assert _REFUSED_IP not in exc.value.detail


async def test_instance_tools_answers_a_blocked_token_endpoint_with_a_403() -> None:
    with _refresh_fails(await _token_request_refused(_resolves_to(_REFUSED_IP))), pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_oauth_store()), "inst-1")

    assert exc.value.status_code == 403
    assert _REFUSED_IP not in exc.value.detail


async def test_instance_tools_answers_a_refused_launch_with_a_403_that_names_no_address() -> None:
    from app.agents.mcp.errors import MCPLaunchRefusedError

    with patch("app.agents.mcp.discovery.discover_tool_listing",
               new=AsyncMock(side_effect=MCPLaunchRefusedError("Shells cannot be used"))), \
         pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_store()), "inst-1")

    assert exc.value.status_code == 403
    assert exc.value.detail != _BLOCKED_ADDRESS


async def test_instance_tools_answers_a_host_that_doesnt_resolve_with_a_502() -> None:
    # Reported: a gaierror was coded `blocked`. A DNS failure is the server not reached, not a refusal.
    failure = await _guard_refusal(_dns_down)
    with patch("app.agents.mcp.discovery.discover_tool_listing", new=AsyncMock(side_effect=failure)), \
         pytest.raises(HTTPException) as exc:
        await get_instance_tools(route_request(_token_store()), "inst-1")

    assert exc.value.status_code == 502
    assert exc.value.detail == {"reasonCode": "unreachable", "message": action_failed("load this MCP server's tools")}


async def test_the_listing_does_not_call_a_host_that_doesnt_resolve_blocked() -> None:
    entry = await _listing(_keyed_store(), await _guard_refusal(_dns_down), is_admin=False)

    assert entry["toolsErrorCode"] == "unreachable"
    assert "not allowed" not in entry["toolsError"]


async def test_refresh_answers_a_blocked_token_endpoint_with_a_403() -> None:
    from app.api.routes.mcp_servers import refresh_oauth_token

    failure = await _token_request_refused(_resolves_to(_REFUSED_IP))
    with patch.object(mcp_servers.mcp_token_refresh, "refresh_credential_record", new=AsyncMock(side_effect=failure)), \
         pytest.raises(HTTPException) as exc:
        await refresh_oauth_token(route_request(_oauth_store()), "inst-1")

    assert exc.value.status_code == 403
    assert _REFUSED_IP not in exc.value.detail


async def test_refresh_still_answers_a_token_endpoint_that_doesnt_resolve_with_a_502() -> None:
    from app.api.routes.mcp_servers import refresh_oauth_token

    failure = await _token_request_refused(_dns_down)
    with patch.object(mcp_servers.mcp_token_refresh, "refresh_credential_record", new=AsyncMock(side_effect=failure)), \
         pytest.raises(HTTPException) as exc:
        await refresh_oauth_token(route_request(_oauth_store()), "inst-1")

    assert exc.value.status_code == 502


async def test_sign_in_answers_a_registration_endpoint_on_a_blocked_address_with_a_403() -> None:
    from app.agents.mcp.models import DiscoveredOAuthMetadata

    discovered = DiscoveredOAuthMetadata(
        authorization_endpoint="https://auth.example.com/authorize", token_endpoint="https://auth.example.com/token",
        registration_endpoint="https://auth.example.com/register", code_challenge_methods_supported=["S256"],
    )
    with patch("socket.getaddrinfo", _resolves_to(_REFUSED_IP)), \
         patch.object(mcp_servers, "_client_metadata_document", new=AsyncMock(return_value=None)), \
         pytest.raises(HTTPException) as exc:
        await mcp_servers._resolve_oauth_client(
            FakeConfigService(), "inst-1", "admin-1", "https://app.example.com/cb", discovered,
            discovered.authorization_endpoint, discovered.token_endpoint,
            policy=url_guard.MCPUrlPolicy(allow_private=False), request=route_request(FakeConfigService()),
        )

    assert exc.value.status_code == 403
    assert _REFUSED_IP not in exc.value.detail
