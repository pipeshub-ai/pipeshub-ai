"""Who goes first at a chat model's provider: a person's question, then indexing, then classification.

Every process that calls one model with one credential shares that model's bucket (``rate_bucket``), whether or not its limit is
configured. The bucket is what tells the indexing service that the query service is answering somebody:

* **query** (chat, search, agents; every call not made for background work): counted, never held back. ``BudgetTap`` counts it from
  the model's own callback, after the call has its go; nothing is awaited and a store that is down is skipped.
* **index** (what a file needs to become searchable: table descriptions, images, scanned pages).
* **classify** (what comes after: topics, summaries, labels, named entities).

The last two ask before each call (``ModelBudget.admit``, from ``LLMGateway.call``). The rules are the bucket's own
(``rate_bucket_ops``). With a configured limit they are shares of it. Without one the bucket knows who called lately and whether
the provider refused; the calls in flight follow from that (``AdaptiveLimit.queries``), so a chat takes them back to the start.

A store that does not answer never stops a call here: the lower classes go on under the process's own cap, and the fleet breaker
decides about them as before.

Every call leaves one ``model_budget.call`` log line with its class and its times (``CallLog``).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import hashlib
import logging
import math
import random
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from langchain_core.callbacks import BaseCallbackHandler

from app.core.org_context import spawn_detached
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway import wire
from app.services.llm_gateway.fleet_breaker import install_secret_bound
from app.services.llm_gateway.rate_bucket import (
    METRICS,
    BucketKey,
    Cost,
    RateBucket,
    RateLimits,
    Ticket,
    _args,
    classes_enabled,
    debits_open,
    default_engine,
    indexing_share_ppm,
)
from app.utils.env_utils import env_int
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from uuid import UUID

    from langchain_core.language_models import BaseChatModel

logger = logging.getLogger(__name__)

QUERY: Final = "query"
INDEX: Final = "index"
CLASSIFY: Final = "classify"

#: The call sites whose work comes after a file is searchable. Work in a stage job is too, whatever its site.
CLASSIFY_SITES: Final = frozenset({"classify", "document_labels", "named_entities"})

#: Percent of the configured limit: the total use of all three classes below which classification goes on while people ask
#: questions (indexing's own share is ``rate_bucket.INDEXING_PERCENT``).
CLASSIFY_PERCENT: Final = env_int("MODEL_BUDGET_CLASSIFY_PERCENT", 70, lo=1, hi=100)
#: The part of its share a query keeps in the bucket whatever it uses: indexing always gets what is left of the target, at least this.
_QUERY_MARGIN_PPM: Final = 50_000
_CHARGE_MAX_SHARE: Final = 0.85  # no single call is charged more than the bucket's target for a minute
STORE_SKIP_S: Final = 5.0
_MAX_BUDGETS: Final = 1024
_MAX_OPEN_CALLS: Final = 10_000


def call_class(site: str, *, in_job: bool) -> str:
    """The class of a call the indexing gateway is about to make."""
    return CLASSIFY if in_job or site in CLASSIFY_SITES else INDEX


def _is_background() -> bool:
    from app.services.model_identity.call_context import peek_call_context
    from app.services.model_identity.workload import WorkloadClass

    ctx = peek_call_context()
    return ctx is not None and ctx.workload_class is WorkloadClass.BACKGROUND


@dataclass
class CallLog:
    """One call's way through the budget: asked, granted, sent, answered (seconds since it asked, one log line at its end)."""

    call_class: str
    budget: str
    site: str = ""
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    asked_at: float = field(default_factory=time.time)
    _asked: float = field(default_factory=time.perf_counter)
    refusals: int = 0  # how often it was told to let others go first
    waited_ms: int = 0
    sent_ms: int | None = None
    outcome: str = "failed"
    units: int | None = None  # input and output, as the provider counted them

    def _ms(self) -> int:
        return round((time.perf_counter() - self._asked) * 1000)

    def granted(self) -> None:
        self.waited_ms = self._ms()

    def sent(self) -> None:
        self.sent_ms = self._ms()

    def answered(self) -> None:
        log_event(
            logger, "model_budget.call", call_id=self.call_id, call_class=self.call_class, budget=self.budget, site=self.site or None,
            asked_at=round(self.asked_at, 3), waited_ms=self.waited_ms, told_to_wait=self.refusals, sent_ms=self.sent_ms,
            answered_ms=self._ms(), outcome=self.outcome, used_units=self.units,
        )


