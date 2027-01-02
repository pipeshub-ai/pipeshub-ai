"""``GET /search/people`` and ``lookup_readable_people``: the people a caller may pick in a people filter.

The lookup runs for real over a fake graph that answers as the stores do (``people_lookup_fakes``): the directory read
by name, the bounded readable-record probe (``entity_permissions.probe_any_readable``) and the access check, so
"linked to a readable record" and "named by q" are the product's decisions, not stubs. The route tests stand in only
for ``_entity_state`` and the agent route helpers.
"""
from __future__ import annotations

import random
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response

import app.edition_config  # noqa: F401  (the route modules load cleanly only after this)
from app.api.routes import entity_tools as et
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import entity_permissions, people_lookup
from app.modules.retrieval.people_lookup import lookup_readable_people, narrowed
from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
)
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

PRIYA = node("u-priya", "Priya Shah", "priya@acme.test")
PRADEEP = node("u-pradeep", "Pradeep Rao", "pradeep@acme.test")
PREM = node("u-prem", "Prem Nair", "prem@acme.test")
LENA = node("p-lena", "Lena Berg", "lena@outside.test")
PRIYA_PERSON = node("p-priya", "Priya S.", "priya@acme.test")


async def _lookup(world: World, q: str, *, roles: tuple[str, ...] = AUTHOR_FACET_ROLES, limit: int = 20,
                  org_id: str = ORG, graph: MagicMock | None = None) -> list[dict]:
    return await lookup_readable_people(
        graph or graph_of(world), context(world, org_id=org_id), q=q, roles=roles, limit=limit,
        caller_nodes=[("users", ME_KEY)],
    )


def _ids(got: list[dict]) -> list[str]:
    return [p["id"] for p in got]


# ---- the lookup ---------------------------------------------------------------------------------------------------
async def test_prefix_returns_only_readable_people() -> None:
    """TS-PPL-01: Priya has a readable authored record; Pradeep's are all unreadable; Prem is only in the directory.
    The stores prefix-match from 3 characters, so a 2-character query matches whole names only."""
    world = World(users=[PRIYA, PRADEEP, PREM], links={"u-priya": authored("a0", "a1"), "u-pradeep": authored(
        *(f"b{i}" for i in range(40)))}, readable={"a1"})
    assert await _lookup(world, "pri") == [{"id": "u-priya", "name": "Priya Shah", "isCurrentUser": False}]
    assert await _lookup(world, "pr") == []


async def test_role_is_the_facet_edge_only() -> None:
    """Author reads AUTHORED_BY only, Last modified by LAST_MODIFIED_BY only."""
    world = World(users=[PRIYA], links={"u-priya": [("a0", "LAST_MODIFIED_BY")]}, readable={"a0"})
    assert await _lookup(world, "priya") == []
    graph = graph_of(world)
    assert _ids(await _lookup(world, "priya", roles=LAST_MODIFIED_FACET_ROLES, graph=graph)) == ["u-priya"]
    refs = graph.get_permitted_entity_records.await_args.args[0]
    assert {t for ref in refs for t in (*ref["outTypes"], *ref["inTypes"])} == {"LAST_MODIFIED_BY"}


async def test_limit_capped_after_the_access_check() -> None:
    """At most 20, cut after the check: unreadable namesakes first by name never push a readable one out."""
    hidden = [node(f"u-a{i:02d}", f"Alex A{i:02d}", f"a{i}@acme.test") for i in range(30)]
    shown = [node(f"u-z{i:02d}", f"Alex Z{i:02d}", f"z{i}@acme.test") for i in range(25)]
    world = World(users=hidden + shown, links={u["id"]: authored(u["id"] + "-r") for u in hidden + shown},
                  readable={u["id"] + "-r" for u in shown})
    for limit in (20, 50):
        assert _ids(await _lookup(world, "alex", limit=limit)) == [u["id"] for u in shown][:20], limit


async def test_names_known_only_through_unreadable_records_never_push_a_readable_one_out() -> None:
    """250 non-members named "Priya A###", each linked only to an unreadable mail, sort before the
    readable "Priya Zed". Every name match is read before the check, so she is listed."""
    senders = [node(f"p-a{i:03d}", f"Priya A{i:03d}") for i in range(250)]
    zed = node("p-zed", "Priya Zed")
    world = World(people=[*senders, zed], links={**{s["id"]: authored(f"m{i}") for i, s in enumerate(senders)},
                                                 "p-zed": authored("z0")}, readable={"z0"})
    assert _ids(await _lookup(world, "priya")) == ["p-zed"]
    assert await _lookup(world, "priya") == await _lookup(world.pruned(), "priya")


async def test_an_exact_hit_known_only_through_unreadable_records_never_hides_a_prefix_hit() -> None:
    """A non-member named exactly "Priya", linked only to an unreadable mail, must not hide the
    readable "Priya Zed"."""
    world = World(people=[node("p-priya-x", "Priya"), node("p-zed", "Priya Zed")],
                  links={"p-priya-x": authored("m0"), "p-zed": authored("z0")}, readable={"z0"})
    assert _ids(await _lookup(world, "priya")) == ["p-zed"]
    assert await _lookup(world, "priya") == await _lookup(world.pruned(), "priya")


