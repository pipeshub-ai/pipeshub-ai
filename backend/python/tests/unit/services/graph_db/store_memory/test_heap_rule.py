"""QA-N1a-45: the heap floor's rule (deployment/neo4j/ci/heap_rule.py) is a function of the rounds' maximum, exact in integers."""

from __future__ import annotations

import importlib.util
import itertools
import random
import sys
from pathlib import Path

import pytest

from app.services.graph_db.common.store_memory import budget

CI = next(p for p in Path(__file__).resolve().parents if (p / "deployment/neo4j/ci/heap_rule.py").exists()) / "deployment/neo4j/ci"
_spec = importlib.util.spec_from_file_location("heap_rule", CI / "heap_rule.py")
heap_rule = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["heap_rule"] = heap_rule
_spec.loader.exec_module(heap_rule)  # type: ignore[union-attr]

MIB = 1024  # KiB
HEAP = budget.HEAP_FLOOR * MIB
POOL = HEAP * budget.TX_POOL_PERCENT_OF_HEAP // 100
# The replay rounds of the run that decided the gate by 7 MiB (the implementer's) and by -3 KiB (QA's seed 52817), in MiB: the live
# set of the suite-aged store moves this much between rounds of one run.
ROUNDS_IMPLEMENTER = [669, 680, 678, 688, 701, 691, 685, 675, 658, 653]
ROUNDS_QA_52817 = [649, 658, 671, 683, 697, 689, 676, 665, 668, 674]
# What a fresh store sent only the production texts holds (QA-N1a-r6 claim 1a: 126 -> 202 MiB, slope 0.5 MiB/round).
FRESH_PRODUCTION = [126, 158, 181, 190, 195, 198, 200, 201, 201, 202]


def kib(rounds: list[int]) -> list[int]:
    return [r * MIB for r in rounds]


def test_the_verdict_is_the_same_whichever_round_the_run_stops_at() -> None:
    """The rule reads the maximum, so no ordering of the rounds changes it (the old gate read the last one)."""
    for rounds in (ROUNDS_IMPLEMENTER, ROUNDS_QA_52817, FRESH_PRODUCTION):
        verdicts = {heap_rule.check(kib(list(p)), HEAP, POOL).ok for p in itertools.islice(itertools.permutations(rounds), 2000)}
        assert len(verdicts) == 1
    rnd = random.Random(1)
    base = heap_rule.check(kib(ROUNDS_QA_52817), HEAP, POOL)
    for _ in range(200):
        shuffled = ROUNDS_QA_52817[:]
        rnd.shuffle(shuffled)
        assert heap_rule.check(kib(shuffled), HEAP, POOL) == base


def test_the_old_last_round_gate_flipped_on_the_same_rounds() -> None:
    """Documents the defect: judged by the last round (x 1.33 + pool) the verdict depends on where the run happened to stop."""
    def last_round_gate(rounds: list[int]) -> bool:
        return rounds[-1] * MIB * 133 // 100 + POOL <= HEAP

    assert {last_round_gate(ROUNDS_QA_52817[:n]) for n in range(3, 11)} == {True, False}
    assert len({heap_rule.check(kib(ROUNDS_QA_52817[:n]), HEAP, POOL).ok for n in range(5, 11)}) == 1  # from the peak round on: one answer


def test_the_residue_free_measurement_has_room_and_the_suite_aged_one_does_not() -> None:
    """Why the input is a fresh store sent production texts only: the suite-aged live set is test residue the floor does not hold."""
    fresh = heap_rule.check(kib(FRESH_PRODUCTION), HEAP, POOL)
    assert fresh.ok and fresh.need_kib < fresh.heap_kib
    assert not heap_rule.check(kib(ROUNDS_QA_52817), HEAP, POOL).ok


def test_the_boundary_is_exact_to_the_kib() -> None:
    top = (HEAP - POOL) * 3 // 4  # the largest live set with 4 * live <= 3 * (heap - pool)
    assert 4 * top <= 3 * (HEAP - POOL) < 4 * (top + 1)
    assert heap_rule.check([top], HEAP, POOL).ok
    assert not heap_rule.check([top + 1], HEAP, POOL).ok


def test_the_rule_reports_its_spread() -> None:
    v = heap_rule.check(kib(ROUNDS_QA_52817), HEAP, POOL)
    assert (v.live_max_kib, v.live_min_kib, v.rounds) == (697 * MIB, 649 * MIB, 10)
    assert "spread 49152K over 10 rounds" in v.line()


@pytest.mark.parametrize("live,heap,pool", [([], HEAP, POOL), ([0], HEAP, POOL), ([MIB], 0, POOL), ([MIB], HEAP, -1)])
def test_a_missing_measurement_is_refused_not_passed(live: list[int], heap: int, pool: int) -> None:
    with pytest.raises(ValueError):
        heap_rule.check(live, heap, pool)


def test_the_replay_log_is_parsed_and_an_unreadable_pool_is_a_failure(tmp_path: Path) -> None:
    log = "texts=1452\n" + "".join(f"round {i + 1}: live_kib={v * MIB} live={v}MiB antlr=14MiB refused=3\n" for i, v in enumerate(FRESH_PRODUCTION))
    live, heap, pool = heap_rule.parse(log + f"SIZES heap_kib={HEAP} pool_kib={POOL}\nREPLAY texts=1452 rounds=10\n")
    assert (live, heap, pool) == (kib(FRESH_PRODUCTION), HEAP, POOL)
    f = tmp_path / "log.txt"
    f.write_text(log + f"SIZES heap_kib={HEAP} pool_kib={POOL}\n")
    assert heap_rule.main(["x", str(f)]) == 0
    f.write_text(log + f"SIZES heap_kib={HEAP} pool_kib=-1\n")
    assert heap_rule.main(["x", str(f)]) == 2  # the pool could not be read: no measurement, not a pass
    f.write_text(log)
    assert heap_rule.main(["x", str(f)]) == 2
