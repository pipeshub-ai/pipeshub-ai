"""LLMGateway: the one path an indexing-time LLM call takes.

Every call holds a permit of one process-wide cap (across event loops), passes a circuit breaker
kept per model and endpoint, and is bounded by a ceiling on hangs. A provider that cannot serve
the call (unreachable, timing out, overloaded, still rate limiting after retries) raises
``ProviderUnavailableError``; an error that is the request's fault is re-raised unchanged and
does not count against the provider.

Where the process has bound a fleet Redis (``fleet_redis``; the indexing service does), the breaker is
the fleet's (``fleet_breaker``): every process shares one state per provider key and size class, a
half-open trial is a real request of a waiting job, and an unreadable Redis pauses the call. The outcome
of a call is judged from the wire (``wire``), not from the exception a wrapper raised. Without a bound
fleet Redis the per-process breaker below is used.
"""

import asyncio
import contextlib
import functools
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol, TypedDict, TypeVar, cast

import httpx

from app import platform_events
from app.capacity.admission import llm_slot as member_llm_slot
from app.core.org_context import spawn_in_request
from app.exceptions.non_retryable import NonRetryableError
from app.services.base_client import (
    DEFAULT_CIRCUIT_BREAKER_COOLDOWN,
    DEFAULT_CIRCUIT_BREAKER_THRESHOLD,
    CircuitBreaker,
)
from app.services.llm_gateway import model_budget, wire
from app.services.llm_gateway.adaptive_limit import AdaptiveLimit
from app.services.llm_gateway.fleet_breaker import (
    Admission,
    FleetBreaker,
    FleetBreakerUnavailable,
    Settlement,
    credential_of,
    provider_pk,
    size_class,
)
from app.services.llm_gateway.fleet_redis import get_fleet_redis
from app.services.llm_gateway.limiter import CallSlots
from app.services.llm_gateway.rate_bucket import Ticket
from app.services.llm_gateway.trial_lease import get_trial_renewer
from app.services.model_identity.call_context import peek_call_context
from app.services.model_identity.errors import (
    GatewayPolicyError,
    policy_error_from_exception,
    report_background_refusal,
)
from app.services.model_identity.workload import WorkloadClass
from app.services.spend_guard.retry_policy import (
    MAX_ATTEMPTS,
    RETRY,
    RETRY_AFTER_BEYOND_BUDGET,
    RetryBudget,
    RetryKind,
    decide_retry,
    process_retry_budget,
)
from app.utils.embedding_retry import is_quota_exhausted
from app.utils.indexing_metrics import note_llm_call, note_rate_limit_retry
from app.utils.llm import LLMUnavailableError, is_provider_unavailable

# A ceiling on hangs, not a latency target: self-hosted models legitimately take minutes on long
# inputs, and a tight bound would turn slowness into an outage. Below the classify stage budget.
CALL_TIMEOUT_S = 600.0
# The half-open breaker's synthetic request: what it asks and how long it may take. No output cap is passed: the name of the
# cap differs by wrapper (some refuse ``max_tokens`` before anything is sent), and a one-word prompt gets a short answer.
PROBE_MESSAGE = "ping"


