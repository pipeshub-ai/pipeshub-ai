"""Tests for app.api.middlewares.auth"""

import asyncio
import re
import warnings
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from jwt import PyJWTError as JWTError
from starlette.datastructures import MutableHeaders

from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import (
    AUTH_POLICY_ATTR,
    authMiddleware,
    connection_limit,
    deny_service_tokens,
    extract_bearer_token,
    get_config_service,
    isJwtTokenValid,
    is_request_admin,
    normalize_auth_role,
    require_scopes,
    require_service_token,
    resolve_request_role,
    service_token_org,
)
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.config.constants.service import TokenScopes
from tests.support.fresh_module import fresh_copy


@pytest.fixture(autouse=True)
def _fresh_session_checks():
    auth_module._session_checks.clear()
    yield
    auth_module._session_checks.clear()


# ---------------------------------------------------------------------------
# extract_bearer_token
# ---------------------------------------------------------------------------


class TestExtractBearerToken:
    """Tests for extract_bearer_token()."""

    def test_valid_bearer_token(self):
        """Valid 'Bearer xxx' returns 'xxx'."""
        assert extract_bearer_token("Bearer xxx") == "xxx"

    def test_valid_bearer_token_long(self):
        """A realistic JWT-length token is extracted correctly."""
        token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature"
        assert extract_bearer_token(f"Bearer {token}") == token

    def test_none_header_raises_401(self):
        """None header raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token(None)
        assert exc_info.value.status_code == 401
        assert "missing" in exc_info.value.detail.lower()

    def test_empty_string_header_raises_401(self):
        """Empty string header raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token("")
        assert exc_info.value.status_code == 401

    def test_basic_auth_raises_401(self):
        """'Basic xxx' header raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token("Basic xxx")
        assert exc_info.value.status_code == 401
        assert "Bearer" in exc_info.value.detail

    def test_bearer_empty_token_raises_401(self):
        """'Bearer ' with empty token raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token("Bearer ")
        assert exc_info.value.status_code == 401
        assert "missing" in exc_info.value.detail.lower()

    def test_bearer_only_spaces_raises_401(self):
        """'Bearer    ' (only whitespace after Bearer) raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token("Bearer    ")
        assert exc_info.value.status_code == 401

    def test_bearer_whitespace_around_token_stripped(self):
        """'Bearer  token  ' returns 'token' (whitespace stripped)."""
        assert extract_bearer_token("Bearer  token  ") == "token"

    def test_bearer_case_sensitive(self):
        """'bearer xxx' (lowercase) raises HTTPException 401."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token("bearer xxx")
        assert exc_info.value.status_code == 401

    @pytest.mark.parametrize("tail", ["\xa0", "\x85", "\u00e9"], ids=["nbsp", "nel", "accented"])
    def test_a_header_outside_ascii_is_refused_as_a_bad_scheme(self, tail) -> None:
        """A bearer token is ASCII; str.strip() would remove an NBSP or NEL and accept the rest."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token(f"Bearer xxx{tail}")
        assert (exc_info.value.status_code, exc_info.value.reason) == (401, "bad_scheme")

    def test_www_authenticate_header_present(self):
        """All 401 errors include WWW-Authenticate: Bearer header."""
        with pytest.raises(HTTPException) as exc_info:
            extract_bearer_token(None)
        assert exc_info.value.headers == {"WWW-Authenticate": "Bearer"}


# ---------------------------------------------------------------------------
# require_scopes
# ---------------------------------------------------------------------------


class TestRequireScopes:
    """Tests for require_scopes() dependency factory."""

    def test_factory_returns_callable(self):
        """require_scopes() returns a callable (coroutine function)."""
        checker = require_scopes("read", "write")
        assert callable(checker)

    @pytest.mark.asyncio
    async def test_no_user_raises_401(self):
        """Request without state.user raises HTTPException 401."""

        class FakeRequest:
            class state:
                pass  # no 'user' attribute

        checker = require_scopes("read")
        with pytest.raises(HTTPException) as exc_info:
            await checker(FakeRequest())
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_non_oauth_request_passes(self):
        """Non-OAuth request (isOAuth absent or False) passes without scope check."""

        class FakeRequest:
            class state:
                user = {"userId": "123", "token_type": "regular"}

        checker = require_scopes("read")
        # Should not raise
        result = await checker(FakeRequest())
        assert result is None

    @pytest.mark.asyncio
    async def test_non_oauth_explicit_false_passes(self):
        """Request with isOAuth=False passes without scope check."""

        class FakeRequest:
            class state:
                user = {"userId": "123", "isOAuth": False}

        checker = require_scopes("admin")
        result = await checker(FakeRequest())
        assert result is None

    @pytest.mark.asyncio
    async def test_oauth_request_with_matching_scope_passes(self):
        """OAuth request with a matching scope passes."""

        class FakeRequest:
            class state:
                user = {
                    "userId": "123",
                    "isOAuth": True,
                    "oauthScopes": ["read", "write"],
                }

        checker = require_scopes("read")
        result = await checker(FakeRequest())
        assert result is None

    @pytest.mark.asyncio
    async def test_oauth_request_with_one_of_multiple_scopes_passes(self):
        """OAuth request matching any one of required scopes passes (OR logic)."""

        class FakeRequest:
            class state:
                user = {
                    "userId": "123",
                    "isOAuth": True,
                    "oauthScopes": ["write"],
                }

        checker = require_scopes("read", "write")
        result = await checker(FakeRequest())
        assert result is None

    @pytest.mark.asyncio
    async def test_oauth_request_without_matching_scope_raises_403(self):
        """OAuth request without any matching scope raises HTTPException 403."""

        class FakeRequest:
            class state:
                user = {
                    "userId": "123",
                    "isOAuth": True,
                    "oauthScopes": ["read"],
                }

        checker = require_scopes("admin", "write")
        with pytest.raises(HTTPException) as exc_info:
            await checker(FakeRequest())
        assert exc_info.value.status_code == 403
        assert "scope" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_oauth_request_with_empty_scopes_raises_403(self):
        """OAuth request with empty oauthScopes list raises HTTPException 403."""

        class FakeRequest:
            class state:
                user = {
                    "userId": "123",
                    "isOAuth": True,
                    "oauthScopes": [],
                }

        checker = require_scopes("read")
        with pytest.raises(HTTPException) as exc_info:
            await checker(FakeRequest())
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_oauth_missing_scopes_key_raises_403(self):
        """OAuth request without oauthScopes key raises HTTPException 403."""

        class FakeRequest:
            class state:
                user = {
                    "userId": "123",
                    "isOAuth": True,
                    # oauthScopes missing
                }

        checker = require_scopes("read")
        with pytest.raises(HTTPException) as exc_info:
            await checker(FakeRequest())
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_service_token_rejected_by_default(self):
        """A route that does not opt in rejects every service token."""
        checker = require_scopes("read")
        with pytest.raises(HTTPException) as exc_info:
            await checker(_request_with_user(_service_user(["record:content"])))
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_service_token_with_opted_in_scope_passes(self):
        checker = require_scopes("read", service_scopes=(TokenScopes.CONVERSATION_CREATE,))
        result = await checker(_request_with_user(_service_user(["conversation:create"])))
        assert result is None

    @pytest.mark.asyncio
    async def test_service_token_with_other_scope_rejected(self):
        checker = require_scopes("read", service_scopes=(TokenScopes.CONVERSATION_CREATE,))
        with pytest.raises(HTTPException) as exc_info:
            await checker(_request_with_user(_service_user(["fetch:config"])))
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_service_token_oauth_scopes_do_not_count(self):
        """oauthScopes on a service token must not satisfy the OAuth check."""
        user = _service_user(["fetch:config"])
        user.update({"isOAuth": True, "oauthScopes": ["read"]})
        checker = require_scopes("read")
        with pytest.raises(HTTPException) as exc_info:
            await checker(_request_with_user(user))
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_session_token_unaffected_by_service_scopes(self):
        checker = require_scopes("read", service_scopes=(TokenScopes.CONVERSATION_CREATE,))
        result = await checker(_request_with_user({"userId": "u1", "token_type": "regular"}))
        assert result is None

    def test_dependency_is_tagged_for_route_inventory(self):
        assert getattr(require_scopes("read"), AUTH_POLICY_ATTR).kind == "scopes"


def _service_user(scopes):
    return {"userId": "svc", "orgId": "org-1", "token_type": "scoped", "scopes": scopes}


def _request_with_user(user):
    request = MagicMock()
    request.state.user = user
    return request


class TestRequireServiceToken:
    """Tests for require_service_token() dependency factory."""

    def test_requires_at_least_one_scope(self):
        with pytest.raises(ValueError):
            require_service_token()

    def test_dependency_is_tagged_for_route_inventory(self):
        checker = require_service_token(TokenScopes.FETCH_CONFIG)
        assert getattr(checker, AUTH_POLICY_ATTR).kind == "service"

    @pytest.mark.asyncio
    async def test_no_user_raises_401(self):
        request = MagicMock()
        request.state.user = None
        with pytest.raises(HTTPException) as exc_info:
            await require_service_token(TokenScopes.FETCH_CONFIG)(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_matching_service_token_returns_claims(self):
        user = _service_user(["fetch:config"])
        claims = await require_service_token(TokenScopes.FETCH_CONFIG)(_request_with_user(user))
        assert claims is user

    @pytest.mark.asyncio
    async def test_wrong_scope_raises_403(self):
        with pytest.raises(HTTPException) as exc_info:
            await require_service_token(TokenScopes.FETCH_CONFIG)(
                _request_with_user(_service_user(["record:content"]))
            )
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user",
        [
            {"userId": "u1", "token_type": "regular", "scopes": ["fetch:config"]},
            {"userId": "u1", "token_type": "regular", "isOAuth": True, "oauthScopes": ["fetch:config"]},
        ],
        ids=["session-with-scopes-claim", "oauth-with-matching-oauth-scope"],
    )
    async def test_non_service_tokens_raise_403(self, user):
        with pytest.raises(HTTPException) as exc_info:
            await require_service_token(TokenScopes.FETCH_CONFIG)(_request_with_user(user))
        assert exc_info.value.status_code == 403


class TestDenyServiceTokens:
    """Tests for deny_service_tokens dependency."""

    def test_dependency_is_tagged_for_route_inventory(self):
        assert getattr(deny_service_tokens, AUTH_POLICY_ATTR).kind == "deny_service"

    @pytest.mark.asyncio
    async def test_service_token_raises_403(self):
        with pytest.raises(HTTPException) as exc_info:
            await deny_service_tokens(_request_with_user(_service_user(["fetch:config"])))
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user",
        [
            {"userId": "u1", "token_type": "regular"},
            {"userId": "u1", "token_type": "regular", "isOAuth": True, "oauthScopes": []},
        ],
        ids=["session", "oauth"],
    )
    async def test_user_tokens_pass(self, user):
        assert await deny_service_tokens(_request_with_user(user)) is None

    @pytest.mark.asyncio
    async def test_no_user_raises_401(self):
        request = MagicMock()
        request.state.user = None
        with pytest.raises(HTTPException) as exc_info:
            await deny_service_tokens(request)
        assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# Helper to build a fake request for isJwtTokenValid / authMiddleware
# ---------------------------------------------------------------------------


def _session_payload(role="member", token="session.token"):
    return {"userId": "user-1", "role": role, "token_type": "regular", "user": token}


def _make_fake_request(authorization=None):
    """Build a fake FastAPI Request with mocked container/logger."""
    headers = MutableHeaders()
    if authorization is not None:
        headers["Authorization"] = authorization

    request = MagicMock()
    request.headers = headers
    request.scope = {"type": "http", "path": "/", "method": "GET"}
    request.app.container.logger.return_value = MagicMock()
    request.app.container.config_service.return_value = _node_records_complete()
    request.state = MagicMock()
    return request


def _node_records_complete() -> MagicMock:
    """A config service whose session-end store says Node's records are complete, so Node's answers may be reused."""

    async def get_config(key: str, **_kwargs: object) -> object:
        if key == auth_module.REPLAY_STATE_KEY:
            return {"state": "done", "at": 1, "instance": "node-1"}
        return None

    service = MagicMock()
    service.get_config = get_config
    return service


# ---------------------------------------------------------------------------
# isJwtTokenValid
# ---------------------------------------------------------------------------


def test_importing_the_auth_module_raises_no_wiring_warning() -> None:
    """Every Python service imports this module at start; a redundant ``@inject`` put one WARN line in each one's log."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        fresh_copy(auth_module)

    wiring = [str(w.message) for w in caught if "@inject" in str(w.message)]
    assert wiring == []


