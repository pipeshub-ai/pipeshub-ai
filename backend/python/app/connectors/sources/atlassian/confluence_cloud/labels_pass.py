"""How fast the Confluence labels pass may read, and how long a whole pass is taking.

A label change moves no page version, so the connector reads every stored page's labels again in a pass that never ends
(``ConfluenceConnector._rotate_page_labels``). Over OAuth each request spends points of the app's hourly quota, shared by
every install of the app: ``OAuthPacer`` keeps the pass to half of it per UTC hour through the shared
``PointsLedger``. An API token has no points quota, only burst limits: ``ApiTokenPacer`` reads until Atlassian answers
429 or ``PAGE_LABELS_API_TOKEN_BUDGET_S`` of the sync has gone, and the pass goes on at the next sync.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.sources.atlassian.core.points_ledger import (
    DEFAULT_POINTS_PER_HOUR,
    HOUR_MS,
    PointsLedger,
    QuotaReading,
    ledger_key,
    utc_hour,
)
from app.models.page_labels import PAGE_LABELS_FRESH_MS
from app.utils import clock

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.config.configuration_service import ConfigurationService

# Items per request of the labels pass (metadata only).
PAGE_LABELS_ROTATION_LIMIT = 50
# The share of the app's hourly points the pass may take, so every other call of every install keeps the rest.
PAGE_LABELS_SHARE_OF_QUOTA = 0.5
# In the last minutes of a UTC hour, points nobody used are lost at the reset: the pass may then go past its share while
# the server says more than this share of the quota remains (and does not say it is near the limit).
PAGE_LABELS_IDLE_WINDOW_MS = 15 * 60 * 1000
PAGE_LABELS_IDLE_FLOOR = 0.2
# Points claimed from the shared ledger at a time, as a share of the hourly limit: a few ledger writes an hour.
PAGE_LABELS_CLAIM_SHARE = 0.02
# The labels of one item an expanded v1 listing returns when no limit is named (the connector's
# ``V1_EXPANSION_DEFAULT_LIMIT``); more than that is a cut list, not stored.
PAGE_LABELS_PER_ITEM_MAX = 25
# The most one request can cost (``listing_points``): 1, plus 1 for each item and each label object. No request goes
# until this much is held, so one answer never takes the pass past its share.
PAGE_LABELS_REQUEST_RESERVE = 1 + PAGE_LABELS_ROTATION_LIMIT * (1 + PAGE_LABELS_PER_ITEM_MAX)
DAY_MS = 24 * 60 * 60 * 1000
# Over an API token no quota bounds the pass, so it keeps to this much of each sync and goes on at the next one: a sync
# is never held up by more than this.
PAGE_LABELS_API_TOKEN_BUDGET_S = 10 * 60


def listing_points(items: list[Any]) -> int:
    """What Atlassian charges a listing request: 1, plus 1 for each content item and each label object it returns."""
    labels = 0
    for item in items:
        block = ((item.get("metadata") or {}).get("labels") if isinstance(item, dict) else None) or {}
        found = block.get("results") if isinstance(block, dict) else None
        labels += len(found) if isinstance(found, list) else 0
    return 1 + len(items) + labels


@dataclass
class PacerCounts:
    requests: int = 0
    points: int = 0


class OAuthPacer:
    """Paces the pass within its share of the app's hourly points, claimed from the shared ledger of the pool the
    server names (``ledger_key``) in chunks, so the ledger is written a few times an hour."""

    def __init__(self, config_service: ConfigurationService, client_id: str, site: str | None) -> None:
        self._config, self._client_id, self._site = config_service, client_id, site
        self.counts = PacerCounts()
        self.stopped = False
        self._reading: QuotaReading | None = None
        self._reading_hour: int | None = None
        # The hour the server last said less than 20% of the quota is left: kept apart from the policy reading, as the
        # burst headers can carry it on an answer that names no policy, and an empty reading must not move the pool.
        self._near_limit_hour: int | None = None
        self._held = 0
        self._held_hour: int | None = None
        self._held_in: PointsLedger | None = None

    def ledger(self) -> PointsLedger:
        return PointsLedger(self._config, ledger_key(self._client_id, self._site, self._reading))

    def _limit(self) -> int:
        limit = self._reading.limit if self._reading else None
        return limit if limit else DEFAULT_POINTS_PER_HOUR

    def _idle(self, now: int) -> bool:
        """The hour's last minutes, and the server's own last reading says the quota has room (never without one)."""
        r = self._reading
        if r is None or r.limit is None or self._near_limit_hour == utc_hour(now) or self._reading_hour != utc_hour(now):
            return False
        if now % HOUR_MS < HOUR_MS - PAGE_LABELS_IDLE_WINDOW_MS:
            return False
        # ``r`` is sent only once about 80% is used, so a policy with no ``r`` has more than 20% left.
        return r.remaining is None or r.remaining > r.limit * PAGE_LABELS_IDLE_FLOOR

    async def allow(self) -> bool:
        """Whether the next request may go: claims more of this hour when what is held would not cover it."""
        if self.stopped:
            return False
        now = clock.now_ms()
        hour = utc_hour(now)
        ledger = self.ledger()
        if self._held_hour != hour or (self._held_in is not None and self._held_in.key != ledger.key):
            # Held points belong to the hour and the pool they were claimed from: settled there, not carried over.
            await self._settle()
            self._held, self._held_hour, self._held_in = 0, hour, ledger
        if self._near_limit_hour == hour:
            # The server says less than 20% of the app's quota is left this hour: the rest is every other call's.
            self.stopped = True
            return False
        if self._held >= PAGE_LABELS_REQUEST_RESERVE:
            return True
        limit = self._limit()
        cap = limit if self._idle(now) else int(limit * PAGE_LABELS_SHARE_OF_QUOTA)
        want = max(int(limit * PAGE_LABELS_CLAIM_SHARE), PAGE_LABELS_REQUEST_RESERVE - self._held)
        self._held += await ledger.claim(want, cap, hour=hour)
        if self._held < PAGE_LABELS_REQUEST_RESERVE:
            self.stopped = True
        return not self.stopped

    def charge(self, status: int | None, headers: Mapping[str, str] | None, items: list[Any]) -> None:
        """Spend one answered request from what is held: the drop the server shows in ``r`` when two readings in one hour
        both carry it (at least the request's documented cost), else the documented cost of what it returned. A 429 stops the pass for this sync."""
        now = clock.now_ms()
        reading = QuotaReading.of(headers)
        cost = listing_points(items)
        before = self._reading
        if (before is not None and before.remaining is not None and reading.remaining is not None
                and self._reading_hour == utc_hour(now) and before.remaining >= reading.remaining):
            # Never below what this request itself cost: the drop also holds every other call of the app meanwhile.
            cost = max(before.remaining - reading.remaining, cost)
        if reading.limit is not None:
            self._reading, self._reading_hour = reading, utc_hour(now)
        if reading.near_limit:
            self._near_limit_hour = utc_hour(now)
        if self._held_hour == utc_hour(now):
            self._held -= cost
        self.counts.requests += 1
        self.counts.points += cost
        if status == 429:
            self.stopped = True

    async def _settle(self) -> None:
        """Give back what is held and unspent, or record what was spent past it, in the hour and pool it belongs to."""
        if self._held_in is None or self._held_hour is None or not self._held:
            self._held = 0
            return
        if self._held > 0:
            await self._held_in.give_back(self._held, hour=self._held_hour)
        else:
            await self._held_in.claim(-self._held, 1 << 62, hour=self._held_hour)
        self._held = 0

    async def close(self) -> None:
        await self._settle()


class ApiTokenPacer:
    """An API token is outside the points quota (Atlassian's burst limits pace each call), so no share applies: the
    pass reads until Atlassian answers 429 or ``PAGE_LABELS_API_TOKEN_BUDGET_S`` of this sync has gone. The client's
    policy waits out a 429's Retry-After for every other call of the connector, and the pass goes on at the next sync."""

    def __init__(self) -> None:
        self.counts = PacerCounts()
        self.stopped = False
        self._ends = clock.monotonic() + PAGE_LABELS_API_TOKEN_BUDGET_S

    async def allow(self) -> bool:
        if not self.stopped and clock.monotonic() >= self._ends:
            self.stopped = True
        return not self.stopped

    def charge(self, status: int | None, headers: Mapping[str, str] | None, items: list[Any]) -> None:
        self.counts.requests += 1
        self.counts.points += listing_points(items)
        if status == 429:
            self.stopped = True

    async def close(self) -> None:
        return None


@dataclass
class PassOutlook:
    """How the pass over every space and type stands, from each unit's stored progress (estimates, not counts)."""

    projected_days: float | None = None
    projection_floor: bool = False
    oldest_read_at: int | None = None
    never_read: bool = False
    pages: int = 0
    fresh_pages: int = 0
    units: list[str] = field(default_factory=list)

    @property
    def fresh_share(self) -> float | None:
        return self.fresh_pages / self.pages if self.pages else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class RotationUnit:
    """One (space, content type) of the labels pass, with its stored progress."""

    space_key: str
    record_type: str
    point: Mapping[str, Any]
    key: str = ""


def rotation_order(units: Iterable[RotationUnit]) -> list[RotationUnit]:
    """The order the pass visits its units: the one whose last whole pass began longest ago first (one with none before
    any), then by space and type. The connector reads in this order, and ``pass_outlook`` projects it."""
    return sorted(units, key=lambda u: (_int(u.point.get("lastPassStartedAt")) or 0, u.space_key, u.record_type))


def pass_outlook(units: Iterable[RotationUnit], now: int) -> PassOutlook:
    """How the pass stands, from each unit's progress (``passStartedAt``, ``passPages`` of the pass under way;
    ``lastPassStartedAt``, ``lastPassEndedAt``, ``lastPassPages`` of the last whole one).

    ``projected_days`` is the oldest a label list will be when the pass reads it again, which is what a reader sees. It
    plays the rotation out: the units in ``rotation_order``, one after another, each read by creation as its last pass
    was, with a clock ``t`` from now. A page not reached holds its last pass's read, spread evenly over that pass. The
    pass under way goes on at its own pace; every other unit is read at that pace too (at its own last pace when none is
    under way). So a unit's pages are read again from ``now + t``, and ``t`` then grows by the time its rest takes. A
    first pass with no size known counts as at least as long as it has run.

    A unit's rest is not known when it has no whole pass to size it (a first pass, or none begun) or its pass under way
    has read past its last size (the listing has not ended). It adds nothing to ``t``, so a unit behind it is projected
    at the least it will wait and ``projection_floor`` says ``projected_days`` is a floor; it becomes a count again once
    that unit finishes a pass. With no last pass, or no progress at all, some lists were never read (``never_read``);
    ``fresh_pages`` counts the pages read in the last ``PAGE_LABELS_FRESH_MS``."""
    outlook = PassOutlook()
    ordered = rotation_order(units)
    pace = next((per_page for u in ordered if (per_page := _own_pace(u.point, now)) is not None), None)
    t = 0.0
    rest_unknown = False
    for unit in ordered:
        point = unit.point
        started, done = _int(point.get("passStartedAt")), _int(point.get("passPages")) or 0
        last_start, last_end = _int(point.get("lastPassStartedAt")), _int(point.get("lastPassEndedAt"))
        n = _int(point.get("lastPassPages")) or 0
        q = (last_end - last_start) / n if last_start is not None and last_end is not None and n else 0.0
        age: float | None = None
        unknown_ahead = rest_unknown
        rest_unknown |= last_start is None or (started is not None and done >= n)
        if started is not None:
            elapsed = max(now - started, 0)
            outlook.fresh_pages += done if elapsed <= PAGE_LABELS_FRESH_MS else 0
            if last_start is None:
                age = t + elapsed
            else:
                per_page = _own_pace(point, now) or q
                m = min(done, n)
                if n > m:
                    # The first page not reached, and the last: the two ends of a straight line of ages.
                    first = now + t - last_start - m * q
                    last = first + (n - 1 - m) * (per_page - q)
                    age = max(first, last)
                t += max(n - m, 0) * per_page
        elif last_start is not None and n:
            per_page = pace if pace is not None else q
            age = now + t - last_start + max((n - 1) * (per_page - q), 0.0)
            t += n * per_page
        if last_start is not None:
            total = max(n, done)
            if now - last_start <= PAGE_LABELS_FRESH_MS:
                outlook.fresh_pages += max(total - done, 0) if started is not None else total
            outlook.oldest_read_at = last_start if outlook.oldest_read_at is None else min(outlook.oldest_read_at, last_start)
        else:
            outlook.never_read = True
        outlook.pages += max(n, done)
        if age is not None:
            outlook.projection_floor |= unknown_ahead
            days = age / DAY_MS
            outlook.projected_days = days if outlook.projected_days is None else max(outlook.projected_days, days)
    return outlook


def _own_pace(point: Mapping[str, Any], now: int) -> float | None:
    """The time a page takes in the pass under way, from how far it has got; None with none under way or no page read."""
    started, done = _int(point.get("passStartedAt")), _int(point.get("passPages")) or 0
    return max(now - started, 0) / done if started is not None and done else None
