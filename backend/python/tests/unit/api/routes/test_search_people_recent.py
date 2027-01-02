"""``GET /search/people`` with no name (PPL-RECENT): the caller first, then the people linked by the asked role to the
caller's most recent readable records, newest first.

The lookup runs for real over the fake graph of ``people_lookup_fakes`` (candidates, the access check, the author of each
admitted record, the node read, the readable-record probe), so "readable" and "same as typing the email" are the
product's decisions, not stubs.
"""
from __future__ import annotations

import asyncio
import dataclasses
import math
import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Response

import app.edition_config  # noqa: F401  (the route modules load cleanly only after this)
from app.api.routes import entity_tools as et
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import people_lookup
from app.modules.retrieval.people_lookup import (
    RECENT_RECORD_SCAN,
    PeopleLookupUndecided,
    lookup_readable_people,
    lookup_recent_people,
    narrowed,
)
from app.modules.retrieval.person_roles import AUTHOR_FACET_ROLES
from app.modules.retrieval.selection_scope import SelectionScope, candidate_filters
from tests.unit.api.routes.people_lookup_fakes import (
    APP,
    ME,
    ME_KEY,
    ORG,
    OTHER_ORG,
    USER,
    World,
    authored,
    context,
    graph_of,
    node,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.modules.retrieval.entity_permissions import EntityAccessContext

SELF = {"id": ME_KEY, "name": "Ada Lovelace", "isCurrentUser": True}
ADA = node(ME_KEY, "Ada Lovelace", "ada@acme.test")
PRIYA = node("u-priya", "Priya Shah", "priya@acme.test")
PRADEEP = node("u-pradeep", "Pradeep Rao", "pradeep@acme.test")
PREM = node("u-prem", "Prem Nair", "prem@acme.test")
LENA = node("p-lena", "Lena Berg", "lena@outside.test")


async def _recent(world: World, *, limit: int = 20, graph: MagicMock | None = None,
                  ctx: EntityAccessContext | None = None, caller: dict | None = SELF) -> list[dict]:
    return await lookup_recent_people(
        graph or graph_of(world), ctx or context(world), roles=AUTHOR_FACET_ROLES, limit=limit,
        caller_nodes=[("users", ME_KEY)], caller=caller,
    )


def _ids(got: list[dict]) -> list[str]:
    return [p["id"] for p in got]


async def test_lists_the_caller_then_readable_authors_newest_first() -> None:
    world = World(
        users=[ADA, PRIYA, PRADEEP, PREM],
        links={"u-priya": authored("a1"), "u-pradeep": authored("b1", "b2"), "u-prem": authored("c1")},
        readable={"a1", "b1", "b2", "c1"}, record_ts={"a1": 100, "b1": 300, "b2": 50, "c1": 200},
    )
    assert _ids(await _recent(world)) == [ME_KEY, "u-pradeep", "u-prem", "u-priya"]


async def test_ties_go_by_name_then_id() -> None:
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1", "b1"}, record_ts={"a1": 5, "b1": 5})
    assert _ids(await _recent(world)) == [ME_KEY, "u-pradeep", "u-priya"]


async def test_a_person_linked_only_to_unreadable_records_is_absent() -> None:
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1", "b2")},
                  readable={"a1"}, record_ts={"a1": 1, "b1": 900, "b2": 800})
    assert _ids(await _recent(world)) == [ME_KEY, "u-priya"]


async def test_a_hidden_newer_record_never_changes_the_order() -> None:
    """The ordering oracle: Priya's hidden record is the newest of all; her place follows her newest readable one."""
    shown = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1", "b1"}, record_ts={"a1": 10, "b1": 20})
    hidden = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1", "a-hidden"), "u-pradeep": authored("b1")},
                   readable={"a1", "b1"}, record_ts={"a1": 10, "b1": 20, "a-hidden": 10**6})
    assert _ids(await _recent(shown)) == _ids(await _recent(hidden)) == [ME_KEY, "u-pradeep", "u-priya"]


async def test_the_answer_equals_the_answer_with_unreadable_records_deleted() -> None:
    for seed in range(20):
        world = _generated(seed)
        assert await _recent(world) == await _recent(world.pruned()), seed