class TestIsJwtTokenValid:
    """Tests for isJwtTokenValid()."""

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_regular_jwt_valid(self, mock_jwt_decode, mock_get_config):
        """Regular JWT token decoded successfully returns payload with token_type=regular."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {"userId": "user-1", "orgId": "org-1"}

        request = _make_fake_request(authorization="Bearer valid.jwt.token")
        result = await isJwtTokenValid(request)

        assert result["userId"] == "user-1"
        assert result["token_type"] == "regular"
        assert result["user"] == "valid.jwt.token"
        mock_jwt_decode.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    @pytest.mark.parametrize(
        "scope",
        ["connector:signedUrl", "record:content", "conversation:create", "fetch:config", "entity:user:write"],
    )
    async def test_scoped_jwt_with_accepted_scope(self, mock_jwt_decode, mock_get_config, scope):
        """A scoped-secret token carrying an accepted service scope is a service token."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = [
            JWTError("invalid"),
            {"userId": "svc-user", "orgId": "org-1", "scopes": [scope]},
        ]

        request = _make_fake_request(authorization="Bearer scoped.jwt.token")
        result = await isJwtTokenValid(request)

        assert result["token_type"] == "scoped"
        assert result["userId"] == "svc-user"
        assert result["user"] == "scoped.jwt.token"
        assert result["role"] == "member"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    @pytest.mark.parametrize(
        "claims",
        [
            {"scopes": ["token:refresh"]},
            {"scopes": ["password:reset"]},
            {"scopes": ["email:validate"]},
            {"scopes": ["org:email:verify"]},
            {"scopes": ["email:verified"]},
            {"scopes": ["mail:send"]},
            {"scopes": ["user:lookup"]},
            {"scopes": ["storage:token"]},
            {"scopes": []},
            {},
            {"scopes": "fetch:config"},
            {"scope": "fetch:config"},
        ],
        ids=[
            "refresh", "password-reset", "validate-email", "org-email-verify",
            "email-verified", "mail", "user-lookup", "storage", "empty-list",
            "no-scopes", "scopes-as-string", "oauth-style-scope",
        ],
    )
    async def test_scoped_jwt_without_accepted_scope_raises_401(
        self, mock_jwt_decode, mock_get_config, claims
    ):
        """Node-only and user-held scoped tokens never authenticate against Python services."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = [
            JWTError("invalid"),
            {"userId": "user-1", "orgId": "org-1", **claims},
        ]

        request = _make_fake_request(authorization="Bearer user.held.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_both_jwt_secrets_fail_raises_401(self, mock_jwt_decode, mock_get_config):
        """When both regular and scoped JWT fail, raises 401."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = JWTError("invalid")

        request = _make_fake_request(authorization="Bearer bad.jwt.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_regular_jwt_fails_no_scoped_secret_raises_401(
        self, mock_jwt_decode, mock_get_config
    ):
        """When regular JWT fails and no scoped secret is configured, raises 401."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            # no scopedJwtSecret
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = JWTError("invalid")

        request = _make_fake_request(authorization="Bearer bad.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_token_detection(self, mock_jwt_decode, mock_get_config):
        """OAuth tokens are detected and normalized with isOAuth, oauthScopes, oauthClientId."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "user-1",
            "tokenType": "oauth",
            "scope": "read write",
            "client_id": "client-abc",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)

        assert result["isOAuth"] is True
        assert result["oauthScopes"] == ["read", "write"]
        assert result["oauthClientId"] == "client-abc"
        assert result["token_type"] == "regular"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_token_with_no_scopes_raises_401(
        self, mock_jwt_decode, mock_get_config
    ):
        """An OAuth token with an empty, blank, or missing scope claim is rejected."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        for scope in ("", "   ", None):
            payload = {
                "userId": "user-1",
                "tokenType": "oauth",
                "client_id": "client-abc",
            }
            if scope is not None:
                payload["scope"] = scope
            mock_jwt_decode.return_value = payload
            with pytest.raises(HTTPException) as exc_info:
                await isJwtTokenValid(request)
            assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_scope_collapses_repeated_whitespace(
        self, mock_jwt_decode, mock_get_config
    ):
        """Repeated whitespace in a scope claim does not produce empty scope names."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "user-1",
            "tokenType": "oauth",
            "scope": "read  write",
            "client_id": "client-abc",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)
        assert result["oauthScopes"] == ["read", "write"]

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_client_credentials_resolves_identity_from_created_by(
        self, mock_jwt_decode, mock_get_config
    ):
        """client_credentials tokens act as the identity in the createdBy claim.

        The claim keeps its original name for tokens already in circulation,
        but it carries whoever the application acts as, which Node resolves
        when minting: the application's service account where one has been
        set, its creator otherwise.
        """
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "client-xyz",
            "tokenType": "oauth",
            "scope": "admin",
            "client_id": "client-xyz",
            "createdBy": "app-owner-id",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)
        assert result["isOAuth"] is True
        assert result["userId"] == "app-owner-id"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_client_credentials_acts_as_the_apps_service_account(
        self, mock_jwt_decode, mock_get_config
    ):
        """An application pointed at a service account acts as it here too.

        This is the case the whole feature exists for. Retrieval keys on the
        userId this returns, so if it came back as the person who created the
        application, search and the connectors would go on reading as them
        while the Node routes read as the service account.
        """
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "client-xyz",
            "tokenType": "oauth",
            "scope": "kb:read",
            "client_id": "client-xyz",
            # Minted after the application was pointed at a service account,
            # so the claim carries the service account rather than the person.
            "createdBy": "service-account-id",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)
        assert result["userId"] == "service-account-id"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_client_credentials_keeps_jwt_user_id_without_created_by(
        self, mock_jwt_decode, mock_get_config
    ):
        """client_credentials tokens without a createdBy claim keep the client_id subject."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "client-xyz",
            "tokenType": "oauth",
            "scope": "admin",
            "client_id": "client-xyz",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)
        assert result["isOAuth"] is True
        assert result["userId"] == "client-xyz"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    async def test_missing_secret_keys_raises_500(self, mock_get_config):
        """When secret_keys config is None, raises 500."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = None
        mock_get_config.return_value = mock_config_service

        request = _make_fake_request(authorization="Bearer some.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 500
        assert "configuration" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    async def test_missing_jwt_secret_raises_500(self, mock_get_config):
        """When jwtSecret is missing from config, raises 500."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            # no jwtSecret key
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        request = _make_fake_request(authorization="Bearer some.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    async def test_missing_authorization_header_raises_401(self, mock_get_config):
        """When Authorization header is missing, raises 401."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        request = _make_fake_request(authorization=None)
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    async def test_unexpected_exception_raises_500(self, mock_get_config):
        """Unexpected exception in isJwtTokenValid is our failure: 500, no challenge."""
        mock_get_config.side_effect = RuntimeError("something broke")

        request = _make_fake_request(authorization="Bearer some.token")
        with pytest.raises(HTTPException) as exc_info:
            await isJwtTokenValid(request)
        assert (exc_info.value.status_code, exc_info.value.detail) == (500, "Internal server error")
        assert exc_info.value.headers is None

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_oauth_token_keeps_jwt_user_id(
        self, mock_jwt_decode, mock_get_config
    ):
        """authorization_code tokens keep the real user subject; createdBy must not override it."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {
            "userId": "original-user",
            "tokenType": "oauth",
            "scope": "read",
            "client_id": "client-1",
            "createdBy": "app-owner-id",
        }

        request = _make_fake_request(authorization="Bearer oauth.jwt.token")
        result = await isJwtTokenValid(request)

        assert result["isOAuth"] is True
        assert result["userId"] == "original-user"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_non_oauth_token_no_isOAuth_flag(self, mock_jwt_decode, mock_get_config):
        """Non-OAuth token does not get isOAuth flag set."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.return_value = {"userId": "user-1"}

        request = _make_fake_request(authorization="Bearer normal.jwt.token")
        result = await isJwtTokenValid(request)

        assert "isOAuth" not in result

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_scoped_token_claiming_oauth_gets_no_oauth_fields(
        self, mock_jwt_decode, mock_get_config
    ):
        """A service token cannot pose as an OAuth client or as an org admin."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = [
            JWTError("invalid"),
            {
                "userId": "svc-user",
                "orgId": "org-1",
                "scopes": ["fetch:config"],
                "tokenType": "oauth",
                "scope": "admin",
                "client_id": "svc-client",
                "isOAuth": True,
                "oauthScopes": ["connector:read"],
                "oauthClientId": "svc-client",
                "role": "admin",
            },
        ]

        request = _make_fake_request(authorization="Bearer scoped.oauth.token")
        result = await isJwtTokenValid(request)

        assert result["token_type"] == "scoped"
        assert "isOAuth" not in result
        assert "oauthScopes" not in result
        assert "oauthClientId" not in result
        assert result["role"] == "member"

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.get_config_service")
    @patch("app.api.middlewares.auth.jwt.decode")
    async def test_scoped_token_keeps_service_account_identity(
        self, mock_jwt_decode, mock_get_config
    ):
        """The Slack service-account token's identity claims survive normalization."""
        mock_config_service = AsyncMock()
        mock_config_service.get_config.return_value = {
            "jwtSecret": "regular-secret",
            "scopedJwtSecret": "scoped-secret",
        }
        mock_get_config.return_value = mock_config_service

        mock_jwt_decode.side_effect = [
            JWTError("invalid"),
            {
                "userId": "sa-user",
                "orgId": "org-1",
                "email": "bot@example.com",
                "scopes": ["conversation:create"],
                "isServiceAccount": True,
            },
        ]

        request = _make_fake_request(authorization="Bearer scoped.sa.token")
        result = await isJwtTokenValid(request)

        assert result["userId"] == "sa-user"
        assert result["orgId"] == "org-1"
        assert result["email"] == "bot@example.com"
        assert result["isServiceAccount"] is True


# ---------------------------------------------------------------------------
# authMiddleware
# ---------------------------------------------------------------------------


class TestAuthMiddleware:
    """Tests for authMiddleware()."""

    @pytest.fixture(autouse=True)
    def _node_confirms_sessions(self):
        """Node vouches for every token unless a test patches it to say otherwise."""
        with patch(
            "app.api.middlewares.auth.fetch_caller_role",
            new_callable=AsyncMock,
            return_value=CallerRole(CallerRoleStatus.VALID, "member"),
        ):
            yield

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_success_attaches_user(self, mock_validate):
        """Successful validation attaches payload to request.state.user."""
        payload = {"userId": "user-1", "token_type": "regular", "user": "tok"}
        mock_validate.return_value = payload

        request = _make_fake_request(authorization="Bearer valid.token")
        result = await authMiddleware(request)

        assert result is request
        assert request.state.user == payload

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_http_exception_reraised(self, mock_validate):
        """HTTPException from isJwtTokenValid is re-raised as-is."""
        mock_validate.side_effect = HTTPException(
            status_code=401, detail="Could not validate credentials"
        )

        request = _make_fake_request(authorization="Bearer bad.token")
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)
        assert exc_info.value.status_code == 401
        assert "validate" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_500_exception_reraised(self, mock_validate):
        """HTTPException 500 from config errors is re-raised."""
        mock_validate.side_effect = HTTPException(
            status_code=500, detail="Authentication configuration error"
        )

        request = _make_fake_request(authorization="Bearer bad.token")
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_unexpected_exception_raises_500(self, mock_validate):
        """Unexpected exception in validation is caught and answers our 500, no challenge."""
        mock_validate.side_effect = RuntimeError("unexpected")

        request = _make_fake_request(authorization="Bearer some.token")
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)
        assert (exc_info.value.status_code, exc_info.value.detail) == (500, "Internal server error")
        assert exc_info.value.headers is None

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_session_jwt_admin_role_attached(self, mock_validate):
        """Session JWT with role=admin is stored on request.state.user."""
        payload = {"userId": "user-1", "role": "admin", "token_type": "regular", "user": "tok"}
        mock_validate.return_value = payload

        request = _make_fake_request(authorization="Bearer valid.token")
        await authMiddleware(request)

        assert request.state.user["role"] == "admin"
        assert is_request_admin(request) is True

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_oauth_role_comes_from_node(self, mock_validate, mock_role):
        """OAuth/PAT tokens carry no role claim; Node's live role is used, whatever the scopes."""
        payload = {
            "userId": "user-1",
            "isOAuth": True,
            "oauthScopes": ["agent:read"],
            "token_type": "regular",
        }
        mock_validate.return_value = payload
        mock_role.return_value = CallerRole(CallerRoleStatus.VALID, "admin")

        request = _make_fake_request(authorization="Bearer oauth.token")
        await authMiddleware(request)

        assert request.state.user["role"] == "admin"
        mock_role.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_oauth_token_refused_when_node_cannot_confirm_it(
        self, mock_validate, mock_role
    ):
        """A revoked token must not slip through while Node is unreachable or throttled."""
        from types import SimpleNamespace

        mock_validate.return_value = {"userId": "user-1", "isOAuth": True, "token_type": "regular"}
        mock_role.return_value = CallerRole(CallerRoleStatus.UNKNOWN)

        request = _make_fake_request(authorization="Bearer oauth.token")
        request.state = SimpleNamespace()
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)

        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "5"}
        # Shown to the person as-is: plain words and when to retry, no "access token".
        assert exc_info.value.detail == (
            "We couldn't confirm your sign-in just now. Please try again in a few seconds."
        )
        assert not hasattr(request.state, "user")

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_oauth_token_node_rejects_is_refused(self, mock_validate, mock_role):
        """A revoked PAT or a deleted user's OAuth token must not authenticate here either."""
        mock_validate.return_value = {"userId": "user-1", "isOAuth": True, "token_type": "regular"}
        mock_role.return_value = CallerRole(CallerRoleStatus.REJECTED)

        request = _make_fake_request(authorization="Bearer revoked.pat")
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_service_tokens_never_call_node(self, mock_validate, mock_role):
        mock_validate.return_value = {"userId": "svc", "orgId": "org-1", "token_type": "scoped", "role": "member"}

        await authMiddleware(_make_fake_request(authorization="Bearer tok"))

        mock_role.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("node_role", ["admin", "member"])
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_live_session_passes_with_its_claimed_role(
        self, mock_validate, mock_role, node_role
    ):
        """A session Node confirms passes, and keeps the role its token was issued with."""
        mock_validate.return_value = _session_payload(role="member")
        mock_role.return_value = CallerRole(CallerRoleStatus.VALID, node_role)

        request = _make_fake_request(authorization="Bearer session.token")
        await authMiddleware(request)

        assert request.state.user["role"] == "member"
        mock_role.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_ended_session_is_refused(self, mock_validate, mock_role):
        """Signed out, password changed, locked or deleted: Node refuses it, so do we."""
        from types import SimpleNamespace

        mock_validate.return_value = _session_payload()
        mock_role.return_value = CallerRole(CallerRoleStatus.REJECTED)

        request = _make_fake_request(authorization="Bearer session.token")
        request.state = SimpleNamespace()
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(request)

        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "Your session has ended. Please sign in again."
        assert not hasattr(request.state, "user")

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_session_refused_when_node_cannot_confirm_it(self, mock_validate, mock_role):
        """Node unreachable: an ended session would look live, so none is let through."""
        mock_validate.return_value = _session_payload()
        mock_role.return_value = CallerRole(CallerRoleStatus.UNKNOWN)

        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(_make_fake_request(authorization="Bearer session.token"))

        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "5"}
        assert exc_info.value.detail == (
            "We couldn't confirm your sign-in just now. Please try again in a few seconds."
        )

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_repeat_requests_reuse_nodes_answer(self, mock_validate, mock_role):
        mock_validate.side_effect = lambda _request: _session_payload()
        mock_role.return_value = CallerRole(CallerRoleStatus.VALID, "member")

        for _ in range(3):
            await authMiddleware(_make_fake_request(authorization="Bearer session.token"))

        mock_role.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_reused_refusal_still_refuses(self, mock_validate, mock_role):
        mock_validate.side_effect = lambda _request: _session_payload()
        mock_role.return_value = CallerRole(CallerRoleStatus.REJECTED)

        for _ in range(2):
            with pytest.raises(HTTPException) as exc_info:
                await authMiddleware(_make_fake_request(authorization="Bearer session.token"))
            assert exc_info.value.status_code == 401

        mock_role.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_one_sessions_answer_is_not_used_for_another(self, mock_validate, mock_role):
        mock_validate.side_effect = lambda request: _session_payload(
            token=request.headers["Authorization"][7:]
        )
        mock_role.side_effect = [
            CallerRole(CallerRoleStatus.VALID, "member"),
            CallerRole(CallerRoleStatus.REJECTED),
        ]

        await authMiddleware(_make_fake_request(authorization="Bearer live.session"))
        with pytest.raises(HTTPException) as exc_info:
            await authMiddleware(_make_fake_request(authorization="Bearer ended.session"))

        assert exc_info.value.status_code == 401
        assert mock_role.await_count == 2

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_concurrent_requests_share_one_lookup(self, mock_validate):
        mock_validate.side_effect = lambda _request: _session_payload()
        release = asyncio.Event()
        calls = 0

        async def slow_node(*_args):
            nonlocal calls
            calls += 1
            await release.wait()
            return CallerRole(CallerRoleStatus.VALID, "member")

        with patch("app.api.middlewares.auth.fetch_caller_role", side_effect=slow_node):
            burst = [
                asyncio.ensure_future(
                    authMiddleware(_make_fake_request(authorization="Bearer session.token"))
                )
                for _ in range(5)
            ]
            await asyncio.sleep(0.05)
            release.set()
            await asyncio.gather(*burst)

        assert calls == 1

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_forged_x_is_admin_header_ignored(self, mock_validate):
        """X-Is-Admin on the request does not grant admin."""
        payload = {"userId": "user-1", "role": "member", "token_type": "regular", "user": "tok"}
        mock_validate.return_value = payload

        request = _make_fake_request(authorization="Bearer valid.token")
        request.headers["X-Is-Admin"] = "true"
        request.headers["x-is-admin"] = "true"
        await authMiddleware(request)

        assert request.state.user["role"] == "member"
        assert is_request_admin(request) is False


