
"""Tests for BaseServiceClient shared retry / timeout logic."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest

from app.config.constants.service import TokenScopes
from app.services.base_client import (
    BaseServiceClient,
    CircuitBreaker,
    CircuitState,
    ServiceAuthRefusedError,
    ServiceCallError,
    ServiceUnavailableError,
)
from tests.support.log_capture import assert_not_logged, failure_line
from tests.support.service_tokens import SecretsConfig

SEED = "seed-7f3a91"  # stands in for a URL or a header value an httpx error can quote
_RealAsyncClient = httpx.AsyncClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _ConcreteClient(BaseServiceClient):
    def __init__(self, **kwargs) -> None:
        super().__init__(
            service_url="http://fake:9000",
            service_name="FakeService",
            **kwargs,
        )


def _make_response(status: int, body: dict | None = None) -> httpx.Response:
    content = json.dumps(body or {}).encode()
    return httpx.Response(status, content=content)


# ---------------------------------------------------------------------------
# Retry logic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_retries_on_503() -> None:
    client = _ConcreteClient(max_retries=3, retry_delay=0.0)

    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            return _make_response(503)
        return _make_response(200, {"ok": True})

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = _fake_request
        mock_make_client.return_value = mock_httpx

        response = await client._post_json("/test", {"key": "value"})

    assert response.status_code == 200
    assert call_count == 3


@pytest.mark.asyncio
async def test_request_retries_on_500() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = AsyncMock(
            side_effect=[_make_response(500), _make_response(200)]
        )
        mock_make_client.return_value = mock_httpx

        response = await client._post_json("/test", {})

    assert response.status_code == 200
    assert mock_httpx.request.await_count == 2


@pytest.mark.asyncio
async def test_request_raises_service_unavailable_on_exhausted_retries() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = AsyncMock(
            side_effect=httpx.ConnectError("Connection refused")
        )
        mock_make_client.return_value = mock_httpx

        with pytest.raises(ServiceUnavailableError):
            await client._post_json("/test", {})


@pytest.mark.asyncio
async def test_request_raises_service_call_error_on_persistent_5xx() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = AsyncMock(return_value=_make_response(503))
        mock_make_client.return_value = mock_httpx

        with pytest.raises(ServiceCallError) as exc_info:
            await client._post_json("/test", {})

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_request_includes_error_message_from_5xx_body() -> None:
    """Final 5xx ServiceCallError must include remote error.message for UI reason."""
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)
    body = {
        "success": False,
        "error": {
            "code": "PARSE_FAILED",
            "message": (
                "Failed to convert SVG to PNG: "
                "SVG conversion dependency missing: cairosvg is not installed"
            ),
        },
    }

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = AsyncMock(return_value=_make_response(500, body))
        mock_make_client.return_value = mock_httpx

        with pytest.raises(ServiceCallError) as exc_info:
            await client._post_json("/test", {})

    assert exc_info.value.status_code == 500
    assert "cairosvg is not installed" in str(exc_info.value)
    assert exc_info.value.details.get("error_message", "").find("cairosvg") >= 0


@pytest.mark.asyncio
async def test_request_does_not_retry_on_4xx() -> None:
    """Client errors (4xx) should not be retried."""
    client = _ConcreteClient(max_retries=3, retry_delay=0.0)
    call_count = 0

    async def _fake_request(method, url, **kwargs):
        nonlocal call_count
        call_count += 1
        return _make_response(422, {"detail": "validation error"})

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = _fake_request
        mock_make_client.return_value = mock_httpx

        response = await client._post_json("/test", {})

    assert response.status_code == 422
    assert call_count == 1  # Only one attempt — 422 is not in TRANSIENT_STATUS_CODES


def test_circuit_breaker_allows_only_one_half_open_probe() -> None:
    breaker = CircuitBreaker(
        "test",
        failure_threshold=1,
        cooldown_seconds=10,
    )

    with patch("app.services.base_client.time.monotonic", return_value=0):
        breaker.record_failure()
        assert breaker.is_open is True
        assert breaker.should_attempt_probe() is False

    with patch("app.services.base_client.time.monotonic", return_value=11):
        assert breaker.is_open is False
        assert breaker.should_attempt_probe() is True
        assert breaker._state == CircuitState.HALF_OPEN
        assert breaker.is_open is True
        # Another caller must not claim a second probe slot concurrently.
        assert breaker.should_attempt_probe() is False

    breaker.record_success()
    with patch("app.services.base_client.time.monotonic", return_value=22):
        assert breaker.is_open is False


@pytest.mark.asyncio
async def test_recovery_probe_uses_health_check_not_real_request() -> None:
    """After cooldown, recovery should be probed via health_check(), not by
    capping the real workload request at cooldown_seconds (a real parse can
    legitimately take minutes)."""
    client = _ConcreteClient(
        max_retries=3,
        retry_delay=0,
        circuit_breaker_threshold=1,
        circuit_breaker_cooldown=0.01,
    )
    client.circuit_breaker.record_failure()
    await asyncio.sleep(0.02)

    with patch.object(client, "health_check", AsyncMock(return_value=True)) as mock_health:
        with patch.object(client, "_make_client") as mock_make_client:
            mock_httpx = AsyncMock()
            mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
            mock_httpx.__aexit__ = AsyncMock(return_value=False)
            mock_httpx.request = AsyncMock(return_value=_make_response(200))
            mock_make_client.return_value = mock_httpx

            response = await client._post_json("/test", {})

    mock_health.assert_awaited_once()
    assert response.status_code == 200
    assert client.circuit_breaker._state == CircuitState.CLOSED
    # The real request was not capped at cooldown_seconds via wait_for.
    mock_httpx.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_probe_longer_than_cooldown_still_closes_circuit() -> None:
    """health_check() taking longer than cooldown_seconds (e.g. a slow but
    healthy service) must not be treated as a second cooldown window
    elapsing, and the probe must not be cut short — the circuit should
    still close once the slow-but-successful probe reports back."""
    client = _ConcreteClient(
        max_retries=3,
        retry_delay=0,
        circuit_breaker_threshold=1,
        circuit_breaker_cooldown=0.01,
    )
    client.circuit_breaker.record_failure()
    await asyncio.sleep(0.02)

    async def slow_health_check() -> bool:
        # Deliberately longer than cooldown_seconds (0.01s) and longer than
        # a naive "cap the probe at cooldown_seconds" implementation would
        # allow.
        await asyncio.sleep(0.05)
        return True

    with patch.object(client, "health_check", slow_health_check):
        with patch.object(client, "_make_client") as mock_make_client:
            mock_httpx = AsyncMock()
            mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
            mock_httpx.__aexit__ = AsyncMock(return_value=False)
            mock_httpx.request = AsyncMock(return_value=_make_response(200))
            mock_make_client.return_value = mock_httpx

            response = await client._post_json("/test", {})

    assert response.status_code == 200
    assert client.circuit_breaker._state == CircuitState.CLOSED
    mock_httpx.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_health_check_probe_reopens_circuit_without_real_request() -> None:
    client = _ConcreteClient(
        max_retries=3,
        retry_delay=0,
        circuit_breaker_threshold=1,
        circuit_breaker_cooldown=0.01,
    )
    client.circuit_breaker.record_failure()
    await asyncio.sleep(0.02)

    with patch.object(client, "health_check", AsyncMock(return_value=False)):
        with patch.object(client, "_make_client") as mock_make_client:
            mock_httpx = AsyncMock()
            mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
            mock_httpx.__aexit__ = AsyncMock(return_value=False)
            mock_httpx.request = AsyncMock(return_value=_make_response(200))
            mock_make_client.return_value = mock_httpx

            with pytest.raises(ServiceUnavailableError):
                await client._post_json("/test", {})

    mock_httpx.request.assert_not_awaited()
    assert client.circuit_breaker._state == CircuitState.OPEN


@pytest.mark.asyncio
async def test_client_side_request_error_bypasses_circuit_breaker() -> None:
    """InvalidURL/UnsupportedProtocol etc. are client bugs, not service
    outages — they must not open the circuit breaker or be retried."""
    client = _ConcreteClient(max_retries=3, retry_delay=0.0)

    async def _fake_request(method, url, **kwargs):
        raise httpx.UnsupportedProtocol("no protocol")

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = _fake_request
        mock_make_client.return_value = mock_httpx

        with pytest.raises(ServiceCallError):
            await client._post_json("/test", {})

    assert client.circuit_breaker._state == CircuitState.CLOSED
    assert client.circuit_breaker._consecutive_failures == 0


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_returns_true_for_200() -> None:
    client = _ConcreteClient()

    with patch("httpx.AsyncClient") as mock_cls:
        mock_instance = AsyncMock()
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=False)
        mock_instance.get = AsyncMock(return_value=httpx.Response(200, json={"status": "ok"}))
        mock_cls.return_value = mock_instance

        result = await client.health_check()

    assert result is True


@pytest.mark.asyncio
async def test_health_check_returns_false_for_connection_error() -> None:
    client = _ConcreteClient()

    with patch("httpx.AsyncClient") as mock_cls:
        mock_instance = AsyncMock()
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=False)
        mock_instance.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
        mock_cls.return_value = mock_instance

        result = await client.health_check()

    assert result is False


@pytest.mark.asyncio
async def test_a_refused_health_check_is_a_warning_without_text(caplog: pytest.LogCaptureFixture) -> None:
    """The breaker's recovery probe for every subclass that keeps it (Docling, parsing, extraction)."""
    client = _ConcreteClient()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {SEED}", request=request)

    transport = httpx.MockTransport(refuse)
    caplog.set_level(logging.DEBUG)
    with patch("httpx.AsyncClient", lambda **k: _RealAsyncClient(transport=transport, **k)):
        assert await client.health_check() is False

    fields = failure_line(caplog.records, "service.health_check_failed", "unavailable", logging.WARNING, SEED,
                          handler="health_check")
    assert fields["upstream"] == "FakeService"


