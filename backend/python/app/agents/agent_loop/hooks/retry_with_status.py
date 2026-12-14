"""`retry_with_status`: PipesHub-specific `PRE_MODEL_CALL` wrap middleware.

Adapts `agent_loop_lib`'s generic `retry_model_call` (see
`app.agent_loop_lib.hooks.middleware.builtin.retry`) to also push an SSE
`status` event through the request's `EventSink` before each backoff sleep,
so a rate-limited (429) or transiently-unavailable (5xx/network) LLM call
shows the user "retrying..." feedback instead of going silent for the whole
backoff window. Kept in the adapter layer (not agent_loop_lib) because
`EventSink`/the SSE payload shape are PipesHub-specific — agent_loop_lib's
own `RetryHook` has no concept of a user-facing stream.

Registered onto `HookRegistry.wrapper(HookEvent.PRE_MODEL_CALL)` by
`PipesHubAgentFactory._build_hooks()` — see that module for wiring.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.exceptions import TransportError
from app.agent_loop_lib.transport.base import RetryConfig, llm_error_class
from app.ai_mode.local_wire import CallTimedOut
from app.utils.logging_fields import log_event, log_fields
from harness_core.clock import Clock, SystemClock
from harness_core.models.retry_after import provider_wait_s

if TYPE_CHECKING:
    from app.agent_loop_lib.core.responses import ModelResponse
    from app.agent_loop_lib.hooks.middleware.wrapper import WrapMiddleware, WrapNext
    from app.modules.agents.event_sink import EventSink

logger = logging.getLogger(__name__)


def _is_retryable(exc: TransportError, config: RetryConfig) -> bool:
    """Mirrors `retry.py::_is_retryable` — duplicated rather than imported
    so this module depends only on the shared `TransportError`/`RetryConfig`
    types, not on agent_loop_lib's builtin retry hook internals."""
    if not exc.retryable:
        return False
    if exc.status_code is None:
        # Network/timeout errors have no HTTP status but were already
        # flagged retryable by the transport — trust that classification.
        return True
    return exc.status_code in config.retryable_status_codes


def _still_running(exc: BaseException) -> bool:
    """A local model's call in a Private mode that timed out (``CallTimedOut`` in its chain): the server is still working
    on the first send, so a resend only doubles its load."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, CallTimedOut):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _retry_status_message(exc: TransportError, attempt: int, max_attempts: int) -> str:
    if exc.status_code == 429:
        reason = "The AI provider is rate limiting requests"
    elif exc.status_code:
        reason = f"The AI provider returned a temporary error ({exc.status_code})"
    else:
        reason = "A temporary connection issue occurred"
    return f"{reason}, retrying ({attempt}/{max_attempts})..."


WaitFrames = Callable[[str, str], list[dict[str, Any]]]


def _legacy_status(retry_at: str, message: str) -> list[dict[str, Any]]:
    return [{"event": "status", "data": {"status": "retrying", "message": message}}]


def retry_with_status(
    event_sink: "EventSink | None",
    config: RetryConfig | None = None,
    *,
    wait_frames: WaitFrames = _legacy_status,
    clock: Clock | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> "WrapMiddleware[ModelResponse]":
    """Returns a `PRE_MODEL_CALL` wrap-middleware: retries `TransportError`s
    flagged `retryable=True` with exponential backoff + jitter (same policy
    as `retry_model_call`), emitting a `status` SSE event via `event_sink`
    before each sleep so the frontend's existing status-spinner UI (see
    `SSEEventEmitter`) shows retry progress instead of appearing to hang.

    `event_sink=None` (e.g. non-streaming/background runs) silently skips
    the SSE emission and just retries.

    ``wait_frames(retry_at, message)`` shapes the wait for the request's protocol (``ProtocolFormatter.provider_wait``:
    on AG-UI the durable path's ``waiting_provider`` snapshot, ERR-UX2). A 429 that names its wait (``Retry-After``)
    is retried after it, capped; otherwise the backoff applies.

    A Private AI mode's local model call that timed out is not sent again (``_still_running``); its other failures,
    and every other model's timeouts, are retried as before.

    Each attempt runs with `attempt` (1-based) bound, so the `llm_call.end`
    line of that model call carries it; each retry logs one WARN `llm_call.retry`.
    """
    cfg = config or RetryConfig()
    now = (clock or SystemClock()).now

    async def _wrapper(next_fn: "WrapNext[ModelResponse]") -> "ModelResponse":
        delay = cfg.initial_delay
        last_exc: TransportError | None = None

        for attempt in range(cfg.max_retries + 1):
            try:
                with log_fields(attempt=attempt + 1):
                    return await next_fn()
            except TransportError as exc:
                if not _is_retryable(exc, cfg) or attempt >= cfg.max_retries or _still_running(exc):
                    raise
                last_exc = exc
                started = now()
                wait = delay + random.uniform(0, delay * 0.1)
                if exc.status_code == 429:
                    wait = provider_wait_s(exc, now=started, default_s=wait)
                log_event(
                    logger, "llm_call.retry", level=logging.WARNING,
                    attempt=attempt + 1, max_attempts=cfg.max_retries + 1, status=exc.status_code,
                    error_class=llm_error_class(exc), delay_ms=round(wait * 1000),
                )
                if event_sink is not None:
                    retry_at = (started + timedelta(seconds=wait)).isoformat(timespec="milliseconds")
                    message = _retry_status_message(exc, attempt + 2, cfg.max_retries + 1)
                    try:
                        for evt in wait_frames(retry_at.replace("+00:00", "Z"), message):
                            await event_sink.write(evt)
                    except Exception:
                        logger.debug("retry_with_status: event_sink.write failed", exc_info=True)
                await sleep(wait)
                delay = min(delay * cfg.backoff_factor, cfg.max_delay)

        # Unreachable: loop either returns or raises on the last attempt.
        assert last_exc is not None
        raise last_exc

    return _wrapper


__all__ = ["retry_with_status"]
