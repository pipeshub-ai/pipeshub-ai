"""The AI mode as a model call sees it: one resolver per configuration service, and the org a call is made for.

A model call learns its org from the bound org context, else from the model call context
(``app/services/model_identity``). A call with neither reads the deployment's document: in this build it is the
only one, and an edition that keeps one per org answers its own default for an empty org.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
import weakref
from typing import TYPE_CHECKING, Any, Final, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.ai_mode.resolver import AiModeResolver, ResolvedMode

_lock = threading.Lock()
# Keyed by identity: a configuration service need not be hashable. The resolver holds its service, so the entry
# lives as long as the process keeps the resolver; one per service, a handful per process.
_resolvers: dict[int, tuple[Any, AiModeResolver]] = {}
# The configuration service the model funnel last checked a model with: what a model's wire reads the mode through.
_process_config: weakref.ref[Any] | None = None
# The event loop model calls last resolved the mode on: where a blocking client in a worker thread has it read.
_process_loop: weakref.ref[asyncio.AbstractEventLoop] | None = None
BLOCKING_RESOLVE_TIMEOUT_S: Final = 10.0


class _ChangeFeedView:
    """A configuration service as the resolver reads it. One without a change feed (a stand-in some processes and
    tools build) reads as a feed not known to deliver: the resolver then keeps its cache short and never falls back
    to cloud on a failed read, the conservative path."""

    def __init__(self, config_service: Any) -> None:  # noqa: ANN401
        self._config = config_service

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._config, name)

    def add_change_listener(self, listener: Any) -> None:  # noqa: ANN401
        add = getattr(self._config, "add_change_listener", None)
        if callable(add):
            add(listener)

    def change_feed_seen_at(self) -> float | None:
        seen = getattr(self._config, "change_feed_seen_at", None)
        return seen() if callable(seen) else None

    async def publish_change_heartbeat(self) -> None:
        publish = getattr(self._config, "publish_change_heartbeat", None)
        if callable(publish):
            await publish()


def shared_resolver(config_service: Any) -> AiModeResolver:  # noqa: ANN401 - the process's ConfigurationService
    """The resolver for ``config_service``; one per service, so its cache and last-known modes are shared."""
    from app.ai_mode.caps import StoredCapsReader
    from app.ai_mode.resolver import AiModeResolver

    with _lock:
        held = _resolvers.get(id(config_service))
        if held is not None and held[0] is config_service:
            return held[1]
        resolver = AiModeResolver(_ChangeFeedView(config_service), caps=StoredCapsReader(config_service))
        _resolvers[id(config_service)] = (config_service, resolver)
        return resolver


def remember_config_service(config_service: Any) -> None:  # noqa: ANN401
    global _process_config  # noqa: PLW0603 - one configuration service per process
    try:
        _process_config = weakref.ref(config_service)
    except TypeError:
        _process_config = None


def process_config_service() -> Any | None:  # noqa: ANN401
    ref = _process_config
    return ref() if ref is not None else None


def last_known_private(org_id: str) -> bool | None:
    """Whether the org's mode was Private when last read, while no change was announced since; None otherwise."""
    config_service = process_config_service()
    return shared_resolver(config_service).last_private(org_id) if config_service is not None else None


_T = TypeVar("_T")


def blocking_loop() -> asyncio.AbstractEventLoop | None:
    """The process's event loop, for blocking code to wait on; None on that loop's own thread (it cannot wait for
    itself) or before any model call resolved a mode."""
    loop = _process_loop() if _process_loop is not None else None
    if loop is None or loop.is_closed() or not loop.is_running():
        return None
    try:
        if asyncio.get_running_loop() is loop:
            return None
    except RuntimeError:
        pass
    return loop


def run_blocking(loop: asyncio.AbstractEventLoop, make: Callable[[], Awaitable[_T]]) -> _T:
    """``make()`` awaited on ``loop``, in a copy of this thread's context (the call's org and conversation). Raises
    ``TimeoutError`` after ``BLOCKING_RESOLVE_TIMEOUT_S``."""
    from app.core.org_context import spawn_in_request

    context = contextvars.copy_context()

    async def in_context() -> _T:
        # Request child work: spawned inside the caller's copied context, so it runs with the call's org.
        return await context.run(spawn_in_request, make(), name="ai-mode-blocking-read")

    future = asyncio.run_coroutine_threadsafe(in_context(), loop)
    try:
        return future.result(BLOCKING_RESOLVE_TIMEOUT_S)
    except TimeoutError:
        future.cancel()
        raise


def resolve_blocking(org_id: str) -> bool | None:
    """Whether the org's mode is Private, read on the process's event loop from a thread that is not that loop's.
    None when ``blocking_loop`` has none. Raises ``AiModeUnavailable`` when it cannot be decided."""
    from app.ai_mode.errors import AiModeUnavailable

    config_service = process_config_service()
    loop = blocking_loop()
    if config_service is None or loop is None:
        return None
    try:
        return run_blocking(loop, lambda: resolve_for_call(config_service, org_id)).private
    except TimeoutError as exc:
        raise AiModeUnavailable("transient") from exc


def call_org_id() -> str:
    """The org the current model call is made for; empty when nothing names one."""
    from app.core.org_context import bound_org_id
    from app.services.model_identity.call_context import peek_call_context

    org = bound_org_id()
    if org:
        return org
    ctx = peek_call_context()
    return ctx.principal.org_id if ctx is not None and ctx.principal.org_id else ""


def call_conversation_id() -> str | None:
    """The conversation the current model call belongs to, from the model call context; None outside one."""
    from app.services.model_identity.call_context import peek_call_context

    ctx = peek_call_context()
    return ctx.conversation_id if ctx is not None and ctx.conversation_id else None


def call_is_interactive() -> bool:
    from app.services.model_identity.call_context import peek_call_context
    from app.services.model_identity.workload import WorkloadClass

    ctx = peek_call_context()
    return ctx is not None and ctx.workload_class is WorkloadClass.INTERACTIVE


async def resolve_for_call(config_service: Any, org_id: str | None = None) -> ResolvedMode:  # noqa: ANN401
    """The mode for this call's org. Raises ``AiModeUnavailable`` when it cannot be decided."""
    global _process_loop  # noqa: PLW0603 - one event loop serves a process's model calls
    org = org_id if org_id is not None else call_org_id()
    remember_config_service(config_service)
    _process_loop = weakref.ref(asyncio.get_running_loop())
    return await shared_resolver(config_service).resolve(org)


# Set by a judge of the extent seam around its own model call (its own task): such a call never waits for a model slot
# or takes a slot that holds a conversation's cache, and is refused as busy instead (``local_wire``).
_judge_call: contextvars.ContextVar[bool] = contextvars.ContextVar("ai_mode_judge_call", default=False)


@contextlib.contextmanager
def judge_call() -> Iterator[None]:
    """The model calls made inside the block are a judge's: see ``_judge_call``."""
    token = _judge_call.set(True)
    try:
        yield
    finally:
        _judge_call.reset(token)


def in_judge_call() -> bool:
    return _judge_call.get()


def reset_for_tests() -> None:
    global _process_config, _process_loop  # noqa: PLW0603
    with _lock:
        _resolvers.clear()
    _process_config = None
    _process_loop = None