async def test_records_of_an_app_the_caller_does_not_reach_add_nobody() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"}, record_apps={"a1": "app-9"})
    assert _ids(await _recent(world)) == [ME_KEY]


async def test_another_orgs_context_lists_no_one_but_the_caller() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    assert _ids(await _recent(world, ctx=context(world, org_id=OTHER_ORG))) == [ME_KEY]


async def test_an_empty_org_raises_before_any_read() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    graph = graph_of(world)
    with pytest.raises(ValueError):
        await _recent(world, graph=graph, ctx=context(world, org_id=""))
    graph.get_recent_record_keys.assert_not_awaited()


async def test_limit_holds_and_counts_the_caller() -> None:
    people = [node(f"u-{i:02d}", f"Person {i:02d}", f"p{i}@acme.test") for i in range(30)]
    world = World(users=[ADA, *people], links={p["id"]: authored(p["id"] + "-r") for p in people},
                  readable={p["id"] + "-r" for p in people}, record_ts={p["id"] + "-r": 1000 - i for i, p in enumerate(people)})
    for limit in (1, 2, 5, 20):
        got = await _recent(world, limit=limit)
        assert len(got) == limit and got[0]["isCurrentUser"], limit
        assert _ids(got)[1:] == [p["id"] for p in people][:limit - 1], limit
    assert len(await _recent(world, limit=50)) == 20


async def test_one_email_with_two_nodes_is_one_row() -> None:
    twin = node("p-priya", "Priya S.", "priya@acme.test")
    world = World(users=[ADA, PRIYA], people=[twin], links={"u-priya": authored("a1"), "p-priya": authored("a2")},
                  readable={"a1", "a2"}, record_ts={"a1": 1, "a2": 2})
    got = await _recent(world)
    assert [p["name"] for p in got] == ["Ada Lovelace", "Priya Shah"] or [p["name"] for p in got] == ["Ada Lovelace", "Priya S."]
    assert len(got) == 2


async def test_a_name_only_comes_from_nodes_linked_to_a_readable_record() -> None:
    world = World(people=[node("p-a", "Alex Codename", "alex@outside.test"), node("p-b", "Alex Smith", "alex@outside.test")],
                  links={"p-a": authored("r2"), "p-b": authored("r1")}, readable={"r1"})
    assert await _recent(world, caller=None) == [{"id": "p-b", "name": "Alex Smith", "isCurrentUser": False}]


async def test_the_caller_is_not_listed_twice() -> None:
    other_node = node("u-ada2", "Ada L.", "ada@acme.test")
    world = World(users=[ADA, other_node, PRIYA], links={ME_KEY: authored("m1"), "u-ada2": authored("m2"),
                                                          "u-priya": authored("a1")}, readable={"m1", "m2", "a1"})
    assert _ids(await _recent(world)) == [ME_KEY, "u-priya"]


