"""Shared retry/backoff policy for embedding calls.

One implementation for both places an embedding request is made: the local
embedding server client (``embedding_server_client``) and the indexing
pipeline's per-batch loop (``modules.transformers.vectorstore``). Keeping the
policy here is what lets the indexing side treat a 429 as rate limiting —
signalling the shared ``BackpressureCoordinator`` so the consumer stops
claiming work — instead of letting it expire as an opaque batch timeout.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, TypeVar

import openai
from google.genai import errors as genai_errors

from app.services.vector_db.search_retry import (
    DEADLINE_RESERVE_SECONDS,
    MIN_DEADLINE_BUDGET_SECONDS,
)
from app.utils.request_deadline import seconds_left

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.messaging.backpressure import BackpressureCoordinator

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 408 is a provider or gateway saying the request timed out on its side (Azure behind a gateway answers a slow
# embedding this way): the same batch usually passes when sent again.
_RETRIABLE_HTTP_STATUS_CODES = frozenset({408, 429, 502, 503, 504})

# Backoff ceiling. Retry-After on a 429 is honoured by the BackpressureCoordinator
# (which pauses the whole consumer), not by lengthening this sleep — a single
# batch holding an index permit open for a provider's suggested cool-off would
# stall the pipeline behind it.
_MAX_RETRY_DELAY_SECONDS = 30.0

# Least time kept for the next attempt after a throttle wait, when the one that failed was quicker: a query's embedding
# comes back in well under a second, and a success can take longer than the 429 it follows.
_MIN_NEXT_ATTEMPT_SECONDS = 1.0

# What a provider says when the account has no credit left. OpenAI answers it with the same 429 as a rate limit
# (code ``insufficient_quota``), Anthropic with a 400 whose message is "Your credit balance is too low ...". No wait
# fixes it, so it is never retried. Deliberately narrow: Gemini words an ordinary per-minute limit as "You exceeded
# your current quota", which a wait does fix.
_QUOTA_EXHAUSTED_CODES = frozenset({"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"})
_QUOTA_EXHAUSTED_CODE_PREFIX = "credit_balance"
# Anthropic has no code for it: a 400 ``invalid_request_error`` whose message opens with this sentence.
_QUOTA_EXHAUSTED_MESSAGE_START = "your credit balance is too low"
_QUOTA_EXHAUSTED_MESSAGE_STATUSES = frozenset({400, 402, 403})


_QUOTA_TEXT_MARKERS = ("insufficient_quota", "billing_hard_limit", "billing_not_active", "credit_balance")
_MAX_TEXT_CHARS = 8192


def _error_body(exc: BaseException) -> object:
    """The provider's response body on ``exc``, whichever SDK raised it: OpenAI's ``body``, google-genai's ``details``, or,
    for an SDK that flattens it into its message (LiteLLM), the body read back from a bounded prefix of that message."""
    for name in ("body", "details"):
        value = getattr(exc, name, None)
        if isinstance(value, dict):
            return value
    message = getattr(exc, "message", None)
    if isinstance(message, str):
        text = message[:_MAX_TEXT_CHARS]
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end and any(marker in text for marker in _QUOTA_TEXT_MARKERS):
            import ast

            try:
                parsed = ast.literal_eval(text[start : end + 1])
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


def _says_quota_exhausted(exc: BaseException) -> bool:
    """Whether the provider classified ``exc`` as an empty balance. Only the fields that classify an error are read (its
    code and type, and for the wording Anthropic uses the start of the provider's own message on a 4xx refusal): an
    error's text, the rest of its body, and a message that quotes the request can repeat what was submitted, and a
    document that mentions a credit balance is not an empty one."""
    body = _error_body(exc)
    error = body.get("error", body) if isinstance(body, dict) else None
    fields = error if isinstance(error, dict) else {}
    for value in (getattr(exc, "code", None), getattr(exc, "type", None), fields.get("code"), fields.get("type")):
        if isinstance(value, str):
            code = value.strip().lower()
            if code in _QUOTA_EXHAUSTED_CODES or code.startswith(_QUOTA_EXHAUSTED_CODE_PREFIX):
                return True
    message = fields.get("message")
    status = getattr(exc, "status_code", None)
    return (
        status in _QUOTA_EXHAUSTED_MESSAGE_STATUSES
        and isinstance(message, str)
        and message.strip().lower().startswith(_QUOTA_EXHAUSTED_MESSAGE_START)
    )


def is_quota_exhausted(exc: BaseException) -> bool:
    """Whether ``exc`` or one of its causes is a provider saying the account is out of credit."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _says_quota_exhausted(current):
            return True
        current = current.__cause__
    return False


def is_retriable_embedding_error(exc: BaseException) -> bool:
    """Return True only for transient embedding failures worth retrying.

    Application-level 500 responses (e.g. missing trust_remote_code, bad model
    name) are not retried — they will fail the same way on every attempt. Nor
    is an exhausted credit balance, although OpenAI answers it with a 429.
    """
    if is_quota_exhausted(exc):
        return False
    if isinstance(
        exc,
        (
            openai.APIConnectionError,
            openai.APITimeoutError,
            openai.RateLimitError,
            # A caller's own per-attempt deadline running out.
            TimeoutError,
        ),
    ):
        return True
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code in _RETRIABLE_HTTP_STATUS_CODES
    google_code = _google_api_error_code(exc)
    if google_code is not None:
        return google_code in _RETRIABLE_HTTP_STATUS_CODES
    return False


def _google_api_error_code(exc: BaseException) -> int | None:
    """HTTP code of the google-genai APIError at or under ``exc``, if any.

    The Gemini embedder (langchain_google_genai) re-raises Google errors as
    GoogleGenerativeAIError ``from`` the original, so the code sits on the
    explicit cause. ``__context__`` is not followed: it can hold an unrelated
    error that was being handled when this one was raised.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, genai_errors.APIError):
            return current.code
        seen.add(id(current))
        current = current.__cause__
    return None


def retry_delay_seconds(attempt: int) -> float:
    """Exponential backoff: 2s, 4s, 8s, ... capped at 30s."""
    return min(_MAX_RETRY_DELAY_SECONDS, 2.0 ** attempt)


def signal_backpressure_if_rate_limited(
    exc: BaseException,
    *,
    service_name: str,
    coordinator: "BackpressureCoordinator | None",
) -> None:
    """Propagate a 429's Retry-After to the shared coordinator so the
    indexing consumer can pause new reads, independent of (and regardless
    of the outcome of) this call's own retry budget — mirrors
    BaseServiceClient._request_with_retry's signal-on-every-occurrence for
    ParsingClient/DoclingClient."""
    if coordinator is None:
        return
    # Imported here: the gateway module imports this one. Any provider's throttle counts (an OpenAI error, a Cohere or Voyage
    # error with a 429 status, a botocore throttle), and its Retry-After is read the one way every wait is: finite,
    # non-negative and at most an hour (``parse_retry_after`` of the wire module).
    from app.services.llm_gateway.embedding_gateway import retry_after_of

    if not _is_throttle(exc):
        return
    retry_after = retry_after_of(exc)
    if retry_after is not None:
        coordinator.signal(service_name, retry_after)


def call_with_retry(
    fn: Callable[[], T],
    *,
    max_retries: int,
    operation: str,
    service_name: str,
    backpressure_coordinator: "BackpressureCoordinator | None" = None,
) -> T:
    last_exc: BaseException | None = None
    total_attempts = max(1, max_retries)
    for attempt in range(1, total_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            signal_backpressure_if_rate_limited(
                exc, service_name=service_name, coordinator=backpressure_coordinator
            )
            if not is_retriable_embedding_error(exc) or attempt >= total_attempts:
                raise
            delay = retry_delay_seconds(attempt)
            logger.warning(
                "Embedding %s %s failed (attempt %d/%d): %s; retrying in %.1fs",
                service_name,
                operation,
                attempt,
                total_attempts,
                type(exc).__name__,
                delay,
                extra={"error_type": type(exc).__name__},
            )
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Embedding {service_name} {operation} failed without exception")


async def await_with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    operation: str,
    service_name: str,
    backpressure_coordinator: "BackpressureCoordinator | None" = None,
    throttle_window_s: float | None = None,
) -> T:
    """``fn`` with up to ``max_retries`` attempts. With ``throttle_window_s``, a provider throttle (429) is instead
    retried until that many seconds have been slept on throttles, and never so late that the next attempt runs into the
    time the request's deadline keeps for the vector search after it: a search's one query vector waits out a quota that a bulk indexing run is draining,
    rather than failing after a few seconds. Other failures keep their own ``max_retries`` budget; with a window they also
    stop before a wait that would leave the search too little time."""
    total_attempts = max(1, max_retries)
    attempt = 0
    failures = 0  # failures other than a throttle retried in the window: the max_retries budget
    throttle_slept = 0.0
    while True:
        attempt += 1
        started = time.monotonic()
        try:
            return await fn()
        except Exception as exc:
            signal_backpressure_if_rate_limited(
                exc, service_name=service_name, coordinator=backpressure_coordinator
            )
            # Any provider's 429 (OpenAI, Gemini, Cohere, Voyage, Bedrock), even one is_retriable_embedding_error misses.
            throttled = throttle_window_s is not None and _is_throttle(exc)
            if not throttled and not is_retriable_embedding_error(exc):
                raise
            if throttled:
                # Not the provider's Retry-After: on a key with a limit the 429 has paused indexing for that long,
                # so the quota it frees goes to this query's next attempt.
                left = throttle_window_s - throttle_slept
                if (room := _wait_room(started)) is not None:
                    left = min(left, room)
                if left <= 0:
                    raise
                delay = min(retry_delay_seconds(attempt), left)
                throttle_slept += delay
            else:
                failures += 1
                if failures >= total_attempts:
                    raise
                delay = retry_delay_seconds(failures)
                # On the query path a transient wait, like a throttle wait, must still leave the search its reserve.
                if throttle_window_s is not None and (room := _wait_room(started)) is not None and delay > room:
                    raise
            logger.warning(
                "embedding.retry",
                extra={
                    "service_name": service_name,
                    "operation": operation,
                    "attempt": attempt,
                    "max_attempts": None if throttled else total_attempts,
                    "throttle_window_s": throttle_window_s,
                    "delay_s": delay,
                    "error_type": type(exc).__name__,
                },
            )
            await asyncio.sleep(delay)


def _wait_room(started: float) -> float | None:
    """Seconds a retry wait may take and still fit the next attempt before the time the vector search needs after this
    embed (as search_retry fits its budget), so a retry that succeeds leaves the search room to run. None without a
    request deadline."""
    if (deadline_left := seconds_left()) is None:
        return None
    next_attempt = max(time.monotonic() - started, _MIN_NEXT_ATTEMPT_SECONDS)
    return deadline_left - DEADLINE_RESERVE_SECONDS - MIN_DEADLINE_BUDGET_SECONDS - next_attempt


def _is_throttle(exc: BaseException) -> bool:
    # Imported here: the gateway module imports this one.
    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
    from app.services.spend_guard.retry_policy import RetryKind

    return EmbeddingGateway.retry_kind(exc) is RetryKind.THROTTLE


_QUERY_EMBEDDING_NOTE = "raised while embedding the query"


def mark_query_embedding_failure(error: BaseException) -> None:
    """Note on ``error`` that the embedding call raised it. A search embeds the query and then asks the vector store, and
    both can answer with a rate limit."""
    error.add_note(_QUERY_EMBEDDING_NOTE)


def is_query_embedding_failure(error: BaseException) -> bool:
    """Whether the embedding call raised ``error``, not the search after it."""
    return _QUERY_EMBEDDING_NOTE in getattr(error, "__notes__", ())
