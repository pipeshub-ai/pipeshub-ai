"""A knowledge-hub page reads the viewer's grants on its connector, and on no other unless its records hang under another's: from kg (``KhListingMixin._kh_kg_grants``: kg keys,
from the user's closure and the members of each principal) when kg holds it current, and by node id (``_kh_app_grants``) otherwise. Both reads give every page the same rows, totals and arrows: each rule of the read by id
is a case below, run on both. A change kg has not drained yet sends the page to the read by id, and a revoked grant is seen by neither."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

import pytest

from app.core.db import uow
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg.drainer import drain_org

from .pg_support import new_org
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, _switch, flip
from .test_kh_listing_flat import prov

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ROOT = ["F", "L1", "L2", "L3", "L4", "L5"]


def _rec(key: str, app: str, **doc: Any) -> dict:  # noqa: ANN401
    return {"_key": key, "recordName": key, "connectorId": app, "recordType": "FILE", "origin": "CONNECTOR", "accessRule": "OPEN", **doc}


def _perm(frm: str, fc: str, to: str, tc: str = "records", t: str = "USER") -> dict:
    return edge(frm, fc, to, tc, type=t, role="READER")


async def world(p, db, org: str, grants: list[dict], *, deleted: tuple[str, ...] = (), groups: tuple[str, ...] = ()) -> None:
    """Two connectors the viewers are gated into. app1: a folder F (its children k0, k1 inherit from it) and records L1..L5 under the App; app2: A1, A2. Viewers: u1 (in the
    organisation, the group grp1 and the team tm1, and signed in to app1 as the source account src, a member of the group sg) and u2 (in the organisation only)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": org, "name": "Org", "orgId": org}], "organizations")
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("app1", "app2")], "apps")
        recs = [_rec("F", "app1", mimeType="application/vnd.folder"), *(_rec(k, "app1") for k in ("k0", "k1", *ROOT[1:])), _rec("A1", "app2"), _rec("A2", "app2")]
        await p.batch_upsert_nodes([{**r, "orgId": org, **({"isDeleted": True} if r["_key"] in deleted else {})} for r in recs], "records")
        await p.batch_create_edges([*(edge("app1", "apps", k, "records", relationshipType="PARENT_CHILD") for k in ROOT),
                                    *(edge("app2", "apps", k, "records", relationshipType="PARENT_CHILD") for k in ("A1", "A2")),
                                    *(edge("F", "records", k, "records", relationshipType="PARENT_CHILD") for k in ("k0", "k1"))], "nodeRelations")
        await p.batch_create_edges([edge(k, "records", "F", "records") for k in ("k0", "k1")], "inheritPermissions")
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com"} for u in ("u1", "u2", "src")], "users")
        await p.batch_upsert_nodes([{"_key": g, "name": g, "orgId": org, "connectorId": "app1"} for g in ("grp1", "sg")], "groups")
        await p.batch_upsert_nodes([{"_key": "tm1", "name": "tm1", "orgId": org}], "teams")
        if groups:      # record groups of app2, by these ids
            await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app2", "orgId": org} for g in groups], "recordGroups")
        await p.batch_create_edges([edge(u, "users", org, "organizations") for u in ("u1", "u2")], "belongsTo")
        await p.batch_create_edges([edge(u, "users", a, "apps") for u in ("u1", "u2") for a in ("app1", "app2")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", "src", "users", connectorId="app1")], "authenticatedAs")
        await p.batch_create_edges([_perm("u1", "users", "grp1", "groups"), _perm("u1", "users", "tm1", "teams"), _perm("src", "users", "sg", "groups"), *grants], "permission")
    await flip(db, org)


async def pages(p, org: str, viewer: str, apps: tuple[str, ...] = ("app1", "app2")) -> dict[str, Any]:
    """What every knowledge-hub page shows the viewer: the browse of each App (of ``apps``) and of F, and the flat listing of each App (rows, arrows, total)."""
    with ctx(org):
        gate = await p.get_knowledge_hub_access_context_v2(user_key=viewer, org_id=org)
        out: dict[str, Any] = {}
        for name, kw in [*((f"browse {a}", {"app_id": a, "flatten": False, "start_id": a, "start_type": "app"}) for a in apps),
                         ("browse F", {"app_id": "", "flatten": False, "start_id": "F", "start_type": "folder"}),
                         *((f"list {a}", {"app_id": a, "flatten": True}) for a in apps)]:
            page = await p.get_knowledge_hub_connector_page_v3(org_id=org, grantee_ids=gate["grantee_ids"], gated_app_ids=gate["gated_app_ids"], granted_ids=None, user_key=viewer,
                                                               limit=50, include_scope=True, **kw)
            out[name] = (sorted((r["id"], r["hasChildren"]) for r in page["rows"]), page["total"], page.get("counts"))
    return out


def seen(got: dict[str, Any]) -> set[str]:
    return {i for rows, _, _ in got.values() for i, _ in rows}


@pytest.fixture
def reads(monkeypatch) -> list[bool]:
    """Every grant read a page takes: True when it read kg keys."""
    taken: list[bool] = []
    real = kh_listing.KhListingMixin._kh_grants

    async def spy(self, *a, **kw) -> kh_listing.KhGrants:
        g = await real(self, *a, **kw)
        taken.append(g.by_sk)
        return g
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_grants", spy)
    return taken


async def both(p, org: str, viewer: str, reads: list[bool], monkeypatch) -> dict[str, Any]:
    """The pages by kg keys, then by node id (kg's read turned away), asserted equal."""
    reads.clear()
    by_sk = await pages(p, org, viewer)
    assert reads and all(reads), reads
    real = kh_listing.KhListingMixin._kh_kg_grants

    async def none(*_a, **_kw) -> None:
        return None
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_kg_grants", none)
    reads.clear()
    by_id = await pages(p, org, viewer)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_kg_grants", real)
    assert reads and not any(reads), reads
    assert by_sk == by_id
    return by_sk


ORG_ = "@org"      # the organisation's node, named per test

# rule -> (grants, deleted records, viewer, must see, must not see)
CASES: dict[str, tuple[list[tuple], tuple[str, ...], str, set[str], set[str]]] = {
    # a grant on a deleted folder opens nothing below it; the deleted node itself is listed nowhere
    "deleted_node": ([("u1", "users", "F"), ("u1", "users", "L1")], ("F",), "u1", {"L1"}, {"F", "k0", "k1"}),
    # an organisation's grant counts only of a sharing type
    "org_share_type": ([(ORG_, "organizations", "L2", "records", "ORG"), (ORG_, "organizations", "L3", "records", "USER")], (), "u2", {"L2"}, {"L3"}),
    # what the source account (and its group) holds counts inside its own connector only
    "source_account_in_its_connector": ([("src", "users", "L4"), ("sg", "groups", "L5", "records", "GROUP"), ("src", "users", "A1"), ("sg", "groups", "A2", "records", "GROUP")], (),
                                        "u1", {"L4", "L5"}, {"A1", "A2"}),
    # a user with no account at the source sees nothing the account holds
    "no_account_at_the_source": ([("src", "users", "L4"), ("sg", "groups", "L5", "records", "GROUP"), ("src", "users", "A1")], (), "u2", set(), {"L4", "L5", "A1"}),
    # any type of a grant by a user, group or team counts (the type rule is the organisation's)
    "grant_types": ([("grp1", "groups", "L1", "records", "GROUP"), ("grp1", "groups", "L2", "records", "DOMAIN"), ("u1", "users", "A1", "records", "ANYONE")], (), "u1",
                    {"L1", "L2", "A1"}, {"L3"}),
    # a group's grant on a folder opens what inherits from it; a team's grant opens its record
    "inherited_and_group": ([("grp1", "groups", "F", "records", "GROUP"), ("tm1", "teams", "L3", "records", "TEAM")], (), "u1", {"F", "k0", "k1", "L3"}, {"L1"}),
    # a grant on an App is the gate's, never a record's; the userAppRelation rows (@uar) open no record either
    "app_nodes_and_uar": ([("u1", "users", "app1", "apps"), ("grp1", "groups", "app2", "apps", "GROUP")], (), "u1", set(), {"F", "L1", "A1"}),
    # a membership of a group that is no node (written beside the group's delete) gives nothing
    "group_that_is_gone": ([("src", "users", "ghost", "groups"), ("ghost", "groups", "L1", "records", "GROUP"), ("u1", "users", "L2")], (), "u1", {"L2"}, {"L1"}),
}


@pytest.mark.parametrize("rule", list(CASES))
async def test_each_grant_rule_gives_the_same_pages_read_by_kg_keys_and_by_node_ids(pg_db, monkeypatch, reads, rule) -> None:
    grants, deleted, viewer, see, hide = CASES[rule]
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm(*[org if x == ORG_ else x for x in g]) for g in grants], deleted=deleted)
    got = await both(p, org, viewer, reads, monkeypatch)
    assert see <= seen(got) and not (hide & seen(got)), (seen(got), got)


