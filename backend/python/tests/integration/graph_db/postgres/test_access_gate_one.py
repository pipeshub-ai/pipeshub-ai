"""The connector gate of an access check, read in one statement in the check's own snapshot: the same grantees, gated apps, source accounts and linked holders as the
separate reads it replaced, for every kind of membership, collection role and source account; and run, as every statement of a unit, without JIT."""
from __future__ import annotations

import dataclasses
import json
import os
from typing import Any

import asyncpg
import pytest

from app.core.db import DbConfig, KernelDB
from app.models.permission import RETIRED_ROLES
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres import connector_stats
from app.services.graph_db.postgres import permissions as perm
from app.services.graph_db.postgres.kg.reader import SEEK_ON_GENERIC, seeks
from app.services.graph_db.postgres.lookups import STATS_CONNECTOR
from app.services.graph_db.postgres.permissions import _ROLE_RANK
from tests.support import plan_gate

from .pg_support import statements
from .test_access import (
    APP,
    World,
    w,  # noqa: F401  (the fixture)
)

pytestmark = pytest.mark.integration


class _Reference:
    """``_gate`` and ``_linked_holders`` as they read before, statement by statement: the reference the one statement must agree with."""

    async def gate(self, tx: Any, org: str, user_key: str) -> tuple | None:  # noqa: ANN401
        """Who the user is (``grantees``), the apps they pass the connector gate for, and the source accounts they authenticated as; None when the
        user is no node of the graph. The part of ``get_knowledge_hub_access_v3`` that does not read the grants."""
        # single-table lookups (edges by the key, nodes by primary key): no plan depends on table statistics

        async def exist(coll: str, ids: list[str]) -> set[str]:
            if not ids:
                return set()
            # a withdrawn SourceAccount links nobody (its links are kept for when it is listed again)
            return {r["id"] for r in await tx.fetch("/* pipeshub:graph.access_exist */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])"
                                                    " AND coalesce(doc->>'state', '') <> 'withdrawn'", org, coll, ids)}

        via = await tx.fetch("""/* pipeshub:graph.access_grantee_edges */ SELECT e.coll, e.to_coll, e.to_id, e.doc->>'type' AS t FROM graph.edges e WHERE e.org_id = $1
            AND e.coll IN ('permission', 'belongsTo') AND e.from_coll = 'users' AND e.from_id = $2 AND e.to_coll IN ('groups', 'roles', 'teams', 'organizations')""", org, user_key)
        # the user's own row must be of the org (its orgId names it): otherwise the user is nobody here
        own = await tx.fetch("SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2 AND doc->>'orgId' = $1", org, user_key)
        if not own:
            return None
        grantees = sorted(await exist("users", [user_key]))
        for coll in ("groups", "roles", "teams"):
            grantees += sorted(await exist(coll, [r["to_id"] for r in via if r["coll"] == "permission" and r["to_coll"] == coll and r["t"] == "USER"]))
        grantees += sorted(await exist("organizations", [r["to_id"] for r in via if r["coll"] == "belongsTo" and r["to_coll"] == "organizations"]))
        if user_key not in grantees:
            return None
        links = await tx.fetch("""/* pipeshub:graph.access_links */ SELECT e.to_coll, e.to_id, e.doc->>'connectorId' AS cid FROM graph.edges e
            WHERE e.org_id = $1 AND e.coll = 'authenticatedAs' AND e.from_coll = 'users' AND e.from_id = $2 AND e.to_coll = ANY($3::text[])""",
                              org, user_key, list(access_sql.SOURCE_ACCOUNT_COLLS))
        live = {(c, i) for c in access_sql.SOURCE_ACCOUNT_COLLS for i in await exist(c, [r["to_id"] for r in links if r["to_coll"] == c])}
        links = [r for r in links if (r["to_coll"], r["to_id"]) in live]          # the source account must exist
        # A grant on a collection (an app of type KB) counts only with a role it recognises, as ``get_user_kb_permission`` reads it: a retired role is
        # READER, a role of OWNER, WRITER or READER is itself, a team's grant without a role takes the member's role in the team; any other role, or none,
        # is no grant. A connector's grant has no role to read.
        app_ids = {r["to_id"] for r in await tx.fetch("""/* pipeshub:graph.access_gate_edges */ SELECT e.to_id FROM graph.edges e
            JOIN graph.nodes a ON a.org_id = e.org_id AND a.coll = 'apps' AND a.id = e.to_id
            WHERE e.org_id = $1 AND e.coll IN ('permission', 'userAppRelation') AND e.from_coll = ANY($3::text[]) AND e.to_coll = 'apps' AND e.from_id = ANY($2::text[])
              AND (e.coll <> 'permission' OR coalesce(a.doc->>'type', '') <> 'KB' OR coalesce(nullif(e.doc->>'role', ''), CASE WHEN e.from_coll = 'teams' THEN (
                    SELECT ut.doc->>'role' FROM graph.edges ut WHERE ut.org_id = $1 AND ut.coll = 'permission' AND ut.from_coll = 'users' AND ut.from_id = $4
                      AND ut.to_coll = 'teams' AND ut.to_id = e.from_id AND ut.doc->>'type' = 'USER' LIMIT 1) END) = ANY($5::text[]))""",
                                              org, grantees, access_sql.PRINCIPALS, user_key, [*_ROLE_RANK, *sorted(RETIRED_ROLES)])}
        app_ids |= {x["cid"] for x in links if x["cid"]}
        gated = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.access_gate */ SELECT a.id FROM graph.nodes a WHERE a.org_id = $1 AND a.coll = 'apps'
            AND a.doc->>'orgId' = $1 AND a.id = ANY($2::text[])""", org, sorted(app_ids))]
        return grantees, gated, links

    async def linked(self, tx: Any, org: str, links: list, gated: list[str]) -> dict[str, list[tuple[str, str]]]:  # noqa: ANN401
        """Per gated connector, the (collection, id) of the source accounts the user authenticated it as and of their groups, roles and teams: their grants
        count inside that connector only."""
        out: dict[str, list[tuple[str, str]]] = {}
        for lk in links:
            if not lk["cid"] or lk["cid"] not in gated:
                continue
            badges = [(r["to_coll"], r["to_id"]) for r in await tx.fetch("""/* pipeshub:graph.access_linked_groups */ SELECT b.to_coll, b.to_id FROM graph.edges b
                WHERE b.org_id = $1 AND b.coll = 'permission' AND b.from_coll = $3 AND b.from_id = $2 AND b.to_coll IN ('groups', 'roles', 'teams') AND b.doc->>'type' = 'USER'
                AND EXISTS (SELECT 1 FROM graph.nodes g WHERE g.org_id = $1 AND g.coll = b.to_coll AND g.id = b.to_id)""", org, lk["to_id"], lk["to_coll"])]
            out.setdefault(lk["cid"], []).extend([(lk["to_coll"], lk["to_id"]), *badges])
        return out


async def _world(w: World) -> None:  # noqa: F811
    """Every kind of gate edge: groups, roles and teams by USER permission (and one by another type), an organisation, collections granted with each kind of role, a
    team's grant without a role, an app of another org, and source accounts (one live with groups, one whose connector only it gates, one dead, one with an empty
    connector id)."""
    await w.nodes("groups", {"_key": "g1"}, {"_key": "g2"})
    await w.nodes("roles", {"_key": "r1"})
    await w.nodes("teams", {"_key": "t1"}, {"_key": "t2"})
    await w.nodes("organizations", {"_key": w.org})
    await w.member("u", "g1")
    await w.member("u", "g2", type_="GROUP")
    await w.member("u", "r1", "roles")
    await w.edge("permission", ("users", "u"), ("teams", "t1"), type="USER", role="WRITER")
    await w.edge("permission", ("users", "u"), ("teams", "t2"), type="USER")
    await w.edge("belongsTo", ("users", "u"), ("organizations", w.org))
    kbs = {"kb_owner": "OWNER", "kb_reader": "READER", "kb_others": "OTHERS", "kb_commenter": "COMMENTER", "kb_empty": "", "kb_bogus": "SUPERUSER"}
    await w.nodes("apps", *({"_key": k, "type": "KB"} for k in kbs), {"_key": "kb_team", "type": "KB"}, {"_key": "kb_team2", "type": "KB"}, {"_key": "app2", "type": "CONNECTOR"},
                  {"_key": "app3", "type": "CONNECTOR"})
    await w.p.batch_upsert_nodes([{"_key": "foreign", "type": "CONNECTOR", "orgId": "0" * 24}], "apps")
    for k, role in kbs.items():
        await w.edge("permission", ("users", "u"), ("apps", k), type="USER", role=role)
    await w.edge("permission", ("teams", "t1"), ("apps", "kb_team"), type="TEAM")
    await w.edge("permission", ("teams", "t2"), ("apps", "kb_team2"), type="TEAM")
    await w.edge("permission", ("groups", "g1"), ("apps", "foreign"), type="GROUP")
    await w.edge("userAppRelation", ("organizations", w.org), ("apps", "app2"))
    await w.nodes("users", {"_key": "src1"}, {"_key": "src3"}, {"_key": "src4"})
    await w.nodes("groups", {"_key": "sg1"})
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src1"), connectorId="app2")
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src3"), connectorId="app3")
    await w.edge("authenticatedAs", ("users", "u"), ("users", "gone"), connectorId="app2")
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src4"), connectorId="")
    await w.member("src1", "sg1")
    await w.member("src1", "nogroup")
    await w.member("src1", "g2", type_="GROUP")       # no membership
    # SourceAccounts: one listed, with a group of its own, that shares a User's id (src3); one withdrawn, which links nobody
    await w.nodes("groups", {"_key": "sg2"})
    await w.nodes("sourceAccounts", {"_key": "src3", "connectorId": "app3", "sourceUserId": "s3", "state": "listed", "createdAtTimestamp": 1, "updatedAtTimestamp": 1},
                  {"_key": "sa_gone", "connectorId": "app2", "sourceUserId": "s9", "state": "withdrawn", "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.edge("authenticatedAs", ("users", "u"), ("sourceAccounts", "src3"), connectorId="app3")
    await w.edge("authenticatedAs", ("users", "u"), ("sourceAccounts", "sa_gone"), connectorId="app2")
    await w.edge("permission", ("sourceAccounts", "src3"), ("groups", "sg2"), type="USER")
    # a SourceAccount that shares the id of u's group g1 is no grantee: its link gates nothing
    await w.nodes("apps", {"_key": "app_twin", "type": "CONNECTOR"})
    await w.nodes("sourceAccounts", {"_key": "g1", "connectorId": "app_twin", "sourceUserId": "s1", "state": "listed", "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.edge("userAppRelation", ("sourceAccounts", "g1"), ("apps", "app_twin"))
    await w.nodes("records", *({"_key": f"in_{a}", "connectorId": a, "accessRule": "OPEN"} for a in ("app2", "app3")))
    # rows of this partition whose own orgId names another org, or none, with u's links: they gate nothing (``__USER_OF_ORG__``)
    await w.nodes("users", {"_key": "stranger", "orgId": "0" * 24}, {"_key": "blank", "orgId": ""})
    for who in ("stranger", "blank"):
        await w.member(who, "g1")
        await w.edge("belongsTo", ("users", who), ("organizations", w.org))
        await w.edge("userAppRelation", ("users", who), ("apps", "app3"))
        await w.edge("permission", ("users", who), ("apps", "kb_owner"), type="USER", role="OWNER")
        await w.edge("authenticatedAs", ("users", who), ("users", "src1"), connectorId="app2")


def _shape(gate: tuple | None) -> Any:  # noqa: ANN401
    if gate is None:
        return None
    grantees, gated, links = gate[:3]
    return grantees, sorted(gated), sorted((lk["to_coll"], lk["to_id"], lk["cid"]) for lk in links)


@pytest.mark.parametrize("whole_max", [3, 1, 0])          # ``src1`` (app2) has edges to three groups, the SourceAccount (app3) to one, the User ``src3`` to none
@pytest.mark.parametrize("user", ["u", "other", "src1", "nobody", "stranger", "blank"])
async def test_the_one_statement_reads_the_gate_the_separate_reads_read(w: World, pg_db, org_ctx, monkeypatch, user, whole_max) -> None:  # noqa: F811
    await _world(w)
    ref = _Reference()
    monkeypatch.setattr(access_sql, "LINKED_WHOLE_MAX", whole_max)
    # each group of a linked account holds a grant on the node its account can use it for, so read from these nodes they are the same groups; ``nogroup`` is no node of the graph,
    # and the account's edge to ``g2`` no membership
    for group, record in (("sg1", "in_app2"), ("nogroup", "in_app2"), ("g2", "in_app2"), ("sg2", "in_app3")):
        await w.edge("permission", ("groups", group), ("records", record), type="GROUP", role="READER")

    async def both(tx) -> tuple:
        mine = await w.p._gate_rows(tx, w.org, user)
        if mine:      # the accounts' groups are read by the check, for the connectors of the nodes it meets
            await access_sql.Grants(grantees=mine[0], gated=mine[1], linked=mine[3]).see(tx, w.org, ["in_app2", "in_app3"])
        old = await ref.gate(tx, w.org, user)
        old_linked = await ref.linked(tx, w.org, old[2], old[1]) if old else None
        return mine, old, old_linked
    with org_ctx(w.org):
        mine, old, old_linked = await pg_db.run(both, isolation="repeatable_read")
    assert _shape(mine) == _shape(old), (mine, old)
    if old is not None:
        assert mine[0] == old[0]            # the grantees in the same order
        assert {c: sorted(hs) for c, hs in mine[3].items()} == {c: sorted(hs) for c, hs in old_linked.items()}, (mine[3], old_linked)
    if user == "u":
        gated = set(mine[1])
        assert {"kb_owner", "kb_reader", "kb_others", "kb_commenter", "kb_team", "app2", "app3", APP} <= gated, gated      # OTHERS is a retired role, read as READER
        assert not gated & {"kb_empty", "kb_bogus", "kb_team2", "foreign", "app_twin"}, gated
    if user in ("stranger", "blank"):
        assert mine is None, mine           # no grantee, no link, no gated app: check_access reads _NO_ACCESS


async def test_a_checks_gate_is_one_statement(w: World, pg_db, org_ctx, monkeypatch) -> None:  # noqa: F811
    await _world(w)
    with statements(monkeypatch) as seen, org_ctx(w.org):
        gate = await pg_db.run(lambda tx: w.p._check_gate(tx, w.org, "u"), isolation="repeatable_read")
    # a source account gates its own connector, by collection and id: the SourceAccount src3 and the User src3 are two holders, a withdrawn one none
    assert {c: sorted(hs) for c, hs in gate["linked"].items()} == {"app2": [("users", "src1")], "app3": [("sourceAccounts", "src3"), ("users", "src3")]}, gate
    graph = {k: v for k, v in seen.items() if k.startswith("graph.")}
    assert graph == {"graph.access_gate_one": 1}, seen


@pytest.mark.parametrize("whole_max", [3, 1, 0])          # ``src1`` (app2) has edges to three groups, the SourceAccount (app3) to one, the User ``src3`` to none
async def test_a_check_reads_the_groups_of_the_accounts_linked_in_the_connectors_it_meets_alone(w: World, pg_db, org_ctx, monkeypatch, whole_max) -> None:  # noqa: F811
    """An administrator can be linked to an account of every connector, each in thousands of groups. A check of nodes of one connector reads that connector's accounts'
    groups, once for the access, and the walk reads another's when it goes up through a node of it; of an account in many, each read is of the groups its nodes are shared
    with. Either way the answers are those of every grant read whole."""
    await _world(w)
    monkeypatch.setattr(access_sql, "LINKED_WHOLE_MAX", whole_max)
    await w.edge("permission", ("groups", "sg1"), ("records", "in_app2"), type="GROUP", role="READER")
    await w.edge("permission", ("groups", "sg2"), ("records", "in_app3"), type="GROUP", role="READER")
    # a group of app3's account holds nothing in app2; ``deep`` (app2) is reached through a group of records of app3, granted in app3, ``shut`` through one that is not
    await w.nodes("records", *({"_key": k, "connectorId": "app2", "accessRule": rule} for k, rule in (("other", "OPEN"), ("deep", "RESTRICTED"), ("shut", "RESTRICTED"))))
    await w.nodes("recordGroups", *({"_key": k, "groupName": k, "connectorId": "app3", "accessRule": "RESTRICTED"} for k in ("via", "via_shut")))
    await w.edge("permission", ("groups", "sg2"), ("records", "other"), type="GROUP", role="READER")
    for group, record in (("via", "deep"), ("via_shut", "shut")):
        await w.child(("apps", "app2"), ("recordGroups", group))
        await w.child(("recordGroups", group), ("records", record))
        await w.edge("permission", ("groups", "sg1"), ("records", record), type="GROUP", role="READER")
    await w.edge("permission", ("groups", "sg2"), ("recordGroups", "via"), type="GROUP", role="READER")

    async def check(ids: list[str]) -> tuple[set[str], dict[str, bool], dict[str, int]]:
        async def go(tx) -> tuple[set[str], dict[str, bool]]:
            gate = await w.p._check_gate(tx, w.org, "u")
            rows = await access_sql.accessible_rows(tx, w.org, ids, [], gate)
            again = await access_sql.accessible_rows(tx, w.org, ids, [], gate)
            assert {r["id"] for r in again} == {r["id"] for r in rows}
            return {r["id"] for r in rows}, {c: hs.groups_read for c, hs in gate["linked"].items()}
        with statements(monkeypatch) as seen:
            return *await pg_db.run(go, isolation="repeatable_read"), dict(seen)
    with org_ctx(w.org):
        ids, read, seen = await check(["in_app2"])
        assert (ids, read) == ({"in_app2"}, {"app2": whole_max >= 3, "app3": False}), (ids, read)
        every = ["in_app2", "in_app3", "other", "deep", "shut", "via", "via_shut"]
        ids, read, _ = await check(every)
        assert (ids, read) == ({"in_app2", "in_app3", "deep"}, {"app2": whole_max >= 3, "app3": whole_max >= 1}), (ids, read)
        whole = await w.p.get_knowledge_hub_access_v3("u", w.org)
        for one in every:      # each alone: what the walk to it meets is all that is read
            ids, read, _ = await check([one])
            assert ids == await w.allowed("u", one, access=whole) == ({one} & {"in_app2", "in_app3", "deep"}), (one, ids, read)
    # the check above ran twice in its access: by node, each time for the nodes asked, then for those above them
    assert seen["graph.access_gate_one"] == 1 and seen["graph.access_linked_groups"] <= (2 if whole_max >= 3 else 4), seen


async def test_a_group_read_for_one_node_is_no_account_for_the_next(w: World, pg_db, org_ctx, monkeypatch) -> None:  # noqa: F811
    """A source account's grants are its own and those of the groups it is in, not of a group that one of them is in. The checks of one access share what they read: a group
    found for one check's nodes is not asked for groups of its own by the next, whether that reads its accounts' groups by node or whole."""
    await _world(w)
    await w.nodes("groups", {"_key": "outer"})
    await w.edge("permission", ("groups", "sg1"), ("groups", "outer"), type="USER", role="READER")
    await w.nodes("records", *({"_key": k, "connectorId": "app2", "accessRule": "OPEN"} for k in ("inner_doc", "outer_doc")))
    await w.edge("permission", ("groups", "sg1"), ("records", "inner_doc"), type="GROUP", role="READER")
    await w.edge("permission", ("groups", "outer"), ("records", "outer_doc"), type="GROUP", role="READER")

    async def go(tx) -> list[set[str]]:
        gate = await w.p._check_gate(tx, w.org, "u")
        out = []
        for whole_max, ids in ((0, ["inner_doc"]), (0, ["outer_doc"]), (100, ["outer_doc", "inner_doc"])):
            monkeypatch.setattr(access_sql, "LINKED_WHOLE_MAX", whole_max)
            out.append({r["id"] for r in await access_sql.accessible_rows(tx, w.org, ids, [], gate)})
        return out
    with org_ctx(w.org):
        got = await pg_db.run(go, isolation="repeatable_read")
        whole = await w.p.get_knowledge_hub_access_v3("u", w.org)
        assert not await w.allowed("u", "outer_doc", access=whole)
    assert got == [{"inner_doc"}, set(), {"inner_doc"}], got


@pytest.mark.pg_table_lock           # analyses the shared edges table, and drops its key inside a transaction it rolls back
async def test_a_group_of_many_members_is_asked_about_the_accounts_by_their_key(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """A node shared with a group of 20,000, and an account in many groups: whether the account is in it is a seek of its edge to it, not a read of its members, before the
    group's rows are analysed and after. In a large org a read by the target's index can look as cheap; it is no plan of this statement, whose order the key alone gives:
    without the key its plan is a sort, which the reader's settings turn off."""
    await _world(w)
    await w.edge("permission", ("groups", "sg1"), ("records", "in_app2"), type="GROUP", role="READER")
    args, types = (w.org, ["in_app2"], ["app2"], ["users"], ["src1"], 0), "text, text[], text[], text[], text[], bigint"
    with org_ctx(w.org):
        await _analyse()
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'permission', 'users', 'x' || i, 'groups', 'sg1', jsonb_build_object('type', 'USER', 'role', 'READER') FROM generate_series(0, 19999) i""", w.org), write=True)
        try:
            for analysed in (False, True):
                if analysed:
                    await _analyse()
                plan = await _generic_plan(w.org, access_sql.LINKED_GROUPS, types, args)
                top = plan[0]["Plan"]
                assert top["Actual Rows"] == 1, top
                assert top["Shared Hit Blocks"] + top["Shared Read Blocks"] < 200, (analysed, plan_gate.unkeyed(plan, "edges", r"\bfrom_id = "))
                assert any(plan_gate.keyed(n, r"\bfrom_id = .*\bto_id = ") for n in plan_gate.scans(plan, "edges")), (analysed, plan)
            keyless = await _generic_plan(w.org, access_sql.LINKED_GROUPS, types, args, before="ALTER TABLE graph.edges DROP CONSTRAINT edges_pkey")
            assert any(n["Node Type"] == "Sort" and any("ekey" in k for k in n["Sort Key"]) for n in plan_gate.nodes(keyless)), keyless
        finally:      # the next tests plan with statistics of the graph they write, not of these rows
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_id LIKE 'x%'", w.org), write=True)
            await _analyse()


@pytest.mark.parametrize("which", ["gate", "prefetch"])
async def test_the_new_statements_run_without_jit_and_the_setting_ends_with_its_unit(w: World, pg_db, org_ctx, which) -> None:  # noqa: F811
    """Every unit turns JIT off in its prologue, at transaction scope. With the JIT cost thresholds forced to zero, the plan of the statement still carries no JIT, and a
    threshold set in one unit is gone in the next unit on the same pooled connection."""
    await _world(w)
    small = KernelDB(dataclasses.replace(DbConfig.from_env("connectors"), pool_max=1))
    await small.start()
    try:
        async def plan(tx) -> tuple:
            await tx.fetchval("SELECT set_config('jit_above_cost', '0', true), set_config('jit_inline_above_cost', '0', true), set_config('jit_optimize_above_cost', '0', true)")
            if which == "gate":
                sql, args = perm._GATE_SQL, (w.org, "u", access_sql.PRINCIPALS, [*_ROLE_RANK, *sorted(RETIRED_ROLES)], list(access_sql.SOURCE_ACCOUNT_COLLS), [])
            else:
                sql, args = access_sql.PREFETCH, (w.org, ["apps"], [APP], ["PARENT_CHILD", "ATTACHMENT"], ["u"], access_sql.HOLDER_COLLS, access_sql.PREFETCH_MAX + 1)
            got = await tx.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", *args)
            return await tx.fetchval("SELECT current_setting('jit')"), json.loads(got) if isinstance(got, str) else got

        async def after(tx) -> str:
            return await tx.fetchval("SELECT current_setting('jit_above_cost')")
        with org_ctx(w.org):
            jit, explained = await small.run(plan, isolation="repeatable_read")
            later = await small.run(after)
    finally:
        await small.close()
    assert jit == "off"
    assert "JIT" not in explained[0], explained[0].keys()
    assert later != "0", later


def _gate_args(org: str, user: str) -> tuple:
    return org, user, access_sql.PRINCIPALS, [*_ROLE_RANK, *sorted(RETIRED_ROLES)], list(access_sql.SOURCE_ACCOUNT_COLLS), []


async def _generic_plan(org: str, sql: str, types: str, args: tuple, *, before: str = "") -> list:
    """The plan a statement runs with under the reader's settings and one plan per connection, the same for any key: EXPLAIN with bound values plans for those values whatever
    plan_cache_mode says, so the statement is prepared in SQL, on an admin connection that takes the unit's role, org and those settings. ``before``: run first; all is rolled back."""
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        tr = admin.transaction(isolation="repeatable_read")
        await tr.start()
        try:
            if before:
                await admin.execute(before)
            await admin.execute(f"SET LOCAL ROLE {DbConfig.from_env('connectors').role}")
            await admin.fetchval("SELECT set_config('app.org_id', $1, true)", org)
            await admin.fetchrow(SEEK_ON_GENERIC)
            await admin.execute(f"PREPARE gate({types}) AS {sql}")
            lit = lambda v: ("'" + v.replace("'", "''") + "'" if isinstance(v, str) else str(v) if isinstance(v, int)   # noqa: E731
                             else "ARRAY[" + ", ".join(map(lit, v)) + "]::text[]")
            got = await admin.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE gate({', '.join(map(lit, args))})")   # takes no parameters
            assert await admin.fetchval("SELECT generic_plans FROM pg_prepared_statements WHERE name = 'gate'") == 1
        finally:
            await tr.rollback()
    finally:
        await admin.close()
    return json.loads(got) if isinstance(got, str) else got


