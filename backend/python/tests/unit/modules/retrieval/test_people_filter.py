"""``resolve_people_scope``: ``filters.people`` clauses to the virtual record ids the caller may see that match them.

The provider is an in-memory graph over an oracle world (``people_world``); each answer is compared with the reference
model (``people_oracle.allowed``). The candidate query itself is held to the same model on the real stores
(``tests/integration/graph_db/test_people_filter_real_backends.py``, ``postgres/test_people_filter.py``).
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE
from app.modules.retrieval.people_filter import (
    PeopleScope,
    resolve_people_refs,
    resolve_people_scope,
)
from app.services.graph_db.common.utils import (
    ENTITY_CANDIDATE_SCAN_CAP,
    EntityCandidateRows,
    PermittedEntityRows,
    person_query_ref,
)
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

    ``cap`` is the store's scan cap. ``fail`` names a method that raises, as a store outage would. ``gate_people=False``
    drops the candidate query's org gate on the person, to show the filter's own gate holds without it.
    """

    def __init__(self, world: World, *, cap: int = ENTITY_CANDIDATE_SCAN_CAP, fail: str | None = None, gate_people: bool = True) -> None:
        self.world, self.cap, self.fail, self.gate_people = world, cap, fail, gate_people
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

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, raise_on_error: bool = False, **_: Any) -> list[dict]:  # noqa: ANN401
        self._call("get_org_apps", org_id, active_only=active_only, raise_on_error=raise_on_error)
        return [{"_key": f"app-{org_id}", "orgId": org_id}] if org_id in self.world.orgs else []

    def _scan(self, ref: dict, org_id: str, within: set[str] | None) -> tuple[list[dict], bool]:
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
            if record and record["org"] == org_id and f"app-{record['org']}" in ref["connectorIds"] and (within is None or rec[1] in within):
                found.add(rec[1])
        scanned = sorted(found)[: self.cap]
        rows = [{"_key": r, "virtualRecordId": f"v-{r}", "connectorId": f"app-{org_id}"} for r in scanned]
        return rows, len(scanned) >= self.cap

    async def get_entity_candidate_records(self, refs: list[dict], org_id: str, *, limit_per_entity: int = 20, **kwargs: Any) -> dict:  # noqa: ANN401
        self._call("get_entity_candidate_records", refs, org_id, limit_per_entity=limit_per_entity, **kwargs)
        out = {}
        for ref in refs:
            rows, capped = self._scan(ref, org_id, None)
            out[(ref["type"], ref["id"])] = EntityCandidateRows(rows[:limit_per_entity], capped=capped)
        return out

    async def get_permitted_entity_records(
        self, refs: list[dict], org_id: str, user_key: str, *, app_level_connector_ids: list[str],
        limit_per_entity: int = 20, window: int = 200, within: list[dict] | None = None, **kwargs: Any,  # noqa: ANN401
    ) -> dict:
        self._call("get_permitted_entity_records", refs, org_id, user_key, app_level_connector_ids=app_level_connector_ids,
                   limit_per_entity=limit_per_entity, window=window, within=within, **kwargs)
        records = None if within is None else {r for scope in within for r in scope.get("records") or ()}
        out = {}
        for ref in refs:
            rows, capped = self._scan(ref, org_id, records)
            kept = [r for r in rows[:window] if r["connectorId"] in app_level_connector_ids][:limit_per_entity]
            out[(ref["type"], ref["id"])] = PermittedEntityRows(kept, capped=capped, window_size=len(rows[:window]), examined=len(kept))
        return out


def readable(world: World, org_id: str, user_id: str) -> dict[str, str]:
    """The caller's accessible map as the retrieval service builds it: virtual record id -> record id."""
    return {f"v-{r}": r for r in allowed(world, org_id, user_id, people=None, time_range=None)}


