"""Shared HTTP client base with retry and timeout.

All inter-service HTTP clients should inherit from :class:`BaseServiceClient`
to get consistent retry/timeout/error-handling behaviour.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any

import httpx

from app.services.model_identity.propagation import PCP_CLAIM, encode_pcp
from app.services.resource_governor.feedback import get_default_downstream_feedback
from app.utils import http_client_events
from app.utils.jwt import generate_jwt
from app.utils.logging_fields import log_event
from app.utils.request_context import inject_request_headers

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.config.configuration_service import ConfigurationService
    from app.config.constants.service import TokenScopes
    from app.services.messaging.backpressure import BackpressureCoordinator

logger = logging.getLogger(__name__)

# ── Defaults ────────────────────────────────────────────────────────────────
DEFAULT_CONNECT_TIMEOUT = 30.0      # seconds to establish TCP connection
DEFAULT_READ_TIMEOUT = 300.0        # seconds to wait for server response
DEFAULT_WRITE_TIMEOUT = 60.0        # seconds to finish writing the request
DEFAULT_POOL_TIMEOUT = 30.0         # seconds to acquire a pool connection
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 1.0           # seconds; doubled on each retry (exponential)
TRANSIENT_STATUS_CODES = (set(range(500, 600)) - {501}) | {429}
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503
# The longest a marked drain answer's Retry-After is waited, and the wait when it is missing or invalid.
DRAIN_RESEND_WAIT_CAP = 5.0
DRAIN_RESEND_DEFAULT_WAIT = 1.0
AUTH_REFUSED_STATUS_CODES = {401, 403}
# A connection that was never made: the request reached no service.
NEVER_CONNECTED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# A connection dropped mid-answer: the service's outage, though the request may have done its work.
DROPPED_MID_ANSWER = (httpx.ReadError, httpx.RemoteProtocolError)

# Backpressure (429 + Retry-After) gets its own, longer attempt budget so a
# saturated-but-healthy downstream service is waited out instead of being
# treated as a failure — see ServiceBackpressureError.
DEFAULT_MAX_BACKPRESSURE_ATTEMPTS = 30
DEFAULT_BACKPRESSURE_WAIT_CAP = 30.0  # seconds; clamps a misbehaving/huge Retry-After
MIN_BACKPRESSURE_WAIT = 0.05  # seconds; avoids a hot retry loop on Retry-After: 0

# ── Circuit breaker defaults ────────────────────────────────────────────────
DEFAULT_CIRCUIT_BREAKER_THRESHOLD = 5    # consecutive failures before opening
DEFAULT_CIRCUIT_BREAKER_COOLDOWN = 30.0  # seconds before a probe is allowed


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds.

    Returns None when the header is absent or unparseable, so callers fall
    back to treating the response as an ordinary transient error rather than
    a distinct backpressure signal. Public so other hand-rolled HTTP clients
    that don't go through ``BaseServiceClient`` (e.g. ``DoclingClient``) can
    honour the same backpressure signal without duplicating the parsing.
    """
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        target = parsedate_to_datetime(value)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _drain_resend_wait(value: str | None) -> float:
    """Seconds to wait before sending again after a marked drain answer: its Retry-After, capped; 1 s when it is missing,
    not a number or negative."""
    try:
        seconds = float((value or "").strip())
    except ValueError:
        return DRAIN_RESEND_DEFAULT_WAIT
    if not seconds >= 0:
        return DRAIN_RESEND_DEFAULT_WAIT
    return min(seconds, DRAIN_RESEND_WAIT_CAP)


