"""The caller's live org role, as the Node identity service sees it.

Only Node can tell whether a token has been revoked since it was signed: a session
ended by signing out, a password change, a lockout or the user's deletion, or an
OAuth/PAT token withdrawn. OAuth/PAT tokens also carry no role claim, so their role
comes from here too. ``fetch_caller_role`` forwards the
caller's own credentials to ``GET /api/v1/users/me/role``, so the answer is always
about the caller: there is no user id a caller could steer, and no OAuth scope needed.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Literal, cast

import httpx

from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import (
    DefaultEndpoints,
    TokenScopes,
    config_node_constants,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.jwt import mint_service_token
from app.utils.logger import create_logger
from app.utils.request_context import inject_request_headers

if TYPE_CHECKING:
    import ssl
    from collections.abc import Awaitable, Callable, Mapping

    from fastapi import Request
    from starlette.datastructures import Headers

    from app.config.configuration_service import ConfigurationService

logger = create_logger(__name__)

CALLER_ROLE_PATH = "/api/v1/users/me/role"
KNOWLEDGE_LIMIT_FIELD = "knowledgeLimit"
_TIMEOUT_SECONDS = 5.0
# Node authenticates the caller from the Authorization header, plus the /mcp relay header for a
# token issued for /mcp, which Node accepts elsewhere only as part of an /mcp call. Nothing else
# is sent; cookies in particular can carry a long-lived refresh token.
_FORWARDED_HEADERS = ("authorization", "x-pipeshub-mcp-relay")
SERVICE_AUTHORIZATION_HEADER = "x-service-authorization"
_SERVICE_TOKEN_TTL = timedelta(minutes=5)

Role = Literal["admin", "member"]
Kind = Literal["person", "service"]


def normalize_auth_role(role: object) -> Role:
    """Map a role claim to admin|member. Unknown/missing → member (fail closed)."""
    if isinstance(role, str) and role.strip().lower() == "admin":
        return "admin"
    return "member"


class CallerRoleStatus(Enum):
    VALID = "valid"  # Node authenticated the credentials and returned the role
    REJECTED = "rejected"  # Node refused them: expired, revoked, or the user is gone
    UNKNOWN = "unknown"  # Node could not answer; privileges fail closed


@dataclass(frozen=True)
class CallerRole:
    status: CallerRoleStatus
    role: Role = "member"
    # A personal access token's limit as stored now: its owner can change it after
    # the token is issued, so the signed claim may be stale. ``knowledge_limit_given``
    # is False when Node sent none (an OAuth app's token), and the claim then stands.
    knowledge_limit: dict[str, object] | None = None
    knowledge_limit_given: bool = False
    # Whether the credentials belong to a person or a service account, as stored now.
    kind: Kind = "person"

    @property
    def is_admin(self) -> bool:
        return self.status is CallerRoleStatus.VALID and self.role == "admin"

    @property
    def is_service_account(self) -> bool:
        return self.status is CallerRoleStatus.VALID and self.kind == "service"


_UNKNOWN = CallerRole(CallerRoleStatus.UNKNOWN)


def _str_field(value: object, key: str) -> object:
    return cast("dict[str, object]", value).get(key) if isinstance(value, dict) else None


async def nodejs_endpoint(config_service: ConfigurationService) -> str:
    try:
        # Cached: a store that stalls must not swap a known address for the default. A save drops the cached copy.
        endpoints = cast(
            "object",
            await config_service.get_config(config_node_constants.ENDPOINTS.value, use_cache=True),
        )
    except SecretUnavailable:
        raise
    except Exception as exc:
        logger.warning(
            "Could not read service endpoints (%s); using the default Node endpoint",
            type(exc).__name__,
        )
        endpoints = None
    # Node never writes "nodejs"; it writes "iam" with the port it listens on,
    # which is 3001 under Helm, not the 3000 default.
    for service in ("nodejs", "iam"):
        endpoint = _str_field(_str_field(endpoints, service), "endpoint")
        if isinstance(endpoint, str) and endpoint:
            return endpoint.rstrip("/")
    return DefaultEndpoints.NODEJS_ENDPOINT.value.rstrip("/")


@functools.cache
def _ssl_context() -> ssl.SSLContext:
    # A client left to build its own loads the CA bundle each time: about 15 ms of
    # CPU that blocks the event loop, on a path every session request can now reach.
    return httpx.create_ssl_context()


async def _service_credentials(config_service: ConfigurationService) -> dict[str, str]:
    """A service token that lets Node's rate limiter tell this lookup from client traffic.

    Every user's lookup leaves from the same few service addresses, so counted per
    address they would share one allowance. Without the secret the lookup still goes
    out, only counted like any other request.
    """
    try:
        secret_keys = cast(
            "object",
            await config_service.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True),
        )
    except SecretUnavailable:
        # Stored but unreadable (a wrong SECRET_KEY) is not "no secret": the caller gets 503.
        raise
    except Exception as exc:
        logger.warning("Could not read the service secret (%s)", type(exc).__name__)
        return {}
    secret = _str_field(secret_keys, "scopedJwtSecret")
    if not isinstance(secret, str) or not secret:
        return {}
    token = mint_service_token(
        secret, {"scopes": [TokenScopes.CALLER_ROLE.value]}, ttl=_SERVICE_TOKEN_TTL
    )
    return {SERVICE_AUTHORIZATION_HEADER: f"Bearer {token}"}


def repeats_a_credential_header(headers: Headers) -> bool:
    """Whether the request sends a header this module forwards more than once.

    Two checks could read different copies, so the auth gate refuses such a request rather than pick one.
    """
    return any(len(headers.getlist(name)) > 1 for name in _FORWARDED_HEADERS)


def _forwarded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    present = {name.lower(): value for name, value in headers.items()}
    # A value outside ASCII cannot be sent on; Node judges the call without it.
    return {name: present[name] for name in _FORWARDED_HEADERS if present.get(name) and present[name].isascii()}


async def fetch_caller_role(
    request: Request, config_service: ConfigurationService
) -> CallerRole:
    """Ask Node for the role of whoever the request's credentials identify."""
    headers = _forwarded_headers(request.headers)
    if not headers.get("authorization"):
        return _UNKNOWN

    headers.update(await _service_credentials(config_service))
    url = f"{await nodejs_endpoint(config_service)}{CALLER_ROLE_PATH}"
    try:
        # A bad SSL_CERT_FILE or SSL_CERT_DIR raises OSError here; it must answer
        # "unknown" (503), not escape as a refused token (401).
        ssl_context = _ssl_context()
    except OSError as exc:
        logger.warning("Caller role SSL setup failed: %s", type(exc).__name__)
        return _UNKNOWN
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, verify=ssl_context) as client:
            response = await client.get(url, headers=inject_request_headers(headers))
    except httpx.HTTPError as exc:
        logger.warning("Caller role lookup failed: %s", type(exc).__name__)
        return _UNKNOWN

    # 403 is a locked or blocked account: Node has refused the credential, which is a refusal, not an unknown.
    if response.status_code in (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value):
        return CallerRole(CallerRoleStatus.REJECTED)
    if response.status_code != HttpStatusCode.OK.value:
        logger.warning("Caller role lookup returned HTTP %s", response.status_code)
        return _UNKNOWN
    try:
        body: object = response.json()
    except ValueError:
        logger.warning("Caller role lookup returned a non-JSON body")
        return _UNKNOWN
    role = normalize_auth_role(_str_field(body, "role"))
    kind: Kind = "service" if _str_field(body, "kind") == "service" else "person"
    if not isinstance(body, dict) or KNOWLEDGE_LIMIT_FIELD not in body:
        return CallerRole(CallerRoleStatus.VALID, role, kind=kind)
    limit = body[KNOWLEDGE_LIMIT_FIELD]
    if limit is not None and not isinstance(limit, dict):
        # Read as "no limit", a malformed answer would widen the token to everything.
        logger.warning("Caller role lookup returned an unreadable knowledge limit")
        return _UNKNOWN
    return CallerRole(
        CallerRoleStatus.VALID,
        role,
        kind=kind,
        knowledge_limit=cast("dict[str, object] | None", limit),
        knowledge_limit_given=True,
    )