# ---------------------------------------------------------------------------
# role helpers
# ---------------------------------------------------------------------------


class TestSessionCheckTtl:
    def test_defaults_to_thirty_seconds(self, monkeypatch):
        monkeypatch.delenv("SESSION_CHECK_CACHE_SECONDS", raising=False)
        assert auth_module.session_check_ttl_seconds() == 30.0

    def test_reads_the_environment(self, monkeypatch):
        monkeypatch.setenv("SESSION_CHECK_CACHE_SECONDS", "2")
        assert auth_module.session_check_ttl_seconds() == 2.0

    @pytest.mark.parametrize("raw", ["soon", "-1", "nan", "inf"])
    def test_unusable_values_fall_back_to_the_default(self, monkeypatch, raw):
        monkeypatch.setenv("SESSION_CHECK_CACHE_SECONDS", raw)
        assert auth_module.session_check_ttl_seconds() == 30.0


class TestAuthRoleHelpers:
    def test_normalize_auth_role_admin_variants(self):
        assert normalize_auth_role("admin") == "admin"
        assert normalize_auth_role("ADMIN") == "admin"
        assert normalize_auth_role(" Admin ") == "admin"

    def test_normalize_auth_role_fail_closed(self):
        assert normalize_auth_role(None) == "member"
        assert normalize_auth_role("") == "member"
        assert normalize_auth_role("member") == "member"
        assert normalize_auth_role("superadmin") == "member"
        assert normalize_auth_role(True) == "member"

    def test_is_request_admin_reads_jwt_role_only(self):
        request = MagicMock()
        request.state.user = {"role": "admin"}
        request.headers = {"X-Is-Admin": "false"}
        assert is_request_admin(request) is True

        request.state.user = {"role": "member"}
        request.headers = {"X-Is-Admin": "true"}
        assert is_request_admin(request) is False

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    async def test_resolve_keeps_session_claim_once_node_confirms(self, mock_role):
        mock_role.return_value = CallerRole(CallerRoleStatus.VALID, "member")
        request = _make_fake_request()
        role = await resolve_request_role(request, _session_payload(role="admin"))
        assert role == "admin"
        mock_role.assert_awaited_once()


