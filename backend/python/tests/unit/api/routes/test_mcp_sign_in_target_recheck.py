"""An MCP sign-in is saved only for the connection settings it was started with.

Changing a server's connection settings removes every sign-in stored for the old ones (#6582, #6637). A sign-in
still in progress at that moment must not be saved afterwards: the callback answers ``server_changed`` and the
client connects to the new address without the old sign-in's token. A change that keeps the settings (a rename,
a catalog server's copy of its template) keeps the sign-in.

Driven through the real router (authorize, callback, refresh, PUT), with the change made from inside the step it
overlaps, so nothing sleeps. Both switch states; with the switch on, ``FakeBindingWriter`` (Node's binder
semantics) sits behind the credential seam.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_oauth_client_config_path,
    get_mcp_oauth_state_claim_path,
    get_mcp_oauth_state_path,
    get_mcp_oauth_states_prefix,
)
from app.agents.mcp import dcr as dcr_module
from app.agents.mcp import oauth_client
from app.agents.mcp.models import DiscoveredOAuthMetadata, OAuthTokens
from app.api.routes import mcp_servers as mcp_routes
from app.connectors.core.base.token_service import token_refresher as refresher_module
from app.connectors.core.base.token_service.token_refresher import (
    McpOAuthStrategy,
    TokenRefresher,
)
from app.harness.credentials.bindings import BindingDocuments
from app.harness.credentials.legacy_records import LegacyCredentialRecords
from app.harness.credentials.vault import VaultSecretStore
from app.utils.env_flags import CONTROL_PLANE_CREDENTIALS
from harness_core.clock import SystemClock
from tests.unit.api.routes.test_mcp_binding_revoke import _sent_for, _use_seam
from tests.unit.api.routes.test_mcp_purge_confirmed import (
    ADMIN,
    INST,
    INSTANCE_PATH,
    NEW_URL,
    OLD_TOKEN,
    OLD_URL,
    ORG,
    FlakyConfig,
    _client,
    _instance,
    _put_body,
)
from tests.unit.harness.credentials.binding_support import FakeBindingWriter

SIGN_IN_TOKEN = "sign-in-access-token"
REFRESHED_TOKEN = "refreshed-access-token"
OLD_TOKEN_URL = "https://auth.old.example.com/token"
ADMIN_CRED = get_mcp_credentials_path(INST, ADMIN)
AGENT = "agent-key-7"
OKTA_URL, OTHER_OKTA_URL = "https://acme.okta.com/mcp", "https://other.okta.com/mcp"
OKTA_PUBLISHED = DiscoveredOAuthMetadata(  # Okta's sign-in endpoints come from the org's metadata
    authorization_endpoint="https://acme.okta.com/oauth2/v1/authorize", token_endpoint="https://acme.okta.com/oauth2/v1/token",
)
SWITCH = pytest.mark.parametrize("switch_on", [False, True], ids=["switch_off", "switch_on"])
SERVER_CHANGED = {
    "success": False,
    "error": "server_changed",
    "errorMessage": (
        "This server was changed or removed while you were signing in, so the sign-in wasn't saved. "
        "Please connect again."
    ),
}

Step = Callable[[], Awaitable[None]]


def _okta(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return _instance(typeId="okta", isCustom=False, url=OKTA_URL, authorizationUrl=None, tokenUrl=None, **fields)


class _World:
    """An OAuth server (OLD_URL unless ``instance`` says otherwise) with an admin's static OAuth app; ADMIN is the
    caller of every route. ``discovered`` is what the server's OAuth metadata names, if anything."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, switch_on: bool,
        instance: dict[str, Any] | None = None, discovered: DiscoveredOAuthMetadata | None = None,
    ) -> None:
        self.monkeypatch = monkeypatch
        self.config = FlakyConfig("healthy")
        self.config.values[INSTANCE_PATH] = instance or _instance()
        self.config.values[get_mcp_oauth_client_config_path(INST)] = {"clientId": "static-client", "clientSecret": "static-secret"}
        self.exchanged_at: list[str] = []
        self.request_failures: list[tuple[str | None, str | None]] = []  # (error_class, reason) for the request's line

        def mark_failure(_request: object, _exc: object = None, /, **hints: Any) -> None:  # noqa: ANN401
            self.request_failures.append((hints.get("error_class"), hints.get("reason")))

        monkeypatch.setattr(mcp_routes, "mark_request_failure", mark_failure)
        app = _client(self.config, monkeypatch).app  # clears the switch; set below
        self.writer: FakeBindingWriter | None = None
        if switch_on:
            monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
            writer = FakeBindingWriter(self.config)  # type: ignore[arg-type]

            async def node() -> FakeBindingWriter:
                return writer

            self.writer = writer
            self.seam = LegacyCredentialRecords(self.config, node)  # type: ignore[arg-type]
            _use_seam(monkeypatch, self.seam)
            clock = SystemClock()
            refresher = TokenRefresher(
                writer, BindingDocuments(VaultSecretStore(self.config, clock)),  # type: ignore[arg-type]
                [McpOAuthStrategy(self.config, lambda: 1_000)], clock,
            )

            async def refresher_for(_config: object) -> TokenRefresher:
                return refresher

            monkeypatch.setattr(refresher_module, "binding_refresher_for", refresher_for)

        async def discover(*_: object, **__: object) -> DiscoveredOAuthMetadata | None:
            return discovered

        async def allowed(*_: object, **__: object) -> None:
            return None

        monkeypatch.setattr(dcr_module, "discover_oauth_metadata", discover)
        monkeypatch.setattr(mcp_routes, "_require_mcp_agent_edit_access", allowed)  # no graph in a unit test
        monkeypatch.setattr(mcp_routes, "_assert_instance_not_in_use", allowed)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://connectors.test")

    async def put(self, *, credentials_reset: bool, **fields: Any) -> None:  # noqa: ANN401
        resp = await self.http.put(f"/api/v1/mcp-servers/instances/{INST}", json=_put_body(**fields))
        assert resp.status_code == 200 and resp.json()["credentialsReset"] is credentials_reset, resp.text

    async def change_target(self) -> None:
        await self.put(credentials_reset=True)

    async def rename(self) -> None:
        await self.put(credentials_reset=False, url=OLD_URL, name="Search (renamed)")

    async def delete_server(self) -> None:
        resp = await self.http.delete(f"/api/v1/mcp-servers/instances/{INST}")
        assert resp.status_code == 200, resp.text

    async def start_sign_in(self, *, agent: str | None = None, desktop: bool = False) -> str:
        where = f"agents/{agent}/instances" if agent else "instances"
        params = {"desktop": "true"} if desktop else None
        resp = await self.http.get(f"/api/v1/mcp-servers/{where}/{INST}/oauth/authorize", params=params)
        assert resp.status_code == 200, resp.text
        return parse_qs(urlparse(resp.json()["authorizationUrl"]).query)["state"][0]

    def provider_answers(self, *, during: Step | None = None) -> None:
        """The token endpoint answers the code exchange; ``during`` runs while that request is in flight."""

        async def exchange(**kwargs: Any) -> OAuthTokens:  # noqa: ANN401
            self.exchanged_at.append(kwargs["token_url"])
            if during is not None:
                await during()
            return OAuthTokens(access_token=SIGN_IN_TOKEN, refresh_token="sign-in-refresh", token_url=kwargs["token_url"])

        self.monkeypatch.setattr(oauth_client, "exchange_code_for_token", exchange)

    def provider_refreshes(self, *, during: Step | None = None) -> None:
        async def refresh(**_: Any) -> OAuthTokens:  # noqa: ANN401
            if during is not None:
                await during()
            return OAuthTokens(access_token=REFRESHED_TOKEN, refresh_token="refreshed-refresh", token_url=OLD_TOKEN_URL)

        self.monkeypatch.setattr(oauth_client, "refresh_access_token", refresh)

    async def finish_sign_in(self, state: str) -> dict[str, Any]:
        resp = await self.http.get("/api/v1/mcp-servers/oauth/callback", params={"code": "code-1", "state": state})
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def signed_in_at_old_target(self) -> None:
        record = {
            "instanceId": INST, "userId": ADMIN, "orgId": ORG, "authMode": "oauth", "isAuthenticated": True,
            "oauthTokens": {
                "accessToken": OLD_TOKEN, "refreshToken": "old-refresh", "tokenUrl": OLD_TOKEN_URL,
                "clientId": "static-client", "expiresIn": 60,
            },
        }
        if self.writer is None:
            self.config.values[ADMIN_CRED] = record
        else:
            assert await self.seam.save("mcp", ORG, INST, ADMIN, record, user_id=ADMIN)

    async def refresh(self) -> httpx.Response:
        return await self.http.post(f"/api/v1/mcp-servers/instances/{INST}/oauth/refresh")

    def once_before(self, method: str, matches: Callable[[str], bool], step: Step) -> None:
        """Runs ``step`` once, just before the first ``method(key)`` call whose key ``matches`` reaches the store."""
        real = getattr(self.config, method)
        fired: list[str] = []

        async def hooked(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if not fired and matches(key):
                fired.append(key)
                await step()
            return await real(key, *args, **kwargs)

        self.monkeypatch.setattr(self.config, method, hooked)


# --- a change of connection settings: nothing is saved --------------------------------------------------------


@SWITCH
async def test_a_sign_in_is_not_saved_when_the_server_changes_during_the_code_exchange(
    switch_on: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, switch_on=switch_on)
    state = await world.start_sign_in()
    world.provider_answers(during=world.change_target)

    body = await world.finish_sign_in(state)

    sent = await _sent_for(world.config, ADMIN)
    # Never: the new URL paired with a token from the sign-in for the old one.
    assert sent == (NEW_URL, None), (body, sent)
    assert body == SERVER_CHANGED
    assert world.request_failures == [("conflict", "server_changed")]


@SWITCH
async def test_a_sign_in_is_not_completed_when_the_server_changed_before_the_callback_read_it(
    switch_on: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server the callback reads already has the new settings; the sign-in state remembers the old ones."""
    world = _World(monkeypatch, switch_on=switch_on)
    state = await world.start_sign_in()
    world.provider_answers()
    claim = get_mcp_oauth_state_claim_path(state)
    world.once_before("create_config_if_absent", lambda key: key == claim, world.change_target)

    body = await world.finish_sign_in(state)

    assert body == SERVER_CHANGED
    assert await _sent_for(world.config, ADMIN) == (NEW_URL, None)
    assert world.exchanged_at == []  # the code is not sent to the old settings' token endpoint


async def test_a_sign_in_is_not_completed_when_the_server_changed_while_it_was_being_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The change is made before the sign-in state is stored, so removing the old sign-ins found no state."""
    world = _World(monkeypatch, switch_on=False)
    world.once_before("create_config_if_absent", lambda key: key.startswith(get_mcp_oauth_states_prefix()), world.change_target)
    state = await world.start_sign_in()
    world.provider_answers()

    body = await world.finish_sign_in(state)

    assert body == SERVER_CHANGED
    assert await _sent_for(world.config, ADMIN) == (NEW_URL, None)
    assert world.exchanged_at == []


async def test_an_agent_sign_in_is_not_saved_when_the_server_changes_during_the_code_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, switch_on=False)
    state = await world.start_sign_in(agent=AGENT)
    world.provider_answers(during=world.change_target)

    body = await world.finish_sign_in(state)

    assert await _sent_for(world.config, AGENT) == (NEW_URL, None), body
    assert body == SERVER_CHANGED


async def test_a_sign_in_started_before_the_upgrade_is_checked_against_the_server_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in state written by an older server records no settings: the server the callback read stands in."""
    world = _World(monkeypatch, switch_on=False)
    state = await world.start_sign_in()
    world.config.values[get_mcp_oauth_state_path(state)].pop("target", None)
    world.provider_answers(during=world.change_target)

    body = await world.finish_sign_in(state)

    assert await _sent_for(world.config, ADMIN) == (NEW_URL, None), body
    assert body == SERVER_CHANGED


async def test_a_sign_in_started_before_the_upgrade_is_saved_when_nothing_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=False)
    state = await world.start_sign_in()
    world.config.values[get_mcp_oauth_state_path(state)].pop("target", None)
    world.provider_answers()

    assert await world.finish_sign_in(state) == {"success": True, "instanceId": INST}
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {SIGN_IN_TOKEN}")


async def test_a_server_deleted_during_the_code_exchange_keeps_no_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=False)
    state = await world.start_sign_in()
    world.provider_answers(during=world.delete_server)

    body = await world.finish_sign_in(state)

    assert ADMIN_CRED not in world.config.values, body
    assert body == SERVER_CHANGED


async def test_a_catalog_server_whose_url_changes_during_the_code_exchange_keeps_no_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Okta's template lets the admin type the URL, so a new URL is new connection settings."""
    world = _World(monkeypatch, switch_on=False, instance=_okta(), discovered=OKTA_PUBLISHED)
    state = await world.start_sign_in()

    async def new_okta_url() -> None:
        await world.put(credentials_reset=True, typeId="okta", url=OTHER_OKTA_URL, authorizationUrl=None, tokenUrl=None)

    world.provider_answers(during=new_okta_url)

    body = await world.finish_sign_in(state)

    assert body == SERVER_CHANGED
    assert await _sent_for(world.config, ADMIN) == (OTHER_OKTA_URL, None)


# --- the same settings: the sign-in is saved ------------------------------------------------------------------


@SWITCH
async def test_a_sign_in_with_no_change_is_saved(switch_on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=switch_on)
    state = await world.start_sign_in()
    world.provider_answers()

    body = await world.finish_sign_in(state)

    assert body == {"success": True, "instanceId": INST}
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {SIGN_IN_TOKEN}")


@SWITCH
async def test_a_rename_during_the_code_exchange_keeps_the_sign_in(switch_on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=switch_on)
    state = await world.start_sign_in()
    world.provider_answers(during=world.rename)

    body = await world.finish_sign_in(state)

    assert body == {"success": True, "instanceId": INST}
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {SIGN_IN_TOKEN}")


async def test_a_desktop_sign_in_with_no_change_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=False)
    state = await world.start_sign_in(desktop=True)
    world.provider_answers()

    assert await world.finish_sign_in(state) == {"success": True, "instanceId": INST}
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {SIGN_IN_TOKEN}")


