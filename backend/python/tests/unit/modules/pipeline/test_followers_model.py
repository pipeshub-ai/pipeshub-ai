# ruff: noqa: ANN201, ANN202
"""TC-5 family (the duplicate-copy enrichment): the reference models of the follower protocol, as tests.

The models live in ``followers_models/`` (self-contained: they import nothing from ``app``). Every step of
each is one store write or read; a process may crash after any step and is redelivered under the handlers'
real rules; at quiescence every copy of a content group must hold the revision's enrichment. The design must
lose 0, and every mutant must lose > 0 (or, for the one cost mutant, waste a pass).

Suites and what they cover:

* TC-5     ``model_r1``  attach and promotion x classify end x entities end x twin delete/reindex x crashes
* TC-5-r2  ``model_r2``  FAILED then success, a copy's own revision change, a concurrent copy sweep, snapshots
* TC-5-r3  ``model_r3``  durable ``followersDue`` + the coordinator sweep, redelivery as the code does it
* TC-5-r4  ``model_r4``  a lost follower message and a failed settle; fenced chain-end clear
* TC-5-r5  ``model_r5``  a poison copy, a failed due-time write, duplicate delivery, cursor fence
* TC-5b    random worlds, N in 1..8 copies, fixed seeds in every run and a fresh printed seed from
           ``DUP_MODEL_SEED`` (the nightly lane)

Size. The exhaustive suites enumerate 3.5 to 5.5 million schedules each (60 to 170 s per variant). The
per-PR run takes every ``STRIDE``-th schedule (a prime, so it does not alias with the enumeration order),
which still kills every mutant by a wide margin. ``DUP_MODEL_FULL=1`` runs all of them (nightly / by hand).

Mutant ids are the slice's (the duplicate-copy enrichment-dedup-enrichment-test-plan.md, "Negative controls"). ``MUTANTS`` maps each
model-level one to its variant and observable; run one with ``pytest -k M38``. A variant a model does not
define is not run on that model.
"""
import os
import random

import pytest

from .followers_models import model_r1 as m1
from .followers_models import model_r2 as m2
from .followers_models import model_r3 as m3
from .followers_models import model_r4 as m4
from .followers_models import model_r5 as m5
from .followers_models import (
    probe_attach,
    probe_failed_then_success,
    probe_lost_follower,
)

pytestmark = pytest.mark.timeout(900)

FULL = os.environ.get("DUP_MODEL_FULL") == "1"
STRIDE = 1 if FULL else 37
SEEDS = (1234567, 777, 1108681498)
FRESH = os.environ.get("DUP_MODEL_SEED")
WORLDS = 20000


def _fresh_seeds():
    return [int(FRESH)] if FRESH else []


def _random4(variant, seed, lose=0.2, fail=0.1, worlds=WORLDS):
    rng = random.Random(seed)
    return sum(m4.random_world4(variant, rng, lose, fail) > 0 for _ in range(worlds))


def _random5(variant, seed, worlds=WORLDS, **kw):
    rng = random.Random(seed)
    return sum(m5.random_world5(variant, rng, **kw) > 0 for _ in range(worlds))


def _exhaustive_with(world, variant):
    """r3's exhaustive suites with another World (r4 or r5): the new rules must not break what r3 proved."""
    original = m3.World
    m3.World = world
    try:
        return m3.exhaustive(variant, STRIDE)
    finally:
        m3.World = original


# ---------------------------------------------------------------- TC-5 (r1 protocol)

def test_revised_design_loses_nothing_exhaustively():
    total, bad, example = m1.exhaustive("REVISED", m1.suite_for("REVISED"), STRIDE)
    assert total > 1000
    assert bad == 0, example


@pytest.mark.parametrize("variant", [v for v in m1.VARIANTS if v != "REVISED"])
def test_each_broken_variant_loses_updates(variant):
    total, bad, _ = m1.exhaustive(variant, m1.suite_for(variant), STRIDE)
    print(f"{variant}: exhaustive schedules={total} lost={bad} (stride {STRIDE})")
    assert bad > 0


def test_review_r1_attach_model():
    counts = probe_attach.attach_counts()
    print(counts)
    for variant in ("V1_arm_before_vrid", "V2_arm_before_final", "V3_arm_after_final"):
        assert counts[variant][1] > 0, variant
    assert counts["NO_CRASH_V1"][1] == 0
    assert counts["FIX"][1] == 0


# ---------------------------------------------------------------- TC-5-r2

def test_r2_design_loses_nothing_exhaustively():
    total, bad, example = m2.exhaustive("REVISED", STRIDE)
    assert total > 1000
    assert bad == 0, example


