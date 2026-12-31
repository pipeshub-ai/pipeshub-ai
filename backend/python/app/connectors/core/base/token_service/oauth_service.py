import base64
import hashlib
import json
import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote_plus, urlencode

from aiohttp import ClientSession, ClientTimeout

import app.utils.cluster_refresh_lock as refresh_locks
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigurationService,
    update_config_changed,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.token_service.refresh_store import (
    credentials_mutator,
    stored_refresh_token,
)
from app.connectors.sources.web.address_guard import guarded_session_kwargs
from app.utils.cluster_refresh_lock import (
    TOKEN_REQUEST_TIMEOUT_SECONDS,
    cluster_refresh_lock,
    refresh_lock_key,
)
from app.utils.encryption.encryption_service import DecryptionError, SecretUnavailable
from app.utils.logging_fields import log_event, log_once
from app.utils.oauth_errors import (
    MAX_TOKEN_LIFETIME_S,
    is_permanent_grant_rejection,
    oauth_error_code,
)
from app.utils.url_fetcher import private_addresses_blocked

logger = logging.getLogger(__name__)

REVOKE_TIMEOUT_SECONDS = 10


class GrantType(Enum):
    """OAuth 2.0 Grant Types"""
    AUTHORIZATION_CODE = "authorization_code"
    CLIENT_CREDENTIALS = "client_credentials"
    REFRESH_TOKEN = "refresh_token"
    IMPLICIT = "implicit"
    PASSWORD = "password"

class TokenType(Enum):
    """Token Types"""
    BEARER = "Bearer"
    MAC = "MAC"


class RefreshTokenInvalidError(Exception):
    """The OAuth provider permanently rejected the refresh token (expired or
    revoked). Retrying cannot succeed — the user must re-authenticate."""

    refresh_reason = "invalid_grant"


class RefreshConfigError(ValueError):
    """A refresh cannot start: the stored config or the OAuth client credentials are missing."""

    refresh_reason = "config_missing"


class TokenResponseError(ValueError):
    """The token endpoint answered success without an access token: a wrong token URL or provider setup."""

    refresh_reason = "no_access_token"


def _require_access_token(data: object) -> None:
    if not isinstance(data, dict) or "access_token" not in data:
        raise TokenResponseError("OAuth token response missing required 'access_token' field. ")


class OAuthStateError(ValueError):
    """The callback is not for the sign-in in progress: its state is stale, replayed or forged, or its code was used.
    Nothing was exchanged or saved. The client sent an expired or spent state or code, so it is the request's fault."""

    log_error_class = "bad_request"


class OAuthStoreUnavailableError(Exception):
    """Our own config or graph store failed while saving a sign-in or a connector's settings, so they were not recorded
    (a provider's sign-in itself did not fail)."""

    log_error_class = "unavailable"


# RFC 6749 4.1.2: a code lives at most 10 minutes. The claim only has to outlast one exchange; used_codes guards replays.
_CODE_CLAIM_TTL_SECONDS = 600
# Past the refresh lock's TTL, so a sign-in's save waits out any refresh that holds the lock.
SIGN_IN_LOCK_MARGIN_SECONDS = 5.0


def _code_claim_path(credentials_path: str, code: str) -> str:
    # Hashed: the code is a credential. Outside credentials_path, whose /services/toolsets/ prefix is scanned as records.
    # Under /services/oauth/, which the connectors service may write on the PostgreSQL store (platform.kv_may).
    return "/services/oauth/code-claims/" + hashlib.sha256(f"{credentials_path}\n{code}".encode()).hexdigest()


async def read_oauth_config(config_service: ConfigurationService, path: str) -> dict[str, Any]:
    """The config at ``path`` ({} when unset). A store that did not answer is an OAuthStoreUnavailableError; a value
    that is there but cannot be read (a changed SECRET_KEY) raises SecretUnavailable (503): it is never read as unset,
    since a save built on that would write over it."""
    try:
        config = await _read_unless_undecodable(config_service, path)
    except SecretUnavailable:
        raise
    except Exception as e:
        raise OAuthStoreUnavailableError("The OAuth config could not be read") from e
    return config if isinstance(config, dict) else {}


async def read_oauth_app_list(config_service: ConfigurationService, path: str) -> list[dict[str, Any]]:
    """The OAuth app list at ``path`` ([] when unset or undecodable). A failed read is raised as it is, for the caller
    to class."""
    apps = await _read_unless_undecodable(config_service, path)
    return apps if isinstance(apps, list) else []