async def test_a_change_kg_has_not_drained_takes_the_read_by_node_id_and_is_seen(pg_db, reads) -> None:
    """A grant kg has not drained sends the pages of its connector to the read by id; a new membership, which can open records of any connector, sends every page."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1"), _perm("tm1", "teams", "A2", "records", "TEAM")])
    with ctx(org):
        await p.batch_create_edges([_perm("u1", "users", "L2")], "permission")
    reads.clear()
    got = await pages(p, org, "u1")
    assert reads == [False, True, False, False, True] and {"L1", "L2"} <= seen(got), reads      # app1, app2, F, then the flat pages: the grant is in app1
    await drain_org(pg_db, org)
    reads.clear()
    assert await pages(p, org, "u1") == got and reads and all(reads)
    with ctx(org):
        await p.batch_create_edges([_perm("u2", "users", "tm1", "teams")], "permission")
    reads.clear()
    assert "A2" in seen(await pages(p, org, "u2")) and reads and not any(reads), reads


async def test_a_viewer_linked_to_a_source_account_node_reads_by_node_id_and_sees_what_the_account_holds(pg_db, reads) -> None:
    """kg keys no SourceAccount, so its grants and its groups' are no kg members: a page of a viewer linked to one reads the grants by id and lists them, inside its connector."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "acct", "connectorId": "app1", "sourceUserId": "s1", "state": "listed", "orgId": org,
                                     "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], "sourceAccounts")
        await p.batch_create_edges([edge("u1", "users", "acct", "sourceAccounts", connectorId="app1")], "authenticatedAs")
        await p.batch_upsert_nodes([{"_key": "ag", "name": "ag", "orgId": org, "connectorId": "app1"}], "groups")      # the account's group only
        await p.batch_create_edges([_perm("acct", "sourceAccounts", "L3"), _perm("acct", "sourceAccounts", "ag", "groups"),
                                    _perm("ag", "groups", "L4", "records", "GROUP"), _perm("acct", "sourceAccounts", "A1")], "permission")
    await drain_org(pg_db, org)
    reads.clear()
    got = await pages(p, org, "u1")
    assert reads == [False, True, False, False, True], reads      # app1, app2, F, then the flat pages: the account is linked in app1
    assert {"L3", "L4"} <= seen(got) and "A1" not in seen(got), got


