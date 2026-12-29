"""Box's rate and budget governor: every Box call is admitted here, once for each attempt.

What it does, for one connector in one process:

- **Buckets.** A token bucket per identity (the As-User user, or the app's service account) and one shared by every
  identity. A bucket holds one second's worth of calls and refills at the rest of its rate, so no identity is sent
  more than its rate in any 60 s window.
- **Classes.** Callers say what a call is for (``call_class``): INTERACTIVE (a preview), INCREMENTAL (changes, the
  directory and anything that narrows access), BULK_INDEX (a content fetch for indexing) and BULK (walks and reindex).
  Each identity serves its waiting classes by weighted fair queueing, 4:3:2:1, and INTERACTIVE takes at most a fifth
  of the identity's rate, so a preview waits for one token, not for a crawl's queue.
- **429.** A call is tried at most five times. The identity is paused for Box's Retry-After (5 s without one) plus up to a fifth more, and its rate is
  halved once per Retry-After window, never below a tenth of the configured rate. After five clean minutes it grows
  back by 5 % a minute. Three identities throttled within a minute pause every identity, for the shortest of their
  waits. Only the waiter at the head of an identity's queue sleeps, so a pause ends with one call, not a stampede.
- **5xx.** Waited out with 1, 4 and 16 s backoffs (half to one and a half times), then handed back. A network error
  is handed back at once: the SDK's own strategy has retried it already.
- **Breaker.** Per identity: more than half of its last 200 calls within two minutes failed with a 5xx or a network
  error (429s never count) opens it. BULK and BULK_INDEX are then refused and the rest run at a tenth of the rate;
  after 60 s, five probes decide whether it closes.
- **Accounting and the cap.** Calls are counted by class, route, status and identity, token requests included, and
  kept in the config store (``BudgetLedger``) under one key per process per month. The month's totals are the sum of
  every process's key, read again at most once a minute. At ``monthlyBulkCallCap`` BULK and BULK_INDEX are refused
  (``BudgetExhausted``) and everything else goes on; notices go out at 80 % and 100 % of that cap and of
  ``monthlyTotalCallNotice``, once each a month. Neither is set by default, so calls are counted and nothing is
  refused or noticed.
- **Pressure notice.** When Box's 429s hold a background call past its tries or its patience (not a pause the calls
  then outwait), or a breaker opens, the owner is told once (``notify("throttled" | "failing", 0, 0, 0)``), and again at most once an
  hour in this process. A preview (INTERACTIVE) never sends it: a person waiting is not the sync slowing down.

Why it is not ``ResiliencePolicy`` (``app/sources/client/resilience.py``): the policy keys one bucket and one backoff
gate on a connector, queues FIFO, wakes every waiter when its gate lifts, and retries only httpx errors. Taking identity
keys, classes and a budget would change that shared module, so this one keeps its rules instead (a pause extends and
never shortens, Retry-After wins over backoff, jitter is only ever added) and reports pause time to the run's
``backoff_wait`` the same way.

State is guarded by a thread lock and nothing waits on another loop's objects: the stream route and a sync may run the
same connector from different event loops.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import logging
import random
import threading
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional, Protocol, TypeVar
from weakref import WeakKeyDictionary

from box_sdk_gen.box.errors import BoxAPIError, BoxSDKError  # type: ignore

from app.connectors.core.registry.types import CustomField
from app.connectors.core.sync.run_context import note_backoff_wait
from app.sources.client.box.box import seconds
from app.utils import error_class

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

T = TypeVar("T")


class CallClass(enum.Enum):
    INTERACTIVE = "interactive"
    INCREMENTAL = "incremental"
    BULK_INDEX = "bulk_index"
    BULK = "bulk"


WEIGHTS: dict[CallClass, int] = {
    CallClass.INTERACTIVE: 4, CallClass.INCREMENTAL: 3, CallClass.BULK_INDEX: 2, CallClass.BULK: 1,
}
# Bounded by monthlyBulkCallCap; everything else is counted only.
CAPPED = frozenset({CallClass.BULK, CallClass.BULK_INDEX})
_TIE_ORDER = {c: i for i, c in enumerate(WEIGHTS)}

INTERACTIVE_SHARE = 0.2
RATE_FLOOR = 0.1            # of the configured rate
DECREASE = 0.5
INCREASE = 1.05             # a minute, after CLEAN_BEFORE_INCREASE
CLEAN_BEFORE_INCREASE = 300.0
DEFAULT_RETRY_AFTER = 5.0
PAUSE_JITTER = 0.2          # a pause lasts Retry-After times 1 to 1.2
GLOBAL_PAUSE_IDENTITIES = 3
GLOBAL_PAUSE_WINDOW = 60.0
SERVER_BACKOFF = (1.0, 4.0, 16.0)
BACKOFF_JITTER = 0.5
# A throttled call is tried at most this often (Box advises five; each 429 counts against the allowance), and a
# background one goes back to its caller once it has been throttled this long.
THROTTLED_TRIES = 5
THROTTLE_PATIENCE = 600.0
# A preview is a person waiting: it is handed back rather than wait longer than this. The longer pause still holds the
# identity's other calls back.
INTERACTIVE_MAX_WAIT = 60.0
INTERACTIVE_SLOTS = 4       # the Box thread pool keeps this many threads beyond maxConcurrency for previews
BREAKER_WINDOW = 120.0
BREAKER_CALLS = 200
BREAKER_MIN_CALLS = 20
BREAKER_FAILED_RATIO = 0.5
BREAKER_COOL = 60.0
BREAKER_PROBES = 5
BREAKER_OPEN_RATE = 0.1
REFRESH_EVERY = 60.0        # the other processes' counters, the flush of this one's, and the metrics line
NOTICE_LEVELS = (80, 100)
PRESSURE_NOTICE_EVERY = 3600.0
TOP_IDENTITIES = 20         # stored per process key; the rest are summed as "other"
# A process's share of an identity's rate when syncs run in executors of their own.
EXECUTOR_SHARE = 0.7
API_SHARE = 0.3
SERVICE_ACCOUNT = "service"
_EPSILON = 1e-9


# ---- what a call is for ----------------------------------------------------------------------------------------

_CALL_CLASS: contextvars.ContextVar[Optional[CallClass]] = contextvars.ContextVar("box_call_class", default=None)


@contextlib.contextmanager
def call_class(cls: CallClass) -> Iterator[None]:
    """Box calls made inside, and in tasks started inside, are admitted as ``cls``."""
    token = _CALL_CLASS.set(cls)
    try:
        yield
    finally:
        _CALL_CLASS.reset(token)


def current_call_class(default: CallClass) -> CallClass:
    return _CALL_CLASS.get() or default


@dataclass
class CallCount:
    calls: int = 0


_COUNTED: contextvars.ContextVar[Optional[CallCount]] = contextvars.ContextVar("box_calls_counted", default=None)


@contextlib.contextmanager
def counting_calls() -> Iterator[CallCount]:
    """Counts the Box calls made inside, and in tasks started inside: a walk's own, not those of other work the process
    does meanwhile (content fetches, previews), which run in contexts of their own."""
    count = CallCount()
    token = _COUNTED.set(count)
    try:
        yield count
    finally:
        _COUNTED.reset(token)


# ---- time ------------------------------------------------------------------------------------------------------

class Clock(Protocol):
    def monotonic(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...

    def utc_now(self) -> datetime: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    def utc_now(self) -> datetime:
        return datetime.now(timezone.utc)


def default_clock() -> Clock:
    return SystemClock()


async def _sleep(clock: Clock, seconds: float, why: str) -> None:
    """Every wait the governor makes. ``why``: "pace" (a token or a turn), "pause" (Box's Retry-After) or "backoff"
    (a 5xx). One function, so a test can see the pauses and backoffs without timing them."""
    await clock.sleep(seconds)


# ---- how a call ended ------------------------------------------------------------------------------------------

class Failure(enum.Enum):
    THROTTLED = "throttled"   # 429
    SERVER = "server"         # 5xx
    NETWORK = "network"       # no answer: a dropped connection or a timeout, after the SDK's own tries
    FINAL = "final"           # Box answered; the caller decides what it means


@dataclass(frozen=True)
class Outcome:
    failure: Failure
    status: str
    retry_after: Optional[float] = None


def box_outcome(error: BaseException) -> Outcome:
    if isinstance(error, BoxAPIError):
        info = getattr(error, "response_info", None)
        status = getattr(info, "status_code", None)
        if status == 429:
            headers = getattr(info, "headers", None) or {}
            value = next((v for k, v in headers.items() if str(k).lower() == "retry-after"), None)
            return Outcome(Failure.THROTTLED, "429", seconds(value))
        if isinstance(status, int) and status >= 500:
            return Outcome(Failure.SERVER, str(status))
        return Outcome(Failure.FINAL, str(status) if isinstance(status, int) else "error")
    status = getattr(error, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return Outcome(Failure.FINAL, str(status))
    if isinstance(error, (BoxSDKError, TimeoutError, ConnectionError)):
        return Outcome(Failure.NETWORK, "network")
    return Outcome(Failure.FINAL, "error")


class GovernorRefusal(Exception):
    """The governor did not send the call. Nothing about the item is settled by it."""

    code = "refused"
    status: Optional[int] = None
    retry_after: Optional[float] = None

    @property
    def governor_refusal(self) -> str:
        """Read by the data source, which does not import this module (``BoxResponse.code``)."""
        return self.code


class BudgetExhausted(GovernorRefusal):
    code = "budget_exhausted"

    def __init__(self) -> None:
        super().__init__("This month's Box bulk call cap is reached; bulk work waits until it is raised or a new month")


class BreakerOpen(GovernorRefusal):
    code = "breaker_open"

    def __init__(self, retry_after: float) -> None:
        super().__init__("Box keeps failing for this identity; bulk work is held until probes pass")
        self.retry_after = retry_after


class Throttled(GovernorRefusal):
    """A preview that would wait longer than INTERACTIVE_MAX_WAIT for the identity's pause: answered as Box's 429."""

    code = "throttled"
    status = 429

    def __init__(self, retry_after: float) -> None:
        super().__init__("Box is limiting calls for this identity; try again shortly")
        self.retry_after = retry_after


# ---- settings --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class GovernorSettings:
    """The connector's sync fields (``perIdentityRatePerMin`` and so on, ``BoxConnector`` builder)."""

    per_identity_rate_per_min: float = 600.0
    global_rate_per_min: float = 3000.0
    # No monthly cap or notice unless the sync config sets one: the rate limits alone pace the connector.
    monthly_bulk_call_cap: Optional[int] = None
    monthly_total_call_notice: Optional[int] = None
    max_concurrency: int = 8

    FIELDS = {
        "perIdentityRatePerMin": "per_identity_rate_per_min",
        "globalRatePerMin": "global_rate_per_min",
        "monthlyBulkCallCap": "monthly_bulk_call_cap",
        "monthlyTotalCallNotice": "monthly_total_call_notice",
        "maxConcurrency": "max_concurrency",
    }

    @classmethod
    def from_sync_config(cls, sync: object) -> "GovernorSettings":
        """From ``config["sync"]``: flat keys, or under ``values`` or ``customValues``. A value that is missing, not a
        number or out of range keeps its default, so there is no cap unless the sync config sets one."""
        values: dict[str, Any] = {}
        for name, attr in cls.FIELDS.items():
            low, high = SYNC_FIELDS[name].min_value, SYNC_FIELDS[name].max_value
            raw = _sync_value(sync, name)
            try:
                number = float(str(raw).strip()) if raw is not None and str(raw).strip() else None
            except (TypeError, ValueError):
                number = None
            if number is None or number != number or not low <= number <= high:
                continue
            values[attr] = number if attr.endswith("per_min") else int(number)
        return cls(**values)


# The settings the sync config may carry, with their bounds. The connector's form does not show them: the defaults hold.
SYNC_FIELDS: dict[str, CustomField] = {
    "perIdentityRatePerMin": CustomField(
        name="perIdentityRatePerMin", display_name="Calls a minute per Box user", field_type="NUMBER",
        default_value="600", min_value=10, max_value=1000, unit="calls a minute",
        description=("The most Box API calls a minute PipesHub makes as any one Box user, or as the app. Box allows "
                     "about 1,000; the default leaves room for your other apps."),
    ),
    "globalRatePerMin": CustomField(
        name="globalRatePerMin", display_name="Calls a minute in all", field_type="NUMBER", default_value="3000",
        min_value=10, max_value=1_000_000, unit="calls a minute",
        description="The most Box API calls a minute PipesHub makes for this connector, all users together.",
    ),
    "monthlyBulkCallCap": CustomField(
        name="monthlyBulkCallCap", display_name="Monthly bulk call cap", field_type="NUMBER", default_value="40000",
        min_value=1, max_value=1_000_000_000, unit="calls a month",
        description=("The most Box API calls a month PipesHub spends walking Box, reindexing and fetching files to "
                     "index. At the cap those wait for the next month or a higher cap; changes, removed access and "
                     "previews go on. The default is 80% of the 50,000 calls a month of Box's smallest paid plans: "
                     "set it from your plan's allowance and the share of it PipesHub may use."),
    ),
    "monthlyTotalCallNotice": CustomField(
        name="monthlyTotalCallNotice", display_name="Monthly call allowance", field_type="NUMBER",
        default_value="100000", min_value=1, max_value=1_000_000_000, unit="calls a month",
        description=("Your Box plan's monthly API allowance. Admins are told when PipesHub's calls reach 80% and "
                     "100% of it. Nothing is stopped."),
    ),
    "maxConcurrency": CustomField(
        name="maxConcurrency", display_name="Box calls at once", field_type="NUMBER", default_value="8",
        min_value=1, max_value=32,
        description="How many Box API calls PipesHub has in flight at once. Previews get four more of their own.",
    ),
}


def _sync_value(sync: object, name: str) -> object:
    if not isinstance(sync, Mapping):
        return None
    raw = sync.get(name)
    if raw not in (None, ""):
        return raw
    for nested in ("values", "customValues"):
        inner = sync.get(nested)
        if isinstance(inner, Mapping) and inner.get(name) not in (None, ""):
            return inner.get(name)
    return None


def process_share(*, external_sync: bool, runs_syncs: bool, workers: int) -> float:
    """This process's share of each rate. Syncs in this process (the default): the connector workers split it.
    Syncs in executors of their own: an executor takes EXECUTOR_SHARE, and the processes serving content split the rest."""
    workers = max(1, int(workers))
    if not external_sync:
        return 1.0 / workers
    return EXECUTOR_SHARE if runs_syncs else API_SHARE / workers


# ---- the parts -------------------------------------------------------------------------------------------------

class _Bucket:
    """Holds one second's worth of tokens and refills at the rest of the rate: at most ``per_min`` in any minute."""

    def __init__(self, per_min: float, now: float) -> None:
        self.at = now
        self.set_rate(per_min, now)
        self.tokens = self.burst

    def set_rate(self, per_min: float, now: float) -> None:
        if hasattr(self, "tokens"):
            self._fill(now)
        self.per_min = per_min
        self.burst = max(1.0, per_min / 60.0)
        self.refill = max(per_min - self.burst, per_min / 2.0) / 60.0
        if hasattr(self, "tokens"):
            self.tokens = min(self.tokens, self.burst)

    def _fill(self, now: float) -> None:
        if now > self.at:
            self.tokens = min(self.burst, self.tokens + (now - self.at) * self.refill)
            self.at = now

    def ready_at(self, now: float) -> float:
        self._fill(now)
        return now if self.tokens >= 1.0 - _EPSILON else now + (1.0 - self.tokens) / self.refill

    def take(self, now: float) -> None:
        self._fill(now)
        self.tokens -= 1.0


class _Breaker:
    CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"

    def __init__(self) -> None:
        self.state = self.CLOSED
        self.opened_at = 0.0
        self.outcomes: deque[tuple[float, bool]] = deque(maxlen=BREAKER_CALLS)
        self.probes_sent = 0
        self.probes_passed = 0

    def current(self, now: float) -> str:
        if self.state == self.OPEN and now - self.opened_at >= BREAKER_COOL:
            self.state, self.probes_sent, self.probes_passed = self.HALF_OPEN, 0, 0
        return self.state

    def probe_free(self) -> bool:
        return self.state == self.HALF_OPEN and self.probes_sent < BREAKER_PROBES

    def record(self, now: float, *, failed: bool, probe: bool) -> None:
        if probe and self.state == self.HALF_OPEN:
            if failed:
                self._open(now)
                return
            self.probes_passed += 1
            if self.probes_passed >= BREAKER_PROBES:
                self.state = self.CLOSED
                self.outcomes.clear()
            return
        if self.state != self.CLOSED:
            return
        self.outcomes.append((now, failed))
        recent = [f for t, f in self.outcomes if now - t <= BREAKER_WINDOW]
        if len(recent) >= BREAKER_MIN_CALLS and sum(recent) / len(recent) > BREAKER_FAILED_RATIO:
            self._open(now)

    def _open(self, now: float) -> None:
        self.state, self.opened_at = self.OPEN, now
        self.outcomes.clear()


class _Waiter:
    __slots__ = ("cls", "loop", "future", "since", "woken")

    def __init__(self, cls: CallClass, loop: asyncio.AbstractEventLoop, since: float) -> None:
        self.cls = cls
        self.loop = loop
        self.future: Optional[asyncio.Future[None]] = None
        self.since = since
        self.woken = False

    def arm(self) -> "asyncio.Future[None]":
        """Called under the lock, on the waiter's own loop, before the lock is let go: a wake cannot be missed."""
        self.future = self.loop.create_future()
        self.woken = False
        return self.future

    def wake(self) -> None:
        """Under the lock. One wake per wait is enough; the waiter looks again at everything when it runs."""
        future = self.future
        if future is not None and not future.done() and not self.woken:
            self.woken = True
            with contextlib.suppress(RuntimeError):  # its loop has closed: nobody waits any more
                self.loop.call_soon_threadsafe(_resolve, future)


def _resolve(future: "asyncio.Future[None]") -> None:
    if not future.done():
        future.set_result(None)


class _Lane:
    """One identity: its buckets, its queues, its pause, its rate and its breaker."""

    def __init__(self, identity: str, configured: float, now: float) -> None:
        self.identity = identity
        self.configured = configured
        self.rate = configured
        self.bucket = _Bucket(configured, now)
        self.interactive = _Bucket(configured * INTERACTIVE_SHARE, now)
        self.slow = _Bucket(configured * BREAKER_OPEN_RATE, now)
        self.queues: dict[CallClass, deque[_Waiter]] = {c: deque() for c in WEIGHTS}
        self.finish: dict[CallClass, float] = dict.fromkeys(WEIGHTS, 0.0)
        self.vclock = 0.0
        self.paused_until = 0.0
        self.decrease_until = 0.0
        self.throttled_at = -1e18
        self.increased_at = -1e18
        self.breaker = _Breaker()

    def set_rate(self, rate: float, now: float) -> None:
        self.rate = rate
        self.bucket.set_rate(rate, now)
        self.interactive.set_rate(rate * INTERACTIVE_SHARE, now)

    def configure(self, configured: float, now: float) -> None:
        self.configured = configured
        self.slow.set_rate(configured * BREAKER_OPEN_RATE, now)
        self.set_rate(min(max(self.rate, configured * RATE_FLOOR), configured), now)

    def recover(self, now: float) -> None:
        """+5 % a minute once five minutes have passed without a 429, up to the configured rate."""
        if self.rate >= self.configured - _EPSILON:
            return
        start = max(self.throttled_at + CLEAN_BEFORE_INCREASE, self.increased_at)
        if now < start:
            return
        steps = int((now - start) // 60.0)
        if steps <= 0:
            return
        self.increased_at = start + steps * 60.0
        self.set_rate(min(self.configured, self.rate * (INCREASE ** steps)), now)

    def queued(self) -> int:
        return sum(len(q) for q in self.queues.values())

    def start_tag(self, cls: CallClass) -> float:
        """The virtual time the class's next call starts at: where its last one finished. A class that was idle starts
        from the identity's virtual clock instead (``RateGovernor._admit``), so idling earns it no credit."""
        return self.finish[cls]

    def remove(self, waiter: _Waiter) -> bool:
        queue = self.queues[waiter.cls]
        try:
            queue.remove(waiter)
        except ValueError:
            return False
        return True


@dataclass
class _Ticket:
    lane: _Lane
    cls: CallClass
    probe: bool


@dataclass
class _Until:
    seconds: float
    why: str


_SIGNAL = object()


# ---- the month's counters --------------------------------------------------------------------------------------

@dataclass
class _Month:
    month: str
    calls: int = 0
    bulk: int = 0
    token_requests: int = 0
    by_class: Counter = field(default_factory=Counter)
    by_status: Counter = field(default_factory=Counter)
    by_route: dict[str, Counter] = field(default_factory=dict)
    by_identity: Counter = field(default_factory=Counter)
    refused: Counter = field(default_factory=Counter)
    dirty: bool = False

    def count(self, cls: CallClass, route: str, status: str, identity: str) -> None:
        self.calls += 1
        if cls in CAPPED:
            self.bulk += 1
        self.by_class[cls.value] += 1
        self.by_status[status] += 1
        self.by_route.setdefault(route or "unknown", Counter())[status] += 1
        self.by_identity[identity] += 1
        self.dirty = True

    def as_doc(self, process: str, updated_at: int) -> dict[str, Any]:
        top = dict(self.by_identity.most_common(TOP_IDENTITIES))
        other = sum(self.by_identity.values()) - sum(top.values())
        if other:
            top["other"] = other
        return {
            "version": 1, "month": self.month, "process": process, "calls": self.calls, "bulk": self.bulk,
            "tokenRequests": self.token_requests, "byClass": dict(self.by_class), "byStatus": dict(self.by_status),
            "byRoute": {route: dict(c) for route, c in self.by_route.items()}, "byIdentity": top,
            "refused": dict(self.refused), "updatedAt": updated_at,
        }


def month_of(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m")


class BudgetLedger:
    """The connector's monthly counters in the config store, which a platform full sync's preparation leaves alone.

    ``/services/connectors/<id>/box/budget/<yyyy-mm>/<process>``: one key per process, written only by that process,
    so no write can lose another's. A restarted process has a new key; the month's total is the sum of them all.
    Notices are claimed under ``budget_notices`` so each goes out once a month whichever process sees it first, and
    ``budget_state`` keeps when the cap was reached, until the records it held back are queued again.
    """

    def __init__(self, config: "ConfigurationService", connector_id: str, process_id: str) -> None:
        self.config = config
        self.root = f"/services/connectors/{connector_id}/box"
        self.process_id = process_id.replace("/", "_") or "process"

    def month_dir(self, month: str) -> str:
        return f"{self.root}/budget/{month}/"

    def own_key(self, month: str) -> str:
        return f"{self.month_dir(month)}{self.process_id}"

    @property
    def state_key(self) -> str:
        return f"{self.root}/budget_state"

    async def write(self, month: str, doc: dict[str, Any]) -> bool:
        try:
            return bool(await self.config.update_config(self.own_key(month), lambda _current: doc, keep_in_cache=False))
        except ConnectionError:
            return False  # not kept: as a refused write

    async def others(self, month: str) -> tuple[int, int]:
        """Calls and bulk calls of the month by every other process's key, read uncached. Raises when it cannot tell."""
        own = self.own_key(month)
        calls = bulk = 0
        for key in await self.config.list_keys_in_directory(self.month_dir(month)):
            if key == own:
                continue
            doc = await self.config.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
            if isinstance(doc, Mapping):
                calls += _count(doc.get("calls"))
                bulk += _count(doc.get("bulk"))
        return calls, bulk

    async def claim_notice(self, month: str, name: str) -> bool:
        return bool(await self.config.create_config_if_absent(f"{self.root}/budget_notices/{month}/{name}", {"at": int(time.time() * 1000)}))

    async def capped_since(self) -> Optional[int]:
        value = await self.config.get_config(self.state_key, use_cache=False, keep_in_cache=False, raise_on_error=True)
        return _count(value.get("cappedSince")) or None if isinstance(value, Mapping) else None

    async def note_capped(self, at_ms: int) -> None:
        await self.config.create_config_if_absent(self.state_key, {"cappedSince": at_ms})

    async def clear_capped(self) -> None:
        await self.config.delete_config(self.state_key)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


NoticeSender = Callable[[str, int, int, int], Awaitable[None]]


# ---- the governor ----------------------------------------------------------------------------------------------

# One governor per connector per process, found through the process's config service: a connector the platform builds
# again (new credentials or filters, or its cache dropped it) keeps the old one's pauses, rate and counts. Two governors
# would each take the whole rate, and the newer would write its smaller counts over the older's under the same key.
_GOVERNORS: "WeakKeyDictionary[object, dict[str, RateGovernor]]" = WeakKeyDictionary()
_GOVERNORS_LOCK = threading.Lock()


def governor_for(config: object, connector_id: str, build: Callable[[], "RateGovernor"]) -> tuple["RateGovernor", bool]:
    """This process's governor for the connector, built with ``build`` the first time. True when it was built now."""
    with _GOVERNORS_LOCK:
        by_connector = _GOVERNORS.get(config)
        if by_connector is None:
            by_connector = _GOVERNORS[config] = {}
        found = by_connector.get(connector_id)
        if found is not None:
            return found, False
        found = by_connector[connector_id] = build()
        return found, True

class RateGovernor:
    """Admits one connector's Box calls in this process: ``await run(identity, cls, fn)`` runs ``fn`` (one attempt)
    as often as the rules above allow, and returns its result or raises its last error, or a ``GovernorRefusal``."""

    def __init__(
        self,
        per_identity_rate: float = GovernorSettings.per_identity_rate_per_min,
        global_rate: float = GovernorSettings.global_rate_per_min,
        classes: Mapping[CallClass, int] = WEIGHTS,
        cap: Optional[int] = None,
        clock: Optional[Clock] = None,
        *,
        total_notice: Optional[int] = None,
        max_concurrency: int = GovernorSettings.max_concurrency,
        share: float = 1.0,
        default_class: CallClass = CallClass.INCREMENTAL,
        ledger: Optional[BudgetLedger] = None,
        notify: Optional[NoticeSender] = None,
        classify: Callable[[BaseException], Outcome] = box_outcome,
        logger: Optional[logging.Logger] = None,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.clock = clock or default_clock()
        self.weights = dict(classes)
        self.default_class = default_class
        self.ledger = ledger
        self.notify = notify
        self.classify = classify
        self.logger = logger or logging.getLogger(__name__)
        self.rng = rng or random.Random()
        self._lock = threading.Lock()
        self._lanes: dict[str, _Lane] = {}
        self._slot_waiters: set[_Waiter] = set()
        self._throttled: deque[tuple[float, str, float]] = deque()
        self._global_paused_until = 0.0
        self._inflight = 0
        self._inflight_interactive = 0
        self._busy = False
        self._next_refresh = self._next_flush = self._next_log = 0.0
        self._others_calls = self._others_bulk = 0
        self._others_known = False
        self._noticed: set[tuple[str, str]] = set()
        # The pressure to tell at the next tick, and when the last such notice went out; pressure within the hour after
        # one is dropped, not kept for later.
        self._pressure: Optional[str] = None
        self._pressure_told_at: Optional[float] = None
        self._capped_noted: Optional[str] = None
        self._minute = Counter()
        # Every Box call this process made, whatever the month: a run's share of them bounds work within the run.
        self.calls_made = 0
        self._month = _Month(month_of(self.clock.utc_now()))
        self._old_months: list[_Month] = []
        self._per_identity = float(per_identity_rate)
        self._global_rate = float(global_rate)
        self._share = share
        self._cap = cap
        self._total_notice = total_notice
        self.max_concurrency = max(1, int(max_concurrency))
        self._global = _Bucket(self._global_rate * share, self.clock.monotonic())

    @classmethod
    def from_settings(cls, settings: GovernorSettings, **kwargs: Any) -> "RateGovernor":  # noqa: ANN401 - the constructor's keywords
        return cls(
            settings.per_identity_rate_per_min, settings.global_rate_per_min, WEIGHTS, settings.monthly_bulk_call_cap,
            kwargs.pop("clock", None), total_notice=settings.monthly_total_call_notice,
            max_concurrency=settings.max_concurrency, **kwargs,
        )

    # ---- configuration ----------------------------------------------------------------------------------------

    def reconfigure(self, settings: GovernorSettings) -> None:
        """New sync settings: a raised cap or rate takes effect at the next admission."""
        with self._lock:
            self._per_identity = settings.per_identity_rate_per_min
            self._global_rate = settings.global_rate_per_min
            self._cap = settings.monthly_bulk_call_cap
            self._total_notice = settings.monthly_total_call_notice
            self.max_concurrency = settings.max_concurrency
            self._apply_rates()
        self._wake_all()

    def set_share(self, share: float) -> None:
        with self._lock:
            if abs(share - self._share) < _EPSILON:
                return
            self._share = share
            self._apply_rates()

    def _apply_rates(self) -> None:
        now = self.clock.monotonic()
        self._global.set_rate(self._global_rate * self._share, now)
        for lane in self._lanes.values():
            lane.configure(self._per_identity * self._share, now)

    @property
    def per_identity_rate(self) -> float:
        """This process's configured rate for one identity, a minute."""
        return self._per_identity * self._share

    # ---- the cap ----------------------------------------------------------------------------------------------

    def bulk_used(self) -> int:
        with self._lock:
            self._roll_month()
            return self._others_bulk + self._month.bulk

    def total_used(self) -> int:
        with self._lock:
            self._roll_month()
            return self._others_calls + self._month.calls

    def bulk_allowed(self) -> bool:
        """False once the month's bulk calls, every process's, reach the cap (read again at most once a minute)."""
        with self._lock:
            self._roll_month()
            return not self._bulk_exhausted()

    def _bulk_exhausted(self) -> bool:
        return self._cap is not None and self._others_bulk + self._month.bulk >= self._cap

    async def refresh(self) -> None:
        """Read the other processes' counters now, whatever the minute."""
        with self._lock:
            self._next_refresh = 0.0
        await self._tick(force=True)

    # ---- admission --------------------------------------------------------------------------------------------

    async def run(
        self,
        identity: Optional[str],
        cls: Optional[CallClass],
        fn: Callable[[], Awaitable[T]],
        *,
        route: str = "",
        attempts: Optional[int] = None,
    ) -> T:
        """Run ``fn`` as ``identity`` (None: the service account) for ``cls`` (None: the caller's ``call_class``).
        ``attempts`` bounds the tries, whatever the failure (1: no retry)."""
        identity = identity or SERVICE_ACCOUNT
        cls = cls or current_call_class(self.default_class)
        await self._tick()
        tries = throttles = server_failures = 0
        throttled_since: Optional[float] = None
        while True:
            ticket = await self._admit(identity, cls)
            tries += 1
            try:
                result = await fn()
            except asyncio.CancelledError:
                self._done(ticket, route, "cancelled", Failure.FINAL)
                raise
            except Exception as error:
                outcome = self.classify(error)
                self._done(ticket, route, outcome.status, outcome.failure)
                if attempts is not None and tries >= attempts:
                    raise
                if outcome.failure is Failure.THROTTLED:
                    wait = self._on_throttled(ticket.lane, outcome.retry_after)
                    throttles += 1
                    now = self.clock.monotonic()
                    throttled_since = now if throttled_since is None else throttled_since
                    # Told only when a call gives up: a pause, even of everyone, that the calls outwait lost nothing.
                    background = cls is not CallClass.INTERACTIVE
                    if throttles >= THROTTLED_TRIES:
                        if background:
                            self._note_pressure("throttled", now)
                        raise
                    if cls is CallClass.INTERACTIVE:
                        if wait > INTERACTIVE_MAX_WAIT:
                            raise
                    elif now - throttled_since + wait > THROTTLE_PATIENCE:
                        self._note_pressure("throttled", now)
                        raise
                    continue
                if outcome.failure is Failure.SERVER and server_failures < len(SERVER_BACKOFF):
                    delay = SERVER_BACKOFF[server_failures] * self.rng.uniform(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)
                    server_failures += 1
                    await _sleep(self.clock, delay, "backoff")
                    continue
                raise
            self._done(ticket, route, "ok", None)
            return result

    async def _admit(self, identity: str, cls: CallClass) -> _Ticket:
        waiter = _Waiter(cls, asyncio.get_running_loop(), self.clock.monotonic())
        with self._lock:
            lane = self._lane(identity)
            if not lane.queues[cls]:
                lane.finish[cls] = max(lane.finish[cls], lane.vclock)
            lane.queues[cls].append(waiter)
        try:
            while True:
                with self._lock:
                    decision = self._try_admit(lane, waiter, self.clock.monotonic())
                if isinstance(decision, _Ticket):
                    return decision
                if isinstance(decision, GovernorRefusal):
                    raise decision
                if decision is _SIGNAL:
                    await waiter.future  # type: ignore[misc]
                else:
                    await _sleep(self.clock, decision.seconds, decision.why)  # type: ignore[union-attr]
        except BaseException:
            with self._lock:
                self._slot_waiters.discard(waiter)
                if lane.remove(waiter):
                    self._wake_selected(lane, self.clock.monotonic())
            raise

    def _lane(self, identity: str) -> _Lane:
        lane = self._lanes.get(identity)
        if lane is None:
            lane = self._lanes[identity] = _Lane(identity, self._per_identity * self._share, self.clock.monotonic())
        return lane

    def _try_admit(self, lane: _Lane, waiter: _Waiter, now: float) -> object:
        """Under the lock: a ticket, a refusal, a time to sleep, or _SIGNAL to wait for a wake."""
        self._roll_month()
        cls = waiter.cls
        if cls in CAPPED and self._bulk_exhausted():
            return self._refuse(lane, waiter, BudgetExhausted(), now)
        breaker = lane.breaker.current(now)
        probe = breaker == _Breaker.HALF_OPEN and lane.breaker.probe_free()
        if cls in CAPPED and breaker != _Breaker.CLOSED and not probe:
            return self._refuse(lane, waiter, BreakerOpen(max(1.0, lane.breaker.opened_at + BREAKER_COOL - now)), now)
        lane.recover(now)
        selected = self._select(lane, now)
        if selected is not waiter:
            waiter.arm()
            # Which waiter goes next can change by time alone (a share refills): the one that now does may be waiting
            # for a wake, and nothing else would send it.
            if selected is not None:
                selected.wake()
            return _SIGNAL
        paused = max(lane.paused_until, self._global_paused_until)
        if cls is CallClass.INTERACTIVE and paused - now > INTERACTIVE_MAX_WAIT:
            return self._refuse(lane, waiter, Throttled(paused - now), now)
        ready = self._ready_at(lane, cls, now, slow=breaker != _Breaker.CLOSED and not probe)
        if ready > now + _EPSILON:
            return _Until(ready - now, "pause" if paused >= ready - _EPSILON else "pace")
        if not self._slot_free(cls):
            waiter.arm()
            self._slot_waiters.add(waiter)
            return _SIGNAL
        lane.bucket.take(now)
        self._global.take(now)
        if cls is CallClass.INTERACTIVE:
            lane.interactive.take(now)
            self._inflight_interactive += 1
        else:
            self._inflight += 1
        if breaker != _Breaker.CLOSED:
            if probe:
                lane.breaker.probes_sent += 1
            else:
                lane.slow.take(now)
        lane.queues[cls].popleft()
        start = lane.start_tag(cls)
        lane.vclock = start
        lane.finish[cls] = start + 1.0 / self.weights[cls]
        self._wake_selected(lane, now)
        return _Ticket(lane, cls, probe)

    def _refuse(self, lane: _Lane, waiter: _Waiter, refusal: GovernorRefusal, now: float) -> GovernorRefusal:
        lane.remove(waiter)
        self._month.refused[refusal.code] += 1
        self._minute["refused"] += 1
        self._wake_selected(lane, now)
        return refusal

    def _common_ready(self, lane: _Lane, now: float) -> float:
        return max(lane.paused_until, self._global_paused_until, lane.bucket.ready_at(now), self._global.ready_at(now))

    def _ready_at(self, lane: _Lane, cls: CallClass, now: float, *, slow: bool) -> float:
        ready = self._common_ready(lane, now)
        if cls is CallClass.INTERACTIVE:
            ready = max(ready, lane.interactive.ready_at(now))
        if slow:
            ready = max(ready, lane.slow.ready_at(now))
        return ready

    def _select(self, lane: _Lane, now: float) -> Optional[_Waiter]:
        """The waiter this identity serves next: the backlogged class with the smallest finish tag among those that
        could go when the next common token comes; INTERACTIVE only once its share has a token."""
        backlogged = [c for c, q in lane.queues.items() if q]
        if not backlogged:
            return None
        common = self._common_ready(lane, now)

        def ready(c: CallClass) -> float:
            return max(common, lane.interactive.ready_at(now)) if c is CallClass.INTERACTIVE else common

        eligible = [c for c in backlogged if ready(c) <= common + _EPSILON]
        if eligible:
            chosen = min(eligible, key=lambda c: (lane.start_tag(c) + 1.0 / self.weights[c], _TIE_ORDER[c]))
        else:
            chosen = min(backlogged, key=ready)
        return lane.queues[chosen][0]

    def _wake_selected(self, lane: _Lane, now: float) -> None:
        nxt = self._select(lane, now)
        if nxt is not None:
            nxt.wake()

    def _slot_free(self, cls: CallClass) -> bool:
        if cls is CallClass.INTERACTIVE:
            return self._inflight_interactive < INTERACTIVE_SLOTS
        return self._inflight < self.max_concurrency

    def _wake_all(self) -> None:
        with self._lock:
            waiters = list(self._slot_waiters)
            self._slot_waiters.clear()
            now = self.clock.monotonic()
            heads = [self._select(lane, now) for lane in self._lanes.values()]
        for waiter in [*waiters, *[h for h in heads if h is not None]]:
            waiter.wake()

    def _done(self, ticket: _Ticket, route: str, status: str, failure: Optional[Failure]) -> None:
        now = self.clock.monotonic()
        with self._lock:
            if ticket.cls is CallClass.INTERACTIVE:
                self._inflight_interactive -= 1
            else:
                self._inflight -= 1
            if failure is not Failure.THROTTLED:
                was_open = ticket.lane.breaker.state == _Breaker.OPEN
                ticket.lane.breaker.record(now, failed=failure in (Failure.SERVER, Failure.NETWORK), probe=ticket.probe)
                if not was_open and ticket.lane.breaker.state == _Breaker.OPEN and ticket.cls is not CallClass.INTERACTIVE:
                    self._pressure_noted("failing", now)
            elif ticket.probe and ticket.lane.breaker.probes_sent > 0:
                # A 429 says nothing about whether Box works again: another call probes instead.
                ticket.lane.breaker.probes_sent -= 1
            self._roll_month()
            self._month.count(ticket.cls, route, status, ticket.lane.identity)
            self.calls_made += 1
            counted = _COUNTED.get()
            if counted is not None:
                counted.calls += 1
            self._minute["calls"] += 1
            if failure is Failure.THROTTLED:
                self._minute["throttled"] += 1
            waiters = list(self._slot_waiters)
            self._slot_waiters.clear()
        for waiter in waiters:
            waiter.wake()

    def _on_throttled(self, lane: _Lane, retry_after: Optional[float]) -> float:
        """Box answered 429: pause the identity, halve its rate once a window, and pause everyone if three identities
        were throttled within a minute. Returns how long the identity is paused."""
        wait = DEFAULT_RETRY_AFTER if retry_after is None else retry_after
        now = self.clock.monotonic()
        with self._lock:
            pause = wait * (1.0 + self.rng.uniform(0.0, PAUSE_JITTER))
            resume = max(lane.paused_until, now + pause)
            note_backoff_wait(resume - max(lane.paused_until, now))
            lane.paused_until = resume
            if now >= lane.decrease_until:
                lane.set_rate(max(lane.configured * RATE_FLOOR, lane.rate * DECREASE), now)
                lane.decrease_until = now + wait
            lane.throttled_at = now
            lane.increased_at = now
            self._throttled.append((now, lane.identity, wait))
            while self._throttled and now - self._throttled[0][0] > GLOBAL_PAUSE_WINDOW:
                self._throttled.popleft()
            shortest: dict[str, float] = {}
            for _, identity, waited in self._throttled:
                shortest[identity] = min(waited, shortest.get(identity, waited))
            if len(shortest) >= GLOBAL_PAUSE_IDENTITIES:
                self._global_paused_until = max(self._global_paused_until, now + min(shortest.values()))
            return resume - now

    def _note_pressure(self, kind: str, now: float) -> None:
        with self._lock:
            self._pressure_noted(kind, now)

    def _pressure_noted(self, kind: str, now: float) -> None:
        """Under the lock. The first pressure since the last notice is the one told."""
        if self._pressure_told_at is not None and now - self._pressure_told_at < PRESSURE_NOTICE_EVERY:
            return
        if self._pressure is None:
            self._pressure = kind

    async def _send_pressure(self) -> None:
        with self._lock:
            kind, self._pressure = self._pressure, None
            if kind is None or self.notify is None:
                return
            self._pressure_told_at = self.clock.monotonic()
        self.logger.warning("box.governor.pressure", extra={"pressure": kind})
        try:
            await self.notify(kind, 0, 0, 0)
        except Exception as e:
            error_class.log_failure(self.logger, "box.governor.notice_failed", e, include_error_text=False)

    # ---- accounting -------------------------------------------------------------------------------------------

    def count_token_request(self) -> None:
        """A token request, made in a Box thread inside the caller's context: it counts against the allowance."""
        cls = current_call_class(self.default_class)
        with self._lock:
            self._roll_month()
            self._month.count(cls, "token", "ok", SERVICE_ACCOUNT)
            self._month.token_requests += 1

    def _roll_month(self) -> None:
        month = month_of(self.clock.utc_now())
        if month != self._month.month:
            if self._month.dirty:
                self._old_months.append(self._month)
            self._month = _Month(month)
            self._others_calls = self._others_bulk = 0
            self._others_known = False
            self._next_refresh = 0.0

    async def flush(self) -> None:
        """Write this process's counters now (the end of a run, or the connector's), and log the minute's line."""
        await self._tick(force=True)

    async def _tick(self, *, force: bool = False) -> None:
        now = self.clock.monotonic()
        with self._lock:
            self._roll_month()
            if self._busy:
                return
            refresh = self.ledger is not None and (force or now >= self._next_refresh)
            write = self.ledger is not None and (force or now >= self._next_flush) and (self._month.dirty or self._old_months)
            log = force or now >= self._next_log
            pressure = self._pressure is not None and self.notify is not None
            if not (refresh or write or log or pressure):
                return
            self._busy = True
            if refresh:
                self._next_refresh = now + REFRESH_EVERY
            if write:
                self._next_flush = now + REFRESH_EVERY
            if log:
                self._next_log = now + REFRESH_EVERY
        try:
            if write:
                await self._write_counters()
            if refresh:
                await self._refresh_others()
            if log:
                self._log_minute()
            await self._send_notices()
            await self._send_pressure()
        finally:
            with self._lock:
                self._busy = False

    async def _write_counters(self) -> None:
        assert self.ledger is not None
        with self._lock:
            months = [*self._old_months, self._month]
            self._old_months = []
            docs = [(m, m.as_doc(self.ledger.process_id, int(self.clock.utc_now().timestamp() * 1000))) for m in months]
            for m in months:
                m.dirty = False
        for month, doc in docs:
            try:
                saved = await self.ledger.write(month.month, doc)
            except Exception as e:
                error_class.log_failure(self.logger, "box.governor.counters_write_failed", e, include_error_text=False)
                saved = False
            if not saved:
                with self._lock:
                    month.dirty = True
                    if month is not self._month:
                        self._old_months.append(month)

    async def _refresh_others(self) -> None:
        assert self.ledger is not None
        with self._lock:
            month = self._month.month
        try:
            calls, bulk = await self.ledger.others(month)
        except Exception as e:
            # The last totals read stand; until a first read, this process's own counts bound it.
            error_class.log_failure(self.logger, "box.governor.counters_read_failed", e, include_error_text=False)
            return
        with self._lock:
            if self._month.month == month:
                self._others_calls, self._others_bulk, self._others_known = calls, bulk, True
        self._wake_all()

    async def _send_notices(self) -> None:
        if self.ledger is None or self.notify is None:
            return
        with self._lock:
            month = self._month.month
            bulk, total = self._others_bulk + self._month.bulk, self._others_calls + self._month.calls
            limits = (("bulk", bulk, self._cap), ("total", total, self._total_notice))
            capped = self._bulk_exhausted() and self._capped_noted != month
        if capped:
            try:
                await self.ledger.note_capped(int(self.clock.utc_now().timestamp() * 1000))
                with self._lock:
                    self._capped_noted = month
            except Exception as e:
                error_class.log_failure(self.logger, "box.governor.cap_state_write_failed", e, include_error_text=False)
        for kind, used, limit in limits:
            if not limit:
                continue
            for level in NOTICE_LEVELS:
                name = f"{kind}-{level}"
                if used * 100 < limit * level or (month, name) in self._noticed:
                    continue
                self._noticed.add((month, name))
                try:
                    first = await self.ledger.claim_notice(month, name)
                except Exception as e:
                    # The store cannot say whether another process told the admin: this one does, once.
                    error_class.log_failure(self.logger, "box.governor.notice_claim_failed", e, include_error_text=False)
                    first = True
                if first:
                    self.logger.warning("box.governor.notice", extra={"budget": kind, "level": level, "used": used,
                                                                      "limit": limit})
                    try:
                        await self.notify(kind, level, used, limit)
                    except Exception as e:
                        error_class.log_failure(self.logger, "box.governor.notice_failed", e, include_error_text=False)

    def _log_minute(self) -> None:
        with self._lock:
            minute, self._minute = self._minute, Counter()
            queued = Counter()
            slowest, most = "", 0
            for lane in self._lanes.values():
                for c, q in lane.queues.items():
                    queued[c.value] += len(q)
                if lane.queued() > most:
                    slowest, most = lane.identity, lane.queued()
            fields = {
                "calls": minute["calls"], "throttled": minute["throttled"], "refused": minute["refused"],
                "queued_interactive": queued[CallClass.INTERACTIVE.value],
                "queued_incremental": queued[CallClass.INCREMENTAL.value],
                "queued_bulk_index": queued[CallClass.BULK_INDEX.value], "queued_bulk": queued[CallClass.BULK.value],
                "slowest_identity": slowest, "slowest_queued": most,
                "bulk_used": self._others_bulk + self._month.bulk, "bulk_cap": self._cap or 0,
                "total_used": self._others_calls + self._month.calls,
            }
        if fields["calls"] or fields["refused"] or most:
            self.logger.info("box.governor.minute", extra=fields)

    # ---- for tests and the metrics line ----------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "inflight": self._inflight, "inflight_interactive": self._inflight_interactive,
                "global_paused_until": self._global_paused_until, "month": self._month.month,
                "calls": self._month.calls, "bulk": self._month.bulk, "token_requests": self._month.token_requests,
                "by_class": dict(self._month.by_class), "refused": dict(self._month.refused),
                "others_calls": self._others_calls, "others_bulk": self._others_bulk,
                "lanes": {
                    i: {"rate": lane.rate, "configured": lane.configured, "paused_until": lane.paused_until,
                        "breaker": lane.breaker.state, "queued": lane.queued()}
                    for i, lane in self._lanes.items()
                },
            }