class TestAdminOnlyScopesFollowTheLiveRole:
    """A personal access token outlives a demotion, so its admin-only scopes count only while Node says its owner is
    an admin. Other tokens keep theirs: consent does not cap scopes by the consenting person's role."""

    @staticmethod
    async def _resolve(role: str, scopes: list[str], client_id: str = "pat-system:org1") -> list[str]:
        payload = {"isOAuth": True, "client_id": client_id, "oauthScopes": list(scopes)}
        with patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock,
                   return_value=CallerRole(CallerRoleStatus.VALID, role)):
            await resolve_request_role(_make_fake_request(), payload)
        return payload["oauthScopes"]

    @pytest.mark.asyncio
    async def test_an_admins_pat_keeps_them(self) -> None:
        assert await self._resolve("admin", ["kb:read", "team:write", "data_explorer:read"]) == [
            "kb:read", "team:write", "data_explorer:read"]

    @pytest.mark.asyncio
    async def test_a_demoted_owners_pat_loses_them_and_keeps_the_rest(self) -> None:
        assert await self._resolve("member", ["kb:read", "team:write", "org:admin", "semantic:read"]) == [
            "kb:read", "semantic:read"]

    @pytest.mark.asyncio
    async def test_a_member_pat_without_them_is_unchanged(self) -> None:
        assert await self._resolve("member", ["kb:read", "agent:execute"]) == ["kb:read", "agent:execute"]

    @pytest.mark.parametrize("client_id", ["client123", "svc-system:org1"])
    @pytest.mark.asyncio
    async def test_any_other_token_of_a_member_keeps_them(self, client_id: str) -> None:
        # An authorization-code or device token from an admin-registered app, a client_credentials or service token.
        assert await self._resolve("member", ["kb:read", "team:write"], client_id) == ["kb:read", "team:write"]

    @staticmethod
    def _node_source(path: str) -> str:
        return (Path(__file__).resolve().parents[6] / "backend/nodejs/apps/src/modules/oauth_provider" / path).read_text()

    def test_the_list_matches_the_node_api(self) -> None:
        block = re.search(r"export const AdminOnlyScopes = new Set<string>\(\[(.*?)\]\)",
                          self._node_source("config/scopes.config.ts"), re.S).group(1)
        assert set(re.findall(r"'([^']+)'", block)) == auth_module.ADMIN_ONLY_TOKEN_SCOPES

    def test_the_pat_prefix_matches_the_node_api(self) -> None:
        node = re.search(r"export const PAT_APP_CLIENT_ID_PREFIX = '([^']+)'",
                         self._node_source("constants/constants.ts")).group(1)
        assert node == auth_module.PAT_CLIENT_ID_PREFIX


