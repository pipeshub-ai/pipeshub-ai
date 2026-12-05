"""Destination-URL validation for OAuth apps: where the client secret may be sent.

An OAuth app's ``tokenUrl``, ``authorizeUrl`` and ``instanceUrl`` each receive the client
secret from the server during the code exchange and every refresh. Saving one is therefore
held to a public https endpoint, and to a Salesforce-owned host for the Salesforce connector,
so an admin cannot point an app at an off-site host (client-secret exfiltration) or at an
internal address (SSRF).
"""

import pytest

from app.utils.oauth_config import (
    check_oauth_url_settings,
    validate_oauth_destinations,
)

SALESFORCE_OK = [
    {"tokenUrl": "https://login.salesforce.com/services/oauth2/token"},
    {"authorizeUrl": "https://test.salesforce.com/services/oauth2/authorize"},
    {"instanceUrl": "https://acme.my.salesforce.com"},
    {
        "tokenUrl": "https://acme.my.salesforce.com/services/oauth2/token",
        "authorizeUrl": "https://acme.my.salesforce.com/services/oauth2/authorize",
        "instanceUrl": "https://acme.my.salesforce.com",
    },
    {},  # nothing to validate
]

SALESFORCE_BAD = [
    {"tokenUrl": "https://evil.example.com/token"},
    {"authorizeUrl": "http://10.0.0.5/auth"},
    {"authorizeUrl": "https://login.salesforce.com.evil.example/authorize"},
    {"instanceUrl": "https://evil.example.com"},
    {"tokenUrl": "http://login.salesforce.com/services/oauth2/token"},
    {"authorizeUrl": "https://169.254.169.254/authorize"},
]


@pytest.mark.parametrize("settings", SALESFORCE_OK)
def test_salesforce_destinations_accepted(settings: dict) -> None:
    validate_oauth_destinations("Salesforce", settings)


@pytest.mark.parametrize("settings", SALESFORCE_BAD)
def test_salesforce_destinations_refused(settings: dict) -> None:
    with pytest.raises(ValueError):
        validate_oauth_destinations("Salesforce", settings)


@pytest.mark.parametrize(
    "url",
    [
        "http://auth.example.com/oauth/token",  # non-https
        "https://169.254.169.254/token",  # link-local (cloud metadata)
        "https://10.0.0.5/token",  # private
        "https://127.0.0.1/token",  # loopback
        "https://[::1]/token",  # IPv6 loopback
        "https://192.168.1.1/token",  # private
    ],
)
def test_generic_connector_rejects_internal_or_insecure_destination(url: str) -> None:
    with pytest.raises(ValueError):
        validate_oauth_destinations("CustomApp", {"tokenUrl": url})


@pytest.mark.parametrize(
    "url",
    [
        "https://auth.example.com/oauth/token",
        "https://oauth2.googleapis.com/token",
        "https://gitlab.example.com/oauth/token",
    ],
)
def test_generic_connector_allows_public_https_destination(url: str) -> None:
    validate_oauth_destinations("CustomApp", {"tokenUrl": url})
    validate_oauth_destinations("CustomApp", {"instanceUrl": url})


def test_blank_and_absent_destinations_are_allowed() -> None:
    validate_oauth_destinations("Salesforce", {"tokenUrl": "", "authorizeUrl": None})
    validate_oauth_destinations("CustomApp", {})


def test_check_oauth_url_settings_runs_the_destination_guard() -> None:
    # The guard rides on the shared save-time entry point, so every create/update path gets it.
    with pytest.raises(ValueError):
        check_oauth_url_settings("Salesforce", {"tokenUrl": "https://evil.example.com/token"})
    with pytest.raises(ValueError):
        check_oauth_url_settings("CustomApp", {"instanceUrl": "https://10.0.0.5"})
