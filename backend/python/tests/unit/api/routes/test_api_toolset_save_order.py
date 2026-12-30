"""An API action's OAuth app secret goes only to the token endpoint the app was saved for.

Saving an API action's settings writes two records, the OAuth app and then the action. A sign-in or a token
renewal reads both, one after the other. These tests run the real routes and service on an in-memory store and
put one side's store calls exactly between the other side's (a hook on a store call, no timing), then check
which secret went to which token endpoint.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.agents.constants.api_toolset_constants import (
    get_credentials_path,
    get_instance_path,
    get_oauth_client_path,
)
from app.agents.mcp.models import OAuthTokens
from app.agents.openapi import auth as auth_module
from app.agents.openapi import service as service_module
from app.agents.openapi.auth import ApiToolsetAuthError
from app.agents.openapi.models import ApiToolsetCredentials
from app.agents.openapi.store import ApiToolsetStore
from tests.unit.api.routes.test_api_toolsets import (
    ADMIN,
    AUTH_CODE_SPEC,
    MEMBER,
    PREFIX,
    Harness,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

OLD_TOKEN_URL = "https://login.acme.test/token"
NEW_TOKEN_URL = "https://login.other.test/token"
OTHER_SPEC = AUTH_CODE_SPEC.replace("login.acme.test", "login.other.test")
NEW_PATH_SPEC = AUTH_CODE_SPEC.replace(OLD_TOKEN_URL, "https://login.acme.test/v2/token")
QUERY_SPEC = AUTH_CODE_SPEC.replace(OLD_TOKEN_URL, OLD_TOKEN_URL + "?tenant=b")
RELATIVE_SPEC = AUTH_CODE_SPEC.replace("https://login.acme.test/", "/oauth/")
FIRST_APP = {"oauthClientId": "wiki-app", "oauthClientSecret": "app-secret"}
SECOND_APP = {"oauthClientId": "other-app", "oauthClientSecret": "other-secret"}


def _body(*, base_url: str = "https://wiki.acme.test", spec: str = AUTH_CODE_SPEC, **app: str) -> dict[str, Any]:
    return {"name": "Wiki", "spec": spec, "baseUrl": base_url, "authSchemeName": "sso",
            "operations": ["list_pages"], "scopes": ["pages.read"], **app}


MOVED = _body(base_url="https://wiki.other.test", spec=OTHER_SPEC, **SECOND_APP)
# Another API behind the same identity provider: only the base URL changes, the token endpoint stays. The form sends
# the stored client ID back with a blank secret.
BASE_MOVED = _body(base_url="https://wiki.other.test", oauthClientId="wiki-app")
SIGN_IN_TARGET = ["sso", "https", "wiki.acme.test", 443, "https", "login.acme.test", 443]
EITHER_MOVE = pytest.mark.parametrize("move", [MOVED, BASE_MOVED], ids=["new-token-host", "same-token-host"])


class World:
    """The routes on an in-memory store, called in-process so a store hook can run another request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.api = Harness(monkeypatch)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.api.client.app, raise_app_exceptions=False), base_url="http://t")
        self.sent: list[tuple[str, str, str | None]] = []  # (token URL, client id, secret) per token request
        self.id = ""

        async def exchange(token_url: str, client_id: str, client_secret: str | None, *_a: Any, **_kw: Any) -> OAuthTokens:  # noqa: ANN401
            self.sent.append((token_url, client_id, client_secret))
            return OAuthTokens(access_token="at", refresh_token="rt", expires_in=3600, token_url=token_url)

        async def refresh(token_url: str, client_id: str, client_secret: str | None, *_a: Any, **_kw: Any) -> OAuthTokens:  # noqa: ANN401
            self.sent.append((token_url, client_id, client_secret))
            return OAuthTokens(access_token="at2", refresh_token="rt2", expires_in=3600, token_url=token_url)

        monkeypatch.setattr(service_module, "exchange_code_for_token", exchange)
        monkeypatch.setattr(auth_module, "refresh_access_token", refresh)

    async def call(self, method: str, path: str, *, user: str = MEMBER, **kw: Any) -> httpx.Response:  # noqa: ANN401
        return await self.client.request(method, PREFIX + path, headers={"x-test-user": user}, **kw)

    async def create(self) -> None:
        resp = await self.call("POST", "/instances", user=ADMIN, json=_body(**FIRST_APP))
        assert resp.status_code == 200, resp.text
        self.id = resp.json()["id"]

    async def edit(self, body: dict[str, Any]) -> httpx.Response:
        return await self.call("PUT", f"/instances/{self.id}", user=ADMIN, json=body)

    async def start(self) -> str | None:
        resp = await self.call("GET", f"/instances/{self.id}/oauth/authorize")
        return parse_qs(urlsplit(resp.json()["authorizationUrl"]).query)["state"][0] if resp.status_code == 200 else None

    async def finish(self, state: str) -> httpx.Response:
        return await self.call("GET", "/oauth/callback", params={"code": "the-code", "state": state})

    async def sign_in(self) -> None:
        state = await self.start()
        assert state
        done = await self.finish(state)
        assert done.status_code == 200, done.text

    def expire_sign_in(self) -> None:
        tokens = self.api.config.values[get_credentials_path(self.id, MEMBER)]["oauth"]
        tokens.update(createdAt=datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat(), expiresIn=60)

    def once_after_write(self, key: str, action: Callable[[], Awaitable[object]]) -> None:
        """Runs `action` right after the next write of `key`, before that write's caller goes on."""
        config, write = self.api.config, self.api.config.set_config

        async def hooked(k: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            ok = await write(k, value, **kw)
            if k == key:
                config.set_config = write
                await action()
            return ok

        config.set_config = hooked

    def once_before_read(self, key: str, action: Callable[[], Awaitable[object]]) -> None:
        """Runs `action` right before the next read of `key`."""
        config, read = self.api.config, self.api.config.get_config

        async def hooked(k: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
            if k == key:
                config.get_config = read
                await action()
            return await read(k, *a, **kw)

        config.get_config = hooked

    def once_before_write(self, key: str, action: Callable[[], Awaitable[object]]) -> None:
        """Runs `action` right before the next write of `key`."""
        config, write = self.api.config, self.api.config.set_config

        async def hooked(k: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            if k == key:
                config.set_config = write
                await action()
            return await write(k, value, **kw)

        config.set_config = hooked

    async def stop_after_the_app(self, body: dict[str, Any]) -> None:
        """What a save that wrote the OAuth app first and then failed to write the action left: the app for `body`'s
        settings beside the action as it was. This build writes the action first, but a store may still hold it."""
        key = get_instance_path(self.id)
        action = copy.deepcopy(self.api.config.values[key])
        assert (await self.edit(body)).status_code == 200
        self.api.config.values[key] = action

    def fail_next_write(self, key: str) -> None:
        config, write = self.api.config, self.api.config.set_config

        async def hooked(k: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            if k == key:
                config.set_config = write
                return False
            return await write(k, value, **kw)

        config.set_config = hooked

    def app_secret_went_to_old_endpoint(self) -> bool:
        return (OLD_TOKEN_URL, "other-app", "other-secret") in self.sent

    async def renew(self) -> None:
        """Expires the member's stored sign-in, then makes one call with the action as it is now."""
        store = ApiToolsetStore(self.api.config)
        self.expire_sign_in()
        instance = await store.get_instance("org-1", self.id)
        assert instance is not None
        executor = await service_module.build_executor(
            store, instance, MEMBER, transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[])))
        await executor.call(instance.operations[0], {})


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.create()
    return w


# --- the new OAuth app's secret never reaches the old token endpoint


async def test_a_sign_in_reading_the_settings_while_they_are_saved_sends_no_secret_to_the_old_endpoint(world: World) -> None:
    """The save lands between the sign-in's read of the action and its read of the OAuth app."""
    state = await world.start()
    assert state
    edits: list[httpx.Response] = []

    async def save() -> None:
        edits.append(await world.edit(MOVED))

    world.once_before_read(get_oauth_client_path(world.id), save)

    done = await world.finish(state)

    assert edits[0].status_code == 200, edits[0].text
    assert not world.app_secret_went_to_old_endpoint(), world.sent
    assert done.status_code == 400


async def test_a_sign_in_finished_between_the_two_writes_of_a_save_sends_no_secret_to_the_old_endpoint(world: World) -> None:
    state = await world.start()
    assert state
    finished: list[httpx.Response] = []

    async def finish() -> None:
        finished.append(await world.finish(state))

    # Between the two writes: the action is saved first, then its OAuth app.
    world.once_after_write(get_instance_path(world.id), finish)

    edited = await world.edit(MOVED)

    assert edited.status_code == 200, edited.text
    assert [f.status_code for f in finished] == [400]
    # Nothing the old endpoint issued is kept for the new host either.
    kept = any(k.startswith(f"/services/api-toolsets/credentials/{world.id}/") for k in world.api.config.values)
    assert (world.app_secret_went_to_old_endpoint(), kept) == (False, False), (world.sent, finished[0].status_code)


async def test_a_save_that_stopped_half_way_sends_no_secret_to_the_old_endpoint(world: World) -> None:
    """The OAuth app was saved, the action was not (left by a save that wrote the app first)."""
    await world.stop_after_the_app(MOVED)

    state = await world.start()
    if state is not None:
        await world.finish(state)

    assert not world.app_secret_went_to_old_endpoint(), world.sent


async def test_a_save_whose_oauth_app_write_failed_sends_no_old_secret_to_the_new_endpoint(world: World) -> None:
    """Either write of the save may be the one that fails; neither half may pair one app with another's endpoint."""
    world.fail_next_write(get_oauth_client_path(world.id))
    assert (await world.edit(MOVED)).status_code == 503

    state = await world.start()
    if state is not None:
        await world.finish(state)

    assert (NEW_TOKEN_URL, "wiki-app", "app-secret") not in world.sent, world.sent


async def test_a_token_renewal_reading_the_settings_while_they_are_saved_sends_no_secret_to_the_old_endpoint(
    world: World,
) -> None:
    store = ApiToolsetStore(world.api.config)
    expired = OAuthTokens(access_token="old-at", refresh_token="old-rt", expires_in=60, token_url=OLD_TOKEN_URL,
                          created_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    await store.save_credentials(world.id, MEMBER, ApiToolsetCredentials(oauth=expired))
    instance = await store.get_instance("org-1", world.id)
    assert instance is not None
    saved: list[int] = []

    async def save() -> None:
        saved.append((await world.edit(MOVED)).status_code)

    world.once_before_read(get_oauth_client_path(world.id), save)

    # No executor without the action's OAuth app: a renewal without it could still spend the refresh token.
    with pytest.raises(ApiToolsetAuthError, match="isn't set up for this API action's current settings"):
        await service_module.build_executor(store, instance, MEMBER)

    assert saved == [200]
    assert world.sent == []


@EITHER_MOVE
async def test_a_sign_in_kept_from_before_a_move_is_not_used_after_it(world: World, move: dict[str, Any]) -> None:
    """A sign-in stored just after a save (the store has no compare-and-set) still holds the old settings' tokens."""
    state = await world.start()
    assert state

    async def save() -> None:
        assert (await world.edit(move)).status_code == 200

    world.once_before_write(get_credentials_path(world.id, MEMBER), save)
    assert (await world.finish(state)).status_code == 200
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await world.renew()

    assert world.sent == []


async def test_a_sign_in_stored_before_sign_ins_kept_their_settings_is_not_used_after_a_token_host_change(
    world: World,
) -> None:
    """With no stored settings, only the token host it was issued by tells it apart."""
    state = await world.start()
    assert state

    async def save() -> None:
        assert (await world.edit(MOVED)).status_code == 200

    world.once_before_write(get_credentials_path(world.id, MEMBER), save)
    assert (await world.finish(state)).status_code == 200
    world.api.config.values[get_credentials_path(world.id, MEMBER)].pop("target", None)
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await world.renew()

    assert world.sent == []


@EITHER_MOVE
async def test_a_call_that_began_before_a_move_does_not_renew_a_newer_sign_in_with_the_old_app(
    world: World, move: dict[str, Any],
) -> None:
    """The call holds the action and app as they were; the member signs in again for the new settings meanwhile."""
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    assert (await world.edit(move)).status_code == 200
    await _sign_in_again(world)
    world.expire_sign_in()
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError):
        await executor.call(instance.operations[0], {})

    assert (world.sent, api_hosts) == ([], [])


async def _executor_from_before_a_move(
    world: World, api_hosts: list[str], auth_headers: list[str | None] | None = None,
) -> tuple[Any, Any]:
    """A call holding the action as it was, with an expired sign-in, so its next request reloads the stored one."""
    await world.sign_in()
    world.expire_sign_in()
    store = ApiToolsetStore(world.api.config)
    instance = await store.get_instance("org-1", world.id)
    assert instance is not None

    def answer(request: httpx.Request) -> httpx.Response:
        api_hosts.append(request.url.host)
        if auth_headers is not None:
            auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    executor = await service_module.build_executor(store, instance, MEMBER, transport=httpx.MockTransport(answer))
    return executor, instance


async def _sign_in_again(world: World) -> None:
    await world.sign_in()
    world.api.config.values[get_credentials_path(world.id, MEMBER)]["oauth"].update(accessToken="new-at", refreshToken="new-rt")


async def test_a_running_call_uses_a_newer_sign_in_from_the_same_endpoint(world: World) -> None:
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    await _sign_in_again(world)
    world.sent.clear()

    await executor.call(instance.operations[0], {})

    assert (world.sent, api_hosts) == ([], ["wiki.acme.test"])


async def test_a_running_call_uses_a_newer_sign_in_stored_before_sign_ins_kept_their_settings(world: World) -> None:
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    await _sign_in_again(world)
    world.api.config.values[get_credentials_path(world.id, MEMBER)].pop("target", None)
    world.sent.clear()

    await executor.call(instance.operations[0], {})

    assert (world.sent, api_hosts) == ([], ["wiki.acme.test"])


@EITHER_MOVE
async def test_a_call_that_began_before_a_move_does_not_use_a_newer_unexpired_sign_in(
    world: World, move: dict[str, Any],
) -> None:
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    assert (await world.edit(move)).status_code == 200
    await _sign_in_again(world)
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError):
        await executor.call(instance.operations[0], {})

    assert (world.sent, api_hosts) == ([], [])


@EITHER_MOVE
async def test_a_call_that_began_before_a_move_does_not_use_a_sign_in_stored_while_it_renewed(
    world: World, monkeypatch: pytest.MonkeyPatch, move: dict[str, Any],
) -> None:
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    assert (await world.edit(move)).status_code == 200
    refresh = auth_module.refresh_access_token

    async def refresh_then_sign_in(*a: Any, **kw: Any) -> OAuthTokens:  # noqa: ANN401
        fresh = await refresh(*a, **kw)
        await _sign_in_again(world)
        return fresh

    monkeypatch.setattr(auth_module, "refresh_access_token", refresh_then_sign_in)

    with pytest.raises(ApiToolsetAuthError):
        await executor.call(instance.operations[0], {})

    assert api_hosts == []


@EITHER_MOVE
async def test_a_call_that_began_before_a_move_does_not_take_a_new_sign_in_with_the_same_tokens(
    world: World, move: dict[str, Any],
) -> None:
    """A provider may issue the same token strings to the sign-in for the new settings; settings are checked first."""
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    assert (await world.edit(move)).status_code == 200
    await world.sign_in()
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await executor.call(instance.operations[0], {})

    assert (world.sent, api_hosts) == ([], [])


@EITHER_MOVE
async def test_a_call_that_began_before_a_move_does_not_store_its_renewal_over_a_new_sign_in_with_the_same_tokens(
    world: World, monkeypatch: pytest.MonkeyPatch, move: dict[str, Any],
) -> None:
    api_hosts: list[str] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts)
    assert (await world.edit(move)).status_code == 200
    refresh = auth_module.refresh_access_token

    async def refresh_then_sign_in(*a: Any, **kw: Any) -> OAuthTokens:  # noqa: ANN401
        fresh = await refresh(*a, **kw)
        await world.sign_in()
        return fresh

    monkeypatch.setattr(auth_module, "refresh_access_token", refresh_then_sign_in)

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await executor.call(instance.operations[0], {})

    assert api_hosts == []
    assert world.api.config.values[get_credentials_path(world.id, MEMBER)]["oauth"]["accessToken"] == "at"


