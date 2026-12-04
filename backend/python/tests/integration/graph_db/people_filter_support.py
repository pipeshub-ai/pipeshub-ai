"""The people filter on a real store, one body for every store, held to the reference model.

Each ``check_*`` takes a ``Store``: ``load(world)`` writes an oracle world through the provider (``seed_into``) and
``scope(world, org, user, clauses, accessible)`` answers the filter for that org and token user as a search does:
``resolve_people_refs`` names the people, and the record-filter engine (``engine_answer``) finds their records inside
what the store's own access check lets the user read. ``accessible`` is the caller's readable map as the reference
model computes it (``v-<record>`` -> record); the engine does not take it, so every answer is also a check that the
store and the model agree on what the user reads.
"""
from __future__ import annotations

import os
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE
from app.modules.retrieval.people_filter import resolve_people_refs
from app.modules.retrieval.record_filter.engine import (
    Engine,
    RecordFilterTooBroad,
    engine_input,
)
from app.modules.retrieval.record_filter.kinds import PeopleKind
from app.services.graph_db.common.record_filter_spec import PeopleSpec
from tests.unit.modules.retrieval.people_oracle import (
    ROLE_EDGES,
    allowed,
    build_spec_world,
    generated_world,
    token,
)
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    K2,
    LENA,
    MEI,
    ORG_A,
    ORG_B,
    PRIYA,
    PRIYA_B_PERSON,
    S1,
    S2,
    SAM,
    SAM_B_PERSON,
    SHARED_KEY,
    Edge,
    World,
    _rec,
    _user,
    shared_key_world,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

PRIYA_A_PERSON, P3, L1 = "p-priya-acme", "P3", "L1"
HIDDEN = "p-hidden"
# Generated worlds per run: 3 on a pull request, 200 nightly (backend-matrix.yml, pg-runtime.yml).
WORLD_COUNT = int(os.environ.get("PEOPLE_WORLD_SEEDS") or 3)
# The first seed; the nightly run sets a fresh one, a pull request runs the same worlds every time.
FIRST_SEED = int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0)


@dataclass(frozen=True)
class PeopleScope:
    """A people filter's answer: the matching virtual record ids the user reads, or ``error`` (too broad)."""

    virtual_ids: frozenset[str] | None
    error: str | None = None


async def engine_answer(provider: Any, org_id: str, user: str, clauses: list[dict]) -> PeopleScope:  # noqa: ANN401
    """The people filter as a search answers it: the clauses' people, then the engine as ``user`` (a graph key; its
    token id is ``people_oracle.token``) in ``org_id``. The caller binds the org where the store needs it."""
    refs = await resolve_people_refs(provider, org_id=org_id, user_id=token(user), clauses=clauses)
    if refs is None:
        return PeopleScope(frozenset())
    reader = await provider.get_user_by_user_id(token(user), raise_on_error=True, org_id=org_id)
    user_key = str((reader or {}).get("_key") or (reader or {}).get("id") or "")
    inp = await engine_input(
        provider, org_id=org_id, user_key=user_key, kinds=[PeopleKind(PeopleSpec.from_ref(r)) for r in refs], filters={},
        time_range=None, scopes=(), excluded=frozenset(), user_id=token(user),
        indexes_ready=bool(await provider.record_filter_indexes_ready()),
    )
    try:
        return PeopleScope(frozenset(await Engine(provider, inp).run()))
    except RecordFilterTooBroad:
        return PeopleScope(None, TOO_BROAD_MESSAGE)


class Store(Protocol):
    """``scope``'s ``user`` is the graph key of the token user; the store passes that user's token id (``people_oracle.token``)."""

    async def load(self, world: World) -> None: ...

    async def clear(self, world: World) -> None: ...

    async def scope(self, world: World, org: str, user: str, clauses: list[dict], accessible: dict[str, str]) -> PeopleScope: ...


def readable(world: World, org: str, user: str) -> dict[str, str]:
    return {f"v-{r}": r for r in allowed(world, org, user, people=None, time_range=None)}


def vids(records: set[str]) -> frozenset[str]:
    return frozenset(f"v-{r}" for r in records)


