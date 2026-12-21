"""Refuse a parse before the pod runs out of memory.

A parse pod runs several processes (the parsing service, the Docling service with its models, a parse-pool worker) in one
cgroup. The gates count parses and never ask whether the next one fits, and the first parse is admitted whatever it needs
(``MemoryBudget``). ``PodMemoryGuard`` answers that question once, in front of the parse, from the governor's own probe:

* ``admit`` gives a ``Ticket`` (the parse's footprint is promised until it is released), ``Full`` (not now: the pod holds a
  running parse, or memory that is about to be given back), ``NeverFits`` (this pod cannot parse this file whatever else
  happens), or ``None`` (not guarded: off, observe, or a reader with no measured footprint).
* The pod's occupied memory is ``max(used, settled + tickets)`` while ``settled`` (the reading taken when nothing was
  running) is fresh and from the same generation, else ``used + tickets``, which never under-counts and heals itself by
  draining. A generation ends at every release, every start or end of an unguarded parse, and every change of the Docling
  service (restart, models loaded or not).
* ``NeverFits`` is decided from the pod's base (``min(floor, POD_BASE)``) and the price admission uses, only for a measured
  price on a quiet pod: a freshly started pod of the same limit would refuse the file too. A pod that holds leftovers but
  could hold the file when fresh is never answered that way: after five minutes of refusals (at once for a price that is only
  an extrapolation) the file is admitted and ``persistently_full`` says why.
* A refusal is preceded by one ``reclaim()`` (idle parse workers are given back) and one more read.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import enum
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.core.org_context import spawn_detached
from app.services.resource_governor.pod_footprint import (
    DOCLING_MODEL_BYTES,
    MIB,
    POD_BASE_BYTES,
    documented_minimum_limit_bytes,
    min_limit_bytes,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_log = logging.getLogger(__name__)

MODE_ENV = "POD_MEMORY_GUARD"
HEADROOM_FRACTION_ENV = "POD_MEMORY_HEADROOM_FRACTION"
HEADROOM_MIB_ENV = "POD_MEMORY_HEADROOM_MIB"
DEFAULT_HEADROOM_FRACTION = 0.05
# The page cache never fell below 160 MiB in the 2560 MiB runs and the probe counts all of it as free.
DEFAULT_HEADROOM_MIB = 256
# On a pod with nothing running (after the guard gave back what it could) waiting frees no memory, so one parse is admitted
# against the page cache the 2560 MiB runs never pushed below (160 MiB: memory the probe does not count, so it is slack for
# the kernel, not room for a price that is too low), not against the full headroom; a second parse keeps the full one.
IDLE_HEADROOM_BYTES = 160 * MIB
SETTLED_MAX_AGE_SECONDS = 60.0
BLIND_GRACE_SECONDS = 60.0
PERSISTENT_FULL_SECONDS = 300.0
# Docling reporting a conversion in flight for this long with nothing of ours running is a stuck conversion, not a busy pod.
STUCK_BUSY_SECONDS = 600.0
# A refused request keeps its place in line: after this long a newcomer makes way for it, while it keeps coming back (it is
# forgotten after it stays away for the second figure, and stops being served first after the third).
WAITER_AFTER_SECONDS = 60.0
WAITER_FORGET_SECONDS = 45.0  # above the caller's backpressure wait cap (30 s); a request seen once blocks nothing for longer than this
WAITER_MAX_SECONDS = 600.0
# A run of refusals is broken by a gap longer than this: well above any caller's wait between retries of a 429 (its Retry-After
# is seconds, its record budget minutes), so a slow caller still gets the final answer.
FULL_RUN_GAP_SECONDS = 1800.0
ERROR_LOG_INTERVAL_SECONDS = 600.0
# Reclaim runs under the admission lock: a worker that does not stop in this long is not waited for (the decision then
# goes on as if nothing was given back), so a stalled join cannot hold every admission behind it.
RECLAIM_TIMEOUT_SECONDS = 10.0


class Mode(enum.StrEnum):
    ENFORCE = "enforce"
    OBSERVE = "observe"
    OFF = "off"


@dataclass(frozen=True)
class MemoryReading:
    limit_bytes: int
    used_bytes: int
    source: str
    own_bytes: int | None = None
    """What the pod itself holds: ``used_bytes`` without the host's shortfall (``ResourceSnapshot.mem_own_bytes``).
    ``None``: the reading has no shortfall in it, so it is ``used_bytes``."""

    @property
    def own(self) -> int:
        """What the guard learns from (settled usage, the idle floor, whether the models are in memory). Room reads
        ``used_bytes``: a host short of memory is room the pod does not have now, not memory it holds or will hold."""
        return self.used_bytes if self.own_bytes is None else self.own_bytes


@dataclass(frozen=True)
class DoclingView:
    ready: bool
    models_loaded: bool
    start_id: str | None = None
    busy: bool = False  # a conversion is running in the Docling service (its own /health says so)


class ProbeMemoryView:
    """``MemoryView`` over the governor's own probe: the same memory read ``_sample_once`` makes, not a second reader.
    A ``peek``: a full snapshot between two governor ticks would shorten the next tick's CPU window. Inline: a few small
    file reads, and the conversions' executor must not be shared with it."""

    def __init__(self, probe: object) -> None:
        self._probe = probe

    async def read(self) -> MemoryReading | None:
        try:
            snap = self._probe.peek()  # type: ignore[attr-defined]
        except Exception:
            return None
        used = snap.mem_working_set_raw_bytes
        if used is None:
            used = snap.mem_working_set_bytes
        if used is None or not snap.mem_limit_bytes or snap.mem_limit_bytes <= 0:
            return None
        own = getattr(snap, "mem_own_bytes", None)  # a probe's snapshot without the field: the reading holds no shortfall
        return MemoryReading(int(snap.mem_limit_bytes), int(used), str(snap.source), None if own is None else int(own))


