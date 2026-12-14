"""Destination-URL validation for OAuth apps: where the client secret may be sent.

An OAuth app's ``tokenUrl``, ``authorizeUrl`` and ``instanceUrl`` each receive the client
secret from the server during the code exchange and every refresh. Saving one is therefore
held to an https endpoint on a host the deployment lets this server reach (never this server,
link-local or cloud metadata; private only while private addresses are allowed), and to a
Salesforce-owned host for the Salesforce connector, so an admin cannot point an app at an
off-site host (client-secret exfiltration) or at an internal address (SSRF).
"""

import copy
import inspect
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.routes import toolsets
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.api import router
from app.connectors.core.base.token_service.oauth_service import (
    OAuthConfig,
    OAuthProvider,
)
from app.connectors.sources.web import address_guard
from app.connectors.sources.web.address_guard import UnsafeAddressError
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


# ---- at request time: a destination stored before the save-time check ---------------------------------------------


@pytest.mark.parametrize("flow", [
    {"tokenUrl": "http://auth.example.com/oauth/token"},
    {"authorizeUrl": "http://auth.example.com/oauth/authorize"},
    # get_oauth_config copies the instance URL's scheme and host onto the standard token path.
    {"instanceUrl": "http://gitlab.example.com", "tokenUrl": "https://gitlab.com/oauth/token"},
    {"tokenUrl": "https://user:pw@auth.example.com/oauth/token"},
], ids=["http_token_url", "http_authorize_url", "http_instance_url", "credentials_in_the_url"])
def test_a_stored_http_destination_is_refused_before_each_request(flow: dict) -> None:
    # pin_oauth_urls runs before every code exchange, refresh and revoke of a connector.
    with pytest.raises(ValueError, match="must be an https URL"):
        pin_oauth_urls("CustomApp", dict(flow))


@pytest.mark.asyncio
async def test_an_org_apps_token_request_is_never_sent_over_http() -> None:
    # An org app's session allows the deployment's network (a self-hosted GitLab), so before this only a person's own
    # app was held to https: an http token URL, or a redirect to one, got the client secret in the clear.
    provider = OAuthProvider(
        config=OAuthConfig(
            client_id="c", client_secret="s", redirect_uri="", authorize_url="",
            token_url="http://idp.invalid/oauth/token",
        ),
        configuration_service=AsyncMock(), credentials_path="/services/connectors/c1/config",
    )
    assert provider.config.public_only is False
    try:
        with pytest.raises(UnsafeAddressError):
            await provider._make_token_request({"grant_type": "refresh_token", "refresh_token": "r"})
    finally:
        await provider.close()


# ---- on save: the app as it is saved, stored fields an update left out included ------------------------------------


