"""Ambient org identity for the work in flight (ContextVar).

Set only at trusted entry points: verified JWT / service token (auth), the
consumer envelope wrapper, and jobs (``for_org`` / ``system``). Never from a
request body, query string or header other than ``Authorization``.

Missing context fails closed: :func:`current` raises. Long-lived work (loops,
consumers, lazily created clients) must be started with :func:`spawn_detached`,
because ``asyncio.create_task`` copies the creating request's context and the
task would otherwise serve every later event as that request's org.
"""

import asyncio
import contextvars
import functools
import inspect
import logging
import os
import sys
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from app import platform_events
from app.utils.logging_fields import log_once
from app.utils.request_context import (
    RequestContext,
    bind_context,
    get_context,
    new_system_root,
    reset_context,
    sanitize_root_id,
    set_context,
)
from app.utils.wrap_coroutines import wrap_coroutines


class MissingOrgContext(RuntimeError):
    """No org context is bound; this is a bug in the caller, not a user error."""


class SystemContextNotAllowed(RuntimeError):
    """A system (cross-org) context reached code that needs a single org."""


class OrgMismatch(RuntimeError):
    """A nested bind or explicit org id names a different org than the ambient one."""


@dataclass(frozen=True, slots=True)
class OrgContext:
    org_id: str | None  # None only for kind == "system"
    user_id: str | None
    kind: Literal["user", "service", "job", "system"]
    source: str  # "jwt" | "scoped_jwt" | "envelope" | "legacy-payload" | "job:<name>" | "system:<reason>"
    request_id: str
    # The producer's event id of the envelope this context came from (None for any other source). Never
    # serialised and never an authority: the consumer copies it into the payload as ``_event_id`` so the
    # handler can tell a redelivery of an event from a new one.
    event_id: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if (self.kind == "system") != (self.org_id is None):
            raise ValueError("org_id is required unless kind == 'system'")


_ctx: contextvars.ContextVar[OrgContext | None] = contextvars.ContextVar("org_ctx", default=None)


def _request_id() -> str:
    rc = get_context()
    return rc.root_id if rc else "-"


def peek() -> OrgContext | None:
    """The bound context or None, without failing closed (the logger reads it)."""
    return _ctx.get()


def current_or_system() -> OrgContext:
    """The ambient context, including a system one. Jobs only."""
    ctx = _ctx.get()
    if ctx is None:
        raise MissingOrgContext("no org context is bound")
    return ctx


def require_system(site: str) -> None:
    """Refuse unless the ambient context is an explicit cross-org (system) scope: for a method that acts on every org's data."""
    ctx = _ctx.get()
    if ctx is None or ctx.kind != "system":
        raise SystemContextNotAllowed(f"{site} acts on every org and needs a system context")


def current() -> OrgContext:
    ctx = current_or_system()
    if ctx.kind == "system":
        raise SystemContextNotAllowed(f"system context ({ctx.source}) cannot act for one org")
    return ctx


def current_org_id() -> str:
    org_id = current().org_id
    assert org_id is not None
    return org_id


def bound_org_id() -> str | None:
    """The bound org, or None where none is bound or the scope is cross-org: for a route whose own refusal answers
    an unbound request (a token with no org), as its read of the claims did."""
    ctx = _ctx.get()
    return ctx.org_id if ctx is not None and ctx.kind != "system" else None


def org_of(row: Mapping[str, Any] | None) -> str | None:
    """The org a stored row, document or wire record names (``orgId``, else ``org_id``); None when it names none.

    For a tenancy check of the row against the bound org, never a value to bind from: only an entry point binds."""
    if not row:
        return None
    value = row.get("orgId")
    if value is None:
        value = row.get("org_id")
    return None if value is None else str(value)


def set_request_context(ctx: OrgContext) -> None:
    """Bind for the rest of the current request (auth entry points).

    :func:`fresh_request` starts each request unbound and undoes this bind when it
    ends; a second bind for the same request (global middleware, then a router
    dependency) must name the same org.
    """
    _check_nested(ctx)
    _ctx.set(ctx)


_cleared_per_request: list[contextvars.ContextVar[Any]] = [_ctx]


def clear_per_request(var: contextvars.ContextVar[Any]) -> None:
    """Have :func:`fresh_request` clear ``var`` too: a variable, None when unset, that also holds the request's org."""
    if var not in _cleared_per_request:
        _cleared_per_request.append(var)


@contextmanager
def fresh_request() -> Iterator[None]:
    """One request, starting with no org bound. A server may start a request's task from the context of an earlier
    request on the same connection, so an org found bound here is never this request's."""
    tokens = [(var, var.set(None)) for var in _cleared_per_request]
    try:
        yield
    finally:
        for var, token in tokens:
            try:
                var.reset(token)
            except ValueError:  # ended in another context than it began in
                var.set(None)


