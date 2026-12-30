import base64
import contextlib
import json
import logging
import math
import random
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from typing import TYPE_CHECKING, Any, Dict, Optional, Union

import requests
from requests.adapters import HTTPAdapter

from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.http.read_only import ReadOnlyGuard

try:
    from box_sdk_gen import BoxCCGAuth as BoxSDKCCGAuth
    from box_sdk_gen import BoxClient as BoxSDKClient  # type: ignore
    from box_sdk_gen import BoxDeveloperTokenAuth, BoxJWTAuth, BoxOAuth  # type: ignore
    from box_sdk_gen import CCGConfig as BoxSDKCCGConfig
    from box_sdk_gen import OAuthConfig as BoxSDKOAuthConfig  # type: ignore
    from box_sdk_gen.box.errors import BoxAPIError
    from box_sdk_gen.box.token_storage import InMemoryTokenStorage
    from box_sdk_gen.networking.auth import Authentication
    from box_sdk_gen.networking.box_network_client import BoxNetworkClient
    from box_sdk_gen.networking.fetch_options import FetchOptions
    from box_sdk_gen.networking.fetch_response import FetchResponse
    from box_sdk_gen.networking.network import NetworkSession
    from box_sdk_gen.networking.retries import RetryStrategy
    from box_sdk_gen.networking.timeout_config import TimeoutConfig
    from box_sdk_gen.schemas.access_token import AccessToken
except ImportError:
    raise ImportError("box_sdk_gen is not installed. Please install it with `pip install boxsdk`")

from app.config.configuration_service import ConfigurationService
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.iclient import IClient
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Callable

# Box's documented defaults, set explicitly: box-sdk-gen 1.x hard-coded a 5 s connect timeout.
CONNECT_TIMEOUT_MS = 10_000
READ_TIMEOUT_MS = 60_000
# requests' own pool size; a client used from more threads than its pool opens a new connection per extra call.
DEFAULT_POOL_SIZE = 10
# A token Box issued this recently is good, so a 401 for a call made as another user is about that user. A revoked
# app cannot be issued one, so the rule never takes an app-wide refusal for one user's.
TOKEN_FRESH_SECONDS = 60.0
# A token is renewed before it expires, not after a 401: once 90 % of the lifetime Box gave it has passed, and never
# later than 55 minutes after it was issued (Box's client-credentials tokens last about an hour).
TOKEN_RENEW_AT_FRACTION = 0.9
TOKEN_REFRESH_AHEAD_SECONDS = 55 * 60.0
# The longest Retry-After waited out before trying again. A longer one goes straight back to the caller, so no call
# hangs on Box's word; pacing calls to Box for longer is the job of whatever schedules them.
MAX_RETRY_AFTER_SECONDS = 60.0
_NETWORK_RETRIES = 2
_ACCEPTED_RETRIES = 5
# Box's error codes about the caller (where it calls from, what its token may do, something the account has to do first),
# not about the item: another call may be answered otherwise, so they do not settle that this account cannot read the item.
# https://developer.box.com/guides/api-calls/permissions-and-errors/common-errors
CALLER_REFUSALS = frozenset({
    "access_from_location_blocked",
    "cors_origin_not_whitelisted",
    "insufficient_scope",
    "password_reset_required",
    "rate_limit_exceeded",
    "terms_of_service_required",
    "user_email_confirmation_required",
})


@dataclass
class BoxResponse:
    """Standardized Box API response wrapper."""
    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    message: Optional[str] = None
    # Box's HTTP status for a failed call: callers decide on it, never on the error text.
    status: Optional[int] = None
    # Seconds Box asked the caller to wait (Retry-After), when it said.
    retry_after: Optional[float] = None
    # Box refused the user the call acted as (IdentityUnusable), not the app.
    identity_unusable: bool = False
    # Box's error code for a failed call ("trashed" for an item in the trash, which Box names to everyone).
    code: Optional[str] = None
    # Box refused who asked, not what was asked for, so nothing is settled about the item. Told only by a data source
    # that judges refusals (``BoxDataSource``), for reads of files, folders and their collaborators.
    about_caller: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict())