async def test_no_caller_name_still_lists_the_others() -> None:
    world = World(users=[PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    assert _ids(await _recent(world, caller=None)) == ["u-priya"]


async def test_connector_ids_only_narrow() -> None:
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1", "b1"}, apps=(APP, "app-2"), record_apps={"b1": "app-2"})
    assert _ids(await _recent(world, ctx=narrowed(context(world), ["app-2"]))) == [ME_KEY, "u-pradeep"]
    assert _ids(await _recent(world, ctx=narrowed(context(world), [APP]))) == [ME_KEY, "u-priya"]
    assert _ids(await _recent(world, ctx=narrowed(context(world), ["app-9"]))) == [ME_KEY]


async def test_the_scan_is_bounded_and_a_stop_at_the_bound_is_the_answer() -> None:
    """The newest ``RECENT_RECORD_SCAN`` records are read; Priya's older one lies beyond, so she is not listed."""
    flood = node("u-flood", "Fred Flood", "flood@acme.test")
    keys = [f"f{i}" for i in range(RECENT_RECORD_SCAN)]
    world = World(users=[ADA, flood, PRIYA], links={"u-flood": authored(*keys), "u-priya": authored("old")},
                  readable={*keys, "old"}, record_ts={**{k: 10_000 + i for i, k in enumerate(keys)}, "old": 1})
    graph = graph_of(world)
    assert _ids(await _recent(world, graph=graph)) == [ME_KEY, "u-flood"]
    assert len(graph.check_access.await_args_list[0].kwargs["node_ids"]) >= RECENT_RECORD_SCAN


async def test_only_admitted_records_are_asked_for_their_authors() -> None:
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1"})
    graph = graph_of(world)
    await _recent(world, graph=graph)
    assert list(graph.get_records_people_summary.await_args.args[0]) == ["a1"]


@pytest.mark.parametrize("fail", ["get_recent_record_keys", "check_access", "get_records_people_summary",
                                  "get_person_nodes", "get_permitted_entity_records"])
async def test_a_store_failure_raises_never_a_part(fail: str) -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    with pytest.raises(PermissionVerificationUnavailableError):
        await _recent(world, graph=graph_of(world, fail=fail))


async def test_the_deadline_leaves_the_lookup_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 0.0)
    with pytest.raises(PeopleLookupUndecided):
        await _recent(world)


async def test_a_node_read_that_hits_its_bound_is_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1", "b1"})
    monkeypatch.setattr(people_lookup, "RECENT_NODE_READ", 2)
    with pytest.raises(PeopleLookupUndecided):
        await _recent(world)


def _generated(seed: int) -> World:
    rng = random.Random(seed)
    users = [ADA] + [node(f"u-{i}", f"Name {rng.choice('abcde')}{i}", f"m{i % 7}@acme.test") for i in range(12)]
    people = [node(f"p-{i}", f"Out {i}", f"o{i % 4}@out.test") for i in range(6)]
    records = [f"r{i}" for i in range(40)]
    links = {n["id"]: [(r, "AUTHORED_BY") for r in rng.sample(records, rng.randint(0, 6))] for n in users[1:] + people}
    return World(users=users, people=people, links=links, readable=set(rng.sample(records, 20)),
                 record_ts={r: rng.randint(0, 30) for r in records})


@pytest.mark.parametrize("seed", range(12))
async def test_every_listed_person_is_one_the_exact_email_finds(seed: int) -> None:
    """Gate 1: each other person listed is returned by typing their exact email in the same context."""
    world = _generated(seed)
    graph = graph_of(world)
    ctx = context(world)
    listed = await _recent(world, graph=graph)
    emails = {n["id"]: n.get("email") for n in [*world.users, *world.people]}
    for person in listed[1:]:
        email = emails[person["id"]]
        typed = await lookup_readable_people(graph, ctx, q=email, roles=AUTHOR_FACET_ROLES, limit=20,
                                             caller_nodes=[("users", ME_KEY)])
        assert any(t["name"] == person["name"] for t in typed), (seed, person)


HIDER = node("u-hider", "Hal Hidden", "hal@acme.test")
FLOOD = node("u-flood", "Fred Flood", "flood@acme.test")


async def test_hidden_newer_records_never_fill_the_window() -> None:
    """500 records the caller cannot read, all newer than Priya's one readable record. The bound counts
    readable records only, so she is listed as in the world with the hidden records deleted."""
    hidden = [f"h{i}" for i in range(RECENT_RECORD_SCAN)]
    world = World(users=[ADA, PRIYA, HIDER], links={"u-priya": authored("old"), "u-hider": authored(*hidden)},
                  readable={"old"}, record_ts={"old": 1, **{h: 100 + i for i, h in enumerate(hidden)}})
    assert _ids(await _recent(world.pruned())) == [ME_KEY, "u-priya"]
    assert await _recent(world) == await _recent(world.pruned())


async def test_one_hidden_record_never_removes_a_person() -> None:
    """499 readable newer records by Fred, Priya's the 500th; one hidden newer record changes nothing."""
    keys = [f"f{i}" for i in range(RECENT_RECORD_SCAN - 1)]
    base = {"users": [ADA, FLOOD, PRIYA, HIDER], "readable": {*keys, "old"}}
    ts = {**{k: 1000 + i for i, k in enumerate(keys)}, "old": 1}
    without = World(**base, links={"u-flood": authored(*keys), "u-priya": authored("old")}, record_ts=ts)
    with_hidden = World(**base, links={"u-flood": authored(*keys), "u-priya": authored("old"), "u-hider": authored("h")},
                        record_ts={**ts, "h": 5000})
    assert _ids(await _recent(without)) == [ME_KEY, "u-flood", "u-priya"]
    assert await _recent(with_hidden) == await _recent(without)


def _flood_world(hidden: list[str], ts: dict[str, int]) -> tuple[World, World]:
    world = World(users=[ADA, PRIYA, HIDER], links={"u-priya": authored("p1"), "u-hider": authored(*hidden)},
                  readable={"p1"}, record_ts={"p1": 1000, **ts})
    return world, world.pruned()


async def _answer(world: World, graph: MagicMock | None = None) -> list[str] | str:
    try:
        return _ids(await _recent(world, graph=graph))
    except PeopleLookupUndecided:
        return "503"


@pytest.mark.parametrize("page", [50, 500])
async def test_hidden_undated_records_never_turn_the_answer_into_a_503(monkeypatch: pytest.MonkeyPatch, page: int) -> None:
    """As many hidden records with no source time as a page holds (50, and the real 500 with 5000
    hidden records) change nothing: undated records sort by their fallback time and no read can come back capped."""
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", page)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", page)
    world, pruned = _flood_world([f"h{i:05d}" for i in range(page * (10 if page == 500 else 1))], {})
    assert await _answer(pruned) == [ME_KEY, "u-priya"]
    assert await _answer(world) == [ME_KEY, "u-priya"]


