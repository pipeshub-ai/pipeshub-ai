"""One shared rate bucket per provider key: the engines that run it, and the per-process admitter that queues callers on it.

A provider key (credential, model, endpoint, ...) has one bucket for every process that uses it. ``RateBucket.admit`` is the
last wait before a request goes out: nothing is sent without an admission, so when the store cannot answer nothing new is
offered to the provider (there is no local fallback mode).

* The rules are ``rate_bucket_ops.step`` (the PostgreSQL engine runs it in an advisory-locked transaction) and its port to
  Lua, ``rate_bucket_lua`` (the Redis engine). A differential test keeps the two identical.
* The ``Admitter`` keeps one FIFO of waiters per key per process and at most one store call in flight for the key, so a
  process with many records costs the store a few calls per admission, not one per waiter.
* Settles and debits never wait. On PostgreSQL they are summed and written every 200 ms.
"""

from __future__ import annotations

import asyncio
import bisect
import collections
import contextlib
import dataclasses
import hashlib
import itertools
import json
import logging
import math
import os
import random
import socket
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from app.core.org_context import spawn_detached
from app.exceptions.indexing_exceptions import EmbeddingError
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from app.services.llm_gateway.rate_bucket_lua import RATE_BUCKET_LUA
from app.utils.env_utils import env_int
from app.utils.llm import LLMUnavailableError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

logger = logging.getLogger(__name__)

STORE_CALL_TIMEOUT_S = 1.0
STORE_WAIT_S = float(os.getenv("EMBEDDING_RATE_STORE_WAIT_S", "60"))
MAX_ADMIT_WAIT_S = float(os.getenv("EMBEDDING_RATE_MAX_ADMIT_WAIT_S", "300"))
PG_LOCK_TIMEOUT_MS = 800
PG_BATCH_S = 0.2
MEMBER_WRITE_EVERY_US = 5_000_000
YOUNG_TIMESTAMP_US = 5_000_000
# Percent of a configured limit that indexing may use while people ask questions (the whole target otherwise).
INDEXING_PERCENT = env_int("MODEL_BUDGET_INDEXING_PERCENT", 70, lo=1, hi=100)
_TARGET_PPM = 850_000
_MARGIN_PPM = 150_000
_BURST_US = 1_000_000
_HEAD_ROOM_US = 1_000_000
_RETRY_AFTER_S = 60.0
_LIMIT_MAX = 10**9

METRICS: collections.Counter[str] = collections.Counter()
"""Process counters by event name (``embed_rate_*``); a metrics exporter reads them, tests assert on them."""


# --- errors ---------------------------------------------------------------------------------------------------------


class RateBucketStoreError(Exception):
    """The store gave no usable answer (it raised, timed out, or the script rejected its arguments)."""


class RateBucketUnavailable(LLMUnavailableError):
    """The bucket's store has been unreachable for longer than a waiter may wait. Nothing was sent."""

    def __init__(self) -> None:
        super().__init__("rate_bucket_unavailable", retry_after=30, sent=False)


class EmbeddingRequestTooLarge(EmbeddingError):
    """One text costs more than 60 s of the enforced limit, every caller agrees on that limit and it has held 120 s.
    It can never be sent, so it is not retried. The message names the position and size, never the text."""


class RepackNeeded(Exception):
    """A batch of several texts costs more than 60 s of the limit: split it under ``limit`` and admit the parts one by one.
    Never leaves the indexing path."""

    def __init__(self, limit: int, dimension: Literal["requests", "tokens"]) -> None:
        super().__init__("repack")
        self.limit = limit
        self.dimension = dimension


# --- values ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RateLimits:
    """The configured limits of a provider key (``rateLimit.requestsPerMinute`` / ``tokensPerMinute``); None is no limit."""

    rpm: int | None = None
    tpm: int | None = None

    def __post_init__(self) -> None:
        for name in ("rpm", "tpm"):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= _LIMIT_MAX):
                raise ValueError(f"{name} must be an integer from 1 to {_LIMIT_MAX}, or None")

    @property
    def is_empty(self) -> bool:
        return self.rpm is None and self.tpm is None


@dataclass(frozen=True)
class Cost:
    requests: int
    input_tokens: int
    reserved_output_tokens: int = 0  # 0 for embeddings; chat reserves max_tokens and settles from usage

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.reserved_output_tokens


@dataclass(frozen=True)
class BucketKey:
    """The bucket's identity: a digest of the provider key (it is keyed with the install secret, so no credential text
    reaches the store)."""

    pk: str

    @classmethod
    def for_provider(
        cls, provider: str, credential: str = "", *, model: str = "", endpoint: str = "", deployment: str = "",
        project: str = "", region: str = "",
    ) -> BucketKey:  # fmt: skip
        from app.services.llm_gateway.fleet_breaker import provider_pk

        parts = "\x1f".join(("emb", provider, model, endpoint, deployment, project, region))
        return cls(provider_pk(parts, credential))


@dataclass
class Ticket:
    """An admission: ``admit`` has already slept the start wait (``wait_s`` is 0 on a returned ticket); the caller sends, then settles."""

    key: BucketKey
    epoch: int
    charged: Cost
    wait_s: float
    wire_requests: int = 0  # requests the wire hooks counted under this ticket
    wire_tokens: int | None = None  # input tokens the provider reported (usage) for those requests, when it did
    wire_unreported: int = 0  # successful responses that carried no count
    seq: int = -1  # this admission's place in the key's grants (-1: the store gave none, so a refund keeps the old rule)