class IdentityUnusable(Exception):
    """Box answered 401 to a call made as another user (As-User) while the app's own token was good.

    Box answers so for a user it has deactivated ("User has been deactivated"), so fetching another token
    cannot help: the user cannot be acted as for now.
    """

    status = 401

    def __init__(self, user_id: str) -> None:
        self.message = "401 Box refused to act as this user"
        super().__init__(self.message)
        self.user_id = user_id


class SignInRefused(Exception):
    """Box would not issue the app a token: its client credentials, or the app itself, are refused.

    Reported as a 401, like Box's answer to a rejected token, so callers ask for the app to be reconnected.
    """

    status = 401

    def __init__(self) -> None:
        self.message = "401 Box refused the app's sign-in"
        super().__init__(self.message)


class SingleFlightCCGAuth(BoxSDKCCGAuth):
    """Client-credentials auth that fetches one token at a time, before it expires, and always as the app.

    On its own the SDK fetches a token only after a 401, with no lock, through the session of the client that got
    the 401: concurrent 401s each fetch one (each counts against the app's API allowance), and a refresh started
    from an As-User client sends that As-User header to /oauth2/token too.
    """

    def __init__(self, config: BoxSDKCCGConfig, network_session: NetworkSession) -> None:
        super().__init__(config=config)
        self._network_session = network_session
        self._lock = threading.Lock()
        self._fetched_at: Optional[float] = None
        self._lifetime = 3600.0
        # The token each thread last sent: Box's answer to a request is handled on the thread that sent it.
        self._sent = threading.local()
        # Told of every token request, answered or not: Box counts them all against the app's monthly allowance.
        self.on_fetch: "Optional[Callable[[], None]]" = None

    def refresh_token(self, *, network_session: Optional[NetworkSession] = None) -> AccessToken:
        """A new token, unless another thread has already replaced the one this thread sent.

        The SDK calls this after a 401 and, on its own, to re-authenticate after a dropped TLS session: threads
        that failed together share one new token.
        """
        with self._lock:
            sent, current = self._last_sent(), self.token_storage.get()
            if current is not None and sent is not None and current.access_token != sent:
                return current
            return self._fetch()

    def retrieve_token(self, *, network_session: Optional[NetworkSession] = None) -> AccessToken:
        token = self.token_storage.get()
        if token is not None and not self._due():
            return token
        with self._lock:
            token = self.token_storage.get()
            if token is None or self._due():
                token = self._fetch()
            return token

    def retrieve_authorization_header(self, *, network_session: Optional[NetworkSession] = None) -> str:
        token = self.retrieve_token()
        self._sent.token = token.access_token
        return f"Bearer {token.access_token}"

    def sent_token_is_fresh(self) -> bool:
        """The token this thread sent last is the current one, and Box issued it within TOKEN_FRESH_SECONDS."""
        fetched_at = self._fetched_at
        return (self._is_current(self._last_sent()) and fetched_at is not None
                and time.monotonic() - fetched_at < TOKEN_FRESH_SECONDS)

    def _fetch(self) -> AccessToken:
        # The SDK passes the session of the client that asked; an As-User client's would send As-User here too.
        try:
            token = super().refresh_token(network_session=self._network_session)
        except BoxAPIError as error:
            self._fetched()
            status = error.response_info.status_code
            # A 429 or 5xx from /oauth2/token passes, so the caller waits and tries again.
            if 400 <= status < 500 and status != 429:
                raise SignInRefused() from error
            raise
        self._fetched()
        self._fetched_at = time.monotonic()
        self._lifetime = float(token.expires_in or 3600)
        return token

    def _fetched(self) -> None:
        if self.on_fetch is not None:
            with contextlib.suppress(Exception):  # counting never fails a sign-in
                self.on_fetch()

    def _due(self) -> bool:
        if self._fetched_at is None:
            return True
        ahead = min(TOKEN_REFRESH_AHEAD_SECONDS, self._lifetime * TOKEN_RENEW_AT_FRACTION)
        return time.monotonic() - self._fetched_at >= ahead

    def _last_sent(self) -> Optional[str]:
        return getattr(self._sent, "token", None)

    def _is_current(self, sent: Optional[str]) -> bool:
        current = self.token_storage.get()
        return sent is not None and current is not None and current.access_token == sent