async def _gate_plan(pg_db, org: str, user: str, *, generic: bool = False) -> list:
    """The gate statement's plan for ``user`` (EXPLAIN ANALYZE, BUFFERS, JSON), under the settings ``_gate_rows`` reads it with; ``generic``: its generic plan."""
    if generic:
        return await _generic_plan(org, perm._GATE_SQL, "text, text, text[], text[], text[], text[]", _gate_args(org, user))

    async def go(tx) -> list:
        async with seeks(tx):
            got = await tx.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + perm._GATE_SQL, *_gate_args(org, user))
        return json.loads(got) if isinstance(got, str) else got
    return await pg_db.run(go, isolation="repeatable_read")


def _cte_buffers(plan: list, name: str) -> int:
    """The buffers of the plan's CTE ``name``."""
    node = next(n for n in plan_gate.nodes(plan) if n.get("Subplan Name") == f"CTE {name}")
    return node["Shared Hit Blocks"] + node["Shared Read Blocks"]


async def _gate_buffers(pg_db, org: str, user: str, *, generic: bool = False) -> tuple[int, list[str]]:
    """The gate statement's buffers for ``user``, under the settings ``_gate_rows`` reads it with, and its reads of graph.edges that no grantee or user bounds."""
    plan = await _gate_plan(pg_db, org, user, generic=generic)
    top = plan[0]["Plan"]
    return top["Shared Hit Blocks"] + top["Shared Read Blocks"], plan_gate.unkeyed(plan, "edges", r"\bfrom_id = ")