def probe_message(cls: str) -> str:
    """The probe's input for a size class: a large call's probe is as large as the smallest large call, since a provider that
    fails large bodies must not be found healthy by a tiny request (the class is the breaker's, and a probe that does not
    look like the calls it stands for would close it)."""
    from app.services.llm_gateway.fleet_breaker import LARGE, SMALL_CALL_TOKENS

    return PROBE_MESSAGE + (" ping" * (SMALL_CALL_TOKENS * 4 // 5 + 1) if cls == LARGE else "")
PROBE_TIMEOUT_S = 60.0
# Attempts per logical call: the one retry layer of a paid call (``spend_guard.retry_policy``); SDK clients retry nothing.
RATE_LIMIT_ATTEMPTS = MAX_ATTEMPTS
# How long a paused job waits when the breaker's Redis cannot be read, and how often a trial renews its lease.
CONTROLS_UNAVAILABLE_RETRY_S = 30.0
TRIAL_LEASE_RENEW_S = 20.0  # the fallback renewal task's interval (the renewer has its own, in trial_lease)
# How long one call lets others go first before its work is put back in the queue, and when it is asked again then.
BUDGET_WAIT_MAX_S = 240.0
BUDGET_RETRY_S = 60.0
_TOO_MANY_REQUESTS = 429
_SERVER_ERROR = 500
_RATE_LIMIT_MARKERS = ("rate limit", "rate_limit", "429", "too many requests", "quota exceeded")

_R = TypeVar("_R")

_call_site: ContextVar[str] = ContextVar("llm_call_site", default="indexing")
# The stage job the calls inside a block belong to (its state key): the fleet breaker's waiting set
# and trial fairness are per job. Calls made outside any job carry none.
_job_key: ContextVar[str] = ContextVar("llm_job_key", default="")
_IMAGE_TOKENS = 1500


class ProviderUnavailableError(LLMUnavailableError):
    """The provider could not serve the call, or its circuit is open. Wait and try again.

    ``sent`` says whether a request reached the wire (an open circuit is a refusal, not a send);
    ``trial`` and ``chargeable`` say how a pause budget counts it (see ``LLMUnavailableError``).
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        retry_after: float | None = None,
        sent: bool = True,
        trial: bool = False,
        chargeable: bool = False,
        pk: str | None = None,
        size_class: str | None = None,
        requests: int | None = None,
        charged: int | None = None,
    ) -> None:
        super().__init__(
            message, retry_after=retry_after, sent=sent, trial=trial, chargeable=chargeable, pk=pk,
            size_class=size_class, requests=requests, charged=charged,
        )
        self.provider = provider
        trace = _job_trace.get()
        if trace is not None:
            trace.note_unavailable(pk, size_class, provider)


class RateLimited(ProviderUnavailableError):
    """The provider asked for a longer wait than this call may spend (its Retry-After beyond what is left of the
    call's sleep allowance). Nothing was slept; the caller defers the work for ``retry_after`` seconds."""

    # Read by ``provider_rate_limit_wait`` (a duck-typed marker, so the deferral code needs no import of the gateways).
    rate_limited = True


class Invocable(Protocol):
    async def ainvoke(self, value: Any, /, **kwargs: Any) -> Any: ...  # noqa: ANN401 - LangChain runnables take and return Any


class ProviderHealth(TypedDict):
    state: str
    retry_after: float | None


class GatewayHealth(TypedDict):
    limit: int
    in_use: int
    waiting: int
    providers: dict[str, ProviderHealth]


class SlotHealth(TypedDict):
    """The /health ``indexing_llm`` block: numbers only, so no exception text can reach it."""

    slots: int
    slots_max: int  # what the cap may grow to; the cap itself when it is fixed
    in_use: int
    waiting: int
    acquired: int
    rate_limit_retries: int
    wait_s_total: float
    hold_s_total: float
    wait_s_mean: float
    hold_s_mean: float


def provider_key(llm: object) -> str:
    """The model and endpoint a call goes to, for its breaker and metrics (never its credentials).

    Per model, not per endpoint: an overloaded model, one deployment's rate limit or a retired
    model fails that model while the others on the endpoint, and other orgs' models, still serve.
    """
    model = getattr(llm, "model_name", None) or getattr(llm, "model", None) or getattr(llm, "model_id", None) or "?"
    endpoint = (
        getattr(llm, "openai_api_base", None) or getattr(llm, "base_url", None)
        or getattr(llm, "azure_endpoint", None) or getattr(llm, "endpoint_url", None) or ""
    )
    key = f"{type(llm).__name__}:{model}"
    return f"{key}@{endpoint}" if endpoint else key


@contextmanager
def llm_call_site(name: str) -> Generator[None, None, None]:
    """Name the calls made inside this block (metrics label)."""
    token = _call_site.set(name)
    try:
        yield
    finally:
        _call_site.reset(token)


def current_call_site() -> str:
    return _call_site.get()


@dataclass
class ScopeTally:
    """One provider key and size class's share of a stage run's failures."""

    charged: int = 0
    trials: int = 0
    unavailable: int = 0
    label: str | None = None


# What a remote service reports of the calls it made for a job (the Extraction service's ``usage``).
JobUsage = dict[str, Any]


@dataclass
class JobTrace:
    """What the model calls of one stage run cost, for its pause budget, counted where each thing happens.

    * Failed sends (the budget's sends): by the run's ``SendMeter`` in the wire hooks, plus what a remote service
      reports it made for this job (``note_remote``). Successful requests are not sends of a pause.
    * Charged sends and trials: one per failed attempt, kept per ``(pk, size class)`` (``note_attempt``), so a later
      attempt or a call on another key never overwrites them.
    * Which key the pause is about: the one charged most (the latest to be unavailable on a tie, or when none is).
    """

    meter: wire.SendMeter = field(default_factory=wire.SendMeter)
    tallies: dict[tuple[str, str], ScopeTally] = field(default_factory=dict)
    unavailable: int = 0
    _latest: tuple[str, str] | None = None
    # How long the last failed request took, for the backoff (a provider slow to fail gets longer).
    failed_latency_s: float | None = None
    # Requests our own code cut off while they were in flight (a cancelled sibling, a deadline): not failures of the provider.
    abandoned: int = 0

    def _tally(self, pk: str | None, cls: str | None, label: str | None) -> ScopeTally | None:
        if not pk or not cls:
            return None
        tally = self.tallies.setdefault((pk, cls), ScopeTally())
        tally.label = label or tally.label
        return tally

    def note_attempt(self, pk: str | None, cls: str | None, label: str | None, *, chargeable: bool, trial: bool) -> None:
        """A failed attempt on the wire: a trial is never charged."""
        tally = self._tally(pk, cls, label)
        if tally is None:
            return
        tally.trials += 1 if trial else 0
        tally.charged += 1 if chargeable and not trial else 0

    def note_unavailable(self, pk: str | None, cls: str | None, label: str | None) -> None:
        """A call ended because the provider could not serve it (refused, failed or the sends were used)."""
        self.unavailable += 1
        tally = self._tally(pk, cls, label)
        if tally is not None:
            tally.unavailable += 1
            self._latest = (pk, cls)  # type: ignore[assignment]

    def note_remote(self, usage: JobUsage | None) -> None:
        """Add what a remote service reports it spent for this job (its own trace's ``usage``)."""
        if not isinstance(usage, dict):
            return

        def count(name: str) -> int:
            value = usage.get(name)
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

        self.meter.failed += count("failed")
        scopes = usage.get("scopes")
        if isinstance(scopes, list) and scopes:
            # Per key: a request whose calls fell on two keys or size classes charges each its own.
            before = self.unavailable
            for entry in scopes:
                if isinstance(entry, dict):
                    self._note_remote_scope(entry)
            # Unavailability no key accounts for (a call with no key, or the caller's own 424 rule) still counts.
            for _ in range(max(0, count("unavailable") - (self.unavailable - before))):
                self.note_unavailable(None, None, None)
            return
        self._note_remote_scope(usage)

    def _note_remote_scope(self, entry: dict[str, Any]) -> None:
        def count(name: str) -> int:
            value = entry.get(name)
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

        tally = self._tally(entry.get("pk"), entry.get("size_class"), entry.get("provider"))
        if tally is not None:
            tally.charged += count("charged")
            tally.trials += count("trials")
        for _ in range(count("unavailable")):
            self.note_unavailable(entry.get("pk"), entry.get("size_class"), entry.get("provider"))

    @property
    def requests(self) -> int:
        return self.meter.failed

    @property
    def charged(self) -> int:
        return sum(t.charged for t in self.tallies.values())

    @property
    def trials(self) -> int:
        return sum(t.trials for t in self.tallies.values())

    def scope(self) -> tuple[str, str] | None:
        if not self.tallies:
            return None
        return max(self.tallies, key=lambda key: (self.tallies[key].charged, key == self._latest))

    def usage(self) -> JobUsage:
        """This trace as a remote caller adds it to its own (``note_remote``)."""
        scope = self.scope()
        tally = self.tallies.get(scope) if scope else None
        return {
            "failed": self.requests, "charged": self.charged, "trials": self.trials, "unavailable": self.unavailable,
            "pk": scope[0] if scope else None, "size_class": scope[1] if scope else None,
            "provider": tally.label if tally else None,
            # Each key's own share: a caller adds these, not the totals above, to its own trace.
            "scopes": [
                {"pk": pk, "size_class": cls, "provider": t.label, "charged": t.charged, "trials": t.trials,
                 "unavailable": t.unavailable}
                for (pk, cls), t in self.tallies.items()
            ],
        }

    def pause_fields(self) -> dict[str, Any]:
        """``StageResult`` fields of a PAUSED outcome; empty when no call of the run was unavailable."""
        if not self.unavailable:
            return {}
        scope = self.scope()
        tally = self.tallies.get(scope) if scope else None
        return {
            "sent": self.requests > 0,
            "requests": self.requests,
            "trial": self.trials > 0,
            "chargeable": self.charged > 0,
            "charged": self.charged,
            "provider_pk": scope[0] if scope else None,
            "size_class": scope[1] if scope else None,
            "provider_label": tally.label if tally else None,
            "latency_s": self.failed_latency_s,
        }


_job_trace: ContextVar[JobTrace | None] = ContextVar("llm_job_trace", default=None)


@contextmanager
def llm_job(job_key: str, *, allowance: int | None = None) -> Generator[JobTrace, None, None]:
    """Attribute the calls made inside this block to one stage job (its state key). ``allowance``: the failed sends
    the job's pause budget has left; a request beyond it is refused before it is sent (None: no bound)."""
    trace = JobTrace(meter=wire.SendMeter(allowance=allowance))
    key_token = _job_key.set(job_key)
    trace_token = _job_trace.set(trace)
    try:
        with wire.metered(trace.meter):
            yield trace
    finally:
        _job_trace.reset(trace_token)
        _job_key.reset(key_token)


def _note_failed_sends(count: int) -> None:
    meter = wire.current_meter()
    if meter is not None and count > 0:
        meter.failed += count


def _no_slot() -> None:
    return None


def current_job_key() -> str:
    return _job_key.get()


def current_job_trace() -> JobTrace | None:
    return _job_trace.get()


def current_pause_fields() -> dict[str, Any]:
    """The run's pause fields (``JobTrace.pause_fields``); empty outside a stage job or when nothing was unavailable."""
    trace = _job_trace.get()
    return trace.pause_fields() if trace is not None else {}


def estimate_tokens(messages: object) -> int:
    """A rough input size of a call, for its size class: a quarter of a character per token, an image a fixed cost."""

    def calls(value: object) -> int:
        # Tool calls a message carries (arguments included) are sent with it, whatever its content.
        return len(str(value)) // 4 if value else 0

    def size(part: object) -> int:
        if isinstance(part, str):
            return len(part) // 4
        if isinstance(part, dict):
            kind = part.get("type")
            if kind in ("image", "image_url", "input_image"):
                return _IMAGE_TOKENS
            text = part.get("text")
            if isinstance(text, str):
                return len(text) // 4 + calls(part.get("tool_calls"))
            return len(str(part)) // 4
        content = getattr(part, "content", None)
        tool_calls = getattr(part, "tool_calls", None)
        if content is not None or tool_calls:
            return (size(content) if content is not None else 0) + calls(tool_calls)
        if isinstance(part, (list, tuple)):
            return sum(size(p) for p in part)
        if part is None or isinstance(part, (int, float, bool)):
            return 0
        # a tool schema, a structured-output schema, any other object the model is shown
        return len(str(part)) // 4

    try:
        return size(messages)
    except Exception:
        return 0


def _is_background_call() -> bool:
    """An unbound call goes out as the service (``Workload.SYSTEM``), so it counts as background."""
    ctx = peek_call_context()
    return ctx is None or ctx.workload_class is WorkloadClass.BACKGROUND


def _is_timeout(exc: BaseException) -> bool:
    """A timeout somewhere in the chain: the call hung, and a hang is never sent again."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, httpx.TimeoutException)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_throttle(exc: BaseException, policy: GatewayPolicyError | None, seen: wire.WireOutcome) -> bool:
    """Whether the failed attempt was a throttle. The wire status decides when one was seen (only a 429 is); the text of the
    error is read only when no status is known (a model that could not be hooked), because a 400's body can mention "429"."""
    if policy is not None:
        return policy.retryable
    if seen.status is not None:
        return seen.status == _TOO_MANY_REQUESTS
    return _is_rate_limited(exc, None)


def _is_rate_limited(exc: BaseException, policy: GatewayPolicyError | None = None) -> bool:
    # A budget or model-access refusal from the gateway looks like a 429 or 4xx but
    # comes back unchanged however often it is retried.
    if policy is not None:
        return policy.retryable
    if getattr(exc, "status_code", None) == _TOO_MANY_REQUESTS:
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _RATE_LIMIT_MARKERS)


def _record_tokens(call_site: str, result: object) -> None:
    usage: object = getattr(result, "usage_metadata", None)
    if not isinstance(usage, dict):
        return
    counts = cast("dict[str, object]", usage)
    for direction, usage_key in (("input", "input_tokens"), ("output", "output_tokens")):
        count = counts.get(usage_key)
        if isinstance(count, int) and count > 0:
            platform_events.emit("llm.tokens.used", call_site=call_site, direction=direction, count=float(count))


class LLMGateway:
    def __init__(
        self,
        limit: int,
        *,
        logger: logging.Logger | None = None,
        failure_threshold: int = DEFAULT_CIRCUIT_BREAKER_THRESHOLD,
        cooldown_seconds: float = DEFAULT_CIRCUIT_BREAKER_COOLDOWN,
        retry_budget: RetryBudget | None = None,
        ceiling: int | None = None,
    ) -> None:
        """``ceiling`` above ``limit`` lets the cap grow while the provider serves every call (``AdaptiveLimit``)."""
        super().__init__()
        self._retry_budget = retry_budget if retry_budget is not None else RetryBudget()
        self._limiter = CallSlots(limit)
        self._adaptive = AdaptiveLimit(self._limiter, ceiling=ceiling) if ceiling is not None and ceiling > limit else None
        self._logger = logger or logging.getLogger(__name__)
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()
        self._rate_limit_retries = 0
        # Trials that outlived their caller (``_run_trial``), held until they settle: the loop keeps only weak references.
        self._orphan_trials: set[asyncio.Task[None]] = set()

    @property
    def limiter(self) -> CallSlots:
        return self._limiter

    def breaker(self, provider: str) -> CircuitBreaker:
        with self._lock:
            breaker = self._breakers.get(provider)
            if breaker is None:
                breaker = CircuitBreaker(
                    f"llm:{provider}", self._failure_threshold, self._cooldown_seconds, logger=self._logger
                )
                self._breakers[provider] = breaker
            return breaker

    def stats(self) -> GatewayHealth:
        with self._lock:
            breakers = dict(self._breakers)
        return {
            "limit": self._limiter.limit,
            "in_use": self._limiter.in_use,
            "waiting": self._limiter.waiting,
            "providers": {key: {"state": b.state, "retry_after": b.retry_after()} for key, b in breakers.items()},
        }

    def slot_stats(self) -> SlotHealth:
        """Use of the cap: long waits with steady hold times mean the cap binds; rising hold times
        or rate-limit retries mean the provider does."""
        timings = self._limiter.timings()
        with self._lock:
            retries = self._rate_limit_retries
        return {
            "slots": self._limiter.limit,
            "slots_max": self._adaptive.ceiling if self._adaptive is not None else self._limiter.limit,
            "in_use": self._limiter.in_use,
            "waiting": self._limiter.waiting,
            "acquired": timings.acquired,
            "rate_limit_retries": retries,
            "wait_s_total": round(timings.wait_s, 1),
            "hold_s_total": round(timings.hold_s, 1),
            "wait_s_mean": round(timings.wait_s / timings.acquired, 3) if timings.acquired else 0.0,
            # In-flight calls have not added their hold time yet, so they must not dilute the mean.
            "hold_s_mean": round(timings.hold_s / timings.released, 3) if timings.released else 0.0,
        }

    def _note_answer(self, seen: wire.WireOutcome, seconds: float, site: str) -> None:
        """A served call, for the cap's size. One whose SDK repeated a refused request inside it was refused first."""
        if self._adaptive is None:
            return
        if seen.requests > 1:
            self._adaptive.refused()
        else:
            self._adaptive.served(seconds, site)

    def note_rate_limit_retry(self) -> None:
        if self._adaptive is not None:
            self._adaptive.refused()  # also a caller that holds the permit itself (``indexing_llm_slot``)
        with self._lock:
            self._rate_limit_retries += 1
        note_rate_limit_retry()

    async def invoke(
        self,
        runnable: Invocable,
        messages: Any,  # noqa: ANN401
        *,
        provider: str,
        call_site: str | None = None,
        timeout: float | None = None,
        **invoke_kwargs: Any,  # noqa: ANN401 - forwarded to the model (config, max_tokens, ...)
    ) -> Any:  # noqa: ANN401
        """``timeout`` is the caller's own budget per call, once the permit is held (waiting for
        the permit is backpressure, not a hung call). It is raised as ``TimeoutError`` and not
        counted against the provider; only the hang ceiling (``CALL_TIMEOUT_S``) is."""
        return await self.call(
            lambda: runnable.ainvoke(messages, **invoke_kwargs),
            provider=provider,
            call_site=call_site,
            timeout=timeout,
            est_tokens=estimate_tokens(messages),
            credential=credential_of(runnable),
            probe=lambda cls: runnable.ainvoke(probe_message(cls), **{k: v for k, v in invoke_kwargs.items() if k == "config"}),
            hooked=wire.is_observable(runnable),
            budget=model_budget.budget_of(runnable),
        )

    async def call(
        self,
        make_call: Callable[[], Awaitable[_R]],
        *,
        provider: str,
        call_site: str | None = None,
        timeout: float | None = None,
        est_tokens: int = 0,
        credential: str = "",
        probe: Callable[[str], Awaitable[Any]] | None = None,
        hooked: bool = False,
        budget: model_budget.ModelBudget | None = None,
    ) -> _R:
        """``invoke`` for a call that is not a LangChain runnable (an agent-loop transport turn).

        ``make_call`` starts one attempt; it is called again for a rate-limit retry.
        ``est_tokens`` is the call's input size, for its size class (small up to 2k tokens, else large).
        ``budget`` is what the model's calls share with chat (``model_budget``); None is the process's cap alone.
        """
        site = call_site or current_call_site()
        caller_budget = timeout is not None and 0 < timeout < CALL_TIMEOUT_S
        call_timeout = timeout if caller_budget else CALL_TIMEOUT_S
        fleet = self._fleet()
        pk = provider_pk(provider, credential)
        cls = size_class(est_tokens)
        job = current_job_key()
        trace = _job_trace.get()
        lane = model_budget.call_class(site, in_job=trace is not None)
        sent_any = False
        requests_total = 0
        charged_total = 0
        slept_total = 0.0
        breaker = self.breaker(provider)
        # Per-process breaker, only where no fleet Redis is bound. The one caller allowed through after a cooldown
        # makes the real call as the probe: a health endpoint cannot tell whether the provider serves completions.
        process_probe = fleet is None and breaker.should_attempt_probe()
        if fleet is None and not process_probe and breaker.is_open:
            platform_events.emit("llm.call.finished", call_site=site, outcome="circuit_open")
            raise ProviderUnavailableError(
                f"{provider} is failing; not calling it until its cooldown ends",
                provider=provider,
                retry_after=breaker.retry_after(),
                sent=False,
            )
        # Inside a stage job the retry is the requeue, after the job's backoff (``pause_budget``): one request per call,
        # so the job's sends are separated by waits that hold no worker slot and no permit.
        max_attempts = 1 if trace is not None else RATE_LIMIT_ATTEMPTS
        for attempt in range(max_attempts):
            release_slot = await self._acquire_run_slot(
                provider, site, pk, cls, sent_any=sent_any, requests=requests_total, charged=charged_total
            )
            policy: GatewayPolicyError | None = None
            decision = None
            admission = None
            lease = None
            try:
                async with self._turn(
                    budget, lane, est_tokens, provider, site, pk, cls, sent_any=sent_any, requests=requests_total, charged=charged_total
                ) as (ticket, call_log), self._member_slot(
                    provider, pk, cls, sent_any=sent_any, requests=requests_total, charged=charged_total
                ):
                    # Admitted with the slot held, right before the request: a call that waited for a slot while others
                    # opened the breaker must see the breaker as it is now.
                    if fleet is None and not (process_probe and attempt == 0) and breaker.is_open:
                        # The per-process breaker, as it is now: a failure settled since the last check (or while this call
                        # waited for a slot) may have opened it. The probe's owner is let through once.
                        platform_events.emit("llm.call.finished", call_site=site, outcome="circuit_open")
                        raise ProviderUnavailableError(
                            f"{provider} is failing; not calling it until its cooldown ends",
                            provider=provider,
                            retry_after=breaker.retry_after(),
                            sent=sent_any,
                            chargeable=charged_total > 0,
                            charged=charged_total,
                            requests=requests_total,
                        )
                    if fleet is not None:
                        admission = await self._admit(
                            fleet, provider, pk, cls, job, site, sent_any=sent_any, requests=requests_total,
                            charged=charged_total,
                        )
                        if admission.trial and probe is not None and trace is not None:
                            # The half-open trial of a stage job is a synthetic request: the document's own request waits
                            # until the key is known to serve, and is then an ordinary send (``_probe``).
                            admission = await self._probe(
                                fleet, provider, pk, cls, job, site, admission, probe, sent_any=sent_any,
                                requests=requests_total, charged=charged_total,
                            )
                    # The per-process breaker's half-open probe is a trial too: one request decides it, none is repeated.
                    trial = (admission is not None and admission.trial) or (process_probe and attempt == 0)
                    lease = self._start_lease(fleet, pk, cls, admission) if trial and fleet and admission else None
                    with wire.wire_scope() as seen, model_budget.paced_call() as paced:
                        try:
                            started = asyncio.get_running_loop().time()
                            if call_log is not None:
                                call_log.sent()
                            if trial:
                                result = await self._run_trial(
                                    asyncio.wait_for(make_call(), call_timeout),
                                    functools.partial(
                                        self._cut_off_call_outcome, seen, started=started, call_timeout=call_timeout,
                                        caller_budget=caller_budget,
                                    ),
                                    functools.partial(self._settle_orphan, fleet, breaker, pk, cls, admission, provider),
                                    lease,
                                )
                            else:
                                result = await asyncio.wait_for(make_call(), call_timeout)
                        except NonRetryableError:
                            # Neither the provider's failure nor one to retry: the caller must not fall back.
                            platform_events.emit("llm.call.finished", call_site=site, outcome="error")
                            sent_any = sent_any or seen.sent
                            _note_failed_sends(max(0, seen.requests - 1))
                            await self._settle_outcome(
                                fleet, breaker, pk, cls, admission, wire.OK_UNRATED if seen.sent else wire.UNSENT
                            )
                            raise
                        except asyncio.CancelledError:
                            # Cut off by our own code (a sibling's failure, a deadline, a shutdown): the provider did not
                            # fail, so these requests are not sends. They are kept apart (``JobTrace.abandoned``); a run
                            # whose own deadline ends a hang charges them there (``StageJobHandler``).
                            if trace is not None:
                                trace.abandoned += seen.requests
                            if trial:
                                lease = None  # the trial's request runs on, and its lease ends when it settles
                            raise
                        except Exception as exc:
                            if seen.allowance_refused:
                                sent_any = sent_any or seen.sent
                                requests_total += seen.requests
                                _note_failed_sends(seen.requests)
                                charged_total += await self._end_refused_attempt(
                                    fleet, breaker, pk, cls, admission, seen, trace, provider
                                )
                                platform_events.emit("llm.call.finished", call_site=site, outcome="sends_used")
                                raise self._sends_used(
                                    provider, pk, cls, sent_any=sent_any, requests=requests_total, charged=charged_total
                                ) from exc
                            caller_expired = self._caller_expired(exc, started, call_timeout, caller_budget=caller_budget)
                            policy = policy_error_from_exception(exc)
                            if policy is not None and _is_background_call():
                                report_background_refusal(policy)
                            judged = self._judge(seen, exc, policy, caller_expired=caller_expired)
                            if trace is not None:
                                trace.failed_latency_s = asyncio.get_running_loop().time() - started
                            sent_any = sent_any or seen.sent or judged == wire.FAIL
                            # A 429 that came back with no request on the wire (absorbed before it reached the model) is not a send, but only where
                            # the client is observed: with no wire hooks an unsent request cannot be told from an unobserved one,
                            # and a real 429 must count.
                            if budget is not None and _is_throttle(exc, policy, seen):
                                budget.refused(seen.retry_after, ticket)
                                if call_log is not None:
                                    call_log.outcome = "refused"
                            throttled_unsent = hooked and not seen.sent and _is_throttle(exc, policy, seen)
                            failed_here = seen.requests or (1 if judged == wire.FAIL and not throttled_unsent else 0)
                            requests_total += failed_here
                            provider_failed = judged in (wire.FAIL, wire.NEUTRAL)
                            _note_failed_sends(failed_here if provider_failed else max(0, seen.requests - 1))
                            retry_after = seen.retry_after
                            if retry_after is None and policy is not None:
                                retry_after = policy.retry_after
                            kind = self._retry_kind(
                                exc, policy, seen, judged, trial=trial, caller_expired=caller_expired
                            )
                            decision = decide_retry(
                                attempt=attempt, kind=kind, budget=self._retry_budget, retry_after_s=retry_after,
                                slept_s=slept_total, max_attempts=max_attempts,
                            )
                            # Requests an SDK retried inside this attempt failed too: each is settled and charged
                            # on its own, before the attempt's own outcome.
                            charged_total += await self._settle_retried(
                                fleet, breaker, pk, cls, admission, seen, trace, provider
                            )
                            settlement = await self._settle_outcome(fleet, breaker, pk, cls, admission, judged)
                            if self._adaptive is not None and (judged == wire.FAIL or throttled_unsent):
                                self._adaptive.refused()
                            if judged == wire.FAIL:
                                # Each failed attempt is charged on its own settlement: a later, unchargeable one
                                # does not take back the charge of an earlier one.
                                chargeable = bool(settlement and settlement.chargeable and not trial)
                                charged_total += 1 if chargeable else 0
                                if trace is not None:
                                    trace.note_attempt(pk, cls, provider, chargeable=chargeable, trial=trial)
                            if not decision.retry:
                                self._raise_for(
                                    exc, judged, provider, site, breaker, admission, settlement, pk, cls,
                                    sent_any=sent_any, requests=requests_total, charged=charged_total,
                                    rate_limited_after=self._deferral_wait(exc, policy, seen, decision.reason, retry_after),
                                )
                        else:
                            sent_any = sent_any or seen.sent
                            _note_failed_sends(max(0, seen.requests - 1))
                            charged_total += await self._settle_retried(
                                fleet, breaker, pk, cls, admission, seen, trace, provider
                            )
                            await self._settle_outcome(fleet, breaker, pk, cls, admission, wire.OK)
                            if budget is not None:
                                if _TOO_MANY_REQUESTS in seen.statuses:
                                    budget.refused(None)  # the SDK repeated a refused request
                                if ticket is not None:
                                    budget.settle(lane, ticket, paced.units)
                            if call_log is not None:
                                call_log.outcome, call_log.units = "ok", paced.units
                            if self._adaptive is not None:
                                self._note_answer(seen, asyncio.get_running_loop().time() - started, site)
                            self._retry_budget.refund()
                            platform_events.emit("llm.circuit.changed", provider=provider, open=False)
                            note_llm_call()
                            platform_events.emit("llm.call.finished", call_site=site, outcome="ok")
                            _record_tokens(site, result)
                            return result
            finally:
                release_slot()
                if lease is not None:
                    lease()
            assert decision is not None and decision.retry
            if decision.kind is RetryKind.THROTTLE:
                self.note_rate_limit_retry()
                platform_events.emit("llm.call.finished", call_site=site, outcome="rate_limited")
            else:
                platform_events.emit("llm.call.finished", call_site=site, outcome="transient_retry")
            # Full jitter (or the provider's Retry-After, when longer), outside the permit: lock-step retries are what
            # keep a provider at its limit.
            slept_total += decision.delay_s
            await asyncio.sleep(decision.delay_s)
        raise AssertionError("unreachable: the last attempt returns or raises")

    @contextlib.asynccontextmanager
    async def _turn(
        self, budget: model_budget.ModelBudget | None, lane: str, units: int, provider: str, site: str, pk: str, cls: str, *,
        sent_any: bool, requests: int, charged: int,
    ) -> AsyncIterator[tuple[Ticket | None, model_budget.CallLog | None]]:
        """A slot of the process's cap together with a go of the model's shared budget. Classification takes a slot after every
        waiting indexing call. A call told to wait gives its slot back first, so it keeps nobody from the provider."""
        last = lane == model_budget.CLASSIFY
        if budget is None:
            async with self._limiter.slot(last=last):
                yield None, None
            return
        log = model_budget.CallLog(lane, budget.tag, site)
        deadline = time.monotonic() + BUDGET_WAIT_MAX_S
        line = budget.line(lane)
        await line.acquire()
        in_line = True
        try:
            while True:
                async with self._limiter.slot(last=last):
                    answer = await budget.admit(lane, units)
                    if self._adaptive is not None:
                        if answer.refused:
                            self._adaptive.refused()  # another process may have met the refusal
                        # With a configured limit the bucket's shares leave the room; without one the calls in flight do.
                        self._adaptive.queries(answer.queries and not answer.limited)
                    if answer.go:
                        line.release()
                        in_line = False
                        if answer.wait_s > 0:
                            await asyncio.sleep(answer.wait_s)
                        log.granted()
                        try:
                            yield answer.ticket, log
                        finally:
                            log.answered()
                        return
                log.refusals += 1
                if time.monotonic() + answer.wait_s > deadline:
                    platform_events.emit("llm.call.finished", call_site=site, outcome="budget_wait")
                    log.outcome = "deferred"
                    log.answered()
                    raise RateLimited(
                        f"{provider}: other calls use the model's rate limit; this one is asked again later",
                        provider=provider, retry_after=BUDGET_RETRY_S, sent=sent_any, chargeable=charged > 0, charged=charged,
                        pk=pk, size_class=cls, requests=requests,
                    )
                await asyncio.sleep(answer.wait_s)
        finally:
            if in_line:
                line.release()

    @contextlib.asynccontextmanager
    async def _member_slot(
        self, provider: str, pk: str, cls: str, *, sent_any: bool, requests: int, charged: int
    ) -> AsyncIterator[None]:
        """The container's member LLM slot for one call. When the wait for it runs out, the caller sees the outage it
        already handles (nothing was sent), not a raw ledger timeout."""
        from app.capacity.member_budget import AdmissionTimeout

        stack = contextlib.AsyncExitStack()
        try:
            await stack.enter_async_context(member_llm_slot())
        except AdmissionTimeout as exc:
            raise ProviderUnavailableError(
                f"{provider}: no LLM slot came free in this container; not calling the model",
                provider=provider, sent=sent_any, chargeable=charged > 0, pk=pk, size_class=cls,
                requests=requests, charged=charged,  # what the job's earlier attempts already sent and were charged
            ) from exc
        async with stack:
            yield

    # ---- the job's sends -----------------------------------------------------------------------

    async def _acquire_run_slot(
        self, provider: str, site: str, pk: str, cls: str, *, sent_any: bool, requests: int, charged: int
    ) -> Callable[[], None]:
        """Before an attempt: take a slot against the job's allowance, and return the function that gives it back.

        A job whose pause budget has no failed sends left sends nothing more. While its siblings' requests in flight could
        still use up the allowance (they may fail), this call waits for them instead of putting a request on the wire beside
        them; if they succeed it goes on, if one fails the allowance is spent and the call is refused."""
        meter = wire.current_meter()
        if meter is None or meter.allowance is None:
            return _no_slot
        while meter.allowance - meter.failed - meter.inflight <= 0:
            if meter.inflight == 0:
                platform_events.emit("llm.call.finished", call_site=site, outcome="sends_used")
                raise self._sends_used(provider, pk, cls, sent_any=sent_any, requests=requests, charged=charged)
            await meter.wait_for_release()
        meter.inflight += 1
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                meter.release_slot()

        return release

    @staticmethod
    def _sends_used(provider: str, pk: str, cls: str, *, sent_any: bool, requests: int, charged: int) -> "ProviderUnavailableError":
        return ProviderUnavailableError(
            f"{provider}: this job has used the sends its pause budget allows; not calling the model",
            provider=provider,
            sent=sent_any,
            chargeable=charged > 0,
            charged=charged,
            pk=pk,
            size_class=cls,
            requests=requests,
        )

    async def _settle_retried(
        self, fleet: FleetBreaker | None, breaker: CircuitBreaker, pk: str, cls: str, admission: Admission | None,
        seen: wire.WireOutcome, trace: JobTrace | None, provider: str,
    ) -> int:
        """Settle as failures the requests an SDK retried inside one attempt (every request but the last: an SDK retries
        only a failure), each on its own, and return how many were chargeable. A half-open trial carries one outcome for
        the fleet, so its retried requests are counted as sends but not settled again."""
        retried = max(0, seen.requests - 1)
        if retried == 0 or (admission is not None and admission.trial):
            return 0
        charged = 0
        for _ in range(retried):
            settlement = await self._settle_outcome(fleet, breaker, pk, cls, admission, wire.FAIL)
            chargeable = bool(settlement and settlement.chargeable)
            charged += 1 if chargeable else 0
            if trace is not None:
                trace.note_attempt(pk, cls, provider, chargeable=chargeable, trial=False)
        return charged

    async def _end_refused_attempt(
        self, fleet: FleetBreaker | None, breaker: CircuitBreaker, pk: str, cls: str, admission: Admission | None,
        seen: wire.WireOutcome, trace: JobTrace | None, provider: str,
    ) -> int:
        """An attempt whose next request the send meter refused: the requests it did send were retried, so they all failed,
        each settled and charged on its own like any failed attempt; a trial that never got its answer is handed back.
        Returns how many of them were chargeable."""
        if admission is not None and admission.trial and fleet is not None:
            await self._release_trial(fleet, pk, cls, admission.token)
            return 0
        if not seen.sent:
            return 0
        charged = await self._settle_retried(fleet, breaker, pk, cls, admission, seen, trace, provider)
        settlement = await self._settle_outcome(fleet, breaker, pk, cls, admission, wire.FAIL)
        chargeable = bool(settlement and settlement.chargeable)
        if trace is not None:
            trace.note_attempt(pk, cls, provider, chargeable=chargeable, trial=False)
        return charged + (1 if chargeable else 0)

    # ---- the fleet breaker ---------------------------------------------------------------------

    def _fleet(self) -> FleetBreaker | None:
        handle = get_fleet_redis()
        return FleetBreaker(handle) if handle is not None else None

    async def _admit(
        self, fleet: FleetBreaker, provider: str, pk: str, cls: str, job: str, site: str, *, sent_any: bool, requests: int,
        charged: int = 0,
    ) -> Admission:
        try:
            admission = await fleet.admit(pk, cls, job)
        except FleetBreakerUnavailable as exc:
            # The control plane cannot be read: pause rather than spend unobserved.
            platform_events.emit("llm.call.finished", call_site=site, outcome="controls_unavailable")
            raise ProviderUnavailableError(
                f"{provider}: the circuit breaker state could not be read ({exc}); not calling the model",
                provider=provider,
                retry_after=CONTROLS_UNAVAILABLE_RETRY_S,
                sent=sent_any,
                chargeable=charged > 0,
                charged=charged,
                pk=pk,
                size_class=cls,
                requests=requests,
            ) from exc
        if not admission.allowed:
            if self._adaptive is not None:
                self._adaptive.refused()  # the breaker is the fleet's: another process may have met the refusal
            platform_events.emit("llm.call.finished", call_site=site, outcome="circuit_open")
            platform_events.emit("llm.circuit.changed", provider=provider, open=True)
            raise ProviderUnavailableError(
                f"{provider} is failing; not calling it until its cooldown ends",
                provider=provider,
                retry_after=admission.retry_after_s,
                sent=sent_any,
                chargeable=charged > 0,
                charged=charged,
                pk=pk,
                size_class=cls,
                requests=requests,
            )
        return admission

    async def _probe(
        self, fleet: FleetBreaker, provider: str, pk: str, cls: str, job: str, site: str, admission: Admission,
        probe: Callable[[str], Awaitable[Any]], *, sent_any: bool, requests: int, charged: int,
    ) -> Admission:
        """Decide a half-open breaker with a synthetic request instead of a document's: it is outside the job's sends,
        and a failure leaves the document unsent. Returns the admission for the document's own request (the breaker is
        closed once the probe succeeded)."""
        lease: Callable[[], None] | None = self._start_lease(fleet, pk, cls, admission)
        refused_locally = False
        try:
            with wire.unmetered(), wire.wire_scope() as seen:
                try:
                    await self._run_trial(
                        asyncio.wait_for(probe(cls), PROBE_TIMEOUT_S),
                        lambda exc: self._probe_verdict(seen, exc) or wire.NEUTRAL,
                        functools.partial(self._settle_orphan, fleet, self.breaker(provider), pk, cls, admission, provider),
                        lease,
                    )
                except asyncio.CancelledError:
                    lease = None  # the probe runs on, and its lease ends when it settles
                    raise
                except Exception as exc:
                    verdict = self._probe_verdict(seen, exc)
                    if verdict == wire.FAIL:
                        await fleet.settle(pk, cls, wire.FAIL, token=admission.token, was_closed=False)
                        platform_events.emit("llm.call.finished", call_site=site, outcome="unavailable")
                        raise ProviderUnavailableError(
                            f"{provider} is still failing (the health probe failed); this document was not sent",
                            provider=provider, retry_after=None, sent=sent_any, chargeable=charged > 0, charged=charged,
                            pk=pk, size_class=cls, requests=requests,
                        ) from exc
                    if verdict is not None:
                        await fleet.settle(pk, cls, verdict, token=admission.token, was_closed=False)
                    else:
                        # The client refused the probe before anything was sent (a parameter it does not take, a local
                        # error): that says nothing about the provider. The trial stays held and the document's own request
                        # is the trial, as for a call that has nothing to probe with.
                        refused_locally = True
                else:
                    await fleet.settle(pk, cls, wire.OK, token=admission.token, was_closed=False)
        except FleetBreakerUnavailable as exc:
            raise ProviderUnavailableError(
                f"{provider}: the circuit breaker state could not be read ({exc}); not calling the model",
                provider=provider, retry_after=CONTROLS_UNAVAILABLE_RETRY_S, sent=sent_any, chargeable=charged > 0,
                charged=charged, pk=pk, size_class=cls, requests=requests,
            ) from exc
        finally:
            if lease is not None:
                lease()
        if refused_locally:
            return admission
        return await self._admit(fleet, provider, pk, cls, job, site, sent_any=sent_any, requests=requests, charged=charged)

    def _start_lease(self, fleet: FleetBreaker, pk: str, cls: str, admission: Admission) -> Callable[[], None]:
        """Keep a trial's lease alive; returns the function that ends it. The process's renewer (on its main loop) does it
        when one runs; otherwise a task of this call's loop."""
        renewer = get_trial_renewer()
        if renewer.running:
            renewer.register(pk, cls, admission.token)
            return lambda: renewer.unregister(admission.token)
        task = spawn_in_request(self._keep_trial_lease(fleet, pk, cls, admission.token), name="llm_trial_lease")
        return task.cancel

    async def _keep_trial_lease(self, fleet: FleetBreaker, pk: str, cls: str, token: str) -> None:
        """A trial can take minutes (a hang runs to the ceiling): renew its lease until it ends."""
        while True:
            await asyncio.sleep(TRIAL_LEASE_RENEW_S)
            try:
                if not await fleet.renew(pk, cls, token):
                    return
            except FleetBreakerUnavailable:
                continue

    async def _release_trial(self, fleet: FleetBreaker, pk: str, cls: str, token: str) -> None:
        try:
            await asyncio.shield(fleet.settle(pk, cls, wire.NEUTRAL, token=token, was_closed=False))
        except Exception:
            self._logger.debug("could not release a cancelled trial", exc_info=True)

    async def _run_trial(
        self,
        attempt: Coroutine[Any, Any, _R],
        outcome: Callable[[BaseException | None], str],
        settle: Callable[[str], Awaitable[None]],
        lease: Callable[[], None] | None,
    ) -> _R:
        """A half-open trial's request, which outlives a cancel of its caller. The breaker has one trial for the whole fleet,
        and its answer is what every process waits for; our own code cutting the caller off (a sibling call refused while
        the trial is in flight, a deadline, a stop) is no evidence either way. The caller is cancelled at once; the request
        runs on, and its ``outcome`` is settled and its ``lease`` ended when it ends."""
        task = spawn_in_request(attempt)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            orphan = spawn_in_request(self._outlive_caller(task, outcome, settle, lease), name="llm_orphan_trial")
            self._orphan_trials.add(orphan)
            orphan.add_done_callback(self._orphan_trials.discard)
            raise

    async def _outlive_caller(
        self,
        task: asyncio.Task[Any],
        outcome: Callable[[BaseException | None], str],
        settle: Callable[[str], Awaitable[None]],
        lease: Callable[[], None] | None,
    ) -> None:
        try:
            await asyncio.wait([task])
        finally:
            if not task.done():
                task.cancel()  # the process is stopping: the request is cut off and the trial released
            try:
                verdict = wire.NEUTRAL if task.cancelled() or not task.done() else outcome(task.exception())
                await asyncio.shield(settle(verdict))
            except Exception:
                self._logger.debug("could not settle a trial whose caller was cut off", exc_info=True)
            finally:
                if lease is not None:
                    lease()

    async def _settle_orphan(
        self, fleet: FleetBreaker | None, breaker: CircuitBreaker, pk: str, cls: str, admission: Admission | None,
        provider: str, verdict: str,
    ) -> None:
        """Record the outcome of a trial that outlived its caller; an undecided one is released."""
        if verdict == wire.NEUTRAL:
            if fleet is not None and admission is not None:
                await self._release_trial(fleet, pk, cls, admission.token)
            return
        await self._settle_outcome(fleet, breaker, pk, cls, admission, verdict)
        if verdict == wire.OK:
            platform_events.emit("llm.circuit.changed", provider=provider, open=False)

    def _cut_off_call_outcome(
        self, seen: wire.WireOutcome, exc: BaseException | None, *, started: float, call_timeout: float, caller_budget: bool
    ) -> str:
        """The breaker outcome of a trial call that outlived its caller, by the rules of a call that did not."""
        if exc is None:
            return wire.OK
        if seen.allowance_refused:
            return wire.NEUTRAL
        if isinstance(exc, NonRetryableError):
            return wire.OK_UNRATED if seen.sent else wire.NEUTRAL
        caller_expired = self._caller_expired(exc, started, call_timeout, caller_budget=caller_budget)
        return self._judge(seen, exc, policy_error_from_exception(exc), caller_expired=caller_expired)

    def _probe_verdict(self, seen: wire.WireOutcome, exc: BaseException | None) -> str | None:
        """The breaker outcome of the half-open probe; None when the client refused it before anything was sent."""
        if exc is None:
            return wire.OK
        if self._judge(seen, exc, policy_error_from_exception(exc), caller_expired=False) == wire.FAIL:
            return wire.FAIL
        # The provider answered (the probe was refused for its own reasons): the key serves.
        return wire.OK_UNRATED if seen.responses > 0 else None

    @staticmethod
    def _caller_expired(exc: BaseException, started: float, call_timeout: float, *, caller_budget: bool) -> bool:
        """The caller's own budget ran out only when it actually elapsed: a provider's timeout raised with budget left is
        the provider's failure, not a slow call."""
        return (
            caller_budget and isinstance(exc, TimeoutError)
            and asyncio.get_running_loop().time() - started >= call_timeout * 0.99
        )

    @staticmethod
    def _deferral_wait(
        exc: BaseException,
        policy: GatewayPolicyError | None,
        seen: wire.WireOutcome,
        reason: str,
        retry_after: float | None,
    ) -> float | None:
        """The provider's wait to hand to the caller as ``RateLimited``: its Retry-After when it is beyond the call's sleep
        allowance, and also when a throttled call may not be sent again for another reason (its attempts are used, or it was
        a half-open trial). The caller defers the work for that wait either way."""
        if retry_after is None or retry_after <= 0 or reason == RETRY:
            return None
        if reason == RETRY_AFTER_BEYOND_BUDGET:
            return retry_after
        if policy is not None and not policy.retryable:
            return None
        return retry_after if _is_throttle(exc, policy, seen) else None

    @staticmethod
    def _retry_kind(
        exc: BaseException,
        policy: GatewayPolicyError | None,
        seen: wire.WireOutcome,
        judged: str,
        *,
        trial: bool,
        caller_expired: bool,
    ) -> RetryKind | None:
        """What kind of retry this failed attempt would be, or None when it is not worth repeating: a refusal that comes
        back unchanged, a hang (it ran to its ceiling already), the caller's own budget, a half-open trial (one request
        decides the breaker), or the request's own fault."""
        if policy is not None and not policy.retryable:
            return None
        if trial:
            # One request decides a half-open breaker: waiting and sending another is not the trial's to do (a throttled
            # trial would otherwise sleep before the breaker refuses its retry).
            return None
        if trial or caller_expired or _is_timeout(exc):
            # A half-open trial is one request; a call that ran out of time (headers may have said 429, the body never came)
            # is not sent again.
            return None
        if is_quota_exhausted(exc):
            # A used-up balance answers 429 too, but waiting never refills it: the user would wait for the same refusal.
            return None
        if _is_throttle(exc, policy, seen):
            return RetryKind.THROTTLE
        if judged != wire.FAIL:
            return None
        if seen.requests > 1:
            # An SDK client already repeated the request inside this attempt: a second layer would multiply the sends.
            return None
        if seen.status is not None and seen.status >= _SERVER_ERROR:
            return RetryKind.TRANSIENT
        # Sent and nothing came back: a refused or reset connection.
        return RetryKind.TRANSIENT if seen.status is None and seen.sent else None

    @staticmethod
    def _judge(
        seen: wire.WireOutcome, exc: BaseException, policy: GatewayPolicyError | None, *, caller_expired: bool
    ) -> str:
        """The call's outcome for the breaker. The wire decides when it saw the request; the exception only
        when no hook did (a model that could not be hooked)."""
        # A spent budget or a model the key may not use is the gateway answering, not the provider failing.
        if policy is not None and not policy.retryable:
            return wire.OK_UNRATED
        judged = seen.judge(raised=exc, caller_budget_expired=caller_expired)
        if judged != wire.UNSENT:
            return judged
        if caller_expired:
            return wire.NEUTRAL
        if isinstance(exc, TimeoutError) or is_provider_unavailable(exc):
            return wire.FAIL
        return wire.OK_UNRATED

    async def _settle_outcome(
        self,
        fleet: FleetBreaker | None,
        breaker: CircuitBreaker,
        pk: str,
        cls: str,
        admission: Admission | None,
        judged: str,
    ) -> Settlement | None:
        """Record a call's outcome on the fleet breaker, or on the per-process one."""
        if fleet is None or admission is None:
            if judged == wire.FAIL:
                breaker.record_failure()
            elif judged in (wire.OK, wire.OK_UNRATED):
                breaker.record_success()
            return None
        if judged == wire.UNSENT:
            return None
        try:
            return await fleet.settle(
                pk, cls, judged, token=admission.token if admission.trial else "", was_closed=not admission.trial
            )
        except FleetBreakerUnavailable:
            # The call already happened; the next admission finds Redis unreadable and pauses.
            self._logger.warning("could not record a model call's outcome on the fleet breaker")
            return None

    def _raise_for(
        self,
        exc: Exception,
        judged: str,
        provider: str,
        site: str,
        breaker: CircuitBreaker,
        admission: Admission | None,
        settlement: Settlement | None,
        pk: str,
        cls: str,
        *,
        sent_any: bool,
        requests: int,
        charged: int = 0,
        rate_limited_after: float | None = None,
    ) -> None:
        if rate_limited_after is not None:
            # The provider's Retry-After is longer than this call may wait: say so at once, sleep nothing.
            platform_events.emit("llm.call.finished", call_site=site, outcome="rate_limited_deferred")
            raise RateLimited(
                f"{provider} is rate limiting; it asks for {rate_limited_after:.0f}s, which this call does not wait for",
                provider=provider,
                retry_after=rate_limited_after,
                sent=True,
                chargeable=charged > 0,
                charged=charged,
                pk=pk,
                size_class=cls,
                requests=requests,
            ) from exc
        if isinstance(exc, TimeoutError) and judged == wire.NEUTRAL:
            # The caller's budget ran out: a slow call, not evidence the provider is down.
            platform_events.emit("llm.call.finished", call_site=site, outcome="timeout")
            raise exc
        if judged == wire.FAIL:
            if breaker.is_open:
                platform_events.emit("llm.circuit.changed", provider=provider, open=True)
            if settlement is not None and settlement.state == "open":
                platform_events.emit("llm.circuit.changed", provider=provider, open=True)
            platform_events.emit("llm.call.finished", call_site=site, outcome="unavailable")
            trial = admission is not None and admission.trial
            raise ProviderUnavailableError(
                f"{provider} could not serve the call: {type(exc).__name__}: {exc}",
                provider=provider,
                retry_after=breaker.retry_after() if admission is None else None,
                sent=True,
                trial=trial,
                chargeable=charged > 0,
                charged=charged,
                pk=pk,
                size_class=cls,
                requests=requests,
            ) from exc
        # The provider answered; the request was at fault. Not the provider's failure.
        platform_events.emit("llm.call.finished", call_site=site, outcome="error")
        raise exc


_default_lock = threading.Lock()


@functools.cache
def _build_default() -> LLMGateway:
    # Imported here: app.utils.concurrency hands out this gateway's permits.
    from app.utils.concurrency import (
        MAX_CONCURRENT_INDEXING_LLM_CALLS,
        indexing_llm_ceiling,
    )
    from app.utils.worker_scaling import scaled

    return LLMGateway(
        scaled(MAX_CONCURRENT_INDEXING_LLM_CALLS), retry_budget=process_retry_budget(), ceiling=scaled(indexing_llm_ceiling())
    )


def get_llm_gateway() -> LLMGateway:
    """This process's gateway, sized by MAX_CONCURRENT_INDEXING_LLM_CALLS."""
    with _default_lock:
        return _build_default()
