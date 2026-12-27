"""The months of a line, and what a tile shows while its source is unsettled, each against a second reading of the rule written
here without looking at the reference's. The record query itself never gives a match and an unsettled source together in
these worlds, so its result is marked."""

from __future__ import annotations

import datetime as dt
import random
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from tests.unit.modules.dashboards import stand_in as s
from tests.unit.modules.dashboards import worlds
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.model import RecordQueryResult

ASKED = t.Request(w.ADMIN)
Dates = list[dt.date | None]


def _day(month: int) -> dt.date:
    return dt.date(month // 12, month % 12 + 1, 3)


def _by_hand(dates: Dates) -> tuple[t.Groups, int]:
    """The months of a line and the records before it: at most 20 months in a row, the last the latest that holds a record,
    the first no earlier than the earliest, a month without one 0."""
    held = Counter(d.year * 12 + d.month - 1 for d in dates if d)
    if not held:
        return (), 0
    first = max(min(held), max(held) - 19)
    names = {m: f"{m // 12:04}-{m % 12 + 1:02}" for m in range(first, max(held) + 1)}
    return (tuple((name, name, held[m]) for m, name in names.items()),
            sum(n for m, n in held.items() if m < first))


NAMED: dict[str, Dates] = {
    "20 months": [_day(24_000), _day(24_019)], "21 months": [_day(24_000), _day(24_020)], "one month": [_day(24_005)] * 3,
    "no date": [None, None], "nothing": [], "a new year": [dt.date(2025, 12, 31), dt.date(2026, 1, 1)],
    "one far ahead": [_day(24_300 - n) for n in range(5)] + [dt.date(2099, 12, 31)],
    "one far behind": [dt.date(1970, 1, 1)] + [_day(24_300)] * 4,
    "the 20th back holds one": [_day(24_000), _day(24_001), _day(24_020)],
}


def _drawn(how_many: int, seed: int = 5) -> list[Dates]:
    rng = random.Random(seed)
    spans = [(rng.randint(23_800, 24_500), rng.choice((1, 2, 5, 18, 19, 20, 21, 22, 40, 90))) for _ in range(how_many)]
    return [[None if rng.random() < 0.1 else _day(first + rng.randrange(span)) for _ in range(rng.randint(0, 12))]
            for first, span in spans]


def test_a_line_has_the_months_worked_out_by_hand() -> None:
    seen: Counter[str] = Counter()
    for dates in [*NAMED.values(), *_drawn(3_000)]:
        held = Counter(f"{d:%Y-%m}" for d in dates if d)
        groups = tuple((m, m, n) for m, n in sorted(held.items()))
        line, older = _by_hand(dates)
        assert t.latest_months(groups) == (line, older), dates
        assert s.months(groups) == line, dates
        seen.update({"cut": older > 0, "20 long": len(line) == 20, "with a 0": any(n == 0 for *_, n in line)})
    assert all(seen[of] > 100 for of in ("cut", "20 long", "with a 0"))


async def test_a_line_over_records_has_them_too_and_is_not_drawn_when_the_count_stopped() -> None:
    drawn = [dates for dates in (*NAMED.values(), *_drawn(150)) if dates]
    for dates in drawn:
        records = worlds.tickets("dated", len(dates))
        for record, day in zip(records, dates, strict=True):
            record.due = day
        some = frozenset(r.id for r in records[: len(records) // 2 + 1])
        assert t.expected(records, worlds.LINE, ASKED, read=some, left=True) == t.Shown("partial", "unfinished", lower_bound=len(some))
        line, older = _by_hand(dates)
        shown = t.expected(records, worlds.LINE, ASKED)
        assert (shown.groups, shown.older, shown.ungrouped, shown.total) == (line, older, dates.count(None), len(dates))
        if len({f"{d:%Y-%m}" for d in dates if d}) <= t.MAX_MONTHS:
            assert await s.shown(records, worlds.LINE, ASKED) == shown


# --- a match while the source is unsettled -----------------------------------------------------------------------------

async def _marked(*args: Any, **limits: Any) -> RecordQueryResult:  # noqa: ANN401
    return (await s.run(*args, **limits)).model_copy(update={"not_exact": ["the source is being read again"]})


@pytest.fixture
def unsettled(monkeypatch: pytest.MonkeyPatch) -> s.Steps:
    """Every world's source is unsettled, for the reference and for the tile."""
    count = t.count
    monkeypatch.setattr(t, "count", lambda *args, **how: replace(count(*args, **how), settled=False))
    return s.Steps(run=_marked)


VALUE_OF = {"count": len, "sum": sum, "avg": lambda n: sum(n) / len(n), "min": min, "max": max}


@pytest.mark.parametrize("points", [[1.0, 2.5], [None, None], [3.0, None], [0.0, 0.0], []], ids=str)
@pytest.mark.parametrize("measure", VALUE_OF)
async def test_a_number_over_an_unsettled_source_is_shown_as_such_or_not_at_all(
    measure: str, points: list[float | None], unsettled: s.Steps,
) -> None:
    records = worlds.tickets("sized", len(points))
    for record, held in zip(records, points, strict=True):
        record.points = held
    over = points if measure == "count" else [p for p in points if p is not None]
    # Nothing found, or no number among what was found, may be the source's fault: no value then, and no 0.
    wanted = ("partial", "source_unsettled", float(VALUE_OF[measure](over))) if over else ("partial", "undecided", None)
    tile = replace(worlds.COUNT, measure=measure)
    want = t.expected(records, tile, ASKED)
    assert (want.status, want.reason, want.value) == wanted
    assert await s.shown(records, tile, ASKED, unsettled) == want


async def test_every_kind_of_tile_over_an_unsettled_source_shows_what_the_reference_does(unsettled: s.Steps) -> None:
    reasons: Counter[str | None] = Counter()
    with_empty_months = 0
    for seed in range(200):
        assert await s.differences(unsettled, seed) == [], seed
        case = t.generate_case(seed)
        for request in case.requests:
            want = t.expected(case.records, case.tile, request)
            reasons[want.reason] += 1
            with_empty_months += case.tile.kind == t.LINE and want.reason == "source_unsettled" and any(n == 0 for *_, n in want.groups)
    # The number shown is right as far as the source goes, so an empty month is a 0 like the others.
    assert None not in reasons
    assert min(reasons["source_unsettled"], reasons["undecided"], with_empty_months) >= 5, (reasons, with_empty_months)
