"""``resolve_people_refs``: ``filters.people`` clauses to the people (user and person nodes of the org) a search
filters by, and so to the records the caller may see that match them.

The provider is an in-memory graph over an oracle world (``people_world``). ``scope`` turns the refs into the matching
virtual record ids the caller reads, as the record-filter engine does (a record matches through its own edges to the
ref's nodes, and counts only through the record the caller reads its virtual record id by); each answer is compared
with the reference model (``people_oracle.allowed``). The engine itself is held to the model and to the deleted world
on the real stores (``tests/integration/graph_db/record_filter_oracle_support.py``).

The cases of the removed allow-list path (its candidate scan, scan cap, "too broad" re-match and reader-key check) went
with it: the engine's own rules are in ``test_record_filter_engine.py`` (too broad, deadline, a reader with no graph
user, the deleted world) and ``record_filter_hot_unreadable_support.py`` (unreadable records past the cap).
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.people_filter import resolve_people_refs
from app.services.graph_db.common.utils import person_query_ref
from tests.unit.modules.retrieval.people_oracle import allowed, token
from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    J1,
    K1,
    K2,
    LENA,
    MEI,
    ORG_A,
    ORG_B,
    P1,
    P2,
    PERSON_TO_RECORD_EDGES,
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
    build_spec_world,
    shared_key_world,
)

PRIYA_A_PERSON, P3 = "p-priya-acme", "P3"


class FakeGraph:
    """The provider methods the people filter reads, answered from ``world`` as the real stores do (org gates included).

    ``fail`` names a method that raises, as a store outage would. ``gate_people=False`` drops the people predicate's org
    gate on the person, to show the filter's own gate holds without it.
    """

    def __init__(self, world: World, *, fail: str | None = None, gate_people: bool = True) -> None:
        self.world, self.fail, self.gate_people = world, fail, gate_people
        self.calls: list[tuple[str, tuple, dict]] = []
        self.in_flight = self.max_in_flight = 0

    def _call(self, name: str, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        self.calls.append((name, args, kwargs))
        if self.fail == name:
            raise RuntimeError("store down: host db-7 query MATCH (u) secret=xyz")

    async def _lookup(self, name: str, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        """A per-id or per-email read: counted while in flight, and it yields so concurrent ones overlap."""
        self._call(name, *args, **kwargs)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            self.in_flight -= 1

    def _node_doc(self, coll: str, key: str) -> dict | None:
        table = self.world.users if coll == "users" else self.world.person_nodes if coll == "person" else {}
        node = table.get(key)
        return None if node is None else {"_key": key, "id": key, "orgId": node["org"], "email": node["email"]}

    def _user_by_token(self, user_id: str) -> dict | None:
        key = next((k for k in self.world.users if token(k) == user_id), None)
        return None if key is None else {**self._node_doc("users", key), "userId": user_id}

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
        self._call("get_user_by_user_id", user_id, raise_on_error=raise_on_error, org_id=org_id)
        doc = self._user_by_token(user_id)
        if doc is None or (org_id is not None and doc["orgId"] != org_id):
            return None
        return doc

    async def get_document(self, key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        await self._lookup("get_document", key, collection, raise_on_error=raise_on_error)
        return self._node_doc(collection, key)

    def _by_email(self, table: dict[str, dict], org_id: str, query: str) -> list[dict]:
        q = query.strip().lower()
        return [{"id": i, "fullName": i, "email": n["email"]} for i, n in sorted(table.items())
                if n["org"] == org_id and n["email"].lower() == q]

    async def find_users(self, org_id: str, query: str, *, limit: int = 10) -> list[dict]:
        await self._lookup("find_users", org_id, query, limit=limit)
        return self._by_email(self.world.users, org_id, query)

    async def find_people(self, org_id: str, query: str, *, limit: int = 10) -> list[dict]:
        await self._lookup("find_people", org_id, query, limit=limit)
        return self._by_email(self.world.person_nodes, org_id, query)[:limit]

    def _scan(self, ref: dict, org_id: str) -> set[str]:
        """The org's records the ref's nodes hold one of its roles on (the stores' people predicate)."""
        person = person_query_ref(ref)
        nodes = {("users", i) for i in person["userIds"]} | {("person", i) for i in person["personIds"]}
        node_org = {**{("users", i): n["org"] for i, n in self.world.users.items()},
                    **{("person", i): n["org"] for i, n in self.world.person_nodes.items()}}
        found = set()
        for e in self.world.edges:
            inbound = e.edge_type in PERSON_TO_RECORD_EDGES
            if e.edge_type not in (person["inTypes"] if inbound else person["outTypes"]):
                continue
            rec, node = ((e.dst_coll, e.dst), (e.src_coll, e.src)) if inbound else ((e.src_coll, e.src), (e.dst_coll, e.dst))
            if rec[0] != "records" or node not in nodes or (self.gate_people and node_org.get(node) != org_id):
                continue
            record = self.world.records.get(rec[1])
            if record and record["org"] == org_id:
                found.add(rec[1])
        return found


def readable(world: World, org_id: str, user_id: str) -> dict[str, str]:
    """The caller's accessible map as the retrieval service builds it: virtual record id -> record id."""
    return {f"v-{r}": r for r in allowed(world, org_id, user_id, people=None, time_range=None)}


async def scope(world: World, clauses: list[dict], *, user: str = MEI, org: str = ORG_A, graph: FakeGraph | None = None,
                accessible: dict[str, str] | None = None) -> frozenset[str]:
    """The virtual record ids of ``accessible`` (default: what ``user`` reads) every clause's ref matches, through the
    record the caller reads each by; ``user`` is the token's user."""
    graph = graph or FakeGraph(world)
    accessible = readable(world, org, user) if accessible is None else accessible
    refs = await resolve_people_refs(graph, org_id=org, user_id=token(user), clauses=clauses)
    if refs is None:
        return frozenset()
    matched = [{v for v, r in accessible.items() if r in graph._scan(ref, org)} for ref in refs]
    return frozenset(set.intersection(*matched))


async def expect(world: World, clauses: list[dict], expected: set[str], *, user: str = MEI, org: str = ORG_A) -> None:
    """The scope holds exactly ``expected`` (record ids), and the reference model agrees."""
    got = await scope(world, clauses, user=user, org=org)
    assert got == frozenset(f"v-{r}" for r in expected)
    assert allowed(world, org, user, people=clauses, time_range=None) == expected


def same_email_world() -> World:
    """The spec world plus an org A person node with Priya's email that authored P3."""
    world = build_spec_world()
    world.person_nodes[PRIYA_A_PERSON] = _user(PRIYA_A_PERSON, ORG_A, "Priya@Acme.test")
    world.records[P3] = _rec(P3, ORG_A, "WEBPAGE", 5000, 5000)
    world.edges.append(Edge("records", P3, "person", PRIYA_A_PERSON, "AUTHORED_BY"))
    world.grants.append({"kind": "org", "org": ORG_A, "record": P3})
    return world


def leaking_world() -> World:
    """The spec world plus an org A record whose author edges point at org B's Sam and org B's Priya person node."""
    world = build_spec_world()
    world.records["L1"] = _rec("L1", ORG_A, "FILE", 1800, 1800)
    world.edges += [Edge("records", "L1", "users", SAM, "AUTHORED_BY"), Edge("records", "L1", "person", PRIYA_B_PERSON, "AUTHORED_BY")]
    world.grants.append({"kind": "org", "org": ORG_A, "record": "L1"})
    return world


AUTHOR = ["author"]


async def test_or_within_and_across() -> None:
    world = build_spec_world()
    # OR inside a clause: either person, or either role
    await expect(world, [{"roles": AUTHOR, "ids": [LENA, PRIYA]}], {P1, P2})
    await expect(world, [{"roles": ["author", "creator"], "ids": [PRIYA]}], {P1, K1})
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA], "emails": ["lena@outside.test"]}], {P1, P2})
    # AND across clauses: Priya wrote P1 and Arjun last changed it
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}, {"roles": ["editor"], "ids": [ARJUN]}], {P1})
    # Priya wrote P1, Arjun created J1: no record has both
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}, {"roles": ["creator"], "ids": [ARJUN]}], set())
    # self is one more selector of its clause, ANDed with the others
    await expect(world, [{"roles": ["mentioned"], "self": True}, {"roles": ["creator"], "ids": [ARJUN]}], {J1})


