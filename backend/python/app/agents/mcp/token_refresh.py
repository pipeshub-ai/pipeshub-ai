"""Shared MCP OAuth token-refresh orchestration.

`app/agents/mcp/oauth_client.py` already centralizes the raw HTTP token exchange/refresh
call (JSON + form-encoded parsing). What used to be duplicated on top of it was the
"resolve which OAuth client (DCR vs admin-configured) backs this instance/owner, load the
credential record, refresh, persist" plumbing — present almost identically in
`api/routes/mcp_servers.py::refresh_oauth_token` and
`connectors/core/base/token_service/mcp_token_refresh_service.py`. This module is the one
place that plumbing lives now; both call sites, plus the agent-loop runtime's on-demand
refresh (`agent_loop/mcp_session.py`), delegate to it.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from contextlib import AbstractContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Any, Optional

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_dcr_client_path,
    get_mcp_instance_path,
    get_mcp_oauth_client_config_path,
    get_mcp_refresh_lock_path,
    get_mcp_shared_dcr_client_path,
)
from app.agents.mcp import cimd
from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp.url_guard import MCPUrlPolicy
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    update_config_changed,
)
from app.harness.credentials.read_through import credentials_switch_on
from app.utils.credential_refresh_log import (
    EVENT_DEAUTHENTICATE_FAILED,
    EVENT_STRIKE,
    Attempt,
    Kind,
    Trigger,
    log_deauthenticated,
    log_refresh_failure,
    log_strike,
    org_of,
    refresh_attempt,
    refresh_scope,
)
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.agents.mcp.models import OAuthTokens

logger = logging.getLogger(__name__)

__all__ = [
    "MCPTokenRefreshError",
    "MCPRefreshLockTimeoutError",
    "credential_scope",
    "resolve_client_credentials",
    "refresh_credential_record",
]


# Two refreshers that read the same refresh token both call the token endpoint, and with a
# provider that rotates refresh tokens the loser persists one the provider has already
# invalidated — the user is silently logged out. The refreshers live in different processes
# (the connectors service's timer and `/oauth/refresh`, the query service's on-demand refresh,
# and every replica of each), so the lock that prevents it is a key in the shared config
# store; the asyncio lock only keeps one process from polling that key against itself.
# Never evicted: one entry per instance/owner pair ever refreshed in this process.
_refresh_locks: "defaultdict[tuple[str, str], asyncio.Lock]" = defaultdict(asyncio.Lock)

# A refusal that says the sign-in can't be renewed (`MCPOAuthError.deauth_reason`) is a strike on the
# credential record, whoever saw it; the third signs it out. One strike per window: the many callers and
# replicas that hear one provider answer together count it once, so a sign-out spans 10 minutes at least
# (the background service's 5-minute scan, three times). A run with no strike for a day (measured from its last
# strike) is forgotten.
MAX_REFRESH_REJECTIONS = 3
STRIKE_SPACING_MS = 300_000
STRIKE_MEMORY_MS = 86_400_000
REJECTIONS_FIELD = "refreshRejections"
LAST_REJECTED_AT_FIELD = "lastRejectedAt"

# Longer than one refresh can take (the token request times out at 15s), so a live holder
# never loses the lock; short enough that a crashed holder blocks refreshes only briefly.
CLUSTER_LOCK_TTL_SECONDS = 60
CLUSTER_LOCK_WAIT_SECONDS = 20.0
_CLUSTER_LOCK_POLL_SECONDS = 0.25


@asynccontextmanager
async def _cluster_refresh_lock(instance_id: str, owner_id: str, config_service: ConfigurationService) -> AsyncIterator[None]:
    key = get_mcp_refresh_lock_path(instance_id, owner_id)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + CLUSTER_LOCK_WAIT_SECONDS
    while not await config_service.create_config_if_absent(key, {"owner": token}, ttl_seconds=CLUSTER_LOCK_TTL_SECONDS):
        if time.monotonic() >= deadline:
            raise MCPRefreshLockTimeoutError(
                f"Another process is still refreshing the token at {get_mcp_credentials_path(instance_id, owner_id)}"
            )
        await asyncio.sleep(_CLUSTER_LOCK_POLL_SECONDS)
    try:
        yield
    finally:
        # Only our own lock: after an expiry another holder may own the key now.
        current = await config_service.get_config(key, default=None, use_cache=False)
        if isinstance(current, dict) and current.get("owner") == token:
            await config_service.delete_config(key)


class MCPTokenRefreshError(ValueError):
    """Raised when a credential record cannot be refreshed (missing refresh token,
    missing tokenUrl, or no resolvable OAuth client) — distinct from
    `oauth_client_module.MCPOAuthError`/`MCPRefreshTokenInvalidError`, which are raised by
    the HTTP call itself and propagate through this module unchanged. Subclasses
    `ValueError` for compatibility with callers (and tests) written against the pre-Phase-2
    `_perform_token_refresh`, which raised a bare `ValueError` for these same conditions.
    `refresh_reason` tags which, for the refresh log lines (`credential_refresh_log.ERROR_CLASS_BY_REASON`)."""

    refresh_reason: Optional[str] = None

    def __init__(self, message: str = "", *, refresh_reason: Optional[str] = None) -> None:
        super().__init__(message)
        if refresh_reason:  # keeps a subclass's class-level tag
            self.refresh_reason = refresh_reason


class MCPRefreshLockTimeoutError(MCPTokenRefreshError):
    """Another process held this credential's refresh lock for `CLUSTER_LOCK_WAIT_SECONDS`: the
    refresh is busy, the sign-in isn't known to be bad."""

    refresh_reason = "lock_contention"


