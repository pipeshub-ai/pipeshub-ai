"""SR-3 (QA24-O2): the Microsoft Graph clients never re-send a write that may have reached Graph, and report it.

The client is the production ``MSGraphClientWithDelegatedAuth`` (the adapter the agent toolsets get), its base URL
pointed at a loopback fake; a mail send is a ``POST``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from kiota_abstractions.authentication import AnonymousAuthenticationProvider  # type: ignore
from kiota_http.kiota_client_factory import KiotaClientFactory  # type: ignore
from kiota_http.middleware.options import RetryHandlerOption  # type: ignore
from msgraph.generated.users.item.send_mail.send_mail_post_request_body import (  # type: ignore
    SendMailPostRequestBody,
)

from app.connectors.core.sync.run_context import set_run_sync_id
from app.sources.client.microsoft.microsoft import MSGraphClientWithDelegatedAuth
from app.sources.client.microsoft.send_safe_middleware import (
    SendReportHandler,
    SendSafeRetryHandler,
    send_safe_graph_adapter,
)
from app.sources.client.vendor_limits import Limit, VendorLimits, limit_request
from harness_core.effects.ambiguity import track_sends
from tests.support.loop_clock import virtual_loop_time
from tests.unit.sources.client.saferetry_fakes import DROP, FakeHTTP, http_fake

if TYPE_CHECKING:
    from collections.abc import Iterator

SEND = ("POST", "/v1.0/users/u1/sendMail")


@pytest.fixture
def graph() -> Iterator[FakeHTTP]:
    with http_fake(id="m1") as fake:
        yield fake


def graph_client(address: str) -> Any:  # noqa: ANN401 - the SDK's untyped request builders
    client = MSGraphClientWithDelegatedAuth("h.e.s", "tenant", logging.getLogger("tests.saferetry")).client
    base = f"http://{address}/v1.0"
    client.request_adapter.base_url = base
    client.path_parameters["baseurl"] = base
    return client


async def send_mail(address: str) -> None:
    await graph_client(address).users.by_user_id("u1").send_mail.post(SendMailPostRequestBody())


async def test_sr_3_a_send_whose_answer_is_lost_is_sent_once_and_reported(graph: FakeHTTP) -> None:
    graph.plan = [DROP]
    with track_sends() as sends, pytest.raises(httpx.RemoteProtocolError):
        await send_mail(graph.address)
    assert graph.writes() == [SEND]
    assert sends.ambiguous


@pytest.mark.parametrize("status", [504, 503])
async def test_sr_3_a_send_answered_5xx_is_sent_once_and_reported(graph: FakeHTTP, status: int) -> None:
    graph.plan = [status]
    with track_sends() as sends, pytest.raises(Exception, match=str(status)):
        await send_mail(graph.address)
    assert graph.writes() == [SEND]
    assert sends.ambiguous


@pytest.mark.parametrize(
    ("method", "status", "retried"),
    [
        ("GET", 503, True),
        ("GET", 504, True),
        ("GET", 429, True),
        ("POST", 429, True),
        ("PATCH", 429, True),
        ("POST", 503, False),
        ("POST", 504, False),
        ("PATCH", 504, False),
        ("DELETE", 503, False),
        ("PUT", 504, False),
    ],
)
def test_sr_3_only_a_refused_write_is_retried(method: str, status: int, retried: bool) -> None:
    request = httpx.Request(method, "https://graph.microsoft.com/v1.0/me/messages", content=b"{}")
    response = httpx.Response(status, request=request)
    assert SendSafeRetryHandler().should_retry(request, RetryHandlerOption(), response) is retried


def test_graph_calls_do_not_share_one_http2_connection() -> None:
    """Microsoft closes a shared connection after 20 to 30 s, and httpcore then drops every request open on it."""
    client = send_safe_graph_adapter(AnonymousAuthenticationProvider())._http_client
    transports = [client._transport, *(mount for mount in client._mounts.values() if mount)]
    assert not any(kiota.transport._pool._http2 for kiota in transports)
    assert client.timeout == KiotaClientFactory.get_default_client().timeout


@pytest.mark.parametrize(
    ("run_id", "says", "sent_at"),
    [
        pytest.param(None, 50, [0, 50], id="somebody waits for it: a minute at most"),
        pytest.param(None, 90, [0], id="so it is not sent again after more"),
        pytest.param("run-1", 600, [0, 600], id="a sync waits for longer, also than the SDK would"),
        pytest.param("run-1", 1_000, [0], id="but not for ever"),
    ],
)
async def test_a_request_with_limits_of_its_own_is_sent_again_when_it_may_wait_for_so_long(
    monkeypatch: pytest.MonkeyPatch, run_id: str | None, says: int, sent_at: list[int]
) -> None:
    virtual_loop_time(monkeypatch)
    _ = set_run_sync_id(run_id)
    loop, sent = asyncio.get_running_loop(), []
    started = loop.time()

    async def answer(_request: httpx.Request) -> httpx.Response:
        sent.append(loop.time() - started)
        return httpx.Response(200 if len(sent) > 1 else 429, headers={"Retry-After": str(says)})

    retries = SendSafeRetryHandler()
    retries.next = SendReportHandler()
    request = httpx.Request("GET", "https://graph.microsoft.com/v1.0/me/messages")
    limit_request(request, VendorLimits("mailbox", [Limit(guess=4)]))
    response = await retries.send(request, httpx.MockTransport(answer))

    assert sent == pytest.approx(sent_at, abs=1)
    assert response.status_code == (200 if len(sent_at) > 1 else 429)
    assert loop.time() - started == pytest.approx(sent_at[-1], abs=1)
