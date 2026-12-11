"""Corpus worlds for the people, type and date filter oracle: the spec's small world, and seeded random ones."""

from __future__ import annotations

import random
from dataclasses import dataclass, field

ORG_A, ORG_B = "org-acme", "org-globex"
PRIYA, ARJUN, MEI, LENA, SAM = "u-priya", "u-arjun", "u-mei", "p-lena", "u-sam"
PRIYA_B_PERSON, SAM_B_PERSON = "p-priya-globex", "p-sam-globex"
P1, J1, K1, K2, D1, P2, G1 = "P1", "J1", "K1", "K2", "D1", "P2", "G1"

# Edges that run person -> record. Every other role runs record -> person.
PERSON_TO_RECORD_EDGES = frozenset({"MENTIONED_IN", "INVOLVED_IN"})
# A local copy of the role mapping: the oracle must not depend on the code it checks.
ROLE_TO_EDGE = {
    "assignee": "ASSIGNED_TO", "reporter": "REPORTED_BY", "creator": "CREATED_BY", "author": "AUTHORED_BY",
    "owner": "OWNED_BY", "editor": "LAST_MODIFIED_BY", "shared_with": "SHARED_WITH", "reviewer": "REVIEWED_BY",
    "recipient": "ADDRESSED_TO", "lead": "LEAD_BY", "mentioned": "MENTIONED_IN", "involved": "INVOLVED_IN",
}


@dataclass(frozen=True)
class Edge:
    """One ``entityRelations`` edge, ends given as (collection, id)."""

    src_coll: str
    src: str
    dst_coll: str
    dst: str
    edge_type: str
    # The source's own time for the link (who wrote it, when): it orders a record's authors.
    source_timestamp: int | None = None


@dataclass
class World:
    """``users`` and ``person_nodes`` map id to ``{id, org, email}``; ``records`` maps id to
    ``{id, org, recordType, created?, updated?, extension?, mimeType?, collection?, parents?, noGroup?}``; ``collection`` puts the record in
    the org's Collection (an upload every member of the org reads), so it needs an org-wide grant.

    ``grants`` hold one of ``{kind: user, user, record}``, ``{kind: group, group, record}``, ``{kind: org, org, record}``
    or ``{kind: member, user, group}``.
    """

    orgs: list[str] = field(default_factory=list)
    users: dict[str, dict] = field(default_factory=dict)
    person_nodes: dict[str, dict] = field(default_factory=dict)
    records: dict[str, dict] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    grants: list[dict] = field(default_factory=list)


def _user(i: str, org: str, email: str) -> dict:
    return {"id": i, "org": org, "email": email}


def _rec(
    i: str, org: str, kind: str, created: int | None = None, updated: int | None = None, *,
    extension: str | None = None, mime_type: str | None = None,
) -> dict:
    return {"id": i, "org": org, "recordType": kind, "created": created, "updated": updated,
            "extension": extension, "mimeType": mime_type}


def build_spec_world() -> World:
    org_wide = [{"kind": "org", "org": ORG_A, "record": r} for r in (P1, J1, K1, D1, P2)]
    return World(
        orgs=[ORG_A, ORG_B],
        users={
            PRIYA: _user(PRIYA, ORG_A, "priya@acme.test"),
            ARJUN: _user(ARJUN, ORG_A, "arjun@acme.test"),
            MEI: _user(MEI, ORG_A, "mei@acme.test"),
            SAM: _user(SAM, ORG_B, "sam@globex.test"),
        },
        person_nodes={
            LENA: _user(LENA, ORG_A, "lena@outside.test"),
            PRIYA_B_PERSON: _user(PRIYA_B_PERSON, ORG_B, "priya@acme.test"),
            SAM_B_PERSON: _user(SAM_B_PERSON, ORG_B, "sam@globex.test"),
        },
        records={
            P1: _rec(P1, ORG_A, "WEBPAGE", 2100, 6000),
            J1: _rec(J1, ORG_A, "TICKET", 2500, 3000),
            K1: _rec(K1, ORG_A, "FILE", 1500, 1500),
            K2: _rec(K2, ORG_A, "FILE", 1600, 1700),
            D1: _rec(D1, ORG_A, "FILE"),
            P2: _rec(P2, ORG_A, "WEBPAGE", 4000, 4000),
            G1: _rec(G1, ORG_B, "WEBPAGE", 2200, 2200),
        },
        edges=[
            Edge("records", P1, "users", PRIYA, "AUTHORED_BY"),
            Edge("records", P1, "users", ARJUN, "LAST_MODIFIED_BY"),
            Edge("records", J1, "users", ARJUN, "CREATED_BY"),
            Edge("records", J1, "users", MEI, "ASSIGNED_TO"),
            Edge("users", MEI, "records", J1, "MENTIONED_IN"),
            Edge("records", K1, "users", PRIYA, "CREATED_BY"),
            Edge("records", K2, "users", MEI, "CREATED_BY"),
            Edge("records", P2, "person", LENA, "AUTHORED_BY"),
            Edge("records", G1, "users", SAM, "AUTHORED_BY"),
            Edge("records", G1, "person", PRIYA_B_PERSON, "AUTHORED_BY"),
        ],
        grants=[*org_wide, {"kind": "user", "user": MEI, "record": K2}, {"kind": "org", "org": ORG_B, "record": G1}],
    )