async def test_a_running_call_takes_a_new_sign_in_without_a_refresh_token_stored_while_it_renewed(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_hosts: list[str] = []
    auth_headers: list[str | None] = []
    executor, instance = await _executor_from_before_a_move(world, api_hosts, auth_headers)
    refresh = auth_module.refresh_access_token

    async def refresh_then_sign_in(*a: Any, **kw: Any) -> OAuthTokens:  # noqa: ANN401
        fresh = await refresh(*a, **kw)
        await world.sign_in()
        world.api.config.values[get_credentials_path(world.id, MEMBER)]["oauth"].update(
            accessToken="new-at", refreshToken=None)
        return fresh

    monkeypatch.setattr(auth_module, "refresh_access_token", refresh_then_sign_in)

    await executor.call(instance.operations[0], {})

    assert api_hosts == ["wiki.acme.test"]
    assert auth_headers == ["Bearer new-at"]
    assert world.api.config.values[get_credentials_path(world.id, MEMBER)]["oauth"]["accessToken"] == "new-at"


async def test_a_sign_in_from_the_old_token_url_is_not_renewed_after_a_path_edit_with_a_new_secret(world: World) -> None:
    """Same token host, so the sign-in is kept; its renewal must not send the new secret to the old path."""
    await world.sign_in()
    assert (await world.edit(_body(spec=NEW_PATH_SPEC, oauthClientId="wiki-app", oauthClientSecret="rotated"))).status_code == 200
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await world.renew()

    assert world.sent == []


async def test_a_sign_in_from_the_old_token_url_is_not_renewed_after_an_edit_of_only_its_query(world: World) -> None:
    await world.sign_in()
    assert (await world.edit(_body(spec=QUERY_SPEC, oauthClientId="wiki-app", oauthClientSecret="rotated"))).status_code == 200
    world.sent.clear()

    with pytest.raises(ApiToolsetAuthError, match="changed since you signed in"):
        await world.renew()

    assert world.sent == []


async def test_a_sign_in_finished_between_the_two_writes_of_a_token_path_edit_sends_no_new_secret_to_the_old_path(
    world: World,
) -> None:
    state = await world.start()
    assert state
    finished: list[int] = []

    async def finish() -> None:
        finished.append((await world.finish(state)).status_code)

    # Between the two writes: the action is saved first, then its OAuth app.
    world.once_after_write(get_instance_path(world.id), finish)

    edited = await world.edit(_body(spec=NEW_PATH_SPEC, oauthClientId="wiki-app", oauthClientSecret="rotated"))

    assert edited.status_code == 200, edited.text
    assert finished == [400]
    assert (OLD_TOKEN_URL, "wiki-app", "rotated") not in world.sent, world.sent


async def test_an_edit_that_leaves_out_an_app_saved_for_other_settings_is_refused_and_changes_nothing(
    world: World,
) -> None:
    assert (await world.edit(MOVED)).status_code == 200
    before = dict(world.api.config.values)

    resp = await world.edit(_body())

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The stored OAuth app was saved for other settings of this API action. Enter its client ID and secret again.")
    assert world.api.config.values == before


async def test_a_blank_secret_does_not_keep_a_secret_a_half_finished_save_left_for_other_settings(world: World) -> None:
    await world.stop_after_the_app(MOVED)

    resp = await world.edit(_body(oauthClientId="other-app"))

    assert resp.status_code == 400
    state = await world.start()
    if state is not None:
        await world.finish(state)
    assert not world.app_secret_went_to_old_endpoint(), world.sent


async def test_saving_a_half_finished_save_again_with_a_blank_secret_keeps_its_new_secret(world: World) -> None:
    await world.stop_after_the_app(MOVED)

    resp = await world.edit(_body(base_url="https://wiki.other.test", spec=OTHER_SPEC, oauthClientId="other-app"))

    assert resp.status_code == 200, resp.text
    await world.sign_in()
    assert world.sent == [(NEW_TOKEN_URL, "other-app", "other-secret")]


@pytest.mark.parametrize(("first", "edit"), [
    (_body(**FIRST_APP), _body(spec=NEW_PATH_SPEC, oauthClientId="wiki-app")),
    (_body(**FIRST_APP), _body(spec=OTHER_SPEC, oauthClientId="wiki-app")),
    (_body(spec=RELATIVE_SPEC, **FIRST_APP), _body(base_url="https://wiki.other.test", spec=RELATIVE_SPEC, oauthClientId="wiki-app")),
], ids=["new-token-path", "new-token-host", "relative-token-url-on-a-new-host"])
async def test_an_edit_of_the_token_url_with_a_blank_secret_is_refused_and_changes_nothing(
    world: World, first: dict[str, Any], edit: dict[str, Any],
) -> None:
    assert (await world.edit(first)).status_code == 200
    before = copy.deepcopy(world.api.config.values)

    resp = await world.edit(edit)

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The stored client secret was saved for another token URL. Enter the OAuth app's client secret again.")
    assert world.api.config.values == before


async def test_an_edit_that_leaves_out_an_app_saved_for_the_same_settings_keeps_it(world: World) -> None:
    assert (await world.edit({**_body(), "name": "Wiki 2"})).status_code == 200

    await world.sign_in()

    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "app-secret")]