async def fetch_own_identity(
    config_service: ConfigurationService, org_id: str, user_id: str, path: str
) -> dict[str, object] | None:
    """One of Node's internal identity reads (``/api/v1/users/internal/<id>``, ``/api/v1/org/internal``) for exactly this user and org.

    The USER_LOOKUP service token carries both, and Node takes the org from the token, so the answer cannot describe
    another org's records. None when Node has no live record (404); any other failure raises.
    """
    secret = _str_field(
        await config_service.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True), "scopedJwtSecret"
    )
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("the scoped JWT secret is not configured")
    token = mint_service_token(
        secret, {"userId": user_id, "orgId": org_id, "scopes": [TokenScopes.USER_LOOKUP.value]}, ttl=_SERVICE_TOKEN_TTL
    )
    url = f"{await nodejs_endpoint(config_service)}{path}"
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, verify=_ssl_context()) as client:
        response = await client.get(url, headers=inject_request_headers({"authorization": f"Bearer {token}"}))
    if response.status_code == HttpStatusCode.NOT_FOUND.value:
        return None
    response.raise_for_status()
    body: object = response.json()
    return cast("dict[str, object]", body) if isinstance(body, dict) else None


class CallerRoleCache:
    """Node's recent answers about a token, keyed by the token's SHA-256.

    Concurrent lookups for one token share a single call to Node, and a definite
    answer is reused for ``ttl_seconds``: a page load fans out into many requests
    carrying the same token, and they should cost Node one lookup, not one each.
    The price is that a token Node starts refusing is still accepted here until
    the answer it gave last expires. An UNKNOWN answer is never kept, so the next
    request asks again.
    """

    def __init__(
        self,
        ttl_seconds: float,
        max_entries: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._answers: OrderedDict[bytes, tuple[float, CallerRole]] = OrderedDict()
        self._in_flight: dict[bytes, asyncio.Task[CallerRole]] = {}

    def clear(self) -> None:
        self._answers.clear()
        self._in_flight.clear()

    def drop_answers(self) -> None:
        """Forgets every remembered answer. Lookups in flight are kept, so concurrent callers still share them."""
        self._answers.clear()

    def forget(self, token: str) -> None:
        """Drops what is remembered about one token, so the next request asks Node again."""
        self._answers.pop(hashlib.sha256(token.encode()).digest(), None)

    async def get(
        self,
        token: str,
        lookup: Callable[[], Awaitable[CallerRole]],
        *,
        use_cached: bool = True,
    ) -> CallerRole:
        """Node's answer for a token: the one remembered while it is fresh, else a lookup (shared by concurrent callers).

        With ``use_cached=False`` a remembered answer is not used, but the answer the lookup brings is still remembered.
        """
        key = hashlib.sha256(token.encode()).digest()
        cached = self._answers.get(key)
        if cached is not None:
            expires_at, answer = cached
            if use_cached and self._clock() < expires_at:
                return answer
            del self._answers[key]

        task = self._in_flight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._look_up(key, lookup))
            self._in_flight[key] = task
        # One waiter's request being cancelled must not cancel the lookup the others share.
        return await asyncio.shield(task)

    async def _look_up(self, key: bytes, lookup: Callable[[], Awaitable[CallerRole]]) -> CallerRole:
        try:
            answer = await lookup()
        finally:
            self._in_flight.pop(key, None)
        if answer.status is not CallerRoleStatus.UNKNOWN:
            self._answers[key] = (self._clock() + self._ttl_seconds, answer)
            self._answers.move_to_end(key)
            while len(self._answers) > self._max_entries:
                self._answers.popitem(last=False)
        return answer
