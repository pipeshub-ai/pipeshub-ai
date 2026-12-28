"""The people lookup's generated-world sweep ends at its time budget, never before its minimum (the nightly sweep asks for 200 worlds; on ArangoDB
one world takes about 6 s, so 200 ran past the 45-minute limit of its shard job)."""
from collections.abc import Callable

from tests.integration.graph_db.people_lookup_support import world_seeds


def _clock(step: float) -> Callable[[], float]:
    now = [0.0]

    def tick() -> float:
        now[0] += step
        return now[0]
    return tick


def test_the_sweep_stops_at_its_budget() -> None:
    assert list(world_seeds(100, 200, budget=60, minimum=3, clock=_clock(10))) == [100 + n for n in range(8)]


def test_the_sweep_runs_its_minimum_whatever_the_budget() -> None:
    assert list(world_seeds(0, 200, budget=0, minimum=3, clock=_clock(1000))) == [0, 1, 2]


def test_a_sweep_that_fits_runs_every_world() -> None:
    assert list(world_seeds(5, 4, budget=300, minimum=3, clock=_clock(1))) == [5, 6, 7, 8]