async def test_unreadable_namesakes_never_hide_a_readable_person() -> None:
    """120 members named "Priya A###" with 100 unreadable records each, and "Priya Zed" whose one
    readable record sits behind 25 unreadable ones. No round cap or count decides: she is listed, as in the deleted
    world."""
    namesakes = [node(f"u-a{i:03d}", f"Priya A{i:03d}", f"pa{i}@acme.test") for i in range(120)]
    zed = node("u-zed", "Priya Zed", "zed@acme.test")
    links = {u["id"]: authored(*(f"{u['id']}-{j}" for j in range(100))) for u in namesakes}
    links["u-zed"] = authored(*(f"zu{j}" for j in range(25)), "z-read")
    world = World(users=[*namesakes, zed], links=links, readable={"z-read"})
    assert _ids(await _lookup(world, "priya")) == ["u-zed"]
    assert await _lookup(world, "priya") == await _lookup(world.pruned(), "priya")


async def test_name_and_id_come_only_from_nodes_linked_to_a_readable_record() -> None:
    """Two non-member nodes share an email; "Alex Codename" is linked only to an unreadable record.
    The listed name and id are those of "Alex Smith", whose record is readable."""
    world = World(people=[node("p-a", "Alex Codename", "alex@outside.test"), node("p-b", "Alex Smith", "alex@outside.test")],
                  links={"p-a": authored("r2"), "p-b": authored("r1")}, readable={"r1"})
    assert await _lookup(world, "alex") == [{"id": "p-b", "name": "Alex Smith", "isCurrentUser": False}]


async def test_outsider_only_for_readers_of_p2() -> None:
    """TS-PPL-05 (D4): Lena (not a member) is listed, by name only, to a reader of P2, and to nobody else."""
    reader = World(people=[LENA], links={"p-lena": authored("P2")}, readable={"P2"})
    assert await _lookup(reader, "lena") == [{"id": "p-lena", "name": "Lena Berg", "isCurrentUser": False}]
    other = World(people=[LENA], links={"p-lena": authored("P2")}, readable={"X9"})
    assert await _lookup(other, "lena") == []


async def test_member_shown_only_through_her_own_records() -> None:
    """A member and a non-member of one email: when only the non-member's record is readable, the non-member is
    listed (her id and name), never the member."""
    links = {"u-priya": authored("m0", "m1"), "p-priya": authored("q0")}
    world = World(users=[PRIYA], people=[PRIYA_PERSON], links=links, readable={"q0"})
    assert await _lookup(world, "priya") == [{"id": "p-priya", "name": "Priya S.", "isCurrentUser": False}]
    both = World(users=[PRIYA], people=[PRIYA_PERSON], links=links, readable={"q0", "m1"})
    assert await _lookup(both, "priya") == [{"id": "u-priya", "name": "Priya Shah", "isCurrentUser": False}]


async def test_caller_first_and_marked() -> None:
    world = World(users=[node(ME_KEY, "Ada Lovelace", "ada@acme.test"), node("u-b", "Ada Byron", "byron@acme.test")],
                  links={ME_KEY: authored("c0"), "u-b": authored("a0")}, readable={"c0", "a0"})
    assert await _lookup(world, "ada") == [
        {"id": ME_KEY, "name": "Ada Lovelace", "isCurrentUser": True},
        {"id": "u-b", "name": "Ada Byron", "isCurrentUser": False},
    ]


async def test_limit_keeps_the_caller_and_the_first_names() -> None:
    """The cut comes after the order: at ``limit=1`` the caller is kept, and without the caller the first name in
    order is kept, whatever order the store returns the nodes in (here by id: "u-a" before "u-b" and the caller)."""
    world = World(users=[node(ME_KEY, "Ada Lovelace", "ada@acme.test"), node("u-a", "Ada Zed", "zed@acme.test"),
                         node("u-b", "Ada Byron", "byron@acme.test")],
                  links={ME_KEY: authored("c0"), "u-a": authored("a0"), "u-b": authored("b0")},
                  readable={"c0", "a0", "b0"})
    assert _ids(await _lookup(world, "ada", limit=1)) == [ME_KEY]
    world.readable.discard("c0")
    assert _ids(await _lookup(world, "ada", limit=1)) == ["u-b"]


async def test_nameless_outsider_is_left_out_and_never_given_an_email() -> None:
    world = World(people=[node("p-x", "", "x@outside.test")], links={"p-x": authored("x0")}, readable={"x0"})
    assert await _lookup(world, "x@outside.test") == []


async def test_other_org_is_never_read_or_listed() -> None:
    """TS-ISO-01/08 (unit half): the one graph read names the token's org; another org's lookup finds no one."""
    world = World(users=[PRIYA], people=[PRIYA_PERSON], links={"u-priya": authored("a0")}, readable={"a0"})
    graph = graph_of(world)
    await _lookup(world, "priya", graph=graph)
    assert {c.args[0] for c in graph.find_named_nodes.await_args_list} == {ORG}
    assert {c.args[1] for c in graph.get_permitted_entity_records.await_args_list} == {ORG}
    assert await _lookup(world, "priya", org_id=OTHER_ORG) == []


async def test_the_read_is_bounded_by_the_name_never_the_readable_set() -> None:
    """Scale: the lookup never enumerates what the caller can read. It reads the directory by the name's first word,
    page by page, and probes only the nodes the name rules could name."""
    world = World(users=[PRIYA, PRADEEP], links={"u-priya": authored("a0"), "u-pradeep": authored("b0")},
                  readable={"a0", "b0", *(f"x{i}" for i in range(5000))})
    graph = graph_of(world)
    assert _ids(await _lookup(world, "priya shah", graph=graph)) == ["u-priya"]
    first = graph.find_named_nodes.await_args_list[0]
    assert first.args[1] == "priya" and first.kwargs["limit"] == people_lookup.DIRECTORY_PAGE
    probed = [ref["id"] for call in graph.get_permitted_entity_records.await_args_list for ref in call.args[0]]
    assert set(probed) == {"users:u-priya"}
    graph.find_people_linked_to_records.assert_not_awaited()


