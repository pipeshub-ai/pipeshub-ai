"""The shared estimator of observed-to-declared memory (``memory_ratio``): one reader, one reserve rule."""
from __future__ import annotations

import pytest

from app.services.resource_governor import memory_ratio as mr


def test_admitted_since_last_is_the_change_plus_what_finished() -> None:
    assert mr.admitted_since_last(in_use=10, previous_in_use=10, completions=4) == 4
    assert mr.admitted_since_last(in_use=12, previous_in_use=10, completions=0) == 2
    assert mr.admitted_since_last(in_use=6, previous_in_use=10, completions=4) == 0
    assert mr.admitted_since_last(in_use=3, previous_in_use=0, completions=20) == 3  # never more than is held
    assert mr.admitted_since_last(in_use=5, previous_in_use=5, completions=-2) == 0


def test_ratio_is_read_over_the_records_already_held() -> None:
    """Ten records declared 1 GiB each, two admitted since the last sample (taken to hold their 1 GiB each): 10 GiB above
    idle leaves 8 over the eight older ones, 1.0; reading all ten would say 1.0 too, but 12 GiB says 1.25 against 1.2."""
    assert mr.observed_ratio(12.0, 10.0, 2.0) == pytest.approx(10.0 / 8.0)
    assert mr.observed_ratio(12.0, 10.0, 0.0) == pytest.approx(1.2)


def test_ratio_reads_every_record_when_most_are_new() -> None:
    assert mr.observed_ratio(15.0, 10.0, 8.0) == pytest.approx(1.5)


def test_ratio_is_never_unknown_and_never_below_the_prior() -> None:
    assert mr.observed_ratio(5.0, 0.0, 0.0) == mr.PRIOR_RATIO  # nothing held
    assert mr.observed_ratio(0.0, 4.0, 4.0) == mr.PRIOR_RATIO  # everything new and nothing allocated yet
    assert mr.observed_ratio(-1.0, 4.0, 1.0) == mr.PRIOR_RATIO
    assert mr.observed_ratio(2.0, 4.0, 0.0) == mr.PRIOR_RATIO  # records using less than declared read as the prior


def test_the_memory_admitted_records_have_yet_to_add_is_not_computed_here() -> None:
    """The committed-memory ledger is the one source of it; this module only reads a ratio (and keeps a ratio's history)."""
    assert not hasattr(mr, "unlanded_reserve")
    assert hasattr(mr, "RatioTracker")