@pytest.mark.parametrize("drained", [False, True], ids=["pending", "drained"])
async def test_a_grant_revoked_before_the_request_is_not_seen(pg_db, reads, drained) -> None:
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1"), _perm("u1", "users", "L2"), _perm("u1", "users", "A1")])
    with ctx(org):
        await p.batch_delete_edges([{"from_id": "u1", "from_collection": "users", "to_id": k, "to_collection": "records"} for k in ("L1", "A1")], "permission")
    if drained:
        await drain_org(pg_db, org)
    reads.clear()
    got = await pages(p, org, "u1")
    assert "L2" in seen(got) and not ({"L1", "A1"} & seen(got)) and reads and all(r is drained for r in reads), reads


async def test_a_class_whose_literal_id_another_collection_holds_too_is_the_walks_on_both_reads(pg_db, monkeypatch, reads) -> None:
    """F (a folder of app1, k0 and k1 inherit from it; u2 holds it) has the id of a record group of app2 that the viewer holds a grant on. A grant read by id carries no collection, the
    one read by key does: so kg vouches for no class with F as a literal (``kg.read.LITERALS``), and the access check decides k0 and k1 on both reads, by its own rule."""
    import os

    import asyncpg

    from app.services.graph_db.postgres.kg import read as kg_read
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "F", "recordGroups"), _perm("u2", "users", "F"), _perm("u1", "users", "L1")], groups=("F",))      # u2's: F is a literal
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        cls = await con.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'k0'", org)
    finally:
        await con.close()
    verdicts: list[object] = []
    real = kg_read.class_verdicts

    async def spy(*a, **kw) -> dict:
        out = await real(*a, **kw)
        if cls in out:
            verdicts.append(out[cls])
        return out
    monkeypatch.setattr(kg_read, "class_verdicts", spy)
    got = await both(p, org, "u1", reads, monkeypatch)
    assert verdicts and all(v is None for v in verdicts) and "L1" in seen(got), (verdicts, got)


