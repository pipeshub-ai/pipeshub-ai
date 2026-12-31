"""The reference model for people, type and date filters, and the world the real-store tests compare against it."""

from __future__ import annotations

import contextlib
import dataclasses
import random
from typing import TYPE_CHECKING

import pytest

from tests.unit.modules.retrieval import people_oracle as oracle
from tests.unit.modules.retrieval import people_world as w
from tests.unit.modules.retrieval.people_oracle import (
    allowed,
    generated_world,
    readable_people,
    seed_into,
)
from tests.unit.modules.retrieval.people_world import build_spec_world

if TYPE_CHECKING:
    from collections.abc import Iterator

A, B = w.ORG_A, w.ORG_B


@pytest.fixture
def spec() -> w.World:
    return build_spec_world()


def author(*ids: str, roles: tuple[str, ...] = ("author",)) -> list[dict]:
    return [{"roles": list(roles), "ids": list(ids)}]


def ask(world: w.World, user: str = w.PRIYA, org: str = A, **kw) -> set[str]:
    return allowed(world, org, user, people=kw.get("people"), time_range=kw.get("time_range"))


def test_author_priya_is_p1(spec) -> None:
    # K1 is Priya's upload: CREATED_BY only, so it is not an authorship.
    assert ask(spec, people=author(w.PRIYA)) == {w.P1}
    assert w.K1 in ask(spec, people=author(w.PRIYA, roles=("creator",)))


def test_and_across_clauses(spec) -> None:
    both = author(w.PRIYA) + author(w.ARJUN, roles=("editor",))
    assert ask(spec, people=both) == {w.P1}
    assert ask(spec, people=author(w.PRIYA) + author(w.MEI, roles=("editor",))) == set()


def test_or_inside_a_clause(spec) -> None:
    assert ask(spec, people=author(w.PRIYA, w.LENA)) == {w.P1, w.P2}
    assert ask(spec, people=author(w.PRIYA, roles=("author", "assignee"))) == {w.P1}
    assert ask(spec, people=author(w.MEI, roles=("author", "assignee"))) == {w.J1}


def test_mei_private_k2_invisible_to_arjun(spec) -> None:
    mine = author(w.MEI, roles=("creator",))
    assert ask(spec, w.ARJUN, people=mine) == set()
    assert ask(spec, w.MEI, people=mine) == {w.K2}
    assert w.K2 not in ask(spec, w.ARJUN)
    assert w.MEI not in readable_people(spec, A, w.ARJUN, ("creator",))
    assert w.MEI in readable_people(spec, A, w.MEI, ("creator",))


def test_org_b_ids_match_nothing_in_a(spec) -> None:
    assert ask(spec, people=author(w.SAM)) == set()
    assert ask(spec, people=author(w.SAM_B_PERSON)) == set()
    assert ask(spec, people=[{"roles": ["author"], "ids": [w.PRIYA_B_PERSON]}]) == set()
    # and the reverse: Org A's ids find nothing in Org B
    assert ask(spec, w.SAM, B, people=author(w.PRIYA)) == set()
    assert ask(spec, w.SAM, B, people=author(w.SAM)) == {w.G1}
    # a user cannot read another org through the org argument
    assert ask(spec, w.PRIYA, B) == set()
    assert ask(spec, w.SAM, A) == set()


def test_no_people_record_fails_author_filter(spec) -> None:
    assert w.D1 in ask(spec)
    for emails in (["priya@acme.test"], ["nobody@acme.test"]):
        assert w.D1 not in ask(spec, people=[{"roles": ["author"], "emails": emails}])
    assert w.D1 not in ask(spec, people=[{"roles": list(oracle.ROLE_EDGES), "ids": [w.PRIYA, w.ARJUN, w.MEI, w.LENA]}])


def test_selectors_emails_self_and_shared_email(spec) -> None:
    assert ask(spec, people=[{"roles": ["author"], "emails": ["PRIYA@acme.test"]}]) == {w.P1}
    assert ask(spec, w.ARJUN, people=[{"roles": ["editor"], "self": True}]) == {w.P1}
    # Arjun really holds editor on P1, so a self that is not true must not select him
    assert ask(spec, w.ARJUN, people=[{"roles": ["editor"], "self": False, "ids": [w.PRIYA]}]) == set()
    assert ask(spec, w.ARJUN, people=[{"roles": ["editor"], "self": True, "ids": [w.PRIYA]}]) == {w.P1}
    # an id selector reaches the person's other nodes in the same org, never another org's
    twin = dataclasses.replace(
        spec,
        person_nodes={**spec.person_nodes, "person-priya-a": {"id": "person-priya-a", "org": A, "email": "priya@acme.test"}},
        edges=[*spec.edges, w.Edge("records", w.P2, "person", "person-priya-a", "AUTHORED_BY")],
    )
    assert ask(twin, people=author(w.PRIYA)) == {w.P1, w.P2}
    assert ask(twin, people=author("person-priya-a")) == {w.P1, w.P2}


