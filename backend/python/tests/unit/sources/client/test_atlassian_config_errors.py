"""The Jira and Confluence toolset clients raise ``ClientConfigError`` for settings a retry cannot fix.

A caller that waits for a client (a run's capability re-check) fails at once on it; anything else stays a plain
error, which may be transient.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.tools.factories.base import ToolsetMisconfiguredError
from app.agents.tools.factories.jira import JiraDataCenterClientFactory
from app.sources.client.config_error import (
    ADMIN_FIX_AUTH_TYPE,
    ADMIN_FIX_SITE_URL,
    USER_FIX_CREDENTIALS,
    ClientConfigError,
)
from app.sources.client.confluence.confluence import ConfluenceClient
from app.sources.client.jira.jira import JiraClient

if TYPE_CHECKING:
    from unittest.mock import _patch

LOG = logging.getLogger("test")
Client = type[JiraClient] | type[ConfluenceClient]
SECRET = "tok-SECRET-123"
CLIENTS = [JiraClient, ConfluenceClient]


def _config(auth_type: str, **auth: str) -> dict[str, Any]:
    return {"isAuthenticated": True, "authType": auth_type, "instanceId": "inst-1", "orgId": "org-1", "auth": auth}


def _instance(base_url: str | None) -> _patch[AsyncMock]:
    found = {"_id": "inst-1", "auth": {"baseUrl": base_url} if base_url is not None else {}}
    return patch("app.edition_config.get_toolset_by_id", AsyncMock(return_value=found))


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize(
    ("auth_type", "auth"),
    [("API_TOKEN", {"email": "a@example.com", "apiToken": SECRET}), ("BASIC_AUTH", {"username": "u", "password": SECRET})],
)
async def test_a_missing_site_url_is_a_config_error_an_admin_fixes(client: Client, auth_type: str, auth: dict[str, str]) -> None:
    with _instance(""), pytest.raises(ClientConfigError) as refused:
        _ = await client.build_from_toolset(_config(auth_type, **auth), LOG, MagicMock())
    assert refused.value.fix == ADMIN_FIX_SITE_URL
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize(("auth_type", "auth"), [("API_TOKEN", {"email": "a@example.com"}), ("BASIC_AUTH", {"username": "u"})])
async def test_a_missing_sign_in_field_is_a_config_error_the_person_fixes(
    client: Client, auth_type: str, auth: dict[str, str]
) -> None:
    with _instance("https://example.atlassian.net"), pytest.raises(ClientConfigError) as refused:
        _ = await client.build_from_toolset(_config(auth_type, **auth), LOG, MagicMock())
    assert refused.value.fix == USER_FIX_CREDENTIALS


@pytest.mark.parametrize("client", CLIENTS)
async def test_an_unsupported_auth_type_is_a_config_error(client: Client) -> None:
    with pytest.raises(ClientConfigError) as refused:
        _ = await client.build_from_toolset(_config("SAML"), LOG, MagicMock())
    assert refused.value.fix == ADMIN_FIX_AUTH_TYPE


async def test_confluence_bearer_without_a_site_url_is_a_config_error() -> None:
    config = {"authType": "BEARER_TOKEN", "bearerToken": SECRET, "auth": {}}
    with pytest.raises(ClientConfigError) as refused:
        _ = await ConfluenceClient.build_from_toolset(config, LOG, MagicMock())
    assert refused.value.fix == ADMIN_FIX_SITE_URL


@pytest.mark.parametrize("client", CLIENTS)
async def test_an_instance_the_lookup_did_not_find_is_not_a_config_error(client: Client) -> None:
    """``get_toolset_by_id`` answers ``None`` when the config store could not be read too: an outage is not an
    absence, so this stays an error a re-check may recover from."""
    with patch("app.edition_config.get_toolset_by_id", AsyncMock(return_value=None)), pytest.raises(ValueError) as failed:
        _ = await client.build_from_toolset(_config("API_TOKEN", apiToken=SECRET), LOG, MagicMock())
    assert not isinstance(failed.value, ClientConfigError)


async def test_jira_data_center_refuses_a_cloud_only_auth_type_as_a_config_error() -> None:
    with pytest.raises(ToolsetMisconfiguredError) as refused:
        _ = await JiraDataCenterClientFactory().create_client(MagicMock(), LOG, _config("OAUTH"))
    assert isinstance(refused.value, ClientConfigError)
    assert refused.value.fix == ADMIN_FIX_AUTH_TYPE