async def test_a_sign_in_through_endpoints_the_server_publishes_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token endpoint comes from the server's metadata, not from the stored settings, which leave it blank."""
    published = DiscoveredOAuthMetadata(
        authorization_endpoint="https://idp.example.com/authorize", token_endpoint="https://idp.example.com/token",
    )
    world = _World(
        monkeypatch, switch_on=False, instance=_instance(authorizationUrl=None, tokenUrl=None), discovered=published,
    )
    state = await world.start_sign_in()
    world.provider_answers()

    assert await world.finish_sign_in(state) == {"success": True, "instanceId": INST}
    assert world.exchanged_at == ["https://idp.example.com/token"]
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {SIGN_IN_TOKEN}")


async def test_a_catalog_server_renamed_during_the_code_exchange_keeps_the_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rename also rewrites the server's stored copy of its template (here an old token URL): the server
    still connects where it did, so the sign-in is kept."""
    stale_copy = _okta()
    stale_copy["tokenUrl"] = "https://acme.okta.com/oauth2/v1/token-before-a-release"
    world = _World(monkeypatch, switch_on=False, instance=stale_copy, discovered=OKTA_PUBLISHED)
    state = await world.start_sign_in()

    async def rename_okta() -> None:
        await world.put(
            credentials_reset=False, typeId="okta", url=OKTA_URL, name="Okta (renamed)", authorizationUrl=None, tokenUrl=None,
        )

    world.provider_answers(during=rename_okta)

    assert await world.finish_sign_in(state) == {"success": True, "instanceId": INST}
    assert (await world.config.get_config(INSTANCE_PATH))["tokenUrl"] is None  # the copy was rewritten
    assert await _sent_for(world.config, ADMIN) == (OKTA_URL, f"Bearer {SIGN_IN_TOKEN}")


def test_a_sign_in_records_every_connection_setting_a_change_is_judged_by() -> None:
    server = _instance(command="npx", args=["-y", "server"], declaredEgressHosts=["api.example.com"])

    target = mcp_routes._connection_target(server)

    assert set(target) == set(mcp_routes._CONNECTION_TARGET_FIELDS)
    assert target == {field: server.get(field) for field in mcp_routes._CONNECTION_TARGET_FIELDS}
    assert not mcp_routes._connection_target_changed(target, server)


# --- refresh: already refused on main, kept as guards ---------------------------------------------------------


@SWITCH
async def test_a_refresh_with_no_change_is_saved(switch_on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, switch_on=switch_on)
    await world.signed_in_at_old_target()
    world.provider_refreshes()

    resp = await world.refresh()

    assert resp.status_code == 200, resp.text
    assert await _sent_for(world.config, ADMIN) == (OLD_URL, f"Bearer {REFRESHED_TOKEN}")


@SWITCH
async def test_a_refresh_is_not_saved_when_the_server_changes_during_the_token_request(
    switch_on: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, switch_on=switch_on)
    await world.signed_in_at_old_target()
    world.provider_refreshes(during=world.change_target)

    resp = await world.refresh()

    assert resp.status_code == 400, resp.text
    assert await _sent_for(world.config, ADMIN) == (NEW_URL, None)