def seconds(value: Any) -> Optional[float]:  # noqa: ANN401 - a header value as Box sent it
    """A Retry-After in seconds, or None when it gives no usable wait: missing, not a number (an HTTP date, say),
    not finite or negative. ``nan`` passes every comparison with a ceiling, and waiting it out never ends."""
    try:
        wait = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return wait if wait is not None and math.isfinite(wait) and wait >= 0 else None


def _as_user_of(options: FetchOptions) -> Optional[str]:
    session_headers = options.network_session.additional_headers if options.network_session else {}
    headers = {**(session_headers or {}), **(options.headers or {})}
    return next((value for name, value in headers.items() if name.lower() == "as-user" and value), None)


class BoxCallRetryStrategy(RetryStrategy):
    """Retries a dropped connection twice and a rejected token once; every other failure goes straight back.

    The SDK's own strategy also retries 429 and 5xx by sleeping in the calling thread, which holds a worker for
    the whole wait. BoxDataSource waits for those on the event loop instead. A 202 with Retry-After (a file not
    ready to download yet) is still waited for here, as before, up to MAX_RETRY_AFTER_SECONDS a wait, and with the
    backoff when the Retry-After gives no usable wait.
    """

    def __init__(self) -> None:
        super().__init__()
        self._renewed = threading.local()

    def should_retry(self, fetch_options: FetchOptions, fetch_response: FetchResponse, attempt_number: int) -> bool:
        status = fetch_response.status
        if status == 0:
            return attempt_number <= _NETWORK_RETRIES
        auth = fetch_options.auth
        if status == 202 and "Retry-After" in fetch_response.headers:
            # Box still says "not ready yet" when its Retry-After gives no usable wait: the backoff is waited instead.
            wait = seconds(fetch_response.headers["Retry-After"])
            return (wait is None or wait <= MAX_RETRY_AFTER_SECONDS) and attempt_number < _ACCEPTED_RETRIES
        if status != 401 or auth is None:
            return False
        as_user = _as_user_of(fetch_options)
        if as_user and isinstance(auth, SingleFlightCCGAuth) and auth.sent_token_is_fresh():
            raise IdentityUnusable(as_user)
        # One new token per call: a second 401 is Box's answer, not an expired token.
        if getattr(self._renewed, "call", None) is fetch_options:
            return False
        self._renewed.call = fetch_options
        auth.refresh_token(network_session=fetch_options.network_session)
        return True

    def retry_after(self, fetch_options: FetchOptions, fetch_response: FetchResponse, attempt_number: int) -> float:
        if fetch_response.status == 401:
            return 0.0
        if fetch_response.status == 202 and "Retry-After" in fetch_response.headers:
            wait = seconds(fetch_response.headers["Retry-After"])
            if wait is not None:
                return wait
        return (2 ** attempt_number) * random.uniform(0.5, 1.5)


class StoredTokenRetryStrategy(BoxCallRetryStrategy):
    """BoxCallRetryStrategy without the retry of a rejected token: a 401 goes straight back to the caller.

    For a client whose token PipesHub renews (``StoredTokenAuth``): renewing is the caller's job, under the
    connector's refresh lock, so the SDK never spends a refresh token Box rotates on every use.
    """

    def should_retry(self, fetch_options: FetchOptions, fetch_response: FetchResponse, attempt_number: int) -> bool:
        if fetch_response.status == 401:
            return False
        return super().should_retry(fetch_options, fetch_response, attempt_number)