async def test_author_facet_ignores_created_by() -> None:
    world = build_spec_world()
    # Priya created K1 and authored P1: Author is AUTHORED_BY only
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}], {P1})
    await expect(world, [{"roles": ["creator"], "ids": [PRIYA]}], {K1})
    # Arjun created J1 and last changed P1: he authored nothing
    await expect(world, [{"roles": AUTHOR, "ids": [ARJUN]}], set())
    refs = await resolve_people_refs(FakeGraph(world), org_id=ORG_A, user_id=token(MEI), clauses=[{"roles": AUTHOR, "ids": [PRIYA]}])
    assert refs is not None and [(r["outTypes"], r["inTypes"]) for r in refs] == [(["AUTHORED_BY"], [])]


async def test_id_selector_expands_to_same_email_nodes_in_org() -> None:
    world = same_email_world()
    # Priya's user node and the org A person node of her email (any case) are one person
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}], {P1, P3})
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA_A_PERSON]}], {P1, P3})
    await expect(world, [{"roles": AUTHOR, "emails": ["priya@acme.test"]}], {P1, P3})
    # self widens the same way
    await expect(world, [{"roles": AUTHOR, "self": True}], {P1, P3}, user=PRIYA)
    # a node without a match on email is only itself
    await expect(world, [{"roles": AUTHOR, "ids": [LENA]}], {P2})


