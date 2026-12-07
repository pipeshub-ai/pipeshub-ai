"""A user's own stored toolset credentials are listed masked, and saving the masked form keeps them."""

import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes.toolsets import (
    _get_user_auth_path,
    authenticate_toolset_instance,
    get_my_toolsets,
    update_toolset_credentials,
)
from app.config.redaction import REDACTED_PLACEHOLDER
from tests.support.bound_org import bind_test_org
from tests.support.in_memory_config import InMemoryConfigService

INSTANCE = {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN", "instanceName": "J"}
JIRA_META = {
    "config": {"auth": {"schemas": {"API_TOKEN": {"fields": [
        {"name": "baseUrl", "fieldType": "URL"},
        {"name": "email", "fieldType": "TEXT"},
        {"name": "apiToken", "fieldType": "PASSWORD", "isSecret": True},
    ]}}}},
}
STORED = {"apiToken": "user-secret-token", "baseUrl": "https://acme.atlassian.net", "email": "a@acme.example"}
USER = {"user_id": "u1", "org_id": "o1"}


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("o1")


def _request(body: dict | None = None) -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.headers = {"authorization": "Bearer t"}
    req.body = AsyncMock(return_value=json.dumps(body or {}).encode())
    req.app.state.toolset_registry = MagicMock()
    req.app.state.toolset_registry.get_toolset_metadata.return_value = JIRA_META
    return req


def _store() -> InMemoryConfigService:
    cs = InMemoryConfigService()
    cs.values[_get_user_auth_path("i1", "u1")] = {"isAuthenticated": True, "authType": "API_TOKEN", "auth": dict(STORED)}
    return cs


def _saved_auth(cs: InMemoryConfigService) -> dict:
    return cs.values[_get_user_auth_path("i1", "u1")]["auth"]


@pytest.mark.asyncio
async def test_my_toolsets_never_returns_the_stored_secret() -> None:
    cs = _store()
    with patch("app.api.routes.toolsets._get_user_context", return_value=USER), \
         patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[INSTANCE]):
        result = await get_my_toolsets(
            _request(), search=None, page=1, limit=20, include_registry=False, toolset_type=None,
            auth_status=None, scope="org", config_service=cs,
        )
    entry = result["toolsets"][0]
    assert entry["isAuthenticated"] is True
    assert entry["auth"] == {
        "apiToken": REDACTED_PLACEHOLDER, "baseUrl": STORED["baseUrl"], "email": STORED["email"],
    }
    assert "user-secret-token" not in json.dumps(result)


async def _update(cs: InMemoryConfigService, body: dict) -> None:
    with patch("app.api.routes.toolsets._get_user_context", return_value=USER), \
         patch("app.api.routes.toolsets._instance_for_credential_update", new_callable=AsyncMock, return_value=INSTANCE):
        await update_toolset_credentials("i1", _request(body), config_service=cs)


@pytest.mark.asyncio
async def test_saving_the_masked_form_back_keeps_the_stored_token() -> None:
    cs = _store()
    await _update(cs, {"auth": {**STORED, "apiToken": REDACTED_PLACEHOLDER, "email": "b@acme.example"}})
    assert _saved_auth(cs) == {**STORED, "email": "b@acme.example"}


@pytest.mark.asyncio
async def test_a_typed_token_replaces_the_stored_one() -> None:
    cs = _store()
    await _update(cs, {"auth": {**STORED, "apiToken": "new-token"}})
    assert _saved_auth(cs)["apiToken"] == "new-token"


@pytest.mark.asyncio
async def test_a_new_site_beside_the_masked_token_is_refused() -> None:
    cs = _store()
    with pytest.raises(HTTPException) as exc:
        await _update(cs, {"auth": {**STORED, "apiToken": REDACTED_PLACEHOLDER, "baseUrl": "https://evil.example"}})
    assert exc.value.status_code == 400
    assert _saved_auth(cs) == STORED


@pytest.mark.asyncio
async def test_first_authentication_refuses_the_mask_as_a_token() -> None:
    cs = InMemoryConfigService()
    with patch("app.api.routes.toolsets._get_user_context", return_value=USER), \
         patch("app.api.routes.toolsets._find_instance", new_callable=AsyncMock, return_value=INSTANCE):
        with pytest.raises(HTTPException) as exc:
            await authenticate_toolset_instance(
                "i1", _request({"auth": {**STORED, "apiToken": REDACTED_PLACEHOLDER}}), config_service=cs,
            )
    assert exc.value.status_code == 400
    assert _get_user_auth_path("i1", "u1") not in cs.values


@pytest.mark.asyncio
async def test_a_save_that_leaves_the_site_out_beside_the_masked_token_is_refused() -> None:
    cs = _store()
    with pytest.raises(HTTPException) as exc:
        await _update(cs, {"auth": {"apiToken": REDACTED_PLACEHOLDER, "email": STORED["email"]}})
    assert exc.value.status_code == 400
    assert _saved_auth(cs) == STORED


@pytest.mark.asyncio
async def test_authentication_with_auth_that_is_not_an_object_is_a_400() -> None:
    with patch("app.api.routes.toolsets._get_user_context", return_value=USER), \
         patch("app.api.routes.toolsets._find_instance", new_callable=AsyncMock, return_value=INSTANCE):
        with pytest.raises(HTTPException) as exc:
            await authenticate_toolset_instance("i1", _request({"auth": ["token"]}), config_service=InMemoryConfigService())
    assert exc.value.status_code == 400


@pytest.mark.parametrize(("stored", "incoming"), [
    # An IPv6 literal with a port and a different literal ending in the same digits.
    ("https://[2001:db8::1]:8443/api", "https://[2001:db8::1:8443]/api"),
    # Path parameters can route a request elsewhere.
    ("https://example.test/app;tenant=one", "https://example.test/app;tenant=two"),
])
def test_these_addresses_count_as_a_different_destination(stored: str, incoming: str) -> None:
    from app.utils.oauth_config import destination_changed

    assert destination_changed(incoming, stored) is True
    assert destination_changed(stored, stored) is False