async def test_a_name_that_matches_many_nodes_is_read_in_full_and_cut_after_the_access_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No count is taken before the access check. 2,500 "Sam" members, only the last 30 readable, the directory
    read in pages of 100: the 20 listed are the first readable ones by name, as in the deleted world."""
    monkeypatch.setattr(people_lookup, "DIRECTORY_PAGE", 100)
    # This case is about counts, not time: the fake store is slow on 2,500 refs under a loaded worker.
    monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 120.0)
    many = [node(f"u-{i:04d}", f"Sam {i:04d}", f"s{i}@acme.test") for i in range(2500)]
    world = World(users=many, links={u["id"]: authored(u["id"] + "-r") for u in many},
                  readable={f"u-{i:04d}-r" for i in range(2470, 2500)})
    graph = graph_of(world)
    got = await _lookup(world, "sam", graph=graph)
    assert _ids(got) == [f"u-{i:04d}" for i in range(2470, 2490)]
    assert got == await _lookup(world.pruned(), "sam")
    # 25 directory pages (and the empty 26th), then the members of the 2,500 named emails, ``EMAILS_PER_READ`` a read:
    # reads by name and email cost no access check, so they are made before it, for every person the name names.
    assert graph.find_named_nodes.await_count == 26
    assert graph.find_nodes_by_emails.await_count == -(-2500 // people_lookup.EMAILS_PER_READ)
    assert len({a for c in graph.find_nodes_by_emails.await_args_list for a in c.args[1]}) == 2500
    afters = [c.kwargs["after"] for c in graph.find_named_nodes.await_args_list]
    assert afters[0] is None and afters[1] == ("users", "u-0099")


async def test_no_count_of_nodes_fails_the_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the deadline ends a lookup undecided: there is no memory guard on the nodes a name names. However many
    readable or unreadable nodes it names, the lookup lists the first ``limit``, as with unreadable records deleted."""
    monkeypatch.setattr(people_lookup, "DIRECTORY_PAGE", 10)
    assert not hasattr(people_lookup, "MAX_DIRECTORY_NODES")
    many = [node(f"u-{i:04d}", f"Sam {i:04d}", f"s{i}@acme.test") for i in range(40)]
    hidden = World(users=many, links={u["id"]: authored(u["id"] + "-r") for u in many}, readable={"u-0000-r"})
    assert _ids(await _lookup(hidden, "sam")) == ["u-0000"]
    seen = World(users=many, links=hidden.links, readable={u["id"] + "-r" for u in many})
    for world in (seen, seen.pruned()):
        assert _ids(await _lookup(world, "sam")) == [f"u-{i:04d}" for i in range(20)]
    assert issubclass(people_lookup.PeopleLookupUndecided, PermissionVerificationUnavailableError)


@pytest.mark.parametrize("budget", ["deadline", "scan_cap", "slow_directory"])
async def test_an_undecided_lookup_fails_as_try_again_never_a_part(budget: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline (owner: timing, so the generic error is acceptable) fails the whole lookup, never answers a list
    or no one that unreadable records decided: Priya Zed's readable record is reachable, Priya Late's sits behind
    unreadable ones. A store's newest-first scan cap is no budget of the lookup: it answers in full."""
    import asyncio

    from tests.unit.api.routes import people_lookup_fakes as fakes

    zed, late = node("u-zed", "Priya Zed", "zed@acme.test"), node("u-late", "Priya Late", "late@acme.test")
    # Priya Late's readable record is the 41st of 61 newest first, and the 21st in the fake's any-order window (the
    # reverse): outside both the first any-order window (20) and the walk's scan cap (30).
    late_records = [*(f"l{j}" for j in range(40)), "l-read", *(f"l{j}" for j in range(40, 60))]
    world = World(users=[zed, late], links={"u-zed": authored("z0"), "u-late": authored(*late_records)},
                  readable={"z0", "l-read"})
    assert _ids(await _lookup(world, "priya")) == ["u-late", "u-zed"]
    graph = graph_of(world)
    if budget == "deadline":
        monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 0.0)
    elif budget == "scan_cap":
        monkeypatch.setattr(fakes, "SCAN_CAP", 30)
        graph = graph_of(world)
    else:
        monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 0.05)
        real = graph.find_named_nodes.side_effect

        async def slow(*args: object, **kwargs: object) -> list:
            await asyncio.sleep(1)
            return await real(*args, **kwargs)

        graph.find_named_nodes.side_effect = slow
    if budget == "scan_cap":
        assert _ids(await _lookup(world, "priya", graph=graph)) == ["u-late", "u-zed"]
        assert _ids(await _lookup(world, "priya zed", graph=graph)) == ["u-zed"]
        return
    with pytest.raises(people_lookup.PeopleLookupUndecided):
        await _lookup(world, "priya", graph=graph)


async def test_an_incomplete_probe_never_lists_part_of_the_answer() -> None:
    """``probe_any_readable`` reports a ref it left undecided; the lookup then fails as try again."""
    world = World(users=[PRIYA], links={"u-priya": authored("a0")}, readable={"a0"})
    incomplete = entity_permissions.ReadableProbe(found={("person", "users:u-priya"): 0}, complete=False)
    with patch.object(people_lookup, "probe_any_readable", AsyncMock(return_value=incomplete)), \
            pytest.raises(people_lookup.PeopleLookupUndecided):
        await _lookup(world, "priya")