async def test_same_email_other_org_never_joins() -> None:
    world = leaking_world()
    # org B's person node has Priya's email and wrote G1 (org B) and L1 (org A): neither is Priya's in org A
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}], {P1})
    await expect(world, [{"roles": AUTHOR, "emails": ["priya@acme.test"]}], {P1})
    await expect(world, [{"roles": AUTHOR, "self": True}], {P1}, user=PRIYA)
    # org B's own nodes, asked from org A, are nobody: not even through L1, an org A record that names them
    await expect(world, [{"roles": AUTHOR, "ids": [SAM, SAM_B_PERSON, PRIYA_B_PERSON]}], set())
    await expect(world, [{"roles": AUTHOR, "emails": ["sam@globex.test"]}], set())
    # positive control: org B finds G1 through its person node of that email
    await expect(world, [{"roles": AUTHOR, "emails": ["priya@acme.test"]}], {G1}, user=SAM, org=ORG_B)
    # every widening lookup was asked in the asking org only
    graph = FakeGraph(world)
    await scope(world, [{"roles": AUTHOR, "ids": [PRIYA, SAM], "emails": ["sam@globex.test"]}], graph=graph)
    asked = {c[1][0] for c in graph.calls if c[0] in ("find_users", "find_people")} | {
        c[2]["org_id"] for c in graph.calls if c[0] == "get_user_by_user_id"}
    assert asked <= {ORG_A} and asked


