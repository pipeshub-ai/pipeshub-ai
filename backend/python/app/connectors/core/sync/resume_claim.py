"""One boot resume per connector across the connector-service processes.

Every process runs the same startup, so a rolling deploy resumed each connector once per process: a
second full sync a few minutes after the first. Nothing else excludes two processes here: the open
source sync coordinator is per process, and any lease on the sync itself only separates runs that
overlap. This claim is the exclusion for the boot resume, and only for it. A sync a user starts, or a
schedule starts, never passes through it.

Two keys per connector, both operated on by one atomic script each (a read and a write in separate
calls let a peer finish between them, and both processes resumed):

- the lease, whose value is a fencing token. Its holder initialises and starts the connector and
  renews it meanwhile. A holder that dies stops renewing and the key lapses. A holder that was
  paused past the lapse finds its token gone: it starts nothing and records nothing.
- the done marker, whose value is when the resume started (when it finished, if its lease had lapsed first). It outlives the lease for the rollout
  window, so a process booting after the first one's start finds the work done.

A marker is ignored for a connector interrupted *after* it (``owed_since_ms``), and never skips a
connector with no schedule of its own (``OWED_ALWAYS``).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.messaging.config import RedisConfig

DEFAULT_LEASE_SECONDS = 120
DEFAULT_WINDOW_SECONDS = 600
DEFAULT_WAIT_MAX_SECONDS = 1800
OWED_ALWAYS = 2**62  # an interruption later than any marker: the marker never skips it
# The health check tells "unreachable" from "slow". An unreachable store is found by the 2 s socket timeouts (refused
# at once; silent after one timeout). This outer budget is only a backstop for a server that keeps trickling replies:
# the connect handshake alone is several round trips, so a tight budget here read a slow, healthy store as down.
_HEALTH_CHECK_SECONDS = 15.0
_CALL_SECONDS = 2.0  # the wait for one reply on the wire (the client's socket timeout) and the wait for a connector's advisory lock
# A Redis script call may first open a connection, whose handshake is several round trips: on a slow but healthy store
# that takes longer than one reply may. The wire timeout above still finds a silent server in 2 s; this is the backstop.
_REDIS_CALL_BACKSTOP_SECONDS = 15.0
# The Postgres state has no wire timeout under its calls, so its health check keeps a tight budget of its own.
_PG_HEALTH_CHECK_SECONDS = 3.0
# One Postgres operation (a claim, a renew or a finish: about ten round trips in one transaction, and a new connection
# is several more), after its lane. A healthy server that is slow to answer (0.5 s a reply measured: a claim that opens
# a connection takes 15 s) must not read as a dead one: a server that really is silent still ends the call at this
# bound and counts as an error. A refused or reset connection is not waited for here, it fails at once and is ridden out.
_PG_CALL_SECONDS = 30.0
_TRIP_AFTER = 3
# Calls to the store in flight at once from this process, all orgs and connectors together. Well under the client's
# connection pool (100 for a standalone provider), so a slow store makes calls wait here, not fail at the pool.
_MAX_CALLS_IN_FLIGHT = 32
# Renews and finishes use a lane of their own, so a deep queue of claims can never keep a holder from renewing its
# lease or from writing its marker (a lease that lapsed behind the queue would let a peer start the connector again).
_PRIORITY_CALLS_IN_FLIGHT = 16
# Connectors in the claim -> start -> marker span at once in one process (see ``ResumeClaim.admission``).
_MAX_CONNECTORS_IN_FLIGHT = 32
# A client with no free connection is asked again after these pauses (about 3 s in all) before the call counts as an
# error: that is this process asking too much at once, and the answer to it is to wait.
_BACKPRESSURE_PAUSES = (0.1, 0.2, 0.4, 0.8, 1.6)
# A connection that was reset or refused (a failover, a rolling restart of the server) is asked again, with growing
# pauses, for up to the lease or this long (whichever is less) before the call counts as an error: an outage shorter
# than the lease is ridden out, not turned into a connector resumed twice.
# A store that goes down in the middle of a boot is shut by the first call that is refused for a whole ride-out with no
# answer from the store in that time (about 20 s after it dies; a call that began after the death can add up to one
# more ride-out); the connectors then wait for it (see ``_PROBE_EVERY_SECONDS``). A store that is down when the process
# starts is found by the health check (no delay, nothing to wait for).
_RIDE_OUT_MAX_SECONDS = 20.0
# After the store is shut, the connectors still waiting for an answer are parked (no retries of their own, no slot of
# the boot). One probe per process asks the store every ``_PROBE_EVERY_SECONDS``; the first answer lets them carry on
# with the claim. They wait for as long as the store is down, up to ``CONNECTOR_RESUME_WAIT_MAX_SECONDS`` (30 minutes
# by default) from the trip: resuming without the claim at an arbitrary short deadline started every connector a second
# time whenever the store was back a little later (a failover of a minute, two outages seconds apart). Each outage is
# parked on its own; a store that answers and fails again is waited for again. Only a store that stays down for the
# whole of that wait sends the connectors on without the claim (the store-down row: a connector may start twice).
_PROBE_EVERY_SECONDS = 5.0


@dataclass
class _Slot:
    """The admission slot a connector's boot step holds. ``held`` goes False when a finish still being asked again takes
    the slot over (it releases it when it concludes), so the step's exit leaves it alone."""

    held: bool = True


_HOLDING_SLOT: contextvars.ContextVar[_Slot | None] = contextvars.ContextVar("resume_holding_slot", default=None)
# A claim the store could not answer (and that did not shut the store) is asked again after these pauses, the last one
# repeated, for at most this long: resuming without the claim there would start a connector a peer holds or has
# finished. A store that keeps failing shuts after three errors and the connector then resumes unclaimed.
_REASK_PAUSES = (0.0, 0.5, 1.0, 2.0)
_REASK_MAX_SECONDS = 60.0


class StartOutcome(Enum):
    """What became of a connector's start at boot. Only the first two are recorded as resumed."""

    STARTED = "started"
    # No start was wanted: the MANUAL strategy with nothing owed, or the process only builds the connector.
    NOT_REQUESTED = "not_requested"
    # Something else already serves the connector (a run in flight, a stop the user asked for, a peer that took
    # this resume over). Nothing recorded and nothing flagged: a flag would make that run repeat.
    COVERED = "covered"
    # Admission was at capacity. The start path already queued the connector and flagged it.
    QUEUED = "queued"
    # The start was wanted and broke after the connector was built (spawn failed, no coordinator or dispatcher,
    # publish failed): the caller queues the connector so the drain picks it up.
    FAILED = "failed"
    # The connector could not be built (bad credentials, source down). Same as before the claim: logged and left
    # alone. Queuing it would have the drain re-publish an init that fails the same way, for ever.
    NOT_BUILT = "not_built"

    @property
    def counts_as_resumed(self) -> bool:
        return self in (StartOutcome.STARTED, StartOutcome.NOT_REQUESTED)


def _log_task_end(logger: logging.Logger, what: str) -> Callable[[asyncio.Task], None]:
    """Done-callback for a task nobody awaits: its exception is logged, not lost."""

    def _done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            # The error's text can carry what the store was sent: only its class and the task's name are written.
            error_class.log_failure(
                logger, "resume_claim.task_failed", task.exception(), level=logging.ERROR, include_error_text=False, resume_task=what
            )

    return _done