# ---------------------------------------------------------------------------
# A request error the client does not retry
# ---------------------------------------------------------------------------

def _raising_client(exc: httpx.RequestError) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        exc.request = request
        raise exc

    return _RealAsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "level", "error_class"),
    [
        (httpx.ReadError(f"connection reset {SEED}"), logging.WARNING, "unavailable"),
        (httpx.RemoteProtocolError(f"peer closed connection {SEED}"), logging.WARNING, "unavailable"),
        (httpx.UnsupportedProtocol(f"no scheme in {SEED}"), logging.ERROR, "internal"),
        (httpx.LocalProtocolError(f"illegal header value {SEED}"), logging.ERROR, "internal"),
        (httpx.DecodingError(f"bad gzip {SEED}"), logging.ERROR, "internal"),
        (httpx.CloseError(f"close failed {SEED}"), logging.ERROR, "internal"),
        (httpx.ProxyError(f"proxy refused {SEED}"), logging.ERROR, "internal"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else None,
)
async def test_a_request_error_that_is_not_retried_is_one_line_without_text(
    exc: httpx.RequestError, level: int, error_class: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """A connection dropped mid-answer is the service's outage (WARNING); the rest are our bugs (ERROR)."""
    client = _ConcreteClient(max_retries=3, retry_delay=0.0)
    client._make_client = lambda: _raising_client(exc)  # type: ignore[method-assign]
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ServiceCallError):
        await client._post_json("/test", {})

    [line] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert (line.getMessage(), line.levelno) == ("service.call_failed", level)
    assert (line.outcome, line.error_class, line.error_type) == ("failure", error_class, type(exc).__name__)
    assert (line.upstream, line.operation) == ("FakeService", "POST")
    assert_not_logged(caplog.records, SEED)
    assert client.circuit_breaker._state == CircuitState.CLOSED
    assert client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_a_dropped_docling_answer_leaves_the_fallback_line_its_level(caplog: pytest.LogCaptureFixture) -> None:
    """The base client's line does not mark the error as logged, so the caller's index.parse_fallback stays WARNING."""
    from app.services.docling.client import DoclingClient, DoclingUnavailableError
    from app.utils.error_class import log_failure

    client = DoclingClient(config_service=SecretsConfig(), service_url="http://docling.test", timeout=5.0, retry_delay=0.0)
    client._make_client = lambda: _raising_client(httpx.ReadError(f"connection reset {SEED}"))  # type: ignore[method-assign]
    caplog.set_level(logging.DEBUG)

    with pytest.raises(DoclingUnavailableError) as raised:
        await client.parse_pdf("doc.pdf", b"%PDF-1.4")
    # As EventProcessor._dispatch_pdf_binary logs it.
    log_failure(logging.getLogger("test.events"), "index.parse_fallback", raised.value,
                level=getattr(raised.value, "log_level", None), include_error_text=False)

    [line] = [r for r in caplog.records if r.getMessage() == "index.parse_fallback"]
    assert line.levelno == logging.WARNING


# ---------------------------------------------------------------------------
# Service tokens
# ---------------------------------------------------------------------------

SCOPED_SECRET = "scoped-secret-for-tests"


class _SecretsConfigService:
    async def get_config(self, key, **kwargs):
        return {"scopedJwtSecret": SCOPED_SECRET}


def _recording_httpx(response: httpx.Response) -> AsyncMock:
    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
    mock_httpx.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.request = AsyncMock(return_value=response)
    return mock_httpx


def _sent_claims(mock_httpx: AsyncMock) -> dict:
    authorization = mock_httpx.request.await_args.kwargs["headers"]["Authorization"]
    assert authorization.startswith("Bearer ")
    return jwt.decode(authorization[len("Bearer "):], SCOPED_SECRET, algorithms=["HS256"])


@pytest.mark.asyncio
async def test_scoped_client_sends_bearer_with_scope_org_and_expiry() -> None:
    client = _ConcreteClient(
        config_service=_SecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE
    )
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        await client._post_json("/test", {}, org_id="org-1")

    claims = _sent_claims(mock_httpx)
    assert claims["scopes"] == ["document:parse"]
    assert claims["orgId"] == "org-1"
    assert time.time() < claims["exp"] <= time.time() + 3600


class _NoSecretsConfigService:
    async def get_config(self, key, **kwargs) -> None:
        return None


@pytest.mark.asyncio
async def test_a_token_that_cannot_be_minted_is_unavailable_and_sends_nothing() -> None:
    client = _ConcreteClient(config_service=_NoSecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE)
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx), pytest.raises(ServiceUnavailableError) as raised:
        await client._post_multipart("/test", files={}, data={}, org_id="org-1")

    assert raised.value.delivered is False
    assert isinstance(raised.value.__cause__, ValueError)
    mock_httpx.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_orgless_call_omits_org_claim() -> None:
    client = _ConcreteClient(
        config_service=_SecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE
    )
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        await client._get_json("/test")

    claims = _sent_claims(mock_httpx)
    assert claims["scopes"] == ["document:parse"]
    assert "orgId" not in claims