def box_network_session(
    pool_size: int = DEFAULT_POOL_SIZE, retry_strategy: Optional[RetryStrategy] = None,
    read_only: ReadOnlyGuard | None = None,
) -> NetworkSession:
    """One HTTP connection pool, explicit timeouts and BoxCallRetryStrategy, for a client and every view of it. With
    ``read_only``, every request it sends, the token exchange included, passes that guard (raw SDK calls too)."""
    http = requests.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=pool_size)
    if read_only is None:
        http.mount("https://", adapter)
    else:
        http.mount("https://", read_only.requests_adapter(adapter))
        # Box is HTTPS only; plain HTTP still passes the guard rather than the session's default adapter.
        http.mount("http://", read_only.requests_adapter())
    return NetworkSession(
        network_client=BoxNetworkClient(requests_session=http),
        retry_strategy=retry_strategy or BoxCallRetryStrategy(),
        timeout_config=TimeoutConfig(connection_timeout_ms=CONNECT_TIMEOUT_MS, read_timeout_ms=READ_TIMEOUT_MS),
    )


class _SessionOwner:
    """Builds the SDK client's network session and closes its connections."""

    network_session: Optional[NetworkSession] = None
    pool_size: int = DEFAULT_POOL_SIZE
    # Set before create_client() by a caller that only reads (the Box connector): see box_network_session.
    read_only: Optional[ReadOnlyGuard] = None

    def _new_network_session(self, retry_strategy: Optional[RetryStrategy] = None) -> NetworkSession:
        self.network_session = box_network_session(self.pool_size, retry_strategy, self.read_only)
        return self.network_session

    def close(self) -> None:
        """Close the HTTP connections of the client built last."""
        session, self.network_session = self.network_session, None
        if session is not None:
            session.network_client.requests_session.close()


def _box_oauth(client_id: str, client_secret: str, access_token: Optional[str], refresh_token: Optional[str]) -> BoxOAuth:
    """The SDK's OAuth auth holding a token pair: BoxOAuth takes an OAuthConfig, and the pair goes in its storage."""
    token = AccessToken(access_token=access_token, refresh_token=refresh_token, token_type="bearer")
    return BoxOAuth(config=BoxSDKOAuthConfig(
        client_id=client_id, client_secret=client_secret, token_storage=InMemoryTokenStorage(token),
    ))


class StoredTokenAuth(Authentication):
    """Sends the access token PipesHub stored for the connector, and never asks Box for another.

    Box refresh tokens are single use and rotate on every refresh. Two refreshers of one connector (the SDK in one
    thread, the platform's refresher in another, or another process) would each spend the same token, and the loser
    would sign the connector out. So the platform's refresher is the only one: a 401 reaches the caller
    (``StoredTokenRetryStrategy``), which renews through it and installs the new token with ``set_access_token``.
    ``refresh_token`` is what the SDK calls to re-authenticate after a dropped connection: it hands back the token held.
    """

    def __init__(self, access_token: str) -> None:
        super().__init__()
        self._token = AccessToken(access_token=access_token, token_type="bearer")

    @property
    def access_token(self) -> Optional[str]:
        return self._token.access_token

    def set_access_token(self, access_token: str) -> None:
        self._token = AccessToken(access_token=access_token, token_type="bearer")

    def retrieve_token(self, *, network_session: Optional[NetworkSession] = None) -> AccessToken:
        return self._token

    def refresh_token(self, *, network_session: Optional[NetworkSession] = None) -> AccessToken:
        return self._token

    def retrieve_authorization_header(self, *, network_session: Optional[NetworkSession] = None) -> str:
        return f"Bearer {self._token.access_token}"

    def revoke_token(self, *, network_session: Optional[NetworkSession] = None) -> None:
        raise NotImplementedError("A stored token is revoked by signing the connector out")

    def downscope_token(
        self,
        scopes: list[str],
        *,
        resource: Optional[str] = None,
        shared_link: Optional[str] = None,
        network_session: Optional[NetworkSession] = None,
    ) -> AccessToken:
        raise NotImplementedError("A stored token is not downscoped")


