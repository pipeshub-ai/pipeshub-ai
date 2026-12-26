"""Unit tests for app.sources.client.http.http_resilient_transport."""

import asyncio
import logging
from contextlib import ExitStack
from unittest.mock import patch

import httpx
import pytest

from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
)
from app.sources.client.http.http_resilient_transport import ResilientHTTPTransport
from app.sources.client.resilience import ResiliencePolicy
from app.sources.client.vendor_limits import Limit, VendorLimits, limit_request
from tests.support.log_capture import logged_line
from tests.support.loop_clock import virtual_loop_time

URL = "https://api.notion.com/v1/users/me"


def _policy(**kwargs) -> ResiliencePolicy:
    kwargs.setdefault("rate_limit", 1000)
    kwargs.setdefault("max_retries", 3)
    kwargs.setdefault("base_delay", 0.0)
    kwargs.setdefault("max_delay", 10.0)
    return ResiliencePolicy(**kwargs)


def _response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, json={})


class _RecordingTransport(ResilientHTTPTransport):
    """Replaces the real network send with a scripted list of outcomes."""

    def __init__(self, policy: ResiliencePolicy, outcomes: list) -> None:
        super().__init__(policy)
        self._outcomes = list(outcomes)
        # Attempts beyond the scripted list repeat the last outcome; without
        # seeding this, an extra attempt raises AttributeError instead.
        self._outcomes_last = self._outcomes[-1] if self._outcomes else _response(200)
        self.attempts = 0
        self.closed: list[httpx.Response] = []
        # Holds references, not ids: a script may hand back the same response on
        # several attempts ([resp] * 3 repeats one object), and re-wrapping it
        # would nest the trackers so one close recorded several entries.
        self._wrapped: list[httpx.Response] = []

    async def _send(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        outcome = self._outcomes.pop(0) if self._outcomes else self._outcomes_last
        self._outcomes_last = outcome
        if isinstance(outcome, Exception):
            raise outcome
        if any(seen is outcome for seen in self._wrapped):
            return outcome

        self._wrapped.append(outcome)
        original_aclose = outcome.aclose

        async def tracking_aclose() -> None:
            self.closed.append(outcome)
            await original_aclose()

        outcome.aclose = tracking_aclose  # type: ignore[method-assign]
        return outcome


@pytest.fixture
def transport_factory():
    """Scripted stand-in for the real network send.

    A test may build more than once (see
    `test_does_not_retry_success_or_client_error`), and `patch.object` captures
    whatever is installed at `start()` — so the second patcher's "original" is
    the first patcher's stub. Unwinding in call order therefore restores a stub
    onto the class and leaks it into every later test in the session, where it
    answers every async request with `200 {}`. `ExitStack` unwinds in reverse,
    and does so even if a stop raises.
    """
    original = httpx.AsyncHTTPTransport.handle_async_request

    with ExitStack() as stack:

        def build(policy: ResiliencePolicy, outcomes: list) -> _RecordingTransport:
            transport = _RecordingTransport(policy, outcomes)
            stack.enter_context(
                patch.object(
                    httpx.AsyncHTTPTransport, "handle_async_request", transport._send
                )
            )
            return transport

        yield build

    assert httpx.AsyncHTTPTransport.handle_async_request is original, (
        "transport_factory left httpx.AsyncHTTPTransport patched; every later "
        "async request in this session would be answered by a _RecordingTransport"
    )


async def _run(transport: ResilientHTTPTransport) -> httpx.Response:
    return await transport.handle_async_request(httpx.Request("GET", URL))


class TestRetryOnStatus:
    @pytest.mark.asyncio
    async def test_retries_429_then_succeeds(self, transport_factory):
        transport = transport_factory(_policy(), [_response(429), _response(200)])
        response = await _run(transport)
        assert response.status_code == 200
        assert transport.attempts == 2

    @pytest.mark.asyncio
    async def test_retries_5xx(self, transport_factory):
        transport = transport_factory(_policy(), [_response(503), _response(200)])
        assert (await _run(transport)).status_code == 200
        assert transport.attempts == 2

    @pytest.mark.asyncio
    async def test_retries_529_service_overload(self, transport_factory):
        """Notion returns 529 (service_overload) and documents the same backoff
        treatment as 429; it is not a standard status, so it is easy to miss."""
        transport = transport_factory(_policy(), [_response(529), _response(200)])
        assert (await _run(transport)).status_code == 200
        assert transport.attempts == 2

    @pytest.mark.asyncio
    async def test_does_not_retry_success_or_client_error(self, transport_factory):
        for status in (200, 404):
            transport = transport_factory(_policy(), [_response(status)])
            assert (await _run(transport)).status_code == status
            assert transport.attempts == 1

    @pytest.mark.asyncio
    async def test_returns_last_response_when_retries_exhausted(self, transport_factory):
        policy = _policy(max_retries=2)
        # Distinct objects, so the assertion can pin *which* responses were closed
        # rather than only how many.
        first, second, final = _response(429), _response(429), _response(429)
        transport = transport_factory(policy, [first, second, final])

        response = await _run(transport)

        assert response is final
        assert response.status_code == 429
        assert transport.attempts == 3  # max_retries + 1
        # Every retried response is closed; the one handed back stays open so the
        # caller can still read its body.
        assert transport.closed == [first, second]

    @pytest.mark.asyncio
    async def test_a_throttle_that_outlasts_the_retries_is_reported_once(self, transport_factory) -> None:
        policy = _policy(max_retries=1)
        outlasted: list[int] = []
        policy.on_throttle_outlasted = lambda: outlasted.append(1)
        transport = transport_factory(policy, [_response(429), _response(429)])
        assert (await _run(transport)).status_code == 429
        assert outlasted == [1]

    @pytest.mark.asyncio
    async def test_a_throttle_that_clears_or_an_outage_is_not_reported(self, transport_factory) -> None:
        for outcomes in ([_response(429), _response(200)], [_response(503), _response(503)]):
            policy = _policy(max_retries=1)
            outlasted: list[int] = []
            policy.on_throttle_outlasted = lambda outlasted=outlasted: outlasted.append(1)
            await _run(transport_factory(policy, outcomes))
            assert outlasted == []

    @pytest.mark.asyncio
    async def test_closes_response_before_retrying(self, transport_factory):
        """An unread response holds a pooled connection; leaking one per retry
        eventually exhausts the pool."""
        transport = transport_factory(_policy(), [_response(429), _response(200)])
        await _run(transport)
        assert len(transport.closed) == 1

    @pytest.mark.asyncio
    async def test_failing_aclose_does_not_cost_the_retry(self, transport_factory):
        """A close that itself fails used to escape as the caller's exception,
        turning a retryable 429 into a hard failure."""
        throttled = _response(429)

        async def bad_aclose() -> None:
            raise RuntimeError("connection already gone")

        throttled.aclose = bad_aclose  # type: ignore[method-assign]
        transport = transport_factory(_policy(), [throttled, _response(200)])

        response = await _run(transport)
        assert response.status_code == 200
        assert transport.attempts == 2


class TestRetryAfter:
    @pytest.mark.asyncio
    async def test_honors_retry_after(self, transport_factory):
        policy = _policy(max_delay=10.0)
        transport = transport_factory(
            policy, [_response(429, {"Retry-After": "2"}), _response(200)]
        )
        with patch("asyncio.sleep") as sleep:
            await _run(transport)
        assert sleep.await_args_list[0].args[0] == 2.0

    @pytest.mark.asyncio
    async def test_caps_retry_after_at_max_delay(self, transport_factory):
        policy = _policy(max_delay=5.0)
        transport = transport_factory(
            policy, [_response(429, {"Retry-After": "3600"}), _response(200)]
        )
        with patch("asyncio.sleep") as sleep:
            await _run(transport)
        assert sleep.await_args_list[0].args[0] == 5.0

    @pytest.mark.asyncio
    async def test_arms_the_gate_so_other_requests_wait(self, transport_factory):
        """A 429 pauses the whole connector, not just the retrying coroutine."""
        policy = _policy(max_delay=10.0)
        transport = transport_factory(
            policy, [_response(429, {"Retry-After": "2"}), _response(200)]
        )
        loop = asyncio.get_running_loop()
        gate_while_backing_off = []

        async def observe(_delay: float) -> None:
            gate_while_backing_off.append(policy._resume_at - loop.time())

        with patch("asyncio.sleep", observe):
            await _run(transport)

        # Gate deadline was ~2s out at the moment the retry backed off, so any
        # other request on this connector would have parked instead of firing.
        assert gate_while_backing_off[0] == pytest.approx(2.0, abs=0.5)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_retries", [0, 1])
    @pytest.mark.parametrize(("status", "everybody_waits"), [(429, False), (503, True)])
    async def test_a_429_for_a_requests_own_limits_leaves_the_gate_open(
        self, transport_factory, monkeypatch, status: int, everybody_waits: bool, max_retries: int
    ) -> None:
        """One mailbox's or user's limit is used up, not the connector's. An outage is everybody's."""
        virtual_loop_time(monkeypatch)
        policy = _policy(max_retries=max_retries)
        transport = transport_factory(policy, [_response(status, {"Retry-After": "2"}), _response(200)])
        request = httpx.Request("GET", URL)
        limit_request(request, VendorLimits("mailbox", [Limit(guess=4)]))

        await transport.handle_async_request(request)

        assert transport.attempts == max_retries + 1
        assert (policy._resume_at > 0) is everybody_waits

    @pytest.mark.asyncio
    async def test_a_429_without_a_wait_is_not_waited_for_past_the_deadline(self, transport_factory, monkeypatch) -> None:
        virtual_loop_time(monkeypatch)
        policy = _policy(max_retries=20, base_delay=50.0, max_delay=50.0)
        monkeypatch.setattr(policy, "backoff", lambda *_: 50.0)
        transport = transport_factory(policy, [_response(429) for _ in range(21)])
        request, loop = httpx.Request("GET", URL), asyncio.get_running_loop()
        limit_request(request, VendorLimits("mailbox", [Limit(guess=4)]))
        started = loop.time()

        response = await transport.handle_async_request(request)

        assert response.status_code == 429
        assert loop.time() - started <= 61

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("says", "status", "waited"), [("50", 200, 50), ("90", 429, 0)])
    async def test_a_429_for_longer_than_a_request_may_wait_is_passed_on_at_once(
        self, transport_factory, monkeypatch, says: str, status: int, waited: int
    ) -> None:
        virtual_loop_time(monkeypatch)
        transport = transport_factory(_policy(max_delay=60.0), [_response(429, {"Retry-After": says}), _response(200)])
        request, loop = httpx.Request("GET", URL), asyncio.get_running_loop()
        limit_request(request, VendorLimits("mailbox", [Limit(guess=4)]))
        started = loop.time()

        response = await transport.handle_async_request(request)

        assert response.status_code == status
        assert loop.time() - started == pytest.approx(waited, abs=1)

    @pytest.mark.asyncio
    async def test_the_retry_after_wait_is_the_runs_backoff_wait(self, transport_factory) -> None:
        policy = _policy(max_delay=10.0)  # base_delay=0: no jitter on top of Retry-After
        transport = transport_factory(
            policy, [_response(429, {"Retry-After": "0.05"}), _response(200)]
        )
        stats = SyncRunStats()
        token = bind_run_stats(stats)
        try:
            assert (await _run(transport)).status_code == 200
        finally:
            reset_run_stats(token)
        assert transport.attempts == 2
        assert stats.backoff_wait_s == pytest.approx(0.05)


