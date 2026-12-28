"""The calendar words of a dashboard: start and end of the week and the month, for the person looking.

The clock and the zone are always passed in, so no case depends on the day the suite runs.
"""

from __future__ import annotations

import calendar
import datetime as dt
import itertools
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.modules.dashboards.contract import DefinitionRefused, check_stored
from app.modules.dashboards.evaluator import Asked
from app.modules.dashboards.generated.enums import TIME_ZONES
from app.modules.dashboards.plan import plan_runs, to_record_query
from app.modules.dashboards.words import (
    CALENDAR_WORDS,
    UnknownTimeZone,
    date_bound,
    request_anchor,
)
from app.modules.retrieval.record_query.evaluate import evaluate_all
from app.modules.retrieval.record_query.model import FieldCondition
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

MONDAY_NOON = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.UTC)


def _ms(moment: dt.datetime) -> int:
    return int(moment.timestamp() * 1000)


def _day(word: str, moment: dt.datetime, zone: str, week: str = "monday") -> dt.date:
    """The calendar date the record query reads for ``word``."""
    anchor = request_anchor(_ms(moment), zone)
    day = anchor.day(date_bound(word, anchor, week))
    assert day is not None
    return day


def _due(bound: dict[str, str], moment: dt.datetime, zone: str) -> tuple[int | None, int | None]:
    anchor = request_anchor(_ms(moment), zone)
    condition = FieldCondition.model_validate(
        {"field": "due", **{side: date_bound(word, anchor, "monday") for side, word in bound.items()}}
    )
    condition.anchor(anchor)
    return condition.bounds_ms(calendar=True)


def test_past_due_follows_each_persons_own_calendar() -> None:
    # One moment: 24 December, 11:30 UTC. It is already the 25th in Tongatapu (UTC+13) and still the 24th in Los Angeles.
    moment = dt.datetime(2026, 12, 24, 11, 30, tzinfo=dt.UTC)
    due_24th = _ms(dt.datetime(2026, 12, 24, tzinfo=dt.UTC))

    _, east = _due({"to": "today-1d"}, moment, "Pacific/Tongatapu")
    _, west = _due({"to": "today-1d"}, moment, "America/Los_Angeles")

    assert east is not None and west is not None
    assert due_24th <= east, "a ticket due on the 24th is past due where it is the 25th"
    assert due_24th > west, "and not yet past due where it is still the 24th"


def _asking(field: str, bound: str) -> dict[str, Any]:
    return {
        "schemaVersion": 1, "title": "T", "layout": "grid", "timezone": "viewer", "weekStartsOn": "monday", "refreshSeconds": None,
        "queries": {"q": {"where": [{"field": field, "to": bound}]}},
        "tiles": [{"id": "t1", "type": "number", "title": "N", "width": "half", "query": "q"}],
    }


@pytest.mark.parametrize(
    ("zone", "moment"),
    [
        ("America/Los_Angeles", dt.datetime(2026, 12, 24, 1, tzinfo=dt.UTC)),  # 23 December, 17:00
        ("Asia/Tokyo", dt.datetime(2026, 12, 23, 23, tzinfo=dt.UTC)),  # 24 December, 08:00
        ("Pacific/Pago_Pago", dt.datetime(2026, 12, 24, 10, 59, tzinfo=dt.UTC)),  # 23 December, 23:59
        ("Pacific/Kiritimati", dt.datetime(2026, 12, 23, 10, 0, tzinfo=dt.UTC)),  # 24 December, 00:00
    ],
)
def test_every_bound_a_due_date_may_have_counts_by_the_persons_own_calendar(zone: str, moment: dt.datetime) -> None:
    # A due date is a day, kept as its midnight in UTC. Compared with an instant it is a day off at both ends of the earth.
    today = moment.astimezone(ZoneInfo(zone)).date()
    for bound, last in (("now", today), ("now-24h", None), ("today", today), ("today-1d", today - dt.timedelta(1)), (today.isoformat(), today)):
        try:
            definition = check_stored(_asking("due", bound))
        except DefinitionRefused as refused:
            assert bound.startswith("now"), bound
            assert refused.refusal.use == "today"
            continue
        assert last is not None, f"{bound} has no day"
        query = to_record_query(definition, plan_runs(definition, ["t1"])[0], request_anchor(_ms(moment), zone))
        for off in (-2, -1, 0, 1, 2):
            day = last + dt.timedelta(off)
            row = {"recordType": "TICKET", "ticket": {"dueAt": _ms(dt.datetime.combine(day, dt.time(), tzinfo=dt.UTC))}}
            assert (evaluate_all(query.where, row).value is True) == (day <= last), (bound, day)


