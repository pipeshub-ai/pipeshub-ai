import pytest

from app.modules.attributes.time_values import MAX_MS, to_ms

DAY = 86_400_000


@pytest.mark.parametrize(("text", "ms"), [
    ("P2W1D", 1_296_000_000),
    ("P2M", 5_259_492_000),
    ("P1Y", 31_556_952_000),
    ("P12M", 31_556_952_000),
    ("P1Y6M", 31_556_952_000 + 6 * 2_629_746_000),
    ("PT1H30M", 5_400_000),
    ("PT90M", 5_400_000),
    ("P1M", 2_629_746_000),
    ("PT1M", 60_000),
    ("P1DT2H3M4.5S", DAY + 7_200_000 + 180_000 + 4_500),
    ("PT0.001S", 1),
    ("PT0.05S", 50),
    ("P0D", 0),
    (0, 0),
    (MAX_MS, MAX_MS),
])
def test_a_duration(text: object, ms: int) -> None:
    value = to_ms("DURATION", text)
    assert (value, type(value)) == (ms, int)


def test_two_months_lie_between_sixty_and_sixty_one_days() -> None:
    assert to_ms("DURATION", "P60D") < to_ms("DURATION", "P2M") < to_ms("DURATION", "P61D")


@pytest.mark.parametrize("value", [
    "", "P", "PT", "P1DT", "2 weeks", "p2w", "P-1D", "-P1D", "P1.5D", "PT1.0005S", "P1D1W", "P1H", "PT1D",
    "P1D ", "P1D\n", "P\u0661D", f"PT{MAX_MS}S", "P" + "9" * 5_000 + "D",
    -1, MAX_MS + 1, 1.0, True, None, [], {},
])
def test_not_a_duration(value: object) -> None:
    assert to_ms("DURATION", value) is None


@pytest.mark.parametrize(("value", "ms"), [
    ("2026-06-30T10:00:00+05:30", 1_782_793_800_000),
    ("2026-06-30T04:30:00Z", 1_782_793_800_000),
    ("2026-06-30T04:30:00.000999999Z", 1_782_793_800_000),
    ("1969-12-31T23:59:59.999Z", -1),
    (1_782_793_800_000, 1_782_793_800_000),
    (-1, -1),
])
def test_a_time(value: object, ms: int) -> None:
    assert to_ms("DATETIME", value) == ms


@pytest.mark.parametrize("value", [
    "2026-06-30", "2026-06-30T10:00:00", "2026-06-30 10:00:00Z", "2026-02-30T10:00:00Z", "soon",
    "2026-06-30T10:00:00+00:60", "2026-06-30T10:00:00-05:99", "2026-06-30T10:00:00+24:00",
    MAX_MS + 1, 1.5, True, None,
])
def test_not_a_time(value: object) -> None:
    assert to_ms("DATETIME", value) is None


def test_clocks_that_change_do_not_matter_because_the_offset_is_sent() -> None:
    before, after = to_ms("DATETIME", "2026-10-25T02:30:00+02:00"), to_ms("DATETIME", "2026-10-25T02:30:00+01:00")
    assert after - before == 3_600_000


def test_a_date_is_the_start_of_its_day_in_utc() -> None:
    assert to_ms("DATE", "1970-01-02") == DAY
    assert to_ms("DATE", "1969-12-31") == -DAY
    assert to_ms("DATE", "2026-12-25") % DAY == 0


@pytest.mark.parametrize("value", [
    "2026-12-25T00:00:00Z", "20261225", "2026-2-1", "2026-13-01", "2026-12-25\n", "today", 0, None,
])
def test_not_a_date(value: object) -> None:
    assert to_ms("DATE", value) is None
