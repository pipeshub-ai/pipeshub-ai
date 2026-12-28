import asyncio
import json
import logging
import math
import os
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Optional

import jwt
from fastapi import HTTPException, Request, status
from jwt import PyJWTError

from app.api.middlewares.caller_role import (
    CallerRole,
    CallerRoleCache,
    CallerRoleStatus,
    fetch_caller_role,
    normalize_auth_role,
    repeats_a_credential_header,
)
from app.api.middlewares.ingest_scope import (
    carries_ingest_scope,
    route_accepts_ingest,
    unknown_ingest_path,
    weigh_push_switch,
)
from app.api.middlewares.principal_kind import (
    PRINCIPAL_APP,
    PRINCIPAL_HUMAN,
    PRINCIPAL_SERVICE,
    PRINCIPAL_UNKNOWN,
    oauth_principal_kind,
)
from app.api.middlewares.token_policy import (
    AuthTokenType,
    ScopeLike,
    accepted_service_scopes,
    has_service_scope,
    is_service_token,
    scope_value,
    token_scopes,
)
from app.config.configuration_service import ConfigurationService
from app.config.constants.service import (
    READER_LIMIT_CLAIM,
    TokenScopes,
    config_node_constants,
)
from app.config.replace_unreadable import bind_grant as bind_replace_unreadable_grant
from app.core.db.uow import reserved_lane
from app.core.org_context import OrgContext, set_request_context
from app.utils import error_class
from app.utils.logging_fields import log_event, log_once
from app.utils.request_context import get_context as get_request_context
from app.utils.request_context import set_context_org
from app.utils.user_lookup import raise_if_unavailable

# Marks the dependency that states which token classes a route accepts; the route
# inventory test requires one on every route so no route admits service tokens by omission.
AUTH_POLICY_ATTR = "__auth_policy__"

# Set only by the regular path from a verified OAuth access token; a service token that
# arrives carrying them must not be able to pose as an OAuth client.
_OAUTH_DERIVED_CLAIMS = (
    "isOAuth",
    "oauthScopes",
    "oauthClientId",
    "knowledgeLimit",
    "actsAsServiceAccount",
    "principalKind",
    "appId",
)

#: Who is behind a request, set here and never read from a claim (see
#: `principal_kind`): `human` (a session, a PAT, an authorization-code token, or
#: a delegated token acting as its person), `app` (a client_credentials token),
#: `service_account` (a service account's own token), `service` (a
#: service-to-service token). A run that must answer as a person refuses
#: everything but `human`.

#: What the user let a connected app see (``apps`` / ``recordGroups`` /
#: ``records``), signed into the app's OAuth or personal access token by Node.
KNOWLEDGE_LIMIT_CLAIM = "knowledgeLimit"
#: Whether the identity this token acts as is a service account rather than a
#: person. Set by Node only on a client_credentials token whose application names
#: one (``oauth_token.service.ts``). Nothing authorises on it; it is for code that
#: has to treat a machine identity differently from a colleague.
SERVICE_IDENTITY_CLAIM = "actsAsServiceAccount"
_KNOWLEDGE_LIMIT_KEYS = ("apps", "recordGroups", "records")

DEFAULT_SESSION_CHECK_TTL_SECONDS = 30.0

#: Scopes no token may hold any more; mirrors ``RetiredTokenScopes`` in the Node API.
RETIRED_TOKEN_SCOPES = frozenset({"config:write"})
#: Client id prefix of a personal access token; mirrors ``PAT_APP_CLIENT_ID_PREFIX`` in the Node API.
PAT_CLIENT_ID_PREFIX = "pat-system:"
#: Scopes a personal access token keeps only while its owner is an org admin; mirrors ``AdminOnlyScopes``
#: in the Node API.
ADMIN_ONLY_TOKEN_SCOPES = frozenset({
    "org:write", "org:admin", "user:invite", "user:delete", "usergroup:write", "team:write",
    "crawl:write", "crawl:delete", "data_explorer:read",
})


def session_check_ttl_seconds() -> float:
    """How long Node's answer about a session token is reused (``SESSION_CHECK_CACHE_SECONDS``).

    This bounds both how late signing out, a password change or a lockout takes effect
    here and how often each session costs Node a lookup.
    """
    raw = os.environ.get("SESSION_CHECK_CACHE_SECONDS", "").strip()
    try:
        ttl = float(raw) if raw else DEFAULT_SESSION_CHECK_TTL_SECONDS
    except ValueError:
        return DEFAULT_SESSION_CHECK_TTL_SECONDS
    return ttl if 0 <= ttl < float("inf") else DEFAULT_SESSION_CHECK_TTL_SECONDS


