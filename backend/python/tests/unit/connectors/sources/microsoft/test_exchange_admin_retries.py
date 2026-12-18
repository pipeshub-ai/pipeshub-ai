"""The Exchange admin calls retry a throttle themselves: the team Outlook policy has no retries of its own."""
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.connectors.sources.microsoft.common import exchange_admin
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.sources.client.http.http_resilient_transport import ResilientHTTPTransport
from app.sources.client.resilience import ResiliencePolicy
from tests.support.log_capture import assert_not_logged, logged_line

_TOKEN = "exchange-admin-secret-token-7f3a"


class _Credential:
    async def get_token(self, *_scopes: str) -> SimpleNamespace:
        return SimpleNamespace(token=_TOKEN)


@pytest.mark.asyncio
async def test_throttled_cmdlet_is_retried_on_the_connectors_policy(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    answers = [429, 429, 200]
    sent: list[str] = []

    async def vendor(_self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        status = answers.pop(0)
        return httpx.Response(status, headers={"Retry-After": "0"}, json={"value": [{"Name": "x"}]}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", vendor)
    seen: list[ResiliencePolicy] = []

    def client(*, resilience: ResiliencePolicy, **kwargs: object) -> httpx.AsyncClient:
        seen.append(resilience)
        return httpx.AsyncClient(transport=ResilientHTTPTransport(resilience), **kwargs)

    monkeypatch.setattr(exchange_admin, "guarded_async_client", client)
    policy = ResiliencePolicy.from_config(OutlookConnector._connector_metadata["resilienceConfig"], logger=logging.getLogger("t"))
    assert policy is not None and policy.max_retries == 0
    policy.base_delay = policy.max_delay = 0.0

    caplog.set_level(logging.WARNING, logger="t")
    rows = await exchange_admin.ExchangeAdminClient(_Credential(), "directory-1", policy)._invoke("Get-Mailbox")

    assert rows == [{"Name": "x"}]
    assert sent == ["POST"] * 3
    for attempt in ("attempt 1/", "attempt 2/"):
        logged_line(caplog.records, logging.WARNING, "HTTP 429", attempt, "retrying")
    assert len(caplog.records) == 2, [r.getMessage() for r in caplog.records]
    assert_not_logged(caplog.records, _TOKEN)
    assert seen[0].max_retries == 3
    # Same gate as every other call of the connector: a throttle here holds them back too.
    policy.max_delay = 10.0
    seen[0].pause(5)
    assert policy._gate_is_closed()
    assert policy.max_retries == 0
