"""A schedule's time zone argument (a tool argument) and the run snapshot's zone reject a bad name instead of raising."""

import pytest

from app.harness.contracts.state import RunInputSnapshot
from app.harness.engines.instructions import engine_time_line
from app.schedules.arguments import zone_of
from tests.support.time_zones import BAD_ZONE_NAMES, NON_STRING_ZONES, bad_zone_name


def test_schedule_zone_of_accepts_a_real_zone() -> None:
    assert zone_of("Asia/Kolkata") is not None


@pytest.mark.parametrize("bad", [*BAD_ZONE_NAMES, *NON_STRING_ZONES, None, ""], ids=lambda v: repr(v)[:30])
def test_schedule_zone_of_rejects_bad_names(bad: object) -> None:
    assert zone_of(bad) is None


def _snapshot(timezone: object) -> dict[str, object]:
    return {"query": "q", "model": {"chatMode": "quick"}, "timezone": timezone}


@bad_zone_name
def test_the_run_snapshot_drops_a_bad_zone_so_it_never_reaches_the_engine_prompt(bad: str) -> None:
    snapshot = RunInputSnapshot.model_validate(_snapshot(bad))
    assert snapshot.timezone is None
    line = engine_time_line("2026-01-01T00:00:00Z", snapshot.timezone)
    assert "time zone" not in line
    assert len(bad) < 4 or bad not in line  # "." is in every sentence


def test_a_bytes_zone_is_checked_as_the_string_it_becomes() -> None:
    snapshot = RunInputSnapshot.model_validate(_snapshot(b"../../etc/passwd\n"))
    assert snapshot.timezone is None
    assert "passwd" not in engine_time_line("2026-01-01T00:00:00Z", snapshot.timezone)


def test_the_run_snapshot_keeps_a_real_zone() -> None:
    snapshot = RunInputSnapshot.model_validate(_snapshot("Asia/Calcutta"))
    assert snapshot.timezone == "Asia/Calcutta"
    assert "Asia/Calcutta" in engine_time_line("2026-01-01T00:00:00Z", snapshot.timezone)
