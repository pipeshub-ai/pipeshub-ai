"""Every place a tool argument or request value becomes a ZoneInfo rejects a bad name cleanly."""

import logging
from datetime import datetime, timezone

import pytest

from app.utils.time_conversion import MAX_TIME_ZONE_CHARS, resolve_zone
from tests.support.log_capture import assert_text_free
from tests.support.time_zones import BAD_ZONE_NAMES, NON_STRING_ZONES, bad_zone_name

EVERYTHING_BAD = [*BAD_ZONE_NAMES, *NON_STRING_ZONES, None, ""]


def test_resolve_zone_valid() -> None:
    assert resolve_zone("Europe/Paris").key == "Europe/Paris"
    assert resolve_zone("Asia/Calcutta") is not None  # a legacy alias (tzdata wheel)


@pytest.mark.parametrize("bad", EVERYTHING_BAD, ids=lambda v: repr(v)[:30])
def test_resolve_zone_rejects_everything_else(bad: object) -> None:
    assert resolve_zone(bad) is None


def test_resolve_zone_length_cap() -> None:
    assert resolve_zone("A" * (MAX_TIME_ZONE_CHARS + 1)) is None


@bad_zone_name
def test_calendar_zone_rejects_bad_names_with_input_error(bad: str) -> None:
    from app.agents.actions.google.calendar.calendar import _CalendarInputError, _zone

    assert _zone("Asia/Kolkata")[0] == "Asia/Kolkata"
    with pytest.raises(_CalendarInputError):
        _zone(bad)


def test_calendar_error_echoes_a_short_printable_name_only() -> None:
    from app.agents.actions.google.calendar.calendar import _CalendarInputError, _zone

    with pytest.raises(_CalendarInputError) as short:
        _zone("Mars/Olympus")
    assert "Mars/Olympus" in str(short.value)
    for hidden in ("Z" * (MAX_TIME_ZONE_CHARS + 1), "Mars/\nOlympus", "Mars/‮Olympus"):
        with pytest.raises(_CalendarInputError) as long:
            _zone(hidden)
        assert hidden not in str(long.value)
        assert "America/New_York" in str(long.value)


def test_calendar_input_error_does_not_log_the_zone(caplog) -> None:
    from app.agents.actions.google.calendar.calendar import _calendar_failure, _zone

    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError) as err:
        _zone("Mars/Olympus")
    with caplog.at_level(logging.DEBUG):
        _calendar_failure(err.value, "create the calendar event")
    assert caplog.records
    assert_text_free(caplog.records, "Mars/Olympus")
    assert max(r.levelno for r in caplog.records) < logging.ERROR


@bad_zone_name
def test_slack_timestamp_rejects_bad_zone_with_slack_error(bad: str) -> None:
    from app.utils.fetch_slack_nearby_messages import (
        SlackTimestampError,
        _parse_iso_timestamp,
    )

    assert _parse_iso_timestamp("2024-01-01T00:00:00", "Asia/Kolkata").utcoffset() is not None
    with pytest.raises(SlackTimestampError) as exc:
        _parse_iso_timestamp("2024-01-01T00:00:00", bad)
    assert "passwd" not in str(exc.value)


@pytest.mark.parametrize("bad", EVERYTHING_BAD, ids=lambda v: repr(v)[:30])
def test_agent_today_start_ignores_bad_zone(bad: object) -> None:
    from app.agents.actions.knowledge_graph.ops.time_range import agent_today_start

    now = datetime(2024, 5, 5, 10, tzinfo=timezone.utc)
    assert agent_today_start({"timezone": bad}, now=now).date() == now.date()


@bad_zone_name
def test_named_entity_zone_falls_back_to_utc(bad: str) -> None:
    from app.modules.named_entities.normalizers.dates import _zone
    from app.modules.named_entities.strategies.agentic import _reference_label

    assert _zone(bad).key == "UTC"
    assert _reference_label(1_700_000_000_000, bad).startswith("2023-11-1")


def test_agent_today_start_is_the_day_a_durable_run_was_admitted() -> None:
    from app.agents.actions.knowledge_graph.ops.time_range import agent_today_start

    now = datetime(2026, 10, 7, 0, 5, tzinfo=timezone.utc)
    assert agent_today_start({"admitted_on": "2026-10-06"}, now=now) == datetime(2026, 10, 6, tzinfo=timezone.utc)
