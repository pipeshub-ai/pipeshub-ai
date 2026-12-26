"""The real guard against a simulated pod over long random histories (a sequence model driven through
``PodMemoryGuard`` itself): residue that grows, a pool worker that lingers 60 s, unguarded parses, a Docling restart.

``over`` = an admission where what is resident with no parse running (Docling's models counted) plus every promised
footprint is above the limit. ``false_never`` = a NeverFits for a request a freshly started pod admits.
"""
from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field

import pytest

from app.services.resource_governor.pod_memory import (
    DoclingView,
    Full,
    MemoryReading,
    Mode,
    NeverFits,
    PodMemoryGuard,
    Ticket,
)
from tests.unit.services.resource_governor.pod_memory_fakes import (
    MIB,
    Clock,
    FixedFootprint,
)

FRESH = 1118 * MIB
MODEL = 1024 * MIB
WORKER = 800 * MIB
FOOT = {"small": 1625 * MIB, "long": 1085 * MIB, "docx": 399 * MIB, "xlsx": 938 * MIB}
LIMITS = [3584, 4096, 4608, 5120, 6144, 8192]


@dataclass
class Pod:
    limit: int
    lanes: bool
    clock: Clock
    residue: int = 0
    worker_until: float = 0.0
    docling_up: bool = True
    docling_id: int = 0
    running: list = field(default_factory=list)  # [ticket|None, footprint, start, duration, allocated_fraction]

    def used(self) -> int:
        now = self.clock()
        worker = WORKER if now < self.worker_until else 0
        parse = sum(int(f * (min(1.0, (now - s) / max(d, 1.0)))) for _, f, s, d, *_ in self.running)
        return (FRESH + self.residue if self.docling_up else 300 * MIB) + worker + parse

    def quiet_resident(self) -> int:
        return FRESH + self.residue


class SimView:
    def __init__(self, pod: Pod) -> None:
        self.pod = pod

    async def read(self) -> MemoryReading:
        await asyncio.sleep(0)
        return MemoryReading(self.pod.limit, self.pod.used(), "mem=cgroup_v2")


class SimDocling:
    def __init__(self, pod: Pod) -> None:
        self.pod = pod

    async def view(self) -> DoclingView:
        return DoclingView(self.pod.docling_up, self.pod.docling_up, str(self.pod.docling_id))


class SimReclaimer:
    def __init__(self, pod: Pod) -> None:
        self.pod = pod

    async def reclaim(self) -> None:
        if not self.pod.lanes:  # the default pool retires its idle worker; the lanes pool cannot
            self.pod.worker_until = 0.0


async def _run(seed: int, steps: int, concurrency: int, lanes: bool, rule_a: bool = False) -> tuple[int, int, int]:
    rnd = random.Random(seed)
    clock = Clock()
    pod = Pod(rnd.choice(LIMITS) * MIB, lanes, clock)
    guard = PodMemoryGuard(
        SimView(pod), FixedFootprint(FOOT), SimReclaimer(pod), SimDocling(pod), mode=Mode.ENFORCE, clock=clock,
    )
    if rule_a:
        _break_with_idle(guard)
    over = false_never = admitted = 0
    for _ in range(steps):
        clock.advance(rnd.choice([0.5, 1, 5, 20, 40, 70]))
        # finish what is due
        for entry in list(pod.running):
            ticket, foot, start, dur = entry[:4]
            if clock() - start >= dur:
                pod.running.remove(entry)
                if ticket is not None:
                    ticket.release()
                if foot in (FOOT["long"],):
                    pod.worker_until = clock() + 60
                if foot in (FOOT["small"],):
                    pod.residue = min(850 * MIB, pod.residue + rnd.choice([0, 0, 40, 120]) * MIB)
        roll = rnd.random()
        if roll < 0.04:  # Docling restarts: residue gone, down for a moment
            pod.docling_up, pod.residue = False, 0
            pod.docling_id += 1
            clock.advance(rnd.choice([1, 5, 15]))
            pod.docling_up = True
        if roll > 0.9 and len(pod.running) < concurrency:  # an unguarded parse (text, markdown)
            token = guard.begin_unguarded()
            pod.running.append([_Done(token), 500 * MIB, clock(), rnd.choice([5, 30]), 0])
        if len(pod.running) >= concurrency:
            continue
        reader = rnd.choice(list(FOOT))
        result = await guard.admit(reader, 1, None)
        if isinstance(result, Ticket):
            admitted += 1
            promised = sum(e[1] for e in pod.running if not isinstance(e[0], _Done)) + FOOT[reader]
            if pod.quiet_resident() + promised > pod.limit:
                over += 1
            pod.running.append([result, FOOT[reader], clock(), rnd.choice([20, 60, 150]), 0])
        elif isinstance(result, NeverFits):
            if FRESH + FOOT[reader] + max(256 * MIB, int(pod.limit * 0.05)) <= pod.limit:
                false_never += 1
    for e in pod.running:
        if isinstance(e[0], _Done):
            e[0].done()
    return admitted, over, false_never


class _Done:
    def __init__(self, token) -> None:
        self.token = token

    def release(self) -> None:
        self.token.done()

    def done(self) -> None:
        self.token.done()


def _break_with_idle(guard: PodMemoryGuard) -> None:
    """Control: a lowest-ever baseline instead of a generation-checked settled reading."""
    original = guard._decide
    state = {"idle": None}

    async def decide(footprint: int, *, measured: bool = True, key: object = None):  # noqa: ANN202
        reading = await guard._read()
        if reading is None:
            return await original(footprint, measured=measured, key=key)
        idle = reading.used_bytes if state["idle"] is None else min(state["idle"], reading.used_bytes)
        state["idle"] = idle
        with guard._lock:
            tickets = guard._tickets
        occupied = max(reading.used_bytes, idle + tickets)
        if occupied + footprint + max(256 * MIB, int(reading.limit_bytes * 0.05)) <= reading.limit_bytes:
            return guard._issue(footprint)
        return Full(footprint, occupied, reading.limit_bytes)

    guard._decide = decide  # type: ignore[method-assign]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [31337, 271828, 1618033])
@pytest.mark.parametrize(("concurrency", "lanes"), [(1, False), (2, False), (3, True), (2, True)])
async def test_the_rule_never_overbooks_and_never_fails_a_fit_for_good(seed: int, concurrency: int, lanes: bool) -> None:
    admitted, over, false_never = await _run(seed, 1500, concurrency, lanes)
    assert admitted > 50
    assert over == 0
    assert false_never == 0


@pytest.mark.asyncio
async def test_the_lowest_ever_baseline_rule_overbooks() -> None:
    # Control: the same worlds under the lowest-ever-baseline rule do over-admit
    total = 0
    for seed in (31337, 271828, 1618033, 7, 8, 9):
        _, over, _ = await _run(seed, 1500, 3, True, rule_a=True)
        total += over
    assert total > 0
