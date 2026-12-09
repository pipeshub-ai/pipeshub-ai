"""Tests for BaseServiceClient backpressure handling (429 + Retry-After).

Regression coverage for defect 1.4 in the adaptive-concurrency plan: a
saturated-but-healthy downstream service signalling backpressure must never
be treated as a failure, so it can never open the circuit breaker.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import TYPE_CHECKING, NoReturn
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services.base_client import (
    BaseServiceClient,
    CircuitState,
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.messaging.backpressure import BackpressureCoordinator
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    set_default_downstream_feedback,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


class _ConcreteClient(BaseServiceClient):
    def __init__(self, **kwargs) -> None:
        super().__init__(
            service_url="http://fake:9000",
            service_name="FakeService",
            **kwargs,
        )


def _make_response(status: int, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    content = json.dumps(body or {}).encode()
    return httpx.Response(status, content=content, headers=headers or {})


@contextmanager
def _fake_http_client(client: BaseServiceClient, request_impl):
    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
    mock_httpx.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.request = request_impl
    with patch.object(client, "_make_client", return_value=mock_httpx):
        yield mock_httpx


@pytest.mark.asyncio
async def test_backpressure_retries_then_succeeds_without_touching_breaker() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0, max_backpressure_attempts=5)

    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            return _make_response(429, headers={"Retry-After": "0.001"})
        return _make_response(200, {"ok": True})

    with _fake_http_client(client, _fake_request):
        response = await client._post_json("/test", {"key": "value"})

    assert response.status_code == 200
    assert call_count == 3
    # Backpressure retries must never count as failures or successes.
    assert client.circuit_breaker._state == CircuitState.CLOSED
    assert client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_repeated_backpressure_leaves_circuit_closed_when_exhausted() -> None:
    """The regression test for defect 1.4: repeated 429 backpressure
    responses must leave circuit_breaker.is_open False, even after the
    backpressure attempt budget is exhausted."""
    client = _ConcreteClient(max_retries=3, retry_delay=0.0, max_backpressure_attempts=3)

    async def _always_backpressured(method, url, **kwargs):
        return _make_response(429, headers={"Retry-After": "0.001"})

    with _fake_http_client(client, _always_backpressured), pytest.raises(ServiceBackpressureError) as exc_info:
        await client._post_json("/test", {})

    assert client.circuit_breaker.is_open is False
    assert client.circuit_breaker._state == CircuitState.CLOSED
    assert client.circuit_breaker._consecutive_failures == 0
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == pytest.approx(0.001)


@pytest.mark.asyncio
async def test_backpressure_honours_retry_after_header() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0, max_backpressure_attempts=5)

    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _make_response(429, headers={"Retry-After": "7"})
        return _make_response(200, {"ok": True})

    with _fake_http_client(client, _fake_request):
        with patch("app.services.base_client.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            response = await client._post_json("/test", {})

    assert response.status_code == 200
    mock_sleep.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_backpressure_wait_is_capped_for_huge_retry_after() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0, max_backpressure_attempts=5)

    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _make_response(429, headers={"Retry-After": "9999"})
        return _make_response(200, {"ok": True})

    with _fake_http_client(client, _fake_request):
        with patch("app.services.base_client.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await client._post_json("/test", {})

    from app.services.base_client import DEFAULT_BACKPRESSURE_WAIT_CAP

    mock_sleep.assert_awaited_once_with(DEFAULT_BACKPRESSURE_WAIT_CAP)


@pytest.mark.asyncio
async def test_bare_429_without_retry_after_uses_ordinary_transient_path() -> None:
    """A 429 with no Retry-After header is not a backpressure signal — it
    still counts against max_retries like any other transient status, but a
    service that only answered 429 is busy, not failing, so it never opens the
    circuit breaker."""
    client = _ConcreteClient(
        max_retries=1, retry_delay=0.0, circuit_breaker_threshold=1
    )

    async def _bare_429(method, url, **kwargs):
        return _make_response(429)

    from app.services.base_client import ServiceCallError

    with _fake_http_client(client, _bare_429), pytest.raises(ServiceCallError) as exc_info:
        await client._post_json("/test", {})

    assert exc_info.value.status_code == 429
    assert client.circuit_breaker.is_open is False


@pytest.mark.asyncio
async def test_backpressure_attempts_independent_of_max_retries() -> None:
    """Backpressure must be retried on its own budget, not max_retries — a
    single-retry client must still survive several backpressure rounds."""
    client = _ConcreteClient(max_retries=1, retry_delay=0.0, max_backpressure_attempts=10)

    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 5:
            return _make_response(429, headers={"Retry-After": "0.001"})
        return _make_response(200, {"ok": True})

    with _fake_http_client(client, _fake_request):
        response = await client._post_json("/test", {})

    assert response.status_code == 200
    assert call_count == 5
    assert client.circuit_breaker._state == CircuitState.CLOSED


class TestBackpressureCoordinatorSignal:
    """A 429 + Retry-After must reach the shared BackpressureCoordinator
    (if one is configured) so a consumer sharing it can pause reading more
    messages off the event bus, independent of this client's own retry."""

    @pytest.mark.asyncio
    async def test_signals_coordinator_on_429_with_retry_after(self) -> None:
        coordinator = BackpressureCoordinator()
        client = _ConcreteClient(
            max_retries=2, retry_delay=0.0, max_backpressure_attempts=5,
            backpressure_coordinator=coordinator,
        )

        call_count = 0

        async def _fake_request(method, url, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _make_response(429, headers={"Retry-After": "7"})
            return _make_response(200, {"ok": True})

        with _fake_http_client(client, _fake_request):
            with patch("app.services.base_client.asyncio.sleep", new_callable=AsyncMock):
                await client._post_json("/test", {})

        assert coordinator.is_paused() is True
        assert coordinator.pause_remaining() == pytest.approx(7.0, abs=0.5)
        assert coordinator.paused_services == frozenset({"FakeService"})

    @pytest.mark.asyncio
    async def test_no_coordinator_configured_is_a_noop(self) -> None:
        """Default construction (no coordinator) must behave exactly as
        before — signalling is purely additive."""
        client = _ConcreteClient(max_retries=2, retry_delay=0.0, max_backpressure_attempts=5)
        assert client._backpressure_coordinator is None

        async def _fake_request(method, url, **kwargs):
            return _make_response(200, {"ok": True})

        with _fake_http_client(client, _fake_request):
            response = await client._post_json("/test", {})

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_bare_429_without_retry_after_does_not_signal(self) -> None:
        coordinator = BackpressureCoordinator()
        client = _ConcreteClient(
            max_retries=1, retry_delay=0.0, circuit_breaker_threshold=1,
            backpressure_coordinator=coordinator,
        )

        async def _bare_429(method, url, **kwargs):
            return _make_response(429)

        from app.services.base_client import ServiceCallError

        with _fake_http_client(client, _bare_429), pytest.raises(ServiceCallError):
            await client._post_json("/test", {})

        assert coordinator.is_paused() is False


class TestRetryBudget:
    """A retry only makes sense if it can finish inside the caller's budget;
    one that cannot just ties up the downstream service until the record
    above it is cancelled."""

    @pytest.mark.asyncio
    async def test_no_retry_when_another_attempt_cannot_fit(self) -> None:
        client = _ConcreteClient(read_timeout=100.0, max_retries=3, retry_delay=0.0)
        calls = 0

        async def _fail(method, url, **kwargs) -> NoReturn:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("refused")

        with _fake_http_client(client, _fail):
            with pytest.raises(ServiceUnavailableError):
                await client._request_with_retry(
                    "POST", "http://fake:9000/x", operation="parse", budget_seconds=50.0,
                )
        assert calls == 1

    @pytest.mark.asyncio
    async def test_retries_continue_while_the_budget_allows(self) -> None:
        client = _ConcreteClient(read_timeout=10.0, max_retries=3, retry_delay=0.0)
        calls = 0

        async def _fail(method, url, **kwargs) -> NoReturn:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("refused")

        with _fake_http_client(client, _fail):
            with pytest.raises(ServiceUnavailableError):
                await client._request_with_retry(
                    "POST", "http://fake:9000/x", operation="parse", budget_seconds=1000.0,
                )
        assert calls == 3

    @pytest.mark.asyncio
    async def test_no_budget_keeps_the_old_behaviour(self) -> None:
        client = _ConcreteClient(read_timeout=100.0, max_retries=3, retry_delay=0.0)
        calls = 0

        async def _fail(method, url, **kwargs) -> NoReturn:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("refused")

        with _fake_http_client(client, _fail):
            with pytest.raises(ServiceUnavailableError):
                await client._request_with_retry("POST", "http://fake:9000/x", operation="parse")
        assert calls == 3


class TestRetryBudgetAndBackpressure:
    @pytest.mark.asyncio
    async def test_a_429_near_the_deadline_raises_instead_of_sleeping_past_it(self) -> None:
        client = _ConcreteClient(read_timeout=100.0, max_retries=2, retry_delay=0.0)
        calls = 0

        async def _throttle(method, url, **kwargs) -> httpx.Response:
            nonlocal calls
            calls += 1
            return _make_response(429, headers={"Retry-After": "5"})

        with _fake_http_client(client, _throttle):
            with pytest.raises(ServiceBackpressureError):
                await client._request_with_retry(
                    "POST", "http://fake:9000/x", operation="parse", budget_seconds=50.0,
                )
        assert calls == 1

    @pytest.mark.asyncio
    async def test_a_429_with_budget_to_spare_still_waits_it_out(self) -> None:
        client = _ConcreteClient(read_timeout=1.0, max_retries=2, retry_delay=0.0)
        calls = 0

        async def _throttle_once(method, url, **kwargs) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _make_response(429, headers={"Retry-After": "0.001"})
            return _make_response(200, {"ok": True})

        with _fake_http_client(client, _throttle_once):
            response = await client._request_with_retry(
                "POST", "http://fake:9000/x", operation="parse", budget_seconds=1000.0,
            )
        assert response.status_code == 200
        assert calls == 2


class TestDownstreamFeedbackReports:
    @pytest.fixture
    def feedback(self) -> Iterator[DownstreamFeedback]:
        fb = DownstreamFeedback()
        set_default_downstream_feedback(fb)
        yield fb
        set_default_downstream_feedback(None)

    @pytest.mark.asyncio
    async def test_a_timeout_is_reported_per_attempt_and_unavailable_once(self, feedback) -> None:
        client = _ConcreteClient(read_timeout=10.0, max_retries=2, retry_delay=0.0)

        async def _timeout(method, url, **kwargs) -> NoReturn:
            raise httpx.ReadTimeout("slow")

        with _fake_http_client(client, _timeout):
            with pytest.raises(ServiceUnavailableError):
                await client._request_with_retry("POST", "http://fake:9000/x", operation="parse")
        window = feedback.drain()
        assert window.timeouts == {"FakeService": 2}
        assert window.unavailable == {"FakeService": 1}

    @pytest.mark.asyncio
    async def test_a_refused_connection_is_not_a_timeout(self, feedback) -> None:
        client = _ConcreteClient(read_timeout=10.0, max_retries=2, retry_delay=0.0)

        async def _refuse(method, url, **kwargs) -> NoReturn:
            raise httpx.ConnectError("refused")

        with _fake_http_client(client, _refuse):
            with pytest.raises(ServiceUnavailableError):
                await client._request_with_retry("POST", "http://fake:9000/x", operation="parse")
        window = feedback.drain()
        assert window.timeouts == {}
        assert window.unavailable == {"FakeService": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [8, 12, 26])
async def test_exhausted_429_without_retry_after_never_opens_the_breaker(calls: int) -> None:
    """A 429 with no Retry-After is retried as a transient status; when the retries run out the call fails, but a service that
    only said "busy" must not trip the circuit breaker (default retry settings, more calls than the failure threshold)."""
    client = _ConcreteClient()

    async def _fake_request(method, url, **kwargs) -> httpx.Response:
        return _make_response(429)

    with _fake_http_client(client, _fake_request), patch("app.services.base_client.asyncio.sleep", new=AsyncMock()):
        for _ in range(calls):
            with pytest.raises(ServiceCallError) as ei:
                await client._post_json("/test", {"key": "value"})
            assert ei.value.status_code == 429  # never ServiceUnavailableError("circuit breaker is open")
    assert client.circuit_breaker._state == CircuitState.CLOSED
    assert client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_exhausted_5xx_still_opens_the_breaker() -> None:
    client = _ConcreteClient()

    async def _fake_request(method, url, **kwargs) -> httpx.Response:
        return _make_response(503)

    with _fake_http_client(client, _fake_request), patch("app.services.base_client.asyncio.sleep", new=AsyncMock()):
        for _ in range(client.circuit_breaker.failure_threshold):
            with pytest.raises(ServiceCallError):
                await client._post_json("/test", {"key": "value"})
    assert client.circuit_breaker._state == CircuitState.OPEN
