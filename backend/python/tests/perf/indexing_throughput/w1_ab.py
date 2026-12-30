"""Decision, pair-validity and disk rules of the W1 store-level A/B (stage 1).

Pure functions, no I/O: the store-level driver calls them, and the self-tests in
``tests/unit/perf_tools/test_w1_ab_rule.py`` pin them.

The A/B compares the CPU a vector store burns per 1k points when each record's membership is rewritten once after its
write (arm *off*, today) against no rewrite (arm *on*). A pair is one *off* run and one *on* run on the same seed;
its delta is ``cpu_per_1k(off) - cpu_per_1k(on)``.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

PAIRS = 6  # fixed number of valid pairs; nothing passes before it
MATERIALITY = 0.05  # CPU-s per 1k: a saving below this is not worth the code it would need (a choice, not a property of the test)
PASS_SE_FACTOR = 2.0  # pass needs mean - 2 SE > 0 at PAIRS
FUTILITY_T = {
    3: 2.92,
    4: 2.35,
    5: 2.13,
}  # one-sided 95% t quantiles by pairs so far (degrees of freedom = pairs - 1)
LOAD_LIMIT = 9.0  # one-minute load average, before and after both arms of a pair
MAX_RETRIES = 2  # per pair
DISK_FLOOR_GB = 25.0
GB_PER_CELL = (
    0.9  # estimate for 100k x 1,536-d; the driver logs the measured size of every cell
)


@dataclass(frozen=True)
class Decision:
    """``outcome`` is ``continue``, ``pass`` or ``fail``; ``reason`` names the rule that fired."""

    outcome: str
    reason: str
    pairs: int
    mean: float | None
    se: float | None


def _mean_se(deltas: Sequence[float]) -> tuple[float, float]:
    n = len(deltas)
    return statistics.fmean(deltas), statistics.stdev(deltas) / math.sqrt(n)


def decide(deltas: Sequence[float], *, materiality: float = MATERIALITY) -> Decision:
    """The rule over the valid pairs so far.

    Fewer than 3 pairs: continue. From 3 to 5: FAIL by futility when even the optimistic end of the interval,
    ``mean + t * SE``, is below the materiality threshold; otherwise continue. At 6: pass only when ``mean - 2 SE > 0`` and ``mean >= materiality``,
    else FAIL (a saving that is significant but below the materiality threshold also fails). More than 6 is a caller error.
    """
    n = len(deltas)
    if n > PAIRS:
        raise ValueError(f"at most {PAIRS} pairs, got {n}")
    if n < 3:
        return Decision("continue", "fewer_than_3_pairs", n, None, None)
    mean, se = _mean_se(deltas)
    if n < PAIRS:
        if mean + FUTILITY_T[n] * se < materiality:
            return Decision("fail", "futility", n, mean, se)
        return Decision("continue", "undecided", n, mean, se)
    if mean - PASS_SE_FACTOR * se > 0 and mean >= materiality:
        return Decision("pass", "significant_and_material", n, mean, se)
    if mean - PASS_SE_FACTOR * se > 0:
        return Decision("fail", "significant_but_below_materiality", n, mean, se)
    return Decision("fail", "mean_minus_2se_not_positive", n, mean, se)


def run_sequence(
    deltas: Sequence[float], *, materiality: float = MATERIALITY
) -> Decision:
    """Feed the valid pairs one at a time, as the driver does, and return the first decision that is not ``continue`` (or the last one)."""
    last = Decision("continue", "fewer_than_3_pairs", 0, None, None)
    for n in range(1, len(deltas) + 1):
        last = decide(deltas[:n], materiality=materiality)
        if last.outcome != "continue":
            return last
    return last


def pair_valid(load_1min: Sequence[float], *, limit: float = LOAD_LIMIT) -> bool:
    """A pair is valid only if every one-minute load reading (before and after both arms) is at most ``limit``.

    Deliberately takes no measurement of the outcome: discarding pairs whose arms differ would narrow the SE the rule divides by.
    """
    if not load_1min:
        return False
    return all(x <= limit for x in load_1min)


def pair_action(valid: bool, retries_used: int) -> str:
    """``accept`` a valid pair, ``retry`` an invalid one while retries remain, else ``not_decided`` (no further loop)."""
    if valid:
        return "accept"
    return "retry" if retries_used < MAX_RETRIES else "not_decided"


def disk_budget_gb(
    cells: int,
    retry_allowance: int,
    *,
    gb_per_cell: float = GB_PER_CELL,
    floor: float = DISK_FLOOR_GB,
) -> float:
    """Free space the series needs before it starts: the floor plus the SUM of its cells (a deleted collection frees the VM, not the host at once)."""
    return floor + (cells + retry_allowance) * gb_per_cell


class DiskGuard:
    """Stops the series, not only the cell, once free space falls below the floor.

    ``free_gb`` is injected (a fake in tests, ``shutil.disk_usage`` in the driver). Once ``check`` has seen too little
    space, ``stopped`` stays true and every later ``check`` answers False.
    """

    def __init__(
        self, free_gb: Callable[[], float], floor: float = DISK_FLOOR_GB
    ) -> None:
        self._free_gb = free_gb
        self.floor = floor
        self.stopped = False
        self.last_free_gb: float | None = None

    def check(self) -> bool:
        if self.stopped:
            return False
        self.last_free_gb = self._free_gb()
        if self.last_free_gb < self.floor:
            self.stopped = True
            return False
        return True
