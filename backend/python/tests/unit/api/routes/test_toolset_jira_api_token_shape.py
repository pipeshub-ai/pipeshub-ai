"""A Jira Cloud API token with spaces or quote marks in it is refused when it is saved.

On 10 Dec a user saved 87 characters of prose (16 words, two of them quoted) as their Jira ``apiToken``. Every save
answered 200; Atlassian answered the first agent call with 401, and the credential was withdrawn. An Atlassian API
token is one run of letters, digits and a few symbols, so the save now refuses such a value with a 400 that says
where to get the token. No network call is made at save time. The masked form, which stands for the stored token,
is still treated as before.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.tools.factories.base import ToolsetMisconfiguredError
from app.agents.tools.factories.jira import (
    API_TOKEN_SHAPE_MESSAGE,
    JiraClientFactory,
    JiraDataCenterClientFactory,
)
from app.api.routes import toolsets
from app.config.redaction import REDACTED_PLACEHOLDER
from tests.support.bound_org import bind_test_org
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Iterator

SITE = "https://acme.atlassian.net"
# The shape of a real Atlassian API token (not a real one).
GOOD_TOKEN = "ATATT3xFfGF0" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9fG1hJ3kL5mN7pQ9rS1tU3vW5xY7zA9bC1d=0F1E2D3C"
# The shape of what was saved on 10 Dec: prose with quoted words (not the actual text).
PROSE = 'please use the "api" token from my email "inbox" it is the one sent on monday for the jira setup'
BAD_TOKENS = {
    "prose": PROSE,
    "space-inside": "ATATT3xFfGF0abc def",
    "tab-inside": "ATATT3xFfGF0abc\tdef",
    "double-quoted": f'"{GOOD_TOKEN}"',
    "single-quoted": f"'{GOOD_TOKEN}'",
    "curly-quoted": f"“{GOOD_TOKEN}”",
    "backticked": f"`{GOOD_TOKEN}`",
}
INSTANCE = {"_id": "i1", "orgId": "o1", "createdBy": "u1", "instanceName": "Jira", "toolsetType": "jira",
            "authType": "API_TOKEN", "auth": {"baseUrl": SITE}}
FIELDS = [
    {"name": "baseUrl", "fieldType": "URL"},
    {"name": "email", "fieldType": "TEXT"},
    {"name": "apiToken", "fieldType": "PASSWORD", "isSecret": True},
]
USER = {"user_id": "u1", "org_id": "o1"}


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    yield from bind_test_org("o1")


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    request.query_params.getlist.return_value = []
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.app.state.toolset_registry.get_toolset_metadata.return_value = {
        "supported_auth_types": ["OAUTH", "API_TOKEN"], "tools": [],
    }
    return request


def _config_service() -> InMemoryConfigService:
    config_service = InMemoryConfigService()
    config_service.set_config = AsyncMock(wraps=config_service.set_config)
    return config_service


class TestFactoryCheck:
    @pytest.mark.parametrize("token", list(BAD_TOKENS.values()), ids=list(BAD_TOKENS))
    def test_a_token_with_spaces_or_quotes_is_refused(self, token: str) -> None:
        with pytest.raises(ToolsetMisconfiguredError) as exc:
            JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": SITE, "apiToken": token})
        assert str(exc.value) == API_TOKEN_SHAPE_MESSAGE
        assert "id.atlassian.com" in str(exc.value)

    def test_the_message_never_repeats_what_was_pasted(self) -> None:
        with pytest.raises(ToolsetMisconfiguredError) as exc:
            JiraClientFactory().check_settings("api_token", {"apiToken": PROSE})
        assert "inbox" not in str(exc.value)

    @pytest.mark.parametrize(
        "token", [GOOD_TOKEN, f"  {GOOD_TOKEN}\n", "token", REDACTED_PLACEHOLDER, "", None, 123],
        ids=["token", "surrounding-whitespace", "short", "masked", "empty", "missing", "not-text"],
    )
    def test_a_token_shaped_value_or_none_is_left_alone(self, token: object) -> None:
        JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": SITE, "apiToken": token})

    def test_oauth_settings_are_not_checked(self) -> None:
        JiraClientFactory().check_settings("OAUTH", {"apiToken": PROSE})

    def test_jira_data_center_is_not_checked(self) -> None:
        JiraDataCenterClientFactory().check_settings("API_TOKEN", {"apiToken": PROSE})


def _assert_refused(exc: pytest.ExceptionInfo[HTTPException], config_service: InMemoryConfigService) -> None:
    assert (exc.value.status_code, exc.value.detail) == (400, API_TOKEN_SHAPE_MESSAGE)
    config_service.set_config.assert_not_awaited()


class TestSaves:
    async def test_user_authenticate_refuses_pasted_prose(self) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_toolset_instance(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": PROSE}}), config_service=config_service,
            )
        _assert_refused(exc, config_service)

    async def test_user_authenticate_saves_a_real_shaped_token(self) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        ):
            result = await toolsets.authenticate_toolset_instance(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": GOOD_TOKEN}}), config_service=config_service,
            )
        assert result["isAuthenticated"] is True
        config_service.set_config.assert_awaited()

    async def test_user_authenticate_still_refuses_the_masked_form_with_its_own_message(self) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_toolset_instance(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": REDACTED_PLACEHOLDER}}),
                config_service=config_service,
            )
        assert (exc.value.status_code, exc.value.detail) == (400, "A masked value cannot be saved. Enter the value again.")
        config_service.set_config.assert_not_awaited()

    async def test_user_credentials_update_refuses_pasted_prose(self) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_get_user_context", return_value=USER),
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.update_toolset_credentials(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": PROSE}}), config_service=config_service,
            )
        _assert_refused(exc, config_service)

    async def test_user_credentials_update_keeps_the_stored_token_behind_the_mask(self) -> None:
        config_service = _config_service()
        path = toolsets._get_user_auth_path("i1", "u1")
        stored = {"email": "me@acme.com", "apiToken": GOOD_TOKEN, "baseUrl": SITE}
        config_service.values[path] = {"isAuthenticated": True, "authType": "API_TOKEN", "auth": dict(stored)}
        with (
            patch.object(toolsets, "_get_user_context", return_value=USER),
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        ):
            await toolsets.update_toolset_credentials(
                "i1", _request({"auth": {**stored, "apiToken": REDACTED_PLACEHOLDER, "email": "you@acme.com"}}),
                config_service=config_service,
            )
        assert config_service.values[path]["auth"] == {**stored, "email": "you@acme.com"}

    async def test_agent_authenticate_refuses_pasted_prose(self) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_require_agent_edit_access", AsyncMock()),
            patch.object(toolsets, "_load_toolset_instances", AsyncMock(return_value=[dict(INSTANCE)])),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_agent_toolset(
                "a1", "i1", _request({"auth": {"email": "me@acme.com", "apiToken": PROSE}}),
                config_service=config_service,
            )
        _assert_refused(exc, config_service)