async def scope(world: World, clauses: list[dict], *, user: str = MEI, org: str = ORG_A, graph: FakeGraph | None = None,
                accessible: dict[str, str] | None = None, reader: str | None = None) -> PeopleScope:
    """``reader``: the user the search reads as (default: the token's ``user``)."""
    return await resolve_people_scope(
        graph or FakeGraph(world), org_id=org, user_id=token(user), clauses=clauses,
        accessible=readable(world, org, user) if accessible is None else accessible,
        reader_user_id=token(reader) if reader else None,
    )


async def expect(world: World, clauses: list[dict], expected: set[str], *, user: str = MEI, org: str = ORG_A) -> None:
    """The scope holds exactly ``expected`` (record ids), and the reference model agrees."""
    got = await scope(world, clauses, user=user, org=org)
    assert got.error is None
    assert got.virtual_ids == frozenset(f"v-{r}" for r in expected)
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


def prolific_world(authored: int, *, readable_by_mei: int | None = None) -> World:
    """The spec world plus ``authored`` org A records Priya authored; Mei can read the first ``readable_by_mei`` of them (all by default)."""
    world = build_spec_world()
    for n in range(authored):
        rid = f"X{n:05d}"
        world.records[rid] = _rec(rid, ORG_A, "FILE", 7000, 7000)
        world.edges.append(Edge("records", rid, "users", PRIYA, "AUTHORED_BY"))
        if readable_by_mei is None or n < readable_by_mei:
            world.grants.append({"kind": "user", "user": MEI, "record": rid})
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
    # no clause: no people filter at all, never an empty allow-list
    assert await scope(world, []) == PeopleScope(virtual_ids=None, error=None)


async def test_author_facet_ignores_created_by() -> None:
    world = build_spec_world()
    # Priya created K1 and authored P1: Author is AUTHORED_BY only
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA]}], {P1})
    await expect(world, [{"roles": ["creator"], "ids": [PRIYA]}], {K1})
    # Arjun created J1 and last changed P1: he authored nothing
    await expect(world, [{"roles": AUTHOR, "ids": [ARJUN]}], set())
    graph = FakeGraph(world)
    await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph)
    refs = [c[1][0][0] for c in graph.calls if c[0] == "get_entity_candidate_records"]
    assert [(r["outTypes"], r["inTypes"]) for r in refs] == [(["AUTHORED_BY"], [])]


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
    asked = {c[1][0] for c in graph.calls if c[0] in ("find_users", "find_people", "get_org_apps")} | {
        c[1][1] for c in graph.calls if c[0] == "get_entity_candidate_records"}
    assert asked == {ORG_A}


async def test_self_from_token_only() -> None:
    world = build_spec_world()
    # self is the token's user: Arjun authored nothing, whatever else the clause carries
    spoof = {"roles": AUTHOR, "self": True, "userId": PRIYA, "user_id": PRIYA, "user": PRIYA, "email": "priya@acme.test"}
    graph = FakeGraph(world)
    got = await scope(world, [spoof], user=ARJUN, graph=graph)
    assert got == PeopleScope(virtual_ids=frozenset(), error=None)
    assert [c[1][0] for c in graph.calls if c[0] == "get_user_by_user_id"] == [token(ARJUN)]
    assert all(c[2].get("org_id") == ORG_A for c in graph.calls if c[0] == "get_user_by_user_id")
    # the same clause as Priya's token names her record
    assert (await scope(world, [spoof], user=PRIYA)).virtual_ids == frozenset({f"v-{P1}"})
    # self beside another user's id is the union of the two, the self half still the token's user
    await expect(world, [{"roles": AUTHOR, "self": True, "ids": [LENA]}], {P2}, user=ARJUN)
    # a token user of another org is nobody in this one
    assert (await scope(world, [{"roles": AUTHOR, "self": True}], user=SAM, accessible={f"v-{P1}": P1}, reader=MEI)).virtual_ids == frozenset()