async def test_connector_ids_only_narrow() -> None:
    """``narrowed`` keeps the context to the named apps; an app the caller does not reach adds nothing."""
    world = World(users=[PRIYA], links={"u-priya": authored("a0", "b0")}, readable={"a0", "b0"}, apps=(APP, "app-2"),
                  record_apps={"b0": "app-2"})
    graph = graph_of(world)
    ctx = context(world)
    assert _ids(await lookup_readable_people(graph, narrowed(ctx, ["app-2"]), q="priya", roles=AUTHOR_FACET_ROLES,
                                             limit=20, caller_nodes=[])) == ["u-priya"]
    only_b = World(users=[PRIYA], links={"u-priya": authored("b0")}, readable={"b0"}, apps=(APP, "app-2"),
                   record_apps={"b0": "app-2"})
    assert await lookup_readable_people(graph_of(only_b), narrowed(context(only_b), [APP]), q="priya",
                                        roles=AUTHOR_FACET_ROLES, limit=20, caller_nodes=[]) == []
    assert narrowed(ctx, ["app-9"]).app_ids == frozenset()
    assert narrowed(ctx, None) is ctx


@pytest.mark.parametrize("q", ["o'br", 'pri"; DROP', "pri%", "pri_", r"pri\x", "pri.*", "pri) OR 1=1 --", "${pri}", "pri` RETURN"])
async def test_injection_chars_in_q_are_literal(q: str) -> None:
    world = World(users=[PRIYA], links={"u-priya": authored("a0")}, readable={"a0"})
    graph = graph_of(world)
    assert await _lookup(world, q, graph=graph) == []
    sent = graph.find_named_nodes.await_args
    assert sent is None or sent.args[1] in q.lower()


async def test_outage_raises() -> None:
    """TS-ISO-09: a failed read is an error, never an empty list."""
    world = World(users=[PRIYA], people=[LENA], links={"u-priya": authored("a0")}, readable={"a0"})
    with pytest.raises(PermissionVerificationUnavailableError):
        await _lookup(world, "priya", graph=graph_of(world, fail="find_named_nodes"))
    with pytest.raises(PermissionVerificationUnavailableError):
        await _lookup(world, "priya", graph=graph_of(world, fail="check_access"))


async def test_empty_org_raises_before_any_read() -> None:
    """TS-ISO-05: no org, no query."""
    world = World(users=[PRIYA], links={"u-priya": authored("a0")}, readable={"a0"})
    graph = graph_of(world)
    with pytest.raises(ValueError):
        await lookup_readable_people(graph, context(world, org_id=""), q="priya", roles=AUTHOR_FACET_ROLES,
                                     limit=20, caller_nodes=[])
    graph.find_named_nodes.assert_not_awaited()


async def test_nothing_readable_lists_no_one() -> None:
    world = World(users=[PRIYA], links={"u-priya": authored("a0")}, readable=set())
    assert await _lookup(world, "priya") == []


def _generated(seed: int) -> World:
    """Namesakes, many unreadable records, orphan non-members and shared emails, at random."""
    rnd = random.Random(seed)
    first = ["Priya", "Prem", "Alex", "Ana"]
    users, people, links, readable = [], [], {}, set()
    for i in range(rnd.randint(8, 20)):
        name = f"{rnd.choice(first)} {rnd.choice(['Shah', 'Rao', 'Zed', 'Ng'])}"
        email = f"m{rnd.randint(0, 6)}@acme.test"
        users.append(node(f"u{i:02d}", name, email))
    for i in range(rnd.randint(8, 30)):
        name = rnd.choice([f"{rnd.choice(first)} {rnd.choice(['Shah', 'Lee'])}", rnd.choice(first), ""])
        email = rnd.choice(["", f"m{rnd.randint(0, 6)}@acme.test", f"o{rnd.randint(0, 3)}@outside.test"])
        people.append(node(f"p{i:02d}", name, email))
    record = 0
    for n in users + people:
        if rnd.random() < 0.2:
            continue  # an orphan: in the directory only
        for _ in range(rnd.choice([1, 2, 5, 40])):
            record += 1
            edge = rnd.choice(["AUTHORED_BY", "AUTHORED_BY", "LAST_MODIFIED_BY"])
            links.setdefault(n["id"], []).append((f"r{record}", edge))
            if rnd.random() < 0.25:
                readable.add(f"r{record}")
    return World(users=users, people=people, links=links, readable=readable)


@pytest.mark.parametrize("seed", range(12))
async def test_generated_worlds_answer_as_with_unreadable_records_deleted(seed: int) -> None:
    """Unreadable-records property: for every query and role, the answer equals the answer on the same world with every record the reader
    cannot read deleted (and the non-members it leaves linked to nothing). Every listed id is linked to a readable
    record by the role asked, the caller included."""
    world = _generated(seed)
    pruned = world.pruned()
    for roles in (AUTHOR_FACET_ROLES, LAST_MODIFIED_FACET_ROLES):
        edge = "AUTHORED_BY" if roles == AUTHOR_FACET_ROLES else "LAST_MODIFIED_BY"
        for q in ("pri", "priya", "prem shah", "alex", "ana", "ana ng", "m1@acme.test", "o2@outside.test", "zz"):
            got = await _lookup(world, q, roles=roles)
            assert got == await _lookup(pruned, q, roles=roles), (seed, q, roles)
            for person in got:
                assert any(k in world.readable and e == edge for k, e in world.links.get(person["id"], ())), (seed, q)


