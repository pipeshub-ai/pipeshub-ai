"""Process-wide request id context for distributed tracing.

A ``ContextVar`` holds the root request id for the work in flight; the logging
layer reads it at emit time so call sites never pass the id. Every service logs
the same id: the service is the line's ``service_name``, not part of the id.
"""

import contextvars
import re
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, Optional, TypeVar

from app.utils import outbound_carriers

if TYPE_CHECKING:
    import httpx

HEADER_REQUEST_ID = "x-request-id"
# Which kind of client started the work, for logs only: web, mcp, sdk, api, slack or cli. Not
# ``x-pipeshub-channel``, which Node's usage classification reads.
HEADER_CHANNEL = "x-pipeshub-origin-channel"
ENVELOPE_CHANNEL = "channel"
CHANNELS = frozenset({"web", "mcp", "sdk", "api", "slack", "cli"})
ENVELOPE_REQUEST_ID = "requestId"
ENVELOPE_ORG_ID = "orgId"
HEADER_ADMITTED_IN = "x-pipeshub-admitted-in"
NO_CONTEXT = "-"

T = TypeVar("T")

# `<objectId:24>-<nanoid:21>`
_MAX_ROOT_ID_LEN = 64
_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9._:-]")


def sanitize_root_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = _UNSAFE_ID_CHARS.sub("", raw)[:_MAX_ROOT_ID_LEN]
    return cleaned or None


@dataclass
class RequestContext:
    root_id: str
    # Set by the auth layer once the JWT is decoded (context middleware runs
    # before auth, so org is unknown at store-creation time). Never written to a
    # log record raw: the logging provider decides how, or whether, to show it.
    org_id: str | None = None
    # The root of a long-lived detached task (spawn_detached), shared by everything it does:
    # a unit of work started under it (a sync) mints its own root instead of inheriting it.
    detached: bool = False
    # The kind of client that started this chain (``CHANNELS``), as the gateway classified it.
    channel: str | None = None


_ctx: contextvars.ContextVar[Optional[RequestContext]] = contextvars.ContextVar(
    "request_ctx", default=None
)

# The memory domain whose governor admitted the parse this request carries
# (resource_governor.memory_domain), so a service sharing that memory does not brake it again.
_admitted_in: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "admitted_in", default=None
)

CtxToken = contextvars.Token["Optional[RequestContext]"]


def set_context(root_id: str, channel: str | None = None) -> CtxToken:
    return _ctx.set(RequestContext(root_id=root_id, channel=known_channel(channel)))


def known_channel(value: object) -> str | None:
    """``value`` when it is one of ``CHANNELS``; anything else is dropped, never kept as sent."""
    return value if isinstance(value, str) and value in CHANNELS else None


def current_channel() -> str | None:
    """The client channel that started the work in flight. Machine work has none: its ``sys-`` id says so."""
    ctx = _ctx.get()
    if ctx is None:
        return None
    return ctx.channel


def bind_context(ctx: RequestContext) -> CtxToken:
    """Install a full context (root + org), e.g. one built by
    :func:`context_from_envelope`. ``set_context(ctx.root_id)`` would silently
    drop the org — consumer paths must use this instead."""
    return _ctx.set(ctx)


def get_context() -> Optional[RequestContext]:
    return _ctx.get()


def set_context_org(org_id: str | None) -> None:
    """Attach the org to the in-flight context (no-op without a context).

    Called by the auth layer after JWT decode; mutates the current
    ``RequestContext`` in place so the ambient store the logging layer reads
    picks it up without re-binding the contextvar.
    """
    ctx = _ctx.get()
    if ctx is not None and org_id:
        ctx.org_id = sanitize_root_id(org_id)


def current_request_id() -> str | None:
    """The root request id of the work in flight, or None outside any."""
    ctx = _ctx.get()
    return ctx.root_id if ctx is not None else None


def get_org_id() -> str | None:
    ctx = _ctx.get()
    return ctx.org_id if ctx is not None else None


def reset_context(token: Optional[CtxToken]) -> None:
    if token is None:
        return
    try:
        _ctx.reset(token)
    except (ValueError, LookupError):
        # Token created in a different context (e.g. across a thread boundary).
        _ctx.set(None)


AdmittedToken = contextvars.Token["str | None"]