@dataclass
class Admission:
    """The answer to a lower-class call: go now, or ask again in ``wait_s``."""

    go: bool
    wait_s: float = 0.0
    ticket: Ticket | None = None
    queries: bool = False  # a person used the model in the last minute
    refused: bool = False  # it is the provider's own pause that holds the call
    limited: bool = False  # the model has a configured limit


@dataclass
class _Paced:
    """The call the gateway admitted: what it used is added here by the model's callback, for the settlement."""

    units: int | None = None


_PACED: ContextVar[_Paced | None] = ContextVar("model_budget_paced", default=None)


@contextlib.contextmanager
def paced_call() -> Iterator[_Paced]:
    """The calls made inside this block were admitted: they are not counted a second time, only measured."""
    paced = _Paced()
    token = _PACED.set(paced)
    try:
        yield paced
    finally:
        _PACED.reset(token)


def _store_bound() -> bool:
    from app.services.llm_gateway.fleet_redis import get_fleet_redis
    from app.services.redis.connection_provider_factory import uses_pg_state

    return uses_pg_state() or get_fleet_redis() is not None


class ModelBudget:
    """One model's bucket as this process uses it. ``limits`` is the bucket's registry: it always answers, with an empty limit
    when none is configured, because the class rules apply then too."""

    def __init__(self, key_of: Callable[[], BucketKey], *, tag: str) -> None:
        self.tag = tag
        self._key_of: Callable[[], BucketKey] | None = key_of
        self._limits = RateLimits()
        self._bucket: RateBucket | None = None
        self._opening = threading.Lock()  # held while the key is derived, on a worker thread
        self._skip_until = 0.0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._lines: dict[str, Any] = {}
        self._lines_lock = threading.Lock()

    # -- the bucket's registry (``LimitsRegistry``) --

    def get(self, _key: BucketKey) -> RateLimits:
        return self._limits

    def request_refresh(self, _key: BucketKey) -> bool:
        return False  # a model is built from the stored entry each time, so its limits are read then

    @property
    def limits(self) -> RateLimits:
        return self._limits

    def set_limits(self, limits: RateLimits | None) -> None:
        self._limits = limits or RateLimits()

    # -- the store --

    def _open(self) -> RateBucket | None:
        """The bucket, once the process has the install secret and a store. Deriving the key takes tens of milliseconds the first time."""
        with self._opening:
            if self._bucket is None and self._key_of is not None:
                self._bucket = RateBucket(self._key_of(), default_engine(), registry=self)  # type: ignore[arg-type]
                self._key_of = None  # it held the credential
            return self._bucket

    async def _ready(self) -> RateBucket | None:
        if self._bucket is not None:
            bucket: RateBucket | None = self._bucket
        elif not install_secret_bound() or not _store_bound():
            return None
        else:
            bucket = await asyncio.to_thread(self._open)
        return None if time.monotonic() < self._skip_until or not debits_open() else bucket

    def _failed(self, op: str, exc: BaseException) -> None:
        self._skip_until = time.monotonic() + STORE_SKIP_S
        METRICS["model_budget_store_failed_total"] += 1
        log_event(logger, "model_budget.store_unavailable", level=logging.WARNING, op=op, error_class=type(exc).__name__)

    async def _write(self, op: str, **kw: object) -> None:
        try:
            bucket = await self._ready()
            if bucket is not None:
                await bucket.engine.call(bucket.key, _args(op, self._limits, member=bucket.member, **{"m": _QUERY_MARGIN_PPM, **kw}))
        except Exception as e:  # counting is never a reason to fail a call
            self._failed(op, e)

    def _post(self, op: str, **kw: object) -> None:
        """``_write`` in the background. Outside a running loop (a sync call on a worker thread) it is posted to the service's own."""
        with contextlib.suppress(Exception):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                from app.services.llm_gateway import rate_bucket

                home = rate_bucket._home
                if home is not None and not home.is_closed():
                    home.call_soon_threadsafe(self._start, op, kw)
                return
            self._start(op, kw)

    def _start(self, op: str, kw: dict[str, object]) -> None:
        task = spawn_detached(self._write(op, **kw), name="model_budget.write")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for the writes in flight (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- query: counted --

    def count(self, kind: str, cost: Cost) -> None:
        self._post("DEBIT", kind=kind, cost_r=cost.requests, cost_t=cost.tokens)

    def refused(self, retry_after: float | None, ticket: Ticket | None = None, *, kind: str = INDEX) -> None:
        """The provider answered 429 to a call of ``kind``: the lower classes of every process pause, longer for a query.
        Escalates once per pause (see ``RateBucket.throttled``)."""
        hint = retry_after if retry_after is not None and math.isfinite(retry_after) and retry_after > 0 else 0.0
        self._post(
            "THROTTLE", kind=kind, hint_us=int(min(hint, 3600.0) * 1e6), rand=random.random(),  # spacing, not a secret
            epoch=ticket.epoch if ticket is not None else -1,
        )

    # -- index and classify: asked --

    def line(self, kind: str) -> Any:  # noqa: ANN401 - CrossLoopSemaphore (imported late: the limiter is the gateway's)
        """The process's queue of the class: only its head asks the store, so calls go in the order they came."""
        from app.services.llm_gateway.limiter import CrossLoopSemaphore

        with self._lines_lock:
            return self._lines.setdefault(kind, CrossLoopSemaphore(1))

    def _charge(self, units: int) -> int:
        tpm = self._limits.tpm
        return units if tpm is None else min(units, max(1, int(tpm * _CHARGE_MAX_SHARE)))

    async def admit(self, kind: str, units: int) -> Admission:
        """Ask the shared bucket once whether a call of ``kind`` with ``units`` input tokens may go."""
        limited = not self._limits.is_empty
        try:
            bucket = await self._ready()
            if bucket is None:
                return Admission(go=True, limited=limited)
            cost = Cost(1, self._charge(units))
            reply = await bucket.engine.call(bucket.key, _args(
                "ADMIT", self._limits, member=bucket.member, kind=kind, cost_r=1, cost_t=cost.tokens, share=self._share(kind),
            ))
        except Exception as e:  # the fleet breaker decides about a store that is down, not this budget
            self._failed("ADMIT", e)
            return Admission(go=True, limited=limited)
        if reply.code == ops.OK:
            ticket = Ticket(bucket.key, reply.head[1], cost, reply.head[0] / 1e6, seq=reply.seq)
            return Admission(go=True, wait_s=ticket.wait_s, ticket=ticket, queries=reply.queries, limited=limited)
        if reply.code == ops.TOO_LARGE:  # another process sent a lower limit: this call can only be let through
            return Admission(go=True, queries=reply.queries, limited=limited)
        wait = min(2.0, max(0.05, reply.head[0] / 1e6)) * (1 + 0.2 * random.random())
        return Admission(go=False, wait_s=wait, queries=reply.queries, refused=reply.code == ops.PAUSED, limited=limited)

    @staticmethod
    def _share(kind: str) -> int:
        return indexing_share_ppm() if kind == INDEX else CLASSIFY_PERCENT * 10_000

    def settle(self, kind: str, ticket: Ticket, units: int | None) -> None:
        """The call was answered: square its charge with what the provider counted (input and output), when it said."""
        delta = 0 if units is None else self._charge(units) - ticket.charged.tokens
        self._post("SETTLE", kind=kind, cost_r=0, cost_t=delta, ok=1, epoch=ticket.epoch, share=self._share(kind))


# -- one budget per model and credential --------------------------------------------------------------------------------------

_BUDGETS: collections.OrderedDict[str, ModelBudget] = collections.OrderedDict()
_BUDGETS_LOCK = threading.Lock()


def budget_for(provider: str, config: Mapping[str, Any] | None, model_name: str | None) -> ModelBudget:
    """The budget of the model a stored entry describes, with the limits the entry has now."""
    from app.services.llm_gateway.embed_rate import bucket_key_for, key_parts
    from app.utils.aimodels import rate_limit_of

    configuration = (config or {}).get("configuration")
    digest = hashlib.sha256("\x1f".join(key_parts(provider, configuration, model_name)).encode()).hexdigest()
    with _BUDGETS_LOCK:
        budget = _BUDGETS.get(digest)
        if budget is None:
            # The tag tells models apart in the log; it is no part of the key and says nothing about the credential.
            budget = _BUDGETS[digest] = ModelBudget(lambda: bucket_key_for(provider, configuration, model_name), tag=uuid.uuid4().hex[:8])
            while len(_BUDGETS) > _MAX_BUDGETS:
                _BUDGETS.popitem(last=False)
        _BUDGETS.move_to_end(digest)
    found = rate_limit_of(configuration)
    budget.set_limits(None if found is None else RateLimits(rpm=found.rpm, tpm=found.tpm))
    return budget


def forget_budgets() -> None:
    """Drop every budget (tests)."""
    with _BUDGETS_LOCK:
        _BUDGETS.clear()


# -- the callback on the model ------------------------------------------------------------------------------------------------


class BudgetTap(BaseCallbackHandler):
    """Counts the calls of one chat model in its budget. LangChain calls it for its own calls, ``CountedTransport`` for a direct
    SDK transport's. It never raises, awaits nothing and reads no message."""

    raise_error = False
    run_inline = True  # on the caller's own task, so the call's context (who it is for) is the one read

    def __init__(self, budget: ModelBudget) -> None:
        self.budget = budget
        self._open: dict[Any, CallLog] = {}

    def begin(self, run_id: object) -> None:
        if _PACED.get() is not None:
            return
        kind = INDEX if _is_background() else QUERY
        if len(self._open) >= _MAX_OPEN_CALLS:
            self._open.clear()
        log = self._open[run_id] = CallLog(kind, self.budget.tag)
        log.sent()
        self.budget.count(kind, Cost(1, 0))
        wire.watch_refusals(functools.partial(self.budget.refused, kind=kind))

    def end(self, run_id: object, units: int | None, *, outcome: str = "ok") -> None:
        paced = _PACED.get()
        if paced is not None:
            if units is not None:
                paced.units = (paced.units or 0) + units
            return
        log = self._open.pop(run_id, None)
        if log is None:
            return
        wire.watch_refusals(None)
        if units:
            self.budget.count(log.call_class, Cost(0, units))
        log.outcome, log.units = outcome, units
        log.answered()

    def fail(self, run_id: object, error: BaseException) -> None:
        from app.services.llm_gateway.gateway import _is_rate_limited

        limited = isinstance(error, Exception) and _is_rate_limited(error)
        if limited and _PACED.get() is None:
            log = self._open.get(run_id)
            headers = getattr(getattr(error, "response", None), "headers", None) or {}
            self.budget.refused(wire.parse_retry_after(headers), kind=log.call_class if log is not None else QUERY)
        self.end(run_id, None, outcome="refused" if limited else "stopped" if not isinstance(error, Exception) else "failed")

    # -- LangChain's names --

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ANN401
        self.begin(run_id)

    def on_llm_start(self, serialized: Any, prompts: Any, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ANN401
        self.begin(run_id)

    def on_llm_end(self, response: Any, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ANN401
        from app.utils.model_call_events import _tokens

        used = _tokens(response)
        self.end(run_id, None if used[0] is None and used[1] is None else (used[0] or 0) + (used[1] or 0))

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ANN401
        self.fail(run_id, error)


def _callbacks_of(model: object) -> list[Any]:
    callbacks = getattr(model, "callbacks", None)
    found = getattr(callbacks, "handlers", callbacks)
    return list(found) if isinstance(found, (list, tuple)) else []


def attach_budget(model: BaseChatModel, provider: str, model_name: str | None, config: Mapping[str, Any] | None) -> BaseChatModel:
    """Put the counting callback on a chat model, once. A model that runs in this process has no provider to share."""
    if provider in wire.LOCAL_PROVIDERS or not classes_enabled():
        return model
    callbacks = _callbacks_of(model)
    if not any(isinstance(c, BudgetTap) for c in callbacks):
        model.callbacks = [*callbacks, BudgetTap(budget_for(provider, config, model_name))]
    return model


# Where a chain or a wrapper keeps the model it calls (``with_structured_output``, ``bind``, a tracing wrapper, a transport).
_HOLDS_MODEL: Final = (
    "bound", "first", "middle", "last", "runnable", "llm", "_llm", "_chat_model", "chat_model", "_inner", "inner", "_model",
    "steps__", "mapper",
)
_MAX_DEPTH: Final = 6


def tap_of(runnable: object, depth: int = 0) -> BudgetTap | None:
    """The counting callback of the model ``runnable`` calls, looked for in what it wraps; None when there is none."""
    tap = getattr(runnable, "budget_tap", None) if depth or not callable(runnable) else None
    if isinstance(tap, BudgetTap):
        return tap
    for callback in _callbacks_of(runnable):
        if isinstance(callback, BudgetTap):
            return callback
    if depth >= _MAX_DEPTH:
        return None
    held = getattr(runnable, "__dict__", None)
    if not isinstance(held, dict):
        return None
    for name in _HOLDS_MODEL:
        value = held.get(name)
        for item in value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else (value,):
            if item is not None and not isinstance(item, (str, int, float, bool)) and (tap := tap_of(item, depth + 1)) is not None:
                return tap
    return None


def budget_of(runnable: object) -> ModelBudget | None:
    try:
        tap = tap_of(runnable)
    except Exception:  # an object that cannot be walked has no budget: its calls are held by the process's cap alone
        return None
    return tap.budget if tap is not None else None