class Renewal(Enum):
    OK = "ok"
    GONE = "gone"  # the lease is not ours any more: a peer holds it or it lapsed
    COVERED = "covered"  # still ours, but a marker already covers this resume (asked only at the start fence)
    ERROR = "error"  # the store could not say; that is not the same as gone


class Claim(Enum):
    DONE = "done"
    ACQUIRED = "acquired"
    HELD = "held"
    ERROR = "error"
    # The store kept failing without being given up on, and the budget for asking again ran out: neither a start nor the
    # store-down fallback. The caller starts nothing and keeps watching (a peer may hold the lease).
    UNRESOLVED = "unresolved"


def _seconds(name: str, default: int, logger: logging.Logger) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
        return value
    except ValueError:
        logger.error("%s=%r is not a positive number of seconds; using %d", name, raw, default)
        return default


# The lease value is "<token>:<stamp ms>", and the done marker records that stamp. The stamp is the interruption the resume
# covers (``owed_since``, the time the graph writer recorded it) when there is one, so a marker and the interruption it
# covers are the same number and no resume time is ever compared with an interruption time taken on another clock: skew
# between pods and the store cannot reorder them. Only a later interruption (recorded after a whole run, minutes on)
# is greater. With nothing owed, or an always-owed connector, there is no interruption to copy and the stamp is the
# store's own time, the one clock every process reads, so markers are ordered among themselves.
# Every script compares the token prefix.
# KEYS: lease, done. ARGV: token, lease ms, owed-since ms.
_CLAIM_LUA = """
-- TIME is a non-deterministic command: before Redis 7 a script that reads it and then writes must ask for
-- effects replication, or the server refuses it when lua-replicate-commands is off.
if redis.replicate_commands then redis.replicate_commands() end
local done = redis.call('GET', KEYS[2])
if done and tonumber(ARGV[3]) <= tonumber(done) then return 'done' end
local held = redis.call('GET', KEYS[1])
if held and string.sub(held, 1, string.len(ARGV[1]) + 1) == ARGV[1] .. ':' then
    redis.call('PEXPIRE', KEYS[1], ARGV[2])
    return {'acquired', string.sub(held, string.len(ARGV[1]) + 2)}
end
local now = tonumber(ARGV[3])
if not now or now <= 0 or now >= 4611686018427387904 then
    local t = redis.call('TIME')
    now = t[1] * 1000 + math.floor(t[2] / 1000)
end
now = string.format('%d', now)
if redis.call('SET', KEYS[1], ARGV[1] .. ':' .. now, 'NX', 'PX', ARGV[2]) then return {'acquired', now} end
-- the marker this claim saw, in the same step: a finish that lands after it is a resume made after this decision
return {'held', done or '0'}
"""
# KEYS: lease, done. ARGV: token, lease ms, owed-since ms ('' to renew only). With an owed-since a marker that covers it
# is answered 2 (the lease is still ours and left as it is), in the same step that checks the token: the start fence.
_RENEW_LUA = """
local held = redis.call('GET', KEYS[1])
if held and string.sub(held, 1, string.len(ARGV[1]) + 1) == ARGV[1] .. ':' then
    if ARGV[3] and ARGV[3] ~= '' then
        local done = redis.call('GET', KEYS[2])
        if done and tonumber(ARGV[3]) <= tonumber(done) then return 2 end
    end
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
# KEYS: lease, done. ARGV: token, started (1/0), window ms, the acquire time the claim returned (0 if not known).
_FINISH_LUA = """
if redis.replicate_commands then redis.replicate_commands() end
local held = redis.call('GET', KEYS[1])
local ours = held and string.sub(held, 1, string.len(ARGV[1]) + 1) == ARGV[1] .. ':'
if not ours and ARGV[2] == '1' then
    -- This holder started the resume, so the marker is written whoever holds the lease now: it is the record of a start
    -- that happened, not a claim on the lease. The lease may have lapsed (the store was unreachable for longer than it
    -- lives), or a peer may have taken it, or may hold it only while it waits to give it back; a marker withheld then
    -- is what lets that peer start the connector again. The acquire time the holder was given is written (a later
    -- finish time would cover an interruption recorded after the resume began). A lease that is not ours stays.
    local at = tonumber(ARGV[4])
    local now = at
    if not at or at <= 0 then
        local t = redis.call('TIME')
        now = t[1] * 1000 + math.floor(t[2] / 1000)
    end
    local cur = redis.call('GET', KEYS[2])
    if not cur or tonumber(cur) < now then
        redis.call('SET', KEYS[2], now, 'PX', ARGV[3])
    else
        redis.call('PEXPIRE', KEYS[2], ARGV[3])
    end
    if not held then return 1 end
    return 0
end
if not ours then return 0 end
if ARGV[2] == '1' then
    local at = string.sub(held, string.len(ARGV[1]) + 2)
    local cur = redis.call('GET', KEYS[2])
    if not cur or tonumber(cur) < tonumber(at) then
        redis.call('SET', KEYS[2], at, 'PX', ARGV[3])
    else
        redis.call('PEXPIRE', KEYS[2], ARGV[3])
    end
end
redis.call('DEL', KEYS[1])
return 1
"""


def _is_connection_error(e: Exception) -> bool:
    """A connection that was reset or refused (not a timeout): worth asking again after a pause."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    return isinstance(e, (ConnectionError, RedisConnectionError))


def _spawn(coro: Any, name: str, logger: logging.Logger) -> asyncio.Task:  # noqa: ANN401
    """A task of the claim's own: no org of the caller is carried over, a strong reference is the caller's, and an
    exception is logged."""
    from app.core.org_context import spawn_detached

    task = spawn_detached(coro, name=name)
    task.add_done_callback(_log_task_end(logger, name))
    return task


def _clock() -> float:
    return time.monotonic()  # a name of its own, so a test can move the finish's deadline with a fake clock


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class _Retry:
    """The state of one call being asked again (``ResumeClaimStore._pause_after``)."""

    attempt: int = 0
    first_refused: float | None = None  # when the connection was first refused to this call


