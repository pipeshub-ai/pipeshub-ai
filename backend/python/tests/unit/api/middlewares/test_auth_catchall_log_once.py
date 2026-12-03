"""The auth gate logs a failure it did not expect once, without the exception's text (docs/logging.md, "Failures" and
"HTTP requests (Python)").

``isJwtTokenValid`` and ``authMiddleware`` turn any exception they did not expect into a 401 ``auth_error``. That failure
reaches the logs once, as ``auth.unexpected_error`` at ERROR with its type and frames, never with its text: whatever raised
it (a claim, a forwarded header, a store's answer) decides what the text holds. The 500 ``auth_config`` for a secret read
that failed keeps the store's text off its line the same way.

Every case goes through the real connectors and query apps (their auth wrappers and request line), and the catch-all cases
also through a ``Depends(authMiddleware)`` app with no request line, the shape parsing and extraction use. The config read and
Node's role lookup (behind a mock transport) are faked, and the catch-all cases make one function under the gate raise.
"""

from __future__ import annotations

import logging
import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares import auth, caller_role
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_not_logged, failure_line

if TYPE_CHECKING:
    from collections.abc import Iterator

JWT_SECRET = "catchall-regular-secret-0123456789abcdef"
SCOPED_SECRET = "catchall-scoped-secret-0123456789abcdef"
SECRETS = {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
PROBE = "/api/v1/auth-catchall-probe"
GATE_LOGGER = "am12.auth"
EVENT = "auth.unexpected_error"
BEARER = {"www-authenticate": "Bearer"}
# Stands in for whatever text the failing call put in its exception: it must not reach any line.
SEED = "seeded-sensitive-7Qx9-value"


class _Config:
    """``ConfigurationService.get_config``: answers ``answer``, or raises it when it is an exception."""

    answer: object = SECRETS

    async def get_config(self, key: str, **kwargs: object) -> object:
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class _LooksLikeAnUpstreamAnswer(Exception):
    status_code = 404


def _token(ttl_seconds: int = 3600) -> str:
    now = int(time.time())
    claims = {"userId": "u-1", "orgId": "o-1", "role": "member", "iat": now, "exp": now + ttl_seconds}
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256")


def _app(name: str) -> FastAPI:
    if name == "connectors":
        import app.connectors_main as module
    elif name == "query":
        import app.query_main as module
    else:  # parsing and extraction: the route depends on authMiddleware, FastAPI's handler answers, no request line
        app = FastAPI()

        @app.get(PROBE, dependencies=[Depends(auth.authMiddleware)])
        async def probe() -> dict:
            return {"ok": True}

        return app
    return module.app


@pytest.fixture(params=["connectors", "query", "depends"])
def service(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
            caplog: pytest.LogCaptureFixture) -> Iterator[SimpleNamespace]:
    app = _app(request.param)
    config = _Config()
    container = SimpleNamespace(logger=lambda: logging.getLogger(GATE_LOGGER), config_service=lambda: config)
    monkeypatch.setattr(app, "container", container, raising=False)
    real = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        return real(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"role": "member"})), **kwargs)

    monkeypatch.setattr(caller_role, "httpx", SimpleNamespace(
        AsyncClient=client, HTTPError=httpx.HTTPError, create_ssl_context=httpx.create_ssl_context,
    ))
    auth._session_checks.clear()
    caplog.set_level(logging.DEBUG)
    yield SimpleNamespace(name=request.param, config=config, http=TestClient(app, raise_server_exceptions=False))
    auth._session_checks.clear()


def _get(service: SimpleNamespace, token: str | None = None, **headers: str | bytes) -> httpx.Response:
    return service.http.get(PROBE, headers={"Authorization": f"Bearer {token or _token()}", **headers})


