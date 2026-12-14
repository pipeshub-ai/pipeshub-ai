"""Every auth refusal is an ``AuthRejected`` with a machine-readable ``reason`` and the same status, detail and headers
as before (docs/logging.md, "HTTP requests (Python)"). Real signed tokens; only Node's caller-role lookup is faked."""

import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.middlewares import auth as auth_module
from app.api.middlewares.admin_gate import require_admin_caller
from app.api.middlewares.auth import (
    AuthRejected,
    authMiddleware,
    deny_service_tokens,
    require_scopes,
    require_service_token,
    service_token_org,
)
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.config.constants.service import TokenScopes
from app.utils import logging_fields
from app.utils.user_messages import DATABASE_UNREACHABLE

JWT_SECRET = "session-secret-for-reason-tests"
SCOPED_SECRET = "scoped-secret-for-reason-tests"
LOGGER = "test-auth-reasons"
BEARER = {"WWW-Authenticate": "Bearer"}
USER_CLAIMS = {"userId": "u1", "orgId": "o1", "role": "member"}


def _token(claims: dict, secret: str = JWT_SECRET, ttl_seconds: int = 600) -> str:
    """Signed when the test runs: a token made at collection expires if a long CI job reaches this file late."""
    now = int(time.time())
    return jwt.encode({"iat": now, "sst": now * 1000, "exp": now + ttl_seconds, **claims}, secret, "HS256")


class _Config:
    def __init__(self, keys: object) -> None:
        self.keys = keys

    async def get_config(self, key: str, **kwargs: object) -> object:
        if isinstance(self.keys, Exception):
            raise self.keys
        if key == auth_module.REPLAY_STATE_KEY:  # Node's session-end records are complete: its answers may be reused
            return {"state": "done", "at": 1, "instance": "node-1"}
        return self.keys


