"""Unit tests for `ops.time_range.parse_time_range` — ISO 8601 date parsing
for time-aware retrieval search."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.agents.actions.knowledge_graph.ops.time_range import (
    agent_today_start,
    parse_time_range,
    upper_bounds_before_today,
)


def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class TestParseTimeRange:
    def test_date_only_after_resolves_to_start_of_day(self) -> None:
        time_range, error = parse_time_range(created_after="2026-03-15")
        assert error is None
        expected = _epoch_ms(datetime(2026, 3, 15, 0, 0, 0, tzinfo=timezone.utc))
        assert time_range == {"source_created_after_ms": expected}

    def test_date_only_before_resolves_to_end_of_day(self) -> None:
        time_range, error = parse_time_range(created_before="2026-03-15")
        assert error is None
        expected = _epoch_ms(
            datetime(2026, 3, 15, 23, 59, 59, 999000, tzinfo=timezone.utc)
        )
        assert time_range == {"source_created_before_ms": expected}

    def test_full_iso_datetime_used_as_is(self) -> None:
        time_range, error = parse_time_range(created_after="2026-03-15T08:00:00-07:00")
        assert error is None
        expected = _epoch_ms(
            datetime(2026, 3, 15, 8, 0, 0, tzinfo=timezone(timedelta(hours=-7)))
        )
        assert time_range == {"source_created_after_ms": expected}

    def test_z_suffixed_datetime_treated_as_utc(self) -> None:
        time_range, error = parse_time_range(modified_after="2026-03-15T08:00:00Z")
        assert error is None
        expected = _epoch_ms(datetime(2026, 3, 15, 8, 0, 0, tzinfo=timezone.utc))
        assert time_range == {"source_updated_after_ms": expected}

    def test_naive_datetime_rejected(self) -> None:
        time_range, error = parse_time_range(created_after="2026-03-15T08:00:00")
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert parsed["status"] == "error"
        assert "timezone" in parsed["message"].lower()

    def test_malformed_string_rejected(self) -> None:
        time_range, error = parse_time_range(created_after="not-a-date")
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert parsed["status"] == "error"

    @pytest.mark.parametrize("value", ["2026-13-01", "2026-00-10", "2026-02-32", "2026-02-00"])
    def test_invalid_calendar_date_rejected(self, value: str) -> None:
        time_range, error = parse_time_range(created_after=value)
        assert time_range is None
        assert error is not None

    def test_a_day_past_the_month_end_bounds_the_month(self) -> None:
        """Models write "before 2026-02-29" for "before the end of February":
        an upper bound clamps to the month's last day, a lower bound rolls over."""
        time_range, error = parse_time_range(created_after="2026-02-30", created_before="2026-04-31")
        assert error is None
        assert time_range == {
            "source_created_after_ms": _epoch_ms(datetime(2026, 3, 1, tzinfo=timezone.utc)),
            "source_created_before_ms": _epoch_ms(datetime(2026, 4, 30, 23, 59, 59, 999000, tzinfo=timezone.utc)),
        }

    def test_february_29_in_a_leap_year_is_itself(self) -> None:
        time_range, error = parse_time_range(created_before="2028-02-29")
        assert error is None
        assert time_range == {
            "source_created_before_ms": _epoch_ms(datetime(2028, 2, 29, 23, 59, 59, 999000, tzinfo=timezone.utc)),
        }

    @pytest.mark.parametrize("field", ["created_after", "created_before", "modified_after", "modified_before"])
    def test_year_zero_is_an_invalid_date_not_an_exception(self, field: str) -> None:
        time_range, error = parse_time_range(**{field: "0000-01-01"})
        assert time_range is None
        assert "invalid calendar date" in json.loads(error)["message"]

    def test_the_last_representable_day_is_an_upper_bound(self) -> None:
        time_range, error = parse_time_range(created_before="9999-12-31")
        assert error is None
        assert time_range == {
            "source_created_before_ms": _epoch_ms(datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=timezone.utc)),
        }

    def test_inverted_created_range_rejected(self) -> None:
        time_range, error = parse_time_range(
            created_after="2026-12-31", created_before="2026-01-01"
        )
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert "inverted" in parsed["message"].lower()

    def test_inverted_modified_range_rejected(self) -> None:
        time_range, error = parse_time_range(
            modified_after="2026-12-31", modified_before="2026-01-01"
        )
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert "inverted" in parsed["message"].lower()

    def test_future_created_after_rejected(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        time_range, error = parse_time_range(created_after=future)
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert "future" in parsed["message"].lower()

    def test_future_created_before_allowed(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        time_range, error = parse_time_range(created_before=future)
        assert error is None
        assert time_range is not None
        assert "source_created_before_ms" in time_range

    def test_future_modified_after_rejected(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%d")
        time_range, error = parse_time_range(modified_after=future)
        assert time_range is None
        assert error is not None
        parsed = json.loads(error)
        assert "future" in parsed["message"].lower()

    def test_clock_skew_grace_window_allows_near_future(self) -> None:
        near_future = datetime.now(timezone.utc) + timedelta(minutes=2)
        iso = near_future.isoformat().replace("+00:00", "Z")
        time_range, error = parse_time_range(created_after=iso)
        assert error is None
        assert time_range is not None

    def test_open_ended_after_only(self) -> None:
        time_range, error = parse_time_range(created_after="2026-01-01")
        assert error is None
        assert list(time_range.keys()) == ["source_created_after_ms"]

    def test_open_ended_before_only(self) -> None:
        time_range, error = parse_time_range(modified_before="2026-06-30")
        assert error is None
        assert list(time_range.keys()) == ["source_updated_before_ms"]

    def test_combined_created_and_modified(self) -> None:
        time_range, error = parse_time_range(
            created_after="2026-01-01",
            created_before="2026-03-31",
            modified_after="2026-02-01",
            modified_before="2026-02-28",
        )
        assert error is None
        assert set(time_range.keys()) == {
            "source_created_after_ms",
            "source_created_before_ms",
            "source_updated_after_ms",
            "source_updated_before_ms",
        }

    def test_all_none_returns_none(self) -> None:
        time_range, error = parse_time_range()
        assert time_range is None
        assert error is None

    def test_empty_strings_treated_as_none(self) -> None:
        time_range, error = parse_time_range(
            created_after="", created_before="", modified_after="", modified_before=""
        )
        assert time_range is None
        assert error is None

    def test_whitespace_only_treated_as_none(self) -> None:
        time_range, error = parse_time_range(created_after="   ")
        assert time_range is None
        assert error is None

    def test_valid_range_boundary_equal_dates_allowed(self) -> None:
        """after == before is a valid (single-day) window, not inverted."""
        time_range, error = parse_time_range(
            created_after="2026-01-01", created_before="2026-01-01"
        )
        assert error is None
        assert time_range is not None
        assert (
            time_range["source_created_after_ms"]
            <= time_range["source_created_before_ms"]
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("created_after", "2026-13-01"),
        ("created_before", "2026-01-32"),
        ("modified_after", "26-01-01"),
        ("modified_before", "2026/01/01"),
    ],
)
def test_various_malformed_inputs_rejected(field: str, value: str) -> None:
    time_range, error = parse_time_range(**{field: value})
    assert time_range is None
    assert error is not None


class TestAgentToday:
    @pytest.mark.parametrize(("current_time", "zone", "start"), [
        ("2026-03-29T00:00:00Z", None, datetime(2026, 3, 29, tzinfo=timezone.utc)),
        ("2026-03-29T17:45:10+00:00", "", datetime(2026, 3, 29, tzinfo=timezone.utc)),
        # 8 PM in California is already the next day in UTC; the agent's today is California's.
        ("2026-03-28T20:00:00-07:00", "America/Los_Angeles", datetime(2026, 3, 28, 7, tzinfo=timezone.utc)),
        ("2026-03-28T20:00:00", "America/Los_Angeles", datetime(2026, 3, 28, 7, tzinfo=timezone.utc)),
        ("2026-03-29T00:00:00Z", "Not/AZone", datetime(2026, 3, 29, tzinfo=timezone.utc)),
    ])
    def test_the_day_the_agent_is_told_it_is(self, current_time: str, zone: str | None, start: datetime) -> None:
        assert agent_today_start({"current_time": current_time, "timezone": zone}) == start

    @pytest.mark.parametrize(("current_time", "zone", "start"), [
        ("2026-11-29 (Sunday; date only; the time of day is not available)", "Asia/Kolkata",
         datetime(2026, 11, 29, tzinfo=ZoneInfo("Asia/Kolkata"))),
        ("2026-11-29 (Sunday; date only; the time of day is not available)", None, datetime(2026, 11, 29, tzinfo=timezone.utc)),
        ("2026-12-31 and some words", "America/Los_Angeles", datetime(2026, 12, 31, tzinfo=ZoneInfo("America/Los_Angeles"))),
    ])
    def test_a_date_followed_by_words_is_still_the_day_the_agent_is_told_it_is(
        self, current_time: str, zone: str | None, start: datetime,
    ) -> None:
        assert agent_today_start({"current_time": current_time, "timezone": zone}) == start

    def test_a_date_that_is_not_a_date_falls_back_to_the_server_clock(self) -> None:
        now = datetime(2026, 10, 26, 16, 0, tzinfo=timezone.utc)
        assert agent_today_start({"current_time": "2026-13-45 (words)"}, now=now) == datetime(2026, 10, 26, tzinfo=timezone.utc)

    @pytest.mark.parametrize("state", [{}, {"current_time": None}, {"current_time": ""}, {"current_time": "not a time"},
                                       {"current_time": 1774742400000}, {"timezone": 7}])
    def test_without_a_request_time_the_server_clock_decides(self, state: dict) -> None:
        now = datetime(2026, 10, 26, 16, 0, tzinfo=timezone.utc)
        assert agent_today_start(state, now=now) == datetime(2026, 10, 26, tzinfo=timezone.utc)


class TestUpperBoundsBeforeToday:
    TODAY = datetime(2026, 3, 29, tzinfo=timezone.utc)

    def test_a_bound_at_or_after_the_agents_today_is_not_applied(self) -> None:
        """A search bounded at the model's own date misses records written after its clock."""
        assert upper_bounds_before_today(
            self.TODAY, created_before="2026-03-29", modified_before="2027-01-01",
        ) == (None, None)

    def test_a_bound_before_today_came_from_the_question_and_stays(self) -> None:
        assert upper_bounds_before_today(
            self.TODAY, created_before="2026-03-28", modified_before="2026-03-29T00:00:00Z",
        ) == ("2026-03-28", "2026-03-29T00:00:00Z")

    @pytest.mark.parametrize("cutoff", ["2026-03-29T08:15:00Z", "2026-03-29T14:00:00-07:00", "2026-04-30T00:00:00Z"])
    def test_a_datetime_is_a_cutoff_the_caller_chose_and_stays(self, cutoff: str) -> None:
        """"Before 2 PM today" is written as a datetime; only a calendar date reads as the clock's day."""
        assert upper_bounds_before_today(self.TODAY, created_before=cutoff) == (cutoff, None)

    def test_east_of_utc_yesterday_stays_although_its_utc_day_ends_after_local_midnight(self) -> None:
        """Kolkata's 29 March starts at 18:30 UTC on the 28th, before the 28th's UTC end of day."""
        today = agent_today_start({"current_time": "2026-03-29T02:00:00+05:30", "timezone": "Asia/Kolkata"})

        assert upper_bounds_before_today(today, created_before="2026-03-28") == ("2026-03-28", None)
        assert upper_bounds_before_today(today, created_before="2026-03-29") == (None, None)

    def test_lower_bounds_are_left_alone(self) -> None:
        assert upper_bounds_before_today(
            self.TODAY, created_after="2026-01-01", created_before="2026-03-29",
        ) == (None, None)

    @pytest.mark.parametrize("bounds", [
        {"created_before": "29 March"},
        {"created_after": "2026-03-30", "created_before": "2026-03-29"},
    ], ids=["unparsed", "inverted"])
    def test_dates_the_search_rejects_are_returned_for_it_to_report(self, bounds: dict[str, str]) -> None:
        assert upper_bounds_before_today(self.TODAY, **bounds) == (bounds["created_before"], None)

    def test_no_bounds_are_no_bounds(self) -> None:
        assert upper_bounds_before_today(self.TODAY) == (None, None)