class TestNetworkErrors:
    @pytest.mark.asyncio
    async def test_retries_then_succeeds(self, transport_factory):
        transport = transport_factory(
            _policy(), [httpx.ConnectError("boom"), _response(200)]
        )
        assert (await _run(transport)).status_code == 200
        assert transport.attempts == 2

    @pytest.mark.asyncio
    async def test_reraises_after_exhausting_retries(self, transport_factory):
        policy = _policy(max_retries=2)
        transport = transport_factory(policy, [httpx.ReadError("boom")] * 3)
        with pytest.raises(httpx.ReadError):
            await _run(transport)
        assert transport.attempts == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_retries", "level"),
        [(0, logging.WARNING), (2, logging.ERROR)],
        ids=["caller-owns-the-retries", "own-retries-exhausted"],
    )
    async def test_final_failure_level_follows_who_owns_the_retries(
        self, transport_factory, caplog, max_retries: int, level: int
    ) -> None:
        attempts = max_retries + 1
        transport = transport_factory(_policy(max_retries=max_retries), [httpx.ReadError("boom")] * attempts)
        with caplog.at_level(logging.WARNING), pytest.raises(httpx.ReadError):
            await _run(transport)
        assert transport.attempts == attempts
        line = logged_line(caplog.records, level, f"failed after {attempts} attempts", "ReadError")
        assert line.getMessage() == f"GET {URL} failed after {attempts} attempts: ReadError"