# ---------------------------------------------------------------------------
# get_config_service
# ---------------------------------------------------------------------------


class TestGetConfigService:
    """Tests for get_config_service()."""

    @pytest.mark.asyncio
    async def test_returns_config_service_from_container(self):
        """get_config_service extracts config_service from request.app.container."""
        fake_config_service = MagicMock()
        request = MagicMock()
        request.app.container.config_service.return_value = fake_config_service

        result = await get_config_service(request)

        assert result is fake_config_service
        request.app.container.config_service.assert_called_once()


# ---------------------------------------------------------------------------
# service_token_org
# ---------------------------------------------------------------------------


class TestServiceTokenOrg:
    def test_service_token_org_returns_claim(self):
        claims = {"orgId": "org-1", "scopes": ["document:parse"]}
        assert service_token_org(claims) == "org-1"
        assert service_token_org(claims, "org-1") == "org-1"
        assert service_token_org(claims, "") == "org-1"

    def test_service_token_org_missing_claim_is_401(self):
        with pytest.raises(HTTPException) as exc_info:
            service_token_org({"scopes": ["document:parse"]}, "org-1")
        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "Token missing orgId"

    def test_service_token_org_mismatch_is_403(self):
        with pytest.raises(HTTPException) as exc_info:
            service_token_org({"orgId": "org-1"}, "org-2")
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "org_id does not match the service token"