class _ClaimingClient(_ConcreteClient):
    def _extra_claims(self) -> dict[str, Any]:
        return {"note": "from-subclass", "scopes": ["other:scope"], "orgId": "other-org", "pcp": {"org": "other-org"}}


@pytest.mark.asyncio
async def test_a_subclass_adds_claims_but_never_replaces_scope_or_org() -> None:
    assert _ConcreteClient()._extra_claims() == {}
    client = _ClaimingClient(
        config_service=_SecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE
    )
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        await client._post_json("/test", {}, org_id="org-1")

    claims = _sent_claims(mock_httpx)
    assert claims["note"] == "from-subclass"
    assert claims["scopes"] == ["document:parse"]
    assert claims["orgId"] == "org-1"
    assert "pcp" not in claims


@pytest.mark.asyncio
async def test_an_orgless_call_keeps_no_org_or_caller_a_subclass_named() -> None:
    client = _ClaimingClient(
        config_service=_SecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE
    )
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        await client._get_json("/test")

    claims = _sent_claims(mock_httpx)
    assert claims["note"] == "from-subclass"
    assert "orgId" not in claims
    assert "pcp" not in claims


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller_org", "sent_pcp"),
    [("org-1", {"org": "org-1", "sub": "caller"}), ("org-2", None)],
    ids=["caller-of-this-org", "caller-of-another-org"],
)
async def test_only_the_client_names_the_caller(caller_org: str, sent_pcp: dict | None) -> None:
    client = _ClaimingClient(
        config_service=_SecretsConfigService(), service_scope=TokenScopes.DOCUMENT_PARSE
    )
    mock_httpx = _recording_httpx(_make_response(200))

    with (
        patch("app.services.base_client.encode_pcp", return_value={"org": caller_org, "sub": "caller"}),
        patch.object(client, "_make_client", return_value=mock_httpx),
    ):
        await client._post_json("/test", {}, org_id="org-1")

    assert _sent_claims(mock_httpx).get("pcp") == sent_pcp


