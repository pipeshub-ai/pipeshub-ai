"""A restart into a container that is already full, replayed against the real ``ResourceGovernor`` on a virtual clock.

A process restarts into a cgroup already at ``start`` of its 6.5 GiB limit (a restart loop seen in a soak: 97 % idle, 2.4 GiB to 6.5 GiB inside
75 s of every restart). Heavy-index records wait without end (the 83-part backlog). Every admitted record lands its
working set (``per_record`` GiB) linearly over ``landing`` seconds and holds it for the whole horizon (a part takes
minutes). Admission follows the INDEX_HEAVY limit at once: a limit only bounds new admissions, admitted work is never
recalled. The governor is driven through its own entry points: ``_startup_brake_once`` at 1/3 and 2/3 of the first
interval, ``_sample_once`` every interval. Demand is reported as saturated every interval, so growth is limited only by
the policy. At ``relief_at`` another process of the cgroup frees ``relief`` GiB. Deterministic.
"""
from __future__ import annotations

import asyncio
import logging

from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import DownstreamFeedback
from app.services.resource_governor.models import Pool, PoolDemand, ResourceSnapshot

GIB = 1024 ** 3
LIMIT_GIB = 6.5


class World:
    def __init__(self, start: float, per_record: float, landing: float, relief_at: float | None, relief: float, cpus: float) -> None:
        self.t = 0.0
        self.base = start * LIMIT_GIB
        self.per_record, self.landing, self.cpus = per_record, landing, cpus
        self.admitted: list[float] = []
        self.relief_at, self.relief = relief_at, relief

    def used_gib(self) -> float:
        base = max(0.0, self.base - (self.relief if self.relief_at is not None and self.t >= self.relief_at else 0.0))  # relief cannot free more than the others held
        return base + sum(self.per_record * min(1.0, (self.t - t0) / self.landing) for t0 in self.admitted)

    def snapshot(self) -> ResourceSnapshot:
        used = int(self.used_gib() * GIB)
        return ResourceSnapshot(
            cpu_quota=self.cpus, cpu_utilisation=0.3, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
            mem_limit_bytes=int(LIMIT_GIB * GIB), mem_working_set_bytes=used, mem_working_set_raw_bytes=used, source="sim",
        )


async def simulate(
    start: float, per_record: float, *, landing: float = 40.0, horizon: float = 240.0, relief_at: float | None = None,
    relief: float = 0.0, interval: float = 15.0, cpus: float = 8.0,
) -> dict:
    world = World(start, per_record, landing, relief_at, relief, cpus)

    class Probe:
        def snapshot(self) -> ResourceSnapshot:
            return world.snapshot()

    governor = ResourceGovernor(
        logger=logging.getLogger("sim"), probe=Probe(), sample_interval=interval, jitter=0.0, clock=lambda: world.t,
        sleep=asyncio.sleep, worker_count=1, reserve_embedding_cpus=True, feedback=DownstreamFeedback(),
    )
    governor._drain_all_demand = lambda: {p: PoolDemand(blocked_acquires=5) for p in Pool}  # type: ignore[method-assign]
    events = sorted([(interval / 3, "look"), (2 * interval / 3, "look")] + [(interval * k, "sample") for k in range(1, int(horizon / interval) + 1)])
    start_limit = governor.limit(Pool.INDEX_HEAVY)
    peak, killed_at, trace, first_sample_ratio = 0.0, None, [], None

    def admit() -> None:
        while len(world.admitted) < governor.limit(Pool.INDEX_HEAVY):
            world.admitted.append(world.t)

    admit()
    i = 0
    while world.t <= horizon:
        while i < len(events) and events[i][0] <= world.t:
            if events[i][1] == "look":
                await governor._startup_brake_once()
            else:
                await governor._sample_once()
            trace.append((events[i][0], events[i][1], governor.limit(Pool.INDEX_HEAVY)))
            if events[i][1] == "sample" and first_sample_ratio is None:
                first_sample_ratio = round(world.used_gib() / LIMIT_GIB, 4)
            i += 1
        admit()
        ratio = world.used_gib() / LIMIT_GIB
        peak = max(peak, ratio)
        if ratio >= 1.0 and killed_at is None:
            killed_at = world.t
        world.t += 0.5
    governor.close()
    return {"start_index_heavy": start_limit, "admitted": len(world.admitted), "peak": round(peak, 4), "killed_at": killed_at, "trace": trace,
            "first_sample_ratio": first_sample_ratio}