@pytest.mark.parametrize(
    ("word", "week", "expected"),
    [
        ("start_of_week", "monday", dt.date(2026, 12, 21)),
        ("end_of_week", "monday", dt.date(2026, 12, 27)),
        ("start_of_week", "sunday", dt.date(2026, 12, 20)),
        ("end_of_week", "sunday", dt.date(2026, 12, 26)),
        ("start_of_week", "saturday", dt.date(2026, 12, 19)),
        ("end_of_week", "saturday", dt.date(2026, 12, 25)),
        ("start_of_month", "monday", dt.date(2026, 12, 1)),
        ("end_of_month", "sunday", dt.date(2026, 12, 31)),
    ],
)
def test_a_word_names_the_right_day_for_every_week_start(word: str, week: str, expected: dt.date) -> None:
    assert _day(word, MONDAY_NOON, "UTC", week) == expected


@pytest.mark.parametrize(
    ("today", "last"),
    [
        (dt.date(2027, 2, 10), dt.date(2027, 2, 28)),
        (dt.date(2028, 2, 29), dt.date(2028, 2, 29)),
        (dt.date(2026, 12, 31), dt.date(2026, 12, 31)),
        (dt.date(2026, 4, 1), dt.date(2026, 4, 30)),
    ],
)
def test_the_month_ends_on_its_last_day(today: dt.date, last: dt.date) -> None:
    noon = dt.datetime.combine(today, dt.time(12), tzinfo=dt.UTC)
    assert _day("end_of_month", noon, "UTC") == last
    assert _day("start_of_month", noon, "UTC") == today.replace(day=1)


def test_the_week_belongs_to_the_persons_zone_not_to_utc() -> None:
    # Sunday 23:30 in New York is Monday in UTC: the week is still the one that began six days ago.
    moment = dt.datetime(2026, 12, 21, 4, 30, tzinfo=dt.UTC)
    assert _day("start_of_week", moment, "America/New_York") == dt.date(2026, 12, 14)
    assert _day("start_of_week", moment, "UTC") == dt.date(2026, 12, 21)


@pytest.mark.parametrize(
    ("day", "hours"),
    [(dt.date(2026, 3, 8), 23), (dt.date(2026, 11, 1), 25)],
    ids=["clocks go forward", "clocks go back"],
)
def test_a_day_the_clocks_change_is_counted_whole(day: dt.date, hours: int) -> None:
    zone = ZoneInfo("America/New_York")
    late = dt.datetime.combine(day, dt.time(23, 30), tzinfo=zone)
    anchor = request_anchor(_ms(late), "America/New_York")
    # Both days are Sundays: the first day of a week that starts on Sunday.
    bound = date_bound("start_of_week", anchor, "sunday")

    start, end = anchor.resolve(bound, end=False), anchor.resolve(bound, end=True)

    assert start == _ms(dt.datetime.combine(day, dt.time(), tzinfo=zone))
    assert end - start + 1 == hours * 3_600_000


@settings(max_examples=300, deadline=None)
@given(
    moment=st.datetimes(min_value=dt.datetime.min.replace(year=2000), max_value=dt.datetime.max.replace(year=2099), timezones=st.just(dt.UTC)),
    zone=st.sampled_from(["UTC", "Pacific/Tongatapu", "America/Los_Angeles", "America/Sao_Paulo", "Asia/Kathmandu", "Africa/Cairo"]),
    week=st.sampled_from(["monday", "sunday", "saturday"]),
)
def test_every_word_agrees_with_the_calendar(moment: dt.datetime, zone: str, week: str) -> None:
    today = moment.astimezone(ZoneInfo(zone)).date()
    cal = calendar.Calendar({"monday": calendar.MONDAY, "sunday": calendar.SUNDAY, "saturday": calendar.SATURDAY}[week])
    this_week = next(w for w in cal.monthdatescalendar(today.year, today.month) if today in w)
    in_month = [d for d in cal.itermonthdates(today.year, today.month) if d.month == today.month]

    found = {word: _day(word, moment, zone, week) for word in CALENDAR_WORDS}

    assert found == {
        "start_of_week": this_week[0],
        "end_of_week": this_week[-1],
        "start_of_month": in_month[0],
        "end_of_month": in_month[-1],
    }


@pytest.mark.parametrize("bound", ["2026-12-01", "today", "today-7d", "now-24h", "now"])
def test_other_bounds_reach_the_record_query_as_written(bound: str) -> None:
    assert date_bound(bound, request_anchor(_ms(MONDAY_NOON), "UTC"), "monday") == bound


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "utc", "Europe/Paris ", "viewer", "../UTC", "localtime"])
def test_an_unknown_zone_is_refused_and_never_read_as_utc(zone: str) -> None:
    with pytest.raises(UnknownTimeZone) as refused:
        request_anchor(_ms(MONDAY_NOON), zone)
    assert zone == "" or zone not in str(refused.value)


ZONES_THAT_CHANGE = (
    "Pacific/Apia", "Pacific/Chatham", "Australia/Lord_Howe", "America/Santiago", "America/Asuncion", "Asia/Beirut",
    "Africa/Casablanca", "America/St_Johns", "Europe/Dublin", "America/Havana", "Antarctica/Troll",
)


