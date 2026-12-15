"""Memory that admitted records have not yet shown in the cgroup's reading, behind one small interface.

The policy sees the cgroup's working set. A record admitted a moment ago has allocated only part of what it will hold, so a
pool that admits from the reading alone spends memory the records already admitted are about to take, and memory another
process of the cgroup freed and may take back. The ledger keeps one reservation per admitted record and the gate asks it
before it lets one more in. It is the single source of "admitted but not yet visible" memory: the record tick reads the same
figure (``outstanding_bytes``) instead of estimating it again.

* ``reserve`` / ``settle`` are called by the gate (the one place that admits and releases); nothing else writes.
* A reservation is ``declared size x ratio`` of its pool. It decays linearly with the record's age over the landing horizon. The
  horizon is ``LEAD_FACTOR x lead`` (clamped), ``lead`` read per pool from a ``RecordLeadMeter`` fed by ``Permit.land()`` (the first
  embedding batch; memory keeps arriving after it, hence the factor), and it follows the memory when the lead time is wrong about
  it: twice the age of the youngest record that should have landed by now, while memory rises that the records still inside their
  horizon cannot explain; twice the age of the oldest record, while memory rises and nothing was admitted in the interval. Memory
  is counted once: what has landed is in the reading.
* ``observe`` takes each reading of the cgroup. The ratio is learned from it (``memory_ratio.observed_ratio`` and a
  ``RatioTracker``): the first cohort is sized from how fast memory is still rising, later records from what has landed.
* ``admits`` is the admission rule: a record is let in while resident + outstanding + its reservation stays under ``LINE`` of the
  memory limit of the cgroup, raw (a baseline credited to growth is memory the cgroup really holds); the room is shared between the
  workers, and this worker's own outstanding records are charged against its share in full. The gate never refuses below its pool's
  pressure floor.
* Memory another process freed (a fall of the reading no release of this process explains) is held for ``RELIEF_HOLD_SECONDS``
  as if still in use, and taken off the base (what the cgroup holds without this process's records). As it comes back the hold is dropped,
  and the part of the rise this process's own records cannot explain goes back on the base.

Admission is check-then-reserve under the gate's own event loop, so on one loop two records cannot both pass for the same room; gates on different
loops can each pass before either reserves, which over-admits by at most one record per extra gate.

``PRIOR_COMMITTED_RATIO``, ``RELIEF_HOLD_SECONDS``, ``LINE`` and ``LEDGER_LEAD_PRIOR_S`` were chosen on generated worlds
(``tests/unit/services/resource_governor/committed_sim.py``), not measured on a live stack: the hold is as long as the longest
retake those worlds draw. They are named constants so a measurement can replace them.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from app.services.resource_governor.memory_ratio import RatioTracker, observed_ratio
from app.services.resource_governor.models import Pool, ResourceSnapshot
from app.services.resource_governor.signals import RecordLeadMeter

GIB = 1024 ** 3
#: Share of the cgroup's memory limit the committed memory may reach before the gate refuses a record.
LINE = 0.90
#: What a reservation is, as a multiple of the pool's declared working set, until a record has been sized.
PRIOR_COMMITTED_RATIO = 3.0
MIN_COMMITTED_RATIO = 1.0
#: Memory a process keeps after its records finish must not teach the ledger a larger size.
MAX_COMMITTED_RATIO = 8.0
#: The lead time assumed until ``LEAD_MIN_SAMPLES`` records have landed (the process meter assumes 30 s; the ledger is the safer side).
LEDGER_LEAD_PRIOR_S = 45.0
#: Memory keeps arriving after the first embedding batch, so the landing horizon is this multiple of the lead time ...
LEAD_FACTOR = 2.0
#: ... within these bounds.
HORIZON_MIN_SECONDS = 10.0
HORIZON_MAX_SECONDS = 240.0
#: Memory others freed is held this long (the longest retake of the generated worlds).
RELIEF_HOLD_SECONDS = 60.0
#: A fall of the reading smaller than this share of the limit is noise, not another process letting go.
RELIEF_MIN_FRACTION = 0.02
#: After a record released its permit, its memory may still be on its way out of the reading for this many readings. A release while
#: that window is open, or in the reading that closes it, does not open another: at least one reading in every RELEASE_SETTLE_READINGS + 1
#: may raise the ratio, so a pool that releases a record every sample still learns a higher cost.
RELEASE_SETTLE_READINGS = 3
#: Own releases are netted out of a fall for this many readings.
RELEASE_NET_READINGS = 6
MAX_RELEASED_KEPT = 4096  # released records kept for a fall to excuse, whatever the readings (a probe that stays blind never prunes them)
#: Memory that moves less than this share of the limit between two readings has stopped moving.
FLAT_FRACTION = 0.0025
#: A record still rising is taken to end at this multiple of what its rate gives over its age (it has as long to go as it has been going).
LINDY_FACTOR = 2.0
#: Memory still rising is carried on for this share of the records' mean age, at most this many seconds.
EXTENSION_SHARE = 0.5
EXTENSION_MAX_SECONDS = 60.0
#: A permit never released (a leak elsewhere) stops being tracked after this. It must exceed the longest time a record may hold its permit
#: (the largest record processing budget, 5400 s for a PDF): a live record's release is what explains the fall of its memory.
LEAK_SECONDS = 10800.0


@runtime_checkable
class CommittedMemory(Protocol):
    """What the gate and the controller need of a ledger of admitted-but-not-visible memory."""

    def reserve(self, pool: Pool, key: int, now: float) -> None:
        """A record was admitted to *pool*; *key* is its permit's id."""

    def settle(self, pool: Pool, key: int, now: float, *, released: bool = False) -> None:
        """The record landed (``released`` False) or finished and gave its permit back; idempotent."""

    def observe(self, snapshot: ResourceSnapshot, now: float) -> None:
        """A reading of the cgroup."""

    def reserves(self, pool: Pool) -> bool:
        """Whether an admission to *pool* reserves memory (its release must then name the permit)."""

    def admits(self, pool: Pool, now: float) -> bool:
        """Whether one more record of *pool* keeps resident plus outstanding plus its own reservation under ``LINE``."""

    def outstanding_bytes(self, now: float | None = None, *, ratio: float | None = None) -> int:
        """Bytes the records admitted and not yet landed are still expected to add to the reading (this worker's, without the relief hold).

        ``ratio``: price each record at this multiple of its declared size instead of the ledger's own, when that is lower: a reader
        that sizes records by its own learned ratio counts the same records, and how far they have landed, in its own units."""