class MemoryView(Protocol):
    async def read(self) -> MemoryReading | None: ...


class Reclaimer(Protocol):
    async def reclaim(self) -> None: ...


class DoclingState(Protocol):
    async def view(self) -> DoclingView: ...


class Footprint(Protocol):
    def peak_bytes(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> int | None: ...

    def measured(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> bool: ...


@dataclass(frozen=True)
class Full:
    needed_bytes: int
    occupied_bytes: int
    limit_bytes: int


@dataclass(frozen=True)
class NeverFits:
    footprint_bytes: int
    limit_bytes: int
    min_limit_bytes: int


class PodMemoryFull(Exception):
    """The fallback parser could not get the memory it needs beside what is resident: the route answers 429."""

    def __init__(self, needed_bytes: int, occupied_bytes: int, limit_bytes: int) -> None:
        super().__init__("the pod has no memory for the fallback parser")
        self.full = Full(needed_bytes, occupied_bytes, limit_bytes)


class FallbackDeclined(Exception):
    """The pod holds only this parse and still has no room for the fallback beside what Docling kept: waiting would free
    nothing, so the fallback does not run (a 429 here would be one that never clears)."""


class PodMemoryTooSmall(Exception):
    """Even a freshly started pod of this size cannot hold the parser about to run: the route answers 422."""

    def __init__(self, refusal: NeverFits) -> None:
        super().__init__("the pod is too small for this parse")
        self.refusal = refusal


_fallback_memory: contextvars.ContextVar[object | None] = contextvars.ContextVar("pod_memory_fallback", default=None)
_text_route_price: contextvars.ContextVar[object | None] = contextvars.ContextVar("pod_memory_text_route", default=None)


def bind_fallback_memory(extend: object | None) -> contextvars.Token:
    """The route binds ``async extend(extra_bytes) -> Full | None`` for the request that holds a ticket."""
    return _fallback_memory.set(extend)


def unbind_fallback_memory(token: contextvars.Token) -> None:
    with contextlib.suppress(ValueError):
        _fallback_memory.reset(token)


async def request_fallback_memory(extra_bytes: int) -> None:
    """Called by a parser before it starts a heavier path after a lighter one failed (Docling, then PdfPlumber): the guard
    prices the fallback by its own measured growth above what is resident then, and refuses it (``PodMemoryFull``) when the
    pod cannot hold it. Nothing is bound outside a guarded request: no check."""
    extend = _fallback_memory.get()
    if extend is None:
        return
    refusal = await extend(extra_bytes)  # type: ignore[operator]
    if isinstance(refusal, FallbackDeclined):
        raise refusal
    if refusal is not None:
        raise PodMemoryFull(refusal.needed_bytes, refusal.occupied_bytes, refusal.limit_bytes)


def bind_text_route_price(check: object | None) -> contextvars.Token:
    """The route binds ``async check() -> Full | NeverFits | None`` for a PDF admitted on its OCR look."""
    return _text_route_price.set(check)


def unbind_text_route_price(token: contextvars.Token) -> None:
    with contextlib.suppress(ValueError):
        _text_route_price.reset(token)


async def request_text_route_price() -> None:
    """Called by the PDF parser when OCR declines (no model that reads images, or private mode) and the text route runs
    instead: the price admission took as unmeasured is decided again as the measured price it is, so the pod refuses the
    text parse as it would have refused the file (``PodMemoryFull``, ``PodMemoryTooSmall``). Nothing bound: no check."""
    check = _text_route_price.get()
    if check is None:
        return
    refusal = await check()  # type: ignore[operator]
    if isinstance(refusal, NeverFits):
        raise PodMemoryTooSmall(refusal)
    if refusal is not None:
        raise PodMemoryFull(refusal.needed_bytes, refusal.occupied_bytes, refusal.limit_bytes)


def _retrieve(task: asyncio.Future[None]) -> None:
    """A reclaim that ended after its caller stopped waiting: its error is not left unretrieved."""
    if not task.cancelled():
        task.exception()


class Ticket:
    """A parse's promised footprint. ``release`` is synchronous, never reads memory, and is idempotent."""

    def __init__(self, guard: PodMemoryGuard, nbytes: int, key: object = None) -> None:
        self._guard = guard
        self.nbytes = nbytes
        self.key = key  # the admitted request: a fallback it is refused keeps its place in line
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._guard._release(self.nbytes)


class UnguardedParse:
    """A parse that holds no ticket: counted so no sample is taken while it runs. ``done`` is idempotent."""

    def __init__(self, guard: PodMemoryGuard) -> None:
        self._guard = guard
        self._done = False
        self.ticket: Ticket | None = None  # a zero-byte ticket that memory asked for while this parse runs is carried here

    def done(self) -> None:
        if not self._done:
            self._done = True
            if self.ticket is not None:
                self.ticket.release()
            self._guard._unguarded_end()


Admission = Ticket | Full | NeverFits | None
_UNSET = object()


def resolve_mode(environ: dict[str, str], *, role: str, source: str | None, workers: int, docling_workers: int) -> tuple[Mode, str]:
    """The guard's mode and why. Enforce only on a parsing-role pod with a cgroup limit and one worker of each service."""
    raw = (environ.get(MODE_ENV) or "").strip().lower()
    if raw == Mode.OFF.value:
        return Mode.OFF, "POD_MEMORY_GUARD=off"
    cgroup = bool(source) and "mem=cgroup" in (source or "")
    if raw == Mode.OBSERVE.value:
        return Mode.OBSERVE, "POD_MEMORY_GUARD=observe"
    if workers > 1 or docling_workers > 1:
        return Mode.OBSERVE, "more than one worker process shares the pod's memory"
    if not cgroup:
        return Mode.OBSERVE, "no cgroup memory limit is readable"
    if raw == Mode.ENFORCE.value:
        return Mode.ENFORCE, "POD_MEMORY_GUARD=enforce"
    if role == "parsing":
        return Mode.ENFORCE, "parsing role with a cgroup limit"
    return Mode.OBSERVE, "not a parsing-role pod"


def _env_float(name: str, default: float, *, below: float = math.inf) -> float:
    """A finite setting in ``[0, below)``; anything else (unset, not a number, negative, infinite, too large) is the
    default, and a value that was set but refused is logged."""
    raw = os.environ.get(name)
    try:
        value = float(raw if raw is not None else "")
    except ValueError:
        value = math.nan
    if math.isfinite(value) and 0 <= value < below:
        return value
    if raw is not None and raw.strip():
        log_event(_log, "pod_memory.setting_ignored", level=logging.WARNING, setting=name, default=default)
    return default


class PodMemoryGuard:
    def __init__(
        self,
        view: MemoryView,
        footprint: Footprint,
        reclaimer: Reclaimer,
        docling: DoclingState,
        *,
        mode: Mode,
        fraction: float | None = None,
        floor_bytes: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self._view, self._footprint, self._reclaimer, self._docling = view, footprint, reclaimer, docling
        self.mode = mode
        self._fraction = DEFAULT_HEADROOM_FRACTION if fraction is None else fraction
        self._floor = DEFAULT_HEADROOM_MIB * MIB if floor_bytes is None else floor_bytes
        self._clock = clock
        self._logger = logger or _log
        self._admit_lock = asyncio.Lock()
        self._reclaim_task: asyncio.Future[None] | None = None  # the one reclaim in progress, never cancelled
        self._lock = threading.Lock()
        self._tickets = 0
        self._unguarded = 0
        self._generation = 0
        self._settled: tuple[int, float, int] | None = None  # used, time, generation
        self._floor_seen: int | None = None
        self._docling_id: object = _UNSET
        self._last_good: tuple[MemoryReading, float] | None = None
        self._full_since: float | None = None
        self._last_quiet_full: float | None = None
        self._busy_docling = False
        self._busy_since: float | None = None
        self.docling_stuck = False
        self._blind = False
        self._last_log: dict[str, float] = {}
        # The oldest refused request: its key, first refused, last seen, and whether it waits for a fallback's room.
        self._waiting: tuple[object, float, float, bool] | None = None
        self._unloaded_since: float | None = None
        self.docling_models_unreported = False
        self.refused = {"full": 0, "never_fits": 0, "fallback_declined": 0}
        self.admitted_alone = {"unpriced": 0, "persistently_full": 0}
        self.would_refuse = {"full": 0, "never_fits": 0}
        self.persistently_full = False
        self.undersized = False
        self.last: dict[str, int | None] = {"limit_bytes": None, "used_bytes": None}

    @classmethod
    def headroom_settings(cls) -> tuple[float, int]:
        return (
            _env_float(HEADROOM_FRACTION_ENV, DEFAULT_HEADROOM_FRACTION, below=1.0),
            int(_env_float(HEADROOM_MIB_ENV, DEFAULT_HEADROOM_MIB) * MIB),
        )

    def _headroom(self, limit: int) -> int:
        return max(self._floor, int(limit * self._fraction))

    def _idle_headroom(self, limit: int) -> int:
        """The headroom of a pod that runs nothing and gave back what it could: never more than the configured one, and
        the same figure for admission, the terminal answer and the limit that answer names."""
        return min(self._headroom(limit), IDLE_HEADROOM_BYTES)

    async def _reclaim(self) -> bool:
        """Give back what the pod only keeps warm. False when it did not finish in ``RECLAIM_TIMEOUT_SECONDS``: nothing
        was confirmed given back, so the caller does not read again as if it had been.

        One reclaim runs at a time and a slow one is not cancelled: it ends only when the workers it stopped have exited
        (the reclaimer drops a worker's handle before it waits for the process). A call that finds it still running waits
        for that same reclaim: a new one would find no handle, return at once, and confirm nothing."""
        task = self._reclaim_task
        if task is None or task.done():
            # Detached: it may outlive the request that started it, and its threads are no request's work.
            task = spawn_detached(self._reclaimer.reclaim(), name="pod-memory-reclaim")
            task.add_done_callback(_retrieve)
            self._reclaim_task = task
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=RECLAIM_TIMEOUT_SECONDS)
        except TimeoutError:
            self._log_warn("parse.memory_reclaim_slow", seconds=RECLAIM_TIMEOUT_SECONDS)
            return False
        except Exception:  # a reclaim that failed gave back what it could; the next read says how much
            return True
        return True

    def _release(self, nbytes: int) -> None:
        with self._lock:
            self._tickets = max(0, self._tickets - nbytes)
            self._generation += 1

    def begin_unguarded(self) -> UnguardedParse:
        with self._lock:
            self._unguarded += 1
            self._generation += 1
        return UnguardedParse(self)

    def _unguarded_end(self) -> None:
        with self._lock:
            self._unguarded = max(0, self._unguarded - 1)
            self._generation += 1

    @contextlib.contextmanager
    def unguarded(self) -> Iterator[None]:
        token = self.begin_unguarded()
        try:
            yield
        finally:
            token.done()

    async def _read(self) -> MemoryReading | None:
        reading = await self._view.read()
        now = self._clock()
        if reading is not None:
            self._last_good = (reading, now)
            self._blind = False
            self.last = {"limit_bytes": reading.limit_bytes, "used_bytes": reading.used_bytes}
            return reading
        if self._last_good is not None and now - self._last_good[1] <= BLIND_GRACE_SECONDS:
            return self._last_good[0]
        self._blind = True
        return None

    def _log_event(self, level: int, event: str, interval: float, **fields: object) -> None:
        # Throttled per event and level: a capacity warning must not hide the terminal error that follows it.
        key = f"{event}:{level}"
        now = self._clock()
        if now - self._last_log.get(key, float("-inf")) >= interval:
            self._last_log[key] = now
            log_event(self._logger, event, level=level, **fields)

    def _log_error(self, event: str, **fields: object) -> None:
        self._log_event(logging.ERROR, event, ERROR_LOG_INTERVAL_SECONDS, **fields)

    def _log_warn(self, event: str, **fields: object) -> None:
        self._log_event(logging.WARNING, event, 30.0, **fields)

    async def _docling_view(self) -> DoclingView:
        try:
            return await asyncio.wait_for(self._docling.view(), timeout=0.25)
        except Exception:
            return DoclingView(ready=False, models_loaded=False, start_id=None)

    async def admit(
        self, reader: str | None, size_bytes: int, pages: int | None = None, *, request_key: str | None = None,
        pdf_route: str | None = None, needs_ocr: bool = False,
    ) -> Admission:
        """*pdf_route* is the text route the resolved PDF parser will take (``pod_footprint.PDF_ROUTE_*``), when known.

        *needs_ocr* says the parser's look sent the PDF to OCR. The file is priced by its text route, but the price is not
        taken as measured: OCR may run instead, and its path has no row. So the file is admitted when the pod is alone,
        waits beside other parses, and is never ``NeverFits`` here. When OCR then declines and the text route runs, the
        parser asks ``price_text_route`` to decide that price as measured before the text parse starts.
        """
        if self.mode is Mode.OFF:
            return None
        footprint = self._footprint.peak_bytes(reader, size_bytes, pages, pdf_route)
        if footprint is None:
            return None
        measured = not needs_ocr and self._footprint.measured(reader, size_bytes, pages, pdf_route)
        # A request is known by the key its caller sent (one per record), else by what it asks for: the same file from two
        # callers is then two requests, and one's admission does not give up the other's place.
        key = ("request", request_key) if request_key else (reader, size_bytes, pages)
        if self.mode is Mode.OBSERVE:
            return await self._observe(footprint, measured=measured)
        async with self._admit_lock:
            decision = await self._decide(footprint, measured=measured, key=key)
        if isinstance(decision, Ticket):
            return decision
        kind = "full" if isinstance(decision, Full) else "never_fits"
        self.refused[kind] += 1
        return decision

    async def _observe(self, footprint: int, *, measured: bool) -> None:
        """Observe mode only reads memory: no reclaim, no call to Docling, nothing that changes the pod."""
        reading = await self._read()
        if reading is None:
            return
        with self._lock:
            tickets = self._tickets
        if tickets + reading.used_bytes + footprint + self._headroom(reading.limit_bytes) <= reading.limit_bytes:
            return
        kind = "never_fits" if measured and POD_BASE_BYTES + footprint + self._idle_headroom(reading.limit_bytes) > reading.limit_bytes else "full"
        self.would_refuse[kind] += 1
        self._log_warn("parse.would_refuse_memory", reason=kind, footprint_bytes=footprint)
        return

    def _others(self, own: Ticket | None) -> int:
        """The ledger's bytes less ``own``'s (call under ``_lock``): the figure a decision for a held ticket's own bytes reads."""
        return self._tickets - (own.nbytes if own is not None and not own._released else 0)

    async def _decide(self, footprint: int, *, measured: bool, key: object = None, own: Ticket | None = None) -> Admission:
        """*own*: a held ticket whose bytes this decision prices again. They stay on the ledger while it runs, so a decision
        for another parse that is waiting on the same lock still counts them; only this one leaves them out, and a ``Ticket``
        answer is *own* itself (the ledger is not touched)."""
        # Docling first, memory after: a reading taken before Docling said its models are loaded may not hold them yet.
        dview = await self._docling_view()
        # A failed or timed-out health read has no start id; it is not a restart, or one blip would start the five
        # minutes over twice (once on the blip, once when the same Docling answers again).
        if dview.start_id is not None and dview.start_id != self._docling_id:
            if self._docling_id is not _UNSET:
                self._settled = None
                self._floor_seen = None
                self._full_since = None
                self._unloaded_since = None
                self.docling_models_unreported = False
            self._docling_id = dview.start_id
            with self._lock:
                self._generation += 1
        with self._lock:
            read_generation = self._generation
        reading = await self._read()
        if reading is None:
            self._log_error("parse.memory_blind")
            return self._issue(footprint, key, own)
        with self._lock:
            idle_of_ours = self._others(own) == 0 and self._unguarded == 0
        now0 = self._clock()
        if dview.busy:
            if idle_of_ours:
                if self._busy_since is None:
                    self._busy_since = now0
                elif now0 - self._busy_since >= STUCK_BUSY_SECONDS:
                    # A conversion nobody waits for has run for ten minutes: it is stuck. Say so, and stop letting it keep
                    # the pod "busy" for ever: the decision below treats the pod as quiet (the answer is then bounded).
                    self.docling_stuck = True
                    self._log_error("parse.docling_conversion_stuck", seconds=int(now0 - self._busy_since))
                    dview = DoclingView(dview.ready, dview.models_loaded, dview.start_id, busy=False)
        else:
            self._busy_since = None
            self.docling_stuck = False
        if self._must_make_way(key):
            self._log_warn("parse.refused_memory", reason="make_way", footprint_bytes=footprint)
            return Full(footprint, 0, reading.limit_bytes)
        loaded = dview.ready and dview.models_loaded
        if loaded or reading.own < POD_BASE_BYTES:
            self._unloaded_since = None
            self.docling_models_unreported = False
        else:
            # The pod holds at least a loaded pod's base but Docling does not say its models are loaded (a child-process
            # converter, an unanswered health call): after ten minutes the reading is the truth, the 1 GiB term is not added.
            if self._unloaded_since is None:
                self._unloaded_since = now0
            elif now0 - self._unloaded_since >= STUCK_BUSY_SECONDS and not self.docling_models_unreported:
                self.docling_models_unreported = True
                self._log_error("parse.docling_models_unreported", used_bytes=reading.used_bytes)
            if self.docling_models_unreported:
                loaded = True
        self._busy_docling = dview.busy
        model_term = 0 if loaded else DOCLING_MODEL_BYTES
        occupied = 0
        reclaimed = False  # a reclaim returned: what the pod only kept warm was given back before the last reading
        for attempt in (0, 1):
            limit, used, own_used = reading.limit_bytes, reading.used_bytes, reading.own
            headroom = self._headroom(limit)
            with self._lock:
                tickets, generation = self._others(own), self._generation
                # A release or a parse that started or ended during the read makes the reading older than the ledger.
                quiet = tickets == 0 and self._unguarded == 0 and not dview.busy and generation == read_generation
            if quiet and loaded:
                self._settled = (own_used, self._clock(), generation)
                self._floor_seen = own_used if self._floor_seen is None else min(self._floor_seen, own_used)
            settled = self._settled
            fresh = settled is not None and settled[2] == generation and self._clock() - settled[1] < SETTLED_MAX_AGE_SECONDS
            # Settled usage is the pod's own: the host's shortfall now is added beside it, or it would hide the tickets.
            base = max(used, settled[0] + tickets + (used - own_used)) if fresh and settled is not None else used + tickets
            occupied = base + model_term
            if attempt == 1 and quiet and loaded:
                headroom = self._idle_headroom(limit)  # reclaim ran and nothing else runs: waiting would free nothing
            if occupied + footprint + headroom <= limit:
                self.persistently_full = False  # the pod admits again: the flags describe now, not the past
                self.undersized = False
                self._waiting_done(key)
                return self._issue(footprint, key, own)
            if attempt == 0:
                if not await self._reclaim():
                    break
                reclaimed = True
                with self._lock:
                    read_generation = self._generation
                again = await self._read()
                if again is None:
                    break
                reading = again
        limit = reading.limit_bytes
        with self._lock:
            quiet = self._others(own) == 0 and self._unguarded == 0 and not dview.busy
        pod_floor = min(self._floor_seen if self._floor_seen is not None else POD_BASE_BYTES, POD_BASE_BYTES)
        idle_headroom = self._idle_headroom(limit)
        if quiet and loaded and measured and pod_floor + footprint + idle_headroom > limit:
            # Nothing runs, the pod gave back what it could, and a freshly started pod of this size would refuse the file
            # as well (its base plus the price does not fit): this is decided from the pod's base, never from a reading
            # that holds leftovers, and the price and headroom are the ones admission used.
            self.undersized = True
            need = max(min_limit_bytes(footprint, 0.0, idle_headroom), documented_minimum_limit_bytes(self._fraction, self._floor))
            self._log_error("parse.refused_memory", reason="never_fits", limit_bytes=limit, min_limit_bytes=need)
            self._waiting_done(key, force=True)  # a final answer: the request is not coming back for its place
            return NeverFits(footprint, limit, need)
        host_short = reading.used_bytes - reading.own
        if quiet and loaded and reclaimed and host_short > 0 and occupied - host_short + footprint + idle_headroom <= limit:
            # Only the host's shortfall stands in the way: the pod alone would hold the file. That is a wait for the host,
            # not a pod that is full: it starts no five-minute timer, and the parse never runs alone past a short host. It
            # takes no waiting place either: other parses would make way for it after the host has room again.
            self._log_warn("parse.refused_memory", reason="host_short", footprint_bytes=footprint)
            return Full(footprint, occupied, limit)
        if quiet and loaded and reclaimed:
            # The pod runs nothing, gave back what it could, and a freshly started pod of this size would hold the file:
            # waiting frees nothing more. A reclaim that did not finish may still be freeing an idle worker on another
            # thread: that is a wait that helps, so the answer is Full until a reclaim returns. A price that is only an extrapolation is not a reason to refuse a pod that is
            # alone; a measured one is given five minutes of refusals first (idle workers expire, Docling may restart).
            now = self._clock()
            if measured:
                if self._full_since is None or (self._last_quiet_full is not None and now - self._last_quiet_full > FULL_RUN_GAP_SECONDS):
                    self._full_since = now
                self._last_quiet_full = now
            if not measured or now - self._full_since >= PERSISTENT_FULL_SECONDS:
                if measured:
                    self.persistently_full = True
                    self.admitted_alone["persistently_full"] += 1
                    self._log_error("parse.memory_persistently_full", limit_bytes=limit, used_bytes=reading.used_bytes, price_bytes=footprint)
                else:
                    self.admitted_alone["unpriced"] += 1
                    self._log_warn("parse.admitted_unpriced", footprint_bytes=footprint, used_bytes=reading.used_bytes)
                self._waiting_done(key)
                return self._issue(footprint, key, own)  # as before the guard existed: the pod is alone, nothing else can be asked of it
        if not (idle_of_ours and (dview.busy or not loaded)):
            # Docling is converting for nobody, or does not have its models: making way cannot help this request, and a
            # place it kept would hold the pod empty for others (it may keep coming back for hours).
            self._note_waiting(key)
        self._log_warn("parse.refused_memory", reason="full", footprint_bytes=footprint)
        return Full(footprint, occupied, limit)

    def _note_waiting(self, key: object, *, fallback: bool = False) -> None:
        """The oldest refused request keeps its place: a file that only fits when the pod is alone would otherwise starve
        behind another caller's steady stream. A request is known by the key its caller sent, else by what it asks for.
        A place earned by a refused fallback is kept through the request's next initial admission (it is the fallback
        that needs the room), until the fallback starts or the request stays away."""
        now = self._clock()
        held = self._waiting
        if held is None or now - held[2] > WAITER_FORGET_SECONDS:
            self._waiting = (key, now, now, fallback)
        elif held[0] == key:
            self._waiting = (key, held[1], now, held[3] or fallback)

    def _waiting_done(self, key: object, *, force: bool = False) -> None:
        held = self._waiting
        if held is not None and held[0] == key and (force or not held[3]):
            self._waiting = None

    def _must_make_way(self, key: object) -> bool:
        """A newcomer that is not the waiter is refused once the waiter has waited a minute and is still coming back. After
        ten minutes the place is given up (and earned again by whoever is refused next), so a waiter that never gets in
        cannot hold everyone back."""
        held = self._waiting
        if held is None or held[0] == key:
            return False
        now = self._clock()
        if now - held[2] > WAITER_FORGET_SECONDS or now - held[1] > WAITER_MAX_SECONDS:
            self._waiting = None
            return False
        return now - held[1] >= WAITER_AFTER_SECONDS

    async def price_text_route(
        self, ticket: Ticket, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None,
    ) -> Full | NeverFits | None:
        """A PDF admitted on its OCR look (unmeasured) runs its text route after all. That route's price is decided
        again, measured when ``Footprint.measured`` says so, with this ticket's bytes given up first: a pod that could
        not hold the file on that route refuses it as ``admit`` would have. Admitted, the ticket keeps the bytes; refused,
        it holds none.

        The bytes stay on the ledger until the answer is known (as ``extend`` keeps them): only this decision leaves them
        out. Given up first, a decision for another parse already waiting on the lock would see them gone and admit
        beside them, then this one would take them back: two parses on a pod that holds one."""
        if self.mode is not Mode.ENFORCE or not self._footprint.measured(reader, size_bytes, pages, pdf_route):
            return None
        async with self._admit_lock:
            with self._lock:
                if ticket._released:
                    return None
                held = ticket.nbytes
            decision = await self._decide(held, measured=True, key=ticket.key, own=ticket)
            if isinstance(decision, Ticket):
                return None
            with self._lock:
                if not ticket._released:
                    self._tickets = max(0, self._tickets - ticket.nbytes)
                    ticket.nbytes = 0
                    self._generation += 1
        self.refused["full" if isinstance(decision, Full) else "never_fits"] += 1
        return decision

    def _issue(self, footprint: int, key: object = None, own: Ticket | None = None) -> Ticket:
        self._busy_since = None  # a conversion that began after our own parse did is not the one that has run for ten minutes
        if own is not None:
            return own  # its bytes are on the ledger already
        with self._lock:
            self._tickets += footprint
        return Ticket(self, footprint, key)

    async def extend_unguarded(self, parse: UnguardedParse, extra_bytes: int) -> Full | FallbackDeclined | None:
        """The same for a parse that holds no ticket (a Markdown conversion that starts the recycled worker)."""
        if parse._done:
            return None  # the parse has ended: nothing would give these bytes back
        if parse.ticket is None:
            parse.ticket = Ticket(self, 0)
        return await self.extend(parse.ticket, extra_bytes, own_unguarded=True)

    async def extend(self, ticket: Ticket, extra_bytes: int, *, own_unguarded: bool = False) -> Full | FallbackDeclined | None:
        """Add *extra_bytes* to a held ticket when the pod can hold them above what it holds now: None, or the refusal
        (``Full``: another parse runs, waiting may help) or ``FallbackDeclined`` (this parse is alone and there is no room:
        waiting frees nothing). The occupied figure is ``admit``'s, less this ticket's own share."""
        if self.mode is not Mode.ENFORCE or extra_bytes <= 0:
            return None
        async with self._admit_lock:
            with self._lock:
                if ticket._released:
                    return None  # nothing holds these bytes any more: they would never be given back
            reading = await self._read()
            if reading is None:
                return None
            docling_busy = (await self._docling_view()).busy  # read now: the conversion this ticket paid for has just ended
            reclaimed = False
            for attempt in (0, 1):
                headroom = self._headroom(reading.limit_bytes)
                with self._lock:
                    others = self._tickets - ticket.nbytes
                    alone = others <= 0 and self._unguarded - (1 if own_unguarded else 0) <= 0 and not docling_busy
                    generation = self._generation
                settled = self._settled
                fresh = settled is not None and settled[2] == generation and self._clock() - settled[1] < SETTLED_MAX_AGE_SECONDS
                host_short = reading.used_bytes - reading.own
                occupied = (
                    max(reading.used_bytes, settled[0] + others + host_short) if fresh and settled is not None
                    else reading.used_bytes + others
                )
                if attempt == 1 and alone:
                    headroom = self._idle_headroom(reading.limit_bytes)
                if occupied + extra_bytes + headroom <= reading.limit_bytes:
                    with self._lock:
                        if ticket._released:
                            return None
                        self._tickets += extra_bytes
                        ticket.nbytes += extra_bytes
                    self._waiting_done(ticket.key, force=True)
                    return None
                if attempt == 0:
                    if not await self._reclaim():
                        break
                    reclaimed = True
                    again = await self._read()
                    if again is None:
                        return None
                    reading = again
            if (
                alone and reclaimed and host_short > 0
                and occupied - host_short + extra_bytes + self._idle_headroom(reading.limit_bytes) <= reading.limit_bytes
            ):
                # Only the host's shortfall stands in the way: waiting for the host may help, so this is Full (the route answers
                # a retryable 429), not FallbackDeclined, which lets the parse run anyway. No waiting place (see _decide).
                self.refused["full"] += 1
                return Full(extra_bytes, reading.used_bytes, reading.limit_bytes)
            if alone and reclaimed:  # a reclaim still running may free the room: Full (wait), not "waiting frees nothing"
                # The parse runs anyway (waiting frees nothing), so the ledger carries it: a second parse is refused beside it.
                with self._lock:
                    if ticket._released:
                        return None
                    self._tickets += extra_bytes
                    ticket.nbytes += extra_bytes
                self._waiting_done(ticket.key, force=True)
                self.refused["fallback_declined"] += 1
                return FallbackDeclined()
            if ticket.key is not None:
                self._note_waiting(ticket.key, fallback=True)
            self.refused["full"] += 1
            return Full(extra_bytes, reading.used_bytes, reading.limit_bytes)

    def stats(self) -> dict[str, object]:
        with self._lock:
            tickets, unguarded = self._tickets, self._unguarded
        limit = self.last["limit_bytes"]
        return {
            "mode": self.mode.value,
            "limit_bytes": limit,
            "used_bytes": self.last["used_bytes"],
            "settled_bytes": self._settled[0] if self._settled else None,
            "floor_bytes": self._floor_seen,
            "in_flight_bytes": tickets,
            "unguarded_in_flight": unguarded,
            "headroom_bytes": self._headroom(limit) if limit else None,
            "refused": dict(self.refused),
            "admitted_alone": dict(self.admitted_alone),
            "docling_models_unreported": self.docling_models_unreported,
            "would_refuse": dict(self.would_refuse),
            "undersized": self.undersized,
            "persistently_full": self.persistently_full,
            "docling_stuck": self.docling_stuck,
            "blind": self._blind,
            "documented_minimum_limit_bytes": documented_minimum_limit_bytes(self._fraction, self._floor),
        }
