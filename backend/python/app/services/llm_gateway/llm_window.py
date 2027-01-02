"""How many indexing model calls run at once for each provider key, sized from what the provider allows.

``INDEXING_LLM_AUTO_CONCURRENCY`` turns it on: ``off`` (the default) keeps the fixed ``INDEXING_LLM_MAX_CONCURRENCY`` cap,
``observe`` keeps that cap too and only records what the window would do, ``on`` lets the window decide. A fixed cap set by
the operator always wins, so the window is then off.

The window of a key (model, endpoint and credential) lives in Redis and is shared by every process that calls the model:

* **Stated limits.** When responses carry rate-limit headers (``rate_hints``), indexing uses at most ``RATE_SHARE`` of the
  requests and tokens per minute, with call starts spaced out to match. The rest is left for chat, which shares the key.
* **No stated limits.** The window starts at the fixed cap's default and grows by one after each clean minute, only while
  it is full.
* **A 429, or little of a stated limit left,** halves the window at once and stops growth for ``HOLD_S``. After a 429 it also
  stays below the refused level for ``CEILING_S``. A key refused even at one call at a time has its calls spaced out.

* **Answers that take longer** (``SLOWER``) than at the starting size, two rounds in a row and with no stated limits, mean a server
  that queues instead of refusing: back to the starting size.
* **People using the same provider key** (``chat_presence``) keep a window without stated limits at its starting size, and no
  call starts while the provider refuses theirs.
* **This process falling behind** (``process_late_share``) means its own loops are the limit, and more calls only make each other
  late: no growth past ``LATE_HOLD_SHARE``, and past ``LATE_SHRINK_SHARE`` one call fewer a minute, down to the starting size.
* **Two lanes.** What makes a file searchable goes before what comes after it (``later``: classification, named entities).

It never grows past ``INDEXING_LLM_AUTO_MAX`` (16). When Redis cannot answer, a call takes the fixed cap instead. A call that
would wait longer than its caller can spend is refused with nothing sent (``WindowBusy``), so its job pauses without a slot.

``observe`` shows the limits providers state and the cuts, not how far the window would grow: the fixed cap still decides how
many calls run, and a window never grows past what was tried.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import random
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.core.org_context import spawn_detached, spawn_in_request
from app.services.llm_gateway import llm_window_lua as lua
from app.services.llm_gateway import wire
from app.services.llm_gateway.chat_presence import chat_state
from app.services.llm_gateway.fleet_redis import get_fleet_redis
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.utils.env_utils import env_int
from app.utils.error_class import log_failure
from app.utils.loop_lag_monitor import process_late_share

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from app.services.llm_gateway.fleet_redis import FleetRedis
    from app.services.llm_gateway.rate_hints import RateHints

logger = logging.getLogger(__name__)

Mode = Literal["off", "observe", "on"]

MODE_ENV = "INDEXING_LLM_AUTO_CONCURRENCY"
MAX_ENV = "INDEXING_LLM_AUTO_MAX"
DEFAULT_MAX = 16
MAX_MAX = 128
_FIXED_ENVS = ("INDEXING_LLM_MAX_CONCURRENCY", "MAX_CONCURRENT_INDEXING_LLM_CALLS")

RATE_SHARE = 0.5
GROW_EVERY_S = 60.0
#: With stated limits the pacing already keeps to the rate, so the window may follow sooner.
GROW_EVERY_STATED_S = 15.0
HOLD_S = 600.0
CEILING_S = 3600.0
LOW_SHARE = 0.2
EMPTY_SHARE = 0.05
SLOWER = 1.5
#: Calls differ in length, so a round is judged by this many answers.
ROUND_CALLS = 24
#: The share of the last minute this process's event loops ran late from which the window stops growing, and shrinks. Between
#: the two, more calls at once still get more work done, only each more slowly.
LATE_HOLD_SHARE = 0.2
LATE_SHRINK_SHARE = 0.4
#: How long an answer about people using the key is good for.
CHAT_FRESH_S = 3.0
#: Token limits count the answer too, and only the input is known before a call.
OUTPUT_ALLOWANCE = 1.25
REDIS_OP_TIMEOUT_S = 2.0
#: Past the longest call (the gateway ends one at 600 s), so only a crash leaves a lease to expire.
LEASE_S = 660.0
_POLL_MAX_S = 2.0
#: The longest wait for a place: inside a stage job (whose run has a deadline and pauses cheaply), and elsewhere.
MAX_WAIT_JOB_S = 90.0
MAX_WAIT_S = 300.0
BUSY_RETRY_AFTER_S = 60.0
#: A release Redis did not confirm is tried again after these waits; the lease's expiry is the last resort.
_RELEASE_RETRY_S = (1.0, 3.0, 10.0, 30.0, 60.0, 120.0)
_RENEW_AFTER_S = 15.0
_SEEN_FOR_S = 60.0
_MAX_KEYS = 1024
_TOO_MANY_REQUESTS = 429

#: One hash of ``pk -> "limit:epoch_ms"``, so the stage consumers can follow windows other processes hold.
LIMITS_KEY = "llmw:limits"
LIMITS_FRESH_S = 600.0
_PUBLISH_EVERY_S = 5.0


def configured_mode() -> Mode:
    """The mode this process runs in, from its environment and state store."""
    raw = os.getenv(MODE_ENV, "").strip().lower()
    if raw in ("", "off"):
        return "off"
    if raw not in ("observe", "on"):
        logger.warning("llm_window.unknown_mode")
        return "off"
    if any(env_int(name, None) is not None for name in _FIXED_ENVS):
        logger.info("llm_window.fixed_cap_wins")
        return "off"
    from app.services.redis.connection_provider_factory import default_redis_mode

    if default_redis_mode() in ("postgres", "inprocess"):
        # Each process would count only its own calls, and together they could pass the share.
        logger.warning("llm_window.needs_shared_redis")
        return "off"
    return "observe" if raw == "observe" else "on"


def configured_max() -> int:
    return env_int(MAX_ENV, DEFAULT_MAX, lo=1, hi=MAX_MAX)


@dataclass
class Ticket:
    """One admitted call. The gateway sets ``seen`` to the call's wire outcome before it sends, and says how the call ended
    where no wire hook could see it."""

    seen: wire.WireOutcome | None = None
    succeeded: bool = False
    #: Set for a throttle no wire hook saw (a client that could not be observed).
    throttled: bool = False
    done: bool = False
    started: float = 0.0
    #: Whether the lease is still held, after making it last again.
    renew: Callable[[], Awaitable[bool]] | None = None
    #: Settles the call and gives its lease back. Whoever sets ``handed_over`` calls it, once the request has ended.
    finish: Callable[[], Awaitable[None]] | None = None
    handed_over: bool = False
    later: bool = False

    async def confirm(self) -> None:
        """After another wait: raises ``WindowBusy`` when the lease ran out meanwhile, as the place may be another call's now."""
        if self.renew is not None and not await self.renew():
            raise WindowBusy(BUSY_RETRY_AFTER_S)

    async def begin(self, seen: wire.WireOutcome) -> None:
        """The call is about to be made: its lease and its duration count from here."""
        self.seen = seen
        if self.renew is not None:
            await self.renew()


