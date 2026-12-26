"""`POST /mcp-servers/instances/{id}/oauth/refresh` refuses a sign-in it cannot renew with a
sentence for the caller. The refresh errors name the credential's storage path for the logs; the
answer never does.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.mcp.token_refresh import (
    MCPRefreshLockTimeoutError,
    MCPTokenRefreshError,
)
from app.api.routes import mcp_servers
from tests.support.bound_org import bind_test_org
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Iterator

INSTANCE = {"_id": "inst-1", "orgId": "org-1", "name": "Notion", "authMode": "oauth"}
PATH = "/services/mcp/credentials/inst-1/user-1"


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org("org-1")


def _request(config_service: object) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1"}
    request.headers = {}
    request.app.state.config_service = config_service
    return request


async def _refuse(error: Exception | None = None) -> HTTPException:
    """The route's answer; with no `error`, the real refresh runs against an empty store."""
    with ExitStack() as stack:
        stack.enter_context(patch.object(mcp_servers, "_get_org_instance", AsyncMock(return_value=dict(INSTANCE))))
        stack.enter_context(patch.object(mcp_servers.mcp_token_refresh, "credentials_switch_on", return_value=False))
        if error is not None:
            stack.enter_context(
                patch.object(mcp_servers.mcp_token_refresh, "refresh_credential_record", AsyncMock(side_effect=error))
            )
        exc = stack.enter_context(pytest.raises(HTTPException))
        await mcp_servers.refresh_oauth_token(_request(InMemoryConfigService()), "inst-1")
    return exc.value


async def test_a_server_the_caller_never_signed_in_to_says_so_without_the_storage_path() -> None:
    refused = await _refuse()

    assert refused.status_code == 400
    assert refused.detail == "You aren't signed in to this MCP server. Sign in to it first."


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("no_credential", "You aren't signed in to this MCP server. Sign in to it first."),
        ("no_refresh_token", "This MCP server's sign-in can't be renewed. Sign in to it again."),
        ("invalid_token_record", "This MCP server's sign-in can't be renewed. Sign in to it again."),
        ("no_token_url", "This MCP server's sign-in can't be renewed. Sign in to it again."),
        ("config_missing", "This MCP server has no OAuth app set up. Ask an administrator to set one up."),
        ("credential_removed", "This MCP server's sign-in can't be renewed. Sign in to it again."),
        (None, "This MCP server's sign-in can't be renewed. Sign in to it again."),
    ],
)
async def test_each_refusal_is_a_sentence_for_the_caller(reason: str | None, expected: str) -> None:
    refused = await _refuse(MCPTokenRefreshError(f"Something about {PATH}", refresh_reason=reason))

    assert (refused.status_code, refused.detail) == (400, expected)


async def test_a_busy_refresh_asks_to_try_again() -> None:
    refused = await _refuse(MCPRefreshLockTimeoutError(f"lock of {PATH} busy"))

    assert refused.status_code == 400
    assert refused.detail == "The sign-in to this MCP server is being renewed. Try again in a moment."
    assert "/services/" not in refused.detail