class TestKnowledgeLimitClaim:
    """What a connected app may see rides on its OAuth / personal access token."""

    def test_an_oauth_token_carries_its_limit_with_only_string_ids(self) -> None:
        payload = auth_module._normalize_regular_payload({
            "userId": "u", "tokenType": "oauth", "scope": "kb:read", "client_id": "c",
            "knowledgeLimit": {"apps": ["a", 7, ""], "records": "not-a-list"},
        }, "tok")
        assert auth_module.connection_limit(payload) == {"apps": ["a"], "recordGroups": [], "records": []}

    def test_an_oauth_token_without_the_claim_sees_everything(self) -> None:
        payload = auth_module._normalize_regular_payload(
            {"userId": "u", "tokenType": "oauth", "scope": "kb:read", "client_id": "c"}, "tok",
        )
        assert auth_module.connection_limit(payload) is None

    @pytest.mark.parametrize("limit", ["a", ["a"], 7, 0, "", [], False, {}])
    def test_a_limit_that_cannot_be_read_reaches_nothing(self, limit: object) -> None:
        nothing = {"apps": [], "recordGroups": [], "records": []}
        payload = auth_module._normalize_regular_payload({
            "userId": "u", "tokenType": "oauth", "scope": "kb:read", "client_id": "c", "knowledgeLimit": limit,
        }, "tok")
        assert auth_module.connection_limit(payload) == nothing
        if limit != {}:
            assert auth_module.connection_limit({"knowledgeLimit": limit}) == nothing

    def test_an_oauth_token_whose_limit_is_null_sees_everything(self) -> None:
        payload = auth_module._normalize_regular_payload({
            "userId": "u", "tokenType": "oauth", "scope": "kb:read", "client_id": "c", "knowledgeLimit": None,
        }, "tok")
        assert auth_module.connection_limit(payload) is None

    def test_a_session_token_cannot_carry_a_limit(self) -> None:
        """Node signs the claim only into OAuth tokens; a session never has one."""
        payload = auth_module._normalize_regular_payload(
            {"userId": "u", "knowledgeLimit": {"apps": ["a"]}}, "tok",
        )
        assert "knowledgeLimit" not in payload
        assert auth_module.connection_limit(payload) is None

    def test_a_service_token_drops_the_claim(self) -> None:
        payload = auth_module._normalize_scoped_payload({"knowledgeLimit": {"apps": ["a"]}}, "tok")
        assert auth_module.connection_limit(payload) is None