def people_world() -> World:
    """The spec world, plus an org A person node of Priya's email (author of P3) and an org A record (L1) whose author
    edges point at org B's Sam and org B's person node of Priya's email."""
    world = build_spec_world()
    world.person_nodes[PRIYA_A_PERSON] = _user(PRIYA_A_PERSON, ORG_A, "Priya@Acme.test")
    world.records[P3] = _rec(P3, ORG_A, "WEBPAGE", 5000, 5000)
    world.records[L1] = _rec(L1, ORG_A, "FILE", 1800, 1800)
    world.edges += [
        Edge("records", P3, "person", PRIYA_A_PERSON, "AUTHORED_BY"),
        Edge("records", L1, "users", SAM, "AUTHORED_BY"),
        Edge("records", L1, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
    ]
    world.grants += [{"kind": "org", "org": ORG_A, "record": P3}, {"kind": "org", "org": ORG_A, "record": L1}]
    return world


def hidden_world(unreadable: int) -> World:
    """The spec world plus an org A person who authored K2 (only Mei reads it) and ``unreadable`` more records nobody
    reads, and Lena as the author of the same ``unreadable`` records plus P2."""
    world = build_spec_world()
    world.person_nodes[HIDDEN] = _user(HIDDEN, ORG_A, "hidden@outside.test")
    world.edges.append(Edge("records", K2, "person", HIDDEN, "AUTHORED_BY"))
    for n in range(unreadable):
        rid = f"H{n:03d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 8000 + n, 8000 + n)
        world.edges += [Edge("records", rid, "person", HIDDEN, "AUTHORED_BY"), Edge("records", rid, "person", LENA, "AUTHORED_BY")]
    return world


def _clauses(world: World, org: str, user: str) -> Iterator[list[dict]]:
    """Every one-clause filter over the world's people and a few roles, then pairs of them."""
    nodes = {**world.users, **world.person_nodes}
    roles = [["author"], ["creator"], ["editor"], ["mentioned"], ["assignee"], ["author", "creator"]]
    selectors: list[dict] = [{"ids": [i]} for i in sorted(nodes)]
    selectors += [{"emails": sorted({n["email"].lower() for n in nodes.values()})[:3]}, {"self": True}, {"ids": ["u-nobody", "a/b"]}]
    singles = [{"roles": r, **s} for r in roles for s in selectors]
    yield from ([c] for c in singles)
    yield [{"roles": ["author"], "ids": [PRIYA]}, {"roles": ["editor"], "ids": [ARJUN]}]
    yield [{"roles": ["author"], "self": True}, {"roles": ["editor"], "emails": ["arjun@acme.test"]}]
    yield [{"roles": ["mentioned"], "self": True}, {"roles": ["creator"], "ids": [ARJUN]}]


async def _agree(store: Store, world: World, org: str, user: str, clauses: list[dict]) -> None:
    got = await store.scope(world, org, user, clauses, readable(world, org, user))
    want = allowed(world, org, user, people=clauses, time_range=None)
    assert got == PeopleScope(virtual_ids=vids(want), error=None), (org, user, clauses, sorted(want))


async def check_matches_oracle_on_spec_world(store: Store) -> None:
    world = people_world()
    await store.load(world)
    asked = 0
    for user in (PRIYA, ARJUN, MEI, SAM):
        org = world.users[user]["org"]
        for clauses in _clauses(world, org, user):
            await _agree(store, world, org, user, clauses)
            asked += 1
    assert asked > 100
    # the cases the spec names, spelled out
    assert (await store.scope(world, ORG_A, MEI, [{"roles": ["author"], "ids": [PRIYA]}], readable(world, ORG_A, MEI))).virtual_ids == vids({"P1", P3})
    assert (await store.scope(world, ORG_A, MEI, [{"roles": ["author"], "ids": [SAM, PRIYA_B_PERSON, SAM_B_PERSON]}],
                              readable(world, ORG_A, MEI))).virtual_ids == frozenset()
    assert (await store.scope(world, ORG_B, SAM, [{"roles": ["author"], "emails": ["priya@acme.test"]}],
                              readable(world, ORG_B, SAM))).virtual_ids == vids({G1})


async def check_unreadable_only_person_matches_nothing(store: Store, cap: int) -> None:
    """``cap`` is the engine's too-broad bound for this case (``RECORD_FILTER_K``). The hidden person's records number
    past it, all unreadable."""
    world = hidden_world(cap + 2)
    await store.load(world)
    for clause in ({"roles": ["author"], "ids": [HIDDEN]}, {"roles": ["author"], "emails": ["hidden@outside.test"]},
                   {"roles": ["author", "creator"], "ids": [HIDDEN, "u-nobody"]}):
        # Arjun reads none of the hidden person's records: no match, and not "too broad"
        assert await store.scope(world, ORG_A, ARJUN, [clause], readable(world, ORG_A, ARJUN)) == PeopleScope(frozenset(), None)
        # Mei reads K2, one of them: exactly that one, though the person's records run past the cap
        assert await store.scope(world, ORG_A, MEI, [clause], readable(world, ORG_A, MEI)) == PeopleScope(vids({K2}), None)
    # Lena's readable P2 is found though her unreadable records run past the cap
    assert await store.scope(world, ORG_A, ARJUN, [{"roles": ["author"], "ids": [LENA]}], readable(world, ORG_A, ARJUN)) == PeopleScope(vids({"P2"}), None)
    # past the cap inside what the caller reads is "too broad" (the engine reads the store: reload the grants)
    await store.clear(world)
    for n in range(cap + 2):
        world.grants.append({"kind": "user", "user": ARJUN, "record": f"H{n:03d}"})
    await store.load(world)
    got = await store.scope(world, ORG_A, ARJUN, [{"roles": ["author"], "ids": [HIDDEN]}], readable(world, ORG_A, ARJUN))
    assert got == PeopleScope(virtual_ids=None, error=TOO_BROAD_MESSAGE)


def _random_clauses(world: World, org: str, rng: random.Random) -> list[dict]:
    nodes = {**world.users, **world.person_nodes}
    roles = sorted(ROLE_EDGES)
    out = []
    for _ in range(rng.choice([1, 1, 2])):
        clause: dict = {"roles": sorted(rng.sample(roles, rng.choice([1, 1, 2, 3])))}
        # any org's nodes, unknown ids and emails: what another org names must match nothing here
        pool = [*sorted(nodes), "u-nobody"]
        if rng.random() < 0.7:
            clause["ids"] = sorted(set(rng.sample(pool, rng.randint(1, 3))))
        if rng.random() < 0.3:
            clause["emails"] = sorted({nodes[i]["email"].lower() for i in rng.sample(sorted(nodes), 1)} | {"nobody@nowhere.test"})
        if rng.random() < 0.3 or len(clause) == 1:
            clause["self"] = True
        out.append(clause)
    return out


async def check_generated_worlds(store: Store) -> None:
    for seed in range(FIRST_SEED, FIRST_SEED + WORLD_COUNT):
        # printed, so a failing world can be replayed from its seed (PEOPLE_WORLD_SEED_BASE)
        print(f"people filter generated world seed={seed}")
        world = generated_world(seed)
        await store.load(world)
        try:
            rng = random.Random(seed)
            for user in sorted(world.users):
                org = world.users[user]["org"]
                for _ in range(4):
                    await _agree(store, world, org, user, _random_clauses(world, org, rng))
        finally:
            await store.clear(world)


async def check_key_shared_by_a_user_and_a_person_of_another_org(store: Store) -> None:
    """One key is an org A user and an org B person node: each org's filter names only its own node."""
    world = shared_key_world()
    await store.load(world)
    author = [{"roles": ["author"], "ids": [SHARED_KEY]}]
    for org, user, want in ((ORG_A, MEI, {S1}), (ORG_B, SAM, {S2})):
        await _agree(store, world, org, user, author)
        assert (await store.scope(world, org, user, author, readable(world, org, user))).virtual_ids == vids(want)
    await _agree(store, world, ORG_A, SHARED_KEY, [{"roles": ["author"], "self": True}])
