"""The Microsoft Graph clients' middleware, minus re-sending a write that may already have landed (QA24-O2).

kiota's default ``RetryHandler`` sends ``POST``, ``PATCH``, ``PUT`` and ``DELETE`` again on 503 and 504 (up to three
times), so an Outlook send or a Teams message answered by a gateway timeout could land more than once; and no Graph
failure was reported as possibly sent. Here a write is sent again only on a 429 (Graph refused it before processing);
the innermost handler sees every attempt and reports one that may have been processed (a transport failure after
the send, a 502 or 504) to the running tool call. Reads keep kiota's retries.

It also carries the vendor rate budget (G-31): a syncing connector's ``ResiliencePolicy`` takes a token per attempt
(``ResilienceHandler``), and a throttle any caller meets (429, or 503 with Retry-After) pauses the account it spends.
Except a 429 on a call marked ``ONE_MAILBOX``: Outlook limits each mailbox by itself, so the others go on.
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

from app.services.rate_budget import is_throttle, note_throttled
from app.services.rate_budget.budget import MAX_PAUSE_S
from app.sources.client.http.send_ambiguity import (
    classify_status,
    is_unsafe,
    note_httpx_failure,
    note_status,
    resend_permitted,
)
from app.sources.client.resilience import (
    parse_retry_after,
    report_source_answered,
    report_source_throttled,
)

GRAPH_DEFAULT_SCOPE = "https://graph.microsoft.com/.default"
# Of every Graph client, the read-only one included (see http1_client).
HTTP1_TIMEOUT = httpx.Timeout(DEFAULT_REQUEST_TIMEOUT, connect=DEFAULT_CONNECTION_TIMEOUT)
HTTP1_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=100)

# In a request's ``extensions``: it reads one mailbox, for a client that caps its calls to each mailbox. So few calls
# wait out that mailbox's 429 (in the retry handler, holding their places) that nothing else has to stop for it.
ONE_MAILBOX = "pipeshub_one_mailbox"

if TYPE_CHECKING:
    from azure.core.credentials_async import AsyncTokenCredential  # type: ignore
    from kiota_abstractions.authentication import AuthenticationProvider  # type: ignore
    from kiota_http.middleware.options import RetryHandlerOption  # type: ignore

    from app.sources.client.http.read_only import ReadOnlyGuard
    from app.sources.client.resilience import ResiliencePolicy


class SendSafeRetryHandler(RetryHandler):
    @override
    def should_retry(self, request: httpx.Request, options: RetryHandlerOption, response: httpx.Response) -> bool:
        unsafe = is_unsafe(request.method)
        if not resend_permitted(classify_status(request.method, response.status_code), unsafe=unsafe):
            return False
        return cast("bool", super().should_retry(request, options, response))  # pyright: ignore[reportUnknownMemberType]


def _throttles_the_account(request: httpx.Request, status: int, retry_after: float | None) -> bool:
    if status == httpx.codes.TOO_MANY_REQUESTS and request.extensions.get(ONE_MAILBOX):
        return False
    return is_throttle(status, retry_after)


class ResilienceHandler(BaseMiddleware):
    """Below the retry handler, so every attempt is paced, as ``ResilientHTTPTransport`` paces an httpx client."""

    def __init__(self, policy: ResiliencePolicy) -> None:
        super().__init__()
        self._policy = policy

    @override
    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        await self._policy.acquire()
        response = cast("httpx.Response", await super().send(request, transport))  # pyright: ignore[reportUnknownMemberType]
        retry_after = parse_retry_after(response.headers)
        if _throttles_the_account(request, response.status_code, retry_after):
            # The retry handler above waits this attempt out; the gate holds the connector's other callers back.
            self._policy.pause(self._policy.base_delay if retry_after is None else retry_after)
        return response


class SendReportHandler(BaseMiddleware):
    """Last in the pipeline, so it sees each attempt rather than the retry handler's final answer."""

    @override
    async def send(self, request: httpx.Request, transport: httpx.AsyncBaseTransport) -> httpx.Response:
        try:
            response = cast("httpx.Response", await super().send(request, transport))  # pyright: ignore[reportUnknownMemberType]
        except Exception as exc:
            note_httpx_failure(request.method, exc)
            raise
        note_status(request.method, response.status_code)
        report_source_answered(response.status_code)
        retry_after = parse_retry_after(response.headers)
        if _throttles_the_account(request, response.status_code, retry_after):
            # The account this call spends, a sync's or an agent tool call's, backs off as a whole (G-31).
            await note_throttled(retry_after)
            # Microsoft may name hours; no call here waits longer than this before it asks again.
            report_source_throttled(response.status_code, min(retry_after or 0, MAX_PAUSE_S))
        return response


def http1_client() -> httpx.AsyncClient:
    """kiota's default client, on HTTP/1.1: one connection for each open request.

    kiota asks for HTTP/2. Microsoft closes such a connection after 20 to 30 s and would still answer what is open on it,
    but httpcore drops all of that, so requests sent in parallel fail. As many idle connections are kept as may be open:
    with httpx's default of 20, more than 20 requests at once would connect anew nearly every time.
    """
    return httpx.AsyncClient(timeout=HTTP1_TIMEOUT, limits=HTTP1_LIMITS)


def send_safe_graph_adapter(
    authentication_provider: AuthenticationProvider, *, resilience: ResiliencePolicy | None = None,
    read_only: ReadOnlyGuard | None = None,
) -> HttpxRequestAdapter:
    """``HttpxRequestAdapter(authentication_provider)`` with kiota's default middleware under the send-safe rule;
    with ``resilience`` (a syncing connector's), every attempt is paced by it; with ``read_only``, every attempt
    that is not a read is refused by the transports themselves (``ReadOnlyGuard.httpx_client``), below every
    middleware: kiota hands each handler the transport, so no handler, redirect or added middleware sends around it."""
    middleware: list[BaseMiddleware] = [
        SendSafeRetryHandler() if isinstance(handler, RetryHandler) else handler
        for handler in KiotaClientFactory.get_default_middleware(None)
    ]
    if resilience is not None:
        middleware.append(ResilienceHandler(resilience))
    http = http1_client() if read_only is None else read_only.httpx_client(timeout=HTTP1_TIMEOUT, limits=HTTP1_LIMITS)
    client = KiotaClientFactory.create_with_custom_middleware([*middleware, SendReportHandler()], http)
    return HttpxRequestAdapter(authentication_provider=authentication_provider, http_client=client)


def credential_graph_adapter(
    credential: AsyncTokenCredential, *, resilience: ResiliencePolicy | None = None,
    read_only: ReadOnlyGuard | None = None,
) -> HttpxRequestAdapter:
    """What ``GraphServiceClient(credential, scopes=[".default"])`` builds, through ``send_safe_graph_adapter``: for
    a connector that holds an azure-identity credential, so its sync is paced and reports its throttles too."""
    provider = AzureIdentityAuthenticationProvider(credential, scopes=[GRAPH_DEFAULT_SCOPE])
    return send_safe_graph_adapter(provider, resilience=resilience, read_only=read_only)


__all__ = [
    "GRAPH_DEFAULT_SCOPE",
    "ONE_MAILBOX",
    "ResilienceHandler",
    "SendReportHandler",
    "SendSafeRetryHandler",
    "credential_graph_adapter",
    "http1_client",
    "send_safe_graph_adapter",
]