# a connector kg holds current but does not serve (``kg.read.serves``): its keys are not vouched for, so its pages read the grants by node id
NOT_SERVED = {
    "shadow": "mode = 'shadow'",
    "stale_code_epoch": "code_epoch = s.code_epoch - 1",
    "not_verified": "verified_at = NULL",
}


@pytest.mark.parametrize("state", list(NOT_SERVED))
async def test_a_gated_connector_kg_does_not_serve_reads_the_grants_by_id_and_lists_what_the_walk_lists(pg_db, reads, state) -> None:
    """app2 is current in kg but kg does not serve it (in shadow, copied by other code, not verified): its browse and flat pages read its grants by id, app1's from kg, and all
    list what the walk lists. A connector copied by other code is not listed (a browse of it says it is being prepared, by any grant read), so its case is app1's pages."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "F"), _perm("grp1", "groups", "L1", "records", "GROUP"), _perm("u1", "users", "A1"), _perm("sg", "groups", "L5", "records", "GROUP")])
    await _admin(f"UPDATE kg.projection_state s SET {NOT_SERVED[state]} FROM kg.node_keys k WHERE k.org_id = s.org_id AND k.sk = s.app_sk AND s.org_id = $1 AND k.coll = 1 "
                 "AND k.id = 'app2'", org)
    apps = ("app1",) if state == "stale_code_epoch" else ("app1", "app2")
    reads.clear()
    got = await pages(p, org, "u1", apps)
    assert reads == [*(a == "app1" for a in apps), True, *(a == "app1" for a in apps)], reads
    with _switch("0"):
        walk = await pages(p, org, "u1", apps)
    assert got == walk and {"F", "k0", "k1", "L1", "L5"} <= seen(got), got
    assert ("A1" in seen(got)) is (state != "stale_code_epoch"), got


def _on_kg_grants(monkeypatch, then) -> None:
    """Runs ``then(tx)`` in place of the first statement of each kg grant read (:data:`kh_listing.VIEWER_GRANTS`), and the statement after it."""
    real = uow.Tx.fetch

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if "pipeshub:kg.viewer_grants */" in sql:
            await then(self)
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetch", fetch)


@pytest.fixture
def held(monkeypatch) -> list[kh_listing.KhGrants]:
    """The grants each page read, those left for later read too (in the page's snapshot)."""
    taken: list[kh_listing.KhGrants] = []
    real = kh_listing.KhListingMixin._kh_grants

    async def spy(self, *a, **kw) -> kh_listing.KhGrants:
        g = await real(self, *a, **kw)
        taken.append(replace(g, own=await g.later(None)) if g.later else g)
        return g
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_grants", spy)
    return taken


@pytest.mark.parametrize("drained", [False, True], ids=["by_id", "by_kg_key"])
async def test_a_page_reads_the_grants_of_its_connector_alone(pg_db, held, drained) -> None:
    """u1 holds grants in both connectors, directly, through a group and through the source account linked in app1: a page of either reads that one's, whichever read answers."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1"), _perm("sg", "groups", "L5", "records", "GROUP"), _perm("u1", "users", "A1"), _perm("tm1", "teams", "A2", "records", "TEAM")])
    if not drained:      # a grant in each connector
        with ctx(org):
            await p.batch_create_edges([_perm("u1", "users", "L2"), _perm("u2", "users", "A1")], "permission")
    got = await pages(p, org, "u1")
    app1, app2 = (3 - drained), 2
    assert [(g.by_sk, len(g.own)) for g in held] == [(drained, n) for n in (app1, app2, app1, app1, app2)]      # app1, app2, F, then the flat pages
    assert {"L1", "L5", "A1", "A2"} <= seen(got) and ("L2" in seen(got)) is not drained and "L3" not in seen(got), got


@pytest.mark.parametrize("drained", [False, True], ids=["by_id", "by_kg_key"])
async def test_a_connector_whose_record_hangs_under_another_ones_reads_the_grants_of_both(pg_db, held, drained) -> None:
    """X, a record of app1, hangs under app2's M, which hangs under app1's F and opens to who holds a grant on it as well as F. u1 holds both: X's class names M, so a page of app1
    needs the grant on M to list X. u2 holds F alone and does not see it."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "F"), _perm("u2", "users", "F")])
    with ctx(org):
        await p.batch_upsert_nodes([{**_rec("M", "app2"), "accessRule": "PARENT_AND_GRANT", "orgId": org}, {**_rec("X", "app1"), "orgId": org}], "records")
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in (("F", "M"), ("M", "X"))], "nodeRelations")
        await p.batch_create_edges([edge(b, "records", a, "records") for a, b in (("F", "M"), ("M", "X"))], "inheritPermissions")
        await p.batch_create_edges([_perm("u1", "users", "M")], "permission")
    await drain_org(pg_db, org)
    if not drained:
        with ctx(org):
            await p.batch_create_edges([_perm("u2", "users", "L2")], "permission")
    got = await pages(p, org, "u1")
    assert held and all(g.by_sk is drained and len(g.held) == 2 * drained for g in held), held      # by id: the check reads the grant of each node it meets, M's too
    other = await pages(p, org, "u2")
    with _switch("0"):
        assert (got, other) == (await pages(p, org, "u1"), await pages(p, org, "u2"))
    assert "X" in seen(got) and "X" not in seen(other), (got, other)


