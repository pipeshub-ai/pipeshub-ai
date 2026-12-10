"""An API action's OAuth sign-in is saved only while the action still sends credentials where the sign-in was
started for.

An edit that changes where credentials go (``service.credentials_still_apply`` false) deletes the stored
credentials before the edit is saved (``api_toolsets._save``). These tests check that a sign-in started before
such an edit, or before the action was removed, is refused when it finishes, and that edits which keep the
target leave it alone. The sign-in runs through the real ``start_sign_in`` / ``finish_sign_in`` on a store that
keeps values as JSON, as the real one does, and the credential is read back by the real executor.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.agents.constants.api_toolset_constants import get_oauth_client_path
from app.agents.mcp.models import OAuthTokens
from app.agents.openapi import service
from app.agents.openapi.auth import ApiToolsetAuthError
from app.agents.openapi.models import (
    ApiToolsetInstance,
    AuthScheme,
    AuthType,
    OAuthClient,
)
from app.agents.openapi.store import ApiToolsetStore
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.agents.openapi.test_service import PAGES, _instance

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest

SCHEME = AuthScheme(
    name="sso", type=AuthType.OAUTH2_AUTHORIZATION_CODE,
    authorization_url="https://login.acme.test/authorize", token_url="https://login.acme.test/token",
)
HOST = "https://wiki.acme.test"
OTHER_HOST = "https://wiki.other.test"
REDIRECT = "https://pipeshub.test/api-toolsets/oauth/callback"
CHANGED = "changed or removed during sign-in"


class _JsonConfig(InMemoryConfigService):
    """Keeps values as JSON, as the real config store does."""

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        return await super().set_config(key, json.loads(json.dumps(value)), **kw)


async def _edit(store: ApiToolsetStore, old: ApiToolsetInstance, **fields: object) -> ApiToolsetInstance:
    """``api_toolsets._save``'s order: credentials that no longer apply are deleted, then the edit is saved."""
    new = old.model_copy(update=fields)
    if not service.credentials_still_apply(old, new):
        await store.delete_instance_credentials(old.id)
    await store.save_instance(new)
    return new


def _provider_answers(
    monkeypatch: pytest.MonkeyPatch, during: Callable[[], Awaitable[object]] | None = None,
) -> list[str]:
    """The token endpoint answers the code exchange; returns the token URLs the code was sent to."""
    sent_to: list[str] = []

    async def exchange(token_url: str, *_: object, **__: object) -> OAuthTokens:
        sent_to.append(token_url)
        if during is not None:
            await during()
        return OAuthTokens(access_token="sign-in-token", refresh_token="r1", expires_in=3600)

    monkeypatch.setattr(service, "exchange_code_for_token", exchange)
    return sent_to


