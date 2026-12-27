"""SystemClock's suspend-aware reading on hosts with and without ``clock_gettime``.

Windows has neither ``time.CLOCK_BOOTTIME`` nor ``time.CLOCK_MONOTONIC``: the module used to read the latter at
import, so every service importing harness_core stopped at start-up there. These tests swap the clock functions
for fakes; none reads the host's clock.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from harness_core import clock as clock_module
from harness_core.clock import SystemClock, suspend_aware_clock_id

if TYPE_CHECKING:
    import pytest


def test_linux_prefers_the_clock_that_counts_through_suspend() -> None:
    assert (
        suspend_aware_clock_id(SimpleNamespace(CLOCK_BOOTTIME=7, CLOCK_MONOTONIC=1))
        == 7
    )


def test_macos_falls_back_to_monotonic_which_counts_sleep_there() -> None:
    assert suspend_aware_clock_id(SimpleNamespace(CLOCK_MONOTONIC=1)) == 1


def test_windows_has_no_clock_id_and_does_not_raise() -> None:
    assert suspend_aware_clock_id(SimpleNamespace()) is None


def test_without_a_clock_id_the_reading_comes_from_monotonic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clock_module, "_SUSPEND_AWARE_CLOCK_ID", None)
    monkeypatch.setattr(clock_module.time, "monotonic", lambda: 42.5)

    assert SystemClock().suspend_aware() == 42.5


def test_with_a_clock_id_the_reading_comes_from_that_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    def fake_clock_gettime(clock_id: int) -> float:
        asked.append(clock_id)
        return 9.0

    monkeypatch.setattr(clock_module, "_SUSPEND_AWARE_CLOCK_ID", 7)
    # raising=False: Windows' time module has no clock_gettime to replace.
    monkeypatch.setattr(
        clock_module.time, "clock_gettime", fake_clock_gettime, raising=False
    )

    assert SystemClock().suspend_aware() == 9.0
    assert asked == [7]