async def test_self_from_token_only() -> None:
    world = build_spec_world()
    # self is the token's user: Arjun authored nothing, whatever else the clause carries
    spoof = {"roles": AUTHOR, "self": True, "userId": PRIYA, "user_id": PRIYA, "user": PRIYA, "email": "priya@acme.test"}
    graph = FakeGraph(world)
    got = await scope(world, [spoof], user=ARJUN, graph=graph)
    assert got == frozenset()
    assert [c[1][0] for c in graph.calls if c[0] == "get_user_by_user_id"] == [token(ARJUN)]
    assert all(c[2].get("org_id") == ORG_A for c in graph.calls if c[0] == "get_user_by_user_id")
    # the same clause as Priya's token names her record
    assert await scope(world, [spoof], user=PRIYA) == frozenset({f"v-{P1}"})
    # self beside another user's id is the union of the two, the self half still the token's user
    await expect(world, [{"roles": AUTHOR, "self": True, "ids": [LENA]}], {P2}, user=ARJUN)
    # a token user of another org is nobody in this one
    assert await scope(world, [{"roles": AUTHOR, "self": True}], user=SAM, org=ORG_A, accessible={f"v-{P1}": P1}) == frozenset()


async def test_self_of_another_org_is_nobody_even_if_the_store_answers_it() -> None:
    # A store that answered the token's user id from another org (a userId reused across orgs), and a people predicate
    # without its person org gate, still name no one here.
    world = build_spec_world()
    graph = FakeGraph(world, gate_people=False)

    async def unscoped(user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
        return graph._user_by_token(user_id)

    graph.get_user_by_user_id = unscoped  # type: ignore[method-assign]
    world.edges.append(Edge("records", K1, "users", SAM, "AUTHORED_BY"))  # an org A record naming org B's Sam
    got = await scope(world, [{"roles": AUTHOR, "self": True}], user=SAM, graph=graph, accessible=readable(world, ORG_A, MEI))
    assert got == frozenset()


async def test_unknown_or_foreign_id_is_empty_not_error() -> None:
    world = build_spec_world()
    odd = ["u-nobody", "0" * 24, "a/b c", "users/u-priya", "../u-priya", "%", "x" * 256]
    for ids in ([*odd], [SAM], [PRIYA_B_PERSON], [SAM_B_PERSON], [G1]):
        assert await scope(world, [{"roles": AUTHOR, "ids": ids}]) == frozenset()
    assert await scope(world, [{"roles": AUTHOR, "emails": ["nobody@nowhere.test", "sam@globex.test"]}]) == frozenset()
    # an unknown id beside a known one changes nothing
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA, "u-nobody", SAM]}], {P1})
    # an id that is not a key shape is never sent to the store
    graph = FakeGraph(world)
    await scope(world, [{"roles": AUTHOR, "ids": odd}], graph=graph)
    looked_up = {c[1][0] for c in graph.calls if c[0] == "get_document"}
    assert looked_up <= {"u-nobody", "0" * 24, "%"}


async def test_unreadable_matches_never_join_the_scope() -> None:
    # K2 is Mei's creation and only Mei can read it: to Arjun her creator filter matches nothing, and is not too broad
    world = build_spec_world()
    await expect(world, [{"roles": ["creator"], "ids": [MEI]}], set(), user=ARJUN)
    await expect(world, [{"roles": ["creator"], "ids": [MEI]}], {K2}, user=MEI)


@pytest.mark.parametrize("method", ["get_user_by_user_id", "get_document", "find_users", "find_people"])
async def test_outage_raises(method: str) -> None:
    world = build_spec_world()
    graph = FakeGraph(world, fail=method)
    clauses = [{"roles": AUTHOR, "ids": [PRIYA], "emails": ["lena@outside.test"], "self": True}]
    with pytest.raises(PermissionVerificationUnavailableError) as raised:
        await scope(world, clauses, graph=graph)
    # the default message: the store's text stays in the cause
    assert "store down" not in str(raised.value) and "secret" not in str(raised.value)
    assert isinstance(raised.value.__cause__, RuntimeError)


@pytest.mark.parametrize("org_id", ["", None])
async def test_empty_org_id_raises(org_id: str | None) -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="org_id"):
        await resolve_people_refs(graph, org_id=org_id, user_id=token(MEI), clauses=[{"roles": AUTHOR, "ids": [PRIYA]}])  # type: ignore[arg-type]
    assert graph.calls == []