def set_admitted_in(domain: str | None) -> AdmittedToken:
    return _admitted_in.set(domain)


def get_admitted_in() -> str | None:
    return _admitted_in.get()


def reset_admitted_in(token: AdmittedToken | None) -> None:
    if token is None:
        return
    try:
        _admitted_in.reset(token)
    except (ValueError, LookupError):
        _admitted_in.set(None)


_MAX_ROOT_NAME_LEN = 24


def new_system_root(name: str | None = None) -> str:
    """Root id for a system/automation-initiated unit of work.

    The ``sys-`` prefix marks the work as machine-originated (scheduled sync,
    token refresh, migration, broker message with no inbound id), the way a
    user request carries its ``<userId>-`` prefix. ``name`` (a loop or job
    name) makes it ``sys-<name>-<hex>``, cut so the root stays within 64 chars.
    """
    label = _UNSAFE_ID_CHARS.sub("", name or "")[:_MAX_ROOT_NAME_LEN]
    return f"sys-{label}-{uuid.uuid4().hex}" if label else f"sys-{uuid.uuid4().hex}"


def new_anon_root() -> str:
    """Fallback root id when an inbound request carries none."""
    return f"anon-{uuid.uuid4().hex}"


def current_display_id() -> str:
    """The id stamped into log lines: the root id, or ``-`` if none."""
    ctx = _ctx.get()
    if ctx is None:
        return NO_CONTEXT
    return ctx.root_id


def inject_request_headers(
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    out: Dict[str, str] = dict(headers or {})
    ctx = _ctx.get()
    if ctx is not None:
        out.setdefault(HEADER_REQUEST_ID, ctx.root_id)
    channel = current_channel()
    if channel is not None:
        out.setdefault(HEADER_CHANNEL, channel)
    admitted_in = _admitted_in.get()
    if admitted_in is not None:
        out.setdefault(HEADER_ADMITTED_IN, admitted_in)
    if outbound_carriers.registered():
        outbound_carriers.inject(out, outbound_carriers.HTTP)
    return out


def stamp_request(request: "httpx.Request") -> None:
    """httpx ``request`` event hook: a client made once (no call site to pass headers) still sends the id."""
    for key, value in inject_request_headers().items():
        request.headers.setdefault(key, value)


async def stamp_request_async(request: "httpx.Request") -> None:
    """:func:`stamp_request` for an ``httpx.AsyncClient``."""
    stamp_request(request)


def inject_envelope(message: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``message`` with root id and org stamped in (no mutation)."""
    ctx = _ctx.get()
    carried = outbound_carriers.registered()
    if ctx is None and not carried:
        return message
    out = dict(message)
    if ctx is not None:
        out.setdefault(ENVELOPE_REQUEST_ID, ctx.root_id)
        if ctx.org_id:
            out.setdefault(ENVELOPE_ORG_ID, ctx.org_id)
        if ctx.channel is not None:
            out.setdefault(ENVELOPE_CHANNEL, ctx.channel)
    if carried:
        outbound_carriers.inject(out, outbound_carriers.MESSAGE)
    return out


def context_from_envelope(message: Dict[str, Any]) -> RequestContext:
    # A message with no id is a propagation gap across the broker boundary
    # (the broker analogue of an inbound HTTP request with no header), not
    # self-initiated machine work — so it gets an `anon-` root, not `sys-`.
    if outbound_carriers.registered():
        outbound_carriers.accept_message(message)
    root_id = sanitize_root_id(_envelope_str(message, ENVELOPE_REQUEST_ID))
    org_id = sanitize_root_id(_envelope_str(message, ENVELOPE_ORG_ID))
    return RequestContext(
        root_id=root_id or new_anon_root(), org_id=org_id, channel=known_channel(message.get(ENVELOPE_CHANNEL))
    )


def _envelope_str(message: dict[str, Any], key: str) -> str | None:
    # Producer-supplied: anything but a string is ignored rather than raising.
    value = message.get(key)
    return value if isinstance(value, str) else None


async def run_in_context(ctx: RequestContext, awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` with ``ctx`` bound. Use it to hand a coroutine to
    another loop or task, which would otherwise run it under its own context
    and stamp that context onto anything it publishes."""
    token = bind_context(ctx)
    try:
        return await awaitable
    finally:
        reset_context(token)