async def test_hidden_records_in_one_millisecond_never_turn_the_answer_into_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """50 hidden records stamped in one millisecond, a page of 50."""
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", 50)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", 50)
    hidden = [f"h{i:05d}" for i in range(50)]
    world, pruned = _flood_world(hidden, dict.fromkeys(hidden, 2000))
    assert await _answer(world) == await _answer(pruned) == [ME_KEY, "u-priya"]


async def test_readable_bulk_data_never_makes_the_list_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Readable records that share one millisecond, or have no source time, are paged like any other."""
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", 5)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", 5)
    people = [node(f"u-{i:02d}", f"Person {i:02d}", f"p{i}@acme.test") for i in range(12)]
    world = World(users=[ADA, *people], links={p["id"]: authored(p["id"] + "-r") for p in people},
                  readable={p["id"] + "-r" for p in people}, record_ts={p["id"] + "-r": 7 for p in people})
    assert _ids(await _recent(world)) == [ME_KEY, *[p["id"] for p in people]]


@pytest.mark.parametrize("page", [1, 2, 3, 7])
async def test_every_record_lands_on_exactly_one_page(monkeypatch: pytest.MonkeyPatch, page: int) -> None:
    """The keyset ``(sort_ts, id)`` neither skips nor repeats a record at a page edge, ties and undated ones included."""
    people = [node(f"u-{i:02d}", f"Person {i:02d}", f"p{i}@acme.test") for i in range(14)]
    ts = {p["id"] + "-r": (5 if i % 3 else 9) for i, p in enumerate(people) if i % 4}  # the rest are undated (sort 0)
    world = World(users=[ADA, *people], links={p["id"]: authored(p["id"] + "-r") for p in people},
                  readable={p["id"] + "-r" for p in people}, record_ts=ts)
    whole = await _recent(world)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", page)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", page)
    graph = graph_of(world)
    assert await _recent(world, graph=graph) == whole
    assert len(whole) == 15
    seen = [k.id for call in graph.get_recent_record_keys.await_args_list
            for k in await graph.get_recent_record_keys.side_effect(
                ORG, connector_ids=[APP], limit=call.kwargs["limit"], after=call.kwargs["after"])]
    assert len(seen) == len(set(seen))


async def test_an_undated_readable_record_is_placed_by_its_fallback_time() -> None:
    """Priya's record is dated, Pradeep's is not (sort time 0): he comes after her, not before and not twice."""
    world = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                  readable={"a1", "b1"}, record_ts={"a1": 5})
    assert _ids(await _recent(world)) == [ME_KEY, "u-priya", "u-pradeep"]
    world2 = World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a1"), "u-pradeep": authored("b1")},
                   readable={"a1", "b1"}, record_ts={"b1": 5})
    assert _ids(await _recent(world2)) == [ME_KEY, "u-pradeep", "u-priya"]


@pytest.mark.parametrize("hidden_count", [0, 60, 600])
async def test_the_number_of_reads_follows_the_pages_never_more(monkeypatch: pytest.MonkeyPatch, hidden_count: int) -> None:
    """The candidate reads for one answer are at most ceil(scanned / page): hidden records add pages,
    never reads beyond what paging them takes."""
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", 50)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", 50)
    hidden = [f"h{i:05d}" for i in range(hidden_count)]
    world, _ = _flood_world(hidden, {h: 5000 + i for i, h in enumerate(hidden)})
    graph = graph_of(world)
    assert await _answer(world, graph) == [ME_KEY, "u-priya"]
    scanned = hidden_count + 1
    reads = graph.get_recent_record_keys.await_count
    assert reads == math.ceil(scanned / 50)
    assert reads <= math.ceil(scanned / 50) + 1


@pytest.mark.parametrize("seed", range(9100, 9115))
async def test_a_hidden_newer_record_never_moves_its_author_generated(seed: int) -> None:
    rng = random.Random(seed)
    people = [node(f"u-{i}", f"N{rng.randint(0, 3)}", f"e{i}@acme.test") for i in range(8)]
    links = {p["id"]: authored(*[f"r{p['id']}-{j}" for j in range(rng.randint(1, 3))]) for p in people}
    recs = [k for ls in links.values() for k, _ in ls]
    ts = {r: rng.randint(0, 20) for r in recs}
    readable = {r for r in recs if rng.random() < 0.7}
    before = await _recent(World(users=[ADA, *people], links=links, readable=readable, record_ts=ts))
    x = rng.choice(people)["id"]
    links2 = {**links, x: [*links[x], ("hidden-new", "AUTHORED_BY")]}
    after = await _recent(World(users=[ADA, *people], links=links2, readable=readable, record_ts={**ts, "hidden-new": 10**6}))
    assert before == after, seed


async def test_an_unreadable_alias_name_never_decides_who_appears() -> None:
    """Zed's email mate "Aaron Alias" is linked only to a hidden record; at the limit Bob, who ties with
    Zed on time and sorts first by the listed names, is the one listed."""
    zed, alias, bob = node("u-zed", "Zed Zulu", "zed@acme.test"), node("p-zed", "Aaron Alias", "zed@acme.test"), \
        node("u-bob", "Bob Baker", "bob@acme.test")
    world = World(users=[ADA, zed, bob], people=[alias],
                  links={"u-zed": authored("z1"), "u-bob": authored("b1"), "p-zed": authored("hid")},
                  readable={"z1", "b1"}, record_ts={"z1": 7, "b1": 7, "hid": 1})
    assert await _recent(world, limit=2) == await _recent(world.pruned(), limit=2)
    assert _ids(await _recent(world, limit=2)) == [ME_KEY, "u-bob"]


async def test_ties_go_by_the_listed_name_whatever_the_limit() -> None:
    """Same time; a member's email sorts the other way from the listed name."""
    world = World(users=[ADA, node("u-a", "zz Last", "aa@acme.test"), node("u-b", "Mm Mid", "bb@acme.test")],
                  links={"u-a": authored("r1"), "u-b": authored("r2")}, readable={"r1", "r2"}, record_ts={"r1": 3, "r2": 3})
    full = await _recent(world, limit=20)
    assert [p["name"] for p in full] == ["Ada Lovelace", "Mm Mid", "zz Last"]
    assert await _recent(world, limit=2) == full[:2]


