"""Fakes for the pod memory guard tests: a view whose ``read`` yields, a reclaimer, a Docling state, a clock."""
from __future__ import annotations

import asyncio

from app.services.resource_governor.pod_memory import DoclingView, MemoryReading

MIB = 2**20

# Probe-unit figures from the parse-pod bench (tests/perf/parse_bench/pod_memory): the working set a pod read in a Linux container.
SETTLED_WARM = 1118 * MIB
SETTLED_AFTER_DOCLING = 1442 * MIB
SETTLED_AFTER_DOCX = 1589 * MIB
POOL_IN_PARSE_PEAK = 2181 * MIB


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeView:
    """``read`` yields to the loop, so concurrent admits really interleave."""

    def __init__(self, limit: int, used: int, source: str = "mem=cgroup_v2,cpu=cgroup_v2") -> None:
        self.limit, self.used, self.source = limit, used, source
        self.own: int | None = None  # the pod's own usage when ``used`` holds a host shortfall too
        self.reads = 0
        self.blind = False

    async def read(self) -> MemoryReading | None:
        await asyncio.sleep(0)
        self.reads += 1
        if self.blind:
            return None
        return MemoryReading(self.limit, self.used, self.source, self.own)


class FakeReclaimer:
    def __init__(self, on_reclaim=None) -> None:
        self.calls = 0
        self._on = on_reclaim

    async def reclaim(self) -> None:
        self.calls += 1
        if self._on is not None:
            self._on()


class FakeDocling:
    def __init__(self, ready: bool = True, loaded: bool = True, start_id: str | None = "a") -> None:
        self.state = DoclingView(ready, loaded, start_id)
        self.hang = False

    async def view(self) -> DoclingView:
        if self.hang:
            await asyncio.sleep(10)
        return self.state


class FixedFootprint:
    def __init__(self, table: dict[str, int], unmeasured: tuple[str, ...] = (), measured_max: int = 2**62) -> None:
        self.table = table
        self.unmeasured = unmeasured
        self.measured_max = measured_max

    def peak_bytes(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> int | None:
        return self.table.get(reader or "")

    def measured(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> bool:
        return reader not in self.unmeasured and size_bytes <= self.measured_max