@pytest.mark.asyncio
async def test_scoped_client_without_config_service_raises_before_any_request() -> None:
    client = _ConcreteClient(service_scope=TokenScopes.DOCUMENT_PARSE)
    mock_httpx = _recording_httpx(_make_response(200))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        with pytest.raises(ServiceCallError, match="no config service"):
            await client._post_multipart("/test", files={}, data={}, org_id="org-1")

    mock_httpx.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "detail"),
    [(401, "Could not validate credentials"), (403, "This route requires a service token")],
)
async def test_refused_token_raises_auth_refused_with_detail_and_leaves_breaker_closed(
    status_code: int, detail: str
) -> None:
    client = _ConcreteClient(max_retries=3, retry_delay=0.0, circuit_breaker_threshold=1)
    mock_httpx = _recording_httpx(_make_response(status_code, {"detail": detail}))

    with patch.object(client, "_make_client", return_value=mock_httpx):
        with pytest.raises(ServiceAuthRefusedError) as exc_info:
            await client._post_json("/test", {})

    assert exc_info.value.status_code == status_code
    assert detail in str(exc_info.value)
    assert mock_httpx.request.await_count == 1
    assert not client.circuit_open
    assert client.circuit_breaker._consecutive_failures == 0


def test_only_one_thread_claims_the_half_open_probe() -> None:
    """The indexing worker loop and the server loop call the breaker from different threads."""
    breaker = CircuitBreaker("svc", failure_threshold=1, cooldown_seconds=0.0)
    breaker.record_failure()
    barrier = threading.Barrier(16)
    claims: list[bool] = []

    def claim() -> None:
        barrier.wait()
        claims.append(breaker.should_attempt_probe())

    threads = [threading.Thread(target=claim) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert claims.count(True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failures", "delivered"),
    [
        pytest.param([httpx.ConnectError("refused")] * 2, False, id="never-connected"),
        pytest.param([httpx.ConnectTimeout("slow connect")] * 2, False, id="connect-timeouts"),
        pytest.param([httpx.ConnectError("refused"), httpx.ReadTimeout("no answer")], True, id="read-timeout-after-send"),
        pytest.param([httpx.WriteError("broken pipe")] * 2, True, id="write-error"),
    ],
)
async def test_an_unavailable_service_says_whether_a_request_may_have_reached_it(
    failures: list[Exception], delivered: bool
) -> None:
    """A caller that pays for the work behind a request (a model call) needs to know whether it may have been done."""
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)

    with patch.object(client, "_make_client") as mock_make_client:
        mock_httpx = AsyncMock()
        mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
        mock_httpx.__aexit__ = AsyncMock(return_value=False)
        mock_httpx.request = AsyncMock(side_effect=failures)
        mock_make_client.return_value = mock_httpx

        with pytest.raises(ServiceUnavailableError) as raised:
            await client._post_json("/test", {})
    assert raised.value.delivered is delivered