def _changes(zone: ZoneInfo) -> list[dt.datetime]:
    """The quarter days of 2025 to 2027 after which the clocks of a zone stand differently."""
    steps = [dt.datetime(2025, 1, 1, tzinfo=dt.UTC) + dt.timedelta(hours=6 * i) for i in range(4 * 1095)]
    return [late for early, late in itertools.pairwise(steps) if early.astimezone(zone).utcoffset() != late.astimezone(zone).utcoffset()]


def test_the_words_hold_through_every_change_of_the_clocks_of_three_years() -> None:
    checked = 0
    for zone in ZONES_THAT_CHANGE:
        for change in _changes(ZoneInfo(zone)):
            for hours in (-7, -5, -3, -1, 0, 1, 18):
                moment = change + dt.timedelta(hours=hours)
                today = moment.astimezone(ZoneInfo(zone)).date()
                first = today
                while first.weekday() != calendar.SATURDAY:
                    first -= dt.timedelta(1)
                assert _day("start_of_week", moment, zone, "saturday") == first
                assert _day("end_of_week", moment, zone, "saturday") == first + dt.timedelta(6)
                assert _day("start_of_month", moment, zone) == today.replace(day=1)
                assert _day("end_of_month", moment, zone) == today.replace(day=calendar.monthrange(today.year, today.month)[1])
                checked += 1
    assert checked > 200


def test_the_first_and_the_last_bounds_can_be_asked_in_every_zone_of_the_list() -> None:
    bounds = ("0001-01-01", "9999-12-31", "today-99999w", "today+99999w", "end_of_month", "start_of_week")
    definitions = [check_stored(_asking(field, bound)) for field in ("due", "created") for bound in bounds]
    definitions += [check_stored(_asking("created", bound)) for bound in ("now-99999w", "now+99999w")]
    for zone in TIME_ZONES:
        anchor = request_anchor(_ms(MONDAY_NOON), zone)
        for definition in definitions:
            (condition,) = to_record_query(definition, plan_runs(definition, ["t1"])[0], anchor).where
            for of_a_day in (True, False):
                assert condition.bounds_ms(calendar=of_a_day)[1] is not None


def test_the_clock_is_read_from_the_caller_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_clock() -> int:
        raise AssertionError("the wall clock was read")

    monkeypatch.setattr("app.modules.retrieval.record_query.relative_time.now_ms", no_clock)
    assert _day("end_of_week", MONDAY_NOON, "UTC") == dt.date(2026, 12, 27)


@pytest.mark.parametrize(("zone", "local"), [
    ("UTC", "2026-01-31T23:59:59"), ("UTC", "2026-02-01T00:00:01"), ("America/Los_Angeles", "2026-10-31T23:59:59"),
    ("America/Los_Angeles", "2026-11-01T00:30:00"), ("America/Los_Angeles", "2026-11-01T23:59:00"),
    ("Pacific/Auckland", "2026-09-26T23:59:59"), ("Pacific/Auckland", "2026-10-01T00:00:01"),
    ("Asia/Kolkata", "2028-02-29T23:59:59"), ("Pacific/Auckland", "2027-01-01T00:00:00"),
])
async def test_a_tile_counts_by_the_calendar_on_the_viewers_wall(monkeypatch: pytest.MonkeyPatch, zone: str, local: str) -> None:
    """A ticket due on each of the days around, and one changed every half hour around the day's edges; clocks change in two
    of the cases."""
    now = dt.datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(zone))
    today = now.date()
    due = [today + dt.timedelta(days=n) for n in range(-40, 41)]
    midnight = dt.datetime.combine(today, dt.time(), tzinfo=ZoneInfo(zone)).astimezone(dt.UTC)
    changed = [midnight + dt.timedelta(minutes=30 * n) for n in range(-60, 110)]
    records = [one for n, day in enumerate(due) for one in tickets(f"due{n:02}", 1, due=day)]
    for n, moment in enumerate(changed):
        records += tickets(f"changed{n:03}", 1)
        records[-1].updated = _ms(moment)
    monday, first = today - dt.timedelta(days=today.weekday()), today.replace(day=1)
    last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    windows = {
        ("today", "today"): (today, today), ("start_of_week", "end_of_week"): (monday, monday + dt.timedelta(days=6)),
        ("start_of_month", "end_of_month"): (first, last), ("today", "today+7d"): (today, today + dt.timedelta(days=7)),
    }
    number = {"type": "number", "title": "a", "width": "half"}
    with served.serving(monkeypatch), clock.use_clock(_ms(now)):
        for (since, until), (begin, end) in windows.items():
            definition = served.definition(
                [{**number, "query": "due"}, {**number, "query": "changed"}],
                {"due": (TICKETS, {"field": "due", "from": since, "to": until}),
                 "changed": (TICKETS, {"field": "updated", "from": since, "to": until})})
            body = await served.ask(served.Store(records), Asked(definition, ("t1", "t2")), t.Request(w.ADMIN, zone))
            want = [sum(begin <= day <= end for day in due),
                    sum(begin <= moment.astimezone(ZoneInfo(zone)).date() <= end for moment in changed)]
            assert (body["today"], [tile["value"] for tile in body["tiles"]]) == (today.isoformat(), want), (since, until)
