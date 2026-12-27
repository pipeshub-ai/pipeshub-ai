"""Salesforce sends tokens without expires_in; they get a default lifetime so they are refreshed ahead of time."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.token_service.oauth_service import (
    OAuthConfig,
    OAuthProvider,
    OAuthToken,
    with_default_expiry,
)
from app.utils.oauth_config import SALESFORCE_DEFAULT_TOKEN_LIFETIME_S, get_oauth_config


def _auth(token_url: str) -> dict:
    return {
        "clientId": "id",
        "clientSecret": "secret",
        "authorizeUrl": "https://example.com/authorize",
        "tokenUrl": token_url,
    }


@pytest.mark.parametrize(
    "token_url",
    [
        "https://login.salesforce.com/services/oauth2/token",
        "https://test.salesforce.com/services/oauth2/token",
        "https://acme.my.salesforce.com/services/oauth2/token",
        "https://login.salesforce.mil/services/oauth2/token",
    ],
)
def test_salesforce_token_endpoints_get_the_default_lifetime(token_url) -> None:
    assert get_oauth_config(_auth(token_url)).default_expires_in == SALESFORCE_DEFAULT_TOKEN_LIFETIME_S


@pytest.mark.parametrize(
    "token_url",
    [
        "https://auth.atlassian.com/oauth/token",
        "https://oauth2.googleapis.com/token",
        "https://salesforce.com.example.org/token",
    ],
)
def test_other_token_endpoints_get_none(token_url) -> None:
    assert get_oauth_config(_auth(token_url)).default_expires_in is None


def _config(default_expires_in=None) -> OAuthConfig:
    config = OAuthConfig(
        client_id="id",
        client_secret="secret",
        redirect_uri="https://example.com/cb",
        authorize_url="https://example.com/authorize",
        token_url="https://login.salesforce.com/services/oauth2/token",
    )
    config.default_expires_in = default_expires_in
    return config


def test_a_token_without_expiry_gets_the_default() -> None:
    assert with_default_expiry(OAuthToken(access_token="a"), _config(3600)).expires_in == 3600


def test_an_expiry_the_provider_sent_is_kept() -> None:
    assert with_default_expiry(OAuthToken(access_token="a", expires_in=120), _config(3600)).expires_in == 120


def test_no_default_leaves_the_token_without_expiry() -> None:
    assert with_default_expiry(OAuthToken(access_token="a"), _config()).expires_in is None


def test_a_config_without_a_numeric_default_changes_nothing() -> None:
    assert with_default_expiry(OAuthToken(access_token="a"), MagicMock()).expires_in is None


def _provider(config: OAuthConfig, response: dict) -> OAuthProvider:
    provider = OAuthProvider(config=config, configuration_service=AsyncMock(), credentials_path="/creds")
    provider._make_token_request = AsyncMock(return_value=response)
    return provider


@pytest.mark.asyncio
async def test_code_exchange_stores_the_default_lifetime() -> None:
    provider = _provider(_config(3600), {"access_token": "a", "refresh_token": "r", "token_type": "Bearer"})
    token = await provider.exchange_code_for_token("code")
    assert token.expires_in == 3600


@pytest.mark.asyncio
async def test_refresh_stores_the_default_lifetime() -> None:
    provider = _provider(_config(3600), {"access_token": "b", "token_type": "Bearer"})
    token = await provider.refresh_access_token("r")
    assert token.expires_in == 3600
    assert token.refresh_token == "r"