@dataclass
class AdmitAllowance:
    """What a caller may spend waiting on a pause, and how to give its reservation back while it waits (§ the byte budget).

    ``limit_s - slept_s - paused_s`` is how long this record may still wait on the provider's pause. ``release`` and ``reacquire``
    are awaited around a wait that is not a plain queue wait (a pause, an outage, a limit disagreement), so a waiting
    batch never holds memory that others need.

    ``paused_s`` is written by the bucket: the time this admission spent parked on a provider pause (not the time queued behind
    other waiters). The caller adds it to the ``slept_s`` of its next admission, so the allowance holds across retries.
    """

    limit_s: float = 60.0
    slept_s: float = 0.0
    paused_s: float = 0.0
    single: bool = False  # one text (or image): a TOO_LARGE answer can refuse it for good
    release: Callable[[], Awaitable[None]] | None = None
    reacquire: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class Reply:
    code: int
    head: tuple[int, ...]
    mismatch: bool
    mismatch_age_us: int
    lowest_member: str
    highest_member: str
    seq: int = -1  # an OK admission's number among the key's grants; -1 when the reply carries none
    queries: bool = False  # a query used the key in the last minute (only for a caller under the class rules)
    refused: bool = False  # the provider refused a call on the key in the last minute (likewise)



_HEAD_LEN = {ops.OK: 2, ops.BUSY: 1, ops.BUSY_MISMATCH: 1, ops.PAUSED: 2, ops.TOO_LARGE: 4}


def parse_reply(raw: list[Any]) -> Reply:
    """A script reply as ``Reply``; an INVALID or malformed one is a store error."""

    def text(x: Any) -> str:  # noqa: ANN401
        return x.decode() if isinstance(x, bytes) else str(x)

    try:
        code = int(raw[0])
        if code == ops.INVALID:
            raise RateBucketStoreError("invalid arguments")
        n = _HEAD_LEN[code]
        head = tuple(int(x) for x in raw[1 : 1 + n])
        rest = raw[1 + n :]
        seq = int(rest[4]) if len(rest) > 4 else -1
        queries, refused = (bool(int(rest[5])), bool(int(rest[6]))) if len(rest) > 6 else (False, False)
        return Reply(code, head, bool(int(rest[0])), int(rest[1]), text(rest[2]), text(rest[3]), seq, queries, refused)
    except RateBucketStoreError:
        raise
    except (IndexError, KeyError, TypeError, ValueError) as e:
        raise RateBucketStoreError("malformed reply") from e


def classes_enabled() -> bool:
    """Whether calls give way by class (``MODEL_BUDGET_PRIORITY``, on by default)."""
    return os.getenv("MODEL_BUDGET_PRIORITY", "true").strip().lower() not in ("0", "false", "no", "off")


def indexing_share_ppm() -> int:
    return INDEXING_PERCENT * 10_000 if classes_enabled() else 0


def _args(op: str, limits: RateLimits, **kw: object) -> dict[str, str]:
    return ops.args_of(
        op, **{"rpm": limits.rpm or 0, "tpm": limits.tpm or 0, "target": _TARGET_PPM, "m": _MARGIN_PPM, "B": _BURST_US, "H": _HEAD_ROOM_US, **kw}
    )


# --- engines --------------------------------------------------------------------------------------------------------


class Engine(Protocol):
    batch_writes: bool

    async def call(self, key: BucketKey, args: dict[str, str]) -> Reply: ...


class RedisEngine:
    """Runs the Lua script (``EVALSHA``, loading it again on ``NOSCRIPT``); the clock is Redis ``TIME``."""

    batch_writes = False

    def __init__(self, fleet: Any, *, timeout_s: float = STORE_CALL_TIMEOUT_S) -> None:  # noqa: ANN401 - FleetRedis
        self._fleet = fleet
        self._timeout = timeout_s
        self._sha = hashlib.sha1(RATE_BUCKET_LUA.encode(), usedforsecurity=False).hexdigest()

    def keys(self, key: BucketKey) -> list[str]:
        tag = "{emb:%s}" % key.pk
        return [self._fleet.key(tag + ":s"), self._fleet.key(tag + ":m")]

    async def call(self, key: BucketKey, args: dict[str, str]) -> Reply:
        from redis.exceptions import NoScriptError

        client = self._fleet.client()
        keys = self.keys(key)
        argv = [args[name] for name in ops.ARG_NAMES]

        async def run() -> list[Any]:
            try:
                return await client.evalsha(self._sha, len(keys), *keys, *argv)  # type: ignore[no-any-return]
            except NoScriptError:
                await client.script_load(RATE_BUCKET_LUA)
                return await client.evalsha(self._sha, len(keys), *keys, *argv)  # type: ignore[no-any-return]

        return parse_reply(await asyncio.wait_for(run(), self._timeout))