async def test_self_of_another_org_is_nobody_even_if_the_store_answers_it() -> None:
    # A store that answered the token's user id from another org (a userId reused across orgs), and a candidate query
    # without its person org gate, still name no one here.
    world = build_spec_world()
    graph = FakeGraph(world, gate_people=False)

    async def unscoped(user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
        return graph._user_by_token(user_id)

    graph.get_user_by_user_id = unscoped  # type: ignore[method-assign]
    world.edges.append(Edge("records", K1, "users", SAM, "AUTHORED_BY"))  # an org A record naming org B's Sam
    got = await scope(world, [{"roles": AUTHOR, "self": True}], user=SAM, graph=graph, accessible=readable(world, ORG_A, MEI), reader=MEI)
    assert got == PeopleScope(virtual_ids=frozenset(), error=None)


async def test_unknown_or_foreign_id_is_empty_not_error() -> None:
    world = build_spec_world()
    odd = ["u-nobody", "0" * 24, "a/b c", "users/u-priya", "../u-priya", "%", "x" * 256]
    for ids in ([*odd], [SAM], [PRIYA_B_PERSON], [SAM_B_PERSON], [G1]):
        assert await scope(world, [{"roles": AUTHOR, "ids": ids}]) == PeopleScope(virtual_ids=frozenset(), error=None)
    assert await scope(world, [{"roles": AUTHOR, "emails": ["nobody@nowhere.test", "sam@globex.test"]}]) == PeopleScope(frozenset(), None)
    # an unknown id beside a known one changes nothing
    await expect(world, [{"roles": AUTHOR, "ids": [PRIYA, "u-nobody", SAM]}], {P1})
    # an id that is not a key shape is never sent to the store
    graph = FakeGraph(world)
    await scope(world, [{"roles": AUTHOR, "ids": odd}], graph=graph)
    looked_up = {c[1][0] for c in graph.calls if c[0] == "get_document"}
    assert looked_up <= {"u-nobody", "0" * 24, "%"}


async def test_people_allow_list_handles_3000_matches() -> None:
    world = prolific_world(3000)
    got = await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}])
    assert got.error is None
    assert len(got.virtual_ids) == 3001  # the 3000 and P1
    assert got.virtual_ids == frozenset(f"v-{r}" for r in allowed(world, ORG_A, MEI, people=[{"roles": AUTHOR, "ids": [PRIYA]}], time_range=None))


async def test_over_cap_is_too_broad() -> None:
    # The store's cap is 5 here; Priya authored 7 records Mei can read (and P1)
    world = prolific_world(7)
    graph = FakeGraph(world, cap=5)
    got = await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph)
    assert got == PeopleScope(virtual_ids=None, error=TOO_BROAD_MESSAGE)
    # "too broad" was decided inside what Mei can read
    rematch = [c for c in graph.calls if c[0] == "get_permitted_entity_records"]
    assert len(rematch) == 1
    assert {r for s in rematch[0][2]["within"] for r in s["records"]} == set(readable(world, ORG_A, MEI).values())


async def test_truncated_read_rematches_within_accessible() -> None:
    # Priya authored 9 records, Mei can read 3 of them and P1: the org-wide read is cut at the cap, the re-match is not
    world = prolific_world(9, readable_by_mei=3)
    graph = FakeGraph(world, cap=5)
    got = await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph)
    assert got.error is None
    assert got.virtual_ids == frozenset({f"v-{P1}", "v-X00000", "v-X00001", "v-X00002"})
    assert got.virtual_ids == frozenset(f"v-{r}" for r in allowed(world, ORG_A, MEI, people=[{"roles": AUTHOR, "ids": [PRIYA]}], time_range=None))
    # and the re-match is asked as the token's user
    rematch = [c for c in graph.calls if c[0] == "get_permitted_entity_records"]
    assert rematch and rematch[0][1][2] == MEI


async def test_rematch_walks_as_the_reader_not_the_token_user() -> None:
    """R2-1: the search reads as Mei for Arjun's token. The re-match at the cap walks as Mei, inside Mei's checked map,
    and the token user is read only for ``self``."""
    world = prolific_world(9, readable_by_mei=3)
    graph = FakeGraph(world, cap=5)
    got = await resolve_people_scope(
        graph, org_id=ORG_A, user_id=token(ARJUN), clauses=[{"roles": AUTHOR, "ids": [PRIYA]}],
        accessible=readable(world, ORG_A, MEI), reader_user_id=token(MEI),
    )
    assert got.virtual_ids == frozenset({f"v-{P1}", "v-X00000", "v-X00001", "v-X00002"})
    rematch = [c for c in graph.calls if c[0] == "get_permitted_entity_records"]
    assert rematch and rematch[0][1][2] == MEI
    assert [c[1][0] for c in graph.calls if c[0] == "get_user_by_user_id"] == [token(MEI)]