async def _analyse() -> None:
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute("ANALYZE graph.edges")
        await admin.execute("ANALYZE graph.nodes")
    finally:
        await admin.close()


@pytest.mark.pg_table_lock           # analyses the shared edges and nodes tables
async def test_the_gate_reads_the_users_own_app_edges_not_every_grant_on_the_apps(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """The apps the grantees reach are read from the grantees' edges. Read from each app, every grant edge into it was read to keep the viewer's few (10k buffers per
    gate at 3k users), so the gate's cost grew with the org's users. Other users' grants on every app, and grants on records held by the viewer, its group and its
    organization (every record shared with the whole org), leave its cost about as it was (the seeks only go one index level deeper), and the answer the same.
    The users' 100k grants on distinct records make a read by target look cheap to the planner, as in a large org. Judged with the table's statistics: without
    them every arm of the gate reads by org and kind, the user's own edges included, which no shape of this arm prevents."""
    await _world(w)
    with org_ctx(w.org):
        before = await pg_db.run(lambda tx: w.p._gate_rows(tx, w.org, "u"), isolation="repeatable_read")
        alone, _ = await _gate_buffers(pg_db, w.org, "u")
        alone_g, _ = await _gate_buffers(pg_db, w.org, "u", generic=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, c, 'users', 'x' || i, 'apps', a.id, jsonb_build_object('type', 'USER', 'role', 'READER')
              FROM generate_series(0, 1999) i, unnest(ARRAY['permission', 'userAppRelation']) c,
                (SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'apps') a
            UNION ALL SELECT $1, 'permission', 'groups', 'g1', 'records', 'r' || i, jsonb_build_object('type', 'GROUP', 'role', 'READER') FROM generate_series(0, 4999) i
            UNION ALL SELECT $1, 'permission', 'users', 'x' || (i % 2000), 'records', 'y' || i, jsonb_build_object('type', 'USER', 'role', 'READER')
              FROM generate_series(0, 99999) i
            UNION ALL SELECT $1, 'permission', 'organizations', $1, 'records', 'z' || i, jsonb_build_object('type', 'ORG', 'role', 'READER') FROM generate_series(0, 99999) i
            UNION ALL SELECT $1, 'permission', 'users', 'u', 'records', 'v' || i, jsonb_build_object('type', 'USER', 'role', 'READER') FROM generate_series(0, 4999) i""",
                                              w.org), write=True)
        try:
            await _analyse()
            crowded, reads = await _gate_buffers(pg_db, w.org, "u")
            crowded_g, reads_g = await _gate_buffers(pg_db, w.org, "u", generic=True)       # the plan _gate_rows runs it with
            after = await pg_db.run(lambda tx: w.p._gate_rows(tx, w.org, "u"), isolation="repeatable_read")
        finally:      # the next tests plan with statistics of the graph they write, not of these rows
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND (from_id LIKE 'x%' OR from_id IN ('g1', 'u', $1) AND to_coll = 'records')", w.org), write=True)
            await _analyse()
    assert _shape(after) == _shape(before), (after, before)
    assert after[3] == before[3]
    # read from the apps, 2,000 users x 13 apps x 2 edge kinds cost tens of thousands of buffers; read through each grantee's whole key range, the 100k
    # records shared with the org cost hundreds of index pages; seeking each app for a grantee that holds many, a few hundred buffers in all
    assert crowded < alone + 500, (alone, crowded, reads)
    assert crowded_g < alone_g + 500, (alone_g, crowded_g, reads_g)


@pytest.mark.pg_table_lock           # analyses the shared edges and nodes tables
async def test_an_org_with_many_apps_reads_each_grantee_once_not_once_per_app(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """An org can hold many apps (a personal connector is one per user). A grantee's edges to apps are read in one seek, never one per app: with 2,000 apps and
    grants on records held by the viewer and its group, and 2,000 other users, the apps arm's cost stays about as it was, and the answer the same."""
    await _world(w)
    with org_ctx(w.org):
        before = await pg_db.run(lambda tx: w.p._gate_rows(tx, w.org, "u"), isolation="repeatable_read")
        alone = _cte_buffers(await _gate_plan(pg_db, w.org, "u"), "ap")
        alone_g = _cte_buffers(await _gate_plan(pg_db, w.org, "u", generic=True), "ap")
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, 'apps', 'pa' || i, jsonb_build_object('orgId', $1::text, 'type', 'CONNECTOR') FROM generate_series(0, 1999) i
            UNION ALL SELECT $1, 'users', 'pu' || i, jsonb_build_object('orgId', $1::text, 'email', 'pu' || i || '@x.test') FROM generate_series(0, 1999) i""", w.org), write=True)
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'permission', 'users', 'u', 'records', 'v' || i, jsonb_build_object('type', 'USER', 'role', 'READER') FROM generate_series(0, 999) i
            UNION ALL SELECT $1, 'permission', 'groups', 'g1', 'records', 'r' || i, jsonb_build_object('type', 'GROUP', 'role', 'READER') FROM generate_series(0, 999) i""",
                                              w.org), write=True)
        try:
            await _analyse()
            crowded = _cte_buffers(await _gate_plan(pg_db, w.org, "u"), "ap")
            crowded_g = _cte_buffers(await _gate_plan(pg_db, w.org, "u", generic=True), "ap")
            after = await pg_db.run(lambda tx: w.p._gate_rows(tx, w.org, "u"), isolation="repeatable_read")
        finally:      # the next tests plan with statistics of the graph they write, not of these rows
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_id IN ('g1', 'u') AND to_coll = 'records'", w.org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1 AND (coll = 'apps' AND id LIKE 'pa%' OR coll = 'users' AND id LIKE 'pu%')", w.org), write=True)
            await _analyse()
    assert _shape(after) == _shape(before), (after, before)
    assert after[3] == before[3]
    # one seek per app for each of the grantees' heavy ranges would cost thousands of buffers in the apps arm (``ap``); the gated-apps arm (``ga``) reads
    # every app's document for its access limit whatever this arm does
    assert crowded < alone + 200, (alone, crowded)
    assert crowded_g < alone_g + 200, (alone_g, crowded_g)