class BoxRESTClientWithStoredToken(_SessionOwner):
    """Box client for a user's OAuth sign-in whose tokens PipesHub stores and renews (``StoredTokenAuth``)."""

    def __init__(self, access_token: str, pool_size: int = DEFAULT_POOL_SIZE) -> None:
        self.auth = StoredTokenAuth(access_token)
        self.pool_size = pool_size
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        network_session = self._new_network_session(StoredTokenRetryStrategy())
        self.box_client = BoxSDKClient(auth=self.auth, network_session=network_session)
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client

    def get_access_token(self) -> Optional[str]:
        return self.auth.access_token

    def set_access_token(self, access_token: str) -> None:
        """Send ``access_token`` from the next request on, in every thread that calls through this client."""
        self.auth.set_access_token(access_token)


class BoxRESTClientViaToken(_SessionOwner):
    """Box client via Developer Token or OAuth2 access token."""
    def __init__(self, access_token: str) -> None:
        self.access_token = access_token
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        """Create Box client using Developer Token or OAuth2 token."""
        auth = BoxDeveloperTokenAuth(token=self.access_token)
        self.box_client = BoxSDKClient(auth=auth, network_session=self._new_network_session())
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client


class BoxRESTClientWithJWT(_SessionOwner):
    """
    Box client via JWT authentication (recommended for enterprise apps).

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        enterprise_id: Box enterprise ID (or user_id for user apps)
        jwt_key_id: JWT key ID
        rsa_private_key_data: RSA private key data
        rsa_private_key_passphrase: Optional passphrase for private key
    """
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        enterprise_id: str,
        jwt_key_id: str,
        rsa_private_key_data: str,
        rsa_private_key_passphrase: Optional[str] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.enterprise_id = enterprise_id
        self.jwt_key_id = jwt_key_id
        self.rsa_private_key_data = rsa_private_key_data
        self.rsa_private_key_passphrase = rsa_private_key_passphrase
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        """Create Box client using JWT authentication."""
        auth = BoxJWTAuth(
            client_id=self.client_id,
            client_secret=self.client_secret,
            enterprise_id=self.enterprise_id,
            jwt_key_id=self.jwt_key_id,
            rsa_private_key_data=self.rsa_private_key_data,
            rsa_private_key_passphrase=self.rsa_private_key_passphrase,
        )
        self.box_client = BoxSDKClient(auth=auth, network_session=self._new_network_session())
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client


class BoxRESTClientWithOAuth2(_SessionOwner):
    """
    Box client via OAuth2 (for user apps).

    Not for a token PipesHub stores. The SDK refreshes this client's token by itself (on a 401, and on a dropped
    connection) and keeps the new pair only in memory. Box refresh tokens are single use, so the stored refresh token
    is then spent and the next process to use it is signed out. For a stored sign-in use ``BoxStoredTokenConfig``,
    whose token only the platform's refresher renews. This client is for short-lived or developer use.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        access_token: OAuth2 access token
        refresh_token: Optional refresh token
    """
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        access_token: str,
        refresh_token: Optional[str] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        """Create Box client using OAuth2."""
        auth = _box_oauth(self.client_id, self.client_secret, self.access_token, self.refresh_token)
        self.box_client = BoxSDKClient(auth=auth, network_session=self._new_network_session())
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client