def _check_nested(ctx: OrgContext) -> None:
    outer = _ctx.get()
    if outer and outer.org_id == SYSTEM_ORG_ID and outer.kind == "service" and ctx.kind == "system":
        return  # the org-less bootstrap service token (Node's schedule sweep) may widen into an explicit cross-org scope; no user token, no real org may
    if outer and outer.org_id and ctx.org_id != outer.org_id:
        raise OrgMismatch(f"cannot bind {ctx.org_id!r} inside {outer.org_id!r}")


@contextmanager
def bind(ctx: OrgContext) -> Iterator[OrgContext]:
    """Bind ``ctx`` for the block. The request context gets the same org for the block too
    (same root, or a new ``sys-`` root when there is none), so log lines and the envelopes
    published inside carry it."""
    _check_nested(ctx)
    token = _ctx.set(ctx)
    try:
        with _request_org(ctx.org_id):
            yield ctx
    finally:
        _ctx.reset(token)


@contextmanager
def _request_org(org_id: str | None) -> Iterator[None]:
    org = sanitize_root_id(org_id)
    rc = get_context()
    if rc is not None and rc.org_id == org:
        yield
        return
    # A new RequestContext, never a mutation: the outer one keeps its org when the block ends.
    token = bind_context(RequestContext(
        root_id=rc.root_id if rc else new_system_root(), org_id=org, detached=rc.detached if rc else False,
        channel=rc.channel if rc else None,
    ))
    try:
        yield
    finally:
        reset_context(token)


@contextmanager
def _ensure_root() -> Iterator[None]:
    """A ``sys-`` root for job work that starts with none, so OrgContext.request_id is the logged root."""
    if get_context() is not None:
        yield
        return
    token = set_context(new_system_root())
    try:
        yield
    finally:
        reset_context(token)


def push(ctx: OrgContext | None) -> contextvars.Token:
    """Token-style bind for code that cannot use ``with`` (paired with :func:`pop`). None clears."""
    if ctx is not None:
        _check_nested(ctx)
    return _ctx.set(ctx)


def pop(token: contextvars.Token) -> None:
    _ctx.reset(token)


@contextmanager
def bind_optional(ctx: OrgContext | None) -> Iterator[OrgContext | None]:
    """Consumer wrapper: an unsigned message with no org stays unbound and fails closed."""
    if ctx is None:
        yield None
    else:
        with bind(ctx):
            yield ctx


@contextmanager
def for_org(org_id: str | None, *, job: str) -> Iterator[OrgContext]:
    """Per-org iteration inside a job. Binds from the job's own enumeration, never from input.

    Raises :class:`MissingOrgContext` for an empty org id: callers decide whether to skip the item.
    """
    if not org_id:
        raise MissingOrgContext(f"job {job!r} has no org id")
    with _ensure_root(), bind(OrgContext(org_id, None, "job", f"job:{job}", _request_id())) as ctx:
        yield ctx


@contextmanager
def system(reason: str) -> Iterator[OrgContext]:
    """Explicit cross-org scope (enumeration, boot). A read of one org's data must still be inside ``for_org``."""
    with _ensure_root(), bind(OrgContext(None, None, "system", f"system:{reason}", _request_id())) as ctx:
        yield ctx


def spawn_detached(
    coro: Coroutine[Any, Any, Any], *, name: str | None = None, root_id: str | None = None,
) -> asyncio.Task:
    """Start long-lived work with an empty context (loops, consumers, lazily created clients),
    except for a fresh ``sys-[<name>-]`` root, so its lines are not anonymous. ``root_id``: the root of
    the request that caused this work, kept instead (work it started, detached only from its lifetime)."""
    context = contextvars.Context()
    context.run(bind_context, RequestContext(root_id=root_id or new_system_root(name), detached=True))
    return asyncio.get_running_loop().create_task(coro, name=name, context=context)


def spawn_in_request(
    coro: Coroutine[Any, Any, Any], *, name: str | None = None, context: contextvars.Context | None = None,
) -> asyncio.Task:
    """Start request-scoped child work, explicitly keeping the caller's context.

    ``context`` is the request's own context captured earlier (an object that works for one request but is driven from other
    tasks, such as a per-record buffer flushed when another record needs its memory): the task runs in a copy of it instead of
    the caller's. The default is a copy of the caller's.
    """
    run_in = context.copy() if context is not None else contextvars.copy_context()
    return asyncio.get_running_loop().create_task(coro, name=name, context=run_in)


# --- shadow / enforce -------------------------------------------------------
# `enforce` (default) fails closed on an access with no context, or with one for a
# different org. `shadow` is the escape hatch: it logs and counts such an access
# and lets it through, with a warning that the mode is on.

_logger = logging.getLogger(__name__)
SYSTEM_ORG_ID = "system"


class _Violations:
    """``VIOLATIONS.inc(kind, site)`` for a caller outside this module: announces the violation, which a metrics
    plug-in counts. Nothing here imports a metrics client."""

    @staticmethod
    def inc(kind: str, site: str) -> None:
        platform_events.emit("org_context.violated", kind=kind, site=site)


VIOLATIONS = _Violations()