async def test_empty_user_id_raises() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="user_id"):
        await resolve_people_refs(graph, org_id=ORG_A, user_id="", clauses=[{"roles": AUTHOR, "self": True}])
    assert graph.calls == []


def crowded_world() -> World:
    """The spec world plus 100 org A users, each with an address of their own."""
    world = build_spec_world()
    for n in range(100):
        world.users[f"u{n:03d}"] = _user(f"u{n:03d}", ORG_A, f"user{n:03d}@acme.test")
    return world


async def test_lookups_are_bounded_in_flight_and_in_number() -> None:
    world = crowded_world()
    # the widest request validation lets through: 5 clauses of 20 ids and 20 emails, all different, and self
    clauses = [
        {"roles": AUTHOR, "ids": [f"u{c * 20 + n:03d}" for n in range(20)], "emails": [f"x{c}-{n}@nowhere.test" for n in range(20)], "self": True}
        for c in range(5)
    ]
    graph = FakeGraph(world)
    await scope(world, clauses, graph=graph)
    lookups = [c for c in graph.calls if c[0] in ("get_document", "find_users", "find_people")]
    assert 1 < graph.max_in_flight <= 8
    # 100 ids in 2 collections; 100 clause emails, 100 node emails and the caller's, 2 lookups each
    assert len(lookups) <= 2 * 100 + 2 * (100 + 100 + 1)
    # and the rest: the caller, read once
    assert len(graph.calls) - len(lookups) <= 1


@pytest.mark.parametrize("clauses", [
    {"roles": AUTHOR, "self": True},                       # not a list
    ["author"],                                            # a clause that is not an object
    [{"self": True}],                                      # no roles
    [{"roles": [], "self": True}],                         # empty roles
    [{"roles": "author", "self": True}],                   # roles not a list
    [{"roles": [7], "self": True}],                        # a role that is not a string
    [{"roles": AUTHOR, "ids": "u-priya"}],                 # ids not a list
    [{"roles": AUTHOR, "ids": [{"id": PRIYA}]}],           # an id that is not a string
    [{"roles": AUTHOR, "emails": [None]}],                 # an email that is not a string
    [{"roles": AUTHOR, "self": "true"}],                   # self not a bool
    [{"roles": AUTHOR}],                                   # names no one
    [{"roles": AUTHOR, "ids": [], "emails": [], "self": False}],
    [{"roles": ["author", "boss"], "self": True}],         # an unknown role
])
async def test_malformed_clauses_are_the_callers_error_not_an_outage(clauses: object) -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError) as raised:
        await resolve_people_refs(graph, org_id=ORG_A, user_id=token(MEI), clauses=clauses)  # type: ignore[arg-type]
    assert not isinstance(raised.value, PermissionVerificationUnavailableError)
    assert PRIYA not in str(raised.value)
    assert graph.calls == []


@pytest.mark.parametrize("clauses", [{}, "", 0, (), None])
async def test_a_falsy_clause_list_that_is_not_a_list_is_refused(clauses: object) -> None:
    """Only an empty list means no people filter: ``{}`` or ``""`` is a malformed request, not "no filter"."""
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="must be a non-empty list"):
        await resolve_people_refs(graph, org_id=ORG_A, user_id=token(MEI), clauses=clauses)  # type: ignore[arg-type]
    assert graph.calls == []


async def test_an_unknown_role_is_refused_without_repeating_it() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    bad_role = "boss-of-<priya@acme.test>"
    with pytest.raises(ValueError) as raised:
        await resolve_people_refs(graph, org_id=ORG_A, user_id=token(MEI),
                                  clauses=[{"roles": AUTHOR, "self": True}, {"roles": ["author", bad_role], "self": True}])
    assert "clause 1" in str(raised.value)
    assert bad_role not in str(raised.value)
    assert "boss" not in str(raised.value)
    assert graph.calls == []


