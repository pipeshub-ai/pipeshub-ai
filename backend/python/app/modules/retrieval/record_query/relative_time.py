"""Date bounds relative to the asker's ``now``: ``now``, ``today``, and either with an offset (``now-24h``, ``today-1d``,
``today+2w``).

``now`` is an instant. ``today`` is the asker's calendar date. Against a date-only value (a due date, stored as its
UTC midnight) it is that date, compared as a written date is; against a time (created, updated) it is the asker's
local day: as ``from`` its first millisecond, as ``to`` its last. "Past due" is ``{"field": "due", "to": "today-1d"}``:
due on a day before today.

One anchor per query: every relative bound of a query reads the same ``now``, so two conditions never disagree on it.
The anchor is the request's own time when it carries one, else ``app.utils.clock.now_ms()``.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.utils.clock import now_ms

_RELATIVE = re.compile(r"^(now|today)(?:([+-])(\d{1,5})([hdw]))?$")
_UNIT_MS = {"h": 3_600_000, "d": 86_400_000, "w": 7 * 86_400_000}
_UTC = ZoneInfo("UTC")


class RelativeDateError(ValueError):
    pass


def is_relative(bound: object) -> bool:
    return isinstance(bound, str) and _RELATIVE.match(_compact(bound)) is not None


def _compact(text: str) -> str:
    return "".join(text.lower().split())


@dataclass(frozen=True)
class TimeAnchor:
    """The ``now`` and time zone a query's relative bounds are read at."""

    now_ms: int
    tz: dt.tzinfo = _UTC

    @classmethod
    def current(cls, *, current_time: str | None = None, timezone: str | None = None) -> TimeAnchor:
        """The request's ``current_time`` (ISO 8601 with an offset) when it parses, else the product clock; the zone named
        by ``timezone`` when known, else the offset ``current_time`` carries, else UTC."""
        tz: dt.tzinfo = _UTC
        if timezone:
            try:
                tz = ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError):
                tz = _UTC
        stamp = now_ms()
        if current_time:
            try:
                parsed = dt.datetime.fromisoformat(current_time.strip().replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None:
                stamp = int(parsed.timestamp() * 1000)
                if not timezone:
                    tz = parsed.tzinfo
        return cls(stamp, tz)

    @staticmethod
    def _parts(bound: str) -> tuple[str, int, str | None]:
        found = _RELATIVE.match(_compact(bound))
        if found is None:
            raise RelativeDateError(f"{bound!r} is not now or today with an offset such as now-24h or today-7d")
        base, sign, amount, unit = found.groups()
        offset = int(amount) * _UNIT_MS[unit] * (-1 if sign == "-" else 1) if amount else 0
        if base == "today" and unit == "h":
            raise RelativeDateError("today moves by days or weeks (today-1d); now moves by hours (now-24h)")
        return base, offset, unit

    def today(self) -> dt.date:
        """The asker's calendar date at ``now``."""
        return dt.datetime.fromtimestamp(self.now_ms / 1000, tz=self.tz).date()

    def day(self, bound: str) -> dt.date | None:
        """The calendar date a ``today`` bound names in the asker's zone; None for a ``now`` bound, which is an instant.

        A date-only value (a due date) is a calendar date, stored as that date's UTC midnight: it is compared with this
        date, never with the asker's local day as instants, which would move it a day for anyone west of UTC.
        """
        base, offset, _ = self._parts(bound)
        return None if base == "now" else self.today() + dt.timedelta(milliseconds=offset)

    def resolve(self, bound: str, *, end: bool) -> int:
        """Epoch ms of a relative bound; ``end`` reads a ``today`` bound as the last millisecond of its day."""
        base, offset, _ = self._parts(bound)
        if base == "now":
            return self.now_ms + offset
        local = self.today() + dt.timedelta(milliseconds=offset)
        start = dt.datetime.combine(local, dt.time(), tzinfo=self.tz)
        if not end:
            return int(start.timestamp() * 1000)
        following = dt.datetime.combine(local + dt.timedelta(days=1), dt.time(), tzinfo=self.tz)
        return int(following.timestamp() * 1000) - 1


__all__ = ["RelativeDateError", "TimeAnchor", "is_relative"]