async def test_two_saves_at_once_send_no_secret_to_another_endpoint(world: World) -> None:
    """One save's OAuth app and the other's action may end up stored together; the next save sets both again."""
    saved: list[int] = []

    async def other_save() -> None:
        saved.append((await world.edit(_body(**FIRST_APP))).status_code)

    world.once_after_write(get_instance_path(world.id), other_save)
    assert (await world.edit(MOVED)).status_code == 200
    assert saved == [200]
    state = await world.start()
    if state is not None:
        await world.finish(state)

    assert not world.app_secret_went_to_old_endpoint(), world.sent
    assert (NEW_TOKEN_URL, "wiki-app", "app-secret") not in world.sent, world.sent
    assert (await world.edit(MOVED)).status_code == 200
    state = await world.start()
    assert state
    assert (await world.finish(state)).status_code == 200


async def test_signing_in_after_a_save_that_stopped_half_way_asks_for_the_settings_to_be_saved(world: World) -> None:
    world.fail_next_write(get_oauth_client_path(world.id))
    assert (await world.edit(MOVED)).status_code == 503

    resp = await world.call("GET", f"/instances/{world.id}/oauth/authorize")

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        "The OAuth app isn't set up for this API action's current settings. Ask an administrator to check and save them.")


# --- what keeps working