async def test_a_token_user_with_no_graph_user_answers_the_same_below_and_above_the_cap() -> None:
    """R2-1: with no graph user for the token, 0 records and more than the cap (none readable) give the same answer."""
    clauses = [{"roles": AUTHOR, "ids": [PRIYA]}]
    out = []
    for n in (0, 9):
        world = prolific_world(n, readable_by_mei=0)
        out.append(await resolve_people_scope(
            FakeGraph(world, cap=5), org_id=ORG_A, user_id="token-of-no-graph-user", clauses=clauses,
            accessible={k: v for k, v in readable(world, ORG_A, MEI).items() if v != P1}, reader_user_id=token(MEI),
        ))
    assert out[0] == out[1] == PeopleScope(virtual_ids=frozenset(), error=None)


async def test_a_reader_with_no_graph_user_is_unavailable_before_any_count() -> None:
    """The reader's graph user is checked first: with none, the answer is "unavailable" whatever the counts, and no
    candidate is read."""
    for n in (0, 9):
        world = prolific_world(n)
        graph = FakeGraph(world, cap=5)
        with pytest.raises(PermissionVerificationUnavailableError):
            await resolve_people_scope(
                graph, org_id=ORG_A, user_id=token(MEI), clauses=[{"roles": AUTHOR, "ids": [PRIYA]}],
                accessible=readable(world, ORG_A, MEI), reader_user_id="token-of-no-graph-user",
            )
        assert not [c for c in graph.calls if c[0] in ("get_entity_candidate_records", "get_permitted_entity_records")]


async def test_unreadable_matches_never_join_the_scope() -> None:
    # K2 is Mei's creation and only Mei can read it: to Arjun her creator filter matches nothing, and is not too broad
    world = build_spec_world()
    await expect(world, [{"roles": ["creator"], "ids": [MEI]}], set(), user=ARJUN)
    await expect(world, [{"roles": ["creator"], "ids": [MEI]}], {K2}, user=MEI)
    # a vid the caller reaches through another record is not a match of this one
    got = await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], accessible={f"v-{P1}": "P1-copy", f"v-{K1}": K1})
    assert got.virtual_ids == frozenset()


@pytest.mark.parametrize("method", [
    "get_user_by_user_id", "get_document", "find_users", "find_people", "get_org_apps",
    "get_entity_candidate_records", "get_permitted_entity_records",
])
async def test_outage_raises(method: str) -> None:
    world = prolific_world(7)
    graph = FakeGraph(world, cap=5, fail=method)
    clauses = [{"roles": AUTHOR, "ids": [PRIYA], "emails": ["lena@outside.test"], "self": True}]
    with pytest.raises(PermissionVerificationUnavailableError) as raised:
        await scope(world, clauses, graph=graph)
    # the default message: the store's text stays in the cause
    assert "store down" not in str(raised.value) and "secret" not in str(raised.value)
    assert isinstance(raised.value.__cause__, RuntimeError)


async def test_outage_error_passes_through_unchanged() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    original = PermissionVerificationUnavailableError()

    async def unreadable(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise original

    graph.get_entity_candidate_records = unreadable  # type: ignore[method-assign]
    with pytest.raises(PermissionVerificationUnavailableError) as raised:
        await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph)
    assert raised.value is original


@pytest.mark.parametrize("org_id", ["", None])
async def test_empty_org_id_raises(org_id: str | None) -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="org_id"):
        await resolve_people_scope(graph, org_id=org_id, user_id=token(MEI), clauses=[{"roles": AUTHOR, "ids": [PRIYA]}],  # type: ignore[arg-type]
                                   accessible=readable(world, ORG_A, MEI))
    assert graph.calls == []