@pytest.mark.asyncio
async def test_an_open_circuit_sent_nothing() -> None:
    client = _ConcreteClient(max_retries=1, retry_delay=0.0)
    for _ in range(client.circuit_breaker.failure_threshold + 1):
        client.circuit_breaker.record_failure()
    with pytest.raises(ServiceUnavailableError) as raised:
        await client._post_json("/test", {})
    assert raised.value.delivered is False


# ---------------------------------------------------------------------------
# A service that is stopping: the marked 503 (resend_when_marked)
# ---------------------------------------------------------------------------

from app.services.base_client import earlier_attempt_delivered  # noqa: E402
from tests.support.scripted_http import Script, install, response  # noqa: E402

MARK = "X-Draining"


def _marked(retry_after: str | None = "1") -> httpx.Response:
    headers = {MARK: "1"}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return response(503, headers)


async def _send(client: _ConcreteClient, script: Script, *, mark: str | None = MARK, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
    if mark is not None:
        kwargs["resend_when_marked"] = mark
    with install(client, script):
        return await client._request_with_retry("POST", "http://fake:9000/x", operation="op", **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_after", "waited"),
    [("1", 1.0), (None, 1.0), ("abc", 1.0), ("-3", 1.0), ("30", 5.0), ("0", 0.0)],
)
async def test_a_drain_marked_answer_is_sent_again_once_and_not_counted(retry_after: str | None, waited: float) -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)
    script = Script(_marked(retry_after), response(200, body={"ok": True}))
    with patch("app.services.base_client.asyncio.sleep", new=AsyncMock()) as sleep:
        result = await _send(client, script)
    assert result.status_code == 200
    assert len(script.requests) == 2
    assert [call.args[0] for call in sleep.await_args_list] == [waited]
    assert client.circuit_breaker._consecutive_failures == 0
    # The service stopping took nothing: the re-sent request's answer does not say an earlier attempt was delivered.
    assert earlier_attempt_delivered(result) is False