def _request_lines(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [r for r in records if r.getMessage() == "http.request.end"]


def _assert_logged_once_without_text(
    response: httpx.Response, records: list[logging.LogRecord], service: SimpleNamespace, catch_all: str, error_type: str,
    detail: str, *values: str,
) -> None:
    assert (response.status_code, response.json(), response.headers.get("www-authenticate")) == (
        401, {"detail": detail}, BEARER["www-authenticate"],
    )
    fields = failure_line(records, EVENT, "internal", logging.ERROR, *values, handler=catch_all)
    assert fields["error_type"] == error_type
    (line,) = [r for r in records if r.getMessage() == EVENT]
    assert line.name == GATE_LOGGER
    # The frames stay, so the line still says where it failed; each exception reads as its type only.
    assert f"{error_type}: <message omitted>" in line.exc_text
    assert catch_all in line.exc_text
    assert [r.getMessage() for r in records if r.levelno >= logging.ERROR] == [EVENT]
    if service.name != "depends":
        (end,) = _request_lines(records)
        assert (end.levelno, log_record_fields(end).get("reason")) == (logging.INFO, "auth_error")


CATCH_ALLS = pytest.mark.parametrize(
    ("where", "catch_all", "detail"),
    [
        ("_normalize_regular_payload", "isJwtTokenValid", "Could not validate credentials"),
        ("resolve_request_role", "authMiddleware", "Not authenticated"),
    ],
    ids=["validation", "middleware"],
)


@CATCH_ALLS
def test_an_unexpected_auth_error_is_logged_once_without_its_text(service, caplog, where, catch_all, detail) -> None:
    with patch.object(auth, where, side_effect=RuntimeError(SEED)):
        response = _get(service)

    assert_not_logged(caplog.records, SEED)
    _assert_logged_once_without_text(response, caplog.records, service, catch_all, "RuntimeError", detail, SEED)


def test_a_forwarded_header_the_role_lookup_cannot_send_is_logged_once_without_its_text(service, caplog) -> None:
    """No patch: a relay header with a byte outside ASCII makes the role lookup's HTTP client raise ``UnicodeEncodeError``,
    which reaches ``authMiddleware``'s catch-all. Its text describes the header's value."""
    response = _get(service, **{"x-pipeshub-mcp-relay": "caf\xe9".encode("latin-1")})

    assert_not_logged(caplog.records, "codec can't encode")
    _assert_logged_once_without_text(
        response, caplog.records, service, "authMiddleware", "UnicodeEncodeError", "Not authenticated",
        "codec can't encode",
    )


@pytest.mark.parametrize("service", ["connectors"], indirect=True)
@CATCH_ALLS
def test_an_exception_that_looks_like_an_upstream_answer_is_still_internal(service, caplog, where, catch_all, detail) -> None:
    """Without the explicit class, an exception carrying ``status_code = 404`` would be filed ``not_found`` at WARNING."""
    with patch.object(auth, where, side_effect=_LooksLikeAnUpstreamAnswer(SEED)):
        response = _get(service)

    _assert_logged_once_without_text(
        response, caplog.records, service, catch_all, "_LooksLikeAnUpstreamAnswer", detail, SEED,
    )


@pytest.mark.parametrize("service", ["connectors"], indirect=True)
@pytest.mark.parametrize(
    ("case", "status"), [("expired", 401), ("missing_secrets", 500), ("outage", 503)],
)
def test_a_refusal_or_a_config_error_writes_no_unexpected_error_line(service, caplog, case, status) -> None:
    if case == "missing_secrets":
        service.config.answer = {}
    outage = patch.object(auth, "resolve_request_role", side_effect=ConnectionError(SEED))
    with outage if case == "outage" else nullcontext():
        response = _get(service, _token(ttl_seconds=-60) if case == "expired" else None)

    assert response.status_code == status
    records = caplog.records
    assert EVENT not in [r.getMessage() for r in records]
    assert not [r for r in records if r.name == GATE_LOGGER and r.levelno >= logging.ERROR]
    if case == "expired":
        assert not [r for r in records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("service", ["connectors", "query"], indirect=True)
def test_a_secret_read_that_fails_keeps_the_store_text_off_the_auth_config_line(service, caplog) -> None:
    service.config.answer = RuntimeError(SEED)

    response = _get(service)

    assert (response.status_code, response.json()) == (500, {"detail": "Authentication configuration error"})
    (end,) = _request_lines(caplog.records)
    fields = log_record_fields(end)
    assert (end.levelno, fields.get("reason"), fields.get("error_class")) == (logging.ERROR, "auth_config", "internal")
    assert fields.get("error_message") is None
    assert end.exc_info is None
    assert fields.get("cause_type") == "RuntimeError"
    assert "RuntimeError: <message omitted>" in end.exc_text
    assert_not_logged(caplog.records, SEED)
    assert EVENT not in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("service", ["connectors", "query"], indirect=True)
def test_missing_secrets_keep_our_own_text_on_the_auth_config_line(service, caplog) -> None:
    service.config.answer = {}

    response = _get(service)

    assert (response.status_code, response.json()) == (500, {"detail": "Authentication configuration error"})
    (end,) = _request_lines(caplog.records)
    assert log_record_fields(end).get("reason") == "auth_config"
    assert "Secret keys configuration not found" in log_record_fields(end)["error_message"]