def _gen(seed: int) -> World:
    rng = random.Random(seed)
    users = [ADA] + [node(f"u-{i}", f"Nm {rng.choice('abc')}{rng.randint(0, 3)}", f"m{i % 5}@acme.test") for i in range(14)]
    people = [node(f"p-{i}", rng.choice(["Out A", "Out B", ""]), rng.choice([f"m{i % 5}@acme.test", f"o{i}@out.test"]))
              for i in range(8)]
    records = [f"r{i}" for i in range(60)]
    edges = ["AUTHORED_BY", "LAST_MODIFIED_BY", "AUTHORED_BY"]
    links = {n["id"]: [(r, rng.choice(edges)) for r in rng.sample(records, rng.randint(0, 7))] for n in users + people}
    apps = (APP, "app-2")
    return World(users=users, people=people, links=links, readable=set(rng.sample(records, rng.randint(0, 40))),
                 record_ts={r: rng.choice([0, rng.randint(0, 8)]) for r in records}, apps=apps,
                 record_apps={r: rng.choice(apps) for r in records})


@pytest.mark.parametrize("seed", range(7000, 7040))
async def test_pruned_equality_and_limit_prefix_on_fresh_seeds(seed: int) -> None:
    """The answer equals the pruned world's at every limit, a smaller limit is a prefix of a larger
    one, and a connector narrowing keeps both."""
    world = _gen(seed)
    pruned = world.pruned()
    full = await _recent(world, limit=20)
    for limit in (1, 2, 4, 7, 20):
        assert await _recent(world, limit=limit) == await _recent(pruned, limit=limit) == full[:limit], (seed, limit)
    ctx, pruned_ctx = narrowed(context(world), ["app-2"]), narrowed(context(pruned), ["app-2"])
    assert await _recent(world, ctx=ctx) == await _recent(pruned, ctx=pruned_ctx), seed