@pytest.mark.asyncio
async def test_a_second_drain_in_one_call_raises_drained() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)
    script = Script(_marked("0"), _marked("0"))
    with patch("app.services.base_client.asyncio.sleep", new=AsyncMock()):
        with pytest.raises(ServiceUnavailableError) as raised:
            await _send(client, script)
    assert len(script.requests) == 2
    assert raised.value.drained is True and raised.value.delivered is False
    assert raised.value.__cause__ is None
    assert client.circuit_breaker._consecutive_failures == 0
    from app.services.base_client import is_drained

    assert is_drained(raised.value)


@pytest.mark.asyncio
async def test_an_unmarked_or_unasked_drain_answer_is_handled_as_before() -> None:
    """A bare 503, the header with another value, the header on a 200, and a caller that did not opt in."""
    for outcomes, mark in (
        ((response(503), response(503)), MARK),
        ((response(503, {MARK: "0"}), response(503, {MARK: "0"})), MARK),
        ((_marked("0"), _marked("0")), None),
    ):
        client = _ConcreteClient(max_retries=2, retry_delay=0.0)
        script = Script(*outcomes)
        with pytest.raises(ServiceCallError) as raised:
            await _send(client, script, mark=mark)
        assert len(script.requests) == 2, "every 503 spends a transient attempt"
        assert getattr(raised.value, "drained", None) is None
        assert client.circuit_breaker._consecutive_failures == 1
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)
    result = await _send(client, Script(response(200, {MARK: "1"})))
    assert result.status_code == 200 and client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_a_client_error_status_is_never_sent_again() -> None:
    client = _ConcreteClient(max_retries=3, retry_delay=0.0)
    script = Script(response(404))
    result = await _send(client, script, mark=None)
    assert result.status_code == 404 and len(script.requests) == 1
    assert client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_late_drops_on_one_service_leave_the_breaker_closed() -> None:
    client = _ConcreteClient(max_retries=2, retry_delay=0.0)
    for _ in range(6):
        script = Script(httpx.RemoteProtocolError("Server disconnected without sending a response."))
        with pytest.raises(ServiceCallError):
            await _send(client, script, mark=None)
        assert len(script.requests) == 1
    assert client.circuit_breaker._state == CircuitState.CLOSED
    healthy = await _send(client, Script(response(200)), mark=None)
    assert healthy.status_code == 200


@pytest.mark.asyncio
async def test_is_drained_is_a_public_predicate_that_sees_through_wrappers() -> None:
    from app.exceptions.indexing_exceptions import IndexingError
    from app.services.base_client import is_drained
    from app.services.parsing.client import ParsingClientError
    from app.services.parsing.interface import ParseErrorCode

    drained = ServiceUnavailableError("stopping", drained=True)
    assert is_drained(drained)
    for wrapper_type in (IndexingError, lambda text: ParsingClientError(ParseErrorCode.PARSE_FAILED, text)):
        by_cause = wrapper_type("wrapped")
        by_cause.__cause__ = drained  # set directly: no context, so only the cause chain can find it
        assert is_drained(by_cause)
        by_context = wrapper_type("wrapped")
        by_context.__context__ = drained
        assert is_drained(by_context)
        two_deep = wrapper_type("outer")
        two_deep.__cause__ = by_cause
        assert is_drained(two_deep)
    assert not is_drained(ServiceUnavailableError("down"))
    assert not is_drained(ServiceUnavailableError("down", drained=False))
    assert not is_drained(None)
    assert not is_drained(ValueError("unrelated"))
    # Error chains can contain cycles: the walk ends.
    looped = ValueError("loop")
    looped.__cause__ = looped
    assert not is_drained(looped)
    first, second = ValueError("a"), ValueError("b")
    first.__cause__, second.__context__ = second, first
    assert not is_drained(first)
    assert is_drained(ServiceUnavailableError("x", drained=True))