async def test_the_oauth_app_is_stored_with_the_settings_it_was_saved_for(world: World) -> None:
    """Pinned: stored OAuth apps are matched against this, so a change to its shape unmatches every one of them."""
    stored = world.api.config.values[get_oauth_client_path(world.id)]

    assert stored["target"] == [*SIGN_IN_TARGET, "/token", ""]


async def test_a_sign_in_is_stored_with_the_settings_it_was_made_for(world: World) -> None:
    await world.sign_in()

    stored = world.api.config.values[get_credentials_path(world.id, MEMBER)]

    assert stored["target"] == SIGN_IN_TARGET


async def test_a_sign_in_stored_before_sign_ins_kept_their_settings_is_still_renewed(world: World) -> None:
    await world.sign_in()
    world.api.config.values[get_credentials_path(world.id, MEMBER)].pop("target", None)
    world.sent.clear()

    await world.renew()

    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "app-secret")]


async def test_a_public_oauth_app_without_a_secret_is_still_renewed(world: World) -> None:
    assert (await world.edit(_body(oauthClientId="public-app"))).status_code == 200
    await world.sign_in()
    world.sent.clear()

    await world.renew()

    assert world.sent == [(OLD_TOKEN_URL, "public-app", None)]


async def test_a_renewal_after_a_new_secret_for_the_same_endpoint_uses_it(world: World) -> None:
    state = await world.start()
    assert state
    assert (await world.finish(state)).status_code == 200
    assert (await world.edit(_body(oauthClientId="wiki-app", oauthClientSecret="rotated"))).status_code == 200
    world.sent.clear()

    await world.renew()

    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "rotated")]
    # The renewal keeps the sign-in's settings, so it is not checked like one stored before they were kept.
    stored = world.api.config.values[get_credentials_path(world.id, MEMBER)]
    assert stored["target"] == SIGN_IN_TARGET