class ServiceCallError(Exception):
    """Raised when a service call fails after all retries."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        service_name: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.service_name = service_name
        self.details: dict[str, Any] = details or {}


class ServiceUnavailableError(ServiceCallError):
    """Raised when the remote service is unreachable or persistently 5xx.

    ``delivered``: a request may have reached the service (it answered 5xx, or the connection broke or timed out
    after the request was written), so it may have done paid work. False only when no attempt got that far (an open
    circuit, a refused or timed-out connection); a caller that cannot tell reads True.

    ``drained``: the service answered that it is stopping (the answer a caller opted into with ``resend_when_marked``)
    and the call gave up re-sending; no circuit-breaker failure was recorded for it. ``None`` when not known to be so;
    read it through :func:`is_drained`, which also sees it through wrapping errors. Both are a stable interface."""

    def __init__(
        self, message: str, *args: Any, delivered: bool = True, drained: bool | None = None, **kwargs: Any  # noqa: ANN401
    ) -> None:
        super().__init__(message, *args, **kwargs)
        self.delivered = delivered
        self.drained = drained


def drained_error(exc: BaseException | None) -> ServiceUnavailableError | None:
    """The first ServiceUnavailableError with ``drained`` True in *exc*'s ``__cause__``/``__context__`` chain (itself
    included), or None. The walk keeps a seen-set: error chains can contain cycles."""
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ServiceUnavailableError) and current.drained is True:
            return current
        pending.append(current.__cause__)
        pending.append(current.__context__)
    return None


def found_no_listener(drained: ServiceUnavailableError) -> bool:
    """True when the call that raised *drained* ended on a connection that was never made (no pod was listening). Only
    the error itself is read: it carries a cause only when marked answers were followed by nothing but such failures."""
    return isinstance(drained.__cause__, NEVER_CONNECTED)


def is_drained(exc: BaseException | None) -> bool:
    """True when *exc*, or any exception in its ``__cause__``/``__context__`` chain, is a ServiceUnavailableError with
    ``drained`` True. A stable interface: a caller can apply it to whatever wraps the service's error."""
    return drained_error(exc) is not None


class ServiceAuthRefusedError(ServiceCallError):
    """Raised when the service answers 401/403 to this client's own call.

    A deployment fault (secret mismatch, services upgraded out of order), never
    a fault of the document being sent, so it must not fail the document for good.
    """


class ServiceBackpressureError(ServiceCallError):
    """Raised when a service signals sustained backpressure (429 + Retry-After).

    Distinct from :class:`ServiceUnavailableError`: the service is reachable
    and explicitly asking callers to slow down, not failing — the circuit
    breaker must not see this as a failure (or a success), so callers should
    treat it as a retryable/transient outcome on their own longer schedule
    (e.g. re-queue the message) rather than opening the breaker.

    ``delivered``: an earlier attempt of the same call reached the service (it answered 5xx, or broke after the request
    was written) before the backpressure; as on :class:`ServiceUnavailableError`.
    """

    def __init__(
        self,
        message: str,
        retry_after: float,
        service_name: str = "",
        details: dict[str, Any] | None = None,
        *,
        delivered: bool = False,
    ) -> None:
        super().__init__(message, status_code=HTTP_TOO_MANY_REQUESTS, service_name=service_name, details=details)
        self.retry_after = retry_after
        self.delivered = delivered


# Set on every response ``_request_with_retry`` returns: whether an earlier attempt of the same call reached the service.
EARLIER_ATTEMPT_DELIVERED = "pipeshub_earlier_attempt_delivered"


def earlier_attempt_delivered(response: httpx.Response) -> bool:
    """Whether an attempt of the call before this response reached the service; True when unknown."""
    return bool(response.extensions.get(EARLIER_ATTEMPT_DELIVERED, True))
def _extract_service_error_message(response: httpx.Response) -> str | None:
    """Pull a useful error message from a failed service JSON/text body."""
    try:
        body = response.json()
    except Exception:
        text = (response.text or "").strip()
        return text[:500] if text else None

    if not isinstance(body, dict):
        return None

    error = body.get("error")
    if isinstance(error, dict):
        msg = error.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    if isinstance(error, str) and error.strip():
        return error.strip()

    for field in ("message", "detail"):
        msg = body.get(field)
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return None


class CircuitState(Enum):
    CLOSED = "closed"        # normal operation
    OPEN = "open"             # failing fast, no requests allowed
    HALF_OPEN = "half_open"   # cooldown elapsed, single probe in flight


# Every live breaker, held weakly so a discarded client takes its breaker with it.
_BREAKERS: "weakref.WeakSet[CircuitBreaker]" = weakref.WeakSet()
# Clients are created on any thread, so the registry is only added to and copied under this lock: a set that
# changes size during a walk raises.
_BREAKERS_LOCK = threading.Lock()


def open_circuits() -> list[str]:
    """The services whose breaker is open or half open in this process, sorted, once each."""
    with _BREAKERS_LOCK:
        breakers = list(_BREAKERS)
    return sorted({b.service_name for b in breakers if b.state in (CircuitState.OPEN.value, CircuitState.HALF_OPEN.value)})