def credential_scope(
    instance_id: str, owner_id: str, *, trigger: Optional[Trigger] = None, org_id: Optional[str] = None,
) -> AbstractContextManager[None]:
    """Which MCP sign-in a refresh line is about (`owner_id`: a user id or an agent key)."""
    return refresh_scope(Kind.MCP, trigger=trigger, org_id=org_id, mcp_server_id=instance_id, owner_id=owner_id)


async def resolve_client_credentials(
    instance_id: str,
    owner_id: str,
    config_service: ConfigurationService,
    *,
    issued_by: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve `(clientId, clientSecret)` for `instance_id`/`owner_id`.

    `issued_by` (the client the tokens record) is found wherever it is stored — legacy
    per-owner DCR, shared DCR (current or retired) or the admin's static app — or not at all,
    since refreshing with any other client fails. Tokens from before that was recorded use
    the order sign-in used then: legacy per-owner DCR, shared DCR, static app; a retired
    shared client is the one that issued them, so it comes before the current one.
    `owner_id` is a user id or, for a service-account agent, its agentKey.
    """
    legacy = await config_service.get_config(get_mcp_dcr_client_path(instance_id, owner_id), default=None)
    shared = await config_service.get_config(get_mcp_shared_dcr_client_path(instance_id), default=None)
    static = await static_oauth_client(config_service, instance_id)
    if issued_by:
        candidates = [
            client for client in (*registered_clients(legacy), *registered_clients(shared), static)
            if client and client["clientId"] == issued_by
        ]
    else:
        candidates = [
            client for client in (*registered_clients(legacy), *reversed(registered_clients(shared)), static)
            if client
        ]
    if candidates:
        return candidates[0]["clientId"], candidates[0].get("clientSecret")
    # A client metadata document is its own client: nothing stored, nothing secret.
    if cimd.is_client_metadata_url(issued_by):
        return issued_by, None
    return None, None


# A shared client replaced while its secret was still good is kept inside the new record, so
# the tokens it issued keep refreshing instead of signing everyone out.
PREVIOUS_CLIENT_FIELD = "previousClient"
# Set on a shared client the provider rejected: new sign-ins register another, while the
# tokens it issued keep trying it, so one spurious rejection doesn't sign everyone out.
REJECTED_AT_FIELD = "rejectedAt"


def registered_clients(record: object) -> list[dict]:
    """The dynamically registered client in `record`, then the one it replaced, if kept."""
    if not isinstance(record, dict) or not record.get("clientId"):
        return []
    previous = record.get(PREVIOUS_CLIENT_FIELD)
    return [record, previous] if isinstance(previous, dict) and previous.get("clientId") else [record]


async def static_oauth_client(config_service: ConfigurationService, instance_id: str) -> Optional[dict]:
    """The admin's static OAuth app for the instance, from its own org or the one it inherits from."""
    from app.edition_config import resolve_instance_owner_config_service

    config = await config_service.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    if not isinstance(config, dict) or not config.get("clientId"):
        owner_svc = await resolve_instance_owner_config_service(instance_id, config_service)
        if owner_svc is not None and owner_svc is not config_service:
            config = await owner_svc.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    return config if isinstance(config, dict) and config.get("clientId") else None


async def retire_rejected_dcr_client(
    config_service: ConfigurationService, instance_id: str, owner_id: str, client_id: Optional[str],
) -> None:
    """The provider answered `invalid_client` for `client_id`, a dynamically registered client:
    stop new sign-ins from using it, so the next one registers a new client. An owner's legacy
    client serves only that owner and is deleted; the shared one is marked (`REJECTED_AT_FIELD`),
    and a retired one, whose tokens are all that still use it, is dropped. An admin's static
    app is left alone; only an admin can fix that."""
    if not client_id:
        return
    legacy_path = get_mcp_dcr_client_path(instance_id, owner_id)
    legacy = registered_clients(await config_service.get_config(legacy_path, default=None, use_cache=False))
    if legacy and legacy[0]["clientId"] == client_id:
        _log_client_retired(instance_id, client_id, "legacy")
        await config_service.delete_config(legacy_path)

    shared_path = get_mcp_shared_dcr_client_path(instance_id)
    shared = registered_clients(await config_service.get_config(shared_path, default=None, use_cache=False))
    if shared and shared[0]["clientId"] == client_id and not shared[0].get(REJECTED_AT_FIELD):

        def mark_rejected(current: object) -> object:
            # From the stored record, re-read on a lost race: a client another process already retired or replaced stays.
            stored = registered_clients(current)
            if not stored or stored[0]["clientId"] != client_id or stored[0].get(REJECTED_AT_FIELD):
                return NO_CHANGE
            return {**stored[0], REJECTED_AT_FIELD: get_epoch_timestamp_in_ms()}

        if await update_config_changed(config_service, shared_path, mark_rejected):
            _log_client_retired(instance_id, client_id, "shared")
    elif len(shared) > 1 and shared[1]["clientId"] == client_id:

        def drop_previous(current: object) -> object:
            stored = registered_clients(current)
            if len(stored) < 2 or stored[1]["clientId"] != client_id:
                return NO_CHANGE
            return {key: value for key, value in stored[0].items() if key != PREVIOUS_CLIENT_FIELD}

        if await update_config_changed(config_service, shared_path, drop_previous):
            _log_client_retired(instance_id, client_id, "previous")


def _log_client_retired(instance_id: str, client_id: str, client_kind: str) -> None:
    # `shared` is only marked, so the next sign-in registers another; `legacy` and `previous` are removed.
    logger.warning("Removing the OAuth client the provider rejected", extra={
        "mcp_server_id": instance_id, "oauth_client": client_id, "client_kind": client_kind,
    })


async def refresh_credential_record(
    instance_id: str,
    owner_id: str,
    config_service: ConfigurationService,
    *,
    stale_access_token: Optional[str] = None,
    org_id: str | None = None,
) -> OAuthTokens:
    """Refresh the OAuth tokens stored at `/services/mcp/credentials/{instance_id}/{owner_id}`
    and persist the result back to the same record.

    `stale_access_token` is the token the caller found wanting. If the stored one differs by
    the time the lock is held, another process already refreshed, and its tokens are returned
    without calling the endpoint again (which would rotate the refresh token a second time).
    `None` always refreshes.

    Raises:
        MCPTokenRefreshError: no credential record, no refresh token, no persisted tokenUrl,
            or no resolvable OAuth client — none of these reach the token endpoint at all.
        oauth_client_module.MCPRefreshTokenInvalidError: the provider permanently rejected
            the refresh token (re-authentication required) — subclass of MCPOAuthError.
        oauth_client_module.MCPOAuthError: the token endpoint request failed otherwise.
    """
    if org_id is not None and credentials_switch_on():
        return await _refresh_binding(instance_id, owner_id, config_service, org_id)
    # A provider that rotates refresh tokens has spent the old one once it answers, so a caller
    # that gives up (Stop, a listing's deadline) must not abandon the save halfway.
    # The task copies the context here: its `end` line keeps the ids, trigger and org after a caller that left.
    with credential_scope(instance_id, owner_id):
        refresh = asyncio.ensure_future(
            _refresh_credential_record_under_locks(instance_id, owner_id, config_service, stale_access_token)
        )
    refresh.add_done_callback(_retrieve_exception)
    return await asyncio.shield(refresh)


async def _refresh_credential_record_under_locks(
    instance_id: str,
    owner_id: str,
    config_service: ConfigurationService,
    stale_access_token: Optional[str],
) -> OAuthTokens:
    # Around both locks: an attempt that never gets them still has its one `end` line.
    async with refresh_attempt(logger, once_key=f"mcp:{instance_id}/{owner_id}") as attempt:
        async with _refresh_locks[(instance_id, owner_id)], _cluster_refresh_lock(instance_id, owner_id, config_service):
            return await _refresh_credential_record_locked(
                instance_id, owner_id, config_service, stale_access_token, attempt,
            )


async def _refresh_binding(
    instance_id: str, owner_id: str, config_service: ConfigurationService, org_id: str
) -> OAuthTokens:
    """With CONTROL_PLANE_CREDENTIALS on (CPD-8) the record is the owner's binding, renewed by the one refresher;
    the old credential path is read-only."""
    from app.connectors.core.base.token_service.token_refresher import (
        binding_refresher_for,
    )

    refresher = await binding_refresher_for(config_service)
    for owner in (f"user:{owner_id}", f"agent:{owner_id}"):
        record = await refresher.refresh_owner(org_id, instance_id, owner)
        tokens = record.get("oauthTokens") if record is not None else None
        if isinstance(tokens, dict):
            return oauth_client_module.parse_tokens(tokens)
    raise MCPTokenRefreshError(
        f"The connection to MCP instance {instance_id} could not be renewed; re-authentication is required"
    )


def _retrieve_exception(task: "asyncio.Future[OAuthTokens]") -> None:
    # Retrieved so a refresh whose caller left doesn't end as "exception never retrieved"; its `end` line
    # already said how it failed, and a caller that stayed gets the same exception from the shield.
    if not task.cancelled():
        task.exception()


async def _refresh_credential_record_locked(
    instance_id: str,
    owner_id: str,
    config_service: ConfigurationService,
    stale_access_token: Optional[str],
    attempt: Attempt,
) -> OAuthTokens:
    cred_path = get_mcp_credentials_path(instance_id, owner_id)
    record = await config_service.get_config(cred_path, default=None, use_cache=False)
    if not isinstance(record, dict):
        raise MCPTokenRefreshError(f"No MCP credential record found at {cred_path}", refresh_reason="no_credential")

    await _refuse_other_target(instance_id, owner_id, record, cred_path, config_service)

    tokens_dict = record.get("oauthTokens")
    if tokens_dict is None:
        tokens_dict = {}
    elif not isinstance(tokens_dict, dict):
        raise MCPTokenRefreshError(
            f"Invalid OAuth token record at {cred_path}; re-authentication is required", refresh_reason="invalid_token_record",
        )

    stored_access_token = tokens_dict.get("accessToken") or tokens_dict.get("access_token")
    if stale_access_token and stored_access_token and stored_access_token != stale_access_token:
        attempt.reason = "adopted"
        return oauth_client_module.parse_tokens(tokens_dict)

    refresh_token = _stored_refresh_token(tokens_dict)
    if not refresh_token:
        raise MCPTokenRefreshError(
            f"No refresh token available at {cred_path}; re-authentication is required", refresh_reason="no_refresh_token",
        )

    token_url = tokens_dict.get("tokenUrl") or tokens_dict.get("token_url")
    if not token_url:
        raise MCPTokenRefreshError(
            f"No tokenUrl persisted for {cred_path}; cannot refresh without re-authenticating", refresh_reason="no_token_url",
        )

    client_id, client_secret = await resolve_client_credentials(
        instance_id, owner_id, config_service, issued_by=tokens_dict.get("clientId"),
    )
    if not client_id:
        raise MCPTokenRefreshError(f"No OAuth client configuration found for {cred_path}", refresh_reason="config_missing")

    # Only an org instance may reach the private network; a personal one, like a missing one,
    # refreshes public-only, so it needn't be looked up.
    instance = await config_service.get_config(get_mcp_instance_path(instance_id), default=None, use_cache=False)
    failure: Optional[oauth_client_module.MCPOAuthError] = None
    try:
        new_tokens = await oauth_client_module.refresh_access_token(
            token_url=token_url, client_id=client_id, client_secret=client_secret, refresh_token=refresh_token,
            # The token URL may have come from the server's metadata; a missing instance is public-only.
            allow_private=isinstance(instance, dict) and MCPUrlPolicy.for_instance(instance).private_ok(token_url),
            resource=tokens_dict.get("resource"),
            auth_method=tokens_dict.get("tokenEndpointAuthMethod") or tokens_dict.get("token_endpoint_auth_method"),
        )
    except oauth_client_module.MCPOAuthError as e:
        failure = e
    # After the except: an error the retire raises must not carry the provider's answer as its context.
    if failure is not None:
        if failure.rejected_client:
            await retire_rejected_dcr_client(config_service, instance_id, owner_id, client_id)
        if failure.deauth_reason:
            await _count_rejection(config_service, cred_path, refresh_token, failure)
        raise failure
    new_tokens = new_tokens.model_copy(update={"client_id": client_id})

    # The record may have changed during the request: Disconnect, Reconnect and a credentials
    # reset delete it without this lock, and a fresh sign-in replaces it. Writing our copy back
    # would restore credentials the user removed, or overwrite the newer grant.
    current = await config_service.get_config(cred_path, default=None, use_cache=False)
    if not isinstance(current, dict):
        raise MCPTokenRefreshError(
            f"The MCP credential at {cred_path} was removed while it was being refreshed", refresh_reason="credential_removed",
        )
    current_tokens = _tokens_of(current)
    if _stored_refresh_token(current_tokens) != refresh_token:
        attempt.reason = "superseded"
        return oauth_client_module.parse_tokens(current_tokens)

    saved = await _save_refreshed_record(
        config_service, cred_path, new_tokens.model_dump(by_alias=True, mode="json"), refresh_token,
    )
    if saved == "removed":
        raise MCPTokenRefreshError(
            f"The MCP credential at {cred_path} was removed while it was being refreshed", refresh_reason="credential_removed",
        )
    if saved == "superseded":
        # The record changed again between the check above and the write: the newer grant stays.
        attempt.reason = "superseded"
        latest = await config_service.get_config(cred_path, default=None, use_cache=False)
        return oauth_client_module.parse_tokens(_tokens_of(latest) if isinstance(latest, dict) else {})
    return new_tokens


async def _refuse_other_target(
    instance_id: str, owner_id: str, record: dict, cred_path: str, config_service: ConfigurationService,
) -> None:
    """A credential obtained for another target than the instance's current one is never refreshed: it can never be used,
    so refreshing it only keeps it alive. It is purged and the refresh ends as a sign-in needed. An instance that cannot
    be found is refused too, without a purge: it may only be unreadable."""
    from app.agents.credential_target import purge_if_refused
    from app.agents.mcp import service as mcp_service
    from app.core import org_context

    # Where the instance is read: the credential's own org, else the caller's. The instance id and the owner come from
    # the credential's storage key, so this is one read (or two for a personal instance), never a scan.
    ambient = org_context.peek()
    org_id = org_of(record) or (ambient.org_id if ambient and ambient.org_id != org_context.SYSTEM_ORG_ID else None)
    instance = await mcp_service.instance_record(instance_id, owner_id, org_id, config_service)
    if instance is mcp_service.UNKNOWN:
        logger.info("MCP instance %s: its org is not known here, so the credential's target is not checked before refreshing", instance_id)
        return
    if instance is None:
        # Fail closed: a credential whose instance does not exist is orphaned, so refusing it costs nothing.
        logger.info("MCP instance %s: not refreshing a credential whose instance cannot be found", instance_id)
        raise MCPTokenRefreshError(
            f"The instance of the credential at {cred_path} cannot be found; re-authentication is required",
            refresh_reason="target_changed",
        )
    verdict, current = await mcp_service.credential_verdict(instance, record, config_service)
    if verdict == "refuse":
        logger.info("MCP instance %s: not refreshing a credential obtained for another target", instance_id)
        await purge_if_refused(config_service, cred_path, current)
        raise MCPTokenRefreshError(
            f"The credential at {cred_path} was obtained for another target; re-authentication is required",
            refresh_reason="target_changed",
        )


def _tokens_of(record: dict) -> dict:
    tokens = record.get("oauthTokens")
    return tokens if isinstance(tokens, dict) else {}


def _stored_refresh_token(tokens: dict) -> Optional[str]:
    return tokens.get("refreshToken") or tokens.get("refresh_token")


def _non_negative_int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


async def _count_rejection(
    config_service: ConfigurationService, cred_path: str, refresh_token: str, failure: oauth_client_module.MCPOAuthError,
) -> None:
    """One strike for a sign-in its provider refused, under the refresh locks so every caller and process
    adds to one count; the third signs it out with `deauthReason`. Never raises: the caller re-raises `failure`.

    The strike is decided from the stored record ``update_config`` hands over, so a lost race re-decides: a credential
    removed or signed out meanwhile, or a new sign-in that replaced the refused token, ends it without a write."""
    strikes = 0
    verdict: dict[str, Any] = {}

    def strike(record: Any) -> Any:  # noqa: ANN401
        nonlocal strikes
        verdict.clear()
        if not isinstance(record, dict) or not record.get("isAuthenticated"):
            verdict["skip"] = "gone"  # removed, or already signed out
            return NO_CHANGE
        prior = _non_negative_int(record.get(REJECTIONS_FIELD)) or 0
        if _stored_refresh_token(_tokens_of(record)) != refresh_token:
            # A new sign-in replaced the token the provider refused.
            verdict.update(skip="rotated", prior=prior)
            return NO_CHANGE
        now = get_epoch_timestamp_in_ms()
        last = _non_negative_int(record.get(LAST_REJECTED_AT_FIELD))
        if last is not None and last > now + STRIKE_SPACING_MS:
            last = None  # written by a clock far ahead: stale, or it would hold every strike inside the window
        if last is not None and now - last < STRIKE_SPACING_MS:  # a clock behind `last` counts as inside, too
            verdict.update(skip="within_window", prior=prior)
            return NO_CHANGE
        strikes = (0 if last is None or now - last > STRIKE_MEMORY_MS else prior) + 1
        # A new dict: the config cache holds the one get_config returned, and a failed write must not change it.
        kept = {key: value for key, value in record.items() if key not in (REJECTIONS_FIELD, LAST_REJECTED_AT_FIELD)}
        if strikes < MAX_REFRESH_REJECTIONS:
            return {**kept, REJECTIONS_FIELD: strikes, LAST_REJECTED_AT_FIELD: now}
        return {**kept, "isAuthenticated": False, "deauthReason": failure.deauth_reason, "updatedAt": now}

    try:
        saved = await update_config_changed(config_service, cred_path, strike)
    except Exception as e:
        final = strikes >= MAX_REFRESH_REJECTIONS
        log_refresh_failure(
            logger, EVENT_DEAUTHENTICATE_FAILED if final else EVENT_STRIKE, e, level=logging.ERROR if final else None,
            strike=f"{strikes}/{MAX_REFRESH_REJECTIONS}", counted=False,
        )
        return
    skip = verdict.get("skip")
    if skip in ("rotated", "within_window"):
        log_strike(
            logger, strike=verdict["prior"], max_strikes=MAX_REFRESH_REJECTIONS, cause=failure, counted=False, reason=skip,
        )
        return
    if skip:
        return
    _log_counted(failure, strikes, saved=saved)


def _log_counted(failure: oauth_client_module.MCPOAuthError, strikes: int, *, saved: bool) -> None:
    """After the write, so no line claims a strike or a sign-out the store doesn't hold."""
    if not saved and strikes < MAX_REFRESH_REJECTIONS:
        # Falls short of the count, the safe direction.
        log_strike(logger, strike=strikes, max_strikes=MAX_REFRESH_REJECTIONS, cause=failure, counted=False, reason="not_saved")
    elif not saved:
        log_event(logger, EVENT_DEAUTHENTICATE_FAILED, level=logging.ERROR, outcome="failure", reason="not_updated",
                  strike=f"{strikes}/{MAX_REFRESH_REJECTIONS}")
    else:
        log_strike(logger, strike=strikes, max_strikes=MAX_REFRESH_REJECTIONS, cause=failure)
        if strikes >= MAX_REFRESH_REJECTIONS:
            log_deauthenticated(logger, reason=failure.deauth_reason, strikes=strikes)


async def _save_refreshed_record(
    config_service: ConfigurationService, cred_path: str, new_tokens: dict, refresh_token: str,
) -> str:
    """A provider that rotates refresh tokens has already invalidated the old one, so a lost write
    would sign the user out at the next refresh. One retry; then say so loudly. The new tokens
    are still returned, since they work for this request.

    The record is built from the stored one ``update_config`` hands over, so a lost race re-decides: a credential
    removed meanwhile (Disconnect, Reconnect, a credentials reset) is not restored, and a sign-in that replaced the
    refresh token this refresh started from is not overwritten. Answers ``"saved"``, ``"removed"``, ``"superseded"``
    or ``"failed"``."""
    outcome = {"state": "saved"}

    def refreshed(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict):
            outcome["state"] = "removed"
            return NO_CHANGE
        if _stored_refresh_token(_tokens_of(current)) != refresh_token:
            outcome["state"] = "superseded"
            return NO_CHANGE
        outcome["state"] = "saved"
        # A success ends the run of strikes. A new dict: the config cache holds the one get_config returned.
        updated = {key: value for key, value in current.items() if key not in (REJECTIONS_FIELD, LAST_REJECTED_AT_FIELD)}
        updated["oauthTokens"] = new_tokens
        updated["updatedAt"] = get_epoch_timestamp_in_ms()
        return updated

    for n in (1, 2):
        extra: dict[str, object] = {"attempt": f"{n}/2"}
        try:
            changed = await update_config_changed(config_service, cred_path, refreshed)
            if changed or outcome["state"] != "saved":  # a change, or a decline because the record is gone or newer
                return outcome["state"]
        except Exception as e:
            extra["error_type"] = type(e).__name__
        logger.warning("Saving the refreshed credentials failed", extra=extra)
    logger.error("Refreshed MCP tokens could not be saved; the user may have to sign in again")
    return "failed"
