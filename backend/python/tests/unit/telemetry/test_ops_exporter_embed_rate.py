"""The embedding rate series are served by the operator's exporter, from a process that holds a rate-limited key."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from app.services.llm_gateway import embed_window
from app.services.llm_gateway.embed_window import EmbedWindow
from app.services.llm_gateway.rate_bucket import Cost, RateLimits
from app.plugins.telemetry import ops_exporter as ox
from tests.unit.telemetry.test_ops_exporter import _admission, _FakeGovernor, _text

if TYPE_CHECKING:
    from pathlib import Path

USED = "pipeshub_embed_rate_limit_used_ratio"
BOUND = "pipeshub_embed_rate_bound"
SUPPLY = "pipeshub_embed_rate_supply_bound_total"


@pytest.fixture(autouse=True)
def _clean() -> None:
    embed_window.reset_windows_for_tests()
    yield
    embed_window.reset_windows_for_tests()


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _supply_bound_window() -> EmbedWindow:
    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(tpm=1_000_000))
    w._w, w._hold = 40, 4.0
    with w.record() as gate:
        for _ in range(40):
            stack = contextlib.AsyncExitStack()
            for _ in range(min(4, w.window)):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            w.note_admitted(0.01, Cost(1, 3_500))
            clock.now += 1.0
            await stack.aclose()
            w.tick()
    return w


def _value(text: str, series: str, **labels: str) -> float:
    for line in text.splitlines():
        if line.startswith(series + "{") and all(f'{k}="{v}"' in line for k, v in labels.items()):
            return float(line.rsplit(" ", 1)[1])
    raise KeyError((series, labels))


def _scrape(tmp_path: Path) -> str:
    stats = {"worker_count": 1, "cpu_utilisation": 0.5, "mem_pressure_raw": 0.4, "admission": _admission("grow", 1, None, {})}
    ox.SnapshotWriter(tmp_path, "indexing", ox.GovernorSource(_FakeGovernor(stats), "indexing")).write()
    return _text(ox.SignalCollector(tmp_path, cache_ttl=0, is_alive=lambda *_: True))


async def test_a_process_with_a_limited_key_exports_its_share_of_the_limit_and_what_holds_it_down(tmp_path: Path) -> None:
    embed_window._WINDOWS["key"] = await _supply_bound_window()
    text = _scrape(tmp_path)
    assert 0.0 < _value(text, USED, service="indexing") < 0.5
    assert _value(text, BOUND, service="indexing", by="records") == 1.0
    assert _value(text, BOUND, service="indexing", by="rate") == 0.0
    assert _value(text, SUPPLY, service="indexing") == 1.0


def test_a_process_without_a_limited_key_exports_nothing_about_it(tmp_path: Path) -> None:
    text = _scrape(tmp_path)
    assert USED not in text and BOUND not in text and SUPPLY not in text