@pytest.mark.parametrize("seed", range(7200, 7220))
async def test_every_listed_person_is_one_the_exact_email_finds_on_fresh_seeds(seed: int) -> None:
    world = _gen(seed)
    graph = graph_of(world)
    ctx = narrowed(context(world), ["app-2"]) if seed % 2 else context(world)
    ids = {n["id"]: n.get("email") for n in [*world.users, *world.people]}
    for person in (await _recent(world, graph=graph, ctx=ctx))[1:]:
        typed = await lookup_readable_people(graph, ctx, q=ids[person["id"]], roles=AUTHOR_FACET_ROLES, limit=20,
                                             caller_nodes=[("users", ME_KEY)])
        assert any(t["id"] == person["id"] and t["name"] == person["name"] for t in typed), (seed, person)


async def test_a_store_that_does_not_serve_the_scan_lists_the_caller_alone() -> None:
    """A store without ``get_recent_record_keys`` says so (``serves``); the answer is the caller, as an empty name always was."""
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    graph = graph_of(world)
    graph.serves = MagicMock(side_effect=lambda m: m != "get_recent_record_keys")
    assert await _recent(world, graph=graph) == [SELF]
    graph.get_recent_record_keys.assert_not_awaited()


async def test_the_route_on_a_store_that_does_not_serve_the_scan_answers_the_caller() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    with _Route(world) as route:
        route.graph.serves = MagicMock(side_effect=lambda m: m != "get_recent_record_keys")
        assert [(p.id, p.linked) for p in await route.call(q="")] == [(ME_KEY, True), ("u-priya", False)]


async def test_every_read_names_the_context_org() -> None:
    """Every store read carries the caller's org."""
    world = World(users=[ADA, PRIYA], people=[node("p-x", "Pat X", "priya@acme.test")],
                  links={"u-priya": authored("a1"), "p-x": authored("a2")}, readable={"a1", "a2"})
    graph = graph_of(world)
    await _recent(world, graph=graph)
    assert graph.get_recent_record_keys.await_args.args[0] == ORG
    assert graph.get_records_people_summary.await_args.args[1] == ORG
    assert graph.get_person_nodes.await_args.args[0] == ORG
    assert all(c.args[1] == ORG for c in graph.check_access.await_args_list)
    assert all(c.args[1] == ORG for c in graph.get_permitted_entity_records.await_args_list)