async def test_a_relative_token_url_is_still_renewed_after_a_base_path_edit(world: World) -> None:
    assert (await world.edit(_body(spec=RELATIVE_SPEC, **FIRST_APP))).status_code == 200
    await world.sign_in()
    assert (await world.edit(_body(base_url="https://wiki.acme.test/v2", spec=RELATIVE_SPEC))).status_code == 200
    world.sent.clear()

    await world.renew()

    assert world.sent == [("https://wiki.acme.test/oauth/token", "wiki-app", "app-secret")]


async def test_an_edit_with_a_blank_secret_keeps_the_stored_secret(world: World) -> None:
    assert (await world.edit(_body(oauthClientId="wiki-app"))).status_code == 200
    state = await world.start()
    assert state

    done = await world.finish(state)

    assert done.status_code == 200, done.text
    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "app-secret")]


async def test_a_new_secret_for_the_same_endpoint_saved_during_a_sign_in_is_used(world: World) -> None:
    state = await world.start()
    assert state

    async def save() -> None:
        assert (await world.edit(_body(oauthClientId="wiki-app", oauthClientSecret="rotated"))).status_code == 200

    world.once_before_read(get_oauth_client_path(world.id), save)

    done = await world.finish(state)

    assert done.status_code == 200, done.text
    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "rotated")]


async def test_a_sign_in_after_moving_the_action_and_its_app_uses_the_new_app_at_the_new_endpoint(world: World) -> None:
    assert (await world.edit(MOVED)).status_code == 200
    state = await world.start()
    assert state

    done = await world.finish(state)

    assert done.status_code == 200, done.text
    assert world.sent == [(NEW_TOKEN_URL, "other-app", "other-secret")]


async def test_a_sign_in_after_moving_the_host_without_reentering_the_secret_keeps_the_app(world: World) -> None:
    """The form sends the stored client ID back with a blank secret; the stored secret stays the action's."""
    assert (await world.edit(BASE_MOVED)).status_code == 200
    state = await world.start()
    assert state

    done = await world.finish(state)

    assert done.status_code == 200, done.text
    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "app-secret")]


async def test_an_oauth_app_stored_before_this_change_still_signs_in(world: World) -> None:
    key = get_oauth_client_path(world.id)
    world.api.config.values[key] = {"clientId": "wiki-app", "clientSecret": "app-secret"}
    state = await world.start()
    assert state

    done = await world.finish(state)

    assert done.status_code == 200, done.text
    assert world.sent == [(OLD_TOKEN_URL, "wiki-app", "app-secret")]