async def test_a_failed_kg_grant_read_is_the_read_by_ids_and_the_page_is_served(pg_db, monkeypatch, reads) -> None:
    """A statement of kg's grant read fails (here: a division by zero in its place). The page's snapshot is still usable: the grants are read by id, and every page is the one the
    read by id gives."""
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1"), _perm("u1", "users", "A1")])
    real_kg = kh_listing.KhListingMixin._kh_kg_grants

    async def none(*_a, **_kw) -> None:
        return None
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_kg_grants", none)
    by_id = await pages(p, org, "u1")
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_kg_grants", real_kg)

    async def fail(tx: Any) -> None:  # noqa: ANN401
        await tx.fetchval("/* pipeshub:test.fail */ SELECT 1 / 0")
    _on_kg_grants(monkeypatch, fail)
    reads.clear()
    assert await pages(p, org, "u1") == by_id and reads and not any(reads), reads
    assert {"L1", "A1"} <= seen(by_id)


async def test_a_connector_distrusted_while_the_grants_are_read_takes_the_read_by_id(pg_db, monkeypatch, reads) -> None:
    """The process comes to distrust app1 while a page of it reads the viewer's grants from kg: the grants it read are not used; the page reads them by id. app2's go on."""
    from app.services.graph_db.postgres.kg import net
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1")])
    monkeypatch.setattr(net, "DISTRUSTED", {})

    async def distrust(_tx: Any) -> None:  # noqa: ANN401
        net.distrust(org, "app1")
    _on_kg_grants(monkeypatch, distrust)
    reads.clear()
    got = await pages(p, org, "u1")
    assert reads == [False, True, False, False, True] and "L1" in seen(got), (reads, got)


