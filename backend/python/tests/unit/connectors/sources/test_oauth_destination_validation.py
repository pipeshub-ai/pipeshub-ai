"""Destination-URL validation for OAuth apps: where the client secret may be sent.

An OAuth app's ``tokenUrl``, ``authorizeUrl`` and ``instanceUrl`` each receive the client
secret from the server during the code exchange and every refresh. Saving one is therefore
held to an https endpoint on a host the deployment lets this server reach (never this server,
link-local or cloud metadata; private only while private addresses are allowed), and to a
Salesforce-owned host for the Salesforce connector, so an admin cannot point an app at an
off-site host (client-secret exfiltration) or at an internal address (SSRF).
"""

from collections.abc import Callable, Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes import toolsets
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.web import address_guard
from app.utils.oauth_config import (
    check_oauth_url_settings,
    pin_oauth_urls,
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


@pytest.fixture
def allowed_hosts(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Set WEB_CONNECTOR_ALLOWED_HOSTS for one test; the list is cached once read."""

    def _set(value: str) -> None:
        monkeypatch.setenv(address_guard.ALLOWED_HOSTS_ENV, value)
        address_guard._allowed_hosts.cache_clear()

    yield _set
    monkeypatch.delenv(address_guard.ALLOWED_HOSTS_ENV, raising=False)
    address_guard._allowed_hosts.cache_clear()


@pytest.mark.parametrize(
    "url",
    [
        "http://auth.example.com/oauth/token",  # non-https
        "https://user:pw@auth.example.com/oauth/token",  # embedded credentials
        "https://auth.example.com:0/oauth/token",  # port 0
        "https://169.254.169.254/token",  # link-local (cloud metadata)
        "https://169.254.169.254./token",  # ... with a trailing dot
        "https://[::ffff:169.254.169.254]/token",  # ... IPv4-mapped IPv6
        "https://metadata.google.internal/token",  # cloud metadata by name
        "https://127.0.0.1/token",  # loopback
        "https://127.1/token",  # loopback, short spelling
        "https://2130706433/token",  # loopback, decimal spelling
        "https://0x7f000001/token",  # loopback, hex spelling
        "https://0177.0.0.1/token",  # loopback, octal spelling
        "https://[::1]/token",  # IPv6 loopback
        "https://localhost/token",  # this server by name
        "https://api.localhost/token",
        "https://0.0.0.0/token",  # unspecified
        "https://[fe80::1]/token",  # IPv6 link-local
        # Unicode spellings the HTTP client folds to the address above before it connects
        "https://169。254。169。254/oauth/token",
        "https://metadata。google。internal/token",
        "https://ⓛocalhost/token",
        "https://⓪x7f000001/token",
    ],
)
def test_generic_connector_rejects_internal_or_insecure_destination(
    url: str, allowed_hosts: Callable[[str], None]
) -> None:
    # The default policy: no host opened, whatever the runner's environment says.
    allowed_hosts("")
    with pytest.raises(ValueError):
        validate_oauth_destinations("CustomApp", {"tokenUrl": url})


@pytest.mark.parametrize(
    "url",
    [
        "https://auth.example.com/oauth/token",
        "https://oauth2.googleapis.com/token",
        "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "https://auth.atlassian.com/oauth/token",
        "https://gitlab.example.com/oauth/token",
        "https://jira.corp.example:8443/rest/oauth2/latest/token",  # self-hosted, own port
    ],
)
def test_generic_connector_allows_public_https_destination(url: str) -> None:
    validate_oauth_destinations("CustomApp", {"tokenUrl": url})
    validate_oauth_destinations("CustomApp", {"instanceUrl": url})


PRIVATE_DESTINATIONS = [
    "https://10.0.0.5/token",
    "https://10.0.0.5./token",
    "https://192.168.1.1/token",
    "https://172.16.0.9:8443/token",
    "https://[fd00::1]/token",
    "https://[::ffff:10.0.0.5]/token",
    "https://167772165/token",  # 10.0.0.5, decimal spelling
]


@pytest.mark.parametrize("url", PRIVATE_DESTINATIONS)
def test_a_self_hosted_server_on_the_private_network_is_allowed_by_default(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Jira, Confluence or GitLab Data Center on the deployment's own network: the token
    # request is allowed there too unless the deployment blocks private addresses.
    monkeypatch.delenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", raising=False)
    validate_oauth_destinations("CustomApp", {"tokenUrl": url})


@pytest.mark.parametrize("url", PRIVATE_DESTINATIONS)
def test_private_destinations_are_refused_while_private_addresses_are_blocked(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "true")
    with pytest.raises(ValueError, match="PIPESHUB_BLOCK_PRIVATE_ADDRESSES"):
        validate_oauth_destinations("CustomApp", {"tokenUrl": url})


def test_an_allowed_host_is_held_to_link_local_and_metadata_only(allowed_hosts: Callable[[str], None]) -> None:
    # WEB_CONNECTOR_ALLOWED_HOSTS opens a host to the token request, so saving it is allowed too.
    allowed_hosts("127.0.0.1,169.254.169.254")
    validate_oauth_destinations("CustomApp", {"tokenUrl": "https://127.0.0.1/token"})
    with pytest.raises(ValueError):
        validate_oauth_destinations("CustomApp", {"tokenUrl": "https://169.254.169.254/token"})


def test_blank_and_absent_destinations_are_allowed() -> None:
    validate_oauth_destinations("Salesforce", {"tokenUrl": "", "authorizeUrl": None})
    validate_oauth_destinations("CustomApp", {})


def test_check_oauth_url_settings_runs_the_destination_guard(
    allowed_hosts: Callable[[str], None],
) -> None:
    allowed_hosts("")  # the default policy, whatever the environment says
    # The guard rides on the shared save-time entry point, so every create/update path gets it.
    with pytest.raises(ValueError):
        check_oauth_url_settings("Salesforce", {"tokenUrl": "https://evil.example.com/token"})
    with pytest.raises(ValueError):
        check_oauth_url_settings("CustomApp", {"instanceUrl": "https://127.0.0.1"})



@pytest.mark.parametrize("settings", SALESFORCE_BAD)
def test_a_stored_salesforce_destination_off_salesforce_is_refused_before_each_request(settings: dict) -> None:
    # pin_oauth_urls runs before every code exchange, refresh and revoke: a value saved before
    # the save-time check existed must not keep receiving the client secret.
    with pytest.raises(ValueError):
        pin_oauth_urls("Salesforce", dict(settings))


@pytest.mark.parametrize("settings", SALESFORCE_OK)
def test_a_stored_salesforce_destination_on_salesforce_still_signs_in(settings: dict) -> None:
    flow = dict(settings)
    pin_oauth_urls("Salesforce", flow)
    assert flow == settings


def test_other_connectors_keep_their_stored_destinations_at_request_time() -> None:
    # The address rule is the token request's session's job; pin adds nothing for them.
    flow = {"tokenUrl": "https://auth.example.com/oauth/token", "instanceUrl": "https://10.0.0.5"}
    pin_oauth_urls("CustomApp", flow)
    assert flow["tokenUrl"] == "https://auth.example.com/oauth/token"

@pytest.mark.asyncio
async def test_a_toolset_oauth_app_gets_the_destination_guard() -> None:
    # A toolset's OAuth app is saved on its own path; its token URL sends the secret too.
    config_service = AsyncMock()
    with pytest.raises(toolsets.InvalidAuthConfigError) as refused:
        await toolsets._create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={
                "type": "OAUTH", "clientId": "c", "clientSecret": "s",
                "tokenUrl": "https://169.254.169.254/oauth/token",
            },
            instance_name="Jira",
            user_id="u1",
            org_id="org-1",
            config_service=config_service,
            registry=MagicMock(),
            base_url="https://pipeshub.example",
        )
    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value
    config_service.set_config.assert_not_called()
