"""The people oracle checked against a second, deliberately naive model at fixed seeds.

For every user, clause shapes cover ids, emails (an outsider email that exists in several orgs), self and every role.
Each result must be a subset of the unfiltered set, hold only the user's own org records and people, equal the naive
model, and at least one clause must match something per seed, so no seed passes vacuously.
"""
from __future__ import annotations

import random

import pytest

from tests.unit.modules.retrieval import people_oracle as oracle
from tests.unit.modules.retrieval import people_world as w

SEEDS = [4417203 + 7919 * k for k in range(20)]
INBOUND = {"MENTIONED_IN", "INVOLVED_IN"}


def _independent(g: w.World, org: str, user: str, clauses: list[dict]) -> set[str]:
    """A second, deliberately naive model: loops over records, edges and grants directly."""
    me = g.users[user]
    if me["org"] != org:
        return set()
    member_of = {x["group"] for x in g.grants if x["kind"] == "member" and x["user"] == user}
    nodes = {**g.users, **g.person_nodes}
    out = set()
    for rid, rec in g.records.items():
        if rec["org"] != org:
            continue
        granted = any(
            x.get("record") == rid and (
                (x["kind"] == "user" and x["user"] == user)
                or (x["kind"] == "group" and x["group"] in member_of)
                or (x["kind"] == "org" and x["org"] == org)
            )
            for x in g.grants
        )
        if not granted:
            continue
        ok = True
        for clause in clauses:
            picked = {i for i in clause.get("ids", []) if i in nodes and nodes[i]["org"] == org}
            emails = {e.lower() for e in clause.get("emails", [])}
            emails |= {nodes[i]["email"].lower() for i in picked}
            if clause.get("self") is True:
                picked.add(user)
                emails.add(me["email"].lower())
            people = {i for i, n in nodes.items() if n["org"] == org and (i in picked or n["email"].lower() in emails)}
            edges = {w.ROLE_TO_EDGE[r] for r in clause["roles"]}
            holders = set()
            for e in g.edges:
                if e.edge_type not in edges:
                    continue
                if e.edge_type in INBOUND and e.dst_coll == "records" and e.dst == rid:
                    holders.add(e.src)
                elif e.edge_type not in INBOUND and e.src_coll == "records" and e.src == rid:
                    holders.add(e.dst)
            if not holders & people:
                ok = False
                break
        if ok:
            out.add(rid)
    return out


@pytest.mark.parametrize("seed", SEEDS)
def test_oracle_matches_an_independent_model(seed: int) -> None:
    g = oracle.generated_world(seed)
    nodes = {**g.person_nodes, **g.users}
    roles = sorted(w.ROLE_TO_EDGE)
    matched_somewhere = 0
    for org in g.orgs:
        for user in (u for u in g.users.values() if u["org"] == org):
            base = oracle.allowed(g, org, user["id"], people=None, time_range=None)
            assert base == _independent(g, org, user["id"], [])
            rng = random.Random(f"cross-{seed}-{user['id']}")
            picks = rng.sample(sorted(nodes), min(4, len(nodes)))
            clause_sets = [
                [{"roles": rng.sample(roles, 3), "ids": picks}],
                [{"roles": roles, "self": True}],
                [{"roles": ["author", "creator"], "emails": ["outsider0@elsewhere.test"]}],
                [{"roles": roles, "ids": picks[:2]}, {"roles": roles, "self": True}],
                [{"roles": [r], "ids": sorted(nodes)} for r in rng.sample(roles, 2)],
            ]
            for clauses in clause_sets:
                got = oracle.allowed(g, org, user["id"], people=clauses, time_range=None)
                assert got <= base
                assert all(g.records[i]["org"] == org for i in got)
                for clause in clauses:
                    who = oracle._clause_nodes(g, org, user["id"], clause)
                    assert all(oracle.node(g, p)["org"] == org for p in who)
                assert got == _independent(g, org, user["id"], clauses), (seed, user["id"], clauses)
                matched_somewhere += len(got)
    assert matched_somewhere > 0, f"seed {seed}: no clause matched any record; the checks above were vacuous"