@pytest.mark.pg_table_lock           # analyses the shared edges and nodes tables
async def test_the_apps_arm_reads_the_edges_to_apps_index_by_holder(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """Every read of graph.edges in the apps arm is a seek of edges_app_by_grantee by the grantee (graph_0033): the primary key's range of a grantee also holds
    its grants on records, and a read by target holds every grant on an app."""
    await _world(w)
    with org_ctx(w.org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'permission', 'organizations', $1, 'records', 'z' || i, jsonb_build_object('type', 'ORG', 'role', 'READER') FROM generate_series(0, 19999) i
            UNION ALL SELECT $1, 'permission', 'users', 'x' || (i % 500), 'records', 'y' || i, jsonb_build_object('type', 'USER', 'role', 'READER')
              FROM generate_series(0, 19999) i""", w.org), write=True)
        try:
            await _analyse()
            plans = [await _gate_plan(pg_db, w.org, "u"), await _gate_plan(pg_db, w.org, "u", generic=True)]      # generic: the plan _gate_rows runs it with
        finally:      # the next tests plan with statistics of the graph they write, not of these rows
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND (from_id LIKE 'x%' OR from_id = $1 AND to_coll = 'records')", w.org), write=True)
            await _analyse()
    for plan in plans:
        ap = next(n for n in plan_gate.nodes(plan) if n.get("Subplan Name") == "CTE ap")
        # the team rule's lookup of the user's own role in a team (``ut``) is its own read, by the team
        reads = [n for n in plan_gate.scans(ap, "edges") if "'teams'" not in f"{n.get('Index Cond', '')} {n.get('Filter', '')}"]
        assert reads, ap
        assert all(plan_gate.keyed(n, r"\bfrom_id = ", r"edges_h\d+_\w*app_by_grantee\w*|edges_app_by_grantee\w*") for n in reads), \
            [(n["Node Type"], plan_gate.bounds(n)) for n in reads]


@pytest.mark.pg_table_lock           # writes and analyses the planner statistics of the shared edges table
async def test_the_apps_arm_reads_the_edges_to_apps_index_by_holder_whatever_the_statistics_say(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """Rows written after the last analyse, and every edges leaf as its last analyse left it after a large delete was vacuumed (three rows on all of its pages):
    the apps arm still reads graph.edges only by seeks of edges_app_by_grantee by the grantee, whatever the planner believes of the leaf."""
    await _world(w)
    with org_ctx(w.org):
        await _analyse()
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'permission', 'organizations', $1, 'records', 'z' || i, jsonb_build_object('type', 'ORG', 'role', 'READER') FROM generate_series(0, 19999) i
            UNION ALL SELECT $1, 'permission', 'users', 'u', 'records', 'v' || i, jsonb_build_object('type', 'USER', 'role', 'READER') FROM generate_series(0, 4999) i
            UNION ALL SELECT $1, c, 'users', 'x' || i, 'apps', a.id, jsonb_build_object('type', 'USER', 'role', 'READER')
              FROM generate_series(0, 999) i, unnest(ARRAY['permission', 'userAppRelation']) c, (SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'apps') a""",
                                              w.org), write=True)
        admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            await admin.execute("UPDATE pg_class SET reltuples = 3, relpages = greatest(pg_relation_size(oid) / 8192, 1) WHERE relnamespace = 'graph'::regnamespace "
                                "AND relname ~ '^edges_h[0-9]+$'")
            before = await pg_db.run(lambda tx: w.p._gate_rows(tx, w.org, "u"), isolation="repeatable_read")
            plans = [await _gate_plan(pg_db, w.org, "u"), await _gate_plan(pg_db, w.org, "u", generic=True)]      # a generic plan built on these statistics, too
        finally:      # the next tests plan with statistics of the graph they write, not of these rows
            await admin.close()
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND (from_id LIKE 'x%' OR from_id IN ('u', $1) AND to_coll = 'records')", w.org),
                            write=True)
            await _analyse()
    assert before is not None and "app2" in before[1], before
    for plan in plans:
        ap = next(n for n in plan_gate.nodes(plan) if n.get("Subplan Name") == "CTE ap")
        reads = [n for n in plan_gate.scans(ap, "edges") if "'teams'" not in f"{n.get('Index Cond', '')} {n.get('Filter', '')}"]
        assert reads, ap
        assert all(plan_gate.keyed(n, r"\bfrom_id = ", r"edges_h\d+_\w*app_by_grantee\w*|edges_app_by_grantee\w*") for n in reads), \
            [(n["Node Type"], plan_gate.bounds(n)) for n in reads]