class WindowBusy(Exception):
    """No place came free within the time this call may wait. Nothing was sent."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("no place in the model's window came free in time")
        self.retry_after = retry_after


@dataclass
class _Seen:
    limit: int
    in_use: int
    at: float
    waiting: int = 0
    published_at: float = 0.0
    published: int = 0
    stated: tuple[float | None, float | None] | None = None
    origin: wire.Origin | None = None
    chat: tuple[bool, bool] = (False, False)
    chat_at: float | None = None


class LLMWindow:
    def __init__(
        self,
        start: int,
        *,
        cap: int = DEFAULT_MAX,
        mode: Mode = "on",
        lease_s: float = LEASE_S,
        fleet: Callable[[], FleetRedis | None] = get_fleet_redis,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        late_share: Callable[[], float] = process_late_share,
    ) -> None:
        super().__init__()
        self._late_share = late_share
        self.mode: Mode = mode
        self.cap = max(1, cap)
        self.start = min(max(1, start), self.cap)
        self._lease_ms = int(lease_s * 1000)
        self._fleet = fleet
        self._sleep = sleep
        self._monotonic = monotonic
        # Calls of every key together in this process: many keys must not add up to an unbounded number.
        self._total = CrossLoopSemaphore(self.cap * 2)
        # One waiter per key asks Redis at a time, so a queue of calls is served in order and costs one poll.
        self._turns: OrderedDict[str, CrossLoopSemaphore] = OrderedDict()
        self._seen: OrderedDict[str, _Seen] = OrderedDict()
        self._lock = threading.Lock()
        self._releases: set[asyncio.Task[None]] = set()

    # -- one call --

    @contextlib.asynccontextmanager
    async def slot(
        self, pk: str, tokens: int, fallback: Callable[[], contextlib.AbstractAsyncContextManager[None]],
        *, max_wait_s: float = MAX_WAIT_S, later: bool = False,
    ) -> AsyncGenerator[Ticket, None]:
        """Hold a place in the key's window for one call. ``fallback`` is the fixed cap: it is what admits the call in
        ``observe`` mode and whenever the window's Redis cannot be read. Raises ``WindowBusy`` past ``max_wait_s``. ``later`` lets the
        key's other waiting calls go first."""
        fleet = self._fleet()
        ticket = Ticket(later=later)
        if fleet is None:
            async with fallback():
                yield ticket
            return
        size = int(max(0, tokens) * OUTPUT_ALLOWANCE)
        if self.mode != "on":
            async with fallback():
                token = await self._acquire(fleet, pk, size, force=True, later=later)
                self._start(fleet, pk, token, ticket)
                ticket.finish = functools.partial(self._finish, fleet, pk, token, ticket, size)
                try:
                    yield ticket
                finally:
                    if not ticket.handed_over:
                        await ticket.finish()
            return
        give_up_at = self._monotonic() + max_wait_s
        token = await self._acquire(fleet, pk, size, force=False, max_wait_s=max_wait_s, later=later)
        if token is None:
            async with fallback():
                yield ticket
            return
        self._start(fleet, pk, token, ticket)
        ticket.finish = functools.partial(self._finish, fleet, pk, token, ticket, size)
        try:
            async with contextlib.AsyncExitStack() as stack:
                try:
                    async with asyncio.timeout(max(0.0, give_up_at - self._monotonic())):
                        await stack.enter_async_context(self._total.slot())
                except TimeoutError:
                    raise WindowBusy(BUSY_RETRY_AFTER_S) from None
                yield ticket
        finally:
            if not ticket.handed_over:
                await ticket.finish()

    def _start(self, fleet: FleetRedis, pk: str, token: str | None, ticket: Ticket) -> None:
        granted = ticket.started = self._monotonic()

        async def renew() -> bool:
            ticket.started = self._monotonic()
            if token is not None and ticket.started - granted > _RENEW_AFTER_S:
                # The wait since the grant (for another permit) must not eat into the lease of a long call.
                with contextlib.suppress(Exception):
                    (held,) = await self._run(fleet, lua.RENEW, pk, token, self._lease_ms)
                    return bool(int(held))
            return True  # also when Redis cannot say

        ticket.renew = renew

    async def _acquire(
        self, fleet: FleetRedis, pk: str, tokens: int, *, force: bool, max_wait_s: float = MAX_WAIT_S, later: bool = False
    ) -> str | None:
        """A lease on the key's window, or None when Redis could not say. Waits for room unless ``force``."""
        token = uuid.uuid4().hex
        asked = False
        give_up_at = self._monotonic() + max_wait_s
        self._note_waiting(pk, 1)
        try:
            async with contextlib.AsyncExitStack() as stack:
                if not force:
                    try:
                        async with asyncio.timeout(max_wait_s):
                            await stack.enter_async_context(self._turn(f"{pk}:later" if later else pk).slot())
                    except TimeoutError:
                        raise WindowBusy(BUSY_RETRY_AFTER_S) from None
                while True:
                    chatting, refused = await self._chat(fleet, pk)
                    if refused and not force:
                        # The provider is refusing people: nothing of ours goes out meanwhile.
                        if self._monotonic() + _POLL_MAX_S > give_up_at:
                            raise WindowBusy(BUSY_RETRY_AFTER_S)
                        await self._sleep(_POLL_MAX_S * random.uniform(1.0, 1.1))
                        continue
                    asked = True
                    granted, wait_ms, limit, in_flight = await self._run(
                        fleet, lua.ACQUIRE, pk, token, self._lease_ms, tokens, "1" if force else "0", "1" if later else "0",
                        "chat" if chatting else "",
                    )
                    self._note(pk, int(limit), int(in_flight))
                    if int(granted):
                        await self._publish(fleet, pk, int(limit))
                        return token
                    wait_s = max(0.02, int(wait_ms) / 1000)
                    if self._monotonic() + wait_s > give_up_at:
                        raise WindowBusy(max(BUSY_RETRY_AFTER_S, wait_s))
                    # Long waits are asked about again: the pause may be lifted or lengthened meanwhile.
                    await self._sleep(min(_POLL_MAX_S, wait_s) * random.uniform(1.0, 1.1))
        except WindowBusy:
            raise
        except Exception as exc:
            self._log_unavailable(exc)
            if asked:
                # The script may have run and only its reply was lost.
                self._release_later(fleet, pk, token)
            return None
        except BaseException:
            if asked:
                # Cancelled around the script: the lease may have been granted, so it is given back.
                self._release_later(fleet, pk, token, at_once=True)
            raise
        finally:
            self._note_waiting(pk, -1)

    async def _finish(
        self, fleet: FleetRedis, pk: str, token: str | None, ticket: Ticket, tokens: int
    ) -> None:
        if token is None or ticket.done:
            return
        ticket.done = True
        latency = max(0.0, self._monotonic() - ticket.started)
        work = spawn_in_request(self._settle(fleet, pk, token, ticket, tokens, latency))
        # The lease goes back even when the call was cancelled; a crash leaves it to its expiry.
        await asyncio.shield(work)

    async def _settle(
        self, fleet: FleetRedis, pk: str, token: str, ticket: Ticket, tokens: int, latency_s: float
    ) -> None:
        seen = ticket.seen
        verdict, retry_after, hints = "none", -1.0, None
        if not ticket.succeeded and (seen is None or not seen.sent):
            verdict = "unsent"
        if ticket.throttled or (seen is not None and _TOO_MANY_REQUESTS in seen.statuses):
            verdict = "throttle"
        elif ticket.succeeded or (seen is not None and seen.status is not None and 200 <= seen.status < 300):
            verdict = "ok"
        if seen is not None:
            hints = seen.rate_hints
            if seen.origin is not None:
                self._note_origin(pk, seen.origin)
            retry_after = -1.0 if seen.retry_after is None else seen.retry_after * 1000
        try:
            limit, changed, stated, in_flight = await self._run(
                fleet, lua.SETTLE, pk, token, self._lease_ms, verdict, int(retry_after), int(latency_s * 1000), tokens,
                (hints.requests_per_minute or 0) * RATE_SHARE if hints else 0,
                (hints.tokens_per_minute or 0) * RATE_SHARE if hints else 0,
                hints.left if hints and hints.left is not None else -1,
                int(hints.left_reset_s * 1000) if hints and hints.left_reset_s is not None else -1,
                int(GROW_EVERY_S * 1000), int(GROW_EVERY_STATED_S * 1000), int(HOLD_S * 1000), int(CEILING_S * 1000),
                LOW_SHARE, EMPTY_SHARE, "1" if ticket.later else "0", SLOWER, ROUND_CALLS, self._behind(),
                "chat" if self._chatting(pk) else "",
            )
        except Exception as exc:
            self._log_unavailable(exc)
            self._release_later(fleet, pk, token)
            return
        if hints is not None:
            self._note_stated(pk, hints)
        change = changed.decode() if isinstance(changed, bytes) else str(changed)
        self._note(pk, int(limit), int(in_flight))
        if change:
            logger.info(
                "llm_window.changed",
                extra={
                    "change": change, "window": int(limit), "in_flight": int(in_flight), "limits_stated": bool(int(stated)),
                    "throttled": verdict == "throttle", "mode": self.mode, "provider_pk": pk,
                },
            )
        await self._publish(fleet, pk, int(limit))

    def _behind(self) -> int:
        """How far this process falls behind: 0 keeps up, 1 the window must not grow, 2 it must shrink."""
        late = self._late_share()
        return 2 if late >= LATE_SHRINK_SHARE else 1 if late >= LATE_HOLD_SHARE else 0

    def _release_later(self, fleet: FleetRedis, pk: str, token: str, *, at_once: bool = False) -> None:
        """Give a lease back in the background until Redis confirms it: a lease left behind blocks the key until it expires."""

        async def release() -> None:
            for wait_s in ((0.0,) if at_once else ()) + _RELEASE_RETRY_S:
                await self._sleep(wait_s)
                with contextlib.suppress(Exception):
                    await self._run(
                        fleet, lua.SETTLE, pk, token, self._lease_ms, "none", -1, 0, 0, 0, 0, -1, -1, 0, 0, 0, 0, 0, 0
                    )
                    return

        task = spawn_detached(release(), name="llm_window_release")
        # The loop keeps only weak references to its tasks.
        self._releases.add(task)
        task.add_done_callback(self._releases.discard)

    def _note_origin(self, pk: str, origin: wire.Origin) -> None:
        with self._lock:
            entry = self._entry_locked(pk)
            if entry.origin != origin:
                entry.origin, entry.chat_at = origin, None

    def _chatting(self, pk: str) -> bool:
        with self._lock:
            return self._entry_locked(pk).chat[0]

    async def _chat(self, fleet: FleetRedis, pk: str) -> tuple[bool, bool]:
        """Whether people use the key, and whether it is refusing them. Unknown before this process's first answer from it, and
        read as no when Redis cannot say: the window's own rules still hold."""
        with self._lock:
            entry = self._entry_locked(pk)
            origin, now = entry.origin, self._monotonic()
            if origin is None or (entry.chat_at is not None and now - entry.chat_at < CHAT_FRESH_S):
                return entry.chat
            entry.chat_at = now
        state = (False, False)
        with contextlib.suppress(Exception):
            state = await chat_state(fleet, origin)
        with self._lock:
            entry.chat = state
        return state

    def _note_stated(self, pk: str, hints: RateHints) -> None:
        """Say once per process and value what a provider states, so an operator can see it (``observe``)."""
        stated = (hints.requests_per_minute, hints.tokens_per_minute)
        if stated == (None, None):
            return
        with self._lock:
            entry = self._entry_locked(pk)
            if entry.stated is not None and all(
                (a is None) == (b is None) and (a is None or b is None or abs(a - b) <= b * 0.1)
                for a, b in zip(stated, entry.stated, strict=True)
            ):
                return
            entry.stated = stated
        logger.info(
            "llm_window.limits_stated",
            extra={"requests_per_minute": stated[0], "tokens_per_minute": stated[1], "mode": self.mode, "provider_pk": pk},
        )

    async def _run(self, fleet: FleetRedis, script: str, pk: str, *args: object) -> Any:  # noqa: ANN401 - a script's reply
        now = str(fleet.clock_ms()) if fleet.clock_ms is not None else ""
        tag = f"llmw:{{{pk}}}"
        return await asyncio.wait_for(
            fleet.client().eval(
                script, 2, fleet.key(f"{tag}:state"), fleet.key(f"{tag}:leases"), now, self.start, self.cap, *args
            ),
            REDIS_OP_TIMEOUT_S,
        )

    def _log_unavailable(self, exc: Exception) -> None:
        log_failure(logger, "llm_window.store_unavailable", exc, include_error_text=False)

    # -- what this process knows --

    def _turn(self, pk: str) -> CrossLoopSemaphore:
        with self._lock:
            turn = self._turns.get(pk)
            if turn is None:
                if len(self._turns) >= _MAX_KEYS:
                    for key in [k for k, t in self._turns.items() if t.in_use == 0 and t.waiting == 0][: _MAX_KEYS // 2]:
                        del self._turns[key]
                turn = self._turns[pk] = CrossLoopSemaphore(1)
            return turn

    def _entry_locked(self, pk: str) -> _Seen:
        entry = self._seen.get(pk)
        if entry is None:
            entry = self._seen[pk] = _Seen(self.start, 0, self._monotonic())
            while len(self._seen) > _MAX_KEYS:
                idle = next((k for k, e in self._seen.items() if e.waiting == 0 and k != pk), None)
                if idle is None:
                    break
                del self._seen[idle]
        self._seen.move_to_end(pk)
        return entry

    def _note(self, pk: str, limit: int, in_flight: int) -> None:
        with self._lock:
            entry = self._entry_locked(pk)
            entry.limit, entry.in_use, entry.at = limit, in_flight, self._monotonic()

    def _note_waiting(self, pk: str, change: int) -> None:
        with self._lock:
            self._entry_locked(pk).waiting += change

    def _recent(self) -> dict[str, _Seen]:
        now = self._monotonic()
        with self._lock:
            return {pk: e for pk, e in self._seen.items() if e.waiting > 0 or now - e.at <= _SEEN_FOR_S}

    def remaining(self) -> int:
        """Calls that can start without waiting on the busiest key this process used in the last minute."""
        room = [0 if e.waiting > 0 else max(0, e.limit - e.in_use) for e in self._recent().values()]
        return min([self._total.limit - self._total.in_use, *(room or [self.start])])

    def stats(self) -> dict[str, Any]:
        recent = self._recent()
        return {
            "mode": self.mode,
            "max": self.cap,
            "keys": {pk: {"limit": e.limit, "in_use": e.in_use, "waiting": e.waiting} for pk, e in recent.items()},
        }

    # -- the stage consumers --

    async def _publish(self, fleet: FleetRedis, pk: str, limit: int) -> None:
        now = self._monotonic()
        with self._lock:
            entry = self._entry_locked(pk)
            if entry.published == limit and entry.published_at and now - entry.published_at < _PUBLISH_EVERY_S * 12:
                return
            entry.published, entry.published_at = limit, now
        with contextlib.suppress(Exception):
            key = fleet.key(LIMITS_KEY)
            client = fleet.client()
            await asyncio.wait_for(client.hset(key, pk, f"{limit}:{int(time.time() * 1000)}"), REDIS_OP_TIMEOUT_S)
            await asyncio.wait_for(client.expire(key, 86_400), REDIS_OP_TIMEOUT_S)

    async def widest(self) -> int | None:
        """The widest window of any key in use lately, by any process. None when nothing is known."""
        fleet = self._fleet()
        if fleet is None:
            return None
        key = fleet.key(LIMITS_KEY)
        rows = await asyncio.wait_for(fleet.client().hgetall(key), REDIS_OP_TIMEOUT_S)
        now = time.time() * 1000
        limits: list[int] = []
        stale: list[Any] = []
        for pk, raw in rows.items():
            limit, _, at = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition(":")
            if limit.isdigit() and at.isdigit() and now - int(at) <= LIMITS_FRESH_S * 1000:
                limits.append(int(limit))
            else:
                stale.append(pk)
        if stale:
            await asyncio.wait_for(fleet.client().hdel(key, *stale), REDIS_OP_TIMEOUT_S)
        return max(limits) if limits else None


_process_lock = threading.Lock()


@functools.cache
def _build_process_window() -> LLMWindow | None:
    from app.utils.concurrency import MAX_CONCURRENT_INDEXING_LLM_CALLS
    from app.utils.worker_scaling import scaled

    mode = configured_mode()
    return None if mode == "off" else LLMWindow(scaled(MAX_CONCURRENT_INDEXING_LLM_CALLS), cap=configured_max(), mode=mode)


def process_window() -> LLMWindow | None:
    """This process's window, or None when calls keep the fixed cap alone (the default)."""
    with _process_lock:
        return _build_process_window()


class StageSlots:
    """The permits of a stage consumer whose jobs wait on the model: as many as the widest window in use, so jobs do not sit in
    slots the model has no room for. The fixed cap when no window is known, and never under two (a job also does work that is
    not a model call). Read at every admission; refreshed from Redis in the background."""

    FLOOR = 2

    def __init__(self, base: int, window: LLMWindow, *, every_s: float = 10.0) -> None:
        super().__init__()
        self._base = base
        self._window = window
        self._every_s = every_s
        self._current = base

    def __call__(self) -> int:
        return self._current

    async def refresh(self) -> None:
        try:
            widest = await self._window.widest()
        except Exception as exc:
            # The fixed cap is the safe size while the windows cannot be read.
            log_failure(logger, "llm_window.store_unavailable", exc, include_error_text=False)
            widest = None
        self._current = self._base if widest is None else max(min(self.FLOOR, self._base), min(self._window.cap, widest))

    async def run(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self._every_s)