@pytest.mark.parametrize("variant", ["M_FAILED_CLEARS", "M_NO_REV_CLEAR", "M_UNFENCED_WRITE", "M_RESOLVE_PER_COPY", "M_NO_SWEEP"])
def test_r2_broken_variants_lose_updates(variant):
    rng = random.Random(SEEDS[0])
    lost = sum(m2.random_world(variant, rng) > 0 for _ in range(5000))
    print(f"{variant}: random seed {SEEDS[0]}, 5000 worlds, lost={lost}")
    assert lost > 0


def test_r2_failed_no_due_loses_a_world():
    """the design review's literal fix (FAILED keeps the marker, no due time) alone is not enough: it loses a copy
    in a handful of random worlds (r3 makes the success durable with followersDue)."""
    lost = 0
    for seed in SEEDS:
        rng = random.Random(seed)
        lost += sum(m2.random_world("M_FAILED_NO_DUE", rng) > 0 for _ in range(5000))
    assert lost > 0


def test_r2_design_random_worlds():
    for seed in SEEDS:
        rng = random.Random(seed)
        assert sum(m2.random_world("REVISED", rng) > 0 for _ in range(5000)) == 0


def test_review_r2_failed_then_success():
    counts = probe_failed_then_success.failed_then_success_counts()
    assert counts["r1"] == (70, 41)
    assert counts["KEEP"] == (70, 0)


# ---------------------------------------------------------------- TC-5-r3

def test_r3_design_loses_nothing_exhaustively():
    total, bad, example = m3.exhaustive("REVISED", STRIDE)
    assert total > 1000
    assert bad == 0, example


@pytest.mark.parametrize("variant", ["M_NO_FOLLOWERS_DUE", "M_NO_COORDINATOR_SWEEP", "M_FOLLOWER_NO_REDRIVE"])
def test_r3_broken_variants_lose_updates(variant):
    rng = random.Random(SEEDS[0])
    lost = sum(m3.random_world(variant, rng) > 0 for _ in range(5000))
    exhaustive_lost = m3.exhaustive(variant, STRIDE)[1]
    print(f"{variant}: random lost={lost}, exhaustive (stride {STRIDE}) lost={exhaustive_lost}")
    assert lost + exhaustive_lost > 0


def test_r3_lost_follower_regression():
    """The the design review's r3 probe: 'clear at publish' loses 378 of 5,000 worlds at seed 1234567, FIX 31 (the
    probe's other mutations of the r3 model are what r4 then fixed)."""
    assert probe_lost_follower.lost_worlds("r3", SEEDS[0]) == 378
    assert probe_lost_follower.lost_worlds("FIX", SEEDS[0]) == 31


# ---------------------------------------------------------------- TC-5-r4

@pytest.mark.parametrize("seed", list(SEEDS) + _fresh_seeds())
def test_r4_lost_follower_and_failed_settle_lose_nothing(seed):
    print(f"seed {seed}: REVISED, follower loss 0.2 + settle failure 0.1, {WORLDS} worlds")
    assert _random4("REVISED", seed) == 0


@pytest.mark.parametrize("variant,seeds", [
    ("M_CLEAR_AT_PUBLISH", (SEEDS[0],)),
    ("M_UNFENCED_END_CLEAR", (SEEDS[0],)),
    ("M_SKIP_FAILED_SETTLE", (SEEDS[0],)),
    ("M_CONTINUATION_READS_ATTEMPT", SEEDS[:2]),     # 1 / 1 / 0 of 20,000 at the three seeds
])
def test_r4_broken_clears_lose_updates(variant, seeds):
    lost = [_random4(variant, seed) for seed in seeds]
    print(f"{variant}: lost per seed {lost}")
    assert sum(lost) > 0


def test_r4_survivor_fast_path_clears():
    """M37 survives the model by design (r5 prerequisite 3: a structural test pins it elsewhere)."""
    assert _random4("M_FAST_PATH_CLEARS", SEEDS[0], worlds=5000) == 0


def test_r4_harsher_rates_lose_nothing():
    for seed in (424242,):
        assert _random4("REVISED", seed, lose=0.5, fail=0.3, worlds=5000) == 0
        assert _random4("M_CLEAR_AT_PUBLISH", seed, lose=0.5, fail=0.3, worlds=5000) > 0


def test_r4_world_keeps_r3_exhaustive_suites():
    total, bad, example = _exhaustive_with(m4.World4, "REVISED")
    assert total > 1000
    assert bad == 0, example


# ---------------------------------------------------------------- TC-5-r5

@pytest.mark.parametrize("seed", list(SEEDS) + _fresh_seeds())
def test_r5_poison_copy_and_duplicate_delivery_lose_nothing(seed):
    print(f"seed {seed}: REVISED, loss 0.2, settle failure 0.1, poison copy in 30% of worlds, duplicate delivery 0.1, {WORLDS} worlds")
    assert _random5("REVISED", seed) == 0


