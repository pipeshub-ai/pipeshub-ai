"""The Microsoft Graph clients' middleware, minus re-sending a write that may already have landed (QA24-O2).

kiota's default ``RetryHandler`` sends ``POST``, ``PATCH``, ``PUT`` and ``DELETE`` again on 503 and 504 (up to three
times), so an Outlook send or a Teams message answered by a gateway timeout could land more than once; and no Graph
failure was reported as possibly sent. Here a write is sent again only on a 429 (Graph refused it before processing);
the innermost handler sees every attempt and reports one that may have been processed (a transport failure after
the send, a 502 or 504) to the running tool call. Reads keep kiota's retries.

It also carries the vendor rate budget (G-31): a syncing connector's ``ResiliencePolicy`` takes a token per attempt
(``ResilienceHandler``), and a throttle any caller meets (429, or 503 with Retry-After) pauses the account it spends.
A request with limits of its own (``vendor_limits``: a mailbox's) is sent within those, and its 429 pauses only them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast, override

import httpx  # type: ignore
from kiota_authentication_azure.azure_identity_authentication_provider import (  # type: ignore
    AzureIdentityAuthenticationProvider,
)
from kiota_http.httpx_request_adapter import HttpxRequestAdapter  # type: ignore
from kiota_http.kiota_client_factory import (  # type: ignore
    DEFAULT_CONNECTION_TIMEOUT,
    DEFAULT_REQUEST_TIMEOUT,
    KiotaClientFactory,
)
from kiota_http.middleware import BaseMiddleware, RetryHandler  # type: ignore
from kiota_http.middleware.options import RetryHandlerOption  # type: ignore

from app.services.rate_budget import is_throttle, note_throttled
from app.sources.client.http.send_ambiguity import (
    classify_status,
    is_unsafe,
    note_httpx_failure,
    note_status,
    resend_permitted,
)
from app.sources.client.resilience import parse_retry_after, report_source_answered
from app.sources.client.vendor_limits import (
    also_wait_for,
    refused_for_own_limits,
    refused_for_too_long,
    send_within_limits,
    until_deadline,
)

GRAPH_DEFAULT_SCOPE = "https://graph.microsoft.com/.default"

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from azure.core.credentials_async import AsyncTokenCredential  # type: ignore
    from kiota_abstractions.authentication import AuthenticationProvider  # type: ignore

    from app.sources.client.resilience import ResiliencePolicy


class SendSafeRetryHandler(RetryHandler):
    @override
    def should_retry(self, request: httpx.Request, options: RetryHandlerOption, response: httpx.Response) -> bool:
        unsafe = is_unsafe(request.method)
        if not resend_permitted(classify_status(request.method, response.status_code), unsafe=unsafe):
            return False
        if refused_for_too_long(request, response):
            return False
        return cast("bool", super().should_retry(request, options, response))  # pyright: ignore[reportUnknownMemberType]

    @override
    def get_delay_time(
        self, retry_count: int, response: httpx.Response | None = None, delay: float = RetryHandlerOption.DEFAULT_DELAY
    ) -> float:
        """kiota gives a request up that is to come back in 3 minutes or more. One with limits of its own waits the rest
        for those (``send_within_limits``)."""
        seconds = cast("float", super().get_delay_time(retry_count, response, delay))  # pyright: ignore[reportUnknownMemberType]
        if response is not None and refused_for_own_limits(response.request, response):
            return until_deadline(response.request, min(seconds, RetryHandlerOption.MAX_DELAY - 1))
        return seconds


class ResilienceHandler(BaseMiddleware):
    """Below the retry handler, so every attempt is paced, as ``ResilientHTTPTransport`` paces an httpx client."""

    def __init__(self, policy: ResiliencePolicy) -> None:
        super().__init__()
        self._policy = policy

    @override
    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        await self._policy.acquire()
        also_wait_for(request, self._policy.paused_until)
        response = cast("httpx.Response", await super().send(request, transport))  # pyright: ignore[reportUnknownMemberType]
        retry_after = parse_retry_after(response.headers)
        if is_throttle(response.status_code, retry_after) and not refused_for_own_limits(request, response):
            # The retry handler above waits this attempt out; the gate holds the connector's other callers back.
            self._policy.pause(self._policy.base_delay if retry_after is None else retry_after)
        return response


class SendReportHandler(BaseMiddleware):
    """Last in the pipeline, so it sees each attempt rather than the retry handler's final answer."""

    @override
    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        send = cast("Callable[..., Awaitable[httpx.Response]]", super().send)  # pyright: ignore[reportUnknownMemberType]
        try:
            response = await send_within_limits(request, lambda: send(request, transport))
        except Exception as exc:
            note_httpx_failure(request.method, exc)
            raise
        note_status(request.method, response.status_code)
        report_source_answered(response.status_code)
        retry_after = parse_retry_after(response.headers)
        if is_throttle(response.status_code, retry_after) and not refused_for_own_limits(request, response):
            # The account this call spends, a sync's or an agent tool call's, backs off as a whole (G-31).
            await note_throttled(retry_after)
        return response


def http1_client() -> httpx.AsyncClient:
    """kiota's default client, on HTTP/1.1: one connection for each open request.

    kiota asks for HTTP/2. Microsoft closes such a connection after 20 to 30 s and would still answer what is open on it,
    but httpcore drops all of that, so requests sent in parallel fail. As many idle connections are kept as may be open:
    with httpx's default of 20, more than 20 requests at once would connect anew nearly every time.
    """
    timeout = httpx.Timeout(DEFAULT_REQUEST_TIMEOUT, connect=DEFAULT_CONNECTION_TIMEOUT)
    return httpx.AsyncClient(timeout=timeout, limits=httpx.Limits(max_connections=100, max_keepalive_connections=100))


def send_safe_graph_adapter(
    authentication_provider: AuthenticationProvider, *, resilience: ResiliencePolicy | None = None
) -> HttpxRequestAdapter:
    """``HttpxRequestAdapter(authentication_provider)`` with kiota's default middleware under the send-safe rule;
    with ``resilience`` (a syncing connector's), every attempt is paced by it."""
    middleware: list[BaseMiddleware] = [
        SendSafeRetryHandler() if isinstance(handler, RetryHandler) else handler
        for handler in KiotaClientFactory.get_default_middleware(None)
    ]
    if resilience is not None:
        middleware.append(ResilienceHandler(resilience))
    client = KiotaClientFactory.create_with_custom_middleware([*middleware, SendReportHandler()], http1_client())
    return HttpxRequestAdapter(authentication_provider=authentication_provider, http_client=client)


def credential_graph_adapter(
    credential: AsyncTokenCredential, *, resilience: ResiliencePolicy | None = None
) -> HttpxRequestAdapter:
    """What ``GraphServiceClient(credential, scopes=[".default"])`` builds, through ``send_safe_graph_adapter``: for
    a connector that holds an azure-identity credential, so its sync is paced and reports its throttles too."""
    provider = AzureIdentityAuthenticationProvider(credential, scopes=[GRAPH_DEFAULT_SCOPE])
    return send_safe_graph_adapter(provider, resilience=resilience)


__all__ = [
    "GRAPH_DEFAULT_SCOPE",
    "ResilienceHandler",
    "SendReportHandler",
    "SendSafeRetryHandler",
    "credential_graph_adapter",
    "http1_client",
    "send_safe_graph_adapter",
]