async def _main_lookup(world: World, q: str, roles: tuple[str, ...], limit: int = 20) -> list[dict]:
    """The matching before this change (the reference): ``people_filter.readable_people_named`` over the reader-checked
    map of readable records, then the same grouping, caller-first name order and cut."""
    from app.modules.retrieval.people_filter import readable_people_named
    from app.modules.retrieval.person_roles import edge_types_for

    asked = " ".join(q.split())
    if len(asked) < people_lookup.MIN_QUERY_CHARS or not world.readable:
        return []
    nodes = await readable_people_named(
        graph_of(world), org_id=ORG, query=asked, edge_types=edge_types_for(roles),
        accessible={k: k for k in world.readable},
    )
    mine = {("users", ME_KEY)}
    shown = [e for g in people_lookup._people(nodes) if (e := people_lookup._entry(g, mine)) is not None]
    shown.sort(key=lambda p: (not p["isCurrentUser"], p["name"].casefold(), p["id"]))
    return shown[: max(1, min(limit, people_lookup.MAX_LIMIT))]


def _parity_world(seed: int) -> World:
    """Exact names beside prefix names, first + last names that differ from the full name, mixed case, extra and
    non-breaking spaces, emails shared by users whose names lack the fragment, the caller, and orphans."""
    rnd = random.Random(1000 + seed)
    first = ["Priya", "PRIYA", "Pri", "Prem", "Ana", "Anand", "Al"]
    last = ["Shah", "Rao", "Shahid", "Ng", "Priyanka"]
    users, people, links, readable = [], [], {}, set()

    def name() -> str:
        sep = rnd.choice([" ", " ", "  ", "\u00a0"])
        return rnd.choice([f"{rnd.choice(first)}{sep}{rnd.choice(last)}", rnd.choice(first), "", f" {rnd.choice(first)}"])

    for i in range(rnd.randint(10, 24)):
        n = node(ME_KEY if i == 0 else f"u{i:02d}", name(), rnd.choice([f"m{rnd.randint(0, 5)}@acme.test",
                                                                          f"pri{rnd.randint(0, 3)}@acme.test",
                                                                          f" M{rnd.randint(0, 5)}@Acme.test", ""]))
        if rnd.random() < 0.3:
            n.update(firstName=rnd.choice(first), lastName=rnd.choice(last))
        users.append(n)
    for i in range(rnd.randint(10, 30)):
        n = node(f"p{i:02d}", name(), rnd.choice(["", f"m{rnd.randint(0, 5)}@acme.test", f"o{rnd.randint(0, 3)}@out.test"]))
        if rnd.random() < 0.3:
            n.update(firstName=rnd.choice(first), lastName=rnd.choice(last))
        people.append(n)
    record = 0
    for n in users + people:
        if rnd.random() < 0.2:
            continue
        for _ in range(rnd.choice([1, 2, 3, 30])):
            record += 1
            links.setdefault(n["id"], []).append((f"r{record}", rnd.choice(["AUTHORED_BY", "LAST_MODIFIED_BY"])))
            if rnd.random() < 0.3:
                readable.add(f"r{record}")
    return World(users=users, people=people, links=links, readable=readable)


_PARITY_QUERIES = ("pr", "pri", "priya", "PRIYA", "priya shah", "priya  shah", "shah", "sha", "an", "ana", "anand",
                   "al", "al ng", "m1@acme.test", "pri2@acme.test", "o1@out.test", "@acme", "acme.test", "pri1", "zz")


async def test_email_widening_keeps_a_user_the_name_rules_do_not_name() -> None:
    """Email widening: "Ana" is named; "Banana Split" shares her email and holds the fragment only mid-word, and
    "Zed Other" shares it with no fragment at all. Each joins her group when readable, as before; an unreadable sharer
    never does, and the email reads come after the access check (none for a name nobody readable holds)."""
    ana, banana, zed = node("u-ana", "Ana", "m1@acme.test"), node("u-banana", "Banana Split", "m1@acme.test"), node("u-zed", "Zed Other", "M1@acme.test ")
    world = World(users=[ana, banana, zed], links={"u-ana": authored("a"), "u-banana": authored("b"), "u-zed": authored("z")},
                  readable={"a", "b", "z"})
    for w in (world, World(users=world.users, links=world.links, readable={"a"}), World(users=world.users, links=world.links, readable={"b", "z"})):
        assert await _lookup(w, "ana") == await _main_lookup(w, "ana", AUTHOR_FACET_ROLES), w.readable
    graph = graph_of(World(users=world.users, links=world.links, readable={"b", "z"}))
    await _lookup(World(users=world.users, links=world.links, readable={"b", "z"}), "ana", graph=graph)
    assert [c.args[1] for c in graph.find_named_nodes.await_args_list] == ["ana"]


@pytest.mark.parametrize("seed", range(40))
async def test_matching_and_order_equal_the_lookup_before_this_change(seed: int) -> None:
    """The bounded lookup keeps the matching of the lookup it replaces: exact before prefix over readable nodes
    only, a prefix of any word of the name or of the email's local part from 3 characters, every user of a matched
    email, the caller first, then by display name, then id; and the cut after the access check."""
    world = _parity_world(seed)
    for roles in (AUTHOR_FACET_ROLES, LAST_MODIFIED_FACET_ROLES):
        for q in _PARITY_QUERIES:
            for limit in (20, 3):
                assert await _lookup(world, q, roles=roles, limit=limit) == await _main_lookup(world, q, roles, limit), (
                    seed, q, roles, limit)


# ---- the route ----------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _signed_in() -> Iterator[None]:
    with bind(OrgContext(ORG, USER, "user", "jwt", "req-1")):
        yield


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"orgId": ORG, "userId": USER, "email": "ada@acme.test"}
    request.app.container.logger.return_value = MagicMock()
    request.app.container.config_service.return_value = MagicMock()
    return request


class _Route:
    """The route over ``world``: ``_entity_state`` stands in; everything else is real."""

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
        args = {"q": "", "agentKey": None, "role": "author", "limit": 20, "connectorIds": None, "members": True, **params}
        self.response = Response()
        return await et.search_people(_request(), self.response, graph_provider=self.graph, **args)


