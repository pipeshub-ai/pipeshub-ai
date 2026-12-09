"""pipeshub_records_by_indexing_status is served from the process that set the counts, with a closed status label, and is absent
once the counts are dropped."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.telemetry import ops_exporter as ox
from tests.unit.telemetry.test_ops_exporter import _FakeGovernor, _text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

SERIES = "pipeshub_records_by_indexing_status"


@pytest.fixture(autouse=True)
def _no_series() -> Iterator[None]:
    ox.set_record_status_counts(None)
    yield
    ox.set_record_status_counts(None)


def _scrape(run: Path) -> str:
    writer = ox.SnapshotWriter(run, "indexing", ox.GovernorSource(_FakeGovernor({}), "indexing"), clock=lambda: 1000.0)
    assert writer.write()
    return _text(ox.SignalCollector(run, clock=lambda: 1000.0, is_alive=lambda *_: True, cache_ttl=0))


def test_the_counts_set_are_served_and_a_status_outside_the_closed_set_is_not(tmp_path: Path) -> None:
    ox.set_record_status_counts({"COMPLETED": 5, "unknown": 2, "free text": 9})
    text = _scrape(tmp_path)
    assert f'{SERIES}{{status="COMPLETED"}} 5.0' in text
    assert f'{SERIES}{{status="unknown"}} 2.0' in text
    assert "free text" not in text


def test_dropped_counts_serve_no_series(tmp_path: Path) -> None:
    ox.set_record_status_counts({"COMPLETED": 5})
    ox.set_record_status_counts(None)
    assert SERIES not in _scrape(tmp_path)


def test_a_cut_over_the_series_budget_takes_the_parse_and_fleet_families_before_this_one() -> None:
    names = list(ox.SERIES)
    later = [n for n in names if n.startswith("pipeshub_parse_") or ox.SERIES[n].fleet]
    assert names.index(SERIES) < min(names.index(n) for n in later)


def test_the_status_label_is_every_progress_status_and_unknown() -> None:
    from app.config.constants.arangodb import ProgressStatus

    assert ox.allowed_values(ox.SERIES[SERIES], "status") == {s.value for s in ProgressStatus} | {"unknown"}