class BoxRESTClientWithOAuthCode(_SessionOwner):
    """
    Box client via OAuth2 authorization code flow.
    This client exchanges an authorization code for an access token and then
    creates a Box SDK client using that token.

    Not for a token PipesHub stores. The SDK refreshes this client's token by itself (on a 401, and on a dropped
    connection) and keeps the new pair only in memory. Box refresh tokens are single use, so the stored refresh token
    is then spent and the next process to use it is signed out. For a stored sign-in use ``BoxStoredTokenConfig``,
    whose token only the platform's refresher renews. This client is for short-lived or developer use.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        code: OAuth2 authorization code
        redirect_uri: Optional redirect URI used in authorization flow
    """
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: Optional[str] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.code = code
        self.redirect_uri = redirect_uri
        self.access_token = None
        self.refresh_token = None
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        """Create Box client by exchanging authorization code for access token."""
        if self.access_token is None:
            await self._fetch_token()

        auth = _box_oauth(self.client_id, self.client_secret, self.access_token, self.refresh_token)
        self.box_client = BoxSDKClient(auth=auth, network_session=self._new_network_session())
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client

    async def _fetch_token(self) -> None:
        """Exchange authorization code for access token."""
        credentials = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()

        body = {
            "grant_type": "authorization_code",
            "code": self.code,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }

        if self.redirect_uri:
            body["redirect_uri"] = self.redirect_uri

        request = HTTPRequest(
            method="POST",
            url="https://api.box.com/oauth2/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {credentials}"
            },
            body=body,
        )

        http_client = HTTPClient(token="")
        response = await http_client.execute(request)
        token_data = response.json()
        self.access_token = token_data["access_token"]
        self.refresh_token = token_data.get("refresh_token")


class BoxRESTClientWithCCG(_SessionOwner):
    """
    Box client via Client Credentials Grant (CCG) authentication.
    This is the recommended approach for server-to-server applications.
    SingleFlightCCGAuth fetches its tokens: one at a time, before they expire.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        enterprise_id: Box enterprise ID (for service account)
        user_id: Optional Box user ID (for user account)
        pool_size: HTTP connections kept for the threads that call Box through this client
    """
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        enterprise_id: str,
        user_id: Optional[str] = None,
        pool_size: int = DEFAULT_POOL_SIZE,
        read_only: Optional[ReadOnlyGuard] = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.enterprise_id = enterprise_id
        self.user_id = user_id
        self.pool_size = pool_size
        self.read_only = read_only
        self.box_client = None

    async def create_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        """Create Box client using CCG authentication."""
        ccg_config = BoxSDKCCGConfig(
            client_id=self.client_id,
            client_secret=self.client_secret,
            enterprise_id=self.enterprise_id,
            user_id=self.user_id,
        )
        network_session = self._new_network_session()
        auth = SingleFlightCCGAuth(ccg_config, network_session)
        self.box_client = BoxSDKClient(auth=auth, network_session=network_session)
        return self.box_client

    def get_box_client(self) -> BoxSDKClient:  # type: ignore[valid-type]
        if self.box_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.box_client


