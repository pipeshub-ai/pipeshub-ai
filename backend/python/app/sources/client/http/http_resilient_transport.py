"""httpx transport that applies a connector's :class:`ResiliencePolicy`.

Sits below every ``HTTPClient.execute()`` call, so a connector gets rate limiting
and retries across its whole generated datasource without touching call sites.
"""

import asyncio
import contextlib
from typing import Any, override

import httpx  # type: ignore

from app.services.rate_budget import is_throttle
from app.sources.client.http.http_retry import is_retryable_status
from app.sources.client.http.send_ambiguity import (
    classify_httpx_failure,
    classify_status,
    is_unsafe,
    settle_failed_send,
)
from app.sources.client.resilience import (
    RETRYABLE_NETWORK_ERRORS,
    ResiliencePolicy,
    parse_retry_after,
    report_source_throttled,
)
from app.sources.client.vendor_limits import (
    also_wait_for,
    refused_for_own_limits,
    refused_for_too_long,
    send_within_limits,
    until_deadline,
)
from app.utils.url_redaction import redact_sensitive_query_params


class ResilientHTTPTransport(httpx.AsyncHTTPTransport):
    """Rate limits and retries requests according to a shared policy.

    The policy is shared with every other request on the same connector, so a 429
    on one request pauses the rest rather than letting each discover the throttle
    independently. A request with limits of its own (``limit_request``) is sent
    within those, and its 429 pauses only the requests that share them.
    """

    def __init__(self, policy: ResiliencePolicy, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._policy = policy

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        policy = self._policy
        send = super().handle_async_request
        also_wait_for(request, policy.paused_until)
        # One limiter token per HTTP attempt, retries included: the upstream
        # budget counts retries as requests, so exempting them would push the
        # real send rate above the configured limit and cause more throttling.
        await policy.acquire()

        last_exc: BaseException | None = None
        unsafe = is_unsafe(request.method)
        attempt = 0

        for attempt in range(policy.max_retries + 1):
            try:
                response = await send_within_limits(request, lambda: send(request))
            except RETRYABLE_NETWORK_ERRORS as exc:
                last_exc = exc
                sent = classify_httpx_failure(request.method, exc)
                if not settle_failed_send(sent, type(exc).__name__, unsafe=unsafe) or attempt >= policy.max_retries:
                    break
                delay = policy.note_retry(attempt)
                policy.logger.warning(
                    "%s %s — %s (attempt %s/%s), retrying in %.2fs",
                    request.method, redact_sensitive_query_params(str(request.url)), type(exc).__name__,
                    attempt + 1, policy.max_retries + 1, delay,
                )
                await asyncio.sleep(delay)
                await policy.acquire()
                continue

            if not is_retryable_status(response.status_code):
                return response
            sent = classify_status(request.method, response.status_code)
            permitted = settle_failed_send(sent, f"http_{response.status_code}", unsafe=unsafe)
            if attempt >= policy.max_retries or not permitted or refused_for_too_long(request, response):
                retry_after = parse_retry_after(response.headers)
                if is_throttle(response.status_code, retry_after):
                    # Not retried here (a connector with its own retry sets max_retries 0), but the throttle
                    # still holds back every other caller of the connector and of its shared budget.
                    if not refused_for_own_limits(request, response):
                        policy.pause(policy.base_delay if retry_after is None else retry_after)
                    outlasted = getattr(policy, "on_throttle_outlasted", None)
                    if outlasted is not None:
                        outlasted()
                return response

            note_status = getattr(policy, "note_response_status", None)
            if note_status is not None:
                note_status(response.status_code, response.headers)
            retry_after = parse_retry_after(response.headers)
            try:
                if refused_for_own_limits(request, response):
                    delay = until_deadline(request, policy.backoff(attempt, retry_after))
                else:
                    delay = policy.note_retry(attempt, retry_after)
                report_source_throttled(response.status_code, delay)
            except BaseException:
                # A policy may refuse to wait (an hourly quota spent); the response still holds a connection.
                with contextlib.suppress(Exception):
                    await response.aclose()
                raise
            policy.logger.warning(
                "%s %s — HTTP %s (attempt %s/%s), retrying in %.2fs",
                request.method, redact_sensitive_query_params(str(request.url)), response.status_code,
                attempt + 1, policy.max_retries + 1, delay,
            )
            # The response body is still unread and holding a pooled connection;
            # leaking one per retry exhausts the pool and surfaces later as a
            # PoolTimeout that looks like an unrelated network fault. A close that
            # itself fails must not cost us the retry it was preparing for.
            with contextlib.suppress(Exception):
                await response.aclose()
            await asyncio.sleep(delay)
            await policy.acquire()

        # Only the network-error branch breaks out of the loop (out of attempts, or
        # a write that may have landed); every other path returns a response from inside it.
        if last_exc is None:
            raise RuntimeError("Retry loop exited without a response or an exception")
        # With max_retries 0 the caller owns the retries, so this may be only the first of its attempts.
        log = policy.logger.error if policy.max_retries else policy.logger.warning
        log(
            "%s %s failed after %s attempts: %s",
            request.method, redact_sensitive_query_params(str(request.url)), attempt + 1, type(last_exc).__name__,
        )
        raise last_exc