async def test_an_account_linked_to_many_connectors_has_its_groups_grants_read_once(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """One account can be the user's in many connectors. Its groups' grants count in each of those connectors and in no other, and are read once, not once per connector."""
    apps = [f"m{i}" for i in range(6)]
    await w.nodes("apps", *({"_key": a, "type": "CONNECTOR"} for a in (*apps, "unlinked")))
    await w.nodes("users", {"_key": "acct"})
    await w.nodes("groups", {"_key": "mg1"}, {"_key": "mg2"})
    await w.edge("userAppRelation", ("users", "u"), ("apps", "unlinked"))
    for a in apps:
        await w.edge("authenticatedAs", ("users", "u"), ("users", "acct"), connectorId=a)
        await w.nodes("records", {"_key": f"r_{a}", "connectorId": a}, {"_key": f"gone_{a}", "connectorId": a, "isDeleted": True})
        for g in ("mg1", "mg2"):      # both groups hold every record
            await w.edge("permission", ("groups", g), ("records", f"r_{a}"), type="GROUP", role="READER")
            await w.edge("permission", ("groups", g), ("records", f"gone_{a}"), type="GROUP", role="READER")
    await w.nodes("records", {"_key": "r_unlinked", "connectorId": "unlinked"}, {"_key": "own", "connectorId": "unlinked"})
    await w.edge("permission", ("groups", "mg1"), ("records", "r_unlinked"), type="GROUP", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "own"), type="USER", role="READER")
    for g in ("mg1", "mg2"):
        await w.member("acct", g)

    async def read(tx) -> list:
        gate = await w.p._gate_rows(tx, w.org, "u")
        links = [lk for lk in gate[2] if lk["cid"]]
        got = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + perm._GRANTS_SQL, w.org, gate[0], access_sql.PRINCIPALS, ["ORG"],
                                [lk["to_id"] for lk in links], [lk["cid"] for lk in links], [lk["to_coll"] for lk in links])
        return json.loads(got) if isinstance(got, str) else got
    with org_ctx(w.org):
        access = await w.p.get_knowledge_hub_access_v3("u", w.org)
        plan = await pg_db.run(read, isolation="repeatable_read")
    held = {a: sorted(ids) for a, ids in access["by_connector"].items() if a in (*apps, "unlinked")}
    assert held == {**{a: [f"r_{a}"] for a in apps}, "unlinked": ["own"]}
    grants = [n for n in plan_gate.scans(plan, "edges") if "recordGroups" in f"{n.get('Index Cond', '')} {n.get('Recheck Cond', '')} {n.get('Filter', '')}"]
    assert grants, plan
    # 26 grants through the two groups and one of the user's own; read per connector the groups' alone would be 150
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in grants) <= 30, [(n["Node Type"], n["Actual Rows"], n["Actual Loops"]) for n in grants]