class TestServiceIdentityClaim:
    """Node marks a client_credentials token that acts as a service account."""

    @staticmethod
    def _client_credentials(**claims: object) -> dict:
        return auth_module._normalize_regular_payload({
            "userId": "c", "client_id": "c", "createdBy": "svc", "tokenType": "oauth",
            "scope": "kb:read", **claims,
        }, "tok")

    def test_a_client_credentials_token_keeps_the_marker(self) -> None:
        payload = self._client_credentials(actsAsServiceAccount=True)
        assert payload["userId"] == "svc"
        assert payload[auth_module.SERVICE_IDENTITY_CLAIM] is True

    def test_only_a_literal_true_counts(self) -> None:
        assert self._client_credentials(actsAsServiceAccount="true")[auth_module.SERVICE_IDENTITY_CLAIM] is False
        assert self._client_credentials()[auth_module.SERVICE_IDENTITY_CLAIM] is False

    def test_a_user_grant_cannot_carry_it(self) -> None:
        """The token speaks as the person in userId, whatever its app acts as."""
        payload = auth_module._normalize_regular_payload({
            "userId": "u", "client_id": "c", "createdBy": "svc", "tokenType": "oauth",
            "scope": "kb:read", "actsAsServiceAccount": True,
        }, "tok")
        assert auth_module.SERVICE_IDENTITY_CLAIM not in payload

    def test_a_session_token_cannot_carry_it(self) -> None:
        payload = auth_module._normalize_regular_payload({"userId": "u", "actsAsServiceAccount": True}, "tok")
        assert auth_module.SERVICE_IDENTITY_CLAIM not in payload

    def test_a_service_token_drops_it(self) -> None:
        payload = auth_module._normalize_scoped_payload({"actsAsServiceAccount": True}, "tok")
        assert auth_module.SERVICE_IDENTITY_CLAIM not in payload