def validate_mode() -> bool:
    """True in enforce mode (the default). An unknown ``ORG_CONTEXT_MODE`` raises ValueError (never silently shadow)."""
    mode = os.getenv("ORG_CONTEXT_MODE", "").strip().lower() or "enforce"
    if mode not in ("shadow", "enforce"):
        raise ValueError(f"ORG_CONTEXT_MODE must be 'shadow' or 'enforce', got {mode!r}")
    if mode == "shadow" and log_once("org_context:shadow_mode"):
        _logger.warning("ORG_CONTEXT_MODE=shadow: an org-scoped access with no org or another org's is logged and allowed, not refused")
    return mode == "enforce"


enforcing = validate_mode


# Frames that wrap every store call; naming one as the caller would hide which code made the call.
_WRAPPER_FILES = ("/app/utils/store_timing.py",)


def _caller(depth: int) -> str:
    try:
        f = sys._getframe(depth)
        while f.f_back is not None and f.f_code.co_filename.endswith(_WRAPPER_FILES):
            f = f.f_back
        return f"{f.f_code.co_filename.rsplit('/app/', 1)[-1]}:{f.f_lineno}"
    except ValueError:
        return "?"


def ambient_org(explicit_org_id: str | None, *, site: str, caller: Callable[[], str] | str | None = None) -> str | None:
    """Check an explicit org argument against the ambient context at an org-scoped choke point.

    Returns the explicit org (or the ambient one when none was given). Enforce mode raises;
    shadow mode never does; the first violation per (kind, site) is logged with the call site,
    every one is counted.
    """
    ctx = _ctx.get()
    kind = None
    if ctx is None or ctx.org_id is None:
        kind = "missing"
    elif explicit_org_id is not None and explicit_org_id != ctx.org_id:
        # The org-less bootstrap token names the literal org "system": counted apart from real mismatches,
        # still refused in enforce mode, so such a call must bind the org it acts for.
        kind = "system_token" if ctx.org_id == SYSTEM_ORG_ID else "mismatch"
    if kind is None:
        return explicit_org_id or (ctx.org_id if ctx else None)
    platform_events.emit("org_context.violated", kind=kind, site=site)
    if enforcing():
        raise MissingOrgContext(f"{site}: no org context") if kind == "missing" else OrgMismatch(
            f"{site}: explicit org differs from the ambient org"
        )
    if log_once(f"org_context:{kind}:{site}"):
        _logger.warning("org_context_%s site=%s caller=%s", kind, site, caller() if callable(caller) else caller or _caller(2))
    return explicit_org_id


def org_optional[F: Callable[..., object]](fn: F) -> F:
    """Mark a method whose ``org_id`` only narrows what it reads: called without one it needs no ambient org, as before
    it took one, and an empty one matches nothing; given one, :func:`instrument_org_methods` checks it like any other."""
    fn._org_optional = True  # type: ignore[attr-defined]
    return fn


def system_unscoped[F: Callable[..., object]](fn: F) -> F:
    """Mark a method whose ``org_id`` may be None to ask for every org's rows (and of none), from inside :func:`system` only: the store
    decides what an unscoped read means (a store that keeps every row under an org refuses it). An explicit org is checked as for any
    method, and a call outside a system scope with no org is refused as before."""
    fn._system_unscoped = True  # type: ignore[attr-defined]
    return fn


def instrument_org_methods(cls: type, names: Iterable[str] | None = None) -> None:
    """Wrap the coroutine methods `cls` defines (or the ones in `names`) that take an `org_id` argument with :func:`ambient_org`."""

    def make(fn: Callable, name: str) -> Callable:
        idx = list(inspect.signature(fn).parameters).index("org_id")
        site = f"{cls.__name__}.{name}"
        optional = getattr(fn, "_org_optional", False)
        unscoped = getattr(fn, "_system_unscoped", False)

        @functools.wraps(fn)
        async def wrapper(*args: object, **kwargs: object) -> object:
            explicit = kwargs["org_id"] if "org_id" in kwargs else (args[idx] if len(args) > idx else None)
            if unscoped and not explicit:
                # An unscoped read is the system scope's alone: from a scope bound to an org (whose None would read the ambient org on
                # most methods, and every org's rows on this one) or from none, it is refused.
                ctx = _ctx.get()
                if explicit is None and ctx is not None and ctx.kind == "system":
                    return await fn(*args, **kwargs)
                platform_events.emit("org_context.violated", kind="unscoped", site=site)
                if enforcing():
                    raise MissingOrgContext(f"{site}: an unscoped read is allowed inside system(...) only")
                if log_once(f"org_context:unscoped:{site}"):
                    _logger.warning("org_context_unscoped site=%s caller=%s", site, _caller(2))
                return await fn(*args, **kwargs)
            if explicit or not optional:  # an optional filter of None or "" reads nothing of another org
                ambient_org(explicit, site=site, caller=functools.partial(_caller, 3))
            return await fn(*args, **kwargs)

        return wrapper

    wrap_coroutines(cls, make, mark="_org_checked", names=names, select=lambda _name, fn: "org_id" in inspect.signature(fn).parameters)