def _priya_world() -> World:
    return World(users=[node(ME_KEY, "Ada Lovelace", "ada@acme.test"), PRIYA, PRADEEP],
                 links={"u-priya": authored("a0"), "u-pradeep": authored(*(f"b{i}" for i in range(5)))}, readable={"a0"})


async def test_short_q_400_empty_q_self_only_limit_capped() -> None:
    """TS-PPL-02 (the empty q is PPL-RECENT)."""
    with _Route(_priya_world()) as route:
        for q in ("p", "  p "):
            with pytest.raises(HTTPException) as short:
                await route.call(q=q)
            assert short.value.status_code == 400
        # An empty q lists the caller first, then recent readable authors (test_search_people_recent.py); it never
        # reads the directory by name.
        me = await route.call(q="")
        assert me[0].model_dump() == {"id": ME_KEY, "name": "Ada Lovelace", "isCurrentUser": True, "linked": True}
        assert [p.id for p in me if p.linked] == [ME_KEY, "u-priya"]
        # Then the org's other members (test_search_people_members.py).
        assert [(p.id, p.linked) for p in me[2:]] == [("u-pradeep", False)]
        route.graph.find_named_nodes.assert_not_awaited()
    # the declared bound: FastAPI answers 422 above 20
    api = next(r for r in et.router.routes if getattr(r, "path", "") == "/search/people")
    limit = next(p for p in api.dependant.query_params if p.name == "limit")
    assert {type(m).__name__: getattr(m, "le", getattr(m, "ge", None)) for m in limit.field_info.metadata}["Le"] == 20


@pytest.mark.parametrize("q", ["", "priya", "nobody"])
async def test_the_answer_says_beside_the_list_when_a_source_was_left_out(monkeypatch: pytest.MonkeyPatch, q: str) -> None:
    """It is a bare list, so a header says it: whether someone was found or not, and only inside ``connectorIds``."""
    far, unnamed = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))

    async def said(reach: dict[str, object], **params: object) -> tuple[list[str], str | None]:
        monkeypatch.setattr(et, "load_entity_access_context", AsyncMock(return_value=replace(context(_priya_world()), **reach)))
        with _Route(_priya_world()) as route:
            people = [p.id for p in await route.call(q=q, **params)]
            return people, route.response.headers.get(et.SOURCES_LEFT_OUT_HEADER)

    whole, header = await said({})
    assert header is None
    apart = {"by_record_app_ids": frozenset({far, unnamed}), "app_names": {far: "Far Archive"}}
    assert await said(apart) == await said({"left_out": True}) == (whole, "true")
    # Narrowed to a source that was read, nothing is missing; to one that was not, it is.
    assert await said(apart, connectorIds=APP) == (whole, None)
    assert (await said(apart, connectorIds=far))[1] == "true"
    # An id the store gives no name for answers as one that names nothing does.
    assert await said(apart, connectorIds=unnamed) == await said(apart, connectorIds=str(uuid.UUID(int=3)))
    assert (await said({"left_out": True}, connectorIds=APP))[1] == "true"


async def test_route_lists_readable_people_only() -> None:
    """TS-ISO-02: no match and another org's name answer [] the same way. A member linked only to unreadable records is
    listed as any member with nothing readable is (``linked`` false), so the answer tells nothing of those records."""
    with _Route(_priya_world()) as route:
        assert [p.id for p in await route.call(q="priya")] == ["u-priya"]
        for q in ("nobody here", "sam@globex.test"):
            assert await route.call(q=q) == []
        unreadable = [p.model_dump() for p in await route.call(q="pradeep")]
    no_records = _priya_world()
    no_records.links.pop("u-pradeep")
    with _Route(no_records) as route:
        assert [p.model_dump() for p in await route.call(q="pradeep")] == unreadable == [
            {"id": "u-pradeep", "name": "Pradeep Rao", "isCurrentUser": False, "linked": False}]
        args, _ = route.graph.get_entity_access_context.await_args
        assert args[:2] == (USER, ORG)


async def test_route_answer_equals_the_answer_with_unreadable_records_deleted() -> None:
    """The unreadable-records property through the route: the body on a world equals the body on it with unreadable records deleted."""
    for seed in range(6):
        world = _generated(seed)
        for q in ("pri", "alex", "ana ng", "m3@acme.test"):
            answers = []
            for w in (world, world.pruned()):
                with _Route(w) as route:
                    answers.append([p.model_dump() for p in await route.call(q=q)])
            assert answers[0] == answers[1], (seed, q)


@pytest.mark.parametrize("doc", [{**ME, "isActive": False}, {**ME, "kind": "service"}])
async def test_removed_caller_gets_nothing(doc: dict) -> None:
    """TS-ISO-03 (route half): a removed member's token, still unexpired, lists no one, not even herself."""
    with _Route(_priya_world(), me=doc) as route:
        for q in ("", "priya"):
            with pytest.raises(HTTPException) as raised:
                await route.call(q=q)
            assert raised.value.status_code == 403
        route.graph.find_named_nodes.assert_not_awaited()


@pytest.mark.parametrize("doc", [None, {**ME, "orgId": OTHER_ORG}, {k: v for k, v in ME.items() if k != "orgId"},
                                 {k: v for k, v in ME.items() if k not in ("_key", "id")}])
async def test_caller_node_outside_the_token_org_fails_closed(doc: dict | None) -> None:
    """The caller's user node is read by id; one that is missing, keyless or not in the token's org is unknown state,
    so the route answers 503 and reads no one."""
    with _Route(_priya_world(), me=doc) as route:
        for q in ("", "priya"):
            with pytest.raises(HTTPException) as raised:
                await route.call(q=q)
            assert raised.value.status_code == 503
        route.graph.find_named_nodes.assert_not_awaited()