class CircuitBreaker:
    """Per-client circuit breaker guarding a single downstream service.

    Each ``BaseServiceClient`` owns one breaker. It is called from more than one
    thread (the server loop and the indexing worker loop), so every state
    transition takes a lock; none of them awaits.

    CLOSED -> OPEN after ``failure_threshold`` consecutive failures.
    OPEN rejects all calls until ``cooldown_seconds`` elapse, then lets a
    single caller run a ``health_check()`` probe (see
    ``BaseServiceClient._request_with_retry``) instead of a real workload
    request — a real request (e.g. a multi-minute document parse) would
    otherwise have to be capped at ``cooldown_seconds``, which can abort a
    legitimately slow-but-healthy call. A successful probe closes the
    circuit; a failed probe re-opens it for another full cooldown.
    """

    # Safety margin for a claimed probe that never reports back (e.g. its
    # task was cancelled mid health-check) so a stuck flag can't wedge the
    # breaker open past its cooldown. health_check() itself is bounded to
    # ~10s, so this only ever matters in that edge case.
    _PROBE_STUCK_TIMEOUT = 30.0

    def __init__(
        self,
        service_name: str,
        failure_threshold: int = DEFAULT_CIRCUIT_BREAKER_THRESHOLD,
        cooldown_seconds: float = DEFAULT_CIRCUIT_BREAKER_COOLDOWN,
        logger: logging.Logger | None = None,
    ) -> None:
        self.service_name = service_name
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.logger = logger or logging.getLogger(__name__)
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at: float | None = None
        self._half_open_probe_in_flight = False
        self._half_open_probe_started_at: float | None = None
        self._lock = threading.Lock()
        with _BREAKERS_LOCK:
            _BREAKERS.add(self)

    def _probe_timed_out(self, now: float) -> bool:
        return (
            self._half_open_probe_started_at is not None
            and now - self._half_open_probe_started_at >= self._PROBE_STUCK_TIMEOUT
        )

    @property
    def is_open(self) -> bool:
        """Whether a call right now would be rejected without hitting the network.

        Used for cheap pre-checks (e.g. before marking a record IN_PROGRESS)
        so callers can fail fast without even attempting the request.
        """
        with self._lock:
            now = time.monotonic()
            if self._state == CircuitState.HALF_OPEN:
                if self._probe_timed_out(now):
                    self._reset_stuck_probe(now)
                    return False
                return True
            if self._state != CircuitState.OPEN:
                return False
            if (
                self._opened_at is not None
                and now - self._opened_at >= self.cooldown_seconds
            ):
                # Cooldown elapsed — a probe may proceed; the actual state
                # transition happens in should_attempt_probe() to avoid
                # double-probing.
                return False
            return True

    def _reset_stuck_probe(self, now: float) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = now - self.cooldown_seconds
        self._half_open_probe_in_flight = False
        self._half_open_probe_started_at = None

    def should_attempt_probe(self) -> bool:
        """Claim the single health-check probe slot for this cooldown window.

        Returns True if the caller just claimed the slot and must now await
        ``health_check()`` and report the outcome via ``record_success`` /
        ``record_failure``. Returns False if the circuit isn't OPEN, the
        cooldown hasn't elapsed yet, or another caller already owns the
        probe.
        """
        with self._lock:
            now = time.monotonic()
            if self._state != CircuitState.OPEN:
                return False
            if self._opened_at is None or now - self._opened_at < self.cooldown_seconds:
                return False
            if self._half_open_probe_in_flight:
                return False
            self._state = CircuitState.HALF_OPEN
            self._half_open_probe_in_flight = True
            self._half_open_probe_started_at = now
            self.logger.info(
                "[%s] Circuit breaker cooldown elapsed, running health-check probe",
                self.service_name,
            )
            return True

    def record_success(self) -> None:
        with self._lock:
            if self._state != CircuitState.CLOSED:
                self.logger.info(
                    "[%s] Circuit breaker closing after successful probe", self.service_name
                )
            self._state = CircuitState.CLOSED
            self._consecutive_failures = 0
            self._opened_at = None
            self._half_open_probe_in_flight = False
            self._half_open_probe_started_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._half_open_probe_in_flight = False
            self._half_open_probe_started_at = None

            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self.logger.warning(
                    "[%s] Circuit breaker probe failed, re-opening for %.0fs",
                    self.service_name, self.cooldown_seconds,
                )
                return

            self._consecutive_failures += 1
            if self._consecutive_failures >= self.failure_threshold and self._state == CircuitState.CLOSED:
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self.logger.warning(
                    "[%s] Circuit breaker opened after %d consecutive failures; "
                    "rejecting calls for %.0fs",
                    self.service_name, self._consecutive_failures, self.cooldown_seconds,
                )


    @property
    def state(self) -> str:
        with self._lock:
            return self._state.value

    def retry_after(self) -> float | None:
        """Seconds until an open circuit lets a probe through; None when it is not open."""
        with self._lock:
            if self._state is not CircuitState.OPEN or self._opened_at is None:
                return None
            return max(0.0, self.cooldown_seconds - (time.monotonic() - self._opened_at))