class NoCommittedMemory:
    """The ledger that reserves nothing."""

    def reserve(self, pool: Pool, key: int, now: float) -> None:
        return None

    def settle(self, pool: Pool, key: int, now: float, *, released: bool = False) -> None:
        return None

    def observe(self, snapshot: ResourceSnapshot, now: float) -> None:
        return None

    def reserves(self, pool: Pool) -> bool:
        return False

    def admits(self, pool: Pool, now: float) -> bool:
        return True

    def outstanding_bytes(self, now: float | None = None, *, ratio: float | None = None) -> int:
        return 0


@dataclass(slots=True)
class _Released:
    """A record that gave its permit back, while its memory may still be leaving the reading."""

    at: int  # the reading number it was released at
    excuse: float  # bytes of a fall it still explains: priced at least at the ratio, so a ratio not yet learned up excuses enough
    in_reading: float  # bytes of it the reading may still hold: what the records were seen to hold, never the ratio's premium
    seen: bool = True  # False: admitted after the last reading, so no reading has held it yet; the next reading says how much of it was there


@dataclass(slots=True)
class _Open:
    admitted_at: float
    declared_gb: float
    pool: Pool
    landed: bool = False


class ReservationLedger:
    """The default ledger (see the module docstring)."""

    def __init__(self, declared_gb: dict[Pool, float], worker_count: int = 1) -> None:
        self._declared_gb = dict(declared_gb)
        self._workers = max(1, worker_count)
        self._lock = threading.Lock()
        self._ratio = RatioTracker(PRIOR_COMMITTED_RATIO, low=MIN_COMMITTED_RATIO, high=MAX_COMMITTED_RATIO)
        self._leads = {pool: RecordLeadMeter(prior_s=LEDGER_LEAD_PRIOR_S) for pool in self._declared_gb}
        self._open: dict[tuple[Pool, int], _Open] = {}
        self._now = 0.0
        self._read_at = 0.0  # the time of the reading ``_room`` comes from
        self._room: float | None = None  # bytes under LINE at that reading (None: no reading yet, so no refusal; a blind reading keeps the last one)
        self._last: int | None = None
        self._base: int | None = None  # what the cgroup held without this process's records, as far as known
        self._holds: list[tuple[float, int]] = []  # (seen_at, bytes freed by others)
        self._settling = 0
        self._settled_through = 0  # the reading that closed the last settle window: a release before the next one opens none
        self._released: list[_Released] = []  # a fall excuses each released byte once
        self._readings = 0
        self._holding = 0.0  # what the records held per declared byte at the last reading (the ratio's units): a release takes at least that
        self._turned = 0  # records released since the ratio was last read
        self._sized = False  # a reading has seen the first cohort's memory stop moving
        self._extra = 0.0  # bytes memory is still expected to rise by, from its rate at the last reading
        self._extra_gb = 0.0  # declared size of the records that reading saw: the rise is theirs, and leaves with them
        self._rising_age = 0.0  # age of the youngest overdue record when the last reading saw memory rising that the younger records cannot explain (0: none)
        self._ever_reserved = False
        self._saved_horizons: dict[Pool, float] = self._horizons()  # the landing horizons as of the last reading (``_outstanding`` decays against them)

    @property
    def ratio(self) -> float:
        with self._lock:
            return self._ratio.value

    # -- the gate ---------------------------------------------------------------------------------------------------------
    def reserve(self, pool: Pool, key: int, now: float) -> None:
        if self._declared_gb.get(pool, 0.0) <= 0:
            return
        with self._lock:
            self._now = now
            self._open[(pool, key)] = _Open(now, self._declared_gb[pool], pool)
            self._ever_reserved = True

    def settle(self, pool: Pool, key: int, now: float, *, released: bool = False) -> None:
        with self._lock:
            self._now = now
            held = self._open.get((pool, key))
            if held is None:
                return
            if released:
                del self._open[(pool, key)]
                if self._settling == 0 and self._readings > self._settled_through:
                    self._settling = RELEASE_SETTLE_READINGS
                # A ratio not yet learned up to what the records hold would excuse too little of the fall, and the rest would be held as
                # others' memory and taken off the base. Before the first reading there is no fall to excuse (the reading will already be without
                # this record), and readings that stay blind never prune the list, so it is capped: a gap drops its oldest entries.
                if self._readings > 0:
                    # A record admitted after the last reading has not been in any reading: it excuses a fall only for the part of it the
                    # next reading shows rising (``_confirm_releases``), or it would absorb an unrelated fall.
                    self._released.append(_Released(
                        self._readings, max(self._ratio.value, self._holding) * held.declared_gb * GIB, self._holding * held.declared_gb * GIB,
                        seen=held.admitted_at < self._read_at,
                    ))
                    del self._released[:-MAX_RELEASED_KEPT]
                self._turned += 1
            elif not held.landed:
                held.landed = True
                self._leads[pool].observe(max(0.0, now - held.admitted_at))

    def reserves(self, pool: Pool) -> bool:
        return self._declared_gb.get(pool, 0.0) > 0

    def admits(self, pool: Pool, now: float) -> bool:
        declared = self._declared_gb.get(pool, 0.0)
        if declared <= 0:
            return True
        with self._lock:
            self._now = now
            room = self._room
            if room is None:
                return True
            # This worker's share of the room, against everything this worker has admitted and not yet landed (all of it, not a share of it).
            share = (room - self._holds_bytes(now)) / self._workers
            return share - self._outstanding() >= declared * self._ratio.value * GIB

    def outstanding_bytes(self, now: float | None = None, *, ratio: float | None = None) -> int:
        with self._lock:
            return int(self._outstanding(ratio))

    # -- readings ---------------------------------------------------------------------------------------------------------
    def observe(self, snapshot: ResourceSnapshot, now: float) -> None:
        with self._lock:
            readings = self._readings
            self._observe(snapshot, now)
            if self._readings != readings:
                # Saved with the time the room was read at: a lead sample that lands later (``settle``) applies from the next reading, so it
                # cannot shorten the horizon an older open record is charged over and open room the reading has not.
                self._saved_horizons = self._horizons()

    def _observe(self, snapshot: ResourceSnapshot, now: float) -> None:
        raw = snapshot.mem_working_set_raw_bytes if snapshot.mem_working_set_raw_bytes is not None else snapshot.mem_working_set_bytes
        limit = snapshot.mem_limit_bytes
        before, self._now = self._read_at, now
        # What this process's records could still add since the last reading (the cgroup's, every worker's): a rise up to it may be theirs.
        ours_due = self._outstanding() * self._workers if self._room is not None else 0.0
        if raw is None or not limit:
            # A reading without a working set (the probe could not read it) says nothing: the last room stays, with the time it was read at,
            # so a pool whose limit has risen is not opened wide by a blind reading. Before the first reading there is no room (nothing refused).
            return
        # A record whose permit was never given back is dropped once a reading is there to confirm it (a blind reading keeps every
        # open record: the room it is charged against has not moved).
        for key in [k for k, v in self._open.items() if now - v.admitted_at >= LEAK_SECONDS]:
            del self._open[key]
        self._holds = [(t, b) for t, b in self._holds if now - t < RELIEF_HOLD_SECONDS]  # observation-side expiry: admits() only reads
        self._read_at = now
        # The line is a share of the cgroup's raw limit: a baseline credited to growth (``mem_pressure``) is memory the cgroup really holds.
        self._room = LINE * limit - raw
        previous, self._last = self._last, raw
        settling, self._settling = self._settling > 0, max(0, self._settling - 1)
        self._readings += 1
        if settling and self._settling == 0:
            self._settled_through = self._readings
        self._confirm_releases(raw - previous if previous is not None else 0)
        if previous is not None and limit and self._ever_reserved:
            returned = self._take_back(raw - previous)
            if self._base is not None:
                # The fall was taken off the base. Of what came back, only the part this process's own records cannot explain goes back on
                # it. The rest stays off it for as long as a record is open: the reading does not say whose it is, and time alone (the
                # reservations decaying to nothing) is no evidence that it was not theirs. The learned ratio errs high meanwhile; the base is
                # reset when no record is open.
                self._base += int(min(returned, max(0.0, raw - previous - ours_due)))
            self._released = [e for e in self._released if self._readings - e.at <= RELEASE_NET_READINGS]
            # The fall is first the memory this process released (each released byte excuses a fall once, whatever the readings it
            # drains over): the bytes the reading still held of it, then what its excuse has above them; only what is left of it was
            # freed by someone else.
            fall = self._net_releases(previous - raw)
            if fall >= RELIEF_MIN_FRACTION * limit:
                self._holds.append((now, int(fall)))
                if self._base is not None:
                    self._base -= int(fall)
        live = list(self._open.values())
        # Memory still rising beyond what the records still inside their lead-time horizon can explain (each at most its own
        # reservation, spread over its horizon) comes from records that should have landed by now: they are still landing, however early they said
        # ``land()``. The horizon then follows the youngest of them (it has as long to go as it has been going).
        base = {pool: self._base_horizon(pool) for pool in self._leads}
        overdue = [v for v in live if now - v.admitted_at >= base[v.pool] and v.admitted_at <= before]
        span = now - before
        explained = sum(
            self._ratio.value * v.declared_gb * min(1.0, span / base[v.pool]) for v in live if now - v.admitted_at < base[v.pool]
        ) * GIB
        rising = (
            previous is not None and bool(limit) and bool(overdue) and now > before
            and (raw - previous) / self._workers - explained > FLAT_FRACTION * limit
        )
        by_overdue = min(now - v.admitted_at for v in overdue) if rising else 0.0
        # And, with nothing admitted since the previous reading, whatever rise there is belongs to the records there are: the oldest
        # of them has been rising that long.
        alone = (
            previous is not None and bool(limit) and bool(live) and now > before and all(v.admitted_at <= before for v in live)
            and raw - previous > FLAT_FRACTION * limit
        )
        self._rising_age = max(by_overdue, max(now - v.admitted_at for v in live) if alone else 0.0)
        self._extra, self._extra_gb = 0.0, sum(v.declared_gb for v in live)
        if previous is not None and live and now > before and raw > previous:
            mean_age = sum(now - v.admitted_at for v in live) / len(live)
            # This worker's share of the cgroup's rise: its outstanding is charged against its share of the room.
            self._extra = (raw - previous) / self._workers / (now - before) * min(EXTENSION_MAX_SECONDS, EXTENSION_SHARE * mean_age)
        declared = sum(v.declared_gb for v in live)
        if declared <= 0:
            self._base = raw  # nothing of ours is in the reading: all of it is the others'
            self._holding = 0.0
            return
        if self._base is None:
            self._base = max(0, raw - int(declared * GIB))
            return
        self._holding = self._open_bytes(raw) / GIB / declared
        if raw <= self._base:
            return
        self._learn(raw, previous, before, now, live, declared, settling=settling, limit=limit)

    def _confirm_releases(self, rise: float) -> None:
        """The first reading after the release of a record admitted since the one before: it excuses a fall, and counts as still in the
        reading, only for what that reading shows rising (at most its excuse, shared between such records); a fall or a flat reading
        leaves it nothing, so an unrelated drop is not absorbed by a record the readings never saw."""
        left = max(0.0, rise)
        for e in self._released:
            if e.seen:
                continue
            e.seen = True
            shown = min(e.excuse, left)
            left -= shown
            e.in_reading = e.in_reading * shown / e.excuse if e.excuse > 0 else 0.0
            e.excuse = shown

    def _net_releases(self, fall: float) -> float:
        """Nets a fall of the reading against this process's releases and returns what is left of it."""
        for still_in_reading in (True, False):
            for entry in self._released:
                if not entry.seen:
                    continue
                take = min(entry.in_reading if still_in_reading else entry.excuse, max(0.0, fall))
                entry.excuse -= take
                entry.in_reading = min(max(0.0, entry.in_reading - take), entry.excuse)
                fall -= take
        return fall

    def _open_bytes(self, raw: int) -> float:
        """This worker's share of the reading above the base, less the bytes of its released records that may still be in it (what they
        were seen to hold, less what has fallen since, while their settle window is open): what the open records hold. A released record
        has left the open set, so its bytes counted here would price the open records, and the next release's credit, above what they
        hold; its fall excuse is not subtracted, since the part of it above what it held was never in the reading."""
        draining = sum(e.in_reading for e in self._released if e.seen and self._readings - e.at <= RELEASE_SETTLE_READINGS)
        return max(0.0, (raw - (self._base or 0)) / self._workers - draining)

    def _take_back(self, rise: int) -> int:
        """Memory is back: what came back is in the reading again, so it is no longer held a second time. Returns the bytes taken back."""
        taken = 0
        while rise > 0 and self._holds:
            seen_at, held = self._holds[0]
            if held <= rise:
                rise -= held
                taken += held
                self._holds.pop(0)
            else:
                self._holds[0] = (seen_at, held - rise)
                taken += rise
                rise = 0
        return taken

    def _horizons(self) -> dict[Pool, float]:
        """The landing horizon of every pool, read once (each reading sorts the lead meter's samples)."""
        return {pool: self._horizon(pool) for pool in self._leads}

    def _base_horizon(self, pool: Pool) -> float:
        """Twice the lead time of the pool: the lead time is the first embedding batch, not the landing."""
        return min(HORIZON_MAX_SECONDS, max(HORIZON_MIN_SECONDS, LEAD_FACTOR * self._leads[pool].snapshot().seconds))

    def _horizon(self, pool: Pool) -> float:
        """How long a record of *pool* takes to land: the base horizon, or, while memory is still rising that the younger records cannot
        explain, twice the age of the youngest record that should have landed by now (it has as long to go as it has been going)."""
        return min(HORIZON_MAX_SECONDS, max(self._base_horizon(pool), LINDY_FACTOR * self._rising_age))

    def _learn(self, raw: int, previous: int | None, before: float, now: float, live: list[_Open], declared: float, *, settling: bool, limit: int | None) -> None:
        workers = self._workers
        above = self._open_bytes(raw) / GIB
        if not self._sized and previous is not None and limit and now > before:
            # The first cohort: until a reading has seen its memory stop rising nothing has been sized. A record still rising is
            # taken to end at LINDY_FACTOR x what its rate gives over its age.
            oldest = max(now - v.admitted_at for v in live)
            if raw - previous > FLAT_FRACTION * limit:
                if oldest <= HORIZON_MAX_SECONDS and not settling:
                    self._ratio.raise_to(LINDY_FACTOR * (raw - previous) / (now - before) / GIB / workers / declared * oldest)
                elif oldest > HORIZON_MAX_SECONDS:
                    self._sized = True
            elif (
                abs(raw - previous) <= FLAT_FRACTION * limit and any(v.admitted_at <= before for v in live)
                and oldest >= max(self._base_horizon(v.pool) for v in live)
            ):
                # Flat for a whole interval, and the oldest record has had the whole lead-time horizon: a record still far from landed rises
                # by less than the tolerance in one interval, which is not a record that has stopped.
                self._sized = True
                if not settling:
                    # A flat reading may be a rise cancelled by memory another process let go, so it can raise the ratio and lower it
                    # only half-way; it never sets it.
                    seen = above / declared
                    self._ratio.raise_to(seen)
                    self._ratio.lower_towards(seen)
                return
        base = {pool: self._base_horizon(pool) for pool in self._leads}  # the learner's "young" is the lead-time horizon, whatever the reservations do
        young = sum(v.declared_gb for v in live if now - v.admitted_at < base[v.pool])
        if young >= declared:
            # Nothing has had the time to land. If the pool turned over twice meanwhile, what the records hold between them is what a
            # record costs while it is here, which can only lower the ratio.
            if self._turned >= 2 * len(live):
                self._ratio.lower_towards(max(MIN_COMMITTED_RATIO, above / declared))
                self._turned = 0
            return
        self._turned = 0
        # A record inside its lead-time horizon holds anything from its declared size to its full cost, so a reading gives a band, not a
        # figure. Leaving out only the records admitted since the last reading (``observed_ratio``'s own unlanded, as the record tick passes
        # them) reads part-landed records as landed and errs low; leaving out every record inside the horizon reads a replacement that has
        # already landed as 1x and errs high. The ratio is raised only to the low end and lowered only towards the high end.
        low = observed_ratio(above, declared, sum(v.declared_gb for v in live if v.admitted_at > before))
        if low >= self._ratio.value:
            if not settling:
                self._ratio.raise_to(low)
        elif young <= 0.3 * declared:
            self._ratio.lower_towards(observed_ratio(above, declared, young))

    # -- figures ----------------------------------------------------------------------------------------------------------
    def _outstanding(self, ratio: float | None = None) -> float:
        """Reservations at the time of the reading the room comes from; a record admitted after it counts whole."""
        own = self._ratio.value
        ratio = own if ratio is None else min(own, max(MIN_COMMITTED_RATIO, ratio))
        ref, before, fresh, held_gb, horizons = self._read_at, 0.0, 0.0, 0.0, self._saved_horizons
        for v in self._open.values():
            if v.admitted_at >= ref:
                fresh += ratio * v.declared_gb
            else:
                held_gb += v.declared_gb
                before += ratio * v.declared_gb * max(0.0, 1.0 - (ref - v.admitted_at) / horizons[v.pool])
        # The carried-on rise is the records' that reading saw: a released record's share leaves with it instead of still arriving.
        still_held = min(1.0, held_gb / self._extra_gb) if self._extra_gb > 0 else 0.0
        return max(before * GIB, self._extra * still_held * ratio / own) + fresh * GIB

    def _holds_bytes(self, now: float) -> int:
        """The bytes held as freed by others at *now*: read-only, so an admission check cannot change what a reading restores."""
        return sum(b for t, b in self._holds if now - t < RELIEF_HOLD_SECONDS)


def committed_declared_gb() -> dict[Pool, float]:
    from app.services.resource_governor.policy import (
        INDEX_HEAVY_WORKING_SET_GB,
        INDEX_LIGHT_WORKING_SET_GB,
    )

    return {Pool.INDEX_HEAVY: INDEX_HEAVY_WORKING_SET_GB, Pool.INDEX_LIGHT: INDEX_LIGHT_WORKING_SET_GB}
