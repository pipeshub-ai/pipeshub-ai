"""T3: generated worlds. Fixed seeds make a run repeatable; a disagreement is shrunk and filed as a regression."""

from __future__ import annotations

import os
import random
from typing import TYPE_CHECKING

from .adversarial import adversarial_world
from .proptest import random_world

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..model import World

GENERATORS: dict[str, Callable[..., World]] = {  # (rng, *, access_limits=True) -> World
    "proptest": random_world,
    "adversarial": adversarial_world,
}


def world_count() -> int:
    """Worlds per generator: 50 on a pull request, PERM_GEN_WORLDS (e.g. 600) in a nightly run."""
    return int(os.environ.get("PERM_GEN_WORLDS", "50"))


def seeds() -> list[int]:
    """PERM_GEN_SEED picks one seed; otherwise the pull-request seed (nightly runs loop over 7, 11 and 2026)."""
    chosen = os.environ.get("PERM_GEN_SEED")
    return [int(chosen)] if chosen else [7]


def generate(kind: str, seed: int, count: int, *, access_limits: bool = True) -> list[World]:
    """``access_limits=False`` gives the worlds as they were before connectors carried an access limit, for a test that
    pins one world of a seed for its shape."""
    rng = random.Random(seed)
    return [GENERATORS[kind](rng, access_limits=access_limits) for _ in range(count)]


def linked(count: int, adversarial: int | None = None) -> list[tuple[str, World]]:
    """Up to ``count`` generated worlds of each generator (first seed) that link a user to a source account, named ``<kind>-<seed>-<index>``;
    of the adversarial generator up to ``adversarial`` when given (its worlds hold about 200 nodes each, the proptest ones about 25)."""
    seed = seeds()[0]
    out: list[tuple[str, World]] = []
    for kind in sorted(GENERATORS):
        found = [(f"{kind}-{seed}-{i}", w) for i, w in enumerate(generate(kind, seed, world_count())) if w.links]
        out += found[:adversarial if kind == "adversarial" and adversarial is not None else count]
    return out