class ResumeClaimStore:
    """The claim operations over the process's Redis (or its PostgreSQL state), one shared client.

    The first error trips it for the rest of the boot: later calls answer ERROR at once, so an
    unreachable store costs one timeout, not one per connector.
    """

    def __init__(self, logger: logging.Logger, client: Any, namespace: str, closer: Callable[[], Awaitable[None]] | None = None) -> None:  # noqa: ANN401
        self.logger = logger
        self._client = client
        # Registered once: redis-py runs them by digest and loads them on the first miss, on a cluster as well.
        self._claim_script, self._renew_script, self._finish_script = (
            (client.register_script(lua) for lua in (_CLAIM_LUA, _RENEW_LUA, _FINISH_LUA))
            if client is not None
            else (None, None, None)
        )
        self._ns = f"{namespace}:" if namespace else ""
        self._closer = closer
        self._acquired_at: dict[str, int] = {}  # token -> the acquire time the claim returned, until the finish
        self.held_marker: dict[str, int] = {}  # token of a HELD claim -> the marker that claim saw (0: none), until decided
        self._tripped = False
        self._fallback = False  # the wait for the store ran out: the rest of this boot goes without the store
        self._tripped_at = 0.0
        self.recoveries = 0  # times a shut store answered again this boot
        self._recovered: asyncio.Event | None = None
        self._probe_task: asyncio.Task | None = None
        self._last_ok = time.monotonic()
        self._errors = 0
        self._last_error_at: float | None = None  # when a call to the store last failed, counted or not
        self._mark = 0.0  # when the last answer (a success, or an error that counted) came in
        self._slots = asyncio.Semaphore(_MAX_CALLS_IN_FLIGHT)
        self._priority_slots = asyncio.Semaphore(_PRIORITY_CALLS_IN_FLIGHT)
        self.lease_seconds = _seconds("CONNECTOR_RESUME_LEASE_SECONDS", DEFAULT_LEASE_SECONDS, logger)
        self.window_seconds = _seconds("CONNECTOR_RESUME_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS, logger)
        if self.window_seconds < self.lease_seconds:
            # A waiter behind a holder polls every quarter lease, and its admission can wait too: a marker that lapses
            # sooner than a lease could be gone before it looks, and it would resume what the holder already did.
            logger.warning(
                "CONNECTOR_RESUME_WINDOW_SECONDS=%d is under the lease (%d s); using the lease", self.window_seconds, self.lease_seconds
            )
            self.window_seconds = self.lease_seconds
        self.wait_max_seconds = _seconds("CONNECTOR_RESUME_WAIT_MAX_SECONDS", DEFAULT_WAIT_MAX_SECONDS, logger)
        self.park_max_seconds: float = self.wait_max_seconds  # how long connectors wait for a store that is down

    @classmethod
    async def open(cls, logger: logging.Logger, redis_config: RedisConfig) -> ResumeClaimStore | None:
        """The store, or None when this mode needs none or the store cannot be reached (logged once)."""
        from app.services.redis.config import ClientOptions, RedisConnectionConfig
        from app.services.redis.connection_provider_factory import (
            default_redis_mode,
            get_prepared_redis_provider,
            uses_pg_state,
        )

        try:
            if default_redis_mode() == "inprocess":
                return None  # one process: nothing to exclude
            if uses_pg_state():
                return await PgResumeClaimStore.open(logger)
            provider = await get_prepared_redis_provider(RedisConnectionConfig.from_redis_config(redis_config))
            client = provider.create_client(
                ClientOptions(
                    decode_responses=True,
                    max_connections=8,
                    socket_timeout_seconds=2.0,
                    socket_connect_timeout_seconds=2.0,
                    retry_attempts=0,
                )
            )
            try:
                await asyncio.wait_for(client.ping(), _HEALTH_CHECK_SECONDS)
            except BaseException:
                with contextlib.suppress(Exception):
                    await client.aclose()
                raise
            return cls(logger, client, provider.key_namespace or "", closer=client.aclose)
        except Exception as e:
            logger.warning(
                "Boot resume claim unavailable (%s); every connector resumes in this process, "
                "so a rollout may resume one twice",
                e,
            )
            return None

    def _keys(self, connector_id: str) -> tuple[str, str]:
        # The connector id is a hash tag: both keys share a slot on Cluster and MemoryDB.
        tag = f"{self._ns}pipeshub:resume:{{{connector_id}}}"
        return f"{tag}:lease", f"{tag}:done"

    @property
    def tripped(self) -> bool:
        """True while the store is shut: the retries of calls in flight end at once and a claim answers ERROR. It is
        shut until the probe sees it answer (``wait_recovered``), or for good once the wait for it has run out."""
        return self._tripped

    @tripped.setter
    def tripped(self, value: bool) -> None:
        # Set from outside the breaker (a test, a caller that knows): the store is given up on, not parked.
        self._tripped = bool(value)
        self._fallback = bool(value)

    @property
    def gave_up(self) -> bool:
        """The store is shut and the wait for it is over: nothing waits for it any more."""
        return self._tripped and self._fallback

    def _park(self) -> None:
        """The breaker shut the store: connectors that wait are parked until the probe answers or the wait is over.

        Every outage is parked on its own, with the full wait: a store that answered and failed again (two failovers
        seconds apart) is waited for again, not given up on."""
        self._tripped = True
        self._tripped_at = time.monotonic()
        self._recovered = asyncio.Event()
        self._fallback = False
        if self._probe_task is None or self._probe_task.done():
            self._probe_task = _spawn(self._probe_loop(), "resume_claim_probe", self.logger)

    def _give_up(self, why: str) -> None:
        self._fallback = True
        self.logger.warning(
            "Boot resume claim store: %s; the rest of this boot resumes without it, so a rollout may resume one twice", why
        )
        if self._recovered is not None:
            self._recovered.set()

    async def _probe_once(self) -> bool:
        """One write of the kind a claim makes (a short-lived key): a server that answers PING but refuses writes
        (READONLY, LOADING) is not back."""
        try:
            await self._client.set(f"{self._ns}pipeshub:resume:{{probe}}", "1", px=2000)
            return True
        except Exception:
            return False

    async def _probe_loop(self) -> None:
        assert self._recovered is not None
        event = self._recovered
        deadline = self._tripped_at + self.park_max_seconds  # one deadline for the whole outage, probes included
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._give_up(f"no answer for {self.park_max_seconds:g} s")
                return
            await asyncio.sleep(min(_PROBE_EVERY_SECONDS, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._give_up(f"no answer for {self.park_max_seconds:g} s")
                return
            try:
                answered = await asyncio.wait_for(self._probe_once(), remaining)
            except TimeoutError:
                answered = False
            if answered and time.monotonic() <= deadline:
                self.recoveries += 1
                self._errors = 0
                self._mark = self._last_ok = time.monotonic()
                # A lease that lapsed while the store was down lapsed because its holder could not renew or finish, not
                # because the holder died: its finish is queued behind the store's answer. Trouble is counted from the
                # moment the store answers again, not from its last failed call (which is one trip ago), so a claim that
                # wins such a lease in the lease's length after this is given back for the holder to write its marker.
                self._last_error_at = self._mark
                self._tripped = False
                self.logger.warning("Boot resume claim store answers again; the connectors that waited carry on with the claim")
                event.set()
                return

    async def wait_recovered(self) -> bool:
        """For a parked connector: True once the store answers again, False when the wait ran out."""
        if not self._tripped:
            return True
        if self._fallback or self._recovered is None:
            return False
        await self._recovered.wait()
        return not self._tripped

    def _ok(self) -> None:
        self._errors = 0
        self._mark = self._last_ok = time.monotonic()

    def had_trouble_within(self, seconds: float) -> bool:
        """Whether a call to the store failed (and may have been ridden out) in the last ``seconds``."""
        return self._last_error_at is not None and time.monotonic() - self._last_error_at < seconds

    async def _call(self, script: Callable[..., Awaitable[Any]], keys: list[str], args: list[Any], *, priority: bool = False) -> Any:  # noqa: ANN401
        return (await self._call_counted(script, keys, args, priority=priority))[0]

    async def _call_counted(
        self, script: Callable[..., Awaitable[Any]], keys: list[str], args: list[Any], *, priority: bool = False
    ) -> tuple[Any, bool]:
        """One script call under the call timeout, asked again once if it timed out; also whether it was asked twice.

        A timeout is the loop's lag as often as the server's: calls in flight while something blocks the loop
        all expire together when it wakes, on a healthy store. The second ask is made with the loop free.
        Calls queue on a slot first (renews and finishes on their own lane); the wait for a slot is not part of the
        call's own budget. What is asked again, and for how long, is ``_pause_after``.
        """
        slots = self._priority_slots if priority else self._slots
        asked_again = False  # a failed ask may have run on the server with its reply lost
        started: float | None = None  # when the first ask began: the retries below belong to the same call
        retry = _Retry()
        while True:
            try:
                async with slots:
                    if started is None:
                        started = time.monotonic()
                    try:
                        result, retried = await self._ask(script, keys, args)
                        return result, retried or asked_again
                    except Exception as e:
                        e.resume_call_started_at = started  # type: ignore[attr-defined]  # see ``_trip``
                        raise
            except Exception as e:
                pause = self._pause_after(e, retry)
                if pause is None:
                    raise
            asked_again = True
            await asyncio.sleep(pause)

    def _refused(self, e: Exception) -> bool:
        """A connection that was reset or refused (not a timeout): the store is restarting or failing over."""
        return _is_connection_error(e)

    def _busy(self, e: Exception) -> bool:
        """The call was turned away because this process (or a peer) asked for too much at once, not because the store is
        failing: a client with no free connection."""
        return "No connection available" in str(e)

    def _pause_after(self, e: Exception, retry: _Retry) -> float | None:
        """How long to wait before asking again after ``e``, or None when ``e`` is to be raised (an error that waiting does
        not cure, a store that is shut, or a budget that is spent).

        A client with no free connection is asked again after a pause, a few times (that is this process asking too much
        at once), and a reset or refused connection for as long as the lease lasts, up to ``_RIDE_OUT_MAX_SECONDS``: the
        answer to both is to wait, not to resume without the claim. A ride-out that ends with the store silent the whole
        time marks the error as the store being down, which shuts it at once."""
        if self._tripped:
            return None  # the store is shut for this boot: no call in flight keeps asking
        if self._busy(e):
            if retry.attempt >= len(_BACKPRESSURE_PAUSES):
                return None
            pause = _BACKPRESSURE_PAUSES[retry.attempt]
        elif self._refused(e):
            now = time.monotonic()
            self._last_error_at = now
            retry.first_refused = now if retry.first_refused is None else retry.first_refused
            ride_out = min(self.lease_seconds, _RIDE_OUT_MAX_SECONDS)
            if now - retry.first_refused >= ride_out:
                if ride_out > 0 and self._last_ok < retry.first_refused:
                    # Refused for the whole ride-out and not one answer from the store in that time: it is down, so this
                    # one failure shuts it (waiting for two more such calls, each a ride-out long and staggered by the
                    # slot queue, took minutes on a large boot).
                    e.resume_store_down = True  # type: ignore[attr-defined]
                return None
            pause = min(0.1 * 2**retry.attempt, 1.6)
        else:
            return None
        retry.attempt += 1
        return pause

    async def _ask(self, script: Callable[..., Awaitable[Any]], keys: list[str], args: list[Any]) -> tuple[Any, bool]:
        from redis.exceptions import TimeoutError as RedisTimeoutError

        try:
            return await asyncio.wait_for(script(keys=keys, args=args), _REDIS_CALL_BACKSTOP_SECONDS), False
        except (TimeoutError, RedisTimeoutError):
            return await asyncio.wait_for(script(keys=keys, args=args), _REDIS_CALL_BACKSTOP_SECONDS), True

    async def done_marker(self, connector_id: str, *, strict: bool = False) -> int | None:
        """The done marker's time if one is in place; None if there is none, or if the store cannot say.

        A read that fails or is slow is not an error of the store (it is never counted towards ending it). With
        ``strict`` it raises instead, for a caller that must tell "no marker" from "could not read"."""
        _, done = self._keys(connector_id)
        try:
            async with self._priority_slots:
                raw = await asyncio.wait_for(self._client.get(done), _REDIS_CALL_BACKSTOP_SECONDS)
            return int(raw) if raw else None
        except Exception:
            if strict:
                raise
            return None

    async def _marker_written(self, connector_id: str, acquired_at: int) -> bool | None:
        """Whether a finish that cannot be confirmed did write the marker (a marker at or after the acquire time); None
        when the check cannot be answered."""
        _, done = self._keys(connector_id)
        try:
            async with self._priority_slots:
                raw = await asyncio.wait_for(self._client.get(done), _REDIS_CALL_BACKSTOP_SECONDS)
            return raw is not None and int(raw) >= acquired_at
        except Exception:
            return None

    def _trip(self, op: str, e: Exception, started: float | None = None) -> None:
        """Count one error; the third in a row ends the store for this boot (one timeout alone does not).

        "In a row" means one after another, not at once: with dozens of calls in flight, one event (a failover, a
        reset connection) fails several together. An error counts only if its call started after the last answer
        that was counted, so everything that was already in flight when the first one failed counts as that one."""
        self._last_error_at = time.monotonic()
        if started is None:
            started = getattr(e, "resume_call_started_at", None)
        down = getattr(e, "resume_store_down", False)
        if started is not None and started < self._mark and not down:
            return
        self._mark = time.monotonic()
        self._errors = _TRIP_AFTER if down else self._errors + 1
        if not self._tripped:
            self.logger.warning("Boot resume claim store call %s failed (%d in a row): %r", op, self._errors, e)
        if self._errors >= _TRIP_AFTER and not self._tripped:
            self._park()
            self.logger.warning(
                "Boot resume claim store failed on %s (%s); connectors that wait are parked for up to %d s", op, e, int(self.park_max_seconds)
            )

    async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
        if self.tripped:
            return Claim.ERROR
        lease, done = self._keys(connector_id)
        try:
            out = await self._call(self._claim_script, [lease, done], [token, self.lease_seconds * 1000, owed_since_ms])
            self._ok()
            if isinstance(out, (list, tuple)):
                status, at = out[0], out[1]
                status = status.decode() if isinstance(status, bytes) else status
                value = int(at.decode() if isinstance(at, bytes) else at)
                if status == "held":
                    self.held_marker[token] = value  # the marker this claim saw (0: none)
                else:
                    self._acquired_at[token] = value
                out = status
            return Claim(out.decode() if isinstance(out, bytes) else out)
        except Exception as e:
            self._trip("claim", e)
            return Claim.ERROR

    async def renew(self, connector_id: str, token: str, *, owed_since_ms: int | None = None) -> Renewal:
        if self.tripped:
            return Renewal.ERROR
        lease, done = self._keys(connector_id)
        try:
            renewed = await self._call(
                self._renew_script, [lease, done],
                [token, self.lease_seconds * 1000, "" if owed_since_ms is None else owed_since_ms], priority=True,
            )
            self._ok()
            if int(renewed or 0) == 2:
                return Renewal.COVERED
            return Renewal.OK if renewed else Renewal.GONE
        except Exception as e:
            self._trip("renew", e)
            return Renewal.ERROR

    async def finish(self, connector_id: str, token: str, *, started: bool) -> bool | None:
        """True: the marker is written and the lease given back. False: the server says the lease is not ours (or the
        marker was not written). None: the store could not answer (an error or a timeout), so nothing is known."""
        if self.tripped:
            return None
        lease, done = self._keys(connector_id)
        try:
            at = self._acquired_at.get(token, 0)
            result, retried = await self._call_counted(
                self._finish_script, [lease, done], [token, int(started), self.window_seconds * 1000, at], priority=True
            )
            finished = bool(result)
            if not finished and retried:
                # The first ask may have run (its reply lost): it deleted the lease and wrote the marker, so the
                # second finds nothing of ours. A marker at or after the acquire time means it was written; a resume
                # that started nothing wrote none and has nothing to check. A check that cannot be answered leaves
                # the outcome unknown (asked again), never "finished".
                if started:
                    verified = await self._marker_written(connector_id, at)
                    if verified is None:
                        return None
                    finished = verified
                else:
                    finished = True
            self._ok()
            self._acquired_at.pop(token, None)
            return finished
        except Exception as e:
            self._trip("finish", e)
            return None

    async def close(self) -> None:
        if self._probe_task is not None:
            self._probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._probe_task
        if self._closer is not None:
            with contextlib.suppress(Exception):
                await self._closer()


_PG_LOCK_LEASE = """/* pipeshub:resume.lock */
SELECT true FROM platform.kv_entries
WHERE key = $1 AND value = convert_to($2, 'UTF8') AND expires_at > now() FOR UPDATE"""
_PG_MARK_DONE = """/* pipeshub:resume.done */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
VALUES ($1, convert_to($2, 'UTF8'), now() + make_interval(secs => $3::double precision), now())
ON CONFLICT (key) DO UPDATE SET
  value = CASE WHEN platform.kv_entries.expires_at > now()
                AND convert_from(platform.kv_entries.value, 'UTF8')::bigint > convert_from(excluded.value, 'UTF8')::bigint THEN platform.kv_entries.value
               ELSE excluded.value END,
  expires_at = excluded.expires_at, updated_at = now()"""
_PG_CLOCK = """/* pipeshub:resume.clock */
SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint"""
_PG_LEASE_LIVE = """/* pipeshub:resume.live */
SELECT true FROM platform.kv_entries WHERE key = $1 AND expires_at > now()"""
_PG_DROP_LEASE = """/* pipeshub:resume.drop */
DELETE FROM platform.kv_entries WHERE key = $1 AND value = convert_to($2, 'UTF8')"""


class PgResumeClaimStore(ResumeClaimStore):
    """The same operations on PostgreSQL state (``REDIS_MODE=postgres``).

    Not one atomic script: the lease is a row lock with the owner as token, and the marker is re-read
    after the lease is won and the lease given back if it appeared, which closes the same window.
    """

    def __init__(self, logger: logging.Logger, state: Any) -> None:  # noqa: ANN401
        super().__init__(logger, None, "")
        self._state = state
        # Every operation holds one pooled connection for its whole transaction, so the lanes are sized to the pool the
        # state runs on (the one the service uses): the operations in flight never outnumber its connections, and a
        # call is never left waiting for a connection inside its own time budget (a slow server read as a dead one).
        # Renews and finishes have a lane of their own, as on Redis.
        try:
            pool = max(1, int(os.getenv("PG_POOL_MAX") or 10))
        except ValueError:
            pool = 10
        priority = max(1, pool // 4)
        self._slots = asyncio.Semaphore(max(1, pool - priority))
        self._priority_slots = asyncio.Semaphore(priority)

    async def _pg_call(self, op: Callable[[], Awaitable[Any]], *, priority: bool = False) -> Any:  # noqa: ANN401
        """One operation on a lane, under its own budget, asked again while the server resets or refuses connections.

        The wait for a lane is not part of the budget. A connection that was reset or refused (a failover, a restart of
        the server) is asked again for as long as the lease lasts, up to ``_RIDE_OUT_MAX_SECONDS``, as on Redis. Every
        operation can be asked again: the lease is taken under this call's token (asking again for it is the same
        answer) and the finish writes the same marker."""
        slots = self._priority_slots if priority else self._slots
        started: float | None = None
        retry = _Retry()
        while True:
            try:
                async with slots:
                    if started is None:
                        started = time.monotonic()
                    try:
                        return await asyncio.wait_for(op(), _PG_CALL_SECONDS)
                    except Exception as e:
                        e.resume_call_started_at = started  # type: ignore[attr-defined]  # see ``_trip``
                        raise
            except Exception as e:
                pause = self._pause_after(e, retry)
                if pause is None:
                    raise
            await asyncio.sleep(pause)

    def _refused(self, e: Exception) -> bool:
        return _is_pg_connection_error(e)

    def _busy(self, e: Exception) -> bool:
        """A wait for the connector's advisory lock that ran out: a peer's claim of the same connector is still in its
        transaction (on a slow server that takes seconds). Contention, not a failing store: asked again after a pause."""
        from app.core.db.errors import LockTimeout

        return isinstance(e, LockTimeout)

    @classmethod
    async def open(cls, logger: logging.Logger) -> PgResumeClaimStore:
        from app.services.pg_state import PgState

        store = cls(logger, PgState())
        await asyncio.wait_for(store._state.get_flag("resume:health"), _PG_HEALTH_CHECK_SECONDS)
        return store

    async def _probe_once(self) -> bool:
        try:
            await self._state.lock_acquire("resume:probe", "probe", 1)
            return True
        except Exception:
            return False

    def _pg_keys(self, connector_id: str) -> tuple[str, str]:
        return f"resume:{connector_id}:lease", f"resume:{connector_id}:done"

    async def _marker(self, key: str) -> int | None:
        async with self._priority_slots:
            raw = await asyncio.wait_for(self._state.get_flag(key), _PG_CALL_SECONDS)
        return int(raw) if raw else None

    async def done_marker(self, connector_id: str, *, strict: bool = False) -> int | None:
        _, done = self._pg_keys(connector_id)
        try:
            return await self._marker(done)
        except Exception:
            if strict:
                raise
            return None

    async def _marker_written(self, connector_id: str, acquired_at: int) -> bool | None:
        return True  # the Postgres finish is one transaction: it is not asked again

    @staticmethod
    async def _stamp(tx: Any, owed_since_ms: int) -> int:  # noqa: ANN401
        """The interruption the resume covers when there is one, else the database's own time (see ``_CLAIM_LUA``)."""
        if 0 < owed_since_ms < OWED_ALWAYS:
            return owed_since_ms
        return int(await tx.fetchval(_PG_CLOCK))

    def _lock_name(self, connector_id: str) -> str:
        return f"resume:{connector_id}"

    @contextlib.asynccontextmanager
    async def _locked(self, connector_id: str) -> AsyncIterator[Any]:
        """One transaction under the connector's advisory lock. A wait for it that runs out (55P03) is contention with a peer's
        claim of the same connector, asked again by the call (``_busy``), so the runtime logs it at DEBUG, not as a failure."""
        from app.utils.db_query_log import expecting

        with expecting("55P03"):
            async with self._state.locked(self._lock_name(connector_id), lock_timeout_ms=int(_CALL_SECONDS * 1000)) as tx:
                yield tx

    async def claim(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
        """Claim under the connector's advisory lock, the one a finish takes too: a finish that finds the lease lapsed
        cannot write its marker between this claim winning the lease and deciding to start."""
        if self.tripped:
            return Claim.ERROR
        try:
            out = await self._pg_call(lambda: self._claim_once(connector_id, token, owed_since_ms))
        except Exception as e:
            self._trip("claim", e)
            return Claim.ERROR
        self._ok()
        return out

    async def _claim_once(self, connector_id: str, token: str, owed_since_ms: int) -> Claim:
        from app.services.pg_state import _ACQUIRE, LOCK_PREFIX

        lease, done = self._pg_keys(connector_id)
        async with self._locked(connector_id) as tx:
            raw = await tx.get("flag:" + done)
            marker = int(raw) if raw else None
            if marker is not None and owed_since_ms <= marker:
                return Claim.DONE
            if not await tx.fetchval(_ACQUIRE, LOCK_PREFIX + lease, token, float(max(self.lease_seconds, 1))):
                self.held_marker[token] = marker or 0  # read under the lock a finish takes: the claim's own snapshot
                return Claim.HELD
            self._acquired_at[token] = await self._stamp(tx, owed_since_ms)
            # The marker is read again under the lock the finish takes: one written meanwhile is seen.
            raw = await tx.get("flag:" + done)
            marker = int(raw) if raw else None
            if marker is not None and owed_since_ms <= marker:
                await tx.execute(_PG_DROP_LEASE, LOCK_PREFIX + lease, token)
                self._acquired_at.pop(token, None)
                return Claim.DONE
        return Claim.ACQUIRED

    async def renew(self, connector_id: str, token: str, *, owed_since_ms: int | None = None) -> Renewal:
        if self.tripped:
            return Renewal.ERROR
        try:
            out = await self._pg_call(lambda: self._renew_once(connector_id, token, owed_since_ms), priority=True)
        except Exception as e:
            self._trip("renew", e)
            return Renewal.ERROR
        self._ok()
        return out

    async def _renew_once(self, connector_id: str, token: str, owed_since_ms: int | None) -> Renewal:
        lease, done = self._pg_keys(connector_id)
        if owed_since_ms is None:
            renewed = bool(await self._state.lock_renew(lease, token, self.lease_seconds))
            return Renewal.OK if renewed else Renewal.GONE
        # The start fence: under the lock a finish takes, so no marker is written between the check and the answer.
        async with self._locked(connector_id) as tx:
            raw = await tx.get("flag:" + done)
            renewed = bool(await tx.lock_renew(lease, token, self.lease_seconds))
        if not renewed:
            return Renewal.GONE
        return Renewal.COVERED if raw and owed_since_ms <= int(raw) else Renewal.OK

    async def finish(self, connector_id: str, token: str, *, started: bool) -> bool | None:
        """One transaction: lock the lease row held by this token, write the marker (never lowering it), drop the lease.

        The marker is written before the lease row goes, in the same commit, so a claimer that wins the
        lease afterwards and re-reads the marker always sees it.
        """
        mark = str(self._acquired_at.get(token) or _now_ms())  # unknown stamp (a process restarted mid-finish): its own time
        try:
            answer = await self._pg_call(lambda: self._finish_once(connector_id, token, started=started, mark=mark), priority=True)
        except Exception as e:
            self._trip("finish", e)
            return None
        # Only a commit that went through lets the acquire time go: a finish asked again must write the same one.
        self._ok()
        self._acquired_at.pop(token, None)
        return answer

    async def _finish_once(self, connector_id: str, token: str, *, started: bool, mark: str) -> bool:
        from app.services.pg_state import LOCK_PREFIX, WINDOW_PREFIX

        lease, done = self._pg_keys(connector_id)
        async with self._locked(connector_id) as tx:
            held = await tx.fetchval(_PG_LOCK_LEASE, LOCK_PREFIX + lease, token)
            if held:
                if started:
                    await tx.execute(_PG_MARK_DONE, WINDOW_PREFIX + "flag:" + done, mark, float(self.window_seconds))
                await tx.execute(_PG_DROP_LEASE, LOCK_PREFIX + lease, token)
                return True
            if started:
                # The resume this holder started is recorded whoever holds the lease now (it lapsed, or a peer has
                # it, perhaps only while it waits to give it back); a peer's lease is left alone. The marker keeps
                # the acquire time (a later one would cover an interruption recorded after the start).
                live = await tx.fetchval(_PG_LEASE_LIVE, LOCK_PREFIX + lease)
                await tx.execute(_PG_MARK_DONE, WINDOW_PREFIX + "flag:" + done, mark, float(self.window_seconds))
                return not live
            return False


def _is_pg_connection_error(e: Exception) -> bool:
    """A connection to PostgreSQL that was reset, refused or closed by a restart or a failover (not a timeout, not a
    statement the server rejected, not a server with no connection slot left): worth asking again after a pause.

    The runtime maps what asyncpg raises to ``ConnectionLost`` (a lost or refused connection) and ``CommitOutcomeUnknown``
    (lost after COMMIT was sent); every operation of the store can be asked again after either (see ``_pg_call``)."""
    import asyncpg

    from app.core.db.errors import (
        CommitOutcomeUnknown,
        ConnectionLost,
        TooManyConnections,
    )

    if isinstance(e, TooManyConnections | TimeoutError):  # (a TimeoutError is an OSError too)
        return False
    return isinstance(
        e,
        (ConnectionLost, CommitOutcomeUnknown, OSError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError),
    )


def _owed_after(baseline: int) -> int:
    """The ``owed_since_ms`` of a connector no marker skips unless it is newer than ``baseline``: the marker read before
    (0: none; ``OWED_ALWAYS``: unreadable, so none counts)."""
    return baseline if baseline == OWED_ALWAYS else (baseline + 1 if baseline else 0)


async def _always() -> bool:
    return True


@dataclass
class ResumeHandle:
    connector_id: str
    token: str
    owed_since_ms: int = 0  # the coverage this resume was claimed for: a marker at or after it covers it
    heartbeat: asyncio.Task | None = None
    lost: bool = field(default=False)
    finished: bool = field(default=False)
    finishing: bool = field(default=False)  # ``store.finish`` is in flight: a GONE seen now is the finish's own
    gone_while_finishing: bool = field(default=False)


class ResumeClaim:
    """The per-connector protocol over a store; ``store=None`` means every connector resumes (as before the claim)."""

    def __init__(self, logger: logging.Logger, store: ResumeClaimStore | None) -> None:
        self.logger = logger
        self.store = store
        self._waiters = 0
        self._finishers = 0
        self._finisher_tasks: set[asyncio.Task] = set()
        self._held_markers: dict[str, int] = {}  # the marker each webhook connector's HELD decision saw
        self._closing = False
        self._admit = asyncio.Semaphore(_MAX_CONNECTORS_IN_FLIGHT)

    @contextlib.asynccontextmanager
    async def admission(self) -> AsyncIterator[None]:
        """Held by a connector for its whole boot step (claim, start, marker).

        With the store's calls capped, an unbounded number of connectors in that span means a queue of calls as long as
        the fleet: a lease renewal or a marker write would wait behind hundreds of claims, longer than the lease
        lives. Bounding the span bounds the queue (and the number of leases this process holds) at the same time."""
        if self.store is None:
            yield
            return
        await self._admit.acquire()
        slot = _Slot()
        token = _HOLDING_SLOT.set(slot)
        try:
            yield
        finally:
            _HOLDING_SLOT.reset(token)
            if slot.held:
                self._admit.release()

    async def _park_here(self) -> bool:
        """Wait for the store to answer again (True) or for the wait to run out (False), holding no admission slot."""
        assert self.store is not None
        if self.store.gave_up:
            return False
        slot = _HOLDING_SLOT.get()
        holding = slot is not None and slot.held
        if holding:
            self._admit.release()
            slot.held = False  # not ours while parked: a cancel here must not release a slot it does not own
        recovered = await self.store.wait_recovered()  # (a cancel propagates with the slot given up)
        if holding:
            await self._admit.acquire()
            slot.held = True
        return recovered

    async def decide(self, connector_id: str, *, owed_since_ms: int = 0) -> tuple[Claim, ResumeHandle | None]:
        return await self._decide(connector_id, owed_since_ms, grace=True)

    async def _decide(self, connector_id: str, owed_since_ms: int, *, grace: bool) -> tuple[Claim, ResumeHandle | None]:
        """Whether this process resumes ``connector_id``: ACQUIRED with a handle, DONE, HELD, ERROR (no store, or the store
        was given up on: resume unclaimed) or UNRESOLVED (the store kept failing: start nothing, keep watching)."""
        if self.store is None:
            return Claim.ERROR, None
        started = _clock()
        attempt = 0
        # What the grace below may count as "a resume made while this waited", read before the claim: a marker the
        # previous holder writes after the claim is never in it. Only an always-owed connector needs it (no marker
        # skips it), and only the first decision has a grace to carry it into.
        before = await self._marker_baseline(connector_id) if grace and owed_since_ms == OWED_ALWAYS else None
        while True:
            if self.store.tripped:
                if not await self._park_here():
                    return Claim.ERROR, None  # the wait for the store ran out: the store-down fallback
                started, attempt = _clock(), 0  # the store answered: the budget for asking again counts from here
            token = uuid.uuid4().hex
            outcome = await self.store.claim(connector_id, token, owed_since_ms)
            if outcome is Claim.ERROR and self.store.tripped:
                continue  # the store shut under this claim: park at the top of the loop
            if outcome is Claim.ERROR:
                # The claim may have run with its reply lost; give that token back rather than leave a lease nobody renews.
                await self.store.finish(connector_id, token, started=False)
                # Where the store still answers, a peer's finished resume is honoured even though this claim failed.
                marker = await self.store.done_marker(connector_id)
                if marker is not None and owed_since_ms <= marker:
                    return Claim.DONE, None
                if _clock() - started < _REASK_MAX_SECONDS:
                    # Not answered, and not shut: a peer may hold this connector or have finished it, so ask again
                    # (holding no slot of the store meanwhile) until it answers or the breaker shuts it.
                    await asyncio.sleep(_REASK_PAUSES[min(attempt, len(_REASK_PAUSES) - 1)])
                    attempt += 1
                    continue
            break
        if outcome is Claim.ERROR:
            # Asked again for the whole budget and the store neither answered nor was given up on: a peer may hold the
            # lease, so this is no licence to start without it. The caller watches (takeover) instead.
            return Claim.UNRESOLVED, None
        if outcome is Claim.ACQUIRED and grace and self.store.had_trouble_within(self.store.lease_seconds):
            # The lease this takes may have lapsed only because the store was unreachable while its holder was alive
            # (and renewing, finishing). Give it back and let the holder write its marker once the store answers (its
            # finish may queue behind the renews of every lease its process holds); half a lease, once. A dead holder
            # is resumed then, half a lease later.
            await self.store.finish(connector_id, token, started=False)
            await asyncio.sleep(self.store.lease_seconds / 2)
            if before is not None:
                # The holder that was only slow writes its marker in this wait: that resume is made, and an always-owed
                # connector is not resumed over it. An unreadable baseline keeps the connector owed.
                owed_since_ms = _owed_after(before)
            return await self._decide(connector_id, owed_since_ms, grace=False)
        seen = self.store.held_marker.pop(token, None)  # what a HELD claim itself saw, not a later read
        if outcome is Claim.HELD and owed_since_ms == OWED_ALWAYS and connector_id not in self._held_markers:
            # What the takeover waiter will count as "a resume made while it waited" is fixed here, at the decision that
            # saw the holder, not later when the waiter starts: the holder may finish while this process builds its
            # connector, and that marker is the one the waiter must honour.
            self._held_markers[connector_id] = seen if seen is not None else await self._marker_baseline(connector_id)
        if outcome is not Claim.ACQUIRED:
            return outcome, None
        handle = ResumeHandle(connector_id, token, owed_since_ms=owed_since_ms)
        handle.heartbeat = _spawn(self._heartbeat(handle), f"resume_heartbeat_{connector_id}", self.logger)
        return outcome, handle

    async def _heartbeat(self, handle: ResumeHandle) -> None:
        assert self.store is not None
        interval = max(1.0, self.store.lease_seconds / 4)
        while True:
            await asyncio.sleep(interval)
            if await self.store.renew(handle.connector_id, handle.token) is Renewal.GONE:
                if handle.finished:
                    return  # the finish took the lease, as it should
                if handle.finishing:
                    # A renew that lands after the finish deleted the lease but before the finish returned: the
                    # finish's own result says whether the lease was really lost.
                    handle.gone_while_finishing = True
                    return
                handle.lost = True
                self.logger.warning("Boot resume lease for %s was lost", handle.connector_id)
                return

    async def still_ours(self, handle: ResumeHandle) -> bool:
        """The fence in front of the side effect: renew right now, and only then start.

        A lease that is gone fences the start. A renewal the store could not answer is not an answer: an isolated error
        (a timeout that landed after the lease lapsed and a peer took it) must not admit a start while a peer may hold
        the lease. It is asked again, within the recovery budget; a store that is shut is waited for (``_park_here``),
        and only one that has given up for this boot lets the start through unclaimed (the store-down fallback, as for
        every other store failure). A renewal still unanswered at the end of the budget defers the start: the handle is
        marked lost, so the caller keeps a takeover waiter, which resumes if the holder never does.
        """
        assert self.store is not None
        if handle.lost:
            return False
        deadline = _clock() + min(_REASK_MAX_SECONDS, self.store.lease_seconds / 2)
        attempt = 0
        while True:
            asked = _clock()
            renewal = await self.store.renew(handle.connector_id, handle.token, owed_since_ms=handle.owed_since_ms)
            if renewal is Renewal.OK and _clock() - asked >= self.store.lease_seconds:
                renewal = Renewal.ERROR  # the reply is older than the lease: it may have lapsed since, so it says nothing
            if renewal is Renewal.OK:
                return True
            if renewal is Renewal.COVERED:
                # A peer's marker written since this lease was won covers the resume: the peer that started it was only
                # slow to record it. Checked in the step that checks the token, so no start follows a covering marker.
                return False
            if renewal is Renewal.GONE:
                handle.lost = True
                return False
            if self.store.tripped:
                if not await self._park_here():
                    return True  # the store is given up on for this boot: resume without the claim
                deadline = _clock() + min(_REASK_MAX_SECONDS, self.store.lease_seconds / 2)  # counted from the answer
                continue
            if _clock() >= deadline:
                handle.lost = True
                self.logger.warning("Boot resume of %s deferred: the lease could not be confirmed", handle.connector_id)
                return False
            await asyncio.sleep(_REASK_PAUSES[min(attempt, len(_REASK_PAUSES) - 1)])
            attempt += 1

    async def _stop(self, handle: ResumeHandle) -> None:
        if handle.heartbeat is not None:
            handle.heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await handle.heartbeat
            handle.heartbeat = None

    async def finish(self, handle: ResumeHandle, outcome: StartOutcome) -> None:
        """Record the outcome: a started (or not wanted) resume marks the window, a declined one only gives the lease back.

        The first ask is made here. A store that cannot answer says nothing about the lease: it is still ours until the
        server says otherwise, so the heartbeat keeps it and the finish is asked again, but in the background: the
        connector has started, and the caller (which holds one of the boot's admission slots) must not wait on a store
        that is down. The retries end when the server answers, when the breaker shuts the store (the rest of the boot
        runs without it) or after two leases plus ten seconds.
        """
        assert self.store is not None
        # The heartbeat keeps the lease until the marker is written: a peer cannot take it between the start and here.
        handle.finishing = True
        started = outcome.counts_as_resumed
        try:
            written = await self.store.finish(handle.connector_id, handle.token, started=started)
            if written is None and not self.store.gave_up:
                self._finishers += 1
                # The connector's slot goes with it: while the marker is unwritten the connector is still in the span
                # the slots bound, and releasing now would let more leases be taken than the bound allows.
                slot = _HOLDING_SLOT.get()
                owns_slot = slot is not None and slot.held
                if owns_slot:
                    slot.held = False
                task = _spawn(
                    self._finish_again(handle, started=started, release_slot=owns_slot),
                    f"resume_finish_{handle.connector_id}",
                    self.logger,
                )
                self._finisher_tasks.add(task)
                task.add_done_callback(self._finisher_tasks.discard)
                return
        except BaseException:
            handle.finished = True
            await self._stop(handle)
            raise
        await self._conclude(handle, written=written)

    async def _finish_again(self, handle: ResumeHandle, *, started: bool, release_slot: bool = False) -> None:
        assert self.store is not None
        written: bool | None = None
        try:
            give_up_at = _clock() + min(self.store.lease_seconds * 2 + 10, 120)
            delay = 0.5
            while True:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)
                if self.store.tripped:
                    if not await self.store.wait_recovered():
                        break  # the wait for the store ran out
                    # The budget is for asking a store that answers: it counts from the answer, not from the first
                    # failure, so an outage as long as the wait for the store never uses it up.
                    give_up_at = _clock() + min(self.store.lease_seconds * 2 + 10, 120)
                if _clock() >= give_up_at:
                    break
                written = await self.store.finish(handle.connector_id, handle.token, started=started)
                if written is not None:
                    break
            await self._conclude(handle, written=written)
        except BaseException:
            handle.finished = True
            await self._stop(handle)
            raise
        finally:
            if release_slot:
                self._admit.release()
            self._finishers -= 1
            await self._maybe_close()

    async def _conclude(self, handle: ResumeHandle, *, written: bool | None) -> None:
        handle.finished = True
        await self._stop(handle)
        if written is None:
            self.logger.error(
                "Boot resume of %s: the store did not answer the finish; the lease will lapse and a peer may resume it again",
                handle.connector_id,
            )
        elif not written:
            if handle.gone_while_finishing:
                handle.lost = True
            self.logger.warning("Boot resume of %s: the claim was no longer held when it finished", handle.connector_id)

    async def wait_finishers(self, timeout: float | None = None) -> int:
        """Wait for the finishes still being asked again in the background; returns how many were left at the deadline."""
        tasks = set(self._finisher_tasks)
        if not tasks:
            return 0
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        return len(pending)

    async def _marker_baseline(self, connector_id: str) -> int:
        """The done marker now, 0 if there is none; ``OWED_ALWAYS`` if it cannot be read (a marker that may exist is then
        not allowed to skip a resume)."""
        assert self.store is not None
        try:
            return await self.store.done_marker(connector_id, strict=True) or 0
        except Exception:
            return OWED_ALWAYS

    async def wait_for_takeover(
        self,
        connector_id: str,
        resume: Callable[[Callable[[], Awaitable[bool]]], Awaitable[StartOutcome]],
        *,
        owed_since_ms: int = 0,
        settle: Callable[[ResumeHandle | None, StartOutcome], Awaitable[None]] | None = None,
    ) -> bool:
        """Poll behind a holder that may die; resume in its place if its lease lapses with nothing done.

        A holder that is alive keeps renewing, so this keeps waiting while the lease is held, up to a
        cap. Returns whether this process resumed. ``resume`` receives the fence to call before it starts.
        ``settle`` records how the resume ended (the caller queues a failed one, as the main path does);
        it gets no handle when the store was gone and this resumed without a claim.

        If the store is shut for the boot there is nobody to wait for: this resumes without a claim, as
        every other store failure does. A second resume is possible; a connector nobody resumes is not acceptable.
        """
        assert self.store is not None
        store = self.store

        async def _settle(handle: ResumeHandle | None, result: StartOutcome) -> None:
            if settle is not None:
                await settle(handle, result)
            elif handle is not None:
                await self.finish(handle, result)

        self._waiters += 1
        try:
            interval = max(1.0, store.lease_seconds / 4)
            deadline = asyncio.get_running_loop().time() + store.wait_max_seconds
            if owed_since_ms == OWED_ALWAYS:
                # No marker skips an always-owed connector, so a marker the peers left earlier would not either; but one
                # written after the decision that saw the holder is a resume made while this waited. Only a newer
                # marker counts. The snapshot is the decision's own; a waiter that has none reads one now.
                # Without one (no decision of this process saw the holder) there is no marker that can be called "earlier":
                # a read now would be after the claim that decided to wait, and the holder may have written its marker
                # in between. Nothing is skipped until a claim finds the holder holding: the loop below then takes the
                # marker it read just before that claim as the baseline.
                baseline = self._held_markers.pop(connector_id, None)
                if baseline is not None:
                    owed_since_ms = _owed_after(baseline)
            baseline_unknown = owed_since_ms == OWED_ALWAYS
            loop = asyncio.get_running_loop()
            while loop.time() < deadline:
                await asyncio.sleep(min(interval, max(0.0, deadline - loop.time())))
                # The same bound as the boot pass: a takeover is claim -> start -> marker too, and a dead peer can leave
                # many connectors at once.
                async with self.admission():
                    if loop.time() >= deadline:
                        return False  # the wait is over (the sleep and the wait for admission used the rest of it)
                    # A baseline that could not be read is read again, before the claim: if the claim then finds the
                    # holder still holding, no marker of the holder's can be in what was read. Until one is read, no
                    # marker skips the resume (a store that stays unreadable keeps the always-owed fallback).
                    retried = await self._marker_baseline(connector_id) if baseline_unknown else OWED_ALWAYS
                    outcome, handle = await self.decide(connector_id, owed_since_ms=owed_since_ms)
                    if outcome is Claim.UNRESOLVED:
                        continue  # the store could not say: keep watching
                    if outcome is Claim.HELD:
                        if baseline_unknown and retried != OWED_ALWAYS:
                            owed_since_ms, baseline_unknown = _owed_after(retried), False
                        continue
                    if outcome is Claim.ERROR:
                        if not store.tripped:
                            continue  # one blip: the holder may still die, so keep watching
                        try:
                            result = await resume(_always)
                        except BaseException:
                            await _settle(None, StartOutcome.FAILED)
                            raise
                        await _settle(None, result)
                        return result.counts_as_resumed
                    if outcome is not Claim.ACQUIRED or handle is None:
                        return False  # done: nothing more to do
                    if loop.time() >= deadline:
                        # Won the lease at the end of the wait: nothing is dispatched past it; the lease goes back.
                        await _settle(handle, StartOutcome.COVERED)
                        return False
                    try:
                        result = await resume(functools.partial(self.still_ours, handle))
                    except BaseException:
                        await _settle(handle, StartOutcome.FAILED)
                        raise
                    await _settle(handle, result)
                    if handle.lost and not result.counts_as_resumed:
                        continue  # this attempt lost its own lease to another taker: that one may die too, keep watching
                    return result.counts_as_resumed
            return False
        finally:
            self._held_markers.pop(connector_id, None)
            self._waiters -= 1
            await self._maybe_close()

    async def _maybe_close(self) -> None:
        if self._closing and self._waiters == 0 and self._finishers == 0 and self.store is not None:
            await self.store.close()

    async def close_when_idle(self) -> None:
        """Called when the boot pass is over: close the store now, or when the last waiter ends."""
        self._closing = True
        await self._maybe_close()