def generated_world(seed: int) -> World:
    """A random world, the same for the same ``seed``: 2-3 orgs, 3-8 users, groups, 50-300 records, people edges that include outsiders and other orgs' nodes."""
    rng = random.Random(seed)
    orgs = [f"org-{i}" for i in range(rng.randint(2, 3))]
    world = World(orgs=orgs)
    for n in range(rng.randint(max(3, len(orgs)), 8)):
        org = orgs[n] if n < len(orgs) else rng.choice(orgs)
        world.users[f"u{n}"] = _user(f"u{n}", org, f"u{n}@{org}.test")
    groups: dict[str, list[str]] = {org: [f"g-{org}-{k}" for k in range(rng.randint(1, 2))] for org in orgs}
    for u in world.users.values():
        for g in groups[u["org"]]:
            if rng.random() < 0.5:
                world.grants.append({"kind": "member", "user": u["id"], "group": g})
    for org in orgs:
        for k in range(rng.randint(1, 3)):
            world.person_nodes[f"p-{org}-{k}"] = _user(f"p-{org}-{k}", org, f"outsider{k}@elsewhere.test")
    for u in list(world.users.values()):
        if rng.random() < 0.4:
            world.person_nodes[f"p-{u['id']}"] = _user(f"p-{u['id']}", u["org"], u["email"])
    nodes = [("users", i) for i in world.users] + [("person", i) for i in world.person_nodes]
    node_org = {i: n["org"] for i, n in {**world.users, **world.person_nodes}.items()}
    roles = sorted(ROLE_TO_EDGE)
    kinds = ["FILE", "WEBPAGE", "TICKET", "MAIL", "MESSAGE"]
    for n in range(rng.randint(50, 300)):
        rid, org = f"r{n:03d}", rng.choice(orgs)
        created = rng.randint(1000, 9000) if rng.random() < 0.85 else None
        updated = created + rng.randint(0, 3000) if created is not None and rng.random() < 0.9 else None
        world.records[rid] = _rec(rid, org, rng.choice(kinds), created, updated)
        same_org = [x for x in nodes if node_org[x[1]] == org]
        for _ in range(rng.choice([0, 0, 1, 2, 3])):
            # one edge in ten points at a node of another org, which must never match
            coll, nid = rng.choice(nodes if rng.random() < 0.1 else same_org)
            edge_type = ROLE_TO_EDGE[rng.choice(roles)]
            edge = Edge(coll, nid, "records", rid, edge_type) if edge_type in PERSON_TO_RECORD_EDGES else Edge("records", rid, coll, nid, edge_type)
            if edge not in world.edges:
                world.edges.append(edge)
        roll = rng.random()
        if roll < 0.4:
            world.grants.append({"kind": "org", "org": org, "record": rid})
        elif roll < 0.6:
            world.grants.append({"kind": "group", "group": rng.choice(groups[org]), "record": rid})
        else:
            members = [u for u in world.users.values() if u["org"] == org]
            for u in rng.sample(members, min(len(members), rng.randint(1, 2))):
                world.grants.append({"kind": "user", "user": u["id"], "record": rid})
    return world


SHARED_KEY = "k-shared"
S1, S2, S3 = "S1", "S2", "S3"


def shared_key_world() -> World:
    """The spec world plus one key used twice: a user of org A and a person node of org B, each the author of a record
    of its own org (S1, S2). S3 is an org A record whose only author edge points at the org B person of that key."""
    world = build_spec_world()
    world.users[SHARED_KEY] = _user(SHARED_KEY, ORG_A, "shared-user@acme.test")
    world.person_nodes[SHARED_KEY] = _user(SHARED_KEY, ORG_B, "shared-person@globex.test")
    world.records[S1] = _rec(S1, ORG_A, "FILE", 3000, 3000)
    world.records[S2] = _rec(S2, ORG_B, "FILE", 3000, 3000)
    world.records[S3] = _rec(S3, ORG_A, "FILE", 3100, 3100)
    world.edges += [
        Edge("records", S1, "users", SHARED_KEY, "AUTHORED_BY"),
        Edge("records", S2, "person", SHARED_KEY, "AUTHORED_BY"),
        Edge("records", S3, "person", SHARED_KEY, "AUTHORED_BY"),
    ]
    world.grants += [{"kind": "org", "org": ORG_A, "record": S1}, {"kind": "org", "org": ORG_A, "record": S3},
                     {"kind": "org", "org": ORG_B, "record": S2}]
    return world