def test_r5_poison_copy_does_not_block_the_others():
    """The the design review's r4_poison_copy.py on the r5 World: 6 copies, copy 1 poison, pages of 2."""
    redeliveries, owed = m5.poison_scenario("REVISED")
    assert (redeliveries, owed) == (0, [])
    redeliveries, owed = m5.poison_scenario("M_FAIL_DELIVERY")   # r4's rule: M38
    assert redeliveries == 200 and owed == [0, 2, 3, 4, 5]


def test_r5_two_deliveries_of_one_chain_clear_on_the_cursor():
    """a republish next to a slow original. Fenced on followersAfterKey the clear still lands
    (0 wasted passes); fenced on updatedAt it loses its fence while the flag stands (M39). Neither loses a copy."""
    owed, wasted, due = m5.concurrent_chain_scenario("REVISED", n=6, lag=6)
    assert (owed, wasted, due) == ([], 0, False)
    owed, wasted, due = m5.concurrent_chain_scenario("M_UPDATEDAT_FENCE", n=6, lag=6)
    assert owed == [] and wasted >= 1


def test_r5_as_written_erases_a_followers_due_time():
    """Found porting r5 (see model_r5's docstring): without the CAS on the due-time value, a settle that read
    FAILED erases the due time a follower wrote for a copy it could not settle, once the cursor has passed it."""
    lost = [_random5("R5_AS_WRITTEN", seed) for seed in SEEDS]
    print(f"R5_AS_WRITTEN lost per seed {lost}")
    assert sum(lost) > 0


def test_r5_world_keeps_r3_exhaustive_suites():
    total, bad, example = _exhaustive_with(m5.World5, "REVISED")
    assert total > 1000
    assert bad == 0, example


# ---------------------------------------------------------------- TC-5b (random worlds)

@pytest.mark.parametrize("seed", list(SEEDS[:2]) + _fresh_seeds())
def test_random_worlds_lose_nothing(seed):
    print(f"seed {seed}: r1 protocol, 5000 random worlds (N 1..8, attach and promotion, delete/reindex)")
    lost_worlds, lost, cost_ok = m1.random_worlds("REVISED", random.Random(seed), 5000)
    assert (lost_worlds, lost) == (0, 0)
    assert cost_ok
    rng = random.Random(seed)
    assert sum(m3.random_world("REVISED", rng) > 0 for _ in range(5000)) == 0


# ---------------------------------------------------------------- the mutant table

#: slice mutant id -> (model, variant, observable). "lost": worlds/schedules with a copy not enriched > 0.
#: "cost": wasted passes > 0 with nothing lost. Mutants that are code-level only are not here.
MUTANTS = {
    "M4": ("r1", "M_MARKER_SEPARATE_WRITE", "lost"),
    "M6": ("r1", "M_NO_STALE_REDRIVE", "lost"),
    "M10": ("r1", "M_CLASSIFY_ONLY", "lost"),
    "M13": ("r1", "M_CLEAR_BEFORE_WRITE", "lost"),
    "M14": ("r1", "M_CLEAR_REREADS_STATE", "lost"),
    "M15": ("r2", "M_FAILED_CLEARS", "lost"),
    "M20": ("r2", "M_NO_REV_CLEAR", "lost"),
    "M25": ("r5", "M_FOLLOWER_NO_REDRIVE", "lost"),
    "M26": ("r5", "M_NO_FOLLOWERS_DUE", "lost"),
    "M28": ("r5", "M_NO_COORDINATOR_SWEEP", "lost"),
    "M31": ("r5", "M_CLEAR_AT_PUBLISH", "lost"),
    "M32": ("r5", "M_UNFENCED_END_CLEAR", "lost"),
    "M33": ("r5", "M_SKIP_FAILED_SETTLE", "lost"),
    "M36": ("r5", "M_CONTINUATION_READS_ATTEMPT", "lost"),
    "M38": ("r5", "M_FAIL_DELIVERY", "lost"),
    "M39": ("r5", "M_UPDATEDAT_FENCE", "cost"),
    # not in the slice's list: the loss found in this port (r5 as written, no CAS on the due-time value)
    "M40": ("r5", "R5_AS_WRITTEN", "lost-any-seed"),
}


@pytest.mark.parametrize("mutant", sorted(MUTANTS, key=lambda m: int(m[1:])))
def test_mutant_is_killed(mutant):
    model, variant, kind = MUTANTS[mutant]
    if model == "r1":
        assert m1.exhaustive(variant, m1.suite_for(variant), STRIDE)[1] > 0
    elif model == "r2":
        assert m2.exhaustive(variant, STRIDE)[1] > 0
    elif kind == "cost":
        _, wasted, _ = m5.concurrent_chain_scenario(variant, n=6, lag=6)
        assert wasted > 0
    elif mutant == "M36":
        assert sum(_random5(variant, seed) for seed in SEEDS[:2]) > 0
    elif kind == "lost-any-seed":
        assert sum(_random5(variant, seed) for seed in SEEDS) > 0
    else:
        assert _random5(variant, SEEDS[0]) > 0, f"{mutant} ({variant}) survived the r5 worlds"