class _Apps:
    """The stored OAuth app list, written through set_config or update_config."""

    def __init__(self, apps: list[dict[str, Any]]) -> None:
        self.apps = apps
        self.written: list[dict[str, Any]] | None = None

    async def get_config(self, _key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.apps)

    async def set_config(self, _key: str, value: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        self.written = value
        return True

    async def update_config(self, _key: str, mutate: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
        value = mutate(copy.deepcopy(self.apps))
        self.written = await value if inspect.isawaitable(value) else value
        return True


def _stored_app(**config: str) -> dict[str, Any]:
    return {
        "_id": "app-1", "orgId": "org-1", "oauthInstanceName": "Jira", "redirectUri": "https://pipeshub.example/cb",
        "config": {"clientId": "c", "clientSecret": "s", **config},
    }


async def _update_toolset_app(apps: _Apps, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(toolsets, "_get_oauth_configs_for_type", AsyncMock(return_value=apps.apps))

    async def enriched(auth_config: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return dict(auth_config)

    monkeypatch.setattr(toolsets, "_prepare_toolset_auth_config", enriched)
    # A new client id only: the update sends no destination, so the stored instance URL is kept.
    return await toolsets._create_or_update_toolset_oauth_config(
        toolset_type="jira", auth_config={"type": "OAUTH", "clientId": "c2"}, instance_name="Jira", user_id="u1",
        org_id="org-1", config_service=apps, registry=MagicMock(), base_url="https://pipeshub.example",
        oauth_config_id="app-1",
    )


@pytest.mark.asyncio
async def test_a_toolset_app_update_that_keeps_a_stored_http_destination_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = _Apps([_stored_app(instanceUrl="http://jira.corp.example")])

    with pytest.raises(toolsets.InvalidAuthConfigError) as refused:
        await _update_toolset_app(apps, monkeypatch)

    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value and "instanceUrl" in str(refused.value)
    assert apps.written is None


@pytest.mark.asyncio
async def test_a_refused_toolset_app_update_leaves_the_list_it_read_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list read may be the store's cached one: a refused update changes nothing of it."""
    apps = _Apps([_stored_app(instanceUrl="http://jira.corp.example")])
    read = copy.deepcopy(apps.apps)

    with pytest.raises(toolsets.InvalidAuthConfigError):
        await _update_toolset_app(apps, monkeypatch)

    assert apps.apps == read


@pytest.mark.asyncio
async def test_a_toolset_app_update_that_keeps_a_stored_https_destination_is_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = _Apps([_stored_app(instanceUrl="https://jira.corp.example")])

    assert await _update_toolset_app(apps, monkeypatch) == "app-1"
    [saved] = apps.written or []
    assert saved["config"]["clientId"] == "c2" and saved["config"]["instanceUrl"] == "https://jira.corp.example"


async def _update_connector_app(apps: _Apps) -> str | None:
    return await router._create_or_update_oauth_config(
        connector_type="CustomApp", auth_config={"clientId": "c2"}, instance_name="Jira", user_id="u1",
        org_id="org-1", is_admin=True, config_service=apps, base_url="https://pipeshub.example",
        oauth_app_id="app-1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [
    {"tokenUrl": "http://auth.example.com/oauth/token"},
    {"instanceUrl": "http://jira.corp.example"},
    {"tokenUrl": "https://169.254.169.254/oauth/token"},
], ids=["http_token_url", "http_instance_url", "metadata_address"])
async def test_a_connector_app_update_that_keeps_a_stored_bad_destination_is_refused(stored: dict) -> None:
    apps = _Apps([_stored_app(**stored)])

    with pytest.raises(HTTPException) as refused:
        await _update_connector_app(apps)

    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value
    assert apps.written is None


class _CachedApps(_Apps):
    """A store whose read answers the list it keeps in its cache, as ``get_config(use_cache=False)`` does."""

    async def get_config(self, _key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        return self.apps

    async def read_config_for_update(self, _key: str, default: Any = None, **_kwargs: Any) -> Any:  # noqa: ANN401
        # A read for a compare-and-set decodes its own copy, as the store's does.
        return SimpleNamespace(value=copy.deepcopy(self.apps), raw=None)

    async def write_config_if_unchanged(self, _key: str, _snapshot: Any, value: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        self.written = value


@pytest.mark.asyncio
async def test_a_refused_connector_app_update_leaves_the_cached_list_as_it_was() -> None:
    """A refused update changes nothing of the list later cached reads return."""
    apps = _CachedApps([_stored_app(instanceUrl="http://jira.corp.example")])
    read = copy.deepcopy(apps.apps)

    with pytest.raises(HTTPException):
        await _update_connector_app(apps)

    assert apps.apps == read


def _update_request(body: dict[str, Any]) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    request.state.user = {"userId": "u1", "orgId": "org-1"}
    request.app.container.logger = MagicMock(return_value=MagicMock())
    return request


@pytest.mark.asyncio
async def test_a_refused_rename_of_a_connector_app_leaves_the_cached_list_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename-only edit of an app with a stored http destination is refused, and the name it sent is not left in the
    list later cached reads return."""
    monkeypatch.setattr(router, "is_request_admin", lambda _request: True)
    apps = _CachedApps([_stored_app(instanceUrl="http://jira.corp.example")])
    read = copy.deepcopy(apps.apps)

    with pytest.raises(HTTPException) as refused:
        await router.update_oauth_config(
            "CustomApp", "app-1", _update_request({"oauthInstanceName": "Renamed"}), config_service=apps,
        )

    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value
    assert apps.apps == read and apps.written is None


@pytest.mark.asyncio
async def test_an_edit_that_corrects_a_stored_http_top_level_token_url_is_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An app saved with an http token URL is repaired by an edit that sends the https one (with the client secret,
    which a new destination needs again): the sign-in flow's top-level URL follows it."""
    monkeypatch.setattr(router, "is_request_admin", lambda _request: True)
    apps = _CachedApps([{**_stored_app(tokenUrl="http://auth.example.com/oauth/token"),
                         "tokenUrl": "http://auth.example.com/oauth/token"}])

    await router.update_oauth_config(
        "CustomApp", "app-1", _update_request({"config": {"tokenUrl": "https://auth.example.com/oauth/token", "clientSecret": "s2"}}),
        config_service=apps,
    )

    [saved] = apps.written or []
    assert saved["tokenUrl"] == saved["config"]["tokenUrl"] == "https://auth.example.com/oauth/token"


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [{"clientId": "c2"}, {"clientId": "c2", "tokenUrl": ""}], ids=["omitted", "blank"])
async def test_an_edit_that_keeps_a_stored_http_top_level_token_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, str],
) -> None:
    """A blank token URL is not a new value: the stored top-level one stays, and is still checked."""
    monkeypatch.setattr(router, "is_request_admin", lambda _request: True)
    apps = _CachedApps([{**_stored_app(tokenUrl="https://auth.example.com/oauth/token"),
                         "tokenUrl": "http://auth.example.com/oauth/token"}])

    with pytest.raises(HTTPException) as refused:
        await router.update_oauth_config(
            "CustomApp", "app-1", _update_request({"config": sent}), config_service=apps,
        )

    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value
    assert apps.written is None


@pytest.mark.asyncio
@pytest.mark.parametrize("top_level", [
    {"tokenUrl": "http://auth.example.com/oauth/token"},
    {"authorizeUrl": "http://auth.example.com/oauth/authorize"},
], ids=["http_token_url", "http_authorize_url"])
async def test_a_connector_app_update_that_keeps_a_stored_http_top_level_destination_is_refused(
    top_level: dict[str, str],
) -> None:
    """The sign-in flow reads the app's top-level URLs: one the update kept is checked as the nested ones are."""
    apps = _Apps([{**_stored_app(tokenUrl="https://auth.example.com/oauth/token"), **top_level}])

    with pytest.raises(HTTPException) as refused:
        await _update_connector_app(apps)

    assert refused.value.status_code == HttpStatusCode.BAD_REQUEST.value
    assert apps.written is None


@pytest.mark.asyncio
async def test_a_connector_app_update_that_keeps_a_stored_https_top_level_destination_is_saved() -> None:
    apps = _Apps([{
        **_stored_app(tokenUrl="https://auth.example.com/oauth/token"),
        "tokenUrl": "https://auth.example.com/oauth/token",
        "authorizeUrl": "https://auth.example.com/oauth/authorize",
    }])

    assert await _update_connector_app(apps) == "app-1"
    [saved] = apps.written or []
    assert saved["tokenUrl"] == "https://auth.example.com/oauth/token"


@pytest.mark.asyncio
async def test_a_connector_app_update_that_keeps_a_stored_https_destination_is_saved() -> None:
    apps = _Apps([_stored_app(tokenUrl="https://auth.example.com/oauth/token")])

    assert await _update_connector_app(apps) == "app-1"
    [saved] = apps.written or []
    assert saved["config"]["tokenUrl"] == "https://auth.example.com/oauth/token"
