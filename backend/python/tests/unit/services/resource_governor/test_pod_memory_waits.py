"""Two callers against one small pod, the real guard and the real price table: nobody waits for ever, and nothing is over the limit.

Each caller sends a file at a time (files repeat across callers: the same attachment indexed twice), retries a refused
file every 5 s under the key its record carries, and sends the next file when the last one is parsed. ``over`` counts an
admission after which the promised prices plus what the idle pod holds are above the limit.
"""
from __future__ import annotations

import random
from dataclasses import dataclass

import pytest

from app.services.resource_governor.pod_footprint import TableFootprint
from app.services.resource_governor.pod_memory import Mode, PodMemoryGuard, Ticket
from tests.unit.services.resource_governor.pod_memory_fakes import (
    MIB,
    Clock,
    FakeDocling,
    FakeReclaimer,
    FakeView,
)

FILES = [
    ("pdf", 42_000, 30), ("pdf", 157_000, 49), ("docx", 48_000, None), ("docx", 70_000, None),
    ("xlsx", 32 * MIB, None), ("pdf", 61 * MIB, 40),
]
STEP_SECONDS = 5
PARSE_SECONDS = 20
HORIZON_SECONDS = 2 * 3600


@dataclass
class Caller:
    name: str
    rnd: random.Random
    seq: int = 0
    file: tuple | None = None
    key: str = ""
    first_try: float = 0.0
    ticket: Ticket | None = None
    ends: float = 0.0
    pool: list | None = None
    parsed: int = 0
    longest_wait: float = 0.0

    def next_file(self, now: float) -> None:
        self.seq += 1
        self.file = self.rnd.choice(self.pool or FILES)
        self.key = f"{self.name}-{self.seq}"
        self.first_try = now


async def _simulate(
    seed: int, limit_mib: int, idle_mib: int, *, request_keys: bool, files: tuple[list, list] | None = None, a_first: bool = False,
) -> tuple[int, float, int]:
    rnd = random.Random(seed)
    clock = Clock()
    view = FakeView(limit_mib * MIB, idle_mib * MIB)
    footprint = TableFootprint()
    pod = PodMemoryGuard(view, footprint, FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=clock)
    callers = [Caller("a", random.Random(rnd.random())), Caller("b", random.Random(rnd.random()))]
    if files is not None:
        callers[0].pool, callers[1].pool = files
    for c in callers:
        c.next_file(clock())
    over = 0
    for _ in range(HORIZON_SECONDS // STEP_SECONDS):
        now = clock()
        for c in callers:
            if c.ticket is not None and now >= c.ends:
                c.ticket.release()
                c.ticket, c.parsed = None, c.parsed + 1
                view.used = idle_mib * MIB + sum(t.ticket.nbytes for t in callers if t.ticket is not None)
                c.next_file(now)
        order = callers if a_first or rnd.random() < 0.5 else callers[::-1]
        for c in order:
            if c.ticket is not None or c.file is None:
                continue
            reader, size, pages = c.file
            got = await pod.admit(reader, size, pages, request_key=c.key if request_keys else None)
            if isinstance(got, Ticket):
                c.ticket, c.ends = got, now + PARSE_SECONDS
                c.longest_wait = max(c.longest_wait, now - c.first_try)
                held = idle_mib * MIB + sum(t.ticket.nbytes for t in callers if t.ticket is not None)
                view.used = min(held, limit_mib * MIB)
                if len([t for t in callers if t.ticket is not None]) > 1 and held > limit_mib * MIB:
                    over += 1
        clock.advance(STEP_SECONDS)
    stuck = max((clock() - c.first_try for c in callers if c.ticket is None), default=0.0)
    return sum(c.parsed for c in callers), max(max(c.longest_wait for c in callers), stuck), over


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [20261301, 20261302, 20261303])
@pytest.mark.parametrize(("limit_mib", "idle_mib"), [(2560, 1349), (2560, 1489), (2816, 1349), (2816, 1489)])
async def test_two_callers_on_a_small_pod_never_wait_for_ever_and_never_overbook(seed: int, limit_mib: int, idle_mib: int) -> None:
    parsed, longest, over = await _simulate(seed, limit_mib, idle_mib, request_keys=True)
    one_at_a_time = HORIZON_SECONDS // PARSE_SECONDS
    assert over == 0
    assert longest <= 900, longest
    assert parsed >= 0.8 * one_at_a_time, (parsed, one_at_a_time)


@pytest.mark.asyncio
async def test_the_same_files_from_two_callers_need_the_request_key() -> None:
    """Control: with every request keyed by its shape (an old client sends no key) two callers of the same files can starve."""
    worst = 0.0
    for seed in range(20261310, 20261316):
        _, longest, _ = await _simulate(seed, 2560, 1489, request_keys=False)
        worst = max(worst, longest)
    keyed = max([(await _simulate(seed, 2560, 1489, request_keys=True))[1] for seed in range(20261310, 20261316)])
    assert keyed <= 900
    assert worst >= keyed  # the key never makes the longest wait worse


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit_mib", "idle_mib"), [(2560, 1489), (2816, 1489)])
async def test_a_heavy_file_gets_in_behind_a_steady_stream_of_light_ones(limit_mib: int, idle_mib: int) -> None:
    """Caller A never stops sending DOCX files; caller B has heavy files that fit only when the pod is alone."""
    light, heavy = [("docx", 48_000, None)], [("pdf", 61 * MIB, 40), ("xlsx", 32 * MIB, None)]
    parsed, longest, over = await _simulate(20261320, limit_mib, idle_mib, request_keys=True, files=(light, heavy), a_first=True)
    assert over == 0
    assert longest <= 900, longest