class TestRateLimiting:
    @pytest.mark.asyncio
    async def test_limiter_charged_once_per_http_attempt(self, transport_factory):
        """Retries are real requests against the upstream budget, so each one
        takes a token; exempting them would exceed the configured send rate."""
        policy = _policy(max_retries=3)
        transport = transport_factory(
            policy, [_response(429), _response(429), _response(200)]
        )
        acquisitions = 0
        original = policy.acquire

        async def counting_acquire() -> None:
            nonlocal acquisitions
            acquisitions += 1
            await original()

        with patch.object(policy, "acquire", counting_acquire), patch("asyncio.sleep"):
            await _run(transport)

        assert transport.attempts == 3
        assert acquisitions == transport.attempts

    @pytest.mark.asyncio
    async def test_no_retries_configured_passes_response_straight_through(
        self, transport_factory
    ):
        transport = transport_factory(_policy(max_retries=0), [_response(429)])
        assert (await _run(transport)).status_code == 429
        assert transport.attempts == 1


class TestRetryLogRedaction:
    @pytest.mark.asyncio
    async def test_retry_warning_does_not_log_query_credentials(self, transport_factory, caplog):
        transport = transport_factory(_policy(), [_response(503), _response(200)])
        with caplog.at_level(logging.WARNING):
            await transport.handle_async_request(
                httpx.Request("GET", "https://api.example.com/v1/x?key=fake-api-key&page=2")
            )
        assert "retrying" in caplog.text
        assert "fake-api-key" not in caplog.text
        assert "page=2" in caplog.text
