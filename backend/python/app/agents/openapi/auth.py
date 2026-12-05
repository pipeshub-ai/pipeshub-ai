"""Puts a toolset's stored credentials on each request, the way its chosen auth scheme says.

One `AuthApplier` per scheme type. OAuth2 tokens come from `OAuthTokenSource`, which gets
a new token when the current one is missing, expiring, or was just rejected.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urljoin, urlsplit

from app.agents.mcp.oauth_client import (
    MCPOAuthError,
    refresh_access_token,
    request_client_credentials_token,
)
from app.agents.openapi.executor import ApiCallError
from app.agents.openapi.models import ApiToolsetCredentials, AuthScheme, AuthType
from app.utils.cluster_refresh_lock import RefreshLockTimeoutError
from app.utils.oauth_errors import is_transient_status

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    import httpx

    from app.agents.mcp.models import OAuthTokens
    from app.utils.cluster_refresh_lock import HeldLock

    SharedLock = Callable[[], AbstractAsyncContextManager[HeldLock]]

logger = logging.getLogger(__name__)

# A token this close to expiry is replaced before use, so it can't expire in flight.
EXPIRY_MARGIN_SECONDS = 30

TokensSaver = Callable[[ApiToolsetCredentials], Awaitable[None]]
TokensLoader = Callable[[], Awaitable[Optional[ApiToolsetCredentials]]]

_CHANGED_SINCE_SIGN_IN = "This API action changed since you signed in. Sign in again."

# One lock per stored credential, shared by every request in this process, so two chats on one
# credential don't both spend its refresh token (many providers rotate it, and revoke both on reuse).
# Other processes are kept out by the shared lock the caller passes (`shared_lock`).
_REFRESH_LOCKS: dict[str, asyncio.Lock] = {}


class ApiToolsetAuthError(Exception):
    """Credentials are missing, expired or rejected. The message is safe to show."""


class AuthApplier(ABC):
    @abstractmethod
    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        """Add credentials to `request`. `force_refresh` asks for fresh ones after a 401."""

    @property
    def can_refresh(self) -> bool:
        """Whether a 401 is worth one retry with `force_refresh`."""
        return False


class NoAuth(AuthApplier):
    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        return None


class ApiKeyAuth(AuthApplier):
    def __init__(self, location: str, param_name: str, api_key: str) -> None:
        self._location = location
        self._param_name = param_name
        self._api_key = api_key

    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        if self._location == "query":
            request.url = request.url.copy_add_param(self._param_name, self._api_key)
        elif self._location == "cookie":
            cookie = f"{self._param_name}={self._api_key}"
            existing = request.headers.get("Cookie")
            request.headers["Cookie"] = f"{existing}; {cookie}" if existing else cookie
        else:
            request.headers[self._param_name] = self._api_key


class BearerAuth(AuthApplier):
    def __init__(self, token: str) -> None:
        self._token = token

    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        request.headers["Authorization"] = f"Bearer {self._token}"


class BasicAuth(AuthApplier):
    def __init__(self, username: str, password: str) -> None:
        self._header = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        request.headers["Authorization"] = self._header


class OAuthTokenSource:
    """The current OAuth2 access token for one credential, obtained or refreshed on demand.

    New tokens are handed to `save` so the next request starts from them.
    """

    def __init__(
        self,
        scheme: AuthScheme,
        credentials: ApiToolsetCredentials,
        *,
        token_url: str,
        allow_private: bool,
        scopes: Optional[list[str]] = None,
        save: Optional[TokensSaver] = None,
        load: Optional[TokensLoader] = None,
        lock_key: Optional[str] = None,
        shared_lock: Optional[SharedLock] = None,
        target: Optional[list[Any]] = None,
    ) -> None:
        self._scheme = scheme
        self._target = target
        self._credentials = credentials
        self._token_url = token_url
        self._allow_private = allow_private
        self._scopes = scopes
        self._save = save
        # A saver that takes `replaces` is told which tokens the new ones replace, so it can drop them when the stored ones changed.
        self._save_replaces = save is not None and "replaces" in inspect.signature(save).parameters
        self._load = load
        self._lock = _REFRESH_LOCKS.setdefault(lock_key, asyncio.Lock()) if lock_key else asyncio.Lock()
        self._shared_lock = shared_lock

    @property
    def can_refresh(self) -> bool:
        """Whether a new token can be had without the user: a sign-in with no refresh token
        (the API didn't grant offline access) can't, so its 401 is the API's answer to report."""
        tokens = self._credentials.oauth
        return self._scheme.type is AuthType.OAUTH2_CLIENT_CREDENTIALS or bool(tokens and tokens.refresh_token)

    async def access_token(self, *, force_refresh: bool = False) -> str:
        async with self._lock:
            tokens = self._credentials.oauth
            if tokens is not None and not force_refresh and not _expires_soon(tokens):
                return tokens.access_token
            if self._shared_lock is None:
                return await self._renew(tokens, force_refresh=force_refresh, lock=None)
            try:
                async with self._shared_lock() as lock:
                    return await self._renew(tokens, force_refresh=force_refresh, lock=lock)
            except RefreshLockTimeoutError as e:
                raise ApiCallError("Another request is renewing this API action's sign-in. Try again in a moment.") from e

    async def _renew(self, tokens: Optional[OAuthTokens], *, force_refresh: bool, lock: Optional[HeldLock]) -> str:
        """A token from the store if another request or process renewed it meanwhile, else a new one from the server."""
        newer = await self._newer_stored_tokens(tokens)
        if newer is not None:
            # Another request refreshed while this one waited for the lock: take its tokens, and
            # its access token too unless that is about to expire or is the one just refused.
            self._credentials = self._credentials.model_copy(update={"oauth": newer})
            rejected = force_refresh and tokens is not None and newer.access_token == tokens.access_token
            if not rejected and not _expires_soon(newer):
                return newer.access_token
            tokens = newer
        self._refuse_other_token_url(tokens)
        try:
            fresh = await self._obtain(tokens)
        except MCPOAuthError as e:
            # Down or rate-limiting: the stored credential is still good, so don't send the user to sign in again.
            if is_transient_status(e.status) or e.unanswered:
                raise ApiCallError(
                    "The API's OAuth server is down or busy, so PipesHub couldn't get an access token. "
                    "Try again in a few minutes."
                ) from e
            raise ApiToolsetAuthError(
                "Couldn't get an access token from the API's OAuth server. Check the API action's "
                "OAuth settings, or sign in again."
            ) from e
        spent = tokens.refresh_token if tokens is not None else None
        stored = None
        if self._load is not None:
            # The sign-in may have been removed or replaced while the server answered: neither is overwritten.
            stored = await self._load()
            if stored is None:
                raise ApiToolsetAuthError("The sign-in for this API action was removed. Sign in again.")
            # Before the tokens are compared: a sign-in for other settings can hold the same token strings.
            self._refuse_changed_sign_in(stored)
            held = stored.oauth
            # Changed since it was read for this renewal: a new sign-in (with or without a refresh token) wins.
            if held is not None and tokens is not None and (held.access_token, held.refresh_token) != (tokens.access_token, spent):
                self._credentials = self._credentials.model_copy(update={"oauth": held})
                return held.access_token
        if lock is not None and not await lock.held():
            # Checked last, after the reload: another process may be renewing or removing this sign-in now, and storing
            # over it could keep a spent refresh token or bring back a removed sign-in. shortcut: a narrow window remains
            # between this check and the write, since the config store has no compare-and-set.
            logger.warning("API toolset token renewed after its refresh lock expired; not stored")
            raise ApiCallError("The API's sign-in could not be renewed safely. Try again in a moment.")
        self._credentials = self._credentials.model_copy(update={"oauth": fresh})
        if self._save is not None:
            # Onto the record as stored now: a client ID or secret changed while the server answered is kept.
            updated = stored.model_copy(update={"oauth": fresh}) if stored is not None else self._credentials
            if self._save_replaces:
                await self._save(updated, replaces=tokens)
            else:
                await self._save(updated)
        return fresh.access_token

    async def _newer_stored_tokens(self, held: Optional[OAuthTokens]) -> Optional[OAuthTokens]:
        if self._load is None:
            return None
        stored = await self._load()
        if stored is None:
            return None
        # Before the tokens are compared: a sign-in for other settings can hold the same token strings.
        self._refuse_changed_sign_in(stored)
        tokens = stored.oauth
        # The refresh token too: a server may rotate it and hand back the same access token.
        if tokens is None or (held is not None and (tokens.access_token, tokens.refresh_token)
                              == (held.access_token, held.refresh_token)):
            return None
        return tokens

    def _refuse_changed_sign_in(self, stored: ApiToolsetCredentials) -> None:
        """Raises for a sign-in stored after this call began for other settings than this call's: the action moved,
        so neither its access token (for the new API) nor this app's secret (for the old host) may be used here."""
        if not sign_in_applies(stored, self._target, self._token_url):
            raise ApiToolsetAuthError(_CHANGED_SINCE_SIGN_IN)

    def _refuse_other_token_url(self, tokens: Optional[OAuthTokens]) -> None:
        """A renewal sends this app's secret and the refresh token to the URL that issued the sign-in, so that must be
        the token URL configured now. The settings' target holds only its origin, so a path edit keeps the sign-in."""
        if (self._scheme.type is AuthType.OAUTH2_AUTHORIZATION_CODE and tokens is not None and tokens.token_url
                and url_endpoint(tokens.token_url) != url_endpoint(self._token_url)):
            raise ApiToolsetAuthError(_CHANGED_SINCE_SIGN_IN)

    async def _obtain(self, tokens: Optional[OAuthTokens]) -> OAuthTokens:
        creds = self._credentials
        if self._scheme.type is AuthType.OAUTH2_CLIENT_CREDENTIALS:
            if not creds.client_id:
                raise ApiToolsetAuthError("No OAuth client ID is stored for this API action.")
            return await request_client_credentials_token(
                self._token_url, creds.client_id, creds.client_secret,
                allow_private=self._allow_private, scopes=self._scopes,
                auth_method=tokens.token_endpoint_auth_method if tokens else None,
            )
        if tokens is None or not tokens.refresh_token:
            raise ApiToolsetAuthError("The sign-in for this API action has expired. Sign in again.")
        return await refresh_access_token(
            tokens.token_url or self._token_url, tokens.client_id or creds.client_id or "", creds.client_secret,
            tokens.refresh_token, allow_private=self._allow_private, auth_method=tokens.token_endpoint_auth_method,
        )


class OAuth2Auth(AuthApplier):
    def __init__(self, tokens: OAuthTokenSource) -> None:
        self._tokens = tokens

    async def apply(self, request: httpx.Request, *, force_refresh: bool = False) -> None:
        token = await self._tokens.access_token(force_refresh=force_refresh)
        request.headers["Authorization"] = f"Bearer {token}"

    @property
    def can_refresh(self) -> bool:
        return self._tokens.can_refresh


def build_auth(
    scheme: AuthScheme,
    credentials: ApiToolsetCredentials,
    *,
    base_url: str,
    allow_private: bool,
    scopes: Optional[list[str]] = None,
    save_tokens: Optional[TokensSaver] = None,
    load_tokens: Optional[TokensLoader] = None,
    lock_key: Optional[str] = None,
    shared_lock: Optional[SharedLock] = None,
    target: Optional[list[Any]] = None,
) -> AuthApplier:
    """The applier for `scheme`, holding `credentials`. Raises if a needed credential is missing."""
    if scheme.type is AuthType.NONE:
        return NoAuth()
    if scheme.type is AuthType.API_KEY:
        return ApiKeyAuth(scheme.location or "header", scheme.param_name or "X-API-Key", _need(credentials.api_key, "API key"))
    if scheme.type is AuthType.HTTP_BEARER:
        return BearerAuth(_need(credentials.token, "bearer token"))
    if scheme.type is AuthType.HTTP_BASIC:
        return BasicAuth(_need(credentials.username, "username"), _need(credentials.password, "password"))
    token_url = urljoin(base_url.rstrip("/") + "/", scheme.token_url or "")
    return OAuth2Auth(OAuthTokenSource(
        scheme, credentials, token_url=token_url, allow_private=allow_private, scopes=scopes, save=save_tokens,
        load=load_tokens, lock_key=lock_key, shared_lock=shared_lock, target=target,
    ))


def sign_in_applies(stored: ApiToolsetCredentials, target: Optional[list[Any]], token_url: str) -> bool:
    """Whether a stored sign-in or credential was stored for `target` and, if it holds tokens, issued by `token_url`'s
    origin. One stored before they recorded their target has none, and is held to the token origin only."""
    tokens = stored.oauth
    if stored.target is not None and stored.target != target:
        return False
    return not (tokens and tokens.token_url) or url_origin(tokens.token_url) == url_origin(token_url)


def url_origin(url: str) -> tuple[str, str, Optional[int]]:
    """Scheme, lower-case host and port (the default one filled in), so two spellings of one origin compare equal."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(scheme)


def url_endpoint(url: str) -> tuple[Any, ...]:
    """`url_origin` plus the path and query: one exact endpoint, however its origin is spelled."""
    parts = urlsplit(url)
    return *url_origin(url), parts.path or "/", parts.query


def _need(value: Optional[str], what: str) -> str:
    if not value:
        raise ApiToolsetAuthError(f"No {what} is stored for this API action.")
    return value


def _expires_soon(tokens: OAuthTokens) -> bool:
    expires_at = tokens.expires_at_epoch
    return expires_at is not None and expires_at - EXPIRY_MARGIN_SECONDS <= time.time()
