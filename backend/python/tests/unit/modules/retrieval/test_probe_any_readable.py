"""``entity_permissions.probe_any_readable``: which people link to a record the caller can read, deciding most of them
from one window of their candidates in any order, the rest by the newest-first walk.

It runs over the people lookup's fake graph (``people_lookup_fakes``), whose any-order window is the reverse of the
walk's order, so an answer that depended on the order would differ between the two probes.
"""
from __future__ import annotations

import random

import pytest

from app.modules.retrieval import entity_permissions as ep
from app.modules.retrieval.person_roles import AUTHOR_FACET_ROLES, edge_types_for
from tests.unit.api.routes.people_lookup_fakes import (
    World,
    authored,
    context,
    graph_of,
    node,
)

EDGES = edge_types_for(AUTHOR_FACET_ROLES)


def _refs(world: World) -> list[dict]:
    return [ep._person_ref([("users", u["id"])], EDGES) for u in world.users]


def _windows(graph: object) -> list[tuple[bool, int, int]]:
    """``(any_order, window, refs)`` of each store read, in order."""
    return [(bool(c.kwargs.get("any_order")), c.kwargs["window"], len(c.args[0]))
            for c in graph.get_permitted_entity_records.await_args_list]  # type: ignore[attr-defined]


@pytest.mark.parametrize("seed", range(60))
async def test_the_answer_is_the_newest_first_probes(seed: int) -> None:
    """Unreadable-records property: for random people (no record, a few, past the any-order window, past the walk's first windows; readable
    records anywhere or nowhere) both probes find exactly the same people, and decide every one."""
    rnd = random.Random(seed)
    users, links, readable = [], {}, set()
    for i in range(rnd.randint(1, 40)):
        uid = f"u-{i}"
        users.append(node(uid, f"Person {i}", f"p{i}@acme.test"))
        keys = [f"{uid}-r{j}" for j in range(rnd.choice([0, 1, 2, 19, 20, 21, 60, 250]))]
        links[uid] = authored(*keys)
        for k in keys:
            if rnd.random() < rnd.choice([0.0, 0.01, 0.2]):
                readable.add(k)
    world = World(users=users, links=links, readable=readable)
    refs = _refs(world)
    quick = await ep.probe_any_readable(graph_of(world), context(world), refs, deadline_seconds=60)
    walked = await ep.probe_first_readable(graph_of(world), context(world), refs, deadline_seconds=60, max_rounds=None)
    assert quick.complete and walked.complete
    assert set(quick.found) == set(walked.found)
    pruned = world.pruned()
    expected = {ep._person_ref([("users", u)], EDGES)["id"] for u in pruned.links}
    assert {key[1] for key in quick.found} == expected


async def test_a_person_with_many_records_costs_one_window() -> None:
    """Flat in the person's records: 10,000 records, one readable among the first the store finds; one read of at most
    ``ANY_ORDER_WINDOW`` candidates decides them, with no newest-first walk."""
    keys = [f"r{j}" for j in range(10_000)]
    world = World(users=[node("u-heavy", "Heavy", "heavy@acme.test")], links={"u-heavy": authored(*keys)},
                  readable={keys[-1]})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    assert _windows(graph) == [(True, ep.ANY_ORDER_WINDOW, 1)]


async def test_a_readable_record_past_the_window_is_found_by_the_walk() -> None:
    keys = [f"r{j}" for j in range(500)]
    world = World(users=[node("u-heavy", "Heavy", "heavy@acme.test")], links={"u-heavy": authored(*keys)},
                  readable={keys[250]})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    calls = _windows(graph)
    assert calls[0] == (True, ep.ANY_ORDER_WINDOW, 1) and all(not any_order for any_order, _, _ in calls[1:])


async def test_a_window_shorter_than_asked_decides_none_without_the_walk() -> None:
    world = World(users=[node("u-few", "Few", "few@acme.test")], links={"u-few": authored("a", "b", "c")}, readable=set())
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and probe.found == {}
    assert _windows(graph) == [(True, ep.ANY_ORDER_WINDOW, 1)]


async def test_many_people_share_the_round_budget_and_still_decide_one_record_each() -> None:
    """2,000 people of one unreadable record each: the window shrinks with the round budget but never below 2, so a
    person with one candidate is decided by the any-order read alone."""
    users = [node(f"u-{i}", f"P {i}", f"p{i}@acme.test") for i in range(2000)]
    world = World(users=users, links={u["id"]: authored(u["id"] + "-r") for u in users}, readable=set())
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and probe.found == {}
    assert _windows(graph) == [(True, 2, 2000)]


async def test_no_time_left_is_undecided_never_no_one() -> None:
    world = World(users=[node("u-p", "P", "p@acme.test")], links={"u-p": authored("a")}, readable={"a"})
    probe = await ep.probe_any_readable(graph_of(world), context(world), _refs(world), deadline_seconds=0)
    assert not probe.complete


async def test_the_any_order_read_asks_for_the_records_the_listing_shows() -> None:
    """A person is offered when a record of theirs the Knowledge listing shows is readable, indexed or not, so the
    any-order read asks the store for the listing's records (``listed``)."""
    keys = [f"r{j}" for j in range(5)]
    world = World(users=[node("u-few", "Few", "few@acme.test")], links={"u-few": authored(*keys)}, readable={keys[2]})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    calls = graph.get_permitted_entity_records.await_args_list
    assert calls and all(c.kwargs.get("listed") is True for c in calls[:1])