class BaseServiceClient:
    """Async HTTP client with retry, timeout, and health-check.

    Sub-classes configure *service_url* and may override any timeout / retry
    parameter.  Call :meth:`_post_json` / :meth:`_get_json` / :meth:`_post_multipart`
    for typed requests; all share the retry machinery.
    """

    def __init__(
        self,
        service_url: str,
        service_name: str = "service",
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        write_timeout: float = DEFAULT_WRITE_TIMEOUT,
        pool_timeout: float = DEFAULT_POOL_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        circuit_breaker_threshold: int = DEFAULT_CIRCUIT_BREAKER_THRESHOLD,
        circuit_breaker_cooldown: float = DEFAULT_CIRCUIT_BREAKER_COOLDOWN,
        max_backpressure_attempts: int = DEFAULT_MAX_BACKPRESSURE_ATTEMPTS,
        backpressure_coordinator: "BackpressureCoordinator | None" = None,
        config_service: "ConfigurationService | None" = None,
        service_scope: "TokenScopes | None" = None,
        max_connections: int = 10,
    ) -> None:
        self.service_url = service_url.rstrip("/")
        self.service_name = service_name
        self._config_service = config_service
        self._service_scope = service_scope
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=write_timeout,
            pool=pool_timeout,
        )
        self._limits = httpx.Limits(
            max_keepalive_connections=min(5, max_connections) if max_connections <= 10 else max_connections,
            max_connections=max_connections,
            keepalive_expiry=30.0,
        )
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.max_backpressure_attempts = max_backpressure_attempts
        # Any client sharing a coordinator with the consumer that drives it
        # lets a 429 here also pause that consumer's event-bus reads (see
        # app.services.messaging.backpressure) — this client's own retry
        # budget below is unaffected either way.
        self._backpressure_coordinator = backpressure_coordinator
        # Told how long the service asked this client to wait on a 429, for a caller that slows down this service's
        # calls only (no coordinator, so no other work is paused). None by default.
        self.on_backpressure: Callable[[float], None] | None = None
        self.logger = logging.getLogger(f"{__name__}.{service_name}")
        self.circuit_breaker = CircuitBreaker(
            service_name=service_name,
            failure_threshold=circuit_breaker_threshold,
            cooldown_seconds=circuit_breaker_cooldown,
            logger=self.logger,
        )

    @property
    def circuit_open(self) -> bool:
        """Whether calls to this service would currently be rejected immediately.

        Cheap in-memory check — callers should use this to fail fast (e.g.
        before marking a record IN_PROGRESS) instead of making a real HTTP
        call just to discover the service is down.
        """
        return self.circuit_breaker.is_open

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout,
            limits=self._limits,
        )

    def _attempt_slot(self) -> contextlib.AbstractAsyncContextManager[Any]:
        """Admission for one HTTP attempt. None by default; a client with a concurrency limiter overrides it, so a
        retry (after a backoff or a ``Retry-After`` wait) is admitted again at the limit then in force."""
        return contextlib.nullcontext()

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        json: dict | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        files: dict | None = None,
        data: dict | None = None,
        operation: str = "request",
        budget_seconds: float | None = None,
        read_timeout: float | None = None,
        retry_after_delivery: bool = True,
        resend_when_marked: str | None = None,
    ) -> httpx.Response:
        """Execute *method* request with exponential-backoff retry.

        ``resend_when_marked`` names a response header. A 503 carrying it with the value ``1`` is the service saying it is
        stopping. Such an answer is sent again once per call, after its ``Retry-After`` (missing or invalid: 1 s; capped
        at 5 s), and spends no transient attempt, records no circuit-breaker failure and does not count as delivered. A
        second marked answer, a budget that cannot fit the re-send, or a marked answer followed only by failures that
        never connected, raises ``ServiceUnavailableError(drained=True)``. Without the argument every 503 is as before.

        ``retry_after_delivery=False`` is for a request whose work is paid and must not be repeated: once an attempt may
        have reached the service (a 5xx answer, or a failure after the request was written), it is not sent again. A 5xx
        is returned to the caller; a lost reply raises ``ServiceUnavailableError(delivered=True)``. An attempt that never
        connected, and backpressure the service asks for, are still retried.

        ``read_timeout`` overrides the client-wide socket read timeout for
        this call alone, for an operation whose deadline belongs to the
        record rather than the client (a PDF parse). The retry checks
        reserve the same value, so the two cannot disagree.

        ``budget_seconds`` is the caller's own deadline for the whole
        operation (for the indexing pipeline, the record's processing
        timeout). A retry is only scheduled if it can complete inside what is
        left of it: a read timeout longer than the remaining budget would
        just be cancelled from above, having tied up the downstream service
        for nothing.

        Guarded by a circuit breaker: when open, this fails immediately with
        no connection attempt and no retry sleeps, so a downstream outage
        doesn't tie up parsing/indexing concurrency slots for every record.

        When the cooldown elapses, recovery is probed with ``health_check()``
        rather than this method's own (possibly multi-minute) workload
        request — a real parse call would otherwise have to be capped at
        ``cooldown_seconds``, aborting legitimately slow-but-healthy calls.

        A 429 carrying ``Retry-After`` is treated as backpressure, not
        failure: it is retried on its own ``max_backpressure_attempts``
        budget (honouring the header, capped per wait), and calls neither
        ``record_success()`` nor ``record_failure()`` — a saturated-but-
        healthy service must never open the circuit breaker. Every other
        transient outcome (5xx, bare 429, transport errors) still counts
        against ``max_retries`` and the breaker as before.
        """
        def _effective_read() -> float:
            """What one attempt may take, so the retry checks and the request
            itself cannot disagree about it."""
            if read_timeout is not None:
                return read_timeout
            return self._timeout.read or 0.0

        if self.circuit_breaker.should_attempt_probe():
            probe_ok = await self.health_check()
            if probe_ok:
                self.circuit_breaker.record_success()
            else:
                self.circuit_breaker.record_failure()

        if self.circuit_breaker.is_open:
            self.logger.debug(
                "[%s] %s rejected: circuit breaker open", self.service_name, operation,
            )
            raise ServiceUnavailableError(
                f"{self.service_name} is currently unavailable (circuit breaker open)",
                status_code=503,
                service_name=self.service_name,
                delivered=False,
            )

        attempt_limit = self.max_retries
        # Every inter-service call carries the caller's root request id so
        # logs across Node/Python service boundaries can be correlated.
        headers = inject_request_headers(headers or {})
        last_exc: Exception | None = None
        last_status: int | None = None
        transient_attempts = 0
        # Every failed attempt so far was a 429: a busy service, not a failing one (see the exhaustion below).
        only_429 = True
        # Whether any attempt may have reached the service (see ``ServiceUnavailableError.delivered``).
        delivered = False
        backpressure_attempts = 0
        last_error_message: str | None = None
        started_at = time.monotonic()
        # A marked drain answer was seen; and whether anything that may have reached the service failed since.
        marked_seen = False
        delivered_since_mark = False

        async with self._make_client() as client:
            while True:
                try:
                    self.logger.debug(
                        "[%s] %s %s (transient attempt %d/%d, backpressure attempt %d/%d)",
                        self.service_name, method.upper(), url,
                        transient_attempts + 1, attempt_limit,
                        backpressure_attempts, self.max_backpressure_attempts,
                    )
                    kwargs: dict[str, Any] = {"headers": headers}
                    if read_timeout is not None:
                        # Built explicitly: httpx.Timeout has no copy_with.
                        kwargs["timeout"] = httpx.Timeout(
                            connect=self._timeout.connect,
                            read=read_timeout,
                            write=self._timeout.write,
                            pool=self._timeout.pool,
                        )
                    if json is not None:
                        kwargs["json"] = json
                    elif content is not None:
                        kwargs["content"] = content
                    if files is not None:
                        kwargs["files"] = files
                    if data is not None:
                        kwargs["data"] = data

                    async with self._attempt_slot():
                        attempt_started = time.perf_counter()
                        try:
                            response = await client.request(method, url, **kwargs)
                        except BaseException:
                            http_client_events.completed(self.service_name, method, attempt_started)
                            raise
                        http_client_events.completed(self.service_name, method, attempt_started, response.status_code)
                    last_status = response.status_code
                    response.extensions[EARLIER_ATTEMPT_DELIVERED] = delivered
                    marked = (
                        resend_when_marked is not None
                        and response.status_code == HTTP_SERVICE_UNAVAILABLE
                        and response.headers.get(resend_when_marked) == "1"
                    )
                    # A 429 with Retry-After is the service declining before any work, and a marked answer is the
                    # service stopping before it took the work; every other answer may have done some.
                    delivered = delivered or not (
                        marked or (response.status_code == HTTP_TOO_MANY_REQUESTS and response.headers.get("Retry-After"))
                    )

                    if response.status_code not in TRANSIENT_STATUS_CODES:
                        # Service responded — even a 4xx means it's reachable.
                        self.circuit_breaker.record_success()
                        if response.status_code in AUTH_REFUSED_STATUS_CODES:
                            detail = _extract_service_error_message(response)
                            message = (
                                f"{self.service_name} {operation} was refused "
                                f"with status {response.status_code}"
                            )
                            raise ServiceAuthRefusedError(
                                f"{message}: {detail}" if detail else message,
                                status_code=response.status_code,
                                service_name=self.service_name,
                                details={"error_message": detail} if detail else None,
                            )
                        return response

                    if marked:
                        if marked_seen:
                            self.logger.info(
                                "[%s] %s: the service was stopping again, not sent again", self.service_name, operation,
                            )
                            raise ServiceUnavailableError(
                                f"{self.service_name} {operation} was cut by the service stopping twice",
                                status_code=HTTP_SERVICE_UNAVAILABLE, service_name=self.service_name,
                                delivered=delivered, drained=True,
                            )
                        marked_seen = True
                        delivered_since_mark = False
                        marked_wait = _drain_resend_wait(response.headers.get("Retry-After"))
                        if budget_seconds is not None and (
                            time.monotonic() - started_at + marked_wait + _effective_read() > budget_seconds
                        ):
                            raise ServiceUnavailableError(
                                f"{self.service_name} {operation} was cut by the service stopping and the remaining "
                                f"budget cannot fit another attempt",
                                status_code=HTTP_SERVICE_UNAVAILABLE, service_name=self.service_name,
                                delivered=delivered, drained=True,
                            )
                        self.logger.debug(
                            "[%s] %s: the service is stopping, sending again in %.1fs", self.service_name, operation, marked_wait,
                        )
                        await asyncio.sleep(marked_wait)
                        continue

                    retry_after = (
                        parse_retry_after(response.headers.get("Retry-After"))
                        if response.status_code == HTTP_TOO_MANY_REQUESTS
                        else None
                    )
                    if retry_after is not None:
                        # Genuine backpressure signal, not a failure: the
                        # service is reachable and explicitly asking us to
                        # slow down. Retried on its own budget, independent
                        # of attempt_limit, and never touches the breaker.
                        # Signalled on every occurrence (not just the
                        # first) so the coordinator's pause deadline tracks
                        # the service's latest requested wait.
                        wait = min(max(retry_after, MIN_BACKPRESSURE_WAIT), DEFAULT_BACKPRESSURE_WAIT_CAP)
                        if self._backpressure_coordinator is not None:
                            self._backpressure_coordinator.signal(self.service_name, wait)
                        if self.on_backpressure is not None:
                            self.on_backpressure(wait)
                        backpressure_attempts += 1
                        if backpressure_attempts > self.max_backpressure_attempts:
                            self.logger.warning(
                                "[%s] %s still backpressured after %d attempt(s), giving up "
                                "(retry-after=%.1fs)",
                                self.service_name, operation, backpressure_attempts, retry_after,
                            )
                            raise ServiceBackpressureError(
                                f"{self.service_name} {operation} is backpressured "
                                f"after {backpressure_attempts} attempts",
                                retry_after=retry_after,
                                service_name=self.service_name,
                                delivered=delivered,
                            )
                        if budget_seconds is not None:
                            spent = time.monotonic() - started_at
                            if spent + wait + _effective_read() > budget_seconds:
                                # The record above would cancel this attempt
                                # anyway; a backpressure error re-queues it
                                # with a proper backoff instead.
                                raise ServiceBackpressureError(
                                    f"{self.service_name} {operation} is backpressured and "
                                    f"the remaining budget cannot fit another attempt",
                                    retry_after=retry_after,
                                    service_name=self.service_name,
                                    delivered=delivered,
                                )
                        self.logger.debug(
                            "[%s] %s backpressured (429, Retry-After=%.1fs), waiting %.1fs (%d/%d)",
                            self.service_name, operation, retry_after, wait,
                            backpressure_attempts, self.max_backpressure_attempts,
                        )
                        await asyncio.sleep(wait)
                        continue

                    if marked_seen:
                        delivered_since_mark = True
                    if not retry_after_delivery:
                        # The service may have done the work: the caller decides, nothing is sent twice.
                        self.circuit_breaker.record_failure()
                        return response
                    # Transient 5xx / bare 429 (no Retry-After) — retryable.
                    transient_attempts += 1
                    only_429 = only_429 and response.status_code == HTTP_TOO_MANY_REQUESTS
                    # Transient 5xx / 429 — retryable. Keep body message for final raise.
                    last_error_message = _extract_service_error_message(response)
                    self.logger.debug(
                        "[%s] %s returned %d on attempt %d",
                        self.service_name, operation, response.status_code, transient_attempts,
                    )
                except (
                    TimeoutError,
                    httpx.TimeoutException,
                    httpx.ConnectError,
                    httpx.WriteError,
                ) as exc:
                    transient_attempts += 1
                    only_429 = False
                    # A connection that was never made carried no request; any later failure may have.
                    never_connected = isinstance(exc, NEVER_CONNECTED)
                    delivered = delivered or not never_connected
                    if marked_seen and not never_connected:
                        delivered_since_mark = True
                    self.logger.debug(
                        "[%s] %s transport error on attempt %d: %s",
                        self.service_name, operation, transient_attempts, exc,
                    )
                    last_exc = exc
                    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                        # Connect/write errors are not timeouts; they are
                        # reported once, as unavailable, if the retries run out.
                        get_default_downstream_feedback().report_timeout(self.service_name)
                except httpx.RequestError as exc:
                    # Raised at once: not retried, not counted against the circuit breaker. A connection
                    # dropped mid-answer is the service's outage, but the request may have done its work,
                    # so the caller decides. The rest (UnsupportedProtocol, LocalProtocolError, ...) are
                    # client-side errors of ours. log_event, not log_failure: the caller's own failure
                    # line keeps its level. No text: httpx's can quote the URL or a header.
                    outage = isinstance(exc, DROPPED_MID_ANSWER)
                    log_event(
                        self.logger, "service.call_failed", level=logging.WARNING if outage else logging.ERROR,
                        outcome="failure", error_class="unavailable" if outage else "internal",
                        error_type=type(exc).__name__, upstream=self.service_name, operation=operation,
                    )
                    raise ServiceCallError(
                        f"{self.service_name} {operation} failed due to a "
                        f"client-side request error: {exc}",
                        service_name=self.service_name,
                    ) from exc

                if transient_attempts >= attempt_limit or (delivered and not retry_after_delivery):
                    break
                delay = self.retry_delay * (2 ** (transient_attempts - 1))
                if budget_seconds is not None:
                    spent = time.monotonic() - started_at
                    reserve = _effective_read()
                    if spent + delay + reserve > budget_seconds:
                        self.logger.warning(
                            "[%s] %s not retried: %.0fs of a %.0fs budget spent and another "
                            "attempt could take %.0fs",
                            self.service_name, operation, spent, budget_seconds,
                            delay + reserve,
                        )
                        break
                self.logger.debug("[%s] Retrying in %.1fs …", self.service_name, delay)
                await asyncio.sleep(delay)

        # All attempts exhausted without a usable response — a single summary
        # WARNING per failed operation, instead of one per retry attempt.
        attempted = attempt_limit
        summary = last_exc or (
            f"status {last_status}: {last_error_message}"
            if last_error_message
            else f"status {last_status}"
        )
        self.logger.warning(
            "[%s] %s failed after %d attempt(s): %s",
            self.service_name, operation, attempted, summary,
        )
        if not only_429:
            # A service that answered 429 on every attempt is saturated, not failing: counting it would open the circuit
            # after a few exhausted calls and reject the very callers that are waiting their turn.
            self.circuit_breaker.record_failure()
            get_default_downstream_feedback().report_unavailable(self.service_name)

        if last_exc is not None:
            # A marked answer followed only by failures that never connected: no other pod could take the file, and
            # the cut itself was the service's stopping. The breaker has counted the failures as before.
            raise ServiceUnavailableError(
                f"{self.service_name} {operation} failed after {attempted} attempts: {last_exc}",
                service_name=self.service_name,
                delivered=delivered,
                drained=True if marked_seen and not delivered_since_mark else None,
            ) from last_exc

        message = f"{self.service_name} {operation} failed with status {last_status}"
        if last_error_message:
            message = f"{message}: {last_error_message}"
        raise ServiceCallError(
            message,
            status_code=last_status,
            service_name=self.service_name,
            details={"error_message": last_error_message} if last_error_message else None,
        )

    # ------------------------------------------------------------------
    # Public helpers for sub-classes
    # ------------------------------------------------------------------

    def _extra_claims(self) -> dict[str, Any]:
        """Claims a subclass adds to the service token it signs; this client adds none.
        The scope, the org and the caller's identity are this client's own: a subclass's values for them are dropped."""
        return {}

    def _token_ttl(self) -> timedelta | None:
        """How long the token it signs lives; ``None`` is the service default (one hour)."""
        return None

    async def _auth_headers(self, org_id: str | None) -> dict[str, str]:
        """Bearer header for a client that declares a service scope; empty otherwise."""
        if self._service_scope is None:
            return {}
        if self._config_service is None:
            raise ServiceCallError(
                f"{self.service_name} requires a {self._service_scope.value} service token, "
                "but this client has no config service to mint one",
                service_name=self.service_name,
            )
        reserved = ("scopes", "orgId", PCP_CLAIM)
        claims: dict[str, Any] = {k: v for k, v in self._extra_claims().items() if k not in reserved}
        claims["scopes"] = [self._service_scope.value]
        if org_id:
            claims["orgId"] = org_id
        # Lets the callee make its own model calls as the same person or service.
        propagated = encode_pcp()
        if propagated is not None and (not org_id or propagated["org"] in ("", org_id)):
            claims[PCP_CLAIM] = propagated
        try:
            ttl = self._token_ttl()
            token = await (
                generate_jwt(self._config_service, claims) if ttl is None else generate_jwt(self._config_service, claims, ttl)
            )
        except Exception as exc:
            # Nothing was sent: the caller treats it as the service not serving (fallback, then a retry), never as
            # the file's fault, and the secrets read may succeed on the next attempt.
            raise ServiceUnavailableError(
                f"{self.service_name} could not mint its {self._service_scope.value} service token",
                service_name=self.service_name, delivered=False,
            ) from exc
        return {"Authorization": f"Bearer {token}"}

    async def _post_json(
        self,
        path: str,
        payload: dict,
        operation: str = "POST",
        org_id: str | None = None,
        *,
        retry_after_delivery: bool = True,
    ) -> httpx.Response:
        url = f"{self.service_url}{path}"
        body = json.dumps(payload).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            **await self._auth_headers(org_id),
        }
        # Starlette does not auto-decompress Content-Encoding: gzip request bodies,
        # so we never compress JSON request payloads here.
        return await self._request_with_retry(
            "POST", url, content=body, headers=headers, operation=operation,
            retry_after_delivery=retry_after_delivery,
        )

    async def _post_multipart(
        self,
        path: str,
        files: dict,
        data: dict,
        operation: str = "POST multipart",
        budget_seconds: float | None = None,
        org_id: str | None = None,
        read_timeout: float | None = None,
        extra_headers: dict[str, str] | None = None,
        resend_when_marked: str | None = None,
    ) -> httpx.Response:
        url = f"{self.service_url}{path}"
        return await self._request_with_retry(
            "POST", url, files=files, data=data, operation=operation,
            headers={**await self._auth_headers(org_id), **(extra_headers or {})},
            budget_seconds=budget_seconds,
            read_timeout=read_timeout,
            resend_when_marked=resend_when_marked,
        )

    async def _get_json(
        self, path: str, operation: str = "GET", org_id: str | None = None
    ) -> httpx.Response:
        url = f"{self.service_url}{path}"
        return await self._request_with_retry(
            "GET", url, operation=operation, headers=await self._auth_headers(org_id)
        )

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    async def health_check(self) -> bool:
        """Return True when the service responds with HTTP 200."""
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                response = await client.get(f"{self.service_url}/health")
                healthy = response.status_code == 200
                if healthy:
                    self.logger.info("[%s] health check OK", self.service_name)
                else:
                    self.logger.warning(
                        "[%s] health check returned %d", self.service_name, response.status_code
                    )
                return healthy
        except Exception as exc:
            # Imported here: error_class imports this module.
            from app.utils.error_class import log_failure

            # An outage is WARNING (unavailable, timeout), our bug ERROR; httpx's text can quote the URL.
            log_failure(self.logger, "service.health_check_failed", exc, include_error_text=False, upstream=self.service_name)
            return False