class PgEngine:
    """Runs ``rate_bucket_ops.step`` inside one advisory-locked transaction on the database clock.

    The lock wait is bounded by ``lock_timeout`` (set before the lock is taken), and a timeout is read as BUSY, never as a
    store error: contention is not an outage.
    """

    batch_writes = True

    def __init__(self, state: Any = None, *, timeout_s: float = STORE_CALL_TIMEOUT_S) -> None:  # noqa: ANN401 - PgState
        from app.services.pg_state import PgState

        self._pg = state or PgState()
        self._timeout = timeout_s
        self._member_written: dict[tuple[str, str], float] = {}
        self.transactions = 0

    @staticmethod
    def _state_key(key: BucketKey) -> str:
        return f"emb:{key.pk}:s"

    @staticmethod
    def _member_prefix(key: BucketKey) -> str:
        return f"emb:{key.pk}:m:"

    async def call(self, key: BucketKey, args: dict[str, str]) -> Reply:
        from app.core.db.errors import LockTimeout

        try:
            # The wait for the lock is bounded by ``lock_timeout``; the call's own budget starts after it, so a lock granted
            # late is still given the time its statements need (that is contention, not an outage).
            return await asyncio.wait_for(self._run(key, args), self._timeout + PG_LOCK_TIMEOUT_MS / 1000.0)
        except LockTimeout:
            METRICS["embed_rate_script_calls_lock_timeout"] += 1
            return Reply(ops.BUSY, (200_000,), False, 0, "", "")

    async def _run(self, key: BucketKey, args: dict[str, str]) -> Reply:
        op = args["op"]
        prefix = self._member_prefix(key)
        async with self._pg.locked("emb:" + key.pk, lock_timeout_ms=PG_LOCK_TIMEOUT_MS) as tx:
            self.transactions += 1
            now = await tx.now_us()
            raw = await tx.get(self._state_key(key))
            state = ops.BucketState(json.loads(raw) if raw else {})
            if op == "MEMBERS":
                state.members = {k[len(prefix) :]: float(v) for k, v in await tx.rows(prefix)}
            new, reply = ops.step(state, args, None, float(now))
            parsed = parse_reply(reply)
            if _worth_writing(state.fields, new.fields, parsed, YOUNG_TIMESTAMP_US):
                await tx.set(self._state_key(key), json.dumps(new.fields, sort_keys=True), 900)
            member = args["member"]
            if op == "ADMIT" and member:
                last = self._member_written.get((key.pk, member))
                if last is None or now - last >= MEMBER_WRITE_EVERY_US:
                    await tx.set(prefix + member, str(now), 600)
                    self._member_written[(key.pk, member)] = now
            elif op == "LEAVE" and member:
                await tx.delete(prefix + member)
                self._member_written.pop((key.pk, member), None)
            return parsed


_TIMESTAMP_FIELDS = frozenset({"lo_r_at", "lo_t_at", "hi_r_at", "hi_t_at", "qa", "iw"})


def _worth_writing(old: dict[str, str], new: dict[str, str], reply: Reply, young_us: float) -> bool:
    """A BUSY or PAUSED reply whose only change is timestamps younger than ``young_us`` needs no write: the transaction
    commits read-only (the hot path of a 40-process fleet waiting on one key)."""
    if old == new:
        return False
    if reply.code not in (ops.BUSY, ops.PAUSED):
        return True
    for name in set(old) | set(new):
        a, b = old.get(name), new.get(name)
        if a == b:
            continue
        if name not in _TIMESTAMP_FIELDS or a is None or b is None:
            return True
        try:
            if abs(float(b) - float(a)) >= young_us:
                return True
        except ValueError:
            return True
    return False


# --- limits ---------------------------------------------------------------------------------------------------------


class LimitsRegistry:
    """The limits each key has in this process. Config readers write it; a bucket reads it on every call.

    A key with no entry has no limit. ``request_refresh`` asks a registered refresher to re-read the configuration, at most
    once per ``REFRESH_EVERY_S`` per key (a pod that sees another caller's different limit refreshes its own).
    """

    REFRESH_EVERY_S = 5.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._limits: dict[BucketKey, RateLimits] = {}
        self._refreshers: dict[BucketKey, Callable[[], Awaitable[None]]] = {}
        self._last_refresh: dict[BucketKey, float] = {}
        self._clock = clock

    def get(self, key: BucketKey) -> RateLimits | None:
        with self._lock:
            limits = self._limits.get(key)
        return None if limits is None or limits.is_empty else limits

    def has_limits(self) -> bool:
        """Whether any key has a limit in this process (one length read; no key needs to be known)."""
        with self._lock:
            return bool(self._limits)

    def set(self, key: BucketKey, limits: RateLimits | None) -> None:
        with self._lock:
            if limits is None or limits.is_empty:
                self._limits.pop(key, None)
            else:
                self._limits[key] = limits

    def register_refresher(self, key: BucketKey, fn: Callable[[], Awaitable[None]]) -> None:
        with self._lock:
            self._refreshers[key] = fn

    def request_refresh(self, key: BucketKey) -> bool:
        """Start the key's refresher unless one ran in the last 5 s. True when it was started."""
        with self._lock:
            fn = self._refreshers.get(key)
            now = self._clock()
            last = self._last_refresh.get(key)
            if fn is None or (last is not None and now - last < self.REFRESH_EVERY_S):
                return False
            self._last_refresh[key] = now
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        task = spawn_detached(fn(), name="embed_rate.refresh")
        _BACKGROUND.add(task)
        task.add_done_callback(_refresh_done)
        return True


_BACKGROUND: set[asyncio.Task[Any]] = set()


def _refresh_done(task: asyncio.Task[Any]) -> None:
    """Forget the task and consume its outcome: a failed refresh keeps the last limits and is logged once, without text."""
    _BACKGROUND.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        METRICS["embed_rate_refresh_failed"] += 1
        logger.warning("embed_rate.refresh_failed", extra={"error_class": type(exc).__name__})
_REGISTRY = LimitsRegistry()