_session_checks = CallerRoleCache(ttl_seconds=session_check_ttl_seconds(), max_entries=10_000)


class AuthRejected(HTTPException):
    """An auth refusal: the client gets the same status, detail and headers as from an ``HTTPException``;
    ``reason`` is never sent, it goes on the request's ``http.request.end`` line."""

    def __init__(self, status_code: int, detail: str, *, reason: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.reason = reason


_BEARER = {"WWW-Authenticate": "Bearer"}


def _invalid_credentials(reason: str) -> AuthRejected:
    return AuthRejected(status.HTTP_401_UNAUTHORIZED, "Could not validate credentials", reason=reason, headers=_BEARER)


def _check_failed() -> AuthRejected:
    # A bug in the check is ours, not the token's: a 401 would tell the client to drop a token that is fine.
    rejected = AuthRejected(status.HTTP_500_INTERNAL_SERVER_ERROR, "Internal server error", reason="auth_error")
    # The request line classifies a 500 by its cause; one that carries a status (an HTTP client's 404) is still ours.
    error_class.mark_error(rejected, "internal")
    return rejected


async def get_config_service(request: Request) -> ConfigurationService:
    """Get configuration service from request container."""
    container = request.app.container
    config_service = container.config_service()
    return config_service


def extract_bearer_token(authorization_header: Optional[str]) -> str:
    """
    Extract JWT token from Authorization header.

    Args:
        authorization_header: The Authorization header value (e.g., "Bearer <token>")

    Returns:
        str: The extracted JWT token

    Raises:
        HTTPException: If Authorization header is missing or malformed
    """
    if not authorization_header:
        raise AuthRejected(
            status.HTTP_401_UNAUTHORIZED, "Authorization header is missing", reason="missing_header", headers=_BEARER,
        )

    if not authorization_header.isascii() or not authorization_header.startswith("Bearer "):
        raise AuthRejected(
            status.HTTP_401_UNAUTHORIZED, "Authorization header must start with 'Bearer '", reason="bad_scheme",
            headers=_BEARER,
        )

    # Extract token after "Bearer "
    token = authorization_header[7:].strip()

    if not token:
        raise AuthRejected(
            status.HTTP_401_UNAUTHORIZED, "Token is missing in Authorization header", reason="missing_token",
            headers=_BEARER,
        )

    return token


def _normalize_knowledge_limit(limit: object) -> dict[str, list[str]]:
    """A limit that can't be read names nothing, so it reaches nothing."""
    limit = limit if isinstance(limit, dict) else {}
    return {
        key: [i for i in limit.get(key) or [] if isinstance(i, str) and i]
        if isinstance(limit.get(key), list) else []
        for key in _KNOWLEDGE_LIMIT_KEYS
    }


def _normalize_regular_payload(payload: dict[str, Any], token: str) -> dict[str, Any]:
    """Add metadata and normalize OAuth tokens for scope enforcement."""
    payload["user"] = token
    payload["token_type"] = AuthTokenType.REGULAR.value
    for claim in ("principalKind", "appId"):
        payload.pop(claim, None)
    payload["principalKind"] = PRINCIPAL_HUMAN
    limit = payload.pop(KNOWLEDGE_LIMIT_CLAIM, None)
    # Dropped unless the client_credentials branch below puts it back, so the
    # claim on a session or a user grant is never honoured.
    acts_as_service_account = payload.pop(SERVICE_IDENTITY_CLAIM, None) is True
    if payload.get("tokenType") == "oauth":
        # "".split(" ") is [""]. A token with no scope names is not a grant.
        scopes = str(payload.get("scope") or "").split()
        if not scopes:
            raise _invalid_credentials("no_scopes")
        payload["isOAuth"] = True
        # A token issued before config:write was retired keeps it in its claim; it no longer
        # counts (organization configuration changes only from an interactive session).
        payload["oauthScopes"] = [s for s in scopes if s not in RETIRED_TOKEN_SCOPES]
        payload["oauthClientId"] = payload.get("client_id")
        if limit is not None:
            payload[KNOWLEDGE_LIMIT_CLAIM] = _normalize_knowledge_limit(limit)
        kind = oauth_principal_kind(payload)
        if kind == PRINCIPAL_UNKNOWN:
            raise _invalid_credentials("unknown_principal")
        # A service account's own token keeps its `userId` (the account), so
        # the routes that read as the account still do; the kind tells a route
        # that needs a person that none is present.
        payload["principalKind"] = kind
        # A client_credentials token has no caller of its own: its userId is
        # the client id. The `createdBy` claim carries the identity it acts
        # as, which Node resolves when minting the token — the application's
        # chosen service account where one has been set, and its creator
        # otherwise. The claim keeps its original name for tokens already in
        # circulation; it means "the identity", not "who made the app".
        #
        # Pointing an application at a different identity revokes the tokens
        # it has already issued, so a claim reaching here is never stale.
        #
        # `userId` keeps carrying that identity so every route that reads it
        # behaves as before, but the request is marked as an app so that a
        # route which needs a person can tell.
        if kind == PRINCIPAL_APP:
            payload["appId"] = payload["client_id"]
            if payload.get("createdBy"):
                payload["userId"] = payload["createdBy"]
                payload[SERVICE_IDENTITY_CLAIM] = acts_as_service_account

    payload["role"] = normalize_auth_role(payload.get("role"))
    return payload


def connection_limit(user: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """What the connected app making this request may see, or None when it may
    see everything its user can (a session, or an app given no limit). A project's
    grant, sent with a service token, carries the limit of the token that asked for it."""
    limit = (user or {}).get(KNOWLEDGE_LIMIT_CLAIM)
    return limit if limit is None or isinstance(limit, dict) else _normalize_knowledge_limit(limit)


def bind_reader_limit(request: Request, claims: Mapping[str, Any]) -> bool:
    """Hold this request to the connected app's limit its service token names, as if the app had called; whether it
    names one. A claim that is not a limit admits nothing. Only for a route that reads for the token's user."""
    limit = claims.get(READER_LIMIT_CLAIM)
    if limit is None:
        return False
    request.state.user = {
        **claims, KNOWLEDGE_LIMIT_CLAIM: _normalize_knowledge_limit(limit if isinstance(limit, dict) else {}),
    }
    return True


def _normalize_scoped_payload(payload: dict[str, Any], token: str) -> dict[str, Any]:
    # A project's grant is sent for a user, whose own token may be limited. The claim says so either way: null for no limit.
    limit = payload.get(KNOWLEDGE_LIMIT_CLAIM, "missing")
    for claim in _OAUTH_DERIVED_CLAIMS:
        payload.pop(claim, None)
    if payload.get("userId") and TokenScopes.PROJECT_FILES_GRANT.value in token_scopes(payload) and limit is not None:
        if not isinstance(limit, dict):
            raise _invalid_credentials("knowledge_limit_unread")
        payload[KNOWLEDGE_LIMIT_CLAIM] = _normalize_knowledge_limit(limit)
    payload["user"] = token
    payload["token_type"] = AuthTokenType.SCOPED.value
    payload["principalKind"] = PRINCIPAL_SERVICE
    payload.pop("appId", None)
    # A service token never carries org-admin rights, whatever its claims say.
    payload["role"] = "member"
    return payload


# Authentication logic
async def isJwtTokenValid(request: Request) -> dict:
    """
    Authenticate the bearer token and classify it.

    Regular tokens (``jwtSecret``) are user sessions and OAuth/PAT access tokens.
    Service tokens (``scopedJwtSecret``) are accepted only when they carry one of
    ``accepted_service_scopes()``; see ``token_policy`` for why the signature alone
    is not enough.

    Args:
        request: FastAPI request object

    Returns:
        dict: Decoded JWT payload with token metadata:
            - All original payload fields
            - "user": The original token string
            - "token_type": Either "regular" or "scoped"

    Raises:
        HTTPException: 401 if the token is invalid or its class is not accepted,
            500 if the secrets are not configured or cannot be read,
            503 (with Retry-After) if the store could not answer just now
    """
    logger = request.app.container.logger()
    try:
        config_service = await get_config_service(request)
        try:
            secret_keys = await config_service.get_config(
                config_node_constants.SECRET_KEYS.value, use_cache=True, raise_on_error=True,
            )
        except Exception as e:
            # An outage is retried; any other failed read is a config fault, never the token's.
            raise_if_unavailable(e)
            error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
            raise ValueError("Secret keys configuration could not be read") from e

        if not secret_keys:
            raise ValueError("Secret keys configuration not found")

        regular_jwt_secret = secret_keys.get("jwtSecret")
        scoped_jwt_secret = secret_keys.get("scopedJwtSecret")
        algorithm = os.environ.get("JWT_ALGORITHM", "HS256")
        if not regular_jwt_secret:
            raise ValueError("Missing jwtSecret in configuration")

        if not scoped_jwt_secret and log_once("auth.scoped_jwt_secret_missing", 3600):
            logger.warning("scopedJwtSecret not found in configuration - service tokens are disabled")

        if repeats_a_credential_header(request.headers):
            raise AuthRejected(
                status.HTTP_401_UNAUTHORIZED, "Send each credential header only once.", reason="repeated_header",
                headers=_BEARER,
            )
        authorization_header = request.headers.get("Authorization")
        token = extract_bearer_token(authorization_header)

        try:
            # The audience is checked where it means something, at /mcp in the Node API; PyJWT
            # would otherwise refuse every token that names one.
            payload = jwt.decode(
                token, regular_jwt_secret, algorithms=[algorithm], options={"verify_aud": False}
            )
            logger.debug("Validated token using regular JWT secret")
            if carries_ingest_scope(payload) and not await route_accepts_ingest(request, payload.get("orgId")):
                if await unknown_ingest_path(request):
                    raise AuthRejected(
                        status.HTTP_404_NOT_FOUND, {"code": "not_found", "message": "There is no such route."},
                        reason="unknown_path")
                raise _invalid_credentials("scope_not_accepted")
            return _normalize_regular_payload(payload, token)
        except jwt.ExpiredSignatureError:
            regular_reason = "expired"
        except PyJWTError:
            regular_reason = "invalid_token"

        if not scoped_jwt_secret:
            raise _invalid_credentials(regular_reason)

        try:
            payload = jwt.decode(token, scoped_jwt_secret, algorithms=[algorithm])
        except jwt.ExpiredSignatureError:
            raise _invalid_credentials("expired") from None
        except PyJWTError:
            raise _invalid_credentials(regular_reason) from None

        scopes = token_scopes(payload)
        if not scopes & accepted_service_scopes():
            logger.warning(
                "Rejected service token: scopes %s are not accepted by this service",
                sorted(scopes),
            )
            raise _invalid_credentials("scope_not_accepted")

        logger.debug("Validated service token with scopes %s", sorted(scopes))
        return _normalize_scoped_payload(payload, token)

    except HTTPException:
        raise
    except ValueError as e:
        # Configuration errors are 500, not 401; the request's line logs this with the ValueError's stack.
        raise AuthRejected(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Authentication configuration error", reason="auth_config",
        ) from e
    except Exception as e:
        error_class.log_failure(logger, "auth.unexpected_error", e, error_class="internal", include_error_text=False)
        raise _check_failed() from e


# Dependency for injecting authentication
async def authMiddleware(request: Request) -> Request:
    """
    FastAPI middleware dependency for authenticating requests.

    Validates the bearer token and attaches the authenticated identity to
    request.state.user. Accepts regular tokens and service tokens with an
    accepted scope; routes then decide which of those they admit.

    Args:
        request: FastAPI request object
    Returns:
        Request: The request object with authenticated user info in request.state.user
    Raises:
        HTTPException: If authentication fails
    """
    logger = request.app.container.logger()
    try:
        payload = await isJwtTokenValid(request)
        payload["role"] = await resolve_request_role(request, payload)

        # Attach the authenticated user information to the request state
        request.state.user = payload
        _bind_org_context(request, payload)
        if payload.get("orgId"):
            await weigh_push_switch(request, payload["orgId"])
        await bind_replace_unreadable_grant(request, payload)

        logger.debug(f"Authentication successful. Token type: {payload.get('token_type', 'unknown')}")

    except HTTPException as e:
        # Re-raise HTTP exceptions as-is to preserve status codes and details
        raise e
    except Exception as e:
        raise_if_unavailable(e)
        error_class.log_failure(logger, "auth.unexpected_error", e, error_class="internal", include_error_text=False)
        raise _check_failed() from e

    return request


# Pre-org routes: the only paths that accept a service token with no ``orgId``. Any other
# route receiving one answers 401 (same as ``service_token_org``). Keep in sync with docs/org-context.md.
PRE_ORG_SERVICE_ROUTES = frozenset({"/api/v1/parse/providers", "/parse-pdf", "/table-structure"})


def _bind_org_context(request: Request, payload: dict[str, Any]) -> None:
    """Bind the verified token's org for the rest of the request (never a client field)."""
    scoped = payload.get("token_type") == AuthTokenType.SCOPED.value
    org_id = payload.get("orgId")
    if not org_id:
        if scoped and getattr(getattr(request, "url", None), "path", None) not in PRE_ORG_SERVICE_ROUTES:
            raise AuthRejected(status.HTTP_401_UNAUTHORIZED, "Token missing orgId", reason="missing_org")
        return  # stays unbound: current() fails closed
    rc = get_request_context()
    set_request_context(OrgContext(
        org_id=org_id,
        user_id=payload.get("userId"),
        kind="service" if scoped else "user",
        source="scoped_jwt" if scoped else "jwt",
        request_id=rc.root_id if rc else "-",
    ))
    # Context middleware runs before auth, so this is the first point the org is known.
    set_context_org(org_id)


# How long a turn waits for the caller's stored role before it goes on without the measurement frames.
MEASUREMENT_ROLE_TIMEOUT_S = 0.3


async def may_receive_measurement_frames(request: Request) -> bool:
    """Whether a caller's ``includeRetrievalContext`` is honoured: the run's measurement frames carry per-call cache
    reads and writes, which tell when the same prompt was sent before, so they go to an org admin or a service account
    (evaluation clients run as one), never to a member. Both come from Node's answer about the stored user, as Node
    itself decides it: never a claim on the token, which a demoted admin's unexpired token still carries. The frames
    are extra, so a role Node does not answer within ``MEASUREMENT_ROLE_TIMEOUT_S`` drops them and the turn goes on; a
    token Node refuses is still the 401."""
    async def ask() -> CallerRole:
        return await fetch_caller_role(request, await get_config_service(request))

    try:
        caller = await asyncio.wait_for(ask(), MEASUREMENT_ROLE_TIMEOUT_S)
    except Exception:  # a timeout or a failed read: the role is unread, which is "not allowed"
        caller = CallerRole(CallerRoleStatus.UNKNOWN)
    if caller.status is CallerRoleStatus.REJECTED:
        _refuse_unconfirmed(caller, "Token is no longer valid", "token_revoked")
    if caller.status is CallerRoleStatus.UNKNOWN:
        if log_once("auth.measurement_frames_role_unread", 60):
            log_event(
                logging.getLogger(__name__), "measurement_frames.dropped", level=logging.WARNING, reason="role_unread",
            )
        return False
    return caller.is_admin or caller.is_service_account


def is_request_admin(request: Request) -> bool:
    """Org-admin from JWT role on request.state.user."""
    user = getattr(request.state, "user", None) or {}
    getter = getattr(user, "get", None)
    role = getter("role") if callable(getter) else None
    return normalize_auth_role(role) == "admin"


async def resolve_request_role(request: Request, payload: dict[str, Any]) -> str:
    """Org role for the authenticated caller, once Node has confirmed the token is live.

    A signature proves only that a token was issued. Whether a session has since
    ended (signed out, password changed, account locked or deleted) or an OAuth/PAT
    token been revoked is known to Node alone, so both are checked there, and a token
    Node refuses, or could not confirm, is refused here. Service tokens are not.

    A session's role is its claim, which is current because Node ends every session
    when a role changes. OAuth/PAT tokens carry none, so theirs is Node's.
    """
    if is_service_token(payload):
        return normalize_auth_role(payload.get("role"))

    config_service = await get_config_service(request)
    if payload.get("isOAuth"):
        caller = await fetch_caller_role(request, config_service)
        _refuse_unconfirmed(caller, "Token is no longer valid", "token_revoked")
        if caller.knowledge_limit_given:
            # A personal access token's owner may have changed its limit since it was
            # signed; what Node stores now is the limit, not the claim.
            if caller.knowledge_limit is None:
                payload.pop(KNOWLEDGE_LIMIT_CLAIM, None)
            else:
                payload[KNOWLEDGE_LIMIT_CLAIM] = _normalize_knowledge_limit(caller.knowledge_limit)
        # A personal access token outlives its owner's demotion; Node drops its admin-only scopes once the owner is
        # no longer an admin, and so do we. Other tokens are left alone, as in Node. Node refuses a token left with
        # none, so ``_refuse_unconfirmed`` above has already answered that one.
        client_id = payload.get("client_id")
        if caller.role != "admin" and isinstance(client_id, str) and client_id.startswith(PAT_CLIENT_ID_PREFIX):
            payload["oauthScopes"] = [s for s in payload.get("oauthScopes", []) if s not in ADMIN_ONLY_TOKEN_SCOPES]
        return caller.role

    # Node's remembered answer is reused only while Node has recorded that its session-end records are complete: just after
    # a restart some may not be written yet, and until then Node is asked each time.
    caller = await _session_checks.get(
        payload["user"],
        lambda: fetch_caller_role(request, config_service),
        use_cached=await _session_end_records_complete(config_service),
    )
    _refuse_unconfirmed(caller, "Your session has ended. Please sign in again.", "session_ended")
    # Node's answer above may be up to ``SESSION_CHECK_CACHE_SECONDS`` old; a sign-out, password change, role change,
    # lock or deletion since then is read here, on every request, from the store Node writes it to, so the token is
    # refused at once.
    await _refuse_if_session_ended(config_service, payload)
    return normalize_auth_role(payload.get("role"))


#: Where Node records when an account's session last ended: ``<prefix><orgId>/<userId>`` holds
#: ``{"at": epoch ms, "type": what ended it}``, and ``<prefix><orgId>/_org`` the same for a whole organisation that was
#: removed (``SESSION_ENDED_PREFIX`` in the Node API). ``at`` is the latest such time. Plaintext, see ``UNENCRYPTED_PREFIXES``.
SESSION_ENDED_PREFIX = "/services/platform/sessionEnded/"
ORG_SESSION_ENDED_KEY = "_org"

#: How long the store may take to answer before the request is told to come back (it is not left waiting on a store
#: that retries for a minute).
SESSION_ENDED_READ_TIMEOUT_SECONDS = 1.5


#: Where Node records whether its session-end records are complete (``REPLAY_STATE_KEY`` in the Node API): ``{"state":
#: "running" | "done", "at": epoch ms, "instance": id}``. Written at Node's start (``running``) and when it has finished
#: writing the records again from its stored rows (``done``). Plaintext, under the same prefix as the records.
REPLAY_STATE_KEY = f"{SESSION_ENDED_PREFIX}_replay"


def _is_finite_json_number(value: object) -> bool:
    """A JSON number that is finite, as Node reads the time of the replay state (a string, a boolean or an infinity is not one)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _replay_state(value: object) -> str | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict) and _is_finite_json_number(value.get("at")):
        state = value.get("state")
        if state in ("running", "done"):
            return state
    return None


async def _session_end_records_complete(config_service: ConfigurationService) -> bool:
    """Whether Node's remembered answers may be used: only when Node says its session-end records are complete.

    A missing, ``running`` or unparsable state means they may not be, so the answer is no. A state that cannot be read at
    all is the store not answering: remembered answers are dropped and the request is told to come back (503), as for any
    other read of the session-end store, without asking Node.
    """
    return _replay_state(await _read_session_end(config_service, REPLAY_STATE_KEY)) == "done"


def _epoch_ms(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _session_end_time(recorded: object) -> float | None:
    """The time in what Node stored (a record, or a bare number from before records), or None when there is none."""
    if isinstance(recorded, dict):
        return _epoch_ms(recorded.get("at"))
    return _epoch_ms(recorded)


def unconfirmed_caller() -> AuthRejected:
    """Node, or the store it records session ends in, could not say whether the caller is still signed in or what
    role they hold: retry, don't refuse.

    A new exception per call: an exception carries its request's traceback and must not be shared."""
    return AuthRejected(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "We couldn't confirm your sign-in just now. Please try again in a few seconds.",
        reason="unconfirmed",
        headers={"Retry-After": "5"},
    )


def confirmed_role(caller: CallerRole) -> CallerRole:
    """Node's answer about the caller, for a role check made after sign-in: when Node gave none, the sign-in 503, never
    "not an administrator"."""
    if caller.status is CallerRoleStatus.UNKNOWN:
        raise unconfirmed_caller()
    return caller


async def _read_session_end(config_service: ConfigurationService, key: str) -> object:
    try:
        with reserved_lane():      # not behind the chats' statements in the main pool: under load that wait alone passed the timeout
            return await asyncio.wait_for(
                config_service.get_config(key, use_cache=False, raise_on_error=True, keep_in_cache=False),
                timeout=SESSION_ENDED_READ_TIMEOUT_SECONDS,
            )
    except Exception as exc:  # a timeout or any store failure is "cannot confirm"
        # Node's remembered answers are not trusted while the store holding the records does not answer.
        _session_checks.drop_answers()
        raise unconfirmed_caller() from exc


async def _refuse_if_session_ended(config_service: ConfigurationService, payload: dict[str, Any]) -> None:
    """Refuses a session token whose session began at or before the latest time anything ended it.

    The session began at the token's ``sst`` (set at sign-in, never renewed by a refresh); a sign-out, password change,
    role change, lock, deletion, a membership ending or the organisation being removed after that ends it, whatever
    came after. A token with no ``sst`` is from before sessions had one and is refused. A store that cannot be read
    is not "nothing happened": the answer is 503, quickly, with ``Retry-After``.
    """
    user_id, org_id = payload.get("userId"), payload.get("orgId")
    if not isinstance(user_id, str) or not isinstance(org_id, str) or not user_id or not org_id:
        return
    started = _epoch_ms(payload.get("sst"))
    if started is None:
        raise _session_ended("no_session_start")
    for key in (f"{SESSION_ENDED_PREFIX}{org_id}/{user_id}", f"{SESSION_ENDED_PREFIX}{org_id}/{ORG_SESSION_ENDED_KEY}"):
        ended = _session_end_time(await _read_session_end(config_service, key))
        if ended is not None and ended >= started:
            _session_checks.forget(payload["user"])
            raise _session_ended("session_ended")


def _session_ended(reason: str) -> AuthRejected:
    return AuthRejected(
        status.HTTP_401_UNAUTHORIZED,
        "Your session has ended. Please sign in again.",
        reason=reason,
        headers=_BEARER,
    )


def _refuse_unconfirmed(caller: CallerRole, rejected_detail: str, rejected_reason: str) -> None:
    if caller.status is CallerRoleStatus.REJECTED:
        raise AuthRejected(status.HTTP_401_UNAUTHORIZED, rejected_detail, reason=rejected_reason, headers=_BEARER)
    if caller.status is CallerRoleStatus.UNKNOWN:
        # Without Node's answer a revoked token looks exactly like a valid one.
        raise unconfirmed_caller()


@dataclass(frozen=True)
class AuthPolicy:
    """What a route's auth dependency admits; attached to it under ``AUTH_POLICY_ATTR``."""

    kind: Literal["scopes", "service", "deny_service"]
    service_scopes: frozenset[str] = frozenset()
    oauth_scopes: frozenset[str] = frozenset()


def _tag_auth_policy(
    dependency: Callable[..., Any],
    kind: Literal["scopes", "service", "deny_service"],
    service_scopes: Iterable[ScopeLike] = (),
    oauth_scopes: Iterable[ScopeLike] = (),
) -> Callable[..., Any]:
    policy = AuthPolicy(
        kind,
        frozenset(scope_value(scope) for scope in service_scopes),
        frozenset(scope_value(scope) for scope in oauth_scopes),
    )
    setattr(dependency, AUTH_POLICY_ATTR, policy)
    return dependency


def _authenticated_user(request: Request) -> Mapping[str, Any]:
    user = getattr(request.state, "user", None)
    if user is None:
        raise AuthRejected(status.HTTP_401_UNAUTHORIZED, "Authentication required", reason="unauthenticated",
                           headers=_BEARER)
    return user


def require_scopes(
    *required_scopes: str,
    service_scopes: Iterable[ScopeLike] = (),
) -> Callable[..., Coroutine[Any, Any, None]]:
    """
    FastAPI dependency factory stating which tokens a user-facing route accepts.

    Args:
        *required_scopes: OAuth scopes; an OAuth/PAT token needs at least one (OR logic).
            Session tokens are not scope-restricted.
        service_scopes: Service-token scopes this route admits. Empty (the default)
            rejects every service token with 403.
    """
    admitted_service_scopes = tuple(service_scopes)

    async def _check_scopes(request: Request) -> None:
        user = _authenticated_user(request)

        if is_service_token(user):
            if has_service_scope(user, *admitted_service_scopes):
                return
            raise AuthRejected(status.HTTP_403_FORBIDDEN, "This route does not accept service tokens",
                               reason="service_token_not_allowed")

        if not user.get("isOAuth", False):
            return

        token_scopes = user.get("oauthScopes", [])
        if not any(scope in token_scopes for scope in required_scopes):
            raise AuthRejected(status.HTTP_403_FORBIDDEN, f"Insufficient scope. Required: {' or '.join(required_scopes)}",
                               reason="insufficient_scope")

    return _tag_auth_policy(_check_scopes, "scopes", admitted_service_scopes, required_scopes)


def require_service_token(*scopes: ScopeLike) -> Callable[..., Coroutine[Any, Any, Mapping[str, Any]]]:
    """
    FastAPI dependency factory for internal service-to-service routes.

    Only a service token carrying one of ``scopes`` passes; session and OAuth/PAT
    tokens get 403. Returns the validated claims so handlers never re-decode the JWT.
    """
    if not scopes:
        raise ValueError("require_service_token needs at least one scope")

    async def _check_service_token(request: Request) -> Mapping[str, Any]:
        user = _authenticated_user(request)
        if not has_service_scope(user, *scopes):
            raise AuthRejected(status.HTTP_403_FORBIDDEN, "This route requires a service token",
                               reason="service_token_required")
        return user

    return _tag_auth_policy(_check_service_token, "service", scopes)


def service_token_org(claims: Mapping[str, Any], requested_org_id: str | None = None) -> str:
    """Org a service token acts for; a caller-supplied org may only repeat it."""
    org_id = claims.get("orgId")
    if not org_id:
        raise AuthRejected(status.HTTP_401_UNAUTHORIZED, "Token missing orgId", reason="missing_org")
    if requested_org_id and requested_org_id != org_id:
        raise AuthRejected(status.HTTP_403_FORBIDDEN, "org_id does not match the service token", reason="org_mismatch")
    return org_id


async def deny_service_tokens(request: Request) -> None:
    """FastAPI dependency for routes open to any authenticated user but never to service tokens."""
    if is_service_token(_authenticated_user(request)):
        raise AuthRejected(status.HTTP_403_FORBIDDEN, "This route does not accept service tokens",
                           reason="service_token_not_allowed")


_tag_auth_policy(deny_service_tokens, "deny_service")


#: Same wording as the Node API's session-only refusal (require-session-auth.middleware.ts).
SESSION_ONLY_DETAIL = (
    "This endpoint requires an interactive user session; OAuth access tokens and personal "
    "access tokens are not accepted"
)


def refuse_delegated_caller(request: Request) -> None:
    """403 for a caller on an OAuth access token, a personal access token or a
    client_credentials token (all ``isOAuth``), whatever its scopes.

    For writes that mint or hold credentials, point stored credentials at another host, or
    run a local command. Node forwards the caller's own token, so a request Node makes for
    an interactive session arrives as a session token and passes.
    """
    if _authenticated_user(request).get("isOAuth") is True:
        raise AuthRejected(status.HTTP_403_FORBIDDEN, SESSION_ONLY_DETAIL, reason="session_required")


async def require_interactive_session(request: Request) -> None:
    """FastAPI dependency form of `refuse_delegated_caller` for a route as a whole."""
    refuse_delegated_caller(request)


def is_set_value(value: object) -> bool:
    """Whether a body value sets anything: ``None``, ``{}`` and ``[]`` do not; an object or list
    with any entry (a ``null`` entry included, since a handler may read it as "clear this") does,
    and so does any scalar, an empty string or ``0`` among them. The key names inside are not
    looked at."""
    if value is None:
        return False
    if isinstance(value, (dict, list)):
        return len(value) > 0
    return True


def _outside_allowlist(
    body: object, allowed: Mapping[str, bool | Iterable[str]], empty_allowed: frozenset[str], prefix: str = "",
) -> bool:
    if not is_set_value(body):
        return False
    if not isinstance(body, dict):
        return True
    for key, value in body.items():
        rule = allowed.get(key)
        if rule is None or rule is False:
            # Off the list: refused whenever present, unless this path may be sent empty.
            if f"{prefix}{key}" in empty_allowed and not is_set_value(value):
                continue
            return True
        if rule is True:
            continue
        if _outside_allowlist(value, dict.fromkeys(rule, True), empty_allowed, f"{prefix}{key}."):
            return True
    return False


def require_interactive_session_except(
    allowed: Mapping[str, bool | Iterable[str]],
    empty_allowed: Iterable[str] = (),
) -> Callable[..., Coroutine[Any, Any, None]]:
    """Like `require_interactive_session`, but a delegated caller may still send the keys in
    ``allowed`` (``True`` takes any value, a list of names takes an object whose own keys are
    among them). Any other key is refused whenever it is present, even with an empty value, so a
    field the handler reads but nobody listed (a credential, an OAuth app link, a host) can never
    reach it from a token. ``empty_allowed`` names dotted paths of off-list keys that may be sent
    empty (``{}``, ``[]``, ``null``) because a real caller does; name that caller where it is set.
    An allowlist is used instead of a list of names to refuse because no such list is complete.
    A body that is not valid JSON is left to the handler, which refuses it."""
    rules = {name: (True if rule is True else list(rule)) for name, rule in allowed.items() if rule is not False}
    empty = frozenset(empty_allowed)

    async def _check_body(request: Request) -> None:
        if _authenticated_user(request).get("isOAuth") is not True:
            return
        try:
            body = await request.json()
        except Exception:
            return
        if _outside_allowlist(body, rules, empty):
            raise AuthRejected(status.HTTP_403_FORBIDDEN, SESSION_ONLY_DETAIL, reason="session_required")

    # Read by the route tests to find which keys a route lets a token send.
    _check_body.session_only_allowlist = rules  # type: ignore[attr-defined]
    _check_body.session_only_empty_allowed = sorted(empty)  # type: ignore[attr-defined]
    return _check_body
