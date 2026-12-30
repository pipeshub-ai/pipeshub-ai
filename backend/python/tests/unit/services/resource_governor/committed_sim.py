"""Admitted-but-not-yet-visible memory, replayed against the real ``ResourceGovernor`` and its real gates on a virtual clock.

One world is a container (6.5 GiB) whose memory is the sum of a schedule of the others' memory (everything that is not this process's
records: a base level and signed steps at given times: a relief, a retake, a spike) and the records this process admits.
Heavy-index records wait without end (the backlog). Every admitted record lands ``per_record`` GiB linearly over
``landing`` seconds and holds it to the end; its permit says ``land()`` when the landing is over (the consumer does the
same at its first embedding batch). Records are admitted through the gate (``AdmissionGate.acquire``), so a ledger that
hangs off the gate sees what the real consumer shows it. Worlds with finishing records, other limits, a light pool, two workers or the
adaptive record tick are ``committed_rsim``.

The governor is driven through its own entry points: ``_startup_brake_once`` at 1/3 and 2/3 of the first interval when the
tree has it, ``_sample_once`` every interval. Demand is reported as saturated, so growth is limited only by the policy.
Deterministic: no clock, no randomness. Uses only the governor's public surface, so the same file runs against the tree
before the change (``PYTHONPATH`` pointing here) and gives the baseline.
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field, replace

from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.feedback import DownstreamFeedback
from app.services.resource_governor.models import Pool, ResourceSnapshot

GIB = 1024 ** 3
LIMIT_GIB = 6.5
STEP = 0.5


@dataclass(frozen=True)
class WorldSpec:
    cpus: float
    start: float  # the others' share of the limit at t=0
    per_record: float  # GiB each admitted record lands
    landing: float  # seconds from admission to fully landed
    steps: tuple[tuple[float, float], ...] = ()  # (time, GiB added to the others' memory from then on)
    horizon: float = 300.0
    land_frac: float = 1.0  # the permit says land() at this share of the landing (the consumer says it at its first embedding batch, early)


@dataclass
class Result:
    start_index_heavy: int
    admitted: int
    peak: float
    killed_at: float | None
    trace: list[tuple[float, str, int]] = field(default_factory=list)
    admitted_by_150: int = 0


class _World:
    def __init__(self, spec: WorldSpec) -> None:
        self.spec = spec
        self.t = 0.0
        self.admitted: list[float] = []

    def used_gib(self) -> float:
        s = self.spec
        others = max(0.0, s.start * LIMIT_GIB + sum(d for t0, d in s.steps if self.t >= t0))  # relief cannot free more than the others held
        return others + sum(s.per_record * min(1.0, (self.t - t0) / s.landing) for t0 in self.admitted)

    def snapshot(self) -> ResourceSnapshot:
        used = int(self.used_gib() * GIB)
        return ResourceSnapshot(
            cpu_quota=self.spec.cpus, cpu_utilisation=0.3, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
            mem_limit_bytes=int(LIMIT_GIB * GIB), mem_working_set_bytes=used, mem_working_set_raw_bytes=used, source="sim",
        )


CPU_CHOICES = (2.0, 3.0, 4.0, 6.0, 8.0, 16.0)


def random_world(rng: random.Random, relief_max: float = 120.0) -> WorldSpec:
    """One world of QA's random family (same draws as ``p5_random_worlds``): a start level, a record size, a landing delay,
    and perhaps one relief by another process at a random time up to ``relief_max``."""
    cpus = rng.choice(CPU_CHOICES)
    start = round(rng.uniform(0.40, 0.99), 3)
    per = round(rng.uniform(0.05, 0.8), 3)
    landing = round(rng.uniform(8.0, 90.0), 1)
    relief_at = rng.choice([None, round(rng.uniform(1.0, relief_max), 1)])
    relief = round(rng.uniform(0.3, 4.0), 2) if relief_at else 0.0
    return WorldSpec(cpus, start, per, landing, ((relief_at, -relief),) if relief_at else ())


def adversarial_world(rng: random.Random) -> WorldSpec:
    """One world of QA's adversarial families (same draws as ``p5_adversarial``): O, another process frees and retakes memory
    every ``d`` seconds; S, a relief and then a real spike that is released again."""
    fam = rng.choice("OS")
    cpus = rng.choice(CPU_CHOICES)
    start = round(rng.uniform(0.70, 0.95), 3)
    per = round(rng.uniform(0.05, 0.6), 3)
    landing = round(rng.uniform(8.0, 80.0), 1)
    t1 = round(rng.uniform(2.0, 40.0), 1)
    r = round(rng.uniform(0.5, 3.5), 2)
    if fam == "O":
        d = round(rng.uniform(5.0, 60.0), 1)
        steps = [(t1 + k * d, -r if k % 2 == 0 else r) for k in range(int(300 / d))]
    else:
        e, h, k = round(rng.uniform(1.0, 30.0), 1), round(rng.uniform(5.0, 60.0), 1), round(rng.uniform(0.5, 2.5), 2)
        steps = [(t1, -r), (t1 + e, k), (t1 + e + h, -k)]
    return WorldSpec(cpus, start, per, landing, tuple(steps))


def worlds(kind: str, seed: int, n: int, relief_max: float = 120.0) -> list[WorldSpec]:
    rng = random.Random(seed)
    return [random_world(rng, relief_max) if kind == "rand" else adversarial_world(rng) for _ in range(n)]


async def simulate(spec: WorldSpec, interval: float = 15.0, *, ledger: bool = True, **governor_kwargs: object) -> Result:
    """Run one world. ``ledger=False`` swaps the governor's ledger for the one that reserves nothing, which is the governor
    as it was before committed memory was accounted (same start rule, same policy)."""
    world = _World(spec)

    class Probe:
        def snapshot(self) -> ResourceSnapshot:
            return world.snapshot()

    governor = ResourceGovernor(
        logger=logging.getLogger("committed_sim"), probe=Probe(), sample_interval=interval, jitter=0.0, clock=lambda: world.t,
        sleep=asyncio.sleep, worker_count=1, reserve_embedding_cpus=True, **{"feedback": DownstreamFeedback(), **governor_kwargs},
    )
    if not ledger:
        from app.services.resource_governor.committed_memory import NoCommittedMemory

        governor._committed = NoCommittedMemory()
    # Demand is saturated: every pool reports blocked acquires every interval, so the policy is limited only by its own rules.
    _drain = governor._drain_all_demand
    governor._drain_all_demand = lambda _d=_drain: {p: replace(d, blocked_acquires=5) for p, d in _d().items()}  # type: ignore[method-assign]
    looks = [interval / 3, 2 * interval / 3] if hasattr(governor, "_startup_brake_once") else []
    samples = [interval * k for k in range(1, int(spec.horizon / interval) + 1)]
    events = sorted([(t, "look") for t in looks] + [(t, "sample") for t in samples])
    gate = governor.gate(Pool.INDEX_HEAVY)
    start_limit = governor.limit(Pool.INDEX_HEAVY)
    permits: list[tuple[float, object]] = []
    peak, killed_at, trace, by_150 = 0.0, None, [], 0

    async def admit() -> None:
        while gate.in_use < gate.limit:
            permit = await gate.acquire(1, timeout=0)
            if permit is None:
                break
            world.admitted.append(world.t)
            permits.append((world.t + spec.landing * spec.land_frac, permit))

    await admit()
    i = 0
    while world.t <= spec.horizon:
        for ready, permit in permits:
            if ready <= world.t:
                permit.land()  # type: ignore[attr-defined]
        while i < len(events) and events[i][0] <= world.t:
            if events[i][1] == "look":
                await governor._startup_brake_once()
            else:
                await governor._sample_once()
            trace.append((events[i][0], events[i][1], governor.limit(Pool.INDEX_HEAVY)))
            i += 1
        await admit()
        ratio = world.used_gib() / LIMIT_GIB
        peak = max(peak, ratio)
        if ratio >= 1.0 and killed_at is None:
            killed_at = world.t
        if world.t <= 150.0:
            by_150 = len(world.admitted)
        world.t += STEP
    governor.close()
    return Result(start_limit, len(world.admitted), round(peak, 3), killed_at, trace, by_150)