def _request(
    authorization: str | None, *, keys: object = None, path: str = "/api/v1/x", more: tuple[tuple[str, str], ...] = (),
) -> Request:
    config = _Config({"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET} if keys is None else keys)
    app = SimpleNamespace(container=SimpleNamespace(logger=lambda: logging.getLogger(LOGGER), config_service=lambda: config))
    headers = [(b"authorization", authorization.encode())] if authorization is not None else []
    headers += [(name.encode(), value.encode()) for name, value in more]
    return Request({"type": "http", "method": "GET", "path": path, "headers": headers, "query_string": b"", "app": app})


@pytest.fixture(autouse=True)
def _node(request: pytest.FixtureRequest) -> Iterator[None]:
    auth_module._session_checks.clear()
    status = getattr(request, "param", CallerRoleStatus.VALID)
    with patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock,
               return_value=CallerRole(status, "member")):
        yield
    auth_module._session_checks.clear()


async def _refusal(authorization: str | None, **kwargs: object) -> AuthRejected:
    with pytest.raises(AuthRejected) as caught:
        await authMiddleware(_request(authorization, **kwargs))
    return caught.value


def _same_as_main(exc: AuthRejected, status: int, detail: str, headers: dict | None, reason: str) -> None:
    assert (exc.status_code, exc.detail, exc.headers, exc.reason) == (status, detail, headers, reason)


@pytest.mark.parametrize(
    ("authorization", "status", "detail", "headers", "reason"),
    [
        (lambda: None, 401, "Authorization header is missing", BEARER, "missing_header"),
        (lambda: "Basic dXNlcjpwYXNz", 401, "Authorization header must start with 'Bearer '", BEARER, "bad_scheme"),
        (lambda: "Bearer    ", 401, "Token is missing in Authorization header", BEARER, "missing_token"),
        (lambda: f"Bearer {_token(USER_CLAIMS, ttl_seconds=-60)}", 401, "Could not validate credentials", BEARER,
         "expired"),
        (lambda: f"Bearer {_token(USER_CLAIMS, 'not-the-secret-0123456789')}", 401, "Could not validate credentials",
         BEARER, "invalid_token"),
        (lambda: f"Bearer {_token({**USER_CLAIMS, 'tokenType': 'oauth', 'scope': ''})}", 401,
         "Could not validate credentials", BEARER, "no_scopes"),
        (lambda: f"Bearer {_token({'orgId': 'o1', 'scopes': ['not:accepted']}, SCOPED_SECRET)}", 401,
         "Could not validate credentials", BEARER, "scope_not_accepted"),
        (lambda: f"Bearer {_token({'scopes': [TokenScopes.FETCH_CONFIG.value]}, SCOPED_SECRET)}", 401,
         "Token missing orgId", None, "missing_org"),
    ],
    ids=["missing_header", "bad_scheme", "missing_token", "expired", "invalid_token", "no_scopes", "scope_not_accepted",
         "missing_org"],  # the values are header factories: each token is signed when its test runs
)
async def test_token_refusals_carry_a_reason_and_answer_as_before(authorization, status, detail, headers, reason) -> None:
    _same_as_main(await _refusal(authorization()), status, detail, headers, reason)


async def test_expired_with_only_the_session_secret_is_still_expired() -> None:
    expired = f"Bearer {_token(USER_CLAIMS, ttl_seconds=-60)}"

    exc = await _refusal(expired, keys={"jwtSecret": JWT_SECRET})

    _same_as_main(exc, 401, "Could not validate credentials", BEARER, "expired")


@pytest.mark.parametrize(
    ("first", "more"),
    [
        (lambda: f"Bearer {_token(USER_CLAIMS)}", lambda: (("authorization", f"Bearer {_token(USER_CLAIMS)}x"),)),
        (lambda: f"Bearer {_token(USER_CLAIMS)}", lambda: (("authorization", f"Bearer {_token(USER_CLAIMS)}"),)),
        (lambda: "junk", lambda: (("authorization", f"Bearer {_token(USER_CLAIMS)}"),)),
        (lambda: f"Bearer {_token(USER_CLAIMS)}", lambda: (("x-pipeshub-mcp-relay", "a"), ("x-pipeshub-mcp-relay", "b"))),
    ],
    ids=["two_different_values", "two_identical_values", "malformed_first_copy", "repeated_relay_header"],
)
async def test_a_request_that_repeats_a_credential_header_is_repeated_header(first, more) -> None:
    exc = await _refusal(first(), more=more())

    _same_as_main(exc, 401, "Send each credential header only once.", BEARER, "repeated_header")


async def test_a_secret_read_failure_is_still_auth_config_when_a_credential_header_repeats() -> None:
    token = f"Bearer {_token(USER_CLAIMS)}"

    exc = await _refusal(token, keys={}, more=(("authorization", token),))

    _same_as_main(exc, 500, "Authentication configuration error", None, "auth_config")


@pytest.mark.parametrize(
    ("_node", "claims", "status", "detail", "headers", "reason"),
    [
        (CallerRoleStatus.REJECTED, USER_CLAIMS, 401, "Your session has ended. Please sign in again.", BEARER,
         "session_ended"),
        (CallerRoleStatus.REJECTED, {**USER_CLAIMS, "tokenType": "oauth", "scope": "kb:read"}, 401,
         "Token is no longer valid", BEARER, "token_revoked"),
        (CallerRoleStatus.UNKNOWN, USER_CLAIMS, 503,
         "We couldn't confirm your sign-in just now. Please try again in a few seconds.", {"Retry-After": "5"},
         "unconfirmed"),
    ],
    indirect=["_node"],
)
async def test_node_refusals_carry_a_reason(_node, claims, status, detail, headers, reason) -> None:
    _same_as_main(await _refusal(f"Bearer {_token(claims)}"), status, detail, headers, reason)


async def test_missing_secrets_are_a_500_raised_from_the_configuration_error() -> None:
    exc = await _refusal(f"Bearer {_token(USER_CLAIMS)}", keys={})

    _same_as_main(exc, 500, "Authentication configuration error", None, "auth_config")
    assert isinstance(exc.__context__, ValueError)


async def test_a_secret_read_that_fails_for_another_reason_than_an_outage_is_auth_config() -> None:
    cause = RuntimeError("cannot read")
    exc = await _refusal(f"Bearer {_token(USER_CLAIMS)}", keys=cause)

    _same_as_main(exc, 500, "Authentication configuration error", None, "auth_config")
    assert isinstance(exc.__cause__, ValueError) and exc.__cause__.__cause__ is cause


async def test_an_unexpected_validation_error_is_the_500_auth_error() -> None:
    exc = await _refusal(f"Bearer {_token(USER_CLAIMS)}", keys="not-a-mapping")

    _same_as_main(exc, 500, "Internal server error", None, "auth_error")
    assert isinstance(exc.__cause__, AttributeError)


@pytest.mark.parametrize("outage", [ConnectionError("kv down"), TimeoutError("kv slow")], ids=["refused", "timeout"])
async def test_a_store_outage_on_the_secret_read_is_the_user_lookup_503(outage) -> None:
    with pytest.raises(HTTPException) as caught:
        await authMiddleware(_request(f"Bearer {_token(USER_CLAIMS)}", keys=outage))

    _assert_database_unreachable(caught.value, outage)


@pytest.mark.parametrize("outage", [ConnectionError("node down"), TimeoutError("node slow")], ids=["refused", "timeout"])
async def test_an_outage_raised_by_the_role_lookup_is_the_user_lookup_503(outage) -> None:
    with patch("app.api.middlewares.auth.resolve_request_role", new_callable=AsyncMock, side_effect=outage):
        with pytest.raises(HTTPException) as caught:
            await authMiddleware(_request(f"Bearer {_token(USER_CLAIMS)}"))

    _assert_database_unreachable(caught.value, outage)


def _assert_database_unreachable(exc: HTTPException, outage: Exception) -> None:
    assert not isinstance(exc, AuthRejected)
    assert (exc.status_code, exc.detail, exc.headers) == (503, DATABASE_UNREACHABLE, {"Retry-After": "5"})
    assert exc.__cause__ is outage


async def test_an_unexpected_middleware_error_is_the_500_auth_error() -> None:
    bug = RuntimeError("bug")
    with patch("app.api.middlewares.auth.resolve_request_role", new_callable=AsyncMock, side_effect=bug):
        exc = await _refusal(f"Bearer {_token(USER_CLAIMS)}")

    _same_as_main(exc, 500, "Internal server error", None, "auth_error")
    assert exc.__cause__ is bug


def _with_user(user: object) -> Request:
    request = _request(None)
    if user is not None:
        request.state.user = user
    return request


SERVICE_USER = {"token_type": "scoped", "scopes": [TokenScopes.FETCH_CONFIG.value], "orgId": "o1"}
OAUTH_USER = {"token_type": "regular", "isOAuth": True, "oauthScopes": ["other:scope"]}
SESSION_USER = {"token_type": "regular", "userId": "u1", "orgId": "o1"}


@pytest.mark.parametrize(
    ("dependency", "user", "status", "detail", "headers", "reason"),
    [
        (require_scopes("kb:read"), None, 401, "Authentication required", BEARER, "unauthenticated"),
        (require_scopes("kb:read"), SERVICE_USER, 403, "This route does not accept service tokens", None,
         "service_token_not_allowed"),
        (require_scopes("kb:read"), OAUTH_USER, 403, "Insufficient scope. Required: kb:read", None, "insufficient_scope"),
        (require_service_token(TokenScopes.FETCH_CONFIG), SESSION_USER, 403, "This route requires a service token", None,
         "service_token_required"),
        (deny_service_tokens, SERVICE_USER, 403, "This route does not accept service tokens", None,
         "service_token_not_allowed"),
    ],
)
async def test_route_dependency_refusals_carry_a_reason(dependency, user, status, detail, headers, reason) -> None:
    with pytest.raises(AuthRejected) as caught:
        await dependency(_with_user(user))

    _same_as_main(caught.value, status, detail, headers, reason)


def test_service_token_org_refusals_carry_a_reason() -> None:
    with pytest.raises(AuthRejected) as missing:
        service_token_org({})
    with pytest.raises(AuthRejected) as mismatch:
        service_token_org({"orgId": "o1"}, "o2")

    _same_as_main(missing.value, 401, "Token missing orgId", None, "missing_org")
    _same_as_main(mismatch.value, 403, "org_id does not match the service token", None, "org_mismatch")


async def test_a_non_admin_is_refused_with_a_reason() -> None:
    with patch("app.edition_config.check_user_is_admin", new_callable=AsyncMock, return_value=False):
        with pytest.raises(AuthRejected) as caught:
            await require_admin_caller(_with_user(SESSION_USER))

    _same_as_main(caught.value, 403, "Only administrators can do this.", None, "not_admin")


@pytest.mark.parametrize(
    "authorization",
    [
        lambda: None,
        lambda: f"Bearer {_token(USER_CLAIMS, ttl_seconds=-60)}",
        lambda: f"Bearer {_token(USER_CLAIMS, 'not-the-secret-0123456789')}",
    ],
    ids=["missing_header", "expired", "invalid_token"],
)
async def test_routine_refusals_log_no_warning_here(authorization, caplog: pytest.LogCaptureFixture) -> None:
    """The request's ``http.request.end`` line says it, once."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    await _refusal(authorization())

    assert [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING] == []


async def test_control_a_refused_service_scope_still_names_the_scopes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    await _refusal(f"Bearer {_token({'orgId': 'o1', 'scopes': ['not:accepted']}, SCOPED_SECRET)}")

    warnings = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "not:accepted" in warnings[0]


async def test_a_missing_scoped_secret_is_warned_about_once_not_per_request(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(logging_fields, "_log_once_last", {})
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    request_token = f"Bearer {_token(USER_CLAIMS)}"

    for _ in range(3):
        await authMiddleware(_request(request_token, keys={"jwtSecret": JWT_SECRET}))

    assert [r.getMessage() for r in caplog.records if "scopedJwtSecret" in r.getMessage()] == [
        "scopedJwtSecret not found in configuration - service tokens are disabled"]
