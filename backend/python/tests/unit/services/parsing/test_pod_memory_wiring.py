"""Wiring of the guard in the parsing service: the Docling state, the reclaimer and the mode."""
from __future__ import annotations

import logging
from unittest.mock import MagicMock

import httpx
import pytest

from app.services.parsing import pod_memory_wiring as pw
from app.services.resource_governor.pod_memory import Mode, ProbeMemoryView
from tests.unit.services.resource_governor.pod_memory_fakes import Clock


class _Snap:
    def __init__(self, limit=4096 * 2**20, raw=1200 * 2**20, adjusted=900 * 2**20, source="mem=cgroup_v2,peek") -> None:
        self.mem_limit_bytes, self.mem_working_set_raw_bytes = limit, raw
        self.mem_working_set_bytes, self.source = adjusted, source


@pytest.mark.asyncio
async def test_the_view_peeks_at_the_probe_it_is_given_and_prefers_the_raw_figure() -> None:
    probe = MagicMock()
    probe.peek.return_value = _Snap()
    reading = await ProbeMemoryView(probe).read()
    assert reading is not None and reading.used_bytes == 1200 * 2**20 and reading.source.startswith("mem=cgroup")
    assert probe.peek.call_count == 1 and probe.snapshot.call_count == 0
    probe.peek.return_value = _Snap(raw=None)
    assert (await ProbeMemoryView(probe).read()).used_bytes == 900 * 2**20
    probe.peek.return_value = _Snap(limit=None)
    assert await ProbeMemoryView(probe).read() is None
    probe.peek.side_effect = OSError
    assert await ProbeMemoryView(probe).read() is None


@pytest.mark.asyncio
async def test_a_memory_read_between_governor_ticks_leaves_the_cpu_window_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.resource_governor import probe as probe_mod

    monkeypatch.setattr(probe_mod, "_resolve_memory", lambda: (4096 * 2**20, 1200 * 2**20, "cgroup_v2"))
    monkeypatch.setattr(probe_mod, "_host_available_memory", lambda: 64 * 2**30)  # the reading adds what the real host lacks
    monkeypatch.setattr(probe_mod, "_resolve_cpu_usage_usec", lambda: (1_000_000, "cgroup_v2"))
    clock = Clock()
    probe = probe_mod.SystemResourceProbe(clock=clock)
    probe.snapshot()
    window = (probe._prev_time, probe._prev_cpu_usec)
    clock.advance(1)
    reading = await ProbeMemoryView(probe).read()
    assert reading is not None and reading.used_bytes == 1200 * 2**20
    assert (probe._prev_time, probe._prev_cpu_usec) == window


@pytest.mark.asyncio
async def test_the_docling_state_is_cached_and_no_answer_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    calls: list[int] = []

    class Client:
        def __init__(self, **_: object) -> None:
            return None
        async def __aenter__(self): return self  # noqa: ANN204
        async def __aexit__(self, *_: object) -> None: ...

        async def get(self, _url: str) -> httpx.Response:
            calls.append(1)
            return httpx.Response(200, json={"status": "healthy", "models_loaded": True, "start_id": "s1", "parse_tasks_in_flight": 2})

    monkeypatch.setattr(pw.httpx, "AsyncClient", Client)
    state = pw.HttpDoclingState("http://x", clock=clock)
    first = await state.view()
    await state.view()
    assert calls == [1] and first.ready and first.models_loaded and first.start_id == "s1" and first.busy is True
    clock.advance(1.1)
    await state.view()
    assert calls == [1, 1]

    class Down(Client):
        async def get(self, _url: str) -> httpx.Response:
            raise httpx.ConnectError("down")

    monkeypatch.setattr(pw.httpx, "AsyncClient", Down)
    clock.advance(2)
    view = await state.view()
    assert not view.ready and not view.models_loaded


@pytest.mark.asyncio
async def test_the_reclaimer_retires_idle_workers_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(pw, "retire_idle_parse_workers", lambda: calls.append("retire") or 1)
    monkeypatch.setattr(pw, "reap_recycled_docling_workers", lambda: calls.append("reap") or 1)
    monkeypatch.setattr(pw, "release_freed_memory", lambda: calls.append("trim"))
    await pw.PoolReclaimer().reclaim()
    assert calls == ["retire", "reap", "trim"]


@pytest.mark.asyncio
async def test_the_guard_is_built_from_the_governors_probe_and_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = MagicMock()
    probe.peek.return_value = _Snap()
    governor = MagicMock()
    governor.memory_view.return_value = ProbeMemoryView(probe)
    guard = await pw.build_pod_memory_guard(
        governor, worker_count=1, logger=logging.getLogger("t"), environ={"PIPESHUB_ROLE": "parsing"}
    )
    assert guard.mode is Mode.ENFORCE
    guard2 = await pw.build_pod_memory_guard(
        governor, worker_count=2, logger=logging.getLogger("t"), environ={"PIPESHUB_ROLE": "parsing"}
    )
    assert guard2.mode is Mode.OBSERVE
    guard3 = await pw.build_pod_memory_guard(governor, worker_count=1, logger=logging.getLogger("t"), environ={})
    assert guard3.mode is Mode.OBSERVE


def test_the_parsing_lifespan_attaches_a_guard() -> None:
    import pathlib

    text = (pathlib.Path(pw.__file__).parents[2] / "parsing_main.py").read_text()
    assert "app.state.pod_memory = await build_pod_memory_guard(" in text
    assert 'content["pod_memory"] = pod_memory.stats()' in text