@dataclass
class BoxTokenConfig:
    """
    Configuration for Box client via Developer Token or OAuth2 access token.

    Args:
        token: Developer token or OAuth2 access token
        base_url: Present for API parity; not used by Box SDK
        ssl: Unused; kept for interface parity
    """
    token: str
    base_url: str = "https://api.box.com"   # not used by SDK, for parity only
    ssl: bool = True

    async def create_client(self) -> BoxRESTClientViaToken:
        """Create a Box client."""
        return BoxRESTClientViaToken(self.token)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoxJWTConfig:
    """
    Configuration for Box client via JWT authentication.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        enterprise_id: Box enterprise ID (or user_id for user apps)
        jwt_key_id: JWT key ID
        rsa_private_key_data: RSA private key data
        rsa_private_key_passphrase: Optional passphrase for private key
        base_url: Present for parity; not used by Box SDK
        ssl: Unused; kept for interface parity
    """
    client_id: str
    client_secret: str
    enterprise_id: str
    jwt_key_id: str
    rsa_private_key_data: str
    rsa_private_key_passphrase: Optional[str] = None
    base_url: str = "https://api.box.com"   # not used by SDK
    ssl: bool = True

    async def create_client(self) -> BoxRESTClientWithJWT:
        """Create a Box client."""
        return BoxRESTClientWithJWT(
            client_id=self.client_id,
            client_secret=self.client_secret,
            enterprise_id=self.enterprise_id,
            jwt_key_id=self.jwt_key_id,
            rsa_private_key_data=self.rsa_private_key_data,
            rsa_private_key_passphrase=self.rsa_private_key_passphrase,
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoxOAuth2Config:
    """
    Configuration for Box client via OAuth2.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        access_token: OAuth2 access token
        refresh_token: Optional refresh token
        base_url: Present for parity; not used by Box SDK
        ssl: Unused; kept for interface parity
    """
    client_id: str
    client_secret: str
    access_token: str
    refresh_token: Optional[str] = None
    base_url: str = "https://api.box.com"   # not used by SDK
    ssl: bool = True

    async def create_client(self) -> BoxRESTClientWithOAuth2:
        """Create a Box client."""
        return BoxRESTClientWithOAuth2(
            client_id=self.client_id,
            client_secret=self.client_secret,
            access_token=self.access_token,
            refresh_token=self.refresh_token,
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoxOAuthCodeConfig:
    """
    Configuration for Box client via OAuth2 authorization code flow.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        code: OAuth2 authorization code
        redirect_uri: Optional redirect URI used in authorization flow
        base_url: Present for parity; not used by Box SDK
        ssl: Unused; kept for interface parity
    """
    client_id: str
    client_secret: str
    code: str
    redirect_uri: Optional[str] = None
    base_url: str = "https://api.box.com"   # not used by SDK
    ssl: bool = True

    async def create_client(self) -> BoxRESTClientWithOAuthCode:
        """Create a Box client."""
        return BoxRESTClientWithOAuthCode(
            client_id=self.client_id,
            client_secret=self.client_secret,
            code=self.code,
            redirect_uri=self.redirect_uri,
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BoxCCGConfig:
    """
    Configuration for Box client via Client Credentials Grant (CCG).
    This is the recommended approach for server-to-server Box applications.

    Args:
        client_id: Box app client ID
        client_secret: Box app client secret
        enterprise_id: Box enterprise ID
        user_id: Optional Box user ID (for user-level access)
        base_url: Present for parity; not used by Box SDK
        ssl: Unused; kept for interface parity
        pool_size: HTTP connections kept for the threads that call Box through this client
        read_only: a guard every request of the client passes (box_network_session), set from its construction
    """
    client_id: str
    client_secret: str
    enterprise_id: str
    user_id: Optional[str] = None
    base_url: str = "https://api.box.com"   # not used by SDK
    ssl: bool = True
    pool_size: int = DEFAULT_POOL_SIZE
    read_only: Optional[ReadOnlyGuard] = field(default=None, repr=False, compare=False)

    async def create_client(self) -> BoxRESTClientWithCCG:
        """Create a Box client."""
        return BoxRESTClientWithCCG(
            client_id=self.client_id,
            client_secret=self.client_secret,
            enterprise_id=self.enterprise_id,
            user_id=self.user_id,
            pool_size=self.pool_size,
            read_only=self.read_only,
        )

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "read_only"}


@dataclass
class BoxStoredTokenConfig:
    """Configuration for a Box client that sends the OAuth access token PipesHub stores and renews."""
    access_token: str
    pool_size: int = DEFAULT_POOL_SIZE

    async def create_client(self) -> BoxRESTClientWithStoredToken:
        return BoxRESTClientWithStoredToken(self.access_token, pool_size=self.pool_size)


class BoxClient(IClient):
    """
    Builder class for Box clients with multiple construction methods.

    Mirrors your SlackClient/DropboxClient shape so it can be swapped in existing wiring.
    """

    def __init__(
        self,
        client: Union[BoxRESTClientViaToken, BoxRESTClientWithJWT, BoxRESTClientWithOAuth2, BoxRESTClientWithOAuthCode, BoxRESTClientWithCCG, BoxRESTClientWithStoredToken],
        ) -> None:
        self.client = client

    def get_client(self) -> Union[BoxRESTClientViaToken, BoxRESTClientWithJWT, BoxRESTClientWithOAuth2, BoxRESTClientWithOAuthCode, BoxRESTClientWithCCG, BoxRESTClientWithStoredToken]:
        """Return the underlying auth-holder client object (call `.create_client()` to get SDK)."""
        return self.client

    @classmethod
    async def build_with_config(
        cls,
        config: Union[BoxTokenConfig, BoxJWTConfig, BoxOAuth2Config, BoxOAuthCodeConfig, BoxCCGConfig, BoxStoredTokenConfig],
    ) -> "BoxClient":
        """Build BoxClient using one of the config dataclasses."""
        client = await config.create_client()
        return cls(client=client)

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
    ) -> "BoxClient":
        """
        Build BoxClient using your configuration service & org/user context.
        """
        try:
            # Get Box configuration from config service
            config_data = await cls._get_connector_config(config_service, connector_instance_id)

            # Extract configuration parameters
            auth_config = config_data.get("auth", {})
            auth_type = auth_config.get("authType", "OAUTH")

            if auth_type == "API_TOKEN":
                access_token = auth_config.get("access_token")
                if not access_token:
                    raise ValueError("access_token is required for token auth_type")

                config = BoxTokenConfig(token=access_token)
                return await cls.build_with_config(config)

            elif auth_type == "JWT":
                client_id = auth_config.get("clientId")
                client_secret = auth_config.get("clientSecret")
                enterprise_id = auth_config.get("enterpriseId")
                jwt_key_id = auth_config.get("jwtKeyId")
                rsa_private_key_data = auth_config.get("rsaPrivateKeyData")
                rsa_private_key_passphrase = auth_config.get("rsaPrivateKeyPassphrase")

                if not all([client_id, client_secret, enterprise_id, jwt_key_id, rsa_private_key_data]):
                    raise ValueError("client_id, client_secret, enterprise_id, jwt_key_id, and rsa_private_key_data are required for jwt auth_type")

                config = BoxJWTConfig(
                    client_id=client_id,
                    client_secret=client_secret,
                    enterprise_id=enterprise_id,
                    jwt_key_id=jwt_key_id,
                    rsa_private_key_data=rsa_private_key_data,
                    rsa_private_key_passphrase=rsa_private_key_passphrase
                )
                return await cls.build_with_config(config)

            elif auth_type == "OAUTH":
                credentials_config = auth_config.get("credentials", {})
                client_id = auth_config.get("clientId")
                client_secret = auth_config.get("clientSecret")
                access_token = credentials_config.get("access_token")
                refresh_token = credentials_config.get("refresh_token")

                if not all([client_id, client_secret, access_token]):
                    raise ValueError("client_id, client_secret, and access_token are required for oauth2 auth_type")

                config = BoxOAuth2Config(
                    client_id=client_id,
                    client_secret=client_secret,
                    access_token=access_token,
                    refresh_token=refresh_token
                )
                return await cls.build_with_config(config)

            elif auth_type == "OAUTH_CODE":
                client_id = auth_config.get("clientId")
                client_secret = auth_config.get("clientSecret")
                code = credentials_config.get("code")
                redirect_uri = auth_config.get("redirectUri")

                if not all([client_id, client_secret, code]):
                    raise ValueError("client_id, client_secret, and code are required for oauth_code auth_type")

                config = BoxOAuthCodeConfig(
                    client_id=client_id,
                    client_secret=client_secret,
                    code=code,
                    redirect_uri=redirect_uri
                )
                return await cls.build_with_config(config)

            else:
                raise ValueError(f"Unsupported auth_type: {auth_type}")

        except Exception as e:
            logger.error(f"Failed to build Box client from services: {error_text(e)}")
            raise ValueError(f"Failed to build Box client: {str(e)}")

    @staticmethod
    async def _get_connector_config(config_service: ConfigurationService, connector_instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Get connector configuration from config service"""
        try:
            config_path = f"/services/connectors/{connector_instance_id}/config"
            config_data = await config_service.get_config(config_path)
            if not config_data:
                raise ValueError(f"Failed to get Box connector configuration for instance {connector_instance_id}")
            return config_data
        except Exception as e:
            raise ValueError(f"Failed to get {connector_instance_id} configuration: {str(e)}")