# reads of an app's edges, or of every edge of a kind to apps, that state no holder: graph_0032's index served them with the org and the kind alone
_BY_APP = {
    "a connector's record groups": "SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.to_coll = 'apps' AND e.to_id = $2",
    "a connector's user links": "SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.to_coll = 'apps' AND e.to_id = $2",
    "a collection's grants": "SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_coll = 'apps' AND e.to_id = $2",
    "the first user link": "SELECT e.from_id, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.to_coll = 'apps' "
                           "ORDER BY e.from_id, e.to_id LIMIT 1",
    "a connector's stats": connector_stats.SUBTREE,      # $2 the changed groups, $3 the changed apps
}


@pytest.mark.pg_table_lock           # drops an index of the shared edges table inside a transaction it rolls back
async def test_a_read_that_leaves_the_holder_open_can_never_plan_on_the_gates_index(w: World, pg_db, org_ctx) -> None:  # noqa: F811
    """A partial index serves a statement only when the statement's conditions imply its predicate, and edges_app_by_grantee's holds ``from_id >= ''``: a read
    of an app's edges, or of every edge of a kind to apps, that leaves the holder open cannot use it, whatever the statistics say. Here edges_by_target is dropped
    in a transaction that is rolled back and sequential and bitmap scans are off, so the gate's index would be these reads' cheapest plan if it could serve them
    at all (under graph_0032 it could: a connector's stats then read every edge to apps of their kind in the org)."""
    await _world(w)
    with org_ctx(w.org):
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
            SELECT $1, 'belongsTo', 'recordGroups', 'rg' || i, 'apps', $2, '{}'::jsonb FROM generate_series(0, 499) i""", w.org, APP), write=True)
        admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        used: dict[str, set[str]] = {}
        try:
            tr = admin.transaction()
            await tr.start()
            try:
                await admin.execute("DROP INDEX graph.edges_by_target")
                await admin.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off; SET LOCAL jit = off; SET LOCAL ROLE pipeshub_connectors")
                await admin.fetchval("SELECT set_config('app.org_id', $1, true)", w.org)
                for what, sql in _BY_APP.items():
                    args = (w.org, [], [APP]) if "$3" in sql else (w.org, APP) if "$2" in sql else (w.org,)
                    got = await admin.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)
                    plan = json.loads(got) if isinstance(got, str) else got
                    used[what] = {n.get("Index Name", "") for n in plan_gate.nodes(plan)}
            finally:
                await tr.rollback()
        finally:
            await admin.close()
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_id LIKE 'rg%'", w.org), write=True)
    assert used and all(not any("_app_by_" in i for i in names) for names in used.values()), used      # graph_0032's edges_app_by_holder or graph_0033's own


@pytest.mark.pg_table_lock           # drops an index of the shared edges table inside a transaction it rolls back
async def test_a_read_of_the_groups_below_a_group_can_never_plan_on_the_index_of_their_parents(w: World, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """edges_group_parent leads with the child (org_id, from_id), so for a read by the parent it is a scan of every group edge of the org. The statistics of an org that
    came after the last ANALYZE put that at one row, the cost of the key. Here every other index of the edges is dropped in a transaction that is rolled back and
    sequential scans are off, so the reads would plan on it if it could serve them at all."""
    sent: dict[str, tuple[str, tuple]] = {"a connector's stats": (STATS_CONNECTOR, (w.org, APP, [], [])), "the kept counts": (connector_stats.SUBTREE, (w.org, ["g"], []))}

    def spy(name: str) -> None:
        real = getattr(w.p, name)

        async def send(sql: str, *args: object, **kw: object) -> list:
            for what, tag in (("a group's records", "graph.record_group_nested "), ("a group's virtual records", "graph.get_record_group_virtual_record_ids ")):
                if tag in sql:
                    sent[what] = (sql, args)
            return await real(sql, *args, **kw)
        monkeypatch.setattr(w.p, name, send)
    spy("_rows")
    spy("_lrows")
    await w.p.get_records_by_record_group("g", APP, w.org, -1)
    await w.p.get_record_group_virtual_record_ids("g")
    assert len(sent) == 4, sorted(sent)
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    used: dict[str, set[str]] = {}
    try:
        tr = admin.transaction()
        await tr.start()
        try:
            others = await admin.fetch("""SELECT i.indexrelid::regclass::text AS name, c.conname FROM pg_index i LEFT JOIN pg_constraint c ON c.conindid = i.indexrelid
                AND c.conrelid = i.indrelid WHERE i.indrelid = 'graph.edges'::regclass AND i.indexrelid <> 'graph.edges_group_parent'::regclass""")
            for ix in others:
                await admin.execute(f"ALTER TABLE graph.edges DROP CONSTRAINT {ix['conname']}" if ix["conname"] else f"DROP INDEX {ix['name']}")
            await admin.execute("SET LOCAL enable_seqscan = off; SET LOCAL jit = off; SET LOCAL ROLE pipeshub_connectors")
            await admin.fetchval("SELECT set_config('app.org_id', $1, true)", w.org)
            for what, (sql, args) in sent.items():
                got = await admin.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)
                used[what] = {n.get("Index Name", "") for n in plan_gate.nodes(json.loads(got) if isinstance(got, str) else got)}
        finally:
            await tr.rollback()
    finally:
        await admin.close()
    assert not {what: names for what, names in used.items() if any("edges_group_parent" in i for i in names)}
