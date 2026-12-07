"""Vendor grant revoke on connector delete and disconnect (RFC 7009)."""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base.token_service import oauth_revoke
from app.connectors.core.base.token_service.oauth_revoke import (
    revoke_connector_grant,
    revoke_user_connection_grant,
)
from app.connectors.core.base.token_service.oauth_service import (
    OAuthConfig,
    OAuthProvider,
)
from app.connectors.core.base.user_access import (
    METHOD_OAUTH,
    METHOD_TOKEN,
    UserConnection,
)
from app.connectors.core.registry import oauth_config_registry
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

TOKEN = "rt-secret-value-123"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc) -> None:
        return None


class _Session:
    closed = False

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status, self.error, self.calls = status, error, []

    def post(self, url, **kwargs) -> _Response:
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return _Response(self.status)

    async def close(self) -> None:
        self.closed = True


def _provider(session: _Session, *, auth_method: str = "client_secret_post", revocation_url: str | None = REVOKE_URL) -> OAuthProvider:
    config = OAuthConfig(
        client_id="cid", client_secret="sec", redirect_uri="r", authorize_url="https://a/auth",
        token_url="https://oauth2.googleapis.com/token", token_endpoint_auth_method=auth_method,
        revocation_url=revocation_url,
    )
    provider = OAuthProvider(config, AsyncMock(), "/services/connectors/c1/config")
    provider._session = session
    return provider


class Config:
    def __init__(self, kv: dict[str, object]) -> None:
        self.kv = kv

    async def get_config(self, key, default=None, **_kw) -> object:
        return self.kv.get(key, default)

    async def list_keys_in_directory(self, directory) -> list[str]:
        return [k for k in self.kv if k.startswith(directory)]


def _auth(client_id: str = "cid") -> dict[str, str]:
    return {
        "connectorType": "Drive", "clientId": client_id, "clientSecret": "sec",
        "authorizeUrl": "https://a/auth", "tokenUrl": "https://oauth2.googleapis.com/token", "redirectUri": "r",
    }


def _config(**extra: object) -> Config:
    kv: dict[str, object] = {
        "/services/connectors/c1/config": {"auth": _auth(), "credentials": {"refresh_token": TOKEN, "access_token": "at"}},
    }
    kv.update(extra)
    return Config(kv)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    registered = SimpleNamespace(revocation_url=REVOKE_URL)
    fake = SimpleNamespace(get_config=lambda _name: registered)
    monkeypatch.setattr(oauth_config_registry, "get_oauth_config_registry", lambda: fake)
    return registered