async def test_a_connector_distrusted_while_another_ones_trust_is_read_takes_the_read_by_id(pg_db, monkeypatch, reads) -> None:
    """The trust of app1 is decided without a read (the process holds no distrust of it); app2's needs one (an old distrust of it, since re-verified), and while that read
    runs the process comes to distrust app1: the grants read are not used, the page reads them by id. (Records of each hang under the other's, so a page needs both.)"""
    from app.services.graph_db.postgres.kg import net
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1"), _perm("u1", "users", "A1")])
    await _admin("UPDATE kg.projection_state SET cross_app = true WHERE org_id = $1", org)
    monkeypatch.setattr(net, "DISTRUSTED", {(org, "app2"): "a verification before the last one"})
    real = uow.Tx.fetchrow

    async def fetchrow(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if "pipeshub:kg.net_state */" in sql and args[1:] == ("app2",):
            net.distrust(org, "app1")
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetchrow", fetchrow)
    reads.clear()
    got = await pages(p, org, "u1")
    assert (org, "app2") not in net.DISTRUSTED and (org, "app1") in net.DISTRUSTED      # app2's old distrust cleared, app1's taken
    assert reads and not any(reads) and {"L1", "A1"} <= seen(got), (reads, got)


async def test_a_connector_distrusted_while_its_classes_are_read_admits_no_row_by_class(pg_db, monkeypatch, reads) -> None:
    """The process comes to distrust app1 while a page reads its class verdicts, and those verdicts (a copy that differs from the walk, which is why it is distrusted) open
    every class: the page admits nothing by class, every row is the access check's, so u1 sees L1 (its grant) and no other row of app1."""
    from app.services.graph_db.postgres.kg import net
    from app.services.graph_db.postgres.kg import read as kg_read
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1")])
    monkeypatch.setattr(net, "DISTRUSTED", {})
    asked: list[int] = []

    async def lying(_tx: Any, _org: str, classes: dict, _granted: Any, *, by_sk: bool = False, sorts_off_held: bool = False) -> dict:  # noqa: ANN401
        net.distrust(org, "app1")
        asked.append(len(classes))
        return dict.fromkeys(classes, (True, False))
    monkeypatch.setattr(kg_read, "class_verdicts", lying)
    got = await pages(p, org, "u1", apps=("app1",))
    assert asked and (org, "app1") in net.DISTRUSTED, asked
    assert "L1" in seen(got) and not ({"F", "k0", "k1", "L2", "L3", "L4", "L5"} & seen(got)), got


async def test_the_grant_blocks_a_browse_reads_grow_by_a_fraction_of_a_block_per_grant(pg_db, monkeypatch) -> None:
    """The viewer holds 100, then 1,000 grants in another connector. The grant statements of a browse of app1 (the grants, and the grants read per node by the check): kg's read
    is a range of members per principal, packed many to a block; the read by id read the edge and the graph node of each grant (about 3 blocks a grant: 325 -> 3,054)."""
    real = uow.Tx.fetch
    blocks: list[int] = []
    named = ("pipeshub:graph.access_grants_all */", "pipeshub:kg.viewer_grants */", "pipeshub:graph.access_grants_of */")
    kg_reads: list[str] = []

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if any(n in sql for n in named):
            plan = json.loads(await self._con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args))
            blocks.append(plan[0]["Plan"]["Shared Hit Blocks"] + plan[0]["Plan"]["Shared Read Blocks"])
            if named[1] in sql:
                kg_reads.append(sql)
        return await real(self, sql, *args)
    p = prov(pg_db)
    by_size = {}
    for n in (100, 1000):
        org = new_org()
        await world(p, pg_db, org, [_perm("u1", "users", "L1")])
        with ctx(org):
            await p.batch_upsert_nodes([{**_rec(f"B{i:04d}", "app2"), "orgId": org} for i in range(n)], "records")
            await p.batch_create_edges([_perm("u1", "users", f"B{i:04d}") for i in range(n)], "permission")
        await drain_org(pg_db, org)
        monkeypatch.setattr(uow.Tx, "fetch", fetch)
        blocks.clear()
        kg_reads.clear()
        with ctx(org):
            gate = await p.get_knowledge_hub_access_context_v2(user_key="u1", org_id=org)
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=gate["grantee_ids"], gated_app_ids=gate["gated_app_ids"], granted_ids=None,
                                                               user_key="u1", limit=50, flatten=False, start_id="app1", start_type="app")
        monkeypatch.setattr(uow.Tx, "fetch", real)
        assert [r["id"] for r in page["rows"]] == ["L1"]
        assert kg_reads, n      # the grants were read from kg, and measured
        by_size[n] = sum(blocks)
    assert by_size[1000] - by_size[100] < 900 // 2, by_size      # less than a block for two more grants



