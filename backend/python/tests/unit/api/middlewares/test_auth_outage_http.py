"""An outage while a request is authenticated answers 503 + Retry-After, never a 401 or a bare 500, and the auth wrappers
hand the gate's answer on with its headers (docs/logging.md, "Auth refusals").

Every case goes through the real app object of the connectors service (``app.connectors_main.app``, its
``authenticate_requests`` wrapper), of the Knowledge Hub read service (``app.kh_read_main.app``, the same wrapper) and of the query service (``app.query_main.app``, its ``AuthenticateRequests`` wrapper),
plus one ``Depends(authMiddleware)`` app (the shape parsing and extraction use), with the real request logging, gate,
caller-role cache and ``ConfigurationService``. Only the edges are faked: the key-value store under ``ConfigurationService``
(``EncryptedKeyValueStore.get_key``'s contract: a failure is ``None`` unless ``raise_on_error=True``) and Node's
``GET /api/v1/users/me/role``. The probe path has no route, so a request that passes auth answers the router's 404.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares import auth, caller_role
from app.api.middlewares.request_log import install_request_logging
from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.constants.service import config_node_constants
from app.utils.encryption.encryption_service import DecryptionError
from app.utils.user_messages import DATABASE_UNREACHABLE

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET_KEYS = config_node_constants.SECRET_KEYS.value
REPLAY_STATE_KEY = auth.REPLAY_STATE_KEY
JWT_SECRET = "outage-regular-secret-0123456789abcdef"
SCOPED_SECRET = "outage-scoped-secret-0123456789abcdef"
PROBE = "/api/v1/auth-outage-probe"
PASSED = 404
UNCONFIRMED = "We couldn't confirm your sign-in just now. Please try again in a few seconds."
STORE_TEXT = "redis-outage.internal:6379 refused"  # driver text that must stay off every log line
# Exception types, built fresh in each test: the gate stamps the one it handles (hidden text), so a shared instance
# would already be stamped when a later case raises it, and that case would no longer test the stamp.
OUTAGES = [(ConnectionError, "unavailable"), (TimeoutError, "timeout")]
OUTAGE_IDS = ["refused", "timeout"]


# A settings store that cannot be reached is a 503 that says so (and Retry-After), not a generic database message.
CONFIG_STORE_DOWN = ConfigStoreUnavailable("", read=True).detail


class Store:
    """The store ``ConfigurationService`` reads through, with ``EncryptedKeyValueStore.get_key``'s failure contract."""

    def __init__(self) -> None:
        self.error: BaseException | None = None
        self.undecodable = False
        self.stored: dict | None = {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
        self.reads = 0

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> object:
        self.reads += 1
        if self.error is not None:
            if raise_on_error:
                raise self.error
            return None
        if key == REPLAY_STATE_KEY:  # Node's record that its session-end records are complete: its answers may be reused
            return {"state": "done", "at": 1, "instance": "node-1"}
        if key != SECRET_KEYS:
            return None
        if self.undecodable:  # the value came back and could not be decrypted (SECRET_KEY differs from Node's)
            if raise_on_error:
                raise DecryptionError("Decryption failed")
            return None
        return self.stored


class Node:
    """``GET /api/v1/users/me/role`` as Node answers it."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.calls = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.mode == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if self.mode == "401":
            return httpx.Response(401, json={"error": {"message": "Invalid token"}})
        if self.mode == "503":
            return httpx.Response(503, json={"error": {"message": "busy"}}, headers={"Retry-After": "5"})
        return httpx.Response(200, json={"role": "member"})


def _token(**claims: object) -> str:
    now = int(time.time())
    payload = {"userId": "u-1", "orgId": "o-1", "role": "member", "iat": now, "sst": now * 1000, "exp": now + 3600}
    return jwt.encode({**payload, **claims}, JWT_SECRET, algorithm="HS256")


def _oauth() -> str:
    return _token(tokenType="oauth", scope="kb:read", client_id="client-1")


def _service_token() -> str:
    return jwt.encode({"scopes": ["fetch:config"], "orgId": "o-1", "exp": int(time.time()) + 60}, SCOPED_SECRET)


def _foreign() -> str:
    return jwt.encode({"userId": "u-1", "exp": int(time.time()) + 60}, "another-secret-0123456789abcdef")


def _config_service(store: Store) -> ConfigurationService:
    with patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(logger=logging.getLogger("auth-outage.config"), key_value_store=store)


def _container(config_service: ConfigurationService) -> SimpleNamespace:
    return SimpleNamespace(logger=lambda: logging.getLogger("auth-outage.auth"), config_service=lambda: config_service)


def _service_app(name: str) -> FastAPI:
    if name == "connectors":
        import app.connectors_main as module
    elif name == "kh_read":
        import app.kh_read_main as module
    else:
        import app.query_main as module
    return module.app


@pytest.fixture(params=["connectors", "kh_read", "query"])
def service(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
            caplog: pytest.LogCaptureFixture) -> Iterator[SimpleNamespace]:
    store, node = Store(), Node()
    app = _service_app(request.param)
    monkeypatch.setattr(app, "container", _container(_config_service(store)), raising=False)
    real = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        return real(transport=httpx.MockTransport(node.handle), **kwargs)

    monkeypatch.setattr(caller_role, "httpx", SimpleNamespace(
        AsyncClient=client, HTTPError=httpx.HTTPError, create_ssl_context=httpx.create_ssl_context,
    ))
    auth._session_checks.clear()
    caplog.set_level(logging.DEBUG, logger="app.api.middlewares.request_log")
    yield SimpleNamespace(store=store, node=node, http=TestClient(app, raise_server_exceptions=False))
    auth._session_checks.clear()


@pytest.fixture
def depends_app(caplog: pytest.LogCaptureFixture) -> SimpleNamespace:
    """Parsing and extraction guard their routes with ``Depends(authMiddleware)``: FastAPI's own handler answers."""
    store = Store()
    app = FastAPI()
    app.container = _container(_config_service(store))
    install_request_logging(app)

    @app.get(PROBE, dependencies=[Depends(auth.authMiddleware)])
    async def probe() -> dict:
        return {"ok": True}

    caplog.set_level(logging.DEBUG, logger="app.api.middlewares.request_log")
    return SimpleNamespace(store=store, http=TestClient(app, raise_server_exceptions=False))


def _get(client: SimpleNamespace, token: str | None) -> httpx.Response:
    return client.http.get(PROBE, headers={"Authorization": f"Bearer {token}"} if token else {})


def _assert_retry_later(response: httpx.Response, detail: str) -> None:
    assert (response.status_code, response.headers.get("retry-after"), response.json()) == (503, "5", {"detail": detail})


def _end_line(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    (record,) = [r for r in caplog.records if r.getMessage() == "http.request.end"]
    return record


def _assert_logged_as_retry_later(caplog: pytest.LogCaptureFixture, error_class: str = "unavailable") -> None:
    line = _end_line(caplog)
    assert (line.status, line.error_class, line.levelno) == (503, error_class, logging.WARNING)
    assert not [r for r in caplog.records if r.name == "auth-outage.auth" and r.levelno >= logging.ERROR]
    assert not [r for r in caplog.records if STORE_TEXT in f"{r.getMessage()} {r.__dict__}"]


# --- the secret read on a cold cache --------------------------------------------------------------------------------


@pytest.mark.parametrize(("outage", "error_class"), OUTAGES, ids=OUTAGE_IDS)
def test_a_store_outage_on_the_secret_read_answers_503_with_retry_after(service, caplog, outage, error_class) -> None:
    del error_class  # the configuration service answers either outage as one: the settings store is unavailable
    service.store.error = outage(STORE_TEXT)
    _assert_retry_later(_get(service, _token()), CONFIG_STORE_DOWN)
    _assert_logged_as_retry_later(caplog, "unavailable")


def test_a_store_outage_on_the_secret_read_answers_503_for_a_service_token(service) -> None:
    """Internal callers (indexing, Node) use service tokens: the secret read comes first for them too."""
    service.store.error = ConnectionError(STORE_TEXT)
    _assert_retry_later(_get(service, _service_token()), CONFIG_STORE_DOWN)


def test_secrets_really_missing_stay_500(service) -> None:
    service.store.stored = None
    response = _get(service, _token())
    assert (response.status_code, response.json()) == (500, {"detail": "Authentication configuration error"})
    assert "retry-after" not in response.headers


def test_an_undecodable_secret_value_stays_500_not_401_or_503(service) -> None:
    service.store.undecodable = True
    response = _get(service, _token())
    assert (response.status_code, response.json()) == (500, {"detail": "Authentication configuration error"})
    assert "retry-after" not in response.headers


def test_a_warm_secret_cache_keeps_answering_during_a_store_outage(service) -> None:
    """A service token skips Node's role check, whose own secret read would otherwise warm the cache for the gate."""
    bearer = _service_token()
    assert _get(service, bearer).status_code == PASSED
    service.store.error = ConnectionError(STORE_TEXT)
    reads = service.store.reads
    assert _get(service, bearer).status_code == PASSED
    assert service.store.reads == reads


def test_a_session_during_a_store_outage_answers_503_with_retry_after(service) -> None:
    """A session token also needs the session-ended record, read on every request: when the store cannot answer, the
    session cannot be confirmed, so the answer is retry later, not a pass from the warm secret cache."""
    bearer = _token()
    assert _get(service, bearer).status_code == PASSED
    service.store.error = ConnectionError(STORE_TEXT)
    _assert_retry_later(_get(service, bearer), UNCONFIRMED)


# --- the wrappers keep the gate's headers ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["down", "503"])
def test_node_unable_to_confirm_a_session_answers_503_with_retry_after(service, mode) -> None:
    service.node.mode = mode
    _assert_retry_later(_get(service, _token()), UNCONFIRMED)


def test_node_unreachable_for_an_oauth_token_answers_503_with_retry_after(service) -> None:
    service.node.mode = "down"
    _assert_retry_later(_get(service, _oauth()), UNCONFIRMED)


def test_a_token_signed_with_another_key_is_401_with_www_authenticate(service) -> None:
    response = _get(service, _foreign())
    assert (response.status_code, response.json()) == (401, {"detail": "Could not validate credentials"})
    assert response.headers.get("www-authenticate") == "Bearer"
    assert "retry-after" not in response.headers


def test_an_expired_token_is_401(service) -> None:
    assert _get(service, jwt.encode({"userId": "u-1", "exp": int(time.time()) - 60}, JWT_SECRET)).status_code == 401


def test_no_token_is_401(service) -> None:
    response = _get(service, None)
    assert (response.status_code, response.json()) == (401, {"detail": "Authorization header is missing"})


def test_node_refusing_the_session_is_401(service) -> None:
    service.node.mode = "401"
    response = _get(service, _token())
    assert (response.status_code, response.json()["detail"]) == (401, "Your session has ended. Please sign in again.")
    assert "retry-after" not in response.headers


# --- authMiddleware's catch-all -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("outage", "error_class"), OUTAGES, ids=OUTAGE_IDS)
def test_an_outage_raised_by_the_role_lookup_answers_503(service, caplog, monkeypatch, outage, error_class) -> None:
    async def lookup(request: object, config_service: object) -> None:
        raise outage(STORE_TEXT)

    monkeypatch.setattr(auth, "fetch_caller_role", lookup)
    _assert_retry_later(_get(service, _token()), DATABASE_UNREACHABLE)
    _assert_logged_as_retry_later(caplog, error_class)


def test_a_bug_in_the_role_lookup_is_not_a_503(service, monkeypatch) -> None:
    async def lookup(request: object, config_service: object) -> None:
        raise KeyError("role")

    monkeypatch.setattr(auth, "fetch_caller_role", lookup)
    response = _get(service, _token())
    assert response.status_code != 503 and "retry-after" not in response.headers


# --- the caller-role cache on an outage -----------------------------------------------------------------------------


def test_node_unreachable_is_not_cached(service) -> None:
    service.node.mode = "down"
    token = _token()
    assert _get(service, token).status_code == 503
    service.node.mode = "ok"
    assert _get(service, token).status_code == PASSED
    assert service.node.calls == 2


def test_a_node_401_for_an_oauth_token_is_not_cached(service) -> None:
    service.node.mode = "401"
    token = _oauth()
    assert _get(service, token).status_code == 401
    service.node.mode = "ok"
    assert _get(service, token).status_code == PASSED
    assert service.node.calls == 2


def test_a_node_401_for_a_session_is_cached_for_the_ttl(service) -> None:
    """Why Node must never answer a session check 401 for an outage: the refusal is kept for SESSION_CHECK_CACHE_SECONDS."""
    service.node.mode = "401"
    token = _token()
    assert _get(service, token).status_code == 401
    service.node.mode = "ok"
    assert _get(service, token).status_code == 401
    assert service.node.calls == 1


# --- the Depends(authMiddleware) path (parsing, extraction) ---------------------------------------------------------


def test_depends_path_a_store_outage_is_one_503(depends_app, caplog) -> None:
    depends_app.store.error = ConnectionError(STORE_TEXT)
    _assert_retry_later(_get(depends_app, _token()), CONFIG_STORE_DOWN)
    _assert_logged_as_retry_later(caplog)


def test_depends_path_an_undecodable_secret_stays_500(depends_app) -> None:
    depends_app.store.undecodable = True
    response = _get(depends_app, _token())
    assert (response.status_code, response.json()) == (500, {"detail": "Authentication configuration error"})
    assert "retry-after" not in response.headers


def test_depends_path_a_refusal_keeps_www_authenticate(depends_app) -> None:
    response = _get(depends_app, _foreign())
    assert (response.status_code, response.headers.get("www-authenticate")) == (401, "Bearer")