async def test_a_slow_store_past_the_deadline_is_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store slower than the deadline answers undecided, never a partial list."""
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    graph = graph_of(world)
    real = graph.get_records_people_summary.side_effect

    async def slow(*a: object, **k: object) -> list:
        await asyncio.Event().wait()  # never set: only the deadline ends this wait
        return await real(*a, **k)

    graph.get_records_people_summary = AsyncMock(side_effect=slow)
    monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 0.2)
    with pytest.raises(PeopleLookupUndecided):
        await _recent(world, graph=graph)


async def test_the_scan_is_narrowed_by_the_turns_scope() -> None:
    """The candidate scan gets the selection's filter, so records outside it take no place."""
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"})
    ctx = dataclasses.replace(context(world), row_scopes=(SelectionScope(app_ids=frozenset({APP})),))
    graph = graph_of(world)
    await _recent(world, graph=graph, ctx=ctx)
    within = graph.get_recent_record_keys.await_args.kwargs["within"]
    assert within is not None and within == candidate_filters(ctx.row_scopes)


# ---- the route ----------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _signed_in() -> Iterator[None]:
    with bind(OrgContext(ORG, USER, "user", "jwt", "req-1")):
        yield


class _Route:
    def __init__(self, world: World, *, me: dict | None = ME, fail: str | None = None) -> None:
        self.graph = graph_of(world, me=me, fail=fail)

    def __enter__(self) -> _Route:
        self._patch = patch.object(et, "_entity_state", AsyncMock(side_effect=lambda *_: {
            "filters": {}, "graph_provider": self.graph, "org_id": ORG, "user_id": USER}))
        self._patch.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._patch.stop()

    async def call(self, **params: object) -> list:
        request = MagicMock()
        request.state.user = {"orgId": ORG, "userId": USER, "email": "ada@acme.test"}
        request.app.container.logger.return_value = MagicMock()
        args = {"q": "", "agentKey": None, "role": "author", "limit": 20, "connectorIds": None, "members": True, **params}
        return await et.search_people(request, Response(), graph_provider=self.graph, **args)


def _world() -> World:
    return World(users=[ADA, PRIYA, PRADEEP], links={"u-priya": authored("a0"), "u-pradeep": authored("b0")},
                 readable={"a0"}, record_ts={"a0": 3})


async def test_route_lists_the_caller_then_recent_readable_authors() -> None:
    with _Route(_world()) as route:
        got = [p.model_dump() for p in await route.call(q="")]
    assert got == [{"id": ME_KEY, "name": "Ada Lovelace", "isCurrentUser": True, "linked": True},
                   {"id": "u-priya", "name": "Priya Shah", "isCurrentUser": False, "linked": True},
                   {"id": "u-pradeep", "name": "Pradeep Rao", "isCurrentUser": False, "linked": False}]


async def test_route_limit_one_is_the_caller_alone() -> None:
    with _Route(_world()) as route:
        assert [p.id for p in await route.call(q="", limit=1)] == [ME_KEY]


async def test_route_editor_role_reads_the_editor_edge_only() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": [("a0", "LAST_MODIFIED_BY")]}, readable={"a0"})
    with _Route(world) as route:
        assert [(p.id, p.linked) for p in await route.call(q="")] == [(ME_KEY, True), ("u-priya", False)]
        assert [(p.id, p.linked) for p in await route.call(q="", role="editor")] == [(ME_KEY, True), ("u-priya", True)]


@pytest.mark.parametrize("doc", [{**ME, "isActive": False}, {**ME, "kind": "service"}])
async def test_route_removed_caller_gets_nothing(doc: dict) -> None:
    with _Route(_world(), me=doc) as route:
        with pytest.raises(et.HTTPException) as raised:
            await route.call(q="")
        assert raised.value.status_code == 403
        route.graph.get_recent_record_keys.assert_not_awaited()


@pytest.mark.parametrize("fail", ["get_recent_record_keys", "check_access", "get_records_people_summary",
                                  "get_person_nodes", "get_permitted_entity_records", "get_entity_access_context"])
async def test_route_store_failure_is_503(fail: str) -> None:
    with _Route(_world(), fail=fail) as route:
        with pytest.raises(et.HTTPException) as raised:
            await route.call(q="")
        assert raised.value.status_code == 503