def limits_registry() -> LimitsRegistry:
    return _REGISTRY


# --- home loop ------------------------------------------------------------------------------------------------------

_home: asyncio.AbstractEventLoop | None = None


def set_home_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """The loop every admitter and store call runs on (the service's main loop). Other loops and threads post to it."""
    global _home  # noqa: PLW0603 - one home loop per process
    _home = loop


def home_loop() -> asyncio.AbstractEventLoop:
    """The home loop; the first caller's loop when none was set."""
    global _home  # noqa: PLW0603
    if _home is None or _home.is_closed():
        _home = asyncio.get_running_loop()
    return _home


_debit_gate: Callable[[], str | None] | None = None


def set_debit_gate(gate: Callable[[], str | None] | None) -> None:
    """A process that cannot yet reach the shared bucket (the query service before it holds the install secret and the
    store) installs a gate: it returns None when debits may go out, else the reason they are skipped. Skipped debits are counted."""
    global _debit_gate  # noqa: PLW0603 - one gate per process
    _debit_gate = gate


def _gate_reason() -> str | None:
    gate = _debit_gate
    if gate is None:
        return None
    try:
        return gate()
    except Exception:
        return "gate_error"


def debits_open() -> bool:
    """Whether the process's gate lets rate-bucket writes go out. Counts nothing (a pause report is not a debit)."""
    return _gate_reason() is None


def debits_blocked() -> bool:
    """True (and one skip counted) when the gate says a debit cannot go out yet."""
    reason = _gate_reason()
    if reason is None:
        return False
    METRICS[f"embed_rate_debit_skipped_total{{reason={reason}}}"] += 1
    return True


def member_id() -> str:
    host = os.getenv("HOSTNAME") or socket.gethostname()
    return host if os.getenv("WEB_CONCURRENCY", "1") in ("", "1") else f"{host}:p{os.getpid()}"


# --- writes that never wait -----------------------------------------------------------------------------------------


WRITE_BUSY_TRIES = 4


async def _write_call(bucket: RateBucket, op: str, args: dict[str, str]) -> Reply | None:
    """Send one write; the store's reply once it applied it. A BUSY reply to a write is a lock timeout: the operation was not
    applied, so it is sent again after a short backoff (at most ``WRITE_BUSY_TRIES`` times) instead of being dropped (None).
    A call that raised may have committed and is not repeated."""
    for attempt in range(WRITE_BUSY_TRIES):
        reply = await bucket.engine.call(bucket.key, args)
        if reply.code != ops.BUSY:
            return reply
        if attempt + 1 < WRITE_BUSY_TRIES:
            await bucket.admitter._sleep(0.2 * 2**attempt * (1 + 0.5 * bucket.admitter._rand()))
    METRICS["embed_rate_write_dropped_total"] += 1
    logger.warning("embed_rate.write_dropped", extra={"op": op})
    return None