class TestPersonalAccessTokenLimitFromNode:
    """A PAT reaches what its owner set last, as Node reports it; an OAuth app token keeps its signed limit."""

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_personal_access_token_takes_the_limit_its_owner_set_last(
        self, mock_validate, mock_role
    ) -> None:
        """A PAT's signed claim is the limit it was issued with; its owner may have changed it since."""
        mock_validate.return_value = {
            "userId": "user-1",
            "isOAuth": True,
            "token_type": "regular",
            "knowledgeLimit": {"apps": ["old-app"], "recordGroups": [], "records": []},
        }
        mock_role.return_value = CallerRole(
            CallerRoleStatus.VALID,
            "member",
            knowledge_limit={"apps": ["new-app", "", 3], "recordGroups": "rg", "records": ["r-1"]},
            knowledge_limit_given=True,
        )

        request = _make_fake_request(authorization="Bearer phpat_token")
        await authMiddleware(request)

        assert connection_limit(request.state.user) == {
            "apps": ["new-app"],
            "recordGroups": [],
            "records": ["r-1"],
        }

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_personal_access_token_widened_to_everything(self, mock_validate, mock_role) -> None:
        mock_validate.return_value = {
            "userId": "user-1",
            "isOAuth": True,
            "token_type": "regular",
            "knowledgeLimit": {"apps": ["old-app"], "recordGroups": [], "records": []},
        }
        mock_role.return_value = CallerRole(
            CallerRoleStatus.VALID, "member", knowledge_limit=None, knowledge_limit_given=True
        )

        request = _make_fake_request(authorization="Bearer phpat_token")
        await authMiddleware(request)

        assert connection_limit(request.state.user) is None

    @pytest.mark.asyncio
    @patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock)
    @patch("app.api.middlewares.auth.isJwtTokenValid")
    async def test_oauth_app_token_keeps_its_signed_limit(self, mock_validate, mock_role) -> None:
        """Node sends no limit for an OAuth app's token: the one its user agreed to stays."""
        claim = {"apps": ["app-1"], "recordGroups": [], "records": []}
        mock_validate.return_value = {
            "userId": "user-1",
            "isOAuth": True,
            "token_type": "regular",
            "knowledgeLimit": dict(claim),
        }
        mock_role.return_value = CallerRole(CallerRoleStatus.VALID, "member")

        request = _make_fake_request(authorization="Bearer oauth.token")
        await authMiddleware(request)

        assert connection_limit(request.state.user) == claim