async def test_a_repeated_record_counts_once_toward_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store may return a record again on a later page (it moved between pages). It counts once toward the readable
    bound: with a bound of 5 and the first record repeated on page 2, the five newest distinct records' authors are
    listed, and the reads stay within ceil(keys returned / page) + 1."""
    monkeypatch.setattr(people_lookup, "RECENT_RECORD_SCAN", 5)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE", 3)
    monkeypatch.setattr(people_lookup, "RECENT_PAGE_MAX", 3)
    people = [node(f"u-{i}", f"P {i}", f"p{i}@acme.test") for i in range(10)]
    world = World(users=[ADA, *people], links={p["id"]: authored(f"r{i}") for i, p in enumerate(people)},
                  readable={f"r{i}" for i in range(10)}, record_ts={f"r{i}": 100_000 - i * 1000 for i in range(10)})
    graph = graph_of(world)
    real = graph.get_recent_record_keys.side_effect
    state: dict = {"page": 0, "first": None, "returned": 0}

    async def repeating(*args: object, **kwargs: object) -> list:
        keys = list(await real(*args, **kwargs))
        state["page"] += 1
        if state["page"] == 1 and keys:
            state["first"] = keys[0]
        elif state["page"] == 2 and state["first"] is not None and keys:
            keys = [state["first"], *keys][: len(keys)]
        state["returned"] += len(keys)
        return keys

    graph.get_recent_record_keys.side_effect = repeating
    got = _ids(await _recent(world, graph=graph))
    assert got == [ME_KEY, *[f"u-{i}" for i in range(5)]]
    assert graph.get_recent_record_keys.await_count <= math.ceil(state["returned"] / 3) + 1


EMAIL_ONLY = node("u-mail", "", "mail.only@acme.test")


async def test_a_member_with_an_email_and_no_name_is_listed_by_the_email() -> None:
    world = World(users=[ADA, PRIYA, EMAIL_ONLY], links={"u-priya": authored("a1"), "u-mail": authored("b1")},
                  readable={"a1", "b1"}, record_ts={"a1": 5, "b1": 9})
    got = await _recent(world)
    assert [(p["id"], p["name"]) for p in got] == [
        (ME_KEY, "Ada Lovelace"), ("u-mail", "mail.only@acme.test"), ("u-priya", "Priya Shah")]


async def test_an_outsider_named_only_by_first_and_last_name_is_listed_by_that_name() -> None:
    # A source person with first and last name and no full name (a CRM contact, say) keeps the name the summary chose;
    # an outsider is still never named by an email.
    alice = {"id": "p-alice", "firstName": "Alice", "lastName": "Smith", "email": "alice@partner.test"}
    world = World(users=[ADA, PRIYA], people=[alice], links={"u-priya": authored("a1"), "p-alice": authored("b1")},
                  readable={"a1", "b1"}, record_ts={"a1": 5, "b1": 9})
    got = await _recent(world)
    assert [(p["id"], p["name"]) for p in got] == [
        (ME_KEY, "Ada Lovelace"), ("p-alice", "Alice Smith"), ("u-priya", "Priya Shah")]


async def test_an_email_only_member_on_a_record_the_caller_cannot_read_is_not_listed() -> None:
    world = World(users=[ADA, PRIYA, EMAIL_ONLY], links={"u-priya": authored("a1"), "u-mail": authored("b1")},
                  readable={"a1"}, record_ts={"a1": 5, "b1": 9})
    assert _ids(await _recent(world)) == [ME_KEY, "u-priya"]
    assert await _recent(world) == await _recent(world.pruned())


async def test_an_outsider_with_an_email_and_no_name_is_not_listed() -> None:
    outsider = node("p-out", "", "out@elsewhere.test")
    world = World(users=[ADA], people=[outsider], links={"p-out": authored("b1")}, readable={"b1"}, record_ts={"b1": 9})
    assert _ids(await _recent(world)) == [ME_KEY]


async def test_the_recent_list_asks_for_email_names_and_no_other_reader_does() -> None:
    world = World(users=[ADA, PRIYA], links={"u-priya": authored("a1")}, readable={"a1"}, record_ts={"a1": 5})
    graph = graph_of(world)
    await _recent(world, graph=graph)
    assert graph.get_records_people_summary.await_args.kwargs["name_from_email"] is True