@pytest.fixture
def revoke(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(OAuthProvider, "revoke_at_vendor", mock)
    return mock


class TestRevokeAtVendor:
    async def test_revoke_posts_rfc7009_form_with_client_auth(self) -> None:
        session = _Session()
        assert await _provider(session).revoke_at_vendor(TOKEN, "refresh_token") is True
        url, kwargs = session.calls[0]
        assert url == REVOKE_URL
        assert kwargs["data"] == {"token": TOKEN, "token_type_hint": "refresh_token", "client_id": "cid", "client_secret": "sec"}

        session = _Session()
        assert await _provider(session, auth_method="client_secret_basic").revoke_at_vendor(TOKEN, "refresh_token") is True
        _, kwargs = session.calls[0]
        assert kwargs["data"] == {"token": TOKEN, "token_type_hint": "refresh_token"}
        assert kwargs["headers"]["Authorization"] == "Basic " + base64.b64encode(b"cid:sec").decode()

    async def test_revoke_returns_false_on_error_and_never_raises(self) -> None:
        assert await _provider(_Session(status=400)).revoke_at_vendor(TOKEN, "refresh_token") is False
        assert await _provider(_Session(error=RuntimeError(TOKEN))).revoke_at_vendor(TOKEN, "refresh_token") is False

    async def test_no_url_posts_nothing(self) -> None:
        session = _Session()
        assert await _provider(session, revocation_url=None).revoke_at_vendor(TOKEN, "refresh_token") is False
        assert session.calls == []


class TestRevokeConnectorGrant:
    async def test_revokes_refresh_token_first(self, registry, revoke) -> None:
        await revoke_connector_grant(_config(), "c1", logging.getLogger("t"))
        revoke.assert_awaited_once_with(TOKEN, "refresh_token")

    async def test_relative_url_is_on_the_token_host(self, registry) -> None:
        registry.revocation_url = "/services/oauth2/revoke"
        assert oauth_revoke._revocation_url("Salesforce", "https://acme.my.salesforce.com/services/oauth2/token") == (
            "https://acme.my.salesforce.com/services/oauth2/revoke"
        )

    async def test_revoke_skipped_without_revocation_url(self, registry, revoke, caplog) -> None:
        registry.revocation_url = None
        with caplog.at_level(logging.INFO):
            await revoke_connector_grant(_config(), "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()
        assert "outcome=no_endpoint" in caplog.text

    async def test_revoke_skipped_when_disabled(self, registry, revoke) -> None:
        config = _config(**{PLATFORM_SETTINGS_KEY: {"dataRetention": {"vendorRevoke": {"enabled": False}}}})
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()

    async def test_revoke_skipped_when_grant_shared_with_live_connector(self, registry, revoke, caplog) -> None:
        config = _config(**{"/services/connectors/c2/config": {"auth": _auth()}})
        with caplog.at_level(logging.INFO):
            await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()
        assert "outcome=skipped_shared" in caplog.text

    async def test_other_client_is_not_shared(self, registry, revoke) -> None:
        config = _config(**{"/services/connectors/c2/config": {"auth": _auth("other")}})
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_awaited_once()

    async def test_connector_of_another_type_on_the_same_client_is_shared(self, registry, revoke) -> None:
        config = _config(**{"/services/connectors/c2/config": {"auth": {**_auth(), "connectorType": "Gmail"}}})
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()

    async def test_oauth_apps_are_compared_by_their_client_id(self, registry, revoke) -> None:
        # Two OAuth apps, of two connector types, holding the same client.
        config = _config(**{
            "/services/oauth/gmail": [{"_id": "app-g", "config": {"clientId": "cid"}}],
            "/services/connectors/c2/config": {"auth": {"connectorType": "Gmail", "oauthConfigId": "app-g"}},
        })
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()

    async def test_other_oauth_app_with_another_client_is_not_shared(self, registry, revoke) -> None:
        config = _config(**{
            "/services/oauth/gmail": [{"_id": "app-g", "config": {"clientId": "other"}}],
            "/services/connectors/c2/config": {"auth": {"connectorType": "Gmail", "oauthConfigId": "app-g"}},
        })
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_awaited_once()

    @pytest.mark.parametrize(("key", "value"), [
        ("/services/oauths/toolsets/gmail", [{"_id": "t1", "config": {"clientId": "cid"}}]),
        ("/services/toolset-user-instances/o1/u1/i1", {"auth": {"clientId": "cid"}}),
    ], ids=["toolset_app", "personal_toolset"])
    async def test_toolset_on_the_same_client_is_shared(self, registry, revoke, key, value) -> None:
        await revoke_connector_grant(_config(**{key: value}), "c1", logging.getLogger("t"))
        revoke.assert_not_awaited()

    async def test_own_key_with_a_store_prefix_is_not_another_connector(self, registry, revoke) -> None:
        config = _config()
        listed = Config.list_keys_in_directory

        async def prefixed(self, directory) -> list[str]:
            return [f"o1{k}" for k in await listed(self, directory)]

        config.list_keys_in_directory = prefixed.__get__(config)
        config.kv["o1/services/connectors/c1/config"] = config.kv["/services/connectors/c1/config"]
        await revoke_connector_grant(config, "c1", logging.getLogger("t"))
        revoke.assert_awaited_once()

    async def test_token_never_logged(self, registry, monkeypatch, caplog) -> None:
        session = _Session(error=RuntimeError(f"boom {TOKEN}"))
        monkeypatch.setattr(OAuthProvider, "session", property(lambda _self: _ready(session)))
        with caplog.at_level(logging.DEBUG):
            await revoke_connector_grant(_config(), "c1", logging.getLogger("t"))
        assert session.calls
        assert "outcome=failed" in caplog.text
        assert TOKEN not in caplog.text


async def _ready(session: _Session) -> _Session:
    return session


class TestRevokeUserConnectionGrant:
    def _connection(self, method: str) -> UserConnection:
        return UserConnection(user_id="u1", email="a@x", token="at", source_user_id="s1", source_email="a@x",
                              refresh_token=TOKEN, method=method)

    async def test_oauth_connection_revokes_its_refresh_token(self, registry, revoke) -> None:
        await revoke_user_connection_grant(_config(), "c1", self._connection(METHOD_OAUTH), logging.getLogger("t"))
        revoke.assert_awaited_once_with(TOKEN, "refresh_token")

    async def test_pasted_token_is_not_revoked(self, registry, revoke) -> None:
        await revoke_user_connection_grant(_config(), "c1", self._connection(METHOD_TOKEN), logging.getLogger("t"))
        revoke.assert_not_awaited()
