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


def linked(count: int) -> list[tuple[str, World]]:
    """Up to ``count`` generated worlds of each generator (first seed) that link a user to a source account, named ``<kind>-<seed>-<index>``."""
    seed = seeds()[0]
    out: list[tuple[str, World]] = []
    for kind in sorted(GENERATORS):
        found = [(f"{kind}-{seed}-{i}", w) for i, w in enumerate(generate(kind, seed, world_count())) if w.links]
        out += found[:count]
    return out


def _link_traits(world: World) -> set[tuple[str, object]]:
    """What can change a linked user's answer, per link: the user's own standing in the org and the link's connector, where the account's
    grants reach (inside the connector, outside it, through its groups), whether the account is shared or foreign, and the connector's limit."""
    people = {p.id: p for p in world.principals}
    connector = {n.id: n.connector or n.id for n in world.nodes}
    out: set[tuple[str, object]] = set()
    for k in world.links:
        groups = {m.group for m in world.memberships if m.member == k.source and m.type == "USER"}
        inside = {g.grantee for g in world.grants if connector.get(g.node) == k.connector}
        outside = {g.grantee for g in world.grants if connector.get(g.node) not in (None, k.connector)}
        out |= {
            ("user_in_org", people[k.user].org_member),
            ("user_gated", any(g.who == k.user and g.app == k.connector for g in world.gates)),
            ("user_granted_inside", k.user in inside),
            ("account_granted_inside", k.source in inside),
            ("account_granted_outside", k.source in outside),
            ("account_group_granted_inside", bool(groups & inside)),
            ("account_shared", sum(1 for x in world.links if x.source == k.source) > 1),
            ("account_foreign", bool(people[k.source].member_of or people[k.source].org)),
            ("user_linked_twice", sum(1 for x in world.links if x.user == k.user) > 1),
            ("connector_limit", world.node(k.connector).access_limit),
        }
    return out


def linked_cover(proptest: int = 0) -> list[tuple[str, World]]:
    """The fewest generated worlds (first seed, as ``linked``) that together hold every link trait the linked worlds of every generator hold,
    with at least one world of each generator: the database suites check these instead of ``linked(n)``, whose worlds repeat the same traits.
    With ``proptest``, also the first that many linked proptest worlds (about 25 nodes each, so cheap): their random shapes are coverage the
    traits do not measure."""
    pool = [(f"{kind}-{seed}-{i}", w) for seed in seeds()[:1] for kind in sorted(GENERATORS)
            for i, w in enumerate(generate(kind, seed, world_count())) if w.links]
    traits = [_link_traits(w) for _, w in pool]
    need = set().union(*traits) | {("kind", kind) for kind in GENERATORS}
    traits = [t | {("kind", name.split("-")[0])} for t, (name, _) in zip(traits, pool, strict=True)]
    picked: list[int] = []
    while need:
        best = max((i for i in range(len(pool)) if i not in picked), key=lambda i: (len(traits[i] & need), -i))
        picked.append(best)
        need -= traits[best]
    extra = [i for i, (name, _) in enumerate(pool) if name.startswith("proptest-")][:proptest]
    return [pool[i] for i in sorted({*picked, *extra})]
