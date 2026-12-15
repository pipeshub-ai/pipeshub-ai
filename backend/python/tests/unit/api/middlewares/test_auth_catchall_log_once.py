"""The auth gate's catch-alls: a failure it did not expect is our 500, logged once without the exception's text
(docs/logging.md, "Failures" and "HTTP requests (Python)").

``isJwtTokenValid`` and ``authMiddleware`` turn any exception they did not expect into the 500 ``auth_error``: the check
did not finish, so the token was never judged and a 401 would tell the client to drop a token that is fine. That failure
reaches the logs once, as ``auth.unexpected_error`` at ERROR with its type and frames, never with its text: whatever raised
it (a claim, a store's answer) decides what the text holds. The 500 ``auth_config`` for a secret read that failed keeps the
store's text off its line the same way. What a client sends (a malformed token, a header outside ASCII) is refused or
dropped before the catch-alls, so it cannot turn into a 500.

Every case goes through the real connectors and query apps (their auth wrappers and request line), and the catch-all cases
also through a ``Depends(authMiddleware)`` app with no request line, the shape parsing and extraction use. The config read and
Node's role lookup (behind a mock transport) are faked, and the catch-all cases make one function under the gate raise.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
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
INTERNAL = (500, {"detail": "Internal server error"})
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
    claims = {"userId": "u-1", "orgId": "o-1", "role": "member", "iat": now, "sst": now * 1000, "exp": now + ttl_seconds}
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
    node_calls: list[httpx.Request] = []

    def node(call: httpx.Request) -> httpx.Response:
        node_calls.append(call)
        return httpx.Response(200, json={"role": "member"})

    def client(**kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        return real(transport=httpx.MockTransport(node), **kwargs)

    monkeypatch.setattr(caller_role, "httpx", SimpleNamespace(
        AsyncClient=client, HTTPError=httpx.HTTPError, create_ssl_context=httpx.create_ssl_context,
    ))
    auth._session_checks.clear()
    caplog.set_level(logging.DEBUG)
    yield SimpleNamespace(name=request.param, app=app, config=config, node_calls=node_calls,
                          http=TestClient(app, raise_server_exceptions=False))
    auth._session_checks.clear()


def _get(service: SimpleNamespace, token: str | None = None, **headers: str | bytes) -> httpx.Response:
    return service.http.get(PROBE, headers={"Authorization": f"Bearer {token or _token()}", **headers})


def _raw_get(app: FastAPI, headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[bytes, bytes], bytes]:
    """The request as uvicorn hands it over: raw header bytes. ``TestClient`` re-encodes headers and hides these cases."""
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": PROBE, "raw_path": PROBE.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), *headers], "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    (start,) = [m for m in sent if m["type"] == "http.response.start"]
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


def _request_lines(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [r for r in records if r.getMessage() == "http.request.end"]


def _assert_logged_once_without_text(
    response: httpx.Response, records: list[logging.LogRecord], service: SimpleNamespace, catch_all: str, error_type: str,
    *values: str,
) -> None:
    assert (response.status_code, response.json()) == INTERNAL
    # Not a refusal (no challenge) and not an outage (no Retry-After).
    assert "www-authenticate" not in response.headers
    assert "retry-after" not in response.headers
    for value in values:
        assert value not in response.text
    fields = failure_line(records, EVENT, "internal", logging.ERROR, *values)
    assert fields["error_type"] == error_type
    (line,) = [r for r in records if r.getMessage() == EVENT]
    assert line.name == GATE_LOGGER
    # The frames stay, so the line still says where it failed; each exception reads as its type only.
    assert f"{error_type}: <message omitted>" in line.exc_text
    assert catch_all in line.exc_text
    assert [r.getMessage() for r in records if r.funcName == catch_all and r.levelno >= logging.WARNING] == [EVENT]
    assert [r.getMessage() for r in records if r.levelno >= logging.ERROR] == [EVENT]
    if service.name != "depends":
        (end,) = _request_lines(records)
        end_fields = log_record_fields(end)
        # The 500's line names the cause's type only, at WARNING, with no stack: the gate's line above has the frames.
        assert (end.levelno, end_fields.get("status"), end_fields.get("reason"), end_fields.get("error_class"),
                end_fields.get("cause_type")) == (logging.WARNING, 500, "auth_error", "internal", error_type)
        assert (end_fields.get("error_message"), end.exc_info, end.exc_text) == (None, None, None)


CATCH_ALLS = pytest.mark.parametrize(
    ("where", "catch_all"),
    [("_normalize_regular_payload", "isJwtTokenValid"), ("resolve_request_role", "authMiddleware")],
    ids=["validation", "middleware"],
)


@CATCH_ALLS
def test_an_unexpected_auth_error_is_a_500_logged_once_without_its_text(service, caplog, where, catch_all) -> None:
    with patch.object(auth, where, side_effect=RuntimeError(SEED)):
        response = _get(service)

    assert_not_logged(caplog.records, SEED)
    _assert_logged_once_without_text(response, caplog.records, service, catch_all, "RuntimeError", SEED)


@pytest.mark.parametrize(
    ("secrets", "ttl_seconds", "error_type"),
    [
        ("not-a-mapping", 3600, "AttributeError"),
        ({"jwtSecret": 12345, "scopedJwtSecret": SCOPED_SECRET}, 3600, "TypeError"),
        # The scoped secret is tried only for a token the session secret refused, so a valid session token still passes.
        ({"jwtSecret": JWT_SECRET, "scopedJwtSecret": 12345}, -60, "TypeError"),
    ],
    ids=["secrets_not_a_mapping", "secret_not_a_string", "scoped_secret_not_a_string_expired_token"],
)
def test_a_secret_of_the_wrong_shape_is_a_500_not_a_refusal(service, caplog, secrets, ttl_seconds, error_type) -> None:
    """Our configuration, not the token: the check cannot judge the token with a secret it cannot use."""
    service.config.answer = secrets

    response = _get(service, _token(ttl_seconds=ttl_seconds))

    _assert_logged_once_without_text(response, caplog.records, service, "isJwtTokenValid", error_type)


@pytest.mark.parametrize("service", ["connectors"], indirect=True)
@CATCH_ALLS
def test_an_exception_that_looks_like_an_upstream_answer_is_still_internal(service, caplog, where, catch_all) -> None:
    """Without the explicit class, an exception carrying ``status_code = 404`` would be filed ``not_found`` at WARNING."""
    with patch.object(auth, where, side_effect=_LooksLikeAnUpstreamAnswer(SEED)):
        response = _get(service)

    _assert_logged_once_without_text(
        response, caplog.records, service, catch_all, "_LooksLikeAnUpstreamAnswer", SEED,
    )


@pytest.mark.parametrize("tail", [b"\xa0", b"\x85"], ids=["nbsp", "nel"])
def test_an_authorization_header_outside_ascii_is_a_bad_scheme_401(service, caplog, tail) -> None:
    """``str.strip()`` removes these from the token, which then verifies; the header could not be sent on to Node."""
    status, headers, body = _raw_get(service.app, [(b"authorization", f"Bearer {_token()}".encode() + tail)])

    assert (status, json.loads(body), headers.get(b"www-authenticate")) == (
        401, {"detail": "Authorization header must start with 'Bearer '"}, b"Bearer",
    )
    assert service.node_calls == []
    assert EVENT not in [r.getMessage() for r in caplog.records]


def test_a_relay_header_outside_ascii_is_not_sent_on_and_the_call_goes_through(service, caplog) -> None:
    """Node judges the session without it; the probe route exists only on the ``depends`` app."""
    headers = [(b"authorization", f"Bearer {_token()}".encode()), (b"x-pipeshub-mcp-relay", b"caf\xe9")]

    status, _, _ = _raw_get(service.app, headers)

    assert status == (200 if service.name == "depends" else 404)
    (call,) = service.node_calls
    assert "x-pipeshub-mcp-relay" not in call.headers
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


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


def _b64(value: object) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _malformed_tokens() -> list[str]:
    head, body, sig = _token().split(".")
    return [
        "a", "a.b", "a.b.c", "a.b.c.d", f"{head}.{body}", f"{head}.{body}.%%%", f"{_b64(b'{')}.{body}.{sig}",
        f"{_b64({'alg': 'none'})}.{body}.", f"{_b64({'alg': ['HS256']})}.{body}.{sig}", f"{_b64([])}.{body}.{sig}",
        f"{_b64({'alg': 'HS256', 'kid': 1})}.{body}.{sig}", f"{_b64({'alg': 'HS256', 'crit': ['exp']})}.{body}.{sig}",
        f"{head}.{_b64([])}.{sig}", f"{head}.{_b64({'exp': 'soon'})}.{sig}",
        jwt.encode({"userId": "u-1"}, JWT_SECRET, algorithm="HS512"),
    ]


@pytest.mark.parametrize("service", ["connectors", "query"], indirect=True)
@pytest.mark.parametrize("index", range(len(_malformed_tokens())))
def test_a_malformed_token_stays_a_401(service, caplog, index) -> None:
    response = _get(service, _malformed_tokens()[index])

    assert (response.status_code, response.headers.get("www-authenticate")) == (401, BEARER["www-authenticate"])
    assert EVENT not in [r.getMessage() for r in caplog.records]


def test_jwt_decode_raises_only_pyjwt_errors_for_a_client_token() -> None:
    """Why a malformed token cannot reach a catch-all: PyJWT wraps every parse failure. Seeded, so deterministic."""
    rng = random.Random(20261202)
    alphabet = "".join(chr(c) for c in range(0x20, 0x7F)) + "\u00e9\u00ff\x00"
    good = _token()
    tokens = [".".join("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30))) for _ in range(rng.randint(1, 4)))
              for _ in range(1500)]
    for _ in range(500):  # a real token with one character changed
        at = rng.randrange(len(good))
        tokens.append(good[:at] + rng.choice(alphabet) + good[at + 1:])
    escaped = []
    for token in tokens + _malformed_tokens():
        try:
            jwt.decode(token, JWT_SECRET, algorithms=["HS256"], options={"verify_aud": False})
        except jwt.PyJWTError:
            pass
        except Exception as e:  # what this test looks for
            escaped.append((token, type(e).__name__))
    assert escaped == []
