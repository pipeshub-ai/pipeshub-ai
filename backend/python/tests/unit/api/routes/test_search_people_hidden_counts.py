"""``lookup_readable_people`` answers as if every record the caller cannot read were deleted, however many there are.

Compared with the same world with those records deleted (``World.pruned``), only the time taken and the deadline may
differ. So no count of rows the caller cannot read may turn an answer into an error: not a store's candidate scan,
not the directory read, not the email read. Each case is checked at 10k and 100k hidden records with a deadline that
does not expire; what happens when it does is pinned in ``test_search_people``.
"""
from __future__ import annotations

import random

import pytest

from app.modules.retrieval import people_lookup
from app.modules.retrieval.people_lookup import lookup_readable_people
from app.modules.retrieval.person_roles import AUTHOR_FACET_ROLES
from tests.unit.api.routes.people_lookup_fakes import (
    ME_KEY,
    World,
    authored,
    context,
    graph_of,
    node,
)

pytestmark = pytest.mark.timeout(600)

HIDDEN = (10_000, 100_000)
PRIYA = node("u-priya", "Priya Shah", "priya@acme.test")


@pytest.fixture(autouse=True)
def _no_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # The property holds whenever the deadline does not expire; the fake store is slow on 100k rows.
    monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 600.0)


async def _answer(world: World, q: str) -> list[dict]:
    return await lookup_readable_people(
        graph_of(world), context(world), q=q, roles=AUTHOR_FACET_ROLES, limit=20, caller_nodes=[("users", ME_KEY)],
    )


async def _same_as_deleted(world: World, q: str) -> list[dict]:
    got = await _answer(world, q)
    assert got == await _answer(world.pruned(), q)
    return got


@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_member_with_only_hidden_records_is_no_one_not_an_error(hidden: int) -> None:
    heavy = node("u-heavy", "Priya Heavy", "heavy@acme.test")
    world = World(users=[PRIYA, heavy], links={"u-priya": authored("a0"),
                                               "u-heavy": authored(*(f"h{j:07d}" for j in range(hidden)))},
                  readable={"a0"})
    assert [p["id"] for p in await _same_as_deleted(world, "priya")] == ["u-priya"]


@pytest.mark.parametrize("place", ["first", "last", "middle", "random"])
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_readable_record_among_hidden_ones_is_found_wherever_it_sits(hidden: int, place: str) -> None:
    """Priya Late's one readable record sits among ``hidden`` she cannot read: first, last, in the middle, or at a
    random place (newest first, so "middle" and most random places lie past any fixed scan of the newest)."""
    late = node("u-late", "Priya Late", "late@acme.test")
    keys = [f"l{j:07d}" for j in range(hidden)]
    at = {"first": 0, "last": hidden, "middle": hidden // 2,
          "random": random.Random(hidden).randrange(hidden // 2, hidden - 100)}[place]
    keys.insert(at, "l-read")
    world = World(users=[PRIYA, late], links={"u-priya": authored("a0"), "u-late": authored(*keys)},
                  readable={"a0", "l-read"})
    assert [p["id"] for p in await _same_as_deleted(world, "priya")] == ["u-late", "u-priya"]


@pytest.mark.parametrize("hidden", (60_000,))
async def test_people_known_only_through_hidden_records_never_fail_the_directory_read(hidden: int) -> None:
    """``hidden`` people named Priya, each known only through a record the caller cannot read: in the deleted world
    they are not there at all, so they may not change the answer by their number."""
    ghosts = [node(f"p-{j:06d}", f"Priya Ghost {j}") for j in range(hidden)]
    world = World(users=[PRIYA], people=ghosts,
                  links={"u-priya": authored("a0"), **{g["id"]: authored(f"g{g['id']}") for g in ghosts}},
                  readable={"a0"})
    assert [p["id"] for p in await _same_as_deleted(world, "priya")] == ["u-priya"]


@pytest.mark.parametrize("hidden", (10_000,))
async def test_people_sharing_a_listed_email_never_fail_the_email_read(hidden: int) -> None:
    """``hidden`` people outside the org's members share Priya's email (which lacks "priya", so the lookup reads it),
    each known only through a hidden record: the read that widens Priya to every account of her email may not count
    them."""
    priya = node("u-priya", "Priya Shah", "ps@acme.test")
    twins = [node(f"p-{j:06d}", f"Someone {j}", "ps@acme.test") for j in range(hidden)]
    world = World(users=[priya], people=twins,
                  links={"u-priya": authored("a0"), **{t["id"]: authored(f"t{t['id']}") for t in twins}},
                  readable={"a0"})
    assert [p["id"] for p in await _same_as_deleted(world, "priya")] == ["u-priya"]


@pytest.mark.parametrize("hidden", (0, *HIDDEN))
@pytest.mark.parametrize("share", (0.02, 0.3, 1.0))
async def test_the_first_people_of_a_broad_prefix_are_those_of_the_deleted_world(hidden: int, share: float) -> None:
    """The lookup probes in the answer's order and stops at ``limit``. 1,000 "Per1" namesakes, a
    reader of ``share`` of them (one readable record each, at a random place), ``hidden`` unreadable records spread
    over all of them, and unreadable namesakes with lower names than every readable one: the answer is the first 20
    readable by name, as with every unreadable record deleted."""
    rnd = random.Random(hidden + int(share * 100))
    people = [node(f"u-{i:04d}", f"Per1 {i:04d}", f"per{i}@acme.test") for i in range(1000)]
    reads = sorted(rnd.sample(range(1000), max(1, int(1000 * share))))
    links: dict[str, list] = {u["id"]: [] for u in people}
    for j in range(hidden):
        links[people[j % 1000]["id"]].append((f"h{j:07d}", "AUTHORED_BY"))
    readable = set()
    for i in reads:
        keys = links[people[i]["id"]]
        keys.insert(rnd.randrange(len(keys) + 1), (f"read-{i:04d}", "AUTHORED_BY"))
        readable.add(f"read-{i:04d}")
    world = World(users=people, links={k: v for k, v in links.items() if v}, readable=readable)
    got = await _same_as_deleted(world, "per1")
    assert [p["id"] for p in got] == [f"u-{i:04d}" for i in reads[:20]]


async def test_outsiders_linked_only_to_hidden_records_never_turn_the_answer_into_an_error(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """No count of the nodes decided may fail the lookup. 1,260 outsiders (= 20 x 63) named "Qxx a..." link only to
    records the reader cannot read; they sort first and fill the first six probe batches (20, 40, ... 640), so the
    seventh decides 1,100 readable members "Qxx b..." at once. A guard of 1,000 readable nodes kept would fail the full
    world while the deleted world (no outsiders) lists its first 20. The scaled form of 81,900 outsiders and 51,000
    members against a guard of 50,000; the guard is set where it exists, so the test fails on a tree that has one."""
    monkeypatch.setattr(people_lookup, "MAX_READABLE_NODES", 1000, raising=False)
    outsiders = [node(f"g{i:06d}", f"Qxx a{i:06d}") for i in range(20 * 63)]
    members = [node(f"u{i:06d}", f"Qxx b{i:06d}", f"b{i}@acme.test") for i in range(1100)]
    links = {g["id"]: authored(f"h-{g['id']}") for g in outsiders}
    links.update({m["id"]: authored(f"r-{m['id']}") for m in members})
    world = World(users=members, people=outsiders, links=links, readable={f"r-{m['id']}" for m in members})
    assert not world.pruned().people
    got = await _same_as_deleted(world, "qxx")
    assert [p["id"] for p in got] == [f"u{i:06d}" for i in range(20)]