@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_the_kg_grant_read_seeks_the_gated_connectors_of_each_principal(pg_db, monkeypatch) -> None:
    """u1 holds 1,000 grants in app3, a connector u1 is not gated into. The kg grant read seeks each principal's grants in the gated connectors only (an index condition on
    principal_sk and app_sk): by the primary key it read every grant of the principal and each one's heap row for its connector, by connector every grant of the connector.
    The test plants the table's shape itself (many principals, each granted in a handful of connectors), so the plan does not depend on rows other tests left behind."""
    from tests.support import plan_gate
    real = uow.Tx.fetch
    plans: list[Any] = []

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if "pipeshub:kg.viewer_grants */" in sql:
            plans.append(json.loads(await self._con.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)))
        return await real(self, sql, *args)
    p, org = prov(pg_db), new_org()
    await world(p, pg_db, org, [_perm("u1", "users", "L1")])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app3", "name": "app3", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{**_rec(f"C{i:04d}", "app3"), "orgId": org} for i in range(1000)], "records")
        await p.batch_create_edges([_perm("u1", "users", f"C{i:04d}") for i in range(1000)], "permission")
    await drain_org(pg_db, org)
    # The shape of a loaded install: 50,000 grants of 500 other principals spread over the organisation's connectors. On a table this test alone filled, a connector's
    # range or a scan would cost no more than the seek. kg keys come from a sequence that starts at 1, so the negative keys are no one u1 is or can see.
    await _admin("INSERT INTO kg.scope_members (org_id, principal_sk, node_sk, gtype, role, app_sk) "
                 "SELECT $1, -p, -(p * 100 + n), 'u', 'reader', a[1 + (p + n) % cardinality(a)] "
                 "FROM (SELECT array_agg(DISTINCT app_sk) a FROM kg.scope_members WHERE org_id = $1 AND app_sk > 0) apps, generate_series(1, 500) p, generate_series(1, 100) n",
                 org)
    try:
        await _admin("ANALYZE kg.scope_members")
        monkeypatch.setattr(uow.Tx, "fetch", fetch)
        with ctx(org):
            gate = await p.get_knowledge_hub_access_context_v2(user_key="u1", org_id=org)
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=gate["grantee_ids"], gated_app_ids=gate["gated_app_ids"],
                                                               granted_ids=None, user_key="u1", limit=50, flatten=False, start_id="app1", start_type="app")
    finally:
        monkeypatch.setattr(uow.Tx, "fetch", real)
        await _admin("DELETE FROM kg.scope_members WHERE org_id = $1 AND principal_sk < 0", org)
    assert [r["id"] for r in page["rows"]] == ["L1"] and plans
    scans = plan_gate.scans(plans[0], "scope_members")
    unkeyed = plan_gate.unkeyed(plans[0], "scope_members", r"principal_sk = .*app_sk = ")
    assert scans and not unkeyed, unkeyed
    assert not [s.get("Filter") for s in scans if "app_sk = ANY" in s.get("Filter", "")]      # no grant of another connector read, then dropped
    # nor is a seek spent on what the user is in another connector alone
    assert all(re.search(r"app_sk = ANY", f"{s.get('Index Cond', '')} {s.get('Filter', '')}") for s in plan_gate.scans(plans[0], "principal_closure"))