async def test_empty_user_id_raises() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="user_id"):
        await resolve_people_scope(graph, org_id=ORG_A, user_id="", clauses=[{"roles": AUTHOR, "self": True}],
                                   accessible=readable(world, ORG_A, MEI))
    assert graph.calls == []


async def test_nothing_readable_runs_no_query() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    assert await scope(world, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph, accessible={}) == PeopleScope(frozenset(), None)
    assert graph.calls == []


async def test_at_the_cap_inside_accessible_is_too_broad() -> None:
    # The store's cap is 5. Priya authored 9 records; the org-wide read is cut, the re-match counts what Mei reads.
    # cap - 1 readable matches (3 and P1) are listed; exactly the cap (4 and P1) is too broad: one scan cannot tell
    # exactly the cap from more.
    under = prolific_world(9, readable_by_mei=3)
    got = await scope(under, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=FakeGraph(under, cap=5))
    assert got.error is None and len(got.virtual_ids) == 4
    at = prolific_world(9, readable_by_mei=4)
    assert await scope(at, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=FakeGraph(at, cap=5)) == PeopleScope(None, TOO_BROAD_MESSAGE)
    # without truncation the first read decides: cap - 1 matches in all is never re-matched
    small = prolific_world(3)
    graph = FakeGraph(small, cap=5)
    assert len((await scope(small, [{"roles": AUTHOR, "ids": [PRIYA]}], graph=graph)).virtual_ids) == 4
    assert not [c for c in graph.calls if c[0] == "get_permitted_entity_records"]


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
    got = await scope(world, clauses, graph=graph)
    assert got.error is None
    lookups = [c for c in graph.calls if c[0] in ("get_document", "find_users", "find_people")]
    assert 1 < graph.max_in_flight <= 8
    # 100 ids in 2 collections; 100 clause emails, 100 node emails and the caller's, 2 lookups each
    assert len(lookups) <= 2 * 100 + 2 * (100 + 100 + 1)
    # and the rest: the caller, the connectors, one candidate read (and at most one re-match) per clause
    assert len(graph.calls) - len(lookups) <= 1 + 1 + 2 * 5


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
        await resolve_people_scope(graph, org_id=ORG_A, user_id=token(MEI), clauses=clauses,  # type: ignore[arg-type]
                                   accessible=readable(world, ORG_A, MEI))
    assert not isinstance(raised.value, PermissionVerificationUnavailableError)
    assert PRIYA not in str(raised.value)
    assert graph.calls == []


@pytest.mark.parametrize("clauses", [{}, "", 0, (), None])
async def test_a_falsy_clause_list_that_is_not_a_list_is_refused(clauses: object) -> None:
    """Only an empty list means no people filter: ``{}`` or ``""`` is a malformed request, not "no filter"."""
    world = build_spec_world()
    graph = FakeGraph(world)
    with pytest.raises(ValueError, match="must be a list"):
        await resolve_people_scope(graph, org_id=ORG_A, user_id=token(MEI), clauses=clauses,  # type: ignore[arg-type]
                                   accessible=readable(world, ORG_A, MEI))
    assert graph.calls == []


async def test_an_unknown_role_is_refused_without_repeating_it() -> None:
    world = build_spec_world()
    graph = FakeGraph(world)
    bad_role = "boss-of-<priya@acme.test>"
    with pytest.raises(ValueError) as raised:
        await resolve_people_scope(graph, org_id=ORG_A, user_id=token(MEI),
                                   clauses=[{"roles": AUTHOR, "self": True}, {"roles": ["author", bad_role], "self": True}],
                                   accessible=readable(world, ORG_A, MEI))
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
    got = await scope(world, author, graph=graph)
    assert got.virtual_ids == frozenset({f"v-{S1}"})


class TestResolvePeopleRefs:
    """``resolve_people_refs``: one person ref per clause for the stores' people predicates. The
    nodes are those ``resolve_people_scope`` reads, so both answer the same people."""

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