async def test_a_key_of_a_user_here_and_a_person_elsewhere_names_only_the_node_of_this_org() -> None:
    world = shared_key_world()
    author = [{"roles": AUTHOR, "ids": [SHARED_KEY]}]
    # org A: its user of that key wrote S1; S3 names only org B's person of the same key
    await expect(world, author, {S1})
    await expect(world, [{"roles": AUTHOR, "self": True}], {S1}, user=SHARED_KEY)
    # org B: its person of that key wrote S2
    await expect(world, author, {S2}, user=SAM, org=ORG_B)
    # with the store's person org gate gone, the filter's own gate still keeps S3 out
    graph = FakeGraph(world, gate_people=False)
    assert await scope(world, author, graph=graph) == frozenset({f"v-{S1}"})


class TestResolvePeopleRefs:
    """``resolve_people_refs``: one person ref per clause for the stores' people predicates."""

    @staticmethod
    def _nodes(ref: dict) -> set[tuple[str, str]]:
        return {("users", i) for i in ref["userIds"]} | {("person", i) for i in ref["personIds"]}

    async def test_one_ref_per_clause_in_order_with_its_edge_types(self) -> None:
        world = same_email_world()
        clauses = [{"roles": ["author"], "ids": [PRIYA]}, {"roles": ["mentioned"], "self": True}]
        refs = await resolve_people_refs(FakeGraph(world), org_id=ORG_A, user_id=token(MEI), clauses=clauses)
        assert refs is not None and len(refs) == 2
        assert ("users", PRIYA) in self._nodes(refs[0]) and ("person", PRIYA_A_PERSON) in self._nodes(refs[0])
        assert self._nodes(refs[1]) == {("users", MEI)}
        assert refs[0]["outTypes"] == ["AUTHORED_BY"] and refs[0]["inTypes"] == []
        assert refs[1]["inTypes"] == ["MENTIONED_IN"] and refs[1]["outTypes"] == []

    async def test_a_clause_naming_no_one_in_the_org_is_none(self) -> None:
        world = build_spec_world()
        for clause in ({"roles": ["author"], "ids": [SAM]}, {"roles": ["author"], "emails": ["nobody@x.test"]}):
            assert await resolve_people_refs(
                FakeGraph(world), org_id=ORG_A, user_id=token(MEI), clauses=[{"roles": ["author"], "self": True}, clause],
            ) is None

    async def test_an_email_of_another_org_names_only_this_orgs_nodes(self) -> None:
        world = build_spec_world()
        refs = await resolve_people_refs(
            FakeGraph(world), org_id=ORG_A, user_id=token(MEI), clauses=[{"roles": ["author"], "emails": ["PRIYA@acme.test"]}],
        )
        assert refs is not None and PRIYA_B_PERSON not in refs[0]["personIds"] and PRIYA in refs[0]["userIds"]

    async def test_self_is_the_token_user_only(self) -> None:
        world = build_spec_world()
        refs = await resolve_people_refs(FakeGraph(world), org_id=ORG_A, user_id=token(ARJUN), clauses=[{"roles": ["creator"], "self": True}])
        assert refs is not None and self._nodes(refs[0]) == {("users", ARJUN)}

    @pytest.mark.parametrize("clauses", [[], None, [{"roles": []}], [{"roles": ["nope"], "self": True}]])
    async def test_malformed_clauses_raise_before_any_read(self, clauses: object) -> None:
        graph = FakeGraph(build_spec_world())
        with pytest.raises(ValueError):
            await resolve_people_refs(graph, org_id=ORG_A, user_id=token(MEI), clauses=clauses)  # type: ignore[arg-type]
        assert graph.calls == []

    async def test_an_outage_raises_never_no_one(self) -> None:
        with pytest.raises(PermissionVerificationUnavailableError):
            await resolve_people_refs(
                FakeGraph(build_spec_world(), fail="find_users"), org_id=ORG_A, user_id=token(MEI),
                clauses=[{"roles": ["author"], "emails": ["priya@acme.test"]}],
            )