def test_direction_in_roles_are_not_mirrored(spec) -> None:
    assert ask(spec, people=author(w.MEI, roles=("mentioned",))) == {w.J1}
    flipped = dataclasses.replace(spec, edges=[*spec.edges, w.Edge("records", w.D1, "users", w.MEI, "MENTIONED_IN")])
    assert ask(flipped, people=author(w.MEI, roles=("mentioned",))) == {w.J1}
    flipped = dataclasses.replace(spec, edges=[*spec.edges, w.Edge("users", w.MEI, "records", w.D1, "AUTHORED_BY")])
    assert w.D1 not in ask(flipped, people=author(w.MEI))


def test_dates(spec) -> None:
    created = {"source_created_after_ms": 2000, "source_created_before_ms": 3000}
    assert ask(spec, time_range=created) == {w.P1, w.J1}
    assert ask(spec, time_range={"source_updated_after_ms": 5000}) == {w.P1}
    # a record with no date fails a bound on that date
    assert w.D1 not in ask(spec, time_range={"source_created_after_ms": 0})
    assert w.D1 in ask(spec, time_range={})


def test_readable_means_user_group_or_org_grant_in_the_users_org(spec) -> None:
    assert ask(spec, w.PRIYA) == {w.P1, w.J1, w.K1, w.D1, w.P2}
    assert ask(spec, w.MEI) == {w.P1, w.J1, w.K1, w.D1, w.P2, w.K2}
    grouped = dataclasses.replace(
        spec,
        grants=[*spec.grants, {"kind": "member", "user": w.ARJUN, "group": "g1"}, {"kind": "group", "group": "g1", "record": w.K2}],
    )
    assert w.K2 in ask(grouped, w.ARJUN) and w.K2 not in ask(grouped, w.PRIYA)
    assert ask(spec, "ghost") == set()


def test_readable_people_lists_outsiders_on_readable_records(spec) -> None:
    assert readable_people(spec, A, w.PRIYA, ("author",)) == {w.PRIYA, w.LENA}
    assert readable_people(spec, A, w.PRIYA, ("author", "assignee")) == {w.PRIYA, w.LENA, w.MEI}
    assert readable_people(spec, A, w.SAM, ("author",)) == set()


def test_generated_world_is_deterministic_per_seed() -> None:
    assert generated_world(7) == generated_world(7)
    assert generated_world(7) != generated_world(8)


@pytest.mark.parametrize("seed", range(5))
def test_generated_world_has_the_stated_shape(seed) -> None:
    g = generated_world(seed)
    assert 2 <= len(g.orgs) <= 3 and 3 <= len(g.users) <= 8 and 50 <= len(g.records) <= 300
    assert any(n["id"] not in g.users for n in g.person_nodes.values())
    assert g.edges and g.grants
    rec_org = {i: r["org"] for i, r in g.records.items()}
    for org in g.orgs:
        for u in (u for u in g.users.values() if u["org"] == org):
            got = allowed(g, org, u["id"], people=None, time_range=None)
            assert got <= {i for i, o in rec_org.items() if o == org}


class Recorder:
    def __init__(self) -> None:
        self.nodes: list[tuple[str, list[dict]]] = []
        self.edges: list[tuple[str, list[dict]]] = []

    async def batch_upsert_nodes(self, nodes, collection) -> bool:
        self.nodes.append((collection, nodes))
        return True

    async def batch_create_edges(self, edges, collection) -> bool:
        self.edges.append((collection, edges))
        return True

    async def batch_create_entity_relations(self, edges) -> bool:
        return await self.batch_create_edges(edges, "entityRelations")


