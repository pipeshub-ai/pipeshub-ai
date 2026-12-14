"""``entity_permissions.probe_any_readable``: which people link to a record the caller can read, deciding most of them
from one window of their candidates in any order, the rest by a walk in record id order that only the deadline stops.

It runs over the people lookup's fake graph (``people_lookup_fakes``), whose any-order window is the reverse of the
newest-first order and whose by-key order is a third one, so an answer that depended on the order would differ
between the probes.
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


def _windows(graph: object) -> list[tuple[str, int, int]]:
    """``(mode, window, refs)`` of each store read, in order."""
    def mode(kwargs: dict) -> str:
        return "any" if kwargs.get("any_order") else "key" if kwargs.get("by_key") else "newest"
    return [(mode(c.kwargs), c.kwargs["window"], len(c.args[0]))
            for c in graph.get_permitted_entity_records.await_args_list]  # type: ignore[attr-defined]


@pytest.mark.parametrize("seed", range(60))
async def test_the_answer_is_the_newest_first_probes(seed: int) -> None:
    """For random people (no record, a few, past the any-order window, past the walk's first windows; readable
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
    assert _windows(graph) == [("any", ep.ANY_ORDER_WINDOW, 1)]


async def test_a_readable_record_past_the_window_is_found_by_the_walk() -> None:
    keys = [f"r{j}" for j in range(500)]
    world = World(users=[node("u-heavy", "Heavy", "heavy@acme.test")], links={"u-heavy": authored(*keys)},
                  readable={keys[250]})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    calls = _windows(graph)
    assert calls[0] == ("any", ep.ANY_ORDER_WINDOW, 1) and {mode for mode, _, _ in calls[1:]} == {"key"}


async def test_a_window_shorter_than_asked_decides_none_without_the_walk() -> None:
    world = World(users=[node("u-few", "Few", "few@acme.test")], links={"u-few": authored("a", "b", "c")}, readable=set())
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and probe.found == {}
    assert _windows(graph) == [("any", ep.ANY_ORDER_WINDOW, 1)]


async def test_many_people_share_the_round_budget_and_still_decide_one_record_each() -> None:
    """2,000 people of one unreadable record each: the window shrinks with the round budget but never below 2, so a
    person with one candidate is decided by the any-order read alone."""
    users = [node(f"u-{i}", f"P {i}", f"p{i}@acme.test") for i in range(2000)]
    world = World(users=users, links={u["id"]: authored(u["id"] + "-r") for u in users}, readable=set())
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and probe.found == {}
    assert _windows(graph) == [("any", 2, 2000)]


async def test_no_time_left_is_undecided_never_no_one() -> None:
    world = World(users=[node("u-p", "P", "p@acme.test")], links={"u-p": authored("a")}, readable={"a"})
    probe = await ep.probe_any_readable(graph_of(world), context(world), _refs(world), deadline_seconds=0)
    assert not probe.complete


@pytest.mark.parametrize("seed", range(20))
async def test_no_count_of_unreadable_candidates_decides_the_answer(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the store's newest-first scan cap at 30, people with up to 250 candidates,
    most of them unreadable, are decided in full and exactly as in the world with those records deleted."""
    from tests.unit.api.routes import people_lookup_fakes as fakes

    monkeypatch.setattr(fakes, "SCAN_CAP", 30)
    rnd = random.Random(seed)
    users, links, readable = [], {}, set()
    for i in range(rnd.randint(1, 30)):
        uid = f"u-{i}"
        users.append(node(uid, f"Person {i}", f"p{i}@acme.test"))
        keys = [f"{uid}-r{j:03d}" for j in range(rnd.choice([0, 1, 21, 31, 120, 250]))]
        links[uid] = authored(*keys)
        if keys and rnd.random() < 0.5:
            readable.add(rnd.choice(keys))
    world = World(users=users, links=links, readable=readable)
    probe = await ep.probe_any_readable(graph_of(world), context(world), _refs(world), deadline_seconds=60)
    assert probe.complete
    expected = {ep._person_ref([("users", u)], EDGES)["id"] for u in world.pruned().links}
    assert {key[1] for key in probe.found} == expected


async def test_the_walk_resumes_after_its_last_candidate_one_window_at_a_time() -> None:
    """5,000 unreadable candidates, the readable one last by id: windows widen to the round budget, each read starts
    after the last id of the one before, and none holds more than a window."""
    # Newest first in the fake's list (so not in its reversed any-order window), last by key.
    keys = ["r99999"] + [f"r{j:05d}" for j in range(5000)]
    world = World(users=[node("u-heavy", "Heavy", "heavy@acme.test")], links={"u-heavy": authored(*keys)},
                  readable={"r99999"})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    budget = ep.PROBE_ROUND_BUDGET
    assert _windows(graph) == [("any", ep.ANY_ORDER_WINDOW, 1), ("key", 200, 1), ("key", 1000, 1),
                               ("key", budget, 1), ("key", budget, 1), ("key", budget, 1)]
    afters = [c.args[0][0].get("after") for c in graph.get_permitted_entity_records.await_args_list[1:]]
    assert afters == [None, "r00199", "r01199", f"r{1199 + budget:05d}", f"r{1199 + 2 * budget:05d}"]


async def test_a_full_window_without_a_cursor_is_an_error_never_no_one() -> None:
    from app.services.graph_db.common.utils import PermittedEntityRows

    world = World(users=[node("u-p", "P", "p@acme.test")], links={"u-p": authored(*(f"r{j:03d}" for j in range(500)))})
    graph = graph_of(world)
    real = graph.get_permitted_entity_records.side_effect

    async def no_keys(*args: object, **kwargs: object) -> dict:
        out = await real(*args, **kwargs)
        if not kwargs.get("by_key"):
            return out
        return {k: PermittedEntityRows.from_window(({"pos": i, "row": {}} for i in range(len(v))), limit=len(v) or 1,
                                                   window_size=v.window_size, capped=False) for k, v in out.items()}

    graph.get_permitted_entity_records.side_effect = no_keys
    with pytest.raises(ep.EntityAccessError):
        await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)


async def test_every_read_asks_for_the_records_the_listing_shows() -> None:
    """A person is offered when a record of theirs the Knowledge listing shows is readable, indexed or
    not, so both the any-order read and every by-key read ask the store for the listing's records (``listed``)."""
    keys = [f"r{j}" for j in range(500)]
    world = World(users=[node("u-heavy", "Heavy", "heavy@acme.test")], links={"u-heavy": authored(*keys)},
                  readable={keys[250]})
    graph = graph_of(world)
    probe = await ep.probe_any_readable(graph, context(world), _refs(world), deadline_seconds=60)
    assert probe.complete and len(probe.found) == 1
    calls = graph.get_permitted_entity_records.await_args_list
    assert len(calls) > 1 and all(c.kwargs.get("listed") is True for c in calls)