async def _sent_by_executor(store: ApiToolsetStore) -> tuple[str, str | None]:
    """Where the action's next call goes and the Authorization header it carries."""
    instance = await store.get_instance("o1", "i1")
    assert instance is not None
    seen: list[httpx.Request] = []

    def api(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    try:
        executor = await service.build_executor(store, instance, "u1", transport=httpx.MockTransport(api))
    except ApiToolsetAuthError:  # not connected: nothing is sent
        return instance.base_url, None
    await executor.call(PAGES, {})
    return f"{seen[0].url.scheme}://{seen[0].url.host}", seen[0].headers.get("Authorization")


async def _world() -> tuple[ApiToolsetStore, ApiToolsetInstance, str]:
    store = ApiToolsetStore(_JsonConfig())
    instance = _instance(SCHEME)
    await store.save_instance(instance)
    await store.save_oauth_client("i1", OAuthClient(client_id="app", client_secret="app-secret"))
    url = await service.start_sign_in(store, instance, user_id="u1", redirect_uri=REDIRECT)
    return store, instance, parse_qs(urlparse(url).query)["state"][0]


async def _without_target(store: ApiToolsetStore, state: str) -> None:
    """The sign-in state as a server without the target check stored it."""
    record = await store.get_sign_in_state(state)
    assert record is not None
    record.pop("target", None)
    await store.save_sign_in_state(state, record)


async def _refused(store: ApiToolsetStore, state: str) -> str:
    """What ``finish_sign_in`` refused with; "" when it saved the sign-in."""
    try:
        await service.finish_sign_in(
            store, state=state, code="code-1", user_id="u1", org_id="o1", redirect_uri=REDIRECT)
    except service.ApiToolsetError as e:
        return str(e)
    return ""


# --- not saved


async def test_a_sign_in_whose_code_exchange_spans_a_host_change_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    store, instance, state = await _world()
    _provider_answers(monkeypatch, during=lambda: _edit(store, instance, base_url=OTHER_HOST))

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert await _sent_by_executor(store) == (OTHER_HOST, None), refused


async def test_a_sign_in_finished_after_a_host_change_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """The code is not exchanged at all."""
    store, instance, state = await _world()
    await _edit(store, instance, base_url=OTHER_HOST)
    exchanged_at = _provider_answers(monkeypatch)

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert exchanged_at == []
    assert await _sent_by_executor(store) == (OTHER_HOST, None), refused


async def test_a_sign_in_finished_after_its_token_url_moved_to_another_host_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edited token endpoint gets neither the code nor the app's secret."""
    store, instance, state = await _world()
    await _edit(store, instance, auth_scheme=SCHEME.model_copy(update={"token_url": "https://login.other.test/token"}))
    exchanged_at = _provider_answers(monkeypatch)

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert exchanged_at == []
    assert await store.get_credentials("i1", "u1") is None


async def test_a_sign_in_finished_after_the_action_switched_to_another_auth_scheme_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another scheme of the same type with the same URLs: the credential belongs to the scheme it was given for."""
    store, instance, state = await _world()
    await _edit(store, instance, auth_scheme=SCHEME.model_copy(update={"name": "sso-v2"}))
    exchanged_at = _provider_answers(monkeypatch)

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert exchanged_at == []
    assert await store.get_credentials("i1", "u1") is None


async def test_a_sign_in_whose_action_is_removed_during_the_code_exchange_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, state = await _world()
    _provider_answers(monkeypatch, during=lambda: store.delete_instance("i1"))

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert await store.get_credentials("i1", "u1") is None


async def test_a_sign_in_finished_after_the_oauth_app_was_removed_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A removal stopped part-way: the action's OAuth app is gone, its record is not."""
    store, _, state = await _world()
    await store._config.delete_config(get_oauth_client_path("i1"))
    exchanged_at = _provider_answers(monkeypatch)

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert exchanged_at == []


async def test_a_sign_in_state_without_a_target_is_held_to_the_action_read_before_the_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, instance, state = await _world()
    await _without_target(store, state)
    _provider_answers(monkeypatch, during=lambda: _edit(store, instance, base_url=OTHER_HOST))

    refused = await _refused(store, state)

    assert CHANGED in refused
    assert await _sent_by_executor(store) == (OTHER_HOST, None), refused


# --- saved


async def test_a_sign_in_with_no_change_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    store, _, state = await _world()
    exchanged_at = _provider_answers(monkeypatch)

    assert await _refused(store, state) == ""

    assert exchanged_at == ["https://login.acme.test/token"]
    assert await _sent_by_executor(store) == (HOST, "Bearer sign-in-token")


async def test_a_rename_during_the_code_exchange_keeps_the_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    store, instance, state = await _world()
    _provider_answers(monkeypatch, during=lambda: _edit(store, instance, name="Wiki (renamed)"))

    assert await _refused(store, state) == ""

    assert await _sent_by_executor(store) == (HOST, "Bearer sign-in-token")


async def test_a_sign_in_state_without_a_target_and_no_change_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    store, _, state = await _world()
    await _without_target(store, state)
    _provider_answers(monkeypatch)

    assert await _refused(store, state) == ""

    assert await _sent_by_executor(store) == (HOST, "Bearer sign-in-token")
