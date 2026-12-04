"""The S5 review's probes (R-1a, R-1b, R-1c, R-2, R-3a, R-3b), kept as tests and asserting the fixed behaviour.

Each probe was a counter-example against the round-0 lookup (the bounded listing probe, the directory caps and the
email-group naming). They run the real ``lookup_readable_people`` over the store-like fake graph
(``people_lookup_fakes``). The answer equals the deleted world's. The time and the number of reads may differ: the
lookup is read from the name's side under one deadline, and the owner ruled a deadline counts as timing, with the
generic "try again" error past it (scale review R1-10).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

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

if TYPE_CHECKING:
    from unittest.mock import MagicMock


async def _lookup(world: World, q: str, graph: MagicMock | None = None) -> list[dict]:
    return await lookup_readable_people(
        graph or graph_of(world), context(world), q=q, roles=AUTHOR_FACET_ROLES, limit=20,
        caller_nodes=[("users", ME_KEY)],
    )


async def test_probe_r1a_many_unreadable_records_never_change_the_answer() -> None:
    """R-1a: Priya has 1,200 unreadable records and 1 readable one. The answer equals the deleted world's."""
    priya = node("u-priya", "Priya Zed", "priya@acme.test")
    world = World(users=[priya], links={"u-priya": authored(*(f"h{i}" for i in range(1200)), "ok")}, readable={"ok"})
    real, pruned = graph_of(world), graph_of(world.pruned())
    assert await _lookup(world, "priya", real) == await _lookup(world.pruned(), "priya", pruned) == [
        {"id": "u-priya", "name": "Priya Zed", "isCurrentUser": False},
    ]


async def test_probe_r1b_unreadable_only_person_reads_as_a_name_that_matches_no_one() -> None:
    """R-1b: a person with 1,000 unreadable records and a name that matches no one: the same answer."""
    hidden = World(users=[node("u-priya", "Priya Zed", "priya@acme.test")],
                   links={"u-priya": authored(*(f"h{i}" for i in range(1000)))}, readable={"other"})
    nobody = World(readable={"other"})
    g_hidden, g_nobody = graph_of(hidden), graph_of(nobody)
    assert await _lookup(hidden, "priya", g_hidden) == await _lookup(nobody, "priya", g_nobody) == []


async def test_probe_r1c_unreadable_namesakes_never_starve_a_readable_person() -> None:
    """R-1c: 120 members "Priya A###" with 100 unreadable records each; Priya Zed's one readable record sits behind
    25 unreadable ones of hers."""
    names = [node(f"u-a{i:03d}", f"Priya A{i:03d}", f"a{i}@acme.test") for i in range(120)]
    links = {n["id"]: authored(*(f"{n['id']}-{j}" for j in range(100))) for n in names}
    links["u-priya"] = authored(*(f"z{j}" for j in range(25)), "ok")
    world = World(users=[*names, node("u-priya", "Priya Zed", "priya@acme.test")], links=links, readable={"ok"})
    got = await _lookup(world, "priya")
    assert got == await _lookup(world.pruned(), "priya") == [{"id": "u-priya", "name": "Priya Zed", "isCurrentUser": False}]


async def test_probe_r2_name_and_id_never_come_from_a_node_with_only_unreadable_records() -> None:
    """R-2: two non-member nodes of one email; "Alex Codename" is linked only to an unreadable record."""
    world = World(people=[node("p-a", "Alex Codename", "alex@outside.test"), node("p-b", "Alex Smith", "alex@outside.test")],
                  links={"p-a": authored("r2"), "p-b": authored("r1")}, readable={"r1"})
    assert await _lookup(world, "alex") == [{"id": "p-b", "name": "Alex Smith", "isCurrentUser": False}]


async def test_probe_r3a_no_cap_before_the_access_check() -> None:
    """R-3a: 200 non-member senders "Priya A###", known only from unreadable mail, sort before the readable Priya Zed."""
    senders = [node(f"p-a{i:03d}", f"Priya A{i:03d}") for i in range(200)]
    world = World(people=[*senders, node("p-zed", "Priya Zed")],
                  links={**{s["id"]: authored(f"m{i}") for i, s in enumerate(senders)}, "p-zed": authored("z0")},
                  readable={"z0"})
    assert [p["id"] for p in await _lookup(world, "priya")] == ["p-zed"]


async def test_probe_r3b_an_unreadable_exact_hit_never_hides_a_prefix_hit() -> None:
    """R-3b: a non-member named exactly "Priya", linked only to unreadable mail, does not hide "Priya Zed"; "priya"
    and "priya z" answer alike, so neither tells that the hidden "Priya" exists."""
    world = World(people=[node("p-x", "Priya"), node("p-zed", "Priya Zed")],
                  links={"p-x": authored("m0"), "p-zed": authored("z0")}, readable={"z0"})
    assert [p["id"] for p in await _lookup(world, "priya")] == ["p-zed"] == [p["id"] for p in await _lookup(world, "priya z")]
