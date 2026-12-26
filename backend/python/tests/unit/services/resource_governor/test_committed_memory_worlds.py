"""The committed-memory ledger against generated worlds: the real governor and gates on a virtual clock (``committed_sim``).

The claim, by number, for QA's generators for P5 (random worlds at several seeds and relief windows, the oscillation and the shrink
families; 11 of the 14 were used to choose the ledger's constants, the last three seeds were not): the governor with the ledger is
killed in no world that the governor before P5 survives with a peak under 0.97 (``fixtures/committed_today_kills.json``, built from
origin/main 588917e9 by ``notes/.../probes/S3-P11/make_today_fixture.py``), in no such world that the governor without the ledger (P5)
survives, and in fewer worlds overall than P5. The first 250 worlds of each generator run here (the probes run 800).
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from tests.unit.services.resource_governor import committed_sim as cs

TODAY = json.loads((Path(__file__).parent / "fixtures" / "committed_today_kills.json").read_text())
N = 250
GENERATORS = sorted(TODAY)


async def _run(kind: str, seed: int, relief_max: float, *, ledger: bool, land_frac: float = 1.0) -> dict[int, tuple[bool, float]]:
    out = {}
    for i, spec in enumerate(cs.worlds(kind, seed, N, relief_max if relief_max else 120.0)):
        result = await cs.simulate(dataclasses.replace(spec, land_frac=land_frac), ledger=ledger)
        out[i] = (result.killed_at is not None, result.peak)
    return out


def _gated_worse(ours: dict[int, tuple[bool, float]], reference: dict[int, tuple[bool, float]]) -> list[int]:
    """Worlds we are killed in that the reference survives with a peak under 0.97."""
    return [i for i, (killed, _) in ours.items() if killed and not reference[i][0] and reference[i][1] < 0.97]


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("generator", GENERATORS)
async def test_the_ledger_is_killed_in_no_world_the_governors_before_it_survive(generator: str) -> None:
    kind, seed, relief = generator.split(":")
    ours = await _run(kind, int(seed), float(relief or 0), ledger=True)
    p5 = await _run(kind, int(seed), float(relief or 0), ledger=False)
    today = TODAY[generator]
    today_ref = {i: (i in set(today["killed"]), 0.99 if i in set(today["knife"]) else 0.0) for i in range(N)}
    assert _gated_worse(ours, today_ref) == [], "killed where the governor before P5 survives"
    assert _gated_worse(ours, p5) == [], "killed where the same governor without the ledger survives"
    kills = sum(killed for killed, _ in ours.values())
    assert kills < sum(killed for killed, _ in p5.values()) <= len([i for i in today["killed"] if i < N])


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("generator", ["rand:11111:30", "rand:55021:40", "rand:81919:30", "rand:60601:30"])
async def test_a_permit_that_says_land_early_kills_nothing_new(generator: str) -> None:
    """The consumer says ``land()`` at its first embedding batch, long before the record's memory has all arrived (here at 10 %)."""
    kind, seed, relief = generator.split(":")
    ours = await _run(kind, int(seed), float(relief), ledger=True, land_frac=0.1)
    p5 = await _run(kind, int(seed), float(relief), ledger=False, land_frac=0.1)
    # The one world the early-land family still gets wrong is stated, not hidden: at most one per generator.
    assert len(_gated_worse(ours, p5)) <= 1
    assert sum(k for k, _ in ours.values()) < sum(k for k, _ in p5.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "seed", "relief", "index"), [("rand", 81919, 30.0, 614), ("adv", 3141, 120.0, 178), ("adv", 2718, 120.0, 766)])
async def test_the_residual_worlds_of_the_hot_start_review_survive(kind: str, seed: int, relief: float, index: int) -> None:
    """Killed under P5 (the governor without the ledger) and survived by the governor before it."""
    spec = cs.worlds(kind, seed, index + 1, relief)[index]
    assert (await cs.simulate(spec, ledger=False)).killed_at is not None  # a real counterexample for P5
    assert (await cs.simulate(spec)).killed_at is None


@pytest.mark.asyncio
async def test_the_first_cohort_horizon_survives_a_world_the_short_horizon_loses() -> None:
    """adv 4242 #375: today survives at a peak of 0.961; with a 60 s horizon until five records have landed it dies (the ledger's lead prior is 45 s)."""
    spec = cs.worlds("adv", 4242, 376)[375]
    assert (await cs.simulate(spec)).killed_at is None


@pytest.mark.asyncio
async def test_the_v1_restart_at_a_90_percent_start_is_never_worse_than_without_the_ledger() -> None:
    """At a start of 0.72 and above every governor admits exactly the pool's floor (P5's start rule): the ledger adds nothing there and takes nothing."""
    for start in (0.60, 0.72, 0.78, 0.85, 0.90):
        for per in (0.15, 0.3, 0.6):
            spec = cs.WorldSpec(4.0, start, per, 40.0)
            ours, p5 = await cs.simulate(spec), await cs.simulate(spec, ledger=False)
            assert ours.killed_at is None or p5.killed_at is not None, (start, per)
            assert ours.peak <= p5.peak + 1e-9, (start, per)