class _Writes:
    """SETTLE, DEBIT and THROTTLE: best effort and never awaited by the caller. On PostgreSQL they are summed per key and
    written together every 200 ms; on Redis each goes at once."""

    def __init__(self, bucket: RateBucket) -> None:
        self._b = bucket
        self._settle = [0.0, 0.0, False, -1]  # delta_r, delta_t, ok, epoch of an ok settle: the corrections upward only
        self._settle_down = [0.0, 0.0]  # the corrections downward, kept apart: the store converts the two at different rates
        self._unsent: tuple[float, float, int] | None = None  # the one refund that may rewind, with its ticket's seq (batched stores)
        self._debit: dict[str, list[float]] = {"index": [0.0, 0.0], "query": [0.0, 0.0]}
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _on_home(fn: Callable[..., None], *args: Any) -> None:  # noqa: ANN401
        """Run ``fn`` on the home loop. A caller on another loop or thread posts it: the batch list, the timer and the write
        tasks belong to the home loop, and ``call_later`` is not thread-safe."""
        home = home_loop()
        try:
            here: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is home:
            fn(*args)
        else:
            home.call_soon_threadsafe(fn, *args)

    def settle(self, delta_r: float, delta_t: float, *, ok: bool, epoch: int) -> None:
        self._on_home(lambda: self._settle_now(delta_r, delta_t, ok=ok, epoch=epoch))

    def debit(self, kind: str, cost: Cost) -> None:
        self._on_home(self._debit_now, kind, cost)

    def refund(self, ticket: Ticket) -> None:
        """Give back the charge of a ticket whose request was not sent."""
        self._on_home(self._refund_now, ticket)

    def _refund_now(self, ticket: Ticket) -> None:
        c = ticket.charged
        if ticket.seq < 0:  # the store numbered no grants: the rule of before, summed with the other settlements
            self._settle_now(-c.requests, -c.tokens, ok=False, epoch=ticket.epoch)
        elif ticket.seq != self._b.admitter.latest_seq:
            # Another grant of this process came after it, so the key's last grant is not this ticket: its rewind would
            # fall into a later slot. Nothing to send.
            METRICS["embed_rate_refund_not_tail_total"] += 1
        elif self._b.engine.batch_writes:
            self._unsent = (-float(c.requests), -float(c.tokens), ticket.seq)  # one per flush: only the newest can match
            self._arm()
        else:
            self._spawn(self.send_unsent(ticket))

    async def send_unsent(self, ticket: Ticket) -> None:
        """Send the refund of an unsent ticket now, as a SETTLE of its own that names the ticket's place in the grants."""
        c = ticket.charged
        await self._send("SETTLE", cost_r=-c.requests, cost_t=-c.tokens, ok=0, epoch=-1, seq=ticket.seq)

    def _settle_now(self, delta_r: float, delta_t: float, *, ok: bool, epoch: int) -> None:
        if self._b.engine.batch_writes:
            s, down = self._settle, self._settle_down
            # A correction upward is converted at the lowest limit recorded and one downward at no more than the settler's own,
            # so the two are not netted before they reach the store: a net of zero would drop the difference in their time.
            (down if delta_r < 0 else s)[0] += delta_r
            (down if delta_t < 0 else s)[1] += delta_t
            if ok:
                s[2], s[3] = True, max(int(s[3]), epoch)
            self._arm()
        else:
            self._spawn(self._send("SETTLE", cost_r=delta_r, cost_t=delta_t, ok=int(ok), epoch=epoch if ok else -1))

    def _debit_now(self, kind: str, cost: Cost) -> None:
        if self._b.engine.batch_writes:
            d = self._debit[kind]
            d[0] += cost.requests
            d[1] += cost.tokens
            self._arm()
        else:
            self._spawn(self._send("DEBIT", kind=kind, cost_r=cost.requests, cost_t=cost.tokens))

    def _arm(self) -> None:
        if self._timer is None:
            self._timer = home_loop().call_later(PG_BATCH_S, lambda: self._spawn(self.flush()))

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = spawn_detached(coro, name="embed_rate.write")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, op: str, **kw: object) -> None:
        limits = self._b.registry.get(self._b.key)
        if limits is None:
            return
        try:
            for k in ("cost_r", "cost_t"):
                if k in kw:
                    kw[k] = int(round(float(kw[k])))  # type: ignore[arg-type]
            await _write_call(self._b, op, _args(op, limits, member=self._b.member, **kw))
        except Exception as e:
            METRICS["embed_rate_write_failed_total"] += 1
            logger.warning("embed_rate.write_failed", extra={"op": op, "error_class": type(e).__name__})

    async def flush(self) -> None:
        self._timer = None
        s, self._settle = self._settle, [0.0, 0.0, False, -1]
        down, self._settle_down = self._settle_down, [0.0, 0.0]
        unsent, self._unsent = self._unsent, None
        if unsent is not None:
            await self._send("SETTLE", cost_r=unsent[0], cost_t=unsent[1], ok=0, epoch=-1, seq=unsent[2])
        if s[0] or s[1] or (s[2] and not (down[0] or down[1])):
            await self._send("SETTLE", cost_r=s[0], cost_t=s[1], ok=int(bool(s[2])), epoch=int(s[3]) if s[2] else -1)
            s[2] = False  # the ok settle went with this call
        if down[0] or down[1] or s[2]:
            await self._send("SETTLE", cost_r=down[0], cost_t=down[1], ok=int(bool(s[2])), epoch=int(s[3]) if s[2] else -1)
        for kind, d in list(self._debit.items()):
            if d[0] or d[1]:
                self._debit[kind] = [0.0, 0.0]
                await self._send("DEBIT", kind=kind, cost_r=d[0], cost_t=d[1])

    async def drain(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        await self.flush()
        while True:
            pending = [t for t in self._tasks if not t.done()]  # a finished task leaves the set on its own callback
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)


# --- the admitter ---------------------------------------------------------------------------------------------------


@dataclass
class _Park:
    """Tell a waiter to give its reservation back and rejoin later, keeping its place in line."""

    kind: Literal["pause", "store", "mismatch"]
    generation: int = 0
    delay_s: float = 0.0


@dataclass(eq=False)
class _Waiter:
    cost: Cost
    allowance: AdmitAllowance
    arrival: int
    loop: asyncio.AbstractEventLoop
    enqueued_at: float
    fut: asyncio.Future[Any] | None = None
    cancelled: bool = False
    store_waited_s: float = 0.0
    ticket: Ticket | None = None
    consumed: bool = False


def _deliver(w: _Waiter, value: object) -> None:
    fut = w.fut
    if fut is None:
        return

    def put() -> None:
        if not fut.done():
            if isinstance(value, BaseException):
                fut.set_exception(value)
            else:
                fut.set_result(value)

    w.loop.call_soon_threadsafe(put)


