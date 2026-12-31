"""Dates rendered to the model carry a weekday computed in code.

The answer prompt asks for dates like "Mon, Jul 27, 3:45 PM PDT" in the
user's time zone, but record headers used to carry only
"2026-07-27 03:00:00 UTC", so the model worked the weekday out itself and
often got it wrong. Near midnight the weekday also depends on the zone:
Monday 03:00 UTC is Sunday evening in California.
"""

import asyncio
from collections.abc import Iterator

import pytest

from app.utils.time_conversion import (
    format_day_for_llm,
    format_epoch_ms_for_llm,
    reset_llm_time_zone,
    set_llm_time_zone,
    utc_day,
    utc_month,
)

MON_0300_UTC = 1785121200000  # 2026-07-27 03:00:00 UTC, a Monday
MON_2245_UTC = 1785192300000  # 2026-07-27 22:45:00 UTC
MON_0000_UTC = 1785110400000  # 2026-07-27 00:00:00 UTC
MON_1205_UTC = 1785153900000  # 2026-07-27 12:05:00 UTC
NEW_YEAR_0530_UTC = 1767245400000  # 2026-01-01 05:30:00 UTC, a Thursday


@pytest.fixture
def zone() -> Iterator[object]:
    tokens = []

    def _set(name: str | None) -> None:
        tokens.append(set_llm_time_zone(name))

    yield _set
    for token in reversed(tokens):
        reset_llm_time_zone(token)


class TestFormatEpochMsForLlm:
    def test_without_a_zone_the_weekday_is_taken_in_utc(self) -> None:
        assert format_epoch_ms_for_llm(MON_0300_UTC) == (
            "2026-07-27 03:00:00 UTC (Mon, Jul 27, 2026, 3:00 AM UTC)"
        )

    def test_late_utc_monday_is_sunday_evening_in_california(self, zone) -> None:
        zone("America/Los_Angeles")
        assert format_epoch_ms_for_llm(MON_0300_UTC) == (
            "2026-07-27 03:00:00 UTC (Sun, Jul 26, 2026, 8:00 PM PDT)"
        )

    def test_monday_evening_utc_is_tuesday_in_india(self, zone) -> None:
        zone("Asia/Kolkata")
        assert format_epoch_ms_for_llm(MON_2245_UTC).endswith("(Tue, Jul 28, 2026, 4:15 AM IST)")

    def test_year_changes_with_the_zone_too(self, zone) -> None:
        zone("America/Los_Angeles")
        assert format_epoch_ms_for_llm(NEW_YEAR_0530_UTC).endswith(
            "(Wed, Dec 31, 2025, 9:30 PM PST)"
        )

    def test_midnight_and_noon_use_twelve(self) -> None:
        assert format_epoch_ms_for_llm(MON_0000_UTC).endswith("(Mon, Jul 27, 2026, 12:00 AM UTC)")
        assert format_epoch_ms_for_llm(MON_1205_UTC).endswith("(Mon, Jul 27, 2026, 12:05 PM UTC)")

    @pytest.mark.parametrize("epoch_ms", [1_798_015_208_931_000, 2**63, -(2**63), 1e300])
    def test_a_date_no_calendar_shows_is_not_available_instead_of_an_error(self, epoch_ms) -> None:
        """Microseconds sent as milliseconds: one such file made every search that found it fail."""
        assert format_epoch_ms_for_llm(epoch_ms) == format_day_for_llm(epoch_ms) == "N/A"
        assert utc_day(epoch_ms) is None
        assert utc_month(epoch_ms) is None

    def test_a_month_has_a_year_of_four_digits_so_months_sort_in_order_of_time(self) -> None:
        # A year typed as 0201, the last second of a January, and 2026.
        assert [utc_month(ms) for ms in (-55_814_400_000_000, 1_769_903_999_999, 1_769_904_000_000)] == [
            "0201-04", "2026-01", "2026-02",
        ]

    def test_a_day_has_a_year_of_four_digits_so_it_can_be_read_as_a_date_again(self) -> None:
        # The first day there is, a year typed as 0201, and 2026.
        assert [utc_day(ms) for ms in (-62_135_596_800_000, -55_814_400_000_000, 1_769_904_000_000)] == [
            "0001-01-01", "0201-04-25", "2026-02-01",
        ]

    def test_the_last_second_of_9999_east_of_utc_is_not_available(self, zone) -> None:
        zone("Asia/Kolkata")
        assert format_epoch_ms_for_llm(253402300799000) == format_day_for_llm(253402300799000) == "N/A"
        assert utc_day(253402300799000) == "9999-12-31"

    @pytest.mark.parametrize("name", ["Not/AZone", "   ", "", None])
    def test_unknown_or_blank_zone_falls_back_to_utc(self, zone, name) -> None:
        zone(name)
        assert format_epoch_ms_for_llm(MON_0300_UTC).endswith("(Mon, Jul 27, 2026, 3:00 AM UTC)")


class TestMemoized:
    def test_repeat_is_a_cache_hit_and_zones_do_not_collide(self, zone) -> None:
        from app.utils.time_conversion import _format_epoch_ms

        utc = format_epoch_ms_for_llm(MON_0300_UTC)
        hits = _format_epoch_ms.cache_info().hits
        assert format_epoch_ms_for_llm(MON_0300_UTC) == utc
        assert _format_epoch_ms.cache_info().hits == hits + 1
        zone("America/Los_Angeles")
        assert format_epoch_ms_for_llm(MON_0300_UTC).endswith("(Sun, Jul 26, 2026, 8:00 PM PDT)")


class TestZoneIsScopedToTheRun:
    async def test_zone_set_in_a_task_does_not_leak_out(self) -> None:
        async def _run() -> str:
            set_llm_time_zone("America/Los_Angeles")
            return format_epoch_ms_for_llm(MON_0300_UTC)

        inside = await asyncio.create_task(_run())

        assert inside.endswith("(Sun, Jul 26, 2026, 8:00 PM PDT)")
        assert format_epoch_ms_for_llm(MON_0300_UTC).endswith("(Mon, Jul 27, 2026, 3:00 AM UTC)")

    async def test_tasks_started_by_the_run_see_its_zone(self) -> None:
        async def _tool() -> str:
            return format_epoch_ms_for_llm(MON_0300_UTC)

        async def _run() -> str:
            set_llm_time_zone("America/Los_Angeles")
            return await asyncio.create_task(_tool())

        assert (await asyncio.create_task(_run())).endswith("(Sun, Jul 26, 2026, 8:00 PM PDT)")