async def _read_unless_undecodable(config_service: ConfigurationService, path: str) -> object:
    """The value at ``path``, or None when unset. A value that does not decode as this store's format reads as unset;
    one that cannot be decrypted (a changed SECRET_KEY) raises SecretUnavailable (503), and so does any other failure."""
    try:
        return await config_service.get_config(path, raise_on_error=True)
    except SecretUnavailable:
        raise  # stored but unreadable is never unset: a save built on that would write over it
    except (ValueError, DecryptionError):
        return None


class MalformedTokenError(ValueError):
    """A token field is not what OAuth defines (a provider's answer or a saved record). Names the field, never its value."""

    refresh_reason = "malformed_token"

    def __init__(self, field_name: str) -> None:
        super().__init__(f"OAuth token field '{field_name}' is malformed")
        self.field_name = field_name


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _timestamp(value: object) -> datetime:
    """created_at in OAuthToken's convention, a naive local datetime: ISO 8601 text, a Unix time (GitLab) or a datetime."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            value = datetime.fromtimestamp(value)
        # is_expired compares with the naive datetime.now(): an aware value would raise TypeError there.
        # Converting goes through UTC, so an offset at either end of datetime's range overflows.
        if isinstance(value, datetime) and value.tzinfo:
            value = value.astimezone().replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        value = None  # their text quotes the value
    if not isinstance(value, datetime):
        raise MalformedTokenError("created_at")
    return value


def _seconds(field_name: str, value: object) -> int | float:
    if isinstance(value, str):
        try:
            value = int(value)  # some providers send "3599"
        except ValueError:
            pass
    # NaN compares false and inf is past the bound, so both fail here too.
    if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= MAX_TOKEN_LIFETIME_S:
        return value
    raise MalformedTokenError(field_name)


class OAuthTokenRequestError(Exception):
    """The token endpoint refused a request. `error_code` is the RFC 6749 `error` it sent, if any."""

    def __init__(self, message: str, *, status: int, error_code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code


def _body_error_code(text: str) -> Optional[str]:
    """The RFC 6749 `error` of a JSON or form-encoded (GitHub's default) token endpoint body."""
    try:
        return oauth_error_code(json.loads(text))
    except (ValueError, RecursionError):
        return oauth_error_code({k: v[0] for k, v in parse_qs(text).items()})


_SERVICENOW_TOKEN_ENDPOINT = "oauth_token.do"

# servicenow specific check for refresh token rejection
def _is_servicenow_refresh_rejection(error: OAuthTokenRequestError, token_url: str) -> bool:
    """ServiceNow reports a dead refresh token as 401 server_error/access_denied"""
    if _SERVICENOW_TOKEN_ENDPOINT not in token_url.lower():
        return False
    if error.status != HttpStatusCode.UNAUTHORIZED.value:
        return False
    lowered = str(error).lower()
    return "server_error" in lowered and "access_denied" in lowered


_ZOOM_TOKEN_ENDPOINT = "zoom.us/oauth/token"


def _is_zoom_refresh_rejection(error: OAuthTokenRequestError, token_url: str) -> bool:
    """Zoom replaces the refresh token at each refresh and refuses a replaced, revoked or removed-app one with
    401 and ``invalid_request`` ("Invalid Token!"), a code RFC 6749 gives to a malformed request."""
    return (
        _ZOOM_TOKEN_ENDPOINT in token_url.lower()
        and error.status == HttpStatusCode.UNAUTHORIZED.value
        and error.error_code == "invalid_request"
    )


def _is_permanent_refresh_rejection(error: OAuthTokenRequestError, token_url: str) -> bool:
    return (
        is_permanent_grant_rejection(str(error), error.error_code, status=error.status)
        or _is_servicenow_refresh_rejection(error, token_url)
        or _is_zoom_refresh_rejection(error, token_url)
    )


@dataclass
class OAuthConfig:
    """OAuth Configuration"""
    client_id: str
    client_secret: str
    redirect_uri: str
    authorize_url: str
    token_url: str
    tenant_id: Optional[str] = None
    scope: Optional[str] = None
    state: Optional[str] = None
    response_type: str = "code"
    grant_type: GrantType = GrantType.AUTHORIZATION_CODE
    additional_params: Dict[str, Any] = field(default_factory=dict)
    token_access_type: Optional[str] = None
    scope_parameter_name: str = "scope"  # Parameter name for scopes in authorization URL (e.g., "scope", "user_scope", "resource")
    token_response_path: Optional[str] = None  # Optional: path to extract token from nested response (e.g., "authed_user" for Slack)
    # RFC 8414 name for how the token endpoint takes client credentials; set by get_oauth_config.
    token_endpoint_auth_method: str = "client_secret_post"
    # A person's own connector, whose token URL may be an address they typed: public addresses only.
    public_only: bool = False
    # Seconds to assume a token lasts when the provider's response gives no expires_in. Without
    # one a token is never refreshed ahead of time, only after the provider rejects it.
    default_expires_in: Optional[int] = None
    # RFC 7009 endpoint; None when the vendor has none.
    revocation_url: Optional[str] = None

    def generate_state(self) -> str:
        """Generate random state for CSRF protection"""
        self.state = secrets.token_urlsafe(32)
        return self.state

    def normalize_token_response(self, response: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalize token response if token_response_path is configured.
        Args:
            response: Raw token response from OAuth provider

        Returns:
            Normalized token dictionary compatible with OAuthToken.from_dict()
        """
        if not self.token_response_path or not isinstance(response, dict):
            return response  # a non-object body is _require_access_token's to reject

        # Extract from nested path (e.g., response["authed_user"])
        nested_data = response.get(self.token_response_path)
        if not isinstance(nested_data, dict):
            # Fallback to top-level if path doesn't exist (backward compatible)
            return response

        # Start with nested data (this is where the token should be)
        normalized = nested_data.copy()

        # Ensure access_token exists - check nested first, then top-level as fallback
        if "access_token" not in normalized:
            # Try top-level as fallback
            if "access_token" in response:
                normalized["access_token"] = response["access_token"]
            else:
                # If still not found, return original response to avoid breaking
                return response

        # Merge other useful fields from top-level if not in nested
        for field_name in ["scope", "token_type", "expires_in", "refresh_token", "refresh_token_expires_in"]:
            if field_name not in normalized and field_name in response:
                normalized[field_name] = response[field_name]

        # Extract team_id from team.id if present (Slack-specific)
        if "team" in response and isinstance(response.get("team"), dict):
            normalized["team_id"] = response["team"].get("id")

        return normalized


@dataclass
class OAuthToken:
    """OAuth Token representation"""
    access_token: str
    token_type: str = "Bearer"
    expires_in: Optional[int] = None
    refresh_token: Optional[str] = None
    refresh_token_expires_in: Optional[int] = None  # used by Microsoft/OneDrive
    scope: Optional[str] = None
    id_token: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    uid: Optional[str] = None   # used for dropbox
    account_id: Optional[str] = None
    team_id: Optional[str] = None
    id: Optional[str] = None  # Salesforce identity URL, ending in /<orgId>/<userId>
    # Notion's token response names the workspace signed in to. Read at sign-in only: not part of to_dict.
    workspace_id: Optional[str] = None
    workspace_name: Optional[str] = None

    @property
    def is_expired(self) -> bool:
        """Check if token is expired"""
        if not self.expires_in:
            return False
        expiry_time = self.created_at + timedelta(seconds=self.expires_in)
        return datetime.now() >= expiry_time

    @property
    def expires_at_epoch(self) -> Optional[int]:
        """Get token expiration time"""
        if not self.expires_in:
            return None
        return int((self.created_at + timedelta(seconds=self.expires_in)).timestamp())

    def to_dict(self) -> Dict[str, Any]:
        """Convert token to dictionary"""
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
            "refresh_token_expires_in": self.refresh_token_expires_in,
            "scope": self.scope,
            "id_token": self.id_token,
            "created_at": self.created_at.isoformat(),
            "uid": self.uid,
            "account_id": self.account_id,
            "team_id": self.team_id,
            "id": self.id,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'OAuthToken':
        """Create token from dictionary, filtering out unknown fields"""
        # Make a shallow copy to avoid mutating the caller's dict
        data = dict(data)
        for name in ("created_at", "expires_in", "refresh_token_expires_in"):
            if name in data and _is_empty(data[name]):
                del data[name]  # empty is absent: created_at defaults to now, the others to None
        if "created_at" in data:
            data["created_at"] = _timestamp(data["created_at"])
        if "expires_in" in data:
            data["expires_in"] = _seconds("expires_in", data["expires_in"])
        if "refresh_token_expires_in" in data:
            try:
                data["refresh_token_expires_in"] = _seconds("refresh_token_expires_in", data["refresh_token_expires_in"])
            except MalformedTokenError:
                # Nothing reads it, and raising would lock out a saved record that works today.
                data["refresh_token_expires_in"] = None
                if log_once("oauth_service:field_ignored:refresh_token_expires_in", 3600):
                    log_event(logger, "oauth_token.field_ignored", level=logging.WARNING, field="refresh_token_expires_in")
        # Filter to only known fields to handle varying OAuth provider responses
        known_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered_data = {k: v for k, v in data.items() if k in known_fields}
        token = cls(**filtered_data)
        if token.expires_in:
            try:
                token.created_at + timedelta(seconds=token.expires_in)  # is_expired's sum: a time at datetime's edge overflows
            except OverflowError:
                raise MalformedTokenError("created_at") from None
        return token


def with_default_expiry(token: OAuthToken, config: object) -> OAuthToken:
    """Give a token the provider sent without an expiry the config's default lifetime, if it has one."""
    default = getattr(config, "default_expires_in", None)
    if token.expires_in is None and isinstance(default, int) and default > 0:
        token.expires_in = default
    return token


class OAuthProvider:
    """OAuth Provider for handling OAuth 2.0 flows"""

    def __init__(
        self, config: OAuthConfig, configuration_service: ConfigurationService, credentials_path: str, connector_name: Optional[str] = None,
        *, refresh_token_of: Optional[Callable[[dict], Optional[str]]] = None,
        sign_in_fields: Optional[dict[str, Any]] = None,
    ) -> None:
        # Fields that describe the credential a sign-in stores (who set it, its version), written in the same write
        # as its tokens: a record whose tokens are new but whose fields describe the old ones must never be stored.
        self._sign_in_fields = dict(sign_in_fields or {})
        # Set when a callback repeats one whose exchange was already saved: the sign-in fields stored then, which
        # describe the tokens returned (this call's ``sign_in_fields`` were never written).
        self.replayed_sign_in: Optional[dict[str, Any]] = None
        # The record's sign-in (state and used codes) as the last callback read or left it: while the record still holds
        # exactly this, no other sign-in took its place.
        self.stored_sign_in: dict[str, Any] = {}
        # Where the record at ``credentials_path`` keeps its refresh token, for a record that keeps it elsewhere than
        # ``credentials.refresh_token``: the refresh is stored only while the record still holds the token it used.
        self._refresh_token_of = refresh_token_of or stored_refresh_token
        self.config = config
        self.configuration_service = configuration_service
        self._session: Optional[ClientSession] = None
        self.credentials_path = credentials_path
        self.token = None
        self.connector_name = connector_name

    @property
    async def session(self) -> ClientSession:
        """Get or create aiohttp session"""
        if self._session is None or self._session.closed:
            # GitHub's token endpoint sends a ~9 KB Content-Security-Policy header;
            # aiohttp refuses any header over 8190 bytes by default.
            # An administrator's token URL gets the deployment's rule for such hosts (this server,
            # link-local and cloud metadata never); a person's own connector, public https only.
            # Every request is https, redirects included: each carries the client secret, a code or a token,
            # and a destination saved as http (or a 307 to one) would send them in the clear.
            # A total timeout well inside the refresh lock's TTL: a token request still running when the lock expired
            # would let another process spend the same refresh token.
            self._session = ClientSession(
                timeout=ClientTimeout(total=TOKEN_REQUEST_TIMEOUT_SECONDS),
                max_field_size=32 * 1024,
                **guarded_session_kwargs(
                    allow_private=not private_addresses_blocked(), public_https_only=self.config.public_only,
                    https_only=True, operator_proxy=not self.config.public_only,
                ),
            )
        return self._session

    async def close(self) -> None:
        """Close the aiohttp session"""
        if self._session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> "OAuthProvider":
        """Async context manager entry"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit"""
        await self.close()

    def _get_authorization_url(self,state: str, **kwargs) -> str:
        """Generate authorization URL"""
        params = {
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "response_type": self.config.response_type,
            "token_access_type": self.config.token_access_type,
            "state": state
        }

        # Use configurable scope parameter name (defaults to "scope")
        scope_param_name = getattr(self.config, 'scope_parameter_name', 'scope')
        if self.config.scope:
            params[scope_param_name] = self.config.scope

        params.update(self.config.additional_params)
        params.update(kwargs)

        # urlencode writes None as the text "None", so an unset optional parameter
        # (token_access_type is Dropbox's, unset for every other provider) is left out.
        params = {key: value for key, value in params.items() if value is not None}

        return f"{self.config.authorize_url}?{urlencode(params)}"

    def _client_auth(self, data: dict) -> dict:
        """Put the client credentials where the token endpoint takes them: into ``data``, or the returned headers."""
        use_basic_auth = (
            self.config.token_endpoint_auth_method == "client_secret_basic"
            or self.config.additional_params.get("use_basic_auth", False)
        )
        if not use_basic_auth:
            data["client_id"] = self.config.client_id
            data["client_secret"] = self.config.client_secret
        elif not self.config.client_secret:
            # A public PKCE client has no secret to put in a Basic header; Airtable
            # forbids the header then and requires client_id in the body instead.
            data["client_id"] = self.config.client_id

        headers = {}
        if use_basic_auth and self.config.client_secret:
            # RFC 6749 section 2.3.1: form-encode each part, so a ":" in the id can't move the split.
            client_id = quote_plus(self.config.client_id, safe="")
            client_secret = quote_plus(self.config.client_secret, safe="")
            credentials = f"{client_id}:{client_secret}"
            encoded_credentials = base64.b64encode(credentials.encode()).decode()
            headers["Authorization"] = f"Basic {encoded_credentials}"

            # Add Notion-specific version header if present
            if "notion_version" in self.config.additional_params:
                headers["Notion-Version"] = self.config.additional_params["notion_version"]
        return headers

    async def _make_token_request(self, data: dict) -> dict:
        """Helper to make a token request, handling different auth methods."""
        use_json_body = self.config.additional_params.get("use_json_body", False)
        headers = self._client_auth(data)
        session = await self.session

        # Prepare POST request kwargs (JSON or form-encoded)
        post_kwargs = {"headers": headers}
        if use_json_body:
            headers["Content-Type"] = "application/json"
            post_kwargs["json"] = data
        else:
            post_kwargs["data"] = data

        # Make token request
        async with session.post(self.config.token_url, **post_kwargs) as response:
            # Check for error status codes (4xx and 5xx)
            if response.status >= HttpStatusCode.BAD_REQUEST.value:
                # Get detailed error info for debugging
                error_text = await response.text()
                # Log detailed error but mask sensitive data
                FIRST_8_CHARS = 8
                masked_client_id = self.config.client_id[:FIRST_8_CHARS] + "..." if len(self.config.client_id) > FIRST_8_CHARS else "***"
                error_msg = (
                    f"OAuth token request failed with status {response.status}. "
                    f"Token URL: {self.config.token_url}, "
                    f"Redirect URI: {self.config.redirect_uri}, "
                    f"Client ID (masked): {masked_client_id}, "
                    f"Response: {error_text}"
                )
                raise OAuthTokenRequestError(
                    error_msg, status=response.status, error_code=_body_error_code(error_text),
                )

            response.raise_for_status()
            # Handle both JSON and form-encoded responses
            content_type = response.headers.get('Content-Type', '').lower()
            if 'application/json' in content_type:
                token_data = await response.json()
                # Slack answers a rejected grant with HTTP 200 and ok=false, so the
                # status check above never sees it.
                if isinstance(token_data, dict) and token_data.get("ok") is False:
                    raise OAuthTokenRequestError(
                        f"OAuth token request was rejected by {self.config.token_url}: "
                        f"{token_data.get('error') or 'unknown_error'}",
                        status=response.status,
                        error_code=oauth_error_code(token_data),
                    )
                return token_data
            elif 'application/x-www-form-urlencoded' in content_type or 'text/plain' in content_type:
                text_response = await response.text()
                parsed_data = parse_qs(text_response, keep_blank_values=True)
                token_data = {key: values[0] if values else None for key, values in parsed_data.items()}
                # GitHub answers a refused grant with HTTP 200 and a form-encoded `error`.
                if error_code := oauth_error_code(token_data):
                    raise OAuthTokenRequestError(
                        f"OAuth token request was rejected by {self.config.token_url}: {error_code}",
                        status=response.status,
                        error_code=error_code,
                    )
                return token_data
            else:
                return await response.json()

    async def exchange_code_for_token(self, code: str, state: Optional[str] = None, code_verifier: Optional[str] = None) -> OAuthToken:
        # Note: State validation is handled in handle_callback, not here
        # This method only exchanges the code for a token

        data = {
            "grant_type": GrantType.AUTHORIZATION_CODE.value,
            "code": code,
            "redirect_uri": self.config.redirect_uri,
        }

        if code_verifier:
            data["code_verifier"] = code_verifier
        token_data = await self._make_token_request(data)
        # Normalize only if configured (backward compatible)
        normalized_data = self.config.normalize_token_response(token_data)

        _require_access_token(normalized_data)
        token = OAuthToken.from_dict(normalized_data)
        return with_default_expiry(token, self.config)

    async def refresh_access_token(self, refresh_token: str, *, persist: bool = True) -> OAuthToken:
        """Refresh access token using refresh token. ``persist=False``: the caller stores the token itself
        (a control-plane binding, CPD-8), so ``credentials_path`` is not written."""
        data = {
            "grant_type": GrantType.REFRESH_TOKEN.value,
            "refresh_token": refresh_token,
        }

        try:
            token_data = await self._make_token_request(data)
        except OAuthTokenRequestError as e:
            error_str = str(e)
            if _is_permanent_refresh_rejection(e, self.config.token_url):
                code = f" ({e.error_code})" if e.error_code else ""
                raise RefreshTokenInvalidError(f"Refresh token rejected by provider — expired or revoked; re-authentication is required{code}. {error_str}") from e
            # Bare 403 stays transient — may be a WAF block, not a dead token
            if e.status == HttpStatusCode.FORBIDDEN.value:
                raise Exception(f"Token refresh failed with 403 Forbidden. This usually means the refresh token has expired or is invalid. {error_str}") from e
            raise

        # Normalize only if configured (backward compatible)
        normalized_data = self.config.normalize_token_response(token_data)
        _require_access_token(normalized_data)
        # Create new token with current timestamp
        token = with_default_expiry(OAuthToken.from_dict(normalized_data), self.config)

        # Handle different OAuth providers:
        # - Google: doesn't return refresh_token on refresh, so preserve the old one
        # - Atlassian: returns a NEW refresh_token (rotating refresh tokens), so use the new one
        # - Other providers: use new refresh_token if provided, otherwise preserve old one

        # If no new refresh_token was returned, preserve the old one
        # This handles Google and other providers that don't return refresh_token on refresh
        if not token.refresh_token:
            token.refresh_token = refresh_token

        if not persist:
            return token

        # Update the stored credentials with the new token

        # Best effort: callers verify the write and retry it. A copy, because
        # get_config hands back the cached dict and a failed write must not change it.
        # A store that refuses the write (ConnectionError) must not lose the new token, which may
        # carry a rotated refresh token, before the caller's retry can save it.
        try:
            # Only into the record whose credentials still hold the refresh token this refresh used: a record removed
            # meanwhile is not created again, and a newer sign-in is not overwritten (the caller then sees the stored ones).
            await self.configuration_service.update_config(
                self.credentials_path, credentials_mutator(token.to_dict(), refresh_token, None, self._refresh_token_of),
            )
        except (ConnectionError, ConfigConflict) as e:
            # A conflict: the record kept changing under every attempt (each re-read the record and re-applied the
            # token only while it still held the refresh token this refresh used). The new token is returned, not
            # dropped: the caller's verified save tries again, and a newer sign-in stays.
            logger.warning(
                "Saving the refreshed OAuth token failed; the caller retries the save",
                extra={"error_type": type(e).__name__},
            )

        return token

    async def ensure_valid_token(self) -> OAuthToken:
        """Ensure we have a valid (non-expired) token"""
        if not self.token:
            raise ValueError("No token found. Please authenticate first.")

        if self.token.is_expired and self.token.refresh_token:
            # Refresh the token
            self.token = await self.refresh_access_token(self.token.refresh_token)
        elif self.token.is_expired:
            raise ValueError("Token expired and no refresh token available. Please re-authenticate.")

        return self.token

    async def revoke_at_vendor(self, token: str, token_type_hint: str = "refresh_token") -> bool:
        """Revoke the grant at the vendor (RFC 7009). True on 200; False on anything else, never raises.

        Best-effort and not retried: a failure only leaves a grant the vendor expires on its own.
        """
        url = self.config.revocation_url
        if not url or not token:
            return False
        try:
            data = {"token": token, "token_type_hint": token_type_hint}
            headers = self._client_auth(data)
            session = await self.session
            async with session.post(
                url, data=data, headers=headers, timeout=ClientTimeout(total=REVOKE_TIMEOUT_SECONDS),
            ) as response:
                if response.status == HttpStatusCode.SUCCESS.value:
                    return True
                logger.warning("Vendor revoke answered HTTP %s", response.status)
                return False
        except Exception as exc:
            # The exception text can carry the request body; only its type is logged.
            logger.warning("Vendor revoke failed: %s", type(exc).__name__)
            return False

    async def revoke_token(self) -> bool:
        """Revoke access token"""
        # Default implementation - override in specific providers
        await self.configuration_service.update_config(
            self.credentials_path, lambda current: {**current, 'credentials': None} if isinstance(current, dict) else NO_CHANGE,
        )
        return True


    def _gen_code_verifier(self, n: int = 64) -> str:
        v = base64.urlsafe_b64encode(os.urandom(n)).decode().rstrip("=")
        return v

    def _gen_code_challenge(self, verifier: str) -> str:
        s256 = hashlib.sha256(verifier.encode()).digest()
        return base64.urlsafe_b64encode(s256).decode().rstrip("=")

    async def start_authorization(self, *, return_to: Optional[str] = None, use_pkce: bool = True, **extra) -> str:
        state = self.config.generate_state()
        session_data: Dict[str, Any] = {
            "created_at": datetime.utcnow().isoformat(),
            "state": state,
            "used_codes": []  # Start fresh with empty used_codes for new auth flow
        }
        if use_pkce:
            code_verifier = self._gen_code_verifier()
            code_challenge = self._gen_code_challenge(code_verifier)
            session_data.update({
                "code_verifier": code_verifier,
                "pkce": True,
                "return_to": return_to
            })
            extra.update({
                "code_challenge": code_challenge,
                "code_challenge_method": "S256"
            })
        # Replace entire oauth session data - this clears any old state, codes, etc.
        # This is important for re-authentication to ensure fresh start
        await self.configuration_service.update_config(
            self.credentials_path, lambda current: {**(current if isinstance(current, dict) else {}), 'oauth': session_data},
        )
        return self._get_authorization_url(state=state, **extra)

    async def _under_refresh_lock(self, write: Callable[[], Awaitable[bool]]) -> bool:
        """Run ``write`` under the credential's refresh lock where it has one, waiting longer than the lock's TTL: a
        refresh that holds it then ends, or its lock expires, before the wait does. Raises RefreshLockTimeoutError, having
        written nothing, only when other holders keep taking it."""
        key = refresh_lock_key(self.credentials_path)
        if key is None:
            return await write()
        async with cluster_refresh_lock(
            self.configuration_service, key, wait_seconds=refresh_locks.CLUSTER_LOCK_TTL_SECONDS + SIGN_IN_LOCK_MARGIN_SECONDS,
        ):
            return await write()

    async def _save_sign_in(self, credentials: dict, oauth: dict, state: str) -> bool:
        """Store a sign-in's credentials under the credential's refresh lock, so a refresh that read the old refresh token
        re-reads after this write and keeps the new sign-in, instead of writing over it. The record is read again under
        the lock: only the credentials and the sign-in state change, so a settings change made meanwhile is kept.
        ``OAuthStateError``, having written nothing, when the record no longer holds ``state``: a newer sign-in began, or
        the record was removed, and the account signed in last is the one to keep."""
        current_sign_in = False

        def save(current: object) -> object:
            nonlocal current_sign_in
            held = (current.get("oauth") or {}) if isinstance(current, dict) else {}
            # ``oauth`` itself is this very save, read back after a write whose answer was lost.
            current_sign_in = held.get("state") == state or held == oauth
            return {**current, **self._sign_in_fields, "credentials": credentials, "oauth": oauth} if current_sign_in else NO_CHANGE

        async def write() -> bool:
            return await update_config_changed(self.configuration_service, self.credentials_path, save)

        saved = await self._under_refresh_lock(write)
        if not current_sign_in:
            raise OAuthStateError("This sign-in was replaced")
        return saved

    async def _mark_code_used(self, oauth_data: dict) -> bool:
        """After a failed exchange: record the code as used, keeping the credentials that are stored now (never this
        sign-in's, and never an older copy over a refresh's). False, having written nothing, when the record is no longer
        this sign-in's. Raises when the store does not answer: whose the record is, is then unknown."""
        def mark(current: object) -> object:
            # A record removed meanwhile stays removed. One whose state is no longer this sign-in's was finished by another
            # callback or started again: putting this state back would undo that.
            current_sign_in = isinstance(current, dict) and (current.get("oauth") or {}).get("state") == oauth_data.get("state")
            return {**current, "oauth": oauth_data} if current_sign_in else NO_CHANGE

        async def write() -> bool:
            return await update_config_changed(self.configuration_service, self.credentials_path, mark)

        return await self._under_refresh_lock(write)

    def _stored_sign_in(self, record: dict) -> dict[str, Any]:
        return {name: record[name] for name in self._sign_in_fields if name in record}

    async def handle_callback(self, code: str, state: str) -> OAuthToken:
        self.replayed_sign_in = None
        config = await read_oauth_config(self.configuration_service, self.credentials_path)

        oauth_data = config.get('oauth', {}) or {}
        self.stored_sign_in = oauth_data  # the same object: a code marked as used below is in it
        stored_state = oauth_data.get("state")

        used_codes = oauth_data.get("used_codes", [])

        # A finished sign-in clears its state as it saves its credentials, so a used code without a state is one whose
        # credentials are stored: a browser refresh or a duplicate callback. With a state still there the sign-in did not
        # finish, and the stored credentials are an earlier one's, never proof of this code.
        existing_creds = config.get('credentials')
        if not stored_state and code in used_codes and isinstance(existing_creds, dict) and existing_creds.get('access_token'):
            try:
                token = OAuthToken.from_dict(existing_creds)
            except (TypeError, ValueError, KeyError):
                # Not an OAuthStateError: this code was used and the saved credentials no longer load, so
                # the connector is marked signed out.
                raise ValueError("Invalid or expired state") from None
            self.token = token
            self.replayed_sign_in = self._stored_sign_in(config)
            return token

        if not stored_state or stored_state != state:
            raise OAuthStateError("Invalid or expired state")
        if code in used_codes:
            raise OAuthStateError("Authorization code has already been used")
        await self._claim_code(code)
        try:
            token = await self.exchange_code_for_token(code=code, state=state, code_verifier=oauth_data.get("code_verifier"))
            self.token = token

            # Mark this code as used
            used_codes.append(code)
            oauth_data["used_codes"] = used_codes

            # Store the new token FIRST before clearing OAuth state
            # This ensures credentials are updated even if something fails during cleanup
            # Clean up OAuth transient state after successful exchange
            # Clear state and code_verifier, but keep used_codes temporarily
            # to prevent duplicate callback with same code
            exchanged = {
                'credentials': token.to_dict(),
                'oauth': {"used_codes": used_codes},  # Keep used codes to prevent replay attacks
            }
        except Exception as failed:
            # If token exchange fails, still mark the code as used to prevent retry loops
            used_codes.append(code)
            oauth_data["used_codes"] = used_codes
            try:
                current_sign_in = await self._mark_code_used(oauth_data)
            except Exception:
                raise OAuthStoreUnavailableError("The failed sign-in could not be recorded") from failed
            if not current_sign_in:
                # Not this sign-in's connector to sign out: what is stored now is another callback's or a newer sign-in's.
                raise OAuthStateError("This sign-in was replaced") from failed
            raise
        # Outside the exchange's handler: a save that fails writes nothing else, and the code's claim stops a replay.
        try:
            saved = await self._save_sign_in(exchanged['credentials'], exchanged['oauth'], state)
        except (SecretUnavailable, OAuthStateError):
            raise
        except Exception as e:
            # A busy lock or a store error: the connector keeps its state, and the code is spent, so the user signs in again.
            raise OAuthStoreUnavailableError("The OAuth credentials could not be saved") from e
        if not saved:
            raise OAuthStoreUnavailableError("The OAuth credentials could not be saved")
        self.stored_sign_in = exchanged['oauth']
        return token

    async def _claim_code(self, code: str) -> None:
        """Only one callback exchanges a code. Two that read the config before either saved would both pass the
        used_codes check, and the provider's refusal of the second would write its stale copy over the first's tokens."""
        try:
            claimed = await self.configuration_service.create_config_if_absent(
                _code_claim_path(self.credentials_path, code), {"claimed": True}, ttl_seconds=_CODE_CLAIM_TTL_SECONDS,
            )
        except Exception as e:
            raise OAuthStoreUnavailableError("The authorization code could not be claimed") from e
        if not claimed:
            # Another callback is exchanging it, or one that did not finish spent it (the claim outlives a failed save).
            raise OAuthStateError("Authorization code was already submitted")