class Admitter:
    """The per-process, per-key FIFO. Only the head's request is in the store; waiters on any loop are woken with
    ``call_soon_threadsafe``. Everything below runs on the home loop."""

    def __init__(
        self, bucket: RateBucket, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[], float] = random.random, clock: Callable[[], float] = time.monotonic,
    ) -> None:  # fmt: skip
        self._b = bucket
        self._sleep = sleep
        self._rand = rand
        self._clock = clock
        self._fifo: list[_Waiter] = []
        self._arrivals = itertools.count(1)
        self._task: asyncio.Task[None] | None = None
        self._busy_k = 0
        self._generation = 0
        self._resumers: list[tuple[int, asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
        self._interest_at = 0.0
        self._inflight: _Waiter | None = None
        self.latest_seq = -1  # the number of the last grant this process received (a refund of any other ticket cannot match)
        self.calls = 0  # ADMIT calls to the store, for the tests' calls-per-admission gate

    # -- the caller's side (any loop) --

    async def admit(self, cost: Cost, *, allowance: AdmitAllowance | None = None) -> Ticket:
        allowance = allowance or AdmitAllowance()
        loop = asyncio.get_running_loop()
        home = home_loop()
        w = _Waiter(cost, allowance, next(self._arrivals), loop, self._clock())
        started = self._clock()
        try:
            while True:
                left = MAX_ADMIT_WAIT_S - (self._clock() - started)
                if left <= 0:
                    METRICS["embed_rate_admit_wait_capped_total"] += 1
                    raise EmbeddingRateLimited("embedding admission wait exceeded", retry_after=_RETRY_AFTER_S)
                w.fut = loop.create_future()
                home.call_soon_threadsafe(self._enqueue, w)
                try:
                    outcome = await asyncio.wait_for(asyncio.shield(w.fut), left)
                except TimeoutError:
                    home.call_soon_threadsafe(self._withdraw, w)
                    METRICS["embed_rate_admit_wait_capped_total"] += 1
                    raise EmbeddingRateLimited("embedding admission wait exceeded", retry_after=_RETRY_AFTER_S) from None
                if isinstance(outcome, Ticket):
                    w.consumed = True
                    return await self._start_wait(outcome, home, started + MAX_ADMIT_WAIT_S - self._clock())
                if outcome is None:  # no limit any more: send without a ticket
                    return Ticket(self._b.key, -1, cost, 0.0)
                await self._park(w, outcome, home, started + MAX_ADMIT_WAIT_S - self._clock())
        except asyncio.CancelledError:
            home.call_soon_threadsafe(self._withdraw, w)
            raise
        finally:
            allowance.slept_s += max(0.0, self._clock() - started)

    async def _start_wait(self, ticket: Ticket, home: asyncio.AbstractEventLoop, left: float) -> Ticket:
        """Sleep the start wait here, so a cancellation in it refunds what the admission committed; the ticket comes back with
        ``wait_s`` 0 (the caller sends at once). A start that falls past the admission deadline is refunded and refused."""
        try:
            if ticket.wait_s > left:
                home.call_soon_threadsafe(self._refund, ticket)
                METRICS["embed_rate_admit_wait_capped_total"] += 1
                raise EmbeddingRateLimited("embedding admission wait exceeded", retry_after=_RETRY_AFTER_S)
            if ticket.wait_s > 0:
                await asyncio.sleep(ticket.wait_s)
        except asyncio.CancelledError:
            home.call_soon_threadsafe(self._refund, ticket)
            raise
        return dataclasses.replace(ticket, wait_s=0.0)

    async def _park(self, w: _Waiter, park: _Park, home: asyncio.AbstractEventLoop, left: float) -> None:
        """Wait out a pause, a mismatch or a store outage, but never past the admission deadline (``left`` seconds)."""
        parked_at = self._clock()
        if w.allowance.release is not None:
            await w.allowance.release()
        if park.kind == "mismatch":
            await asyncio.sleep(max(0.0, min(park.delay_s, left)))
        else:
            fut = w.loop.create_future()
            home.call_soon_threadsafe(self._await_resume, park.generation, w.loop, fut)
            timeout: float | None = None
            if park.kind == "store":
                timeout = STORE_WAIT_S - w.store_waited_s
                if timeout <= 0:
                    raise RateBucketUnavailable
            by_store = timeout is not None and timeout <= left
            if not by_store:
                timeout = max(0.0, left)
            t0 = self._clock()
            try:
                await asyncio.wait_for(fut, timeout)
            except TimeoutError:
                if not by_store:
                    METRICS["embed_rate_admit_wait_capped_total"] += 1
                    raise EmbeddingRateLimited("embedding admission wait exceeded", retry_after=_RETRY_AFTER_S) from None
                METRICS["embed_rate_store_unavailable_total"] += 1
                raise RateBucketUnavailable from None
            finally:
                if park.kind == "store":
                    w.store_waited_s += self._clock() - t0
                elif park.kind == "pause":
                    w.allowance.paused_s += self._clock() - t0  # the caller's: it counts across its retries
        if w.allowance.reacquire is not None:
            # The deadline covers taking the reservation back too: another record may hold the byte budget past it.
            remaining = left - (self._clock() - parked_at)
            try:
                await asyncio.wait_for(w.allowance.reacquire(), max(0.0, remaining))
            except TimeoutError:
                METRICS["embed_rate_admit_wait_capped_total"] += 1
                raise EmbeddingRateLimited("embedding admission wait exceeded", retry_after=_RETRY_AFTER_S) from None

    # -- the home loop's side --

    def _enqueue(self, w: _Waiter) -> None:
        w.cancelled = False
        keys = [x.arrival for x in self._fifo]
        self._fifo.insert(bisect.bisect_right(keys, w.arrival), w)
        self._interest_at = self._clock()
        if self._task is None or self._task.done():
            self._task = spawn_detached(self._run(), name="embed_rate.admitter")

    def _leave_fifo(self, w: _Waiter) -> None:
        """Take ``w`` out of the line by identity. A waiter that rejoined while the store call was in flight may now stand in
        front of it, so the head is not necessarily the waiter the reply is for."""
        for i, x in enumerate(self._fifo):
            if x is w:
                del self._fifo[i]
                return

    def _withdraw(self, w: _Waiter) -> None:
        w.cancelled = True
        if w.ticket is not None and not w.consumed:
            self._refund(w.ticket)  # admitted, but the caller left before it took the ticket
            w.ticket = None
        if self._fifo and self._fifo[0] is w and self._inflight is w:
            return  # its ADMIT may commit: the loop refunds it
        if w in self._fifo:
            self._fifo.remove(w)

    def _await_resume(self, generation: int, loop: asyncio.AbstractEventLoop, fut: asyncio.Future[None]) -> None:
        if self._generation > generation:
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(None))
        else:
            self._resumers.append((generation, loop, fut))

    def _fire_resume(self) -> None:
        self._generation += 1
        pending, self._resumers = self._resumers, []
        for _, loop, fut in pending:
            loop.call_soon_threadsafe(lambda f=fut: f.done() or f.set_result(None))

    def _refund(self, ticket: Ticket) -> None:
        if ticket.epoch < 0:
            return
        self._b.writes.refund(ticket)

    def _deliver_all(self, value_for: Callable[[_Waiter], object]) -> None:
        waiters, self._fifo = self._fifo, []
        for w in waiters:
            if not w.cancelled:
                _deliver(w, value_for(w))

    def _allowance_left(self, w: _Waiter) -> float:
        # What the call may still spend on the provider's pauses (a 429 or Retry-After backoff). Time queued behind other
        # waiters, which is the bucket's own fair queue and not the provider's, is not spent from it.
        return w.allowance.limit_s - w.allowance.slept_s - w.allowance.paused_s

    async def _run(self) -> None:
        try:
            while self._fifo:
                w = self._fifo[0]
                if w.cancelled:
                    self._leave_fifo(w)
                    continue
                limits = self._b.registry.get(self._b.key)
                if limits is None:
                    self._deliver_all(lambda _w: None)
                    continue
                self._inflight = w
                try:
                    self.calls += 1
                    reply = await self._b.engine.call(
                        self._b.key,
                        _args("ADMIT", limits, member=self._b.member, cost_r=w.cost.requests, cost_t=w.cost.tokens,
                              single=int(w.allowance.single), share=indexing_share_ppm()),
                    )  # fmt: skip
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self._inflight = None
                    METRICS["embed_rate_script_calls_error"] += 1
                    logger.warning("embed_rate.store_error", extra={"error_class": type(e).__name__})
                    await self._outage(limits)
                    continue
                self._inflight = None
                self._busy_k = self._busy_k + 1 if reply.code == ops.BUSY else 0
                self._note_mismatch(reply)
                await self._handle(w, reply)
        finally:
            self._inflight = None
            self._task = None
            if self._fifo:
                self._task = spawn_detached(self._run(), name="embed_rate.admitter")

    def _note_mismatch(self, reply: Reply) -> None:
        if not reply.mismatch:
            return
        self._b.registry.request_refresh(self._b.key)
        if reply.mismatch_age_us > 30_000_000:
            METRICS[f"embed_rate_limits_stale_caller_total:{reply.lowest_member or reply.highest_member}"] += 1

    async def _handle(self, w: _Waiter, reply: Reply) -> None:
        code = reply.code
        if code == ops.OK:
            self._leave_fifo(w)
            ticket = Ticket(self._b.key, reply.head[1], w.cost, reply.head[0] / 1e6, seq=reply.seq)
            self.latest_seq = max(self.latest_seq, reply.seq)
            if w.cancelled:
                # Sent before the next ADMIT: a grant that follows it would make this refund miss the tail.
                if ticket.epoch >= 0:
                    await self._refund_before_next_admit(ticket)
            else:
                w.ticket = ticket
                _deliver(w, ticket)
        elif code == ops.BUSY:
            retry_s = reply.head[0] / 1e6
            if self._b.engine.batch_writes:
                base = max(0.2 * 2 ** min(self._busy_k - 1, 3), retry_s)
                pause = base * (1 + 0.5 * self._rand())
            else:
                pause = max(0.05, min(retry_s, 2.0)) * (1 + 0.2 * self._rand())
            await self._sleep(pause)
        elif code == ops.BUSY_MISMATCH:
            self._leave_fifo(w)
            if not w.cancelled:
                _deliver(w, _Park("mismatch", delay_s=reply.head[0] / 1e6))
        elif code == ops.PAUSED:
            remaining = reply.head[0] / 1e6
            gen = self._generation
            self._deliver_all(
                lambda x: EmbeddingRateLimited("provider rate limit pause", retry_after=remaining)
                if self._allowance_left(x) < remaining
                else _Park("pause", generation=gen)
            )
            await self._sleep(remaining)
            self._fire_resume()
        elif code == ops.TOO_LARGE:
            self._leave_fifo(w)
            if w.cancelled:
                return
            dim, lo, terminal, capped = reply.head
            if capped:
                METRICS["embed_rate_terminal_refusals_capped_total"] += 1
            if not w.allowance.single:
                # The refusal rule is a charge over ``lo`` x target; hand back that, not the stored limit.
                _deliver(w, RepackNeeded(int(lo * _TARGET_PPM / 1e6), "requests" if dim == 1 else "tokens"))
            elif terminal:
                _deliver(w, EmbeddingRequestTooLarge("embedding input exceeds 60 seconds of the configured rate limit"))
            else:
                _deliver(w, EmbeddingRateLimited("embedding input exceeds the rate limit window", retry_after=_RETRY_AFTER_S))

    async def _refund_before_next_admit(self, ticket: Ticket) -> None:
        """Refund a head that was cancelled while its ADMIT was in flight, and wait for the store to take it."""
        if ticket.seq < 0:
            self._refund(ticket)  # nothing is numbered: the old rule, which does not depend on the order
            return
        await self._b.writes.send_unsent(ticket)

    async def _outage(self, limits: RateLimits) -> None:
        """The store did not answer. Every waiter gives its reservation back and waits for the store to return (each leaves
        on its own after ``STORE_WAIT_S``); this task probes with backoff until the store answers or nobody is left."""
        gen = self._generation
        self._deliver_all(lambda _w: _Park("store", generation=gen))
        delay = 0.25
        while True:
            await self._sleep(delay * (1 + 0.2 * self._rand()))
            delay = min(delay * 2, 2.0)
            try:
                await self._b.engine.call(self._b.key, _args("MEMBERS", limits, member=self._b.member))
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._fifo:
                    self._deliver_all(lambda _w: _Park("store", generation=gen))
                if self._clock() - self._interest_at > STORE_WAIT_S + 5:
                    return
                continue
            self._fire_resume()
            return


# --- the bucket -----------------------------------------------------------------------------------------------------


class RateBucket:
    """The bucket of one provider key, as one process uses it."""

    def __init__(
        self, key: BucketKey, engine: Engine, registry: LimitsRegistry | None = None, *, member: str | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, rand: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:  # fmt: skip
        self.key = key
        self.engine = engine
        self.registry = registry or limits_registry()
        self.member = member or member_id()
        self.writes = _Writes(self)
        self.admitter = Admitter(self, sleep=sleep, rand=rand, clock=clock)

    @property
    def limits(self) -> RateLimits | None:
        return self.registry.get(self.key)

    async def admit(self, cost: Cost, *, allowance: AdmitAllowance | None = None) -> Ticket:
        """Wait in the key's FIFO for an admission. Waits are bounded by the allowance and ``MAX_ADMIT_WAIT_S``; the
        start wait is slept inside, so the returned ticket is due now: send, then settle."""
        return await self.admitter.admit(cost, allowance=allowance)

    async def settle(self, ticket: Ticket, actual: Cost | None, *, ok: bool) -> None:
        """Square the ticket with what was sent. ``actual`` None means nothing was sent: the charge is refunded, at no more
        than this process's own limit (``rate_bucket_ops._settle_unit``). On failure the delta is never negative (a
        concurrent send may still be in flight)."""
        if ticket.epoch < 0:
            return
        if actual is None:
            self.writes.refund(ticket)  # unsent: only the key's last grant may take its time back
            return
        c = ticket.charged
        dr, dt = actual.requests - c.requests, actual.tokens - c.tokens
        if not ok:
            dr, dt = max(0, dr), max(0, dt)
        self.writes.settle(dr, dt, ok=ok, epoch=ticket.epoch)  # after a send: today's rule, see the module text

    async def throttled(self, ticket: Ticket | None, hint_s: float | None) -> bool:
        """The provider answered 429: pause the key for the fleet. Escalates once per pause epoch; a caller with no ticket
        sends epoch -1 and escalates only when no pause is running. Never raises. True when the store confirmed the pause:
        a caller that then waits for the next admission can skip its own delay, and one that gets False keeps it."""
        limits = self.limits
        if limits is None:
            return False
        hint_us = int(min(max(hint_s, 0.0), 3600.0) * 1e6) if hint_s is not None and math.isfinite(hint_s) else 0
        epoch = ticket.epoch if ticket is not None and ticket.epoch >= 0 else -1
        try:
            reply = await _write_call(self, "THROTTLE", _args("THROTTLE", limits, member=self.member, hint_us=hint_us, epoch=epoch, rand=random.random()))
            # Applied is not paused: a stale ticket with no Retry-After leaves an expired pause as it is. Confirmed only when the
            # reply reports pause time left (its head is the remaining pause, then the epoch).
            return reply is not None and reply.code == ops.OK and reply.head[0] > 0
        except Exception as e:
            METRICS["embed_rate_write_failed_total"] += 1
            logger.warning("embed_rate.throttle_failed", extra={"error_class": type(e).__name__})
            return False

    async def debit(self, cost: Cost, *, kind: Literal["index", "query"]) -> None:
        """Charge load that is not admitted (queries, the wire floor). Never waits, never raises."""
        self.writes.debit(kind, cost)

    def debit_threadsafe(self, cost: Cost, *, kind: Literal["index", "query"]) -> None:
        """``debit`` from any thread: posts to the home loop and returns."""
        self.writes.debit(kind, cost)

    async def members(self) -> tuple[int, int]:
        """(live, seen in the last 10 minutes); observability only, no rule reads it."""
        limits = self.limits
        if limits is None:
            return 0, 0
        reply = await self.engine.call(self.key, _args("MEMBERS", limits, member=self.member))
        return reply.head[0], reply.head[1]

    async def leave(self) -> None:
        limits = self.limits
        if limits is not None:
            with contextlib.suppress(Exception):  # a clean-shutdown courtesy; the member row expires on its own
                await self.engine.call(self.key, _args("LEAVE", limits, member=self.member))

    async def drain(self) -> None:
        """Send every pending settle and debit (shutdown and tests)."""
        await self.writes.drain()


def default_engine() -> Engine:
    """``PgEngine`` when the cross-process state is PostgreSQL, else ``RedisEngine`` on the fleet Redis."""
    from app.services.llm_gateway.fleet_redis import get_fleet_redis
    from app.services.redis.connection_provider_factory import uses_pg_state

    if uses_pg_state():
        return PgEngine()
    fleet = get_fleet_redis()
    if fleet is None:
        raise RateBucketStoreError("no fleet Redis is bound in this process")
    return RedisEngine(fleet)
