"""Explicit recovery from a stored secret that cannot be read (lost or changed SECRET_KEY).

A write that would replace an unreadable value is refused (503 ``CONFIG_UNREADABLE``) unless ``update_config`` finds a
``ReplaceUnreadableGrant`` for the request. The grant exists only when ALL of these hold, decided here and nowhere else:

1. the JSON body carries ``replaceUnreadable: true``;
2. the caller is an interactive admin session: a regular token (not a service token), not an OAuth/PAT token
   (``isOAuth``), with a user id, an org id, and the role Node confirmed as admin (``resolve_request_role``);
3. (in ``update_config``) the key is one ``RECOVERY_SECRET_FIELDS`` lists and the new value supplies every secret field
   fresh, with no masked placeholder;
4. (in ``update_config``) the write is a compare-and-set against the unreadable bytes read, once: a concurrent change
   is a 409 ``CONFIG_CONFLICT``, never retried into a silent overwrite.

Anything unknown fails closed: no grant.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.api.middlewares.token_policy import AuthTokenType
from app.config.secret_keys import org_matches, recovery_fields_for
from app.core.org_context import MissingOrgContext, SystemContextNotAllowed, current
from app.utils.encryption.encryption_service import SecretUnavailable

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from starlette.requests import Request

REPLACE_UNREADABLE_FIELD = "replaceUnreadable"
_MAX_BODY_BYTES = 1_000_000


@dataclass(frozen=True)
class ReplaceUnreadableGrant:
    org_id: str
    user_id: str
    reason: str = "explicit replace of an unreadable stored value"


_grant: ContextVar[ReplaceUnreadableGrant | None] = ContextVar("replace_unreadable_grant", default=None)


def current_grant() -> ReplaceUnreadableGrant | None:
    return _grant.get()


def grant_for(user: Mapping[str, Any] | None) -> ReplaceUnreadableGrant | None:
    """The grant an authenticated token payload is entitled to (condition 2), or ``None``. Fails closed.

    The org and user are the request's bound org context (the auth middleware binds it from the verified token just
    before this runs); the payload only says what kind of token it is and the role Node confirmed."""
    if not isinstance(user, dict):
        return None
    if user.get("token_type") == AuthTokenType.SCOPED.value or user.get("isOAuth"):
        return None
    if user.get("role") != "admin":
        return None
    try:
        ctx = current()
    except (MissingOrgContext, SystemContextNotAllowed):
        return None
    org_id, user_id = ctx.org_id, ctx.user_id
    if ctx.kind != "user" or not isinstance(org_id, str) or not org_id or not isinstance(user_id, str) or not user_id:
        return None
    return ReplaceUnreadableGrant(org_id=org_id, user_id=user_id)


async def _flag_requested(request: Request) -> bool:
    """Condition 1: a small JSON body with ``replaceUnreadable`` set to the boolean true (no other value counts).

    A DELETE may carry it too: deleting an unreadable per-instance record (``delete_unreadable_config``) is the same
    explicit action as replacing one."""
    # Anything that is not a plain HTTP request with a JSON body is no request for the flag (fails closed).
    if getattr(request, "method", None) not in ("POST", "PUT", "PATCH", "DELETE"):
        return False
    headers = getattr(request, "headers", None)
    if headers is None or "json" not in headers.get("content-type", ""):
        return False
    try:
        if int(headers.get("content-length", "0")) > _MAX_BODY_BYTES:
            return False
        body = await _body_if_small(request)
    except (ValueError, RuntimeError):
        return False
    if body is None or len(body) > _MAX_BODY_BYTES or REPLACE_UNREADABLE_FIELD.encode() not in body:
        return False
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get(REPLACE_UNREADABLE_FIELD) is True


async def _body_if_small(request: Request) -> bytes | None:
    """The body, or None where it is longer than the limit: a body with no declared length is read no further than
    that. What was read is handed out again to whoever reads the request next."""
    receive = getattr(request, "receive", None)
    if receive is None or hasattr(request, "_body") or getattr(request, "_stream_consumed", False) is True:
        return await request.body()  # read already, so nothing more comes off the wire
    read: list = []
    body = bytearray()
    while True:
        message = await receive()
        read.append(message)
        body += message.get("body", b"")
        if message["type"] != "http.request" or not message.get("more_body", False) or len(body) > _MAX_BODY_BYTES:
            break
    request._receive = _again(read, receive)
    if message["type"] != "http.request" or len(body) > _MAX_BODY_BYTES:
        return None
    return bytes(body)


def _again(read: list, receive: Callable) -> Callable:
    """``receive`` that hands out the messages already read, then the live ones."""
    pending = list(read)

    async def replay() -> Any:  # noqa: ANN401
        return pending.pop(0) if pending else await receive()

    return replay


async def bind_grant(request: Request, user: Mapping[str, Any]) -> None:
    """Called once per authenticated request: binds the grant for this request's task, or leaves it unset. The body
    is looked at only for a caller who could be granted, so nobody else's is read before the route asks for it."""
    grant = grant_for(user)
    if grant is not None and not await _flag_requested(request):
        grant = None
    _grant.set(grant)


def without_flag(body: Mapping[str, Any]) -> dict[str, Any]:
    """The request body minus ``replaceUnreadable``: the flag steers the save and is never stored (Node's middleware
    removes it the same way). A route that keeps the whole body, or copies it into a stored record, calls this first."""
    return {k: v for k, v in body.items() if k != REPLACE_UNREADABLE_FIELD}


def replacement_allowed(key: str) -> bool:
    """True when this request carries a grant and ``key`` lists its secret fields: an unreadable stored value of ``key`` may
    then be replaced by this request's (fully fresh) value. The write itself still goes through ``update_config``."""
    grant = _grant.get()
    return grant is not None and recovery_fields_for(key) is not None and org_matches(key, grant.org_id)


async def read_for_save(config_service: Any, key: str, default: Any = None, **get_kwargs: Any) -> Any:  # noqa: ANN401
    """``config_service.get_config(key, default=default, **get_kwargs)`` for a save route that merges the stored value
    into a new one (the same call, so a route keeps its read as it was).

    An unreadable value raises ``SecretUnavailable`` (503) as ``get_config`` does, except under an explicit replacement
    (this request's grant) of a key whose secret fields ``RECOVERY_SECRET_FIELDS`` lists: the stored value is then taken
    as absent, so the route builds the whole new value from the request alone. The write itself must go through
    ``update_config``, which checks that every secret field is fresh and writes once against the unreadable bytes.
    """
    try:
        return await config_service.get_config(key, default=default, **get_kwargs)
    except SecretUnavailable:
        if not replacement_allowed(key):
            raise
        return default