@pytest.mark.asyncio
async def test_seed_into_writes_through_the_provider(spec) -> None:
    p, scopes = Recorder(), []

    @contextlib.contextmanager
    def scope(org) -> Iterator[None]:
        scopes.append(org)
        yield

    await seed_into(p, spec, org_scope=scope)
    nodes = {}
    for coll, docs in p.nodes:
        nodes.setdefault(coll, []).extend(docs)
    assert {"organizations", "users", "person", "records", "groups"} <= set(nodes)
    assert {d["_key"] for d in nodes["records"]} == set(spec.records)
    assert all(d["orgId"] in (A, B) for coll in ("users", "person", "records") for d in nodes[coll])
    p1 = next(d for d in nodes["records"] if d["_key"] == w.P1)
    assert p1["recordType"] == "WEBPAGE" and p1["sourceCreatedAtTimestamp"] == 2100
    assert "sourceCreatedAtTimestamp" not in next(d for d in nodes["records"] if d["_key"] == w.D1)
    edges = {}
    for coll, docs in p.edges:
        assert all({"from_id", "from_collection", "to_id", "to_collection"} <= set(e) for e in docs)
        edges.setdefault(coll, []).extend(docs)
    assert {"permission", "entityRelations"} <= set(edges)
    rel = {(e["from_collection"], e["from_id"], e["to_collection"], e["to_id"], e["edgeType"]) for e in edges["entityRelations"]}
    assert ("records", w.P1, "users", w.PRIYA, "AUTHORED_BY") in rel
    assert ("records", w.K1, "users", w.PRIYA, "CREATED_BY") in rel
    assert ("users", w.MEI, "records", w.J1, "MENTIONED_IN") in rel
    perms = {(e["from_collection"], e["from_id"], e["to_collection"], e["to_id"], e["type"]) for e in edges["permission"]}
    assert ("organizations", A, "records", w.P1, "ORG") in perms
    assert ("users", w.MEI, "records", w.K2, "USER") in perms
    assert set(scopes) == {A, B}
    # a token user resolves by userId, and the org lists its connector
    assert {(d["_key"], d["userId"]) for d in nodes["users"]} == {(u, f"tok-{u}") for u in spec.users}
    assert {(e["from_id"], e["to_id"]) for e in edges["orgAppRelation"]} == {(A, f"app-{A}"), (B, f"app-{B}")}


@pytest.mark.asyncio
async def test_seed_into_writes_type_fields_and_org_membership(spec) -> None:
    """The type filter reads a record's mimeType and its type node's extension; an org-wide grant reaches a user through
    their membership of the org. The stores' access queries need all three to agree with the model."""
    spec.records["T1"] = w._rec("T1", A, "FILE", 1000, 1000, extension="PDF", mime_type="application/pdf")
    spec.records["T2"] = w._rec("T2", A, "CODE_FILE", 1000, 1000, extension="py")
    spec.records["T3"] = w._rec("T3", A, "FILE", 1000, 1000, mime_type="image/png")
    p = Recorder()
    await seed_into(p, spec)
    nodes = {}
    for coll, docs in p.nodes:
        nodes.setdefault(coll, []).extend(docs)
    edges = {}
    for coll, docs in p.edges:
        edges.setdefault(coll, []).extend(docs)
    records = {d["_key"]: d for d in nodes["records"]}
    assert records["T1"]["mimeType"] == "application/pdf" and records["T3"]["mimeType"] == "image/png"
    assert "mimeType" not in records["T2"] and "extension" not in records["T1"]
    # a record never carries the extension: the records schema refuses the field (app/schema), so the stores' fallback
    # to a record's own extension is defensive and cannot be seeded
    assert all("extension" not in d for d in nodes["records"])
    assert {(d["_key"], d["extension"]) for d in nodes["files"]} == {("T1", "PDF")}
    assert {(d["_key"], d["extension"]) for d in nodes["codeFiles"]} == {("T2", "py")}
    assert {(e["from_id"], e["to_collection"], e["to_id"]) for e in edges["isOfType"]} == {("T1", "files", "T1"), ("T2", "codeFiles", "T2")}
    members = {(e["from_collection"], e["from_id"], e["to_collection"], e["to_id"]) for e in edges["belongsTo"] if e["to_collection"] == "organizations"}
    assert members == {("users", u, "organizations", spec.users[u]["org"]) for u in spec.users}