@pytest.mark.parametrize("fail", ["find_named_nodes", "get_user_by_user_id", "get_entity_access_context", "check_access",
                                  "deadline"])
async def test_route_outage_is_503(fail: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store outage, and a lookup the deadline left undecided, are the same generic "try again" 503."""
    if fail == "deadline":
        monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 0.0)
    with _Route(_priya_world(), fail=None if fail == "deadline" else fail) as route:
        with pytest.raises(HTTPException) as raised:
            await route.call(q="priya")
    assert raised.value.status_code == 503
    assert "priya" not in str(raised.value.detail).casefold()


class _Agents:
    """The agent route helpers the people route reuses, patched as one."""

    def __init__(self, *, agent: dict | None, can_use: bool) -> None:
        self.agent, self.can_use = agent, can_use
        self.resolved = AsyncMock(return_value={"apps": ["app-1"], "kb": []})
        self.for_chat = AsyncMock(side_effect=lambda a, *_, **__: a)

    def patches(self, graph: MagicMock) -> object:
        from contextlib import ExitStack

        from app.api.routes import agent as agent_routes

        graph.get_agent = AsyncMock(return_value=self.agent)
        graph.check_agent_permission = AsyncMock(return_value={"role": "viewer"} if self.can_use else None)
        stack = ExitStack()
        stack.enter_context(patch.object(agent_routes, "_get_user_document", AsyncMock(return_value={"_key": ME_KEY, "email": "ada@acme.test"})))
        stack.enter_context(patch.object(agent_routes, "_require_live_person", MagicMock()))
        stack.enter_context(patch.object(agent_routes, "agent_for_chat", self.for_chat))
        stack.enter_context(patch.object(agent_routes, "_resolve_turn_filters", self.resolved))
        stack.enter_context(patch("app.api.middlewares.identified_caller.refuse_unidentified_caller", MagicMock()))
        return stack


@pytest.mark.parametrize("case", ["missing", "other_org", "not_shared"])
async def test_agent_scope_and_unusable_agent_404(case: str) -> None:
    """TS-PPL-03 (unit half): an agent the caller cannot use is a 404 whatever the reason, and no one is looked up."""
    agent = None if case == "missing" else {"_key": "ag-1", "orgId": OTHER_ORG if case == "other_org" else ORG, "knowledge": []}
    agents = _Agents(agent=agent, can_use=case != "not_shared")
    with _Route(_priya_world()) as route, agents.patches(route.graph), pytest.raises(HTTPException) as raised:
        await route.call(q="priya", agentKey="ag-1")
    assert raised.value.status_code == 404
    route.graph.find_named_nodes.assert_not_awaited()
    route.graph.get_entity_access_context.assert_not_awaited()


async def test_assistant_key_reads_the_callers_own_scope() -> None:
    """The default assistant's placeholder key is no saved agent: no agent is read, and the answer and the scope read
    are those of a call without ``agentKey``."""
    from app.agents.run_definition import ASSISTANT_AGENT_KEY

    agents = _Agents(agent={"_key": "ag-1", "orgId": ORG, "knowledge": []}, can_use=True)
    with _Route(_priya_world()) as route, agents.patches(route.graph):
        assistant = await route.call(q="priya", agentKey=ASSISTANT_AGENT_KEY)
        assistant_scope = route.graph.get_entity_access_context.await_args
        route.graph.get_agent.assert_not_awaited()
        agents.resolved.assert_not_awaited()
        plain = await route.call(q="priya")
        assert assistant == plain and assistant_scope == route.graph.get_entity_access_context.await_args


async def test_agent_scope_reads_the_agents_knowledge_as_the_caller() -> None:
    agents = _Agents(agent={"_key": "ag-1", "orgId": ORG, "knowledge": [{"connectorId": "app-1"}], "isServiceAccount": True},
                     can_use=True)
    with _Route(_priya_world()) as route, agents.patches(route.graph):
        assert [p.id for p in await route.call(q="priya", agentKey="ag-1")] == ["u-priya"]
    kwargs = agents.resolved.await_args.kwargs
    assert kwargs["agent_knowledge"] == [{"connectorId": "app-1"}] and kwargs["requested_filters"] is None
    assert kwargs["retrieval_user_id"] == USER and kwargs["caller_user_id"] == USER
    # No skill is used here, so none is read.
    assert agents.for_chat.await_args.kwargs["skills"] is False
    # The probe reads the agent's knowledge, as the caller.
    args, _ = route.graph.get_entity_access_context.await_args
    assert args[:3] == (USER, ORG, ["app-1"])


async def test_agent_scope_narrows_the_recent_authors() -> None:
    """With an agentKey the empty-q list reads the agent's knowledge only (here app-2)."""
    world = World(users=[node(ME_KEY, "Ada Lovelace", "ada@acme.test"), PRIYA, PRADEEP],
                  links={"u-priya": authored("a1"), "u-pradeep": authored("b1")}, readable={"a1", "b1"},
                  apps=(APP, "app-2"), record_apps={"b1": "app-2"})
    agents = _Agents(agent={"_key": "ag-1", "orgId": ORG, "knowledge": [{"connectorId": "app-2"}]}, can_use=True)
    agents.resolved = AsyncMock(return_value={"apps": ["app-2"], "kb": []})
    with _Route(world) as route, agents.patches(route.graph):
        got = await route.call(q="", agentKey="ag-1")
        assert [p.id for p in got if p.linked] == [ME_KEY, "u-pradeep"]
        # Priya authored only outside the agent's knowledge: a member with nothing readable there.
        assert [(p.id, p.linked) for p in got[2:]] == [("u-priya", False)]


async def test_route_keeps_to_connector_ids_and_bounds_them() -> None:
    """``connectorIds`` narrows the lookup to those sources; more than 100 is a 400 that echoes none of them."""
    world = World(users=[node(ME_KEY, "Ada Lovelace", "ada@acme.test"), PRIYA], links={"u-priya": authored("b0")},
                  readable={"b0"}, apps=(APP, "app-2"), record_apps={"b0": "app-2"})
    with _Route(world) as route:
        assert [(p.id, p.linked) for p in await route.call(q="priya", connectorIds="app-2")] == [("u-priya", True)]
        assert [(p.id, p.linked) for p in await route.call(q="priya", connectorIds=APP)] == [("u-priya", False)]
        assert [(p.id, p.linked) for p in await route.call(q="priya", connectorIds="app-9,")] == [("u-priya", False)]
        with pytest.raises(HTTPException) as raised:
            await route.call(q="priya", connectorIds=",".join(f"app-{i}" for i in range(101)))
        assert raised.value.status_code == 400 and "app-" not in str(raised.value.detail)


def test_route_matches_the_published_spec() -> None:
    """The Python route takes exactly the parameters, bounds and response fields the OpenAPI spec publishes, and the
    spec names every 4xx the route gives."""
    from pathlib import Path

    import yaml

    spec = yaml.safe_load((Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text())
    op = spec["paths"]["/search/people"]["get"]
    route = next(r for r in et.router.routes if getattr(r, "path", "") == "/search/people")
    assert sorted(p["name"] for p in op["parameters"]) == sorted(p.name for p in route.dependant.query_params)
    assert sorted(spec["components"]["schemas"]["PersonOption"]["properties"]) == sorted(et.PersonOption.model_fields)
    assert next(p for p in op["parameters"] if p["name"] == "limit")["schema"]["maximum"] == et.PEOPLE_MAX_LIMIT
    bad = op["responses"]["400"]["description"]
    for msg in (et.PEOPLE_QUERY_TOO_SHORT_MSG, et.PEOPLE_AGENT_TOO_LARGE_MSG):
        assert msg in bad, msg
    assert "removed" in op["responses"]["403"]["description"]


def test_the_lookup_reads_no_readable_set() -> None:
    """Scale: neither the lookup nor the route builds the reader-checked map of every readable record
    (``allowed_scope``) or reads the people of a list of records (``find_people_linked_to_records``)."""
    import inspect

    source = inspect.getsource(people_lookup).split("\n\"\"\"\n", 1)[1] + inspect.getsource(et.search_people)
    for name in ("allowed_scope", "readable_map", "find_people_linked_to_records", "readable_people_named"):
        assert name not in source, name


# ---- The email widening, one read per batch ---------------------------------------------------------------
async def test_the_email_widening_reads_many_addresses_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The users sharing a listed person's email are read ``EMAILS_PER_READ`` addresses a read, never one read each,
    and still join that person: Priya's second account (no "priya" in its name or email) is listed with her."""
    monkeypatch.setattr(people_lookup, "EMAILS_PER_READ", 2)
    many = [node(f"u-p{i}", f"Priya {i}", f"x{i}@acme.test") for i in range(5)]
    twin = node("u-twin", "Account Two", "x3@acme.test")
    world = World(users=[*many, twin], links={u["id"]: authored(u["id"] + "-r") for u in [*many, twin]},
                  readable={u["id"] + "-r" for u in [*many, twin]})
    graph = graph_of(world)
    got = await _lookup(world, "priya", graph=graph)
    assert got == await _lookup(world.pruned(), "priya")
    probed = {ref["id"] for c in graph.get_permitted_entity_records.await_args_list for ref in c.args[0]}
    assert "users:u-twin" in probed
    # 5 addresses, 2 a read.
    assert graph.find_nodes_by_emails.await_count == 3
    assert sorted(a for c in graph.find_nodes_by_emails.await_args_list for a in c.args[1]) == [f"x{i}@acme.test" for i in range(5)]


async def test_the_email_read_pages_and_counts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The members of a listed email are read page by page after the last ``(collection, id)``, with no count: four
    accounts of one email, a page of one, the three readable ones listed together as with the hidden one deleted."""
    monkeypatch.setattr(people_lookup, "EMAIL_PAGE", 1)
    accounts = [node(f"u-x{i}", f"Account {i}", "x@acme.test") for i in range(4)]
    priya = node("u-p0", "Priya 0", "x@acme.test")
    world = World(users=[priya, *accounts], links={u["id"]: authored(u["id"] + "-r") for u in [priya, *accounts]},
                  readable={u["id"] + "-r" for u in [priya, *accounts[:3]]})
    graph = graph_of(world)
    got = await _lookup(world, "priya", graph=graph)
    assert got == await _lookup(world.pruned(), "priya") and len(got) == 1
    afters = [c.kwargs["after"] for c in graph.find_nodes_by_emails.await_args_list]
    assert afters == [None, ("users", "u-p0"), ("users", "u-x0"), ("users", "u-x1"), ("users", "u-x2"), ("users", "u-x3")]


async def test_an_email_read_outage_is_never_no_one() -> None:
    world = World(users=[node("u-p0", "Priya 0", "x0@acme.test")], links={"u-p0": authored("r0")}, readable={"r0"})
    with pytest.raises(PermissionVerificationUnavailableError):
        await _lookup(world, "priya", graph=graph_of(world, fail="find_nodes_by_emails"))