@pytest.mark.parametrize("seed", range(8))
def test_filters_only_shrink_and_never_cross_orgs(seed) -> None:
    g = generated_world(seed)
    nodes = {**g.person_nodes, **g.users}
    roles = sorted(oracle.ROLE_EDGES)
    for org in g.orgs:
        for user in (u for u in g.users.values() if u["org"] == org):
            base = ask(g, user["id"], org)
            assert all(g.records[i]["org"] == org for i in base)
            rng = random.Random(f"{seed}{user['id']}")
            picks = rng.sample(sorted(nodes), min(3, len(nodes)))
            clauses = [{"roles": rng.sample(roles, 2), "ids": picks}, {"roles": roles, "self": True},
                       {"roles": ["author"], "emails": [nodes[picks[0]]["email"]]}]
            for clause in clauses:
                got = ask(g, user["id"], org, people=[clause])
                assert got <= base
                assert all(g.records[i]["org"] == org for i in got)
                held = oracle._holders(g, got, tuple(clause["roles"]))
                who = oracle._clause_nodes(g, org, user["id"], clause)
                assert all(oracle.node(g, p)["org"] == org for i in got for p in held[i] & who)
                assert all(oracle.node(g, p)["org"] == org for p in who)
                assert all(held[i] & who for i in got)


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(8))
async def test_seed_into_writes_every_node_before_any_edge_that_ends_in_it(seed) -> None:
    g = generated_world(seed)
    seen: set[tuple[str, str]] = set()
    crossing = 0

    class Strict(Recorder):
        async def batch_upsert_nodes(self, nodes, collection) -> bool:
            seen.update((collection, n["_key"]) for n in nodes)
            return True

        async def batch_create_edges(self, edges, collection) -> bool:
            for e in edges:
                for end in (("from_collection", "from_id"), ("to_collection", "to_id")):
                    assert (e[end[0]], e[end[1]]) in seen, (collection, e)
            return True

    for e in g.edges:
        ends = [g.records[x]["org"] if c == "records" else {**g.users, **g.person_nodes}[x]["org"] for c, x in ((e.src_coll, e.src), (e.dst_coll, e.dst))]
        crossing += ends[0] != ends[1]
    await seed_into(Strict(), g)
    assert crossing > 0


@pytest.mark.asyncio
async def test_seed_into_writes_the_group_of_a_granted_space_that_holds_no_record(spec) -> None:
    spec.grants += [{"kind": "space", "user": w.MEI, "space": "empty"}, {"kind": "space", "user": w.SAM, "space": "empty"}]
    p = Recorder()
    await seed_into(p, spec)
    written = {(d["_key"], d["orgId"]) for coll, docs in p.nodes for d in docs if coll == "recordGroups"}
    granted = {(e["to_id"], spec.users[e["from_id"]]["org"])
               for coll, docs in p.edges if coll == "permission" for e in docs if e["to_collection"] == "recordGroups"}
    assert granted == {(oracle.space_group(org, "empty"), org) for org in (A, B)}
    assert granted <= written


@pytest.mark.asyncio
async def test_seed_into_writes_roles_through_the_typed_writer() -> None:
    """A record and a person can share several roles; the stores keep one plain edge per pair, so the roles go through
    the writer that keys on the edge type."""

    class Typed(Recorder):
        def __init__(self) -> None:
            super().__init__()
            self.typed: list[dict] = []

        async def batch_create_entity_relations(self, edges) -> bool:
            self.typed.extend(edges)
            return True

    g = generated_world(0)
    p = Typed()
    await seed_into(p, g)
    assert all(coll != "entityRelations" for coll, _ in p.edges)
    pairs = [(e["from_id"], e["to_id"]) for e in p.typed]
    assert len(pairs) > len(set(pairs))  # the world has pairs with several roles, and every one is written
    assert {(e["from_id"], e["to_id"], e["edgeType"]) for e in p.typed} == {(e.src, e.dst, e.edge_type) for e in g.edges}



def test_a_key_shared_by_a_user_and_a_person_of_another_org_names_each_in_its_own_org() -> None:
    g = w.shared_key_world()
    author = [{"roles": ["author"], "ids": [w.SHARED_KEY]}]
    # org A: the user of that key wrote S1; S3 names only org B's person of the same key
    assert oracle.allowed(g, A, w.MEI, people=author, time_range=None) == {w.S1}
    assert oracle._clause_nodes(g, A, w.MEI, author[0]) == {("users", w.SHARED_KEY)}
    # org B: the person of that key wrote S2
    assert oracle.allowed(g, B, w.SAM, people=author, time_range=None) == {w.S2}
    assert oracle._clause_nodes(g, B, w.SAM, author[0]) == {("person", w.SHARED_KEY)}
    assert oracle._holders(g, {w.S3}, ("author",)) == {w.S3: {("person", w.SHARED_KEY)}}
    # the user of that key reading as herself
    assert oracle.allowed(g, A, w.SHARED_KEY, people=[{"roles": ["author"], "self": True}], time_range=None) == {w.S1}
