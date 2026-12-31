"""The placement marks of grants (``kg.grant_marks``) and the chain-tops a browse finds from them.

The marks follow every change their rows read (a grant on the parent added and removed, the parent's rule, deletion and connector, a move, a second group), in the unit that
makes it; a mark its rows no longer give fails the verify; an older copy is filled in place. A browse that takes the viewer's grants from the marks lists, on every node and
for every viewer, the same rows and arrows as one that hands the walk every grant (the walk's own input), and hands the walk only the grants that can be chain-tops."""
from __future__ import annotations

import json
import os
from typing import Any

import pytest

from app.services.graph_db.postgres import kh_browse, kh_listing
from app.services.graph_db.postgres.kg import backfill as bf
from app.services.graph_db.postgres.kg import drainer, grant_marks, net, stamp
from app.services.graph_db.postgres.kg import hierarchy as kg_hierarchy
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.kg.model import CODE_COLL, CODE_EPOCH
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.kg.verify import verify_app
from tests.support import plan_gate

from .pg_support import new_org
from .test_kg_derivation import ctx, edge
from .test_kg_first_drain import RESTORE as DRAIN_RESTORE
from .test_kg_first_drain import _not_seeks, no_stats  # noqa: F401  (no_stats: the fixture)
from .test_kg_first_drain import _world as _drain_world
from .test_kg_read import _admin, flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
FOLDER = "application/vnd.folder"
VIEWERS = ("u1", "u2", "u3")


def _rec(org: str, key: str, *, folder: bool = False, **extra: Any) -> dict:  # noqa: ANN401
    return {"_key": key, "recordName": key, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "externalRecordId": f"x-{key}",
            "mimeType": FOLDER if folder else "text/plain", **extra}


async def _world(p, db, org: str) -> None:
    """app1 (a drive) with groups g1 (open to team1) and g2 (closed); in g1 folder f1 with a, b; in g2 folder f2 with c, d and folder f3 with e. u1 and u2 are in team1.
    u1 holds f2 and c (a folder shared whole), e (a file shared alone) and a (inside g1, which u1 may open anyway); u2 holds c alone; u3 holds g2's d and the group g2."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org} for g in ("g1", "g2")], "recordGroups")
        await p.batch_upsert_nodes([_rec(org, "f1", folder=True), _rec(org, "f2", folder=True), _rec(org, "f3", folder=True),
                                    *(_rec(org, k) for k in "abcde")], "records")
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com"} for u in VIEWERS], "users")
        await p.batch_upsert_nodes([{"_key": "team1", "orgId": org}], "teams")
        await p.batch_create_edges([edge("app1", "apps", "g1", "recordGroups", relationshipType="PARENT_CHILD"),
                                    edge("app1", "apps", "g2", "recordGroups", relationshipType="PARENT_CHILD"),
                                    edge("g1", "recordGroups", "f1", "records", relationshipType="PARENT_CHILD"),
                                    edge("g2", "recordGroups", "f2", "records", relationshipType="PARENT_CHILD"),
                                    edge("g2", "recordGroups", "f3", "records", relationshipType="PARENT_CHILD"),
                                    *(edge(f, "records", k, "records", relationshipType="PARENT_CHILD") for f, k in (("f1", "a"), ("f1", "b"), ("f2", "c"), ("f2", "d"), ("f3", "e")))],
                                   "nodeRelations")
        await p.batch_create_edges([*(edge(k, "records", "g1" if k in ("f1", "a", "b") else "g2", "recordGroups") for k in ("f1", "f2", "f3", *"abcde")),
                                    *(edge(g, "recordGroups", "app1", "apps") for g in ("g1", "g2")),
                                    *(edge(u, "users", org, "organizations") for u in VIEWERS)], "belongsTo")
        await p.batch_create_edges([*(edge(k, "records", f, "records") for f, k in (("f1", "a"), ("f1", "b"), ("f2", "c"), ("f2", "d"), ("f3", "e")))], "inheritPermissions")
        await p.batch_create_edges([edge("u1", "users", "team1", "teams", type="USER"), edge("u2", "users", "team1", "teams", type="USER"),
                                    edge("team1", "teams", "g1", "recordGroups", type="TEAM", role="READER"),
                                    *(edge("u1", "users", k, "records", type="USER", role="READER") for k in ("f2", "c", "e", "a")),
                                    edge("u2", "users", "c", "records", type="USER", role="READER"),
                                    edge("u3", "users", "d", "records", type="USER", role="READER"),
                                    edge("u3", "users", "g2", "recordGroups", type="USER", role="READER")], "permission")
        await p.batch_create_edges([edge(u, "users", "app1", "apps") for u in VIEWERS], "userAppRelation")
    assert (await flip(db, org))[0] == 1


async def _rows(db, org: str) -> dict[tuple[str, str], tuple[bool, str | None, str | None, bool, str | None, str | None]]:
    """Every grant of app1 by (principal, node) id: its marks (parent_held, node_group, node_parent) and what its rows give."""
    async def go(tx) -> dict:
        ids = {r["sk"]: r["id"] for r in await tx.fetch("SELECT sk, id FROM kg.node_keys WHERE org_id = $1", org)}
        app = await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        rows = await tx.fetch(grant_marks.BY_APP, org, app, 0, 0, "", 10_000)
        return {(ids[r["principal_sk"]], ids[r["node_sk"]]): (r["parent_held"], ids.get(r["node_group"]), ids.get(r["node_parent"]), r["want_held"], ids.get(r["want_group"]),
                                                             ids.get(r["want_parent"])) for r in rows}
    with ctx(org):
        return await db.run(go)


async def _marks(db, org: str) -> dict[tuple[str, str], tuple[bool, str | None]]:
    """parent_held and node_group of every grant (``_parents``: node_parent), each what its rows give."""
    rows = await _rows(db, org)
    assert [k for k, v in rows.items() if v[:3] != v[3:]] == [], "every mark is what its rows give"
    return {k: v[:2] for k, v in rows.items()}


async def _parents(db, org: str) -> dict[tuple[str, str], str | None]:
    rows = await _rows(db, org)
    assert [k for k, v in rows.items() if v[:3] != v[3:]] == [], "every mark is what its rows give"
    return {k: v[2] for k, v in rows.items()}


async def _flag(org: str, key: str, deleted: str) -> None:
    """The record's isDeleted, as a connector's soft delete writes it (the provider's upsert leaves the flag to the delete paths)."""
    await _admin(f"UPDATE graph.nodes SET doc = doc || '{{\"isDeleted\": {deleted}}}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = $2", org, key)


async def _change(p, db, org: str, fn) -> None:
    with ctx(org):
        await fn()
    await drain_org(db, org)


async def test_marks_follow_every_change_their_rows_read(pg_provider, pg_db) -> None:
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    m = await _marks(pg_db, org)
    assert m[("u1", "c")] == (True, "g2")              # u1 holds c's folder f2 (OPEN, live): c is no chain-top of theirs
    assert m[("u2", "c")] == (False, "g2") and m[("u1", "e")] == (False, "g2") and m[("u1", "f2")] == (False, "g2") and m[("u1", "a")] == (False, "g1")
    assert m[("u3", "g2")] == (False, None)            # a group: no group of its own to leave it out by
    par = await _parents(pg_db, org)
    assert par[("u1", "c")] == "f2" and par[("u1", "e")] == "f3" and par[("u1", "f2")] == "g2" and par[("u3", "g2")] is None      # a group's grant reads its rows

    await _change(p, pg_db, org, lambda: p.batch_delete_edges([edge("u1", "users", "f2", "records", type="USER")], "permission"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (False, "g2")      # the parent's grant went: c may be a chain-top again
    await _change(p, pg_db, org, lambda: p.batch_create_edges([edge("u1", "users", "f2", "records", type="USER", role="READER")], "permission"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "c", accessRule="RESTRICTED")], "records"))
    assert (await _parents(pg_db, org))[("u2", "c")] is None             # a record that is not OPEN is no chain-top: its rows say so
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "c", accessRule="OPEN")], "records"))
    assert (await _parents(pg_db, org))[("u2", "c")] == "f2"
    await _change(p, pg_db, org, lambda: _flag(org, "c", "true"))
    assert (await _parents(pg_db, org))[("u2", "c")] is None             # nor is a deleted one
    await _change(p, pg_db, org, lambda: _flag(org, "c", "false"))
    assert (await _parents(pg_db, org))[("u2", "c")] == "f2"
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "f2", folder=True, accessRule="RESTRICTED")], "records"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (False, "g2")      # a parent its grant alone does not open
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "f2", folder=True, accessRule="OPEN")], "records"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")
    await _change(p, pg_db, org, lambda: _flag(org, "f2", "true"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (False, "g2")      # a deleted parent opens nothing
    await _change(p, pg_db, org, lambda: _flag(org, "f2", "false"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "f2", folder=True, connectorId="app2")], "records"))
    assert (await _marks(pg_db, org)).get(("u1", "c"), (False, None))[0] is False      # a parent of another connector
    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([_rec(org, "f2", folder=True)], "records"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")

    async def move() -> None:      # c leaves its folder for g2's top
        await p.batch_delete_edges([edge("f2", "records", "c", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("g2", "recordGroups", "c", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
    await _change(p, pg_db, org, move)
    assert (await _marks(pg_db, org))[("u1", "c")] == (False, "g2")
    assert (await _parents(pg_db, org))[("u2", "c")] == "g2"             # its parent moved with it
    await _change(p, pg_db, org, lambda: p.batch_create_edges([edge("f2", "records", "c", "records", relationshipType="ATTACHMENT")], "nodeRelations"))
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")       # a second hierarchy parent (a link) that the same principal holds
    assert (await _parents(pg_db, org))[("u2", "c")] is None             # two hierarchy parents: the browse reads its rows
    await _change(p, pg_db, org, lambda: p.batch_create_edges([edge("c", "records", "g1", "recordGroups")], "belongsTo"))
    assert (await _marks(pg_db, org))[("u2", "c")] == (False, None)      # in two groups: no one group to leave it out by
    with ctx(org):
        assert (await p._q(lambda tx: verify_app(tx, org, "app1"), None)).ok


@pytest.mark.parametrize("edges_too", [True, False])
async def test_a_parent_removed_from_the_graph_clears_the_mark_of_its_childs_grants(pg_provider, pg_db, edges_too) -> None:
    """The node of c's folder f2 goes from the graph, with its relations or without them (a relation left behind): c's row is re-derived in the same unit (a relation's delete
    names its child, and a node that went names the children its relations still reach), so the grant on c is marked from what kg holds after the unit, f2's row gone."""
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    assert (await _marks(pg_db, org))[("u1", "c")] == (True, "g2")
    if edges_too:
        await _change(p, pg_db, org, lambda: p.delete_nodes(["f2"], "records"))
    else:
        await _admin("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = 'f2'", org)
        await drain_org(pg_db, org)
    assert (await _marks(pg_db, org))[("u1", "c")] == (False, "g2")


async def test_a_mark_its_rows_no_longer_give_fails_the_verify_and_one_not_written_yet_does_not(pg_provider, pg_db) -> None:
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    keys = "SELECT sk FROM kg.node_keys WHERE org_id = $1 AND id = $2"
    await _admin(f"UPDATE kg.scope_members SET parent_held = false WHERE org_id = $1 AND node_sk = ({keys.replace('$2', chr(39) + 'c' + chr(39))})", org)
    with ctx(org):
        assert (await p._q(lambda tx: verify_app(tx, org, "app1"), None)).ok      # late: it leaves nothing out
    await _admin(f"UPDATE kg.scope_members SET parent_held = true WHERE org_id = $1 AND node_sk = ({keys.replace('$2', chr(39) + 'e' + chr(39))})", org)
    with ctx(org):
        res = await p._q(lambda tx: verify_app(tx, org, "app1"), None)
    assert not res.ok and any(c.startswith("m|") for c in res.changed)
    await _admin(f"UPDATE kg.scope_members SET parent_held = false, node_group = ({keys.replace('$2', chr(39) + 'g1' + chr(39))}) WHERE org_id = $1 AND node_sk = ({keys.replace('$2', chr(39) + 'e' + chr(39))})", org)
    with ctx(org):
        res = await p._q(lambda tx: verify_app(tx, org, "app1"), None)
    assert not res.ok and any(c.startswith("m|") for c in res.changed)      # a group the node is not in
    await _admin(f"UPDATE kg.scope_members SET node_group = ({keys.replace('$2', chr(39) + 'g2' + chr(39))}), node_parent = NULL WHERE org_id = $1 AND node_sk = ({keys.replace('$2', chr(39) + 'e' + chr(39))})", org)
    with ctx(org):
        assert (await p._q(lambda tx: verify_app(tx, org, "app1"), None)).ok      # node_parent not written yet: the browse reads the rows
    await _admin(f"UPDATE kg.scope_members SET node_parent = ({keys.replace('$2', chr(39) + 'f2' + chr(39))}) WHERE org_id = $1 AND node_sk = ({keys.replace('$2', chr(39) + 'e' + chr(39))})", org)
    with ctx(org):
        res = await p._q(lambda tx: verify_app(tx, org, "app1"), None)
    assert not res.ok and any(c.startswith("m|") for c in res.changed)      # a parent the node does not have


async def test_an_older_copy_is_filled_in_place_and_served_again(pg_provider, pg_db) -> None:
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    want = await _marks(pg_db, org)
    await _admin("UPDATE kg.scope_members SET parent_held = false, node_group = NULL, node_parent = NULL WHERE org_id = $1", org)
    await _admin(f"UPDATE kg.projection_state SET code_epoch = {bf.MARKS_FROM} WHERE org_id = $1", org)
    mode, more = await bf.fill_grant_marks(pg_db, org, "app1", page=2)
    assert (mode, more) == ("enforce", None)
    assert await _marks(pg_db, org) == want

    async def epoch(tx) -> int:
        return await tx.fetchval("SELECT s.code_epoch FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.id = 'app1'", org)
    with ctx(org):
        assert await pg_db.run(epoch) == bf.LISTING_FROM          # the knowledge-base listing's fill takes it on from there (test_kg_kb_root)


async def test_a_copy_of_epoch_12_has_its_parents_filled_in_place_and_is_served_again(pg_provider, pg_db) -> None:
    """kg_0027: a copy finished by epoch 12 code holds node_parent NULL on every grant (what reads the node's rows); the bootstrap fills it from kg's rows and relabels it."""
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    want = await _parents(pg_db, org)
    assert any(want.values())
    await _admin("UPDATE kg.scope_members SET node_parent = NULL WHERE org_id = $1", org)
    await _admin(f"UPDATE kg.projection_state SET code_epoch = {bf.PARENTS_FROM} WHERE org_id = $1", org)
    assert await bf.fill_grant_marks(pg_db, org, "app1") == (None, None)      # not a copy of epoch 10: the earlier fill leaves it alone
    assert await bf.fill_grant_parents(pg_db, org, "app1", page=2) == ("enforce", None)
    assert await _parents(pg_db, org) == want

    async def epoch(tx) -> int:
        return await tx.fetchval("SELECT s.code_epoch FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.id = 'app1'", org)
    with ctx(org):
        assert await pg_db.run(epoch) == CODE_EPOCH


def _shown(page: dict[str, Any]) -> tuple:
    """What a page shows: each row's id and arrow, and its counts."""
    return (sorted((r["id"], r["hasChildren"]) for r in page["rows"]), page.get("total"), page.get("totalCapped"), page.get("nRecord"), page.get("nFolder"), page.get("nGroup"))


async def _pages(p, org: str, user: str) -> dict[str, Any]:
    """Every browse of the viewer (the App, each group, each folder, the flat listing) with each row's id and arrow, and its counts."""
    with ctx(org):
        acc = await p.get_knowledge_hub_access_v3(user, org)
        kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"], "user_key": user}
        out = {}
        for start, typ in (("app1", "app"), ("g1", "recordGroup"), ("g2", "recordGroup"), ("f1", "record"), ("f2", "record"), ("f3", "record")):
            for side in (False, True):
                page = await p.get_knowledge_hub_connector_page_v3("app1" if typ == "app" else "", org, limit=50, flatten=False, start_id=start, start_type=typ,
                                                                   filters={"only_containers": True} if side else {}, **kw)
                out[f"{start} {side}"] = _shown(page)
        out["flat"] = _shown(await p.get_knowledge_hub_connector_page_v3("app1", org, limit=50, **kw))
    return out


async def test_a_browse_from_the_marked_grants_lists_what_one_from_every_grant_lists(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)
    given: list[list[str]] = []
    real = p._kh_root_tops

    async def spy(org_, org_id, app_id, top, groups, access, transaction, **kw) -> list:
        given.append(await top.ids(groups))
        return await real(org_, org_id, app_id, top, groups, access, transaction, **kw)
    monkeypatch.setattr(p, "_kh_root_tops", spy)
    marked = {u: await _pages(p, org, u) for u in VIEWERS}
    at_root = given[0]
    real_top = kh_listing.KhListingMixin._kh_top_grants

    async def every(self, org_, app_id, user_key, granted, transaction) -> kh_listing.TopGrants:
        return kh_listing.TopGrants(granted, None, {}, None)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_top_grants", every)
    assert {u: await _pages(p, org, u) for u in VIEWERS} == marked
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_top_grants", real_top)
    # u1's root: a (in g1, which u1 may open) and c (its folder f2 is u1's) are not read; f2 and e are, and are listed there (g1, team1's, is a group: read by its key alone)
    assert at_root == ["e", "f2"]
    assert ("e", False) in marked["u1"]["app1 False"][0] and ("f2", True) in marked["u1"]["app1 False"][0]
    assert not any(i in ("a", "c") for i, _ in marked["u1"]["app1 False"][0])
    assert marked["u1"]["app1 False"][1] == len(marked["u1"]["app1 False"][0])      # the total counts the chain-tops listed


async def _root_world(p, db, org: str) -> None:
    """The cases the root's chain-top read decides from the marks or from the rows: in g2 (closed) folders f2 and f4 and a folder fh of gh (a group that hides its children);
    u1 holds, each alone: e and n in f2 (n of no group), c in f2 and linked from f4 (two parents), w in f2 and also in g1 (open to team1, u1's), x right under the App, z
    under ga (a group that carries access only), h in fh, gone (deleted) and shut (RESTRICTED) in f2, and a in f1 of g1. u2 holds the group g2 and e; u3 the folder f2, the group
    ga and y in it (of no group, so its hierarchy parent ga must not be taken for one)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "g1", "connectorId": "app1", "orgId": org}, {"_key": "g2", "groupName": "g2", "connectorId": "app1", "orgId": org},
                                    {"_key": "gh", "groupName": "gh", "connectorId": "app1", "orgId": org, "hideChildren": True},
                                    {"_key": "ga", "groupName": "ga", "connectorId": "app1", "orgId": org, "accessOnly": True}], "recordGroups")
        await p.batch_upsert_nodes([*(_rec(org, f, folder=True) for f in ("f1", "f2", "f4", "fh")), *(_rec(org, k) for k in ("a", "c", "e", "n", "w", "x", "y", "z", "h")),
                                    _rec(org, "gone"), _rec(org, "shut", accessRule="RESTRICTED")], "records")
        tree = [("app1", "apps", "g1", "recordGroups"), ("app1", "apps", "g2", "recordGroups"), ("app1", "apps", "gh", "recordGroups"), ("app1", "apps", "x", "records"),
                ("g1", "recordGroups", "f1", "records"), ("g2", "recordGroups", "f2", "records"), ("g2", "recordGroups", "f4", "records"), ("gh", "recordGroups", "fh", "records"),
                ("ga", "recordGroups", "z", "records"), ("ga", "recordGroups", "y", "records"), ("f1", "records", "a", "records"), ("fh", "records", "h", "records"),
                *(("f2", "records", k, "records") for k in ("c", "e", "n", "w", "gone", "shut"))]
        await p.batch_create_edges([*(edge(*t, relationshipType="PARENT_CHILD") for t in tree), edge("f4", "records", "c", "records", relationshipType="ATTACHMENT")], "nodeRelations")
        groups = {"f1": "g1", "a": "g1", "fh": "gh", "h": "gh", **dict.fromkeys(("f2", "f4", "c", "e", "w", "x", "z", "gone", "shut"), "g2")}
        await p.batch_create_edges([*(edge(k, "records", g, "recordGroups") for k, g in groups.items()), edge("w", "records", "g1", "recordGroups"),
                                    *(edge(g, "recordGroups", "app1", "apps") for g in ("g1", "g2", "gh", "ga")), *(edge(u, "users", org, "organizations") for u in VIEWERS)],
                                   "belongsTo")
        await p.batch_upsert_nodes([{"_key": u, "orgId": org, "email": f"{u}@example.com"} for u in VIEWERS], "users")
        await p.batch_upsert_nodes([{"_key": "team1", "orgId": org}], "teams")
        await p.batch_create_edges([edge("u1", "users", "team1", "teams", type="USER"), edge("team1", "teams", "g1", "recordGroups", type="TEAM", role="READER"),
                                    *(edge("u1", "users", k, "records", type="USER", role="READER") for k in ("a", "c", "e", "n", "w", "x", "z", "h", "gone", "shut")),
                                    edge("u2", "users", "g2", "recordGroups", type="USER", role="READER"), edge("u2", "users", "e", "records", type="USER", role="READER"),
                                    edge("u3", "users", "f2", "records", type="USER", role="READER"), edge("u3", "users", "ga", "recordGroups", type="USER", role="READER"),
                                    edge("u3", "users", "y", "records", type="USER", role="READER")], "permission")
        await p.batch_create_edges([edge(u, "users", "app1", "apps") for u in VIEWERS], "userAppRelation")
    assert (await flip(db, org))[0] == 1
    await _change(p, db, org, lambda: _flag(org, "gone", "true"))


async def _roots(p, org: str, user: str) -> dict[str, Any]:
    """The viewer's root and its sidebar, each row's id and arrow, and its counts."""
    with ctx(org):
        acc = await p.get_knowledge_hub_access_v3(user, org)
        kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"], "user_key": user}
        return {side: _shown(await p.get_knowledge_hub_connector_page_v3("app1", org, limit=50, flatten=False, start_id="app1", start_type="app",
                                                                         filters={"only_containers": True} if side else {}, **kw)) for side in (False, True)}


async def test_the_root_read_from_the_marks_and_the_rows_lists_what_the_walk_lists(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """The root's chain-tops from the grants' marks (node_parent set), from the rows (the marks cleared) and from the walk over every grant are the same, row for row, with
    the same arrows and counts, for every viewer; and the marks are what lets most of them skip the rows."""
    p, org = pg_provider, new_org()
    await _root_world(p, pg_db, org)
    par = await _parents(pg_db, org)
    assert par[("u1", "e")] == "f2" and par[("u1", "z")] == "ga" and par[("u1", "x")] == "app1"
    assert par[("u1", "c")] is None and par[("u1", "w")] is None and par[("u1", "n")] is None and par[("u1", "gone")] is None and par[("u1", "shut")] is None
    marked = {u: await _roots(p, org, u) for u in VIEWERS}
    # u1: e, z (its parent carries access only), c (neither parent open) and n (of no group) at the root; not a (g1 opens), w (in g1 too), x (the App's own child, listed
    # as one), h (hidden), gone or shut; and g1 by the walk from the App
    assert sorted(i for i, _ in marked["u1"][False][0]) == ["c", "e", "g1", "n", "x", "z"]
    assert sorted(i for i, _ in marked["u2"][False][0]) == ["g2"] and sorted(i for i, _ in marked["u3"][False][0]) == ["f2", "y"]
    await _admin("UPDATE kg.scope_members SET node_parent = NULL WHERE org_id = $1", org)
    assert {u: await _roots(p, org, u) for u in VIEWERS} == marked
    await drain_org(pg_db, org)

    async def every(self, org_, app_id, user_key, granted, transaction) -> kh_listing.TopGrants:
        return kh_listing.TopGrants(granted, None, {}, None)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_top_grants", every)
    assert {u: await _roots(p, org, u) for u in VIEWERS} == marked


STARTS = (("app1", "app"), ("g1", "recordGroup"), ("g2", "recordGroup"), ("f2", "folder"))


async def _beside(p, org: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """``listed(user, how, start)``: the ids the viewer's browse of ``start`` lists (``+``: its arrow is on), asked as the listing asks (no grants handed in, so a connector kg does
    not serve reads them itself). Every browse and sidebar of :data:`STARTS`, held whole, in windows, and in windows whose undecided children one read of every child finds, is what one is
    that reads every grant of the graph and asks the check about every row, and takes the grants as ``how`` says. ``way(user)``: how a browse of the App takes them: ``kg`` decides all but
    what the waiting changes can have outdated, ``marks``: the check decides every row and kg gives the grants, ``every``, or None: kg serves the connector."""
    taken: set[str | None] = set()
    real, waits, by_index = kh_listing.KhListingMixin._kh_top_grants, drainer.only_waits, kh_browse._probed

    async def top(self, *a) -> kh_listing.TopGrants:
        got = await real(self, *a)
        taken.add("kg" if got.granted.stale is not None else None if not got.waits else "every" if got.by_group is None else "marks")
        return got

    async def never(*_a) -> bool:
        return False
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_top_grants", top)

    async def page(user: str, start: str, typ: str, *, side: bool) -> tuple:
        gate = await p.get_knowledge_hub_access_context_v2(user_key=user, org_id=org)
        return _shown(await p.get_knowledge_hub_connector_page_v3("app1" if typ == "app" else "", org, start_id=start, start_type=typ, grantee_ids=gate["grantee_ids"],
                                                                  gated_app_ids=gate["gated_app_ids"], granted_ids=None, user_key=user, limit=50, flatten=False,
                                                                  filters={"only_containers": True} if side else {}))

    async def pages(user: str) -> dict[tuple, Any]:
        out = {}
        for how, most, probed in (("held", 5_000, by_index), ("windows", 1, by_index), ("every child", 1, lambda _sets: False)):
            monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", most)
            monkeypatch.setattr(kh_browse, "_probed", probed)
            for start, typ in STARTS:
                for side in (False, True) if how != "every child" else (False,):
                    out[start, side, how] = await page(user, start, typ, side=side)
        return out

    async def listed(user: str, how: str | None, start: str = "app1") -> list[str]:
        with ctx(org):
            taken.clear()
            got = await pages(user)
            assert taken == {how}
            monkeypatch.setattr(drainer, "only_waits", never)
            assert await pages(user) == got
            monkeypatch.setattr(drainer, "only_waits", waits)
        rows, total, *_ = got[start, False, "held"]
        assert got[start, False, "windows"] == got[start, False, "every child"] == got[start, False, "held"] and total == len(rows)
        return [i + "+" * on for i, on in rows]

    async def way(user: str) -> str | None:
        taken.clear()
        with ctx(org):
            await page(user, "app1", "app", side=False)
        return taken.pop()
    return listed, way


async def test_a_page_beside_waiting_changes_asks_the_graph_about_what_they_can_have_outdated_and_kg_about_the_rest(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """While changes of a connector's records wait to be copied (a sync), its pages list what pages do that read every grant from the graph and ask the check about every row. When a
    change names a group, kg still gives the grants, but those on the named nodes; they read every grant when the changes are too many or not the connector's own, when a demotion of the
    copy waits, and when the viewer may no longer open a node that marks of theirs lean on."""
    p, org = pg_provider, new_org()
    await _root_world(p, pg_db, org)
    r = {"type": "USER", "role": "READER"}

    async def more() -> None:      # in g2, which is closed to u1, the group gn, which is not; m, shared with u1 alone; and another connector of theirs, app2
        await p.batch_upsert_nodes([{"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_create_edges([edge("u1", "users", "app2", "apps")], "userAppRelation")
        await p.batch_upsert_nodes([_rec(org, "m")], "records")
        await p.batch_upsert_nodes([{"_key": "gn", "groupName": "gn", "connectorId": "app1", "orgId": org}], "recordGroups")
        await p.batch_create_edges([edge("g2", "recordGroups", "gn", "recordGroups", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("gn", "recordGroups", "g2", "recordGroups")], "belongsTo")
        await p.batch_create_edges([edge("u3", "users", "c", "records", **r), edge("u3", "users", "g1", "recordGroups", **r), edge("u1", "users", "gn", "recordGroups", **r),
                                    edge("u1", "users", "m", "records", **r)], "permission")
    await _change(p, pg_db, org, more)
    listed, way = await _beside(p, org, monkeypatch)
    assert [await listed(u, None) for u in VIEWERS] == [["c", "e", "g1+", "gn", "m", "n", "x", "z"], ["g2+"], ["f2+", "g1", "y"]]
    with ctx(org):
        # a file moved to a group that is open to u1 (its place is kg's to tell: listed where it was until it is copied), a grant taken away, one given, a file deleted, and one
        # that is another connector's now
        await p.batch_delete_edges([edge("f2", "records", "e", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("g1", "recordGroups", "e", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_delete_edges([edge("u1", "users", "z", "records", **r)], "permission")
        await p.batch_create_edges([edge("u3", "users", "z", "records", **r)], "permission")
        await _flag(org, "n", "true")
        await p.batch_upsert_nodes([_rec(org, "m", connectorId="app2")], "records")
    assert [await listed(u, "kg") for u in VIEWERS] == [["c", "e", "g1+", "gn", "x"], ["g2+"], ["f2+", "g1", "y", "z"]]
    with ctx(org):      # the rule that kept a file of u1's off the root goes: where it is listed is the walk's to say, which reads the rule from the graph
        await p.batch_upsert_nodes([_rec(org, "shut", accessRule="OPEN")], "records")
    assert [await listed("u1", "marks"), await listed("u2", "kg")] == [["c", "e", "g1+", "gn", "shut", "x"], ["g2+"]]
    with ctx(org):
        await p.batch_create_edges([edge("u2", "users", "g1", "recordGroups", **r)], "permission")
    assert [await listed(u, "marks") for u in VIEWERS] == [["c", "e", "g1+", "gn", "shut", "x"], ["g1", "g2+"], ["f2+", "g1", "y", "z"]]
    with ctx(org):      # the folder's own grant goes: what it covered of u3's can be a chain-top now, which no mark tells
        await p.batch_delete_edges([edge("u3", "users", "f2", "records", **r)], "permission")
    assert [await listed("u3", "every"), await listed("u1", "marks")] == [["c", "g1", "y", "z"], ["c", "e", "g1+", "gn", "shut", "x"]]
    await drain_org(pg_db, org)
    assert [await listed("u3", None), await listed("u1", None)] == [["c", "g1", "y", "z"], ["c", "g1+", "gn", "shut", "x"]]
    with ctx(org):      # one node, three changes: more than the two it reads
        for i in range(3):
            await p.batch_upsert_nodes([_rec(org, "x", recordName=f"x {i}")], "records")
    monkeypatch.setattr(kh_listing, "WAITING_MAX", 2)
    assert await way("u1") == "every"
    monkeypatch.setattr(kh_listing, "WAITING_MAX", 100)
    assert await way("u1") == "kg"
    for app, end in (("app1", net.MARKER), ("app9", "3:x")):      # a demotion of the copy; a change of a connector kg has never seen, which may link anything
        await _admin("INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, $2, ARRAY[$3]::text[])", org, app, end)
        assert await way("u1") == "every", app
        await _admin("DELETE FROM kg.graph_changes WHERE org_id = $1 AND app_id = $2 AND ends @> ARRAY[$3]::text[]", org, app, end)
        assert await way("u1") == "kg", app
    crosses = "UPDATE kg.projection_state SET cross_app = $2 WHERE org_id = $1 AND app_sk = (SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1')"
    for cross, want in ((True, "every"), (False, "kg")):      # its records hang under another connector's, whose grants it reads too
        await _admin(crosses, org, cross)
        assert await way("u1") == want
    with ctx(org):
        await p.batch_create_edges([edge("u2", "users", "team1", "teams", type="USER")], "permission")
    assert await way("u2") == "every"


async def test_beside_waiting_changes_the_graph_says_what_opens_above_a_granted_file(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Where a granted file is listed turns on whether the viewer may open its parents: the check says so of a parent that waiting changes can have outdated, not the parent's class. Every
    grant is read for a viewer who may no longer open a changed folder that marks of theirs lean on, and for one linked to a source account, whose grants kg does not keep. A change of
    the App itself leaves every row to the check, and a connector that lists no granted files at its root (a collection) lists none of the changed ones either."""
    p, org = pg_provider, new_org()
    await _root_world(p, pg_db, org)
    listed, _ = await _beside(p, org, monkeypatch)
    assert [await listed(u, None) for u in VIEWERS] == [["c", "e", "g1+", "n", "x", "z"], ["g2+"], ["f2", "y"]]
    with ctx(org):      # f2 comes to hang under g1 too, which opens it to u1: what they hold in it is listed there, and no longer at the root
        await p.batch_create_edges([edge("g1", "recordGroups", "f2", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        for coll in ("belongsTo", "inheritPermissions"):
            await p.batch_create_edges([edge("f2", "records", "g1", "recordGroups")], coll)
    assert [await listed(u, "kg") for u in VIEWERS] == [["g1+", "x", "z"], ["g2+"], ["f2", "y"]]
    with ctx(org):
        await p.batch_delete_edges([edge("u3", "users", "f2", "records", type="USER")], "permission")
    assert [await listed("u3", "every"), await listed("u1", "kg")] == [["y"], ["g1+", "x", "z"]]
    await drain_org(pg_db, org)
    app = {"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}
    with ctx(org):
        await p.batch_upsert_nodes([{**app, "name": "The drive"}], "apps")
    assert await listed("u1", "marks") == ["g1+", "x", "z"]

    await _change(p, pg_db, org, lambda: p.batch_upsert_nodes([{**app, "type": "KB"}], "apps"))
    with ctx(org):      # y, u3's, in ga, which it does not list
        await p.batch_upsert_nodes([_rec(org, "y", recordName="y 2")], "records")
    assert [await listed(u, "kg") for u in ("u1", "u3")] == [["g1+", "g2+", "gh", "x"]] * 2

    async def link() -> None:
        await p.batch_upsert_nodes([{"_key": "acct", "orgId": org, "connectorId": "app1", "email": "u3@example.com"}], "sourceAccounts")
        await p.batch_create_edges([edge("u3", "users", "acct", "sourceAccounts", connectorId="app1")], "authenticatedAs")
        await p.batch_create_edges([edge("acct", "sourceAccounts", "f2", "records", type="USER", role="READER")], "permission")
    await _change(p, pg_db, org, link)
    with ctx(org):
        await p.batch_upsert_nodes([_rec(org, "n", recordName="n 3")], "records")
    assert [await listed("u3", "every", "f2"), await listed("u1", "kg")] == [["c", "e", "n", "shut", "w"], ["g1+", "g2+", "gh", "x"]]


async def test_what_waiting_changes_can_have_outdated_is_what_their_copy_restamps(pg_provider, pg_db) -> None:
    """The rows a page asks the check about beside waiting changes (``WAITING_BELOW``) are, for every node, the ones a change of it restamps (``stamp.affected``): those below it by their one
    parent (a file, and one that is only attached), by another parent, and by a group they are in, that of a group which itself hangs below a record among them."""
    p, org = pg_provider, new_org()
    await _root_world(p, pg_db, org)

    async def deeper() -> None:
        await p.batch_upsert_nodes([{"_key": "gs", "groupName": "gs", "connectorId": "app1", "orgId": org}], "recordGroups")
        await p.batch_upsert_nodes([_rec(org, "t"), _rec(org, "m")], "records")
        await p.batch_create_edges([edge("e", "records", "t", "records", relationshipType="ATTACHMENT"), edge("f4", "records", "gs", "recordGroups", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_create_edges([edge("t", "records", "g2", "recordGroups"), edge("m", "records", "gs", "recordGroups")], "belongsTo")
    await _change(p, pg_db, org, deeper)

    async def go(tx) -> dict[str, tuple[set[str], set[str]]]:
        rows = {r["sk"]: (CODE_COLL[r["coll"]], r["id"]) for r in await tx.fetch("SELECT sk, coll, id FROM kg.records WHERE org_id = $1 AND kind <> 1", org)}
        return {key[1]: ({rows[r["sk"]][1] for r in await tx.fetch(grant_marks.WAITING_BELOW, org, [sk], 100)}, {k[1] for k in (await stamp.affected(tx, org, {key}, {}))[0]})
                for sk, key in rows.items()}
    with ctx(org):
        reach = await pg_db.run(go)
    assert {k: v for k, v in reach.items() if v[0] != v[1]} == {}
    assert reach["f4"][0] == {"f4", "c", "gs", "m"} and reach["e"][0] == {"e", "t"} and reach["g1"][0] >= {"g1", "f1", "a", "w"}


async def test_beside_waiting_changes_everything_below_a_changed_record_is_the_checks(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A record's change reaches every row that kg has below it, though only the record is named: those rows, the arrows they light and the totals they count in follow the graph at
    once (the page never shows what the change closed), as do all of them when they are more than a page sorts out."""
    p, org = pg_provider, new_org()
    await _world(p, pg_db, org)

    async def deeper() -> None:
        # in f2, which u1 holds: the folder s, and in it k, which f2 links too; each opens by the one above it
        await p.batch_upsert_nodes([_rec(org, "s", folder=True), _rec(org, "k")], "records")
        await p.batch_create_edges([edge("f2", "records", "s", "records", relationshipType="PARENT_CHILD"), edge("s", "records", "k", "records", relationshipType="PARENT_CHILD"),
                                    edge("f2", "records", "k", "records", relationshipType="ATTACHMENT")], "nodeRelations")
        await p.batch_create_edges([edge(k, "records", "g2", "recordGroups") for k in "sk"], "belongsTo")
        await p.batch_create_edges([edge("s", "records", "f2", "records"), edge("k", "records", "s", "records")], "inheritPermissions")
    await _change(p, pg_db, org, deeper)
    with monkeypatch.context() as m:
        listed, _ = await _beside(p, org, m)
        assert await listed("u1", None, "f2") == ["c", "d", "k", "s+"]
        with ctx(org):
            await p.batch_delete_edges([edge("s", "records", "f2", "records")], "inheritPermissions")
        assert await listed("u1", "kg", "f2") == ["c", "d"]
        m.setattr(kh_listing, "WAITING_MAX", 1)      # s and k are two
        assert await listed("u1", "marks", "f2") == ["c", "d"]
    listed, _ = await _beside(p, org, monkeypatch)
    with ctx(org):
        await p.batch_create_edges([edge("s", "records", "f2", "records")], "inheritPermissions")
        await p.batch_delete_edges([edge("k", "records", "s", "records")], "inheritPermissions")
        await p.batch_upsert_nodes([_rec(org, "d", accessRule="RESTRICTED")], "records")
    assert await listed("u1", "kg", "f2") == ["c", "s"]
    await drain_org(pg_db, org)
    assert await listed("u1", None, "f2") == ["c", "s"]


async def test_a_root_too_wide_to_hold_lists_what_one_held_whole_lists(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A root with more chain-tops than a browse holds is read in windows, its first window, undecided rows and count in one read of its children (and, with no filter, without
    counting them first): every viewer's root and sidebar, in every sort and page, list the same rows in the same order with the same arrows and counts as held whole."""
    p, org = pg_provider, new_org()
    await _root_world(p, pg_db, org)

    async def pages(user: str) -> list:
        out = []
        with ctx(org):
            acc = await p.get_knowledge_hub_access_v3(user, org)
            kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"], "user_key": user}
            for side in (False, True):
                for field, order in (("name", "ASC"), ("name", "DESC"), ("updatedAt", "DESC")):
                    after = None
                    for _ in range(10):
                        page = await p.get_knowledge_hub_connector_page_v3("app1", org, limit=2, flatten=False, start_id="app1", start_type="app", sort_field=field,
                                                                           sort_dir=order, after=after, filters={"only_containers": True} if side else {}, **kw)
                        out.append(([(r["id"], r["hasChildren"]) for r in page["rows"]], page.get("total"), page.get("totalCapped"), page.get("nRecord"), page.get("nFolder")))
                        if not page["hasMore"]:
                            break
                        after = page.get("resume") or {k: page["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
        return out
    held = {u: await pages(u) for u in VIEWERS}
    assert any(len(rows) > 1 for rows, *_ in held["u1"])
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 2)
    probed: list[int] = []
    real = kgl.browse_undecided_probe_sql

    def spy(*a, **k) -> str:
        probed.append(1)
        return real(*a, **k)
    monkeypatch.setattr(kgl, "browse_undecided_probe_sql", spy)
    assert {u: await pages(u) for u in VIEWERS} == held
    assert probed                                                                 # the wide root found its undecided children by index, not by reading every child


@pytest.mark.pg_table_lock           # clears kg's statistics, which every other test's plans read: runs alone
async def test_the_roots_chain_top_reads_are_seeks_with_no_statistics_and_analysed(pg_provider, pg_db, no_stats) -> None:  # noqa: F811 (the fixture)
    """EXPLAIN gate, as the first drain's (test_kg_first_drain): on its world (5,000 files, each held alone by u2), kg's statistics cleared and then analysed, the root's read of the
    rows behind the grants whose node_parent is not set (``ROOT_CHAIN``, under reader.seeks as the browse runs it) reads kg.records and kg.links only by their key's index, bounded
    by the org and the key, a folder's rows at most per probe; the keys of the grants' nodes (``KEYS_OF``) are a seek each; the viewer's candidate grants (``CANDIDATES``, as kg.hierarchy profiles it) are one range of the chain-top
    index per principal; and, under the same profile, the rows of the nodes that waiting changes name (``WAITING_ROWS``) and all below them (``WAITING_BELOW``) are read by their keys."""
    p, org = pg_provider, new_org()
    await _drain_world(p, org)
    assert (await flip(pg_db, org))[0] == 1

    async def keys(tx) -> tuple[int, list[int], list[int]]:
        app = await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        rows = await tx.fetch("SELECT sk, folder FROM kg.records WHERE org_id = $1 AND coll = 3 ORDER BY sk", org)
        return app, [r["sk"] for r in rows if not r["folder"]][::25], [r["sk"] for r in rows if r["folder"]]
    with ctx(org):
        app, sks, folders = await pg_db.run(keys)
    for state in ("no statistics", "analysed"):
        await (no_stats() if state == "no statistics" else _admin(DRAIN_RESTORE))

        async def go(tx) -> tuple:
            async with seeks(tx):
                n = len(await tx.fetch(grant_marks.ROOT_CHAIN, org, sks, app))
                chain = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.ROOT_CHAIN, org, sks, app)
                keyed = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + kgl.KEYS_OF, org, sks)
            await tx.fetchval(kg_read.PROFILE)
            judges = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.JUDGES, org, sks)
            js = await tx.fetch("SELECT id, coll FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[])", org, sks)
            shared = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.JUDGE_SHARED_IDS, org, [r["id"] for r in js], [r["coll"] for r in js])
            apps = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.JUDGE_APPS, org, [app])
            cands = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.CANDIDATES, org, "u2", app)
            await tx.fetchval(kg_hierarchy.PROFILE)
            named = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.WAITING_ROWS, org, [r["coll"] for r in js], [r["id"] for r in js], "app1")
            below = await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + grant_marks.WAITING_BELOW, org, folders, 2001)
            return n, *((json.loads(x) if isinstance(x, str) else x)[0] for x in (chain, keyed, cands, judges, apps, shared, named, below))
        with ctx(org):
            n, chain, keyed, cands, judges, apps, shared, named, below = await pg_db.run(go, custom_plan=True)
        assert below["Plan"]["Actual Rows"] == 2001 and not (bad := _not_seeks(below)), f"{state} below the waiting: not a seek per key: {bad}"
        assert named["Plan"]["Actual Rows"] == len(sks) and not (bad := [*_not_seeks(named), *plan_gate.violations(named, {"nodes": r"\bid = "})]), f"{state} the waiting: {bad}"
        got = [(n.get("Index Name"), n.get("Index Cond", "")) for n in plan_gate.scans(shared, ("records",))]
        assert got and all(i == "records_id" and "id >= " in c for i, c in got), f"{state} judge ids: {got}"      # a seek of the id's key in each other collection
        # the judges by their keys (kg.root_judges) and their connectors (kg.root_judge_apps), under kg.read's profile: a seek of each table's key per key, one row each
        for name, plan, table, index in (("judges", judges, "records", "records_pkey"), ("judge apps", apps, "node_keys", "node_keys_org_id_sk_key")):
            got = [(n.get("Index Name"), n.get("Index Cond", ""), n.get("Actual Rows", 0)) for n in plan_gate.scans(plan, (table,))]
            assert got and all(i == index and "org_id = " in c and "sk >= " in c and r <= 1 for i, c, r in got), f"{state} {name}: {got}"
        assert n > 0, f"{state}: the read found nothing, so the gate judged no probe"
        assert not (bad := _not_seeks(chain)), f"{state} root chain: not a seek per key: {bad}"
        # the keys of the grants' nodes (KEYS_OF): a seek of node_keys' unique sk index per key, one row each
        nk = [(n.get("Index Name"), n.get("Index Cond", ""), n.get("Actual Rows", 0)) for n in plan_gate.scans(keyed, ("node_keys",))]
        assert nk and all(i == "node_keys_org_id_sk_key" and "org_id = " in c and "sk >= " in c and r <= 1 for i, c, r in nk), f"{state} keys: {nk}"
        members = [b for node in plan_gate.scans(cands, ("scope_members",)) for b in plan_gate.bounds(node)]
        assert members and all(i == "scope_members_grants" and "org_id = " in c and "principal_sk >= " in c and "app_sk >= " in c for i, c in members), f"{state} candidates: {members}"


@pytest.mark.pg_table_lock           # rewrites kg's statistics, which every other test's plans read: runs alone
async def test_the_reads_by_a_nodes_key_are_seeks_for_an_organisation_the_statistics_do_not_know(pg_provider, pg_db) -> None:
    """A new organisation in tables of others, between two ANALYZEs: the statistics put it at one row, and any index on the organisation looks as cheap as the key's (each read by
    key then read the whole organisation). The reads of rows by their keys and ids, and of all below them, are planned by the key's index all the same, under the pages' settings."""
    p, org, unknown = pg_provider, new_org(), new_org()
    await _folders_world(p, pg_db, org, 20)
    await _admin("ANALYZE kg.records")
    await _admin("ANALYZE kg.links")
    reads = {"keyed_rows": (f"SELECT r.id FROM {kgl.keyed_rows('$2')} WHERE r.parent_sk = $3", ([1, 2], 3)), "NAME_ROWS": (kgl.NAME_ROWS, ([3, 3], ["a", "b"])),
             "WAITING_ROWS": (grant_marks.WAITING_ROWS, ([3, 3], ["a", "b"], "app1")), "WAITING_BELOW": (grant_marks.WAITING_BELOW, ([1, 2], 2001))}
    for profile in (kgl.PAGE_PROFILE, kg_hierarchy.PROFILE):
        async def go(tx, profile=profile) -> dict[str, Any]:
            await tx.fetchrow(profile)
            return {name: await tx.fetchval("EXPLAIN (FORMAT JSON) " + sql, unknown, *args) for name, (sql, args) in reads.items()}
        with ctx(unknown):
            plans = await pg_db.run(go, custom_plan=True)
        for name, plan in plans.items():
            assert plan_gate.scans(plan, "records") and not (bad := _not_seeks((json.loads(plan) if isinstance(plan, str) else plan)[0])), f"{name}: {bad}"


async def _folders_world(p, db, org: str, n: int, *, shared: str | None = None) -> None:
    """In g2 (closed), ``n`` folders each with one file that u1 holds alone: ``n`` chain-tops under the App, each with its own folder (and g2) to judge. ``shared``: a record
    group of that id too, so the id is in two collections."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": "g2", "groupName": "g2", "connectorId": "app1", "orgId": org},
                                    *([{"_key": shared, "groupName": shared, "connectorId": "app1", "orgId": org}] if shared else [])], "recordGroups")
        await p.batch_upsert_nodes([*(_rec(org, f"f{i}", folder=True) for i in range(n)), *(_rec(org, f"k{i}") for i in range(n))], "records")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u1@example.com"}], "users")
        await p.batch_create_edges([edge("app1", "apps", "g2", "recordGroups", relationshipType="PARENT_CHILD"),
                                    *(edge("g2", "recordGroups", f"f{i}", "records", relationshipType="PARENT_CHILD") for i in range(n)),
                                    *(edge(f"f{i}", "records", f"k{i}", "records", relationshipType="PARENT_CHILD") for i in range(n))], "nodeRelations")
        await p.batch_create_edges([*(edge(k, "records", "g2", "recordGroups") for i in range(n) for k in (f"f{i}", f"k{i}")), edge("g2", "recordGroups", "app1", "apps"),
                                    edge("u1", "users", org, "organizations")], "belongsTo")
        await p.batch_create_edges([edge("u1", "users", f"k{i}", "records", type="USER", role="READER") for i in range(n)], "permission")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
    assert (await flip(db, org))[0] == 1


ROOT_SITES = ("kg.keys_of", "kg.read_rows", "kg.root_judges", "kg.root_judge_shared_ids", "kg.root_judge_apps", "kg.root_chain", "kg.chain_by_sk")
# The planner settings the browse sets around these statements (kg.reader.seeks, kg.read.PROFILE), as each ran under them.
PLANNER = ("enable_sort", "enable_incremental_sort", "enable_bitmapscan", "enable_seqscan", "jit", "plan_cache_mode")


async def _root_seeks(p, org: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """The viewer's root (its chain-tops), and the index seeks of kg.records and kg.node_keys the chain-top statements of its two browses (the page and the sidebar) make
    (``ROOT_SITES``: EXPLAIN ANALYZE of each, the loops of every index scan of the two tables; any other scan of them fails)."""
    import asyncpg

    import app.core.db.uow as uow
    ran: list[tuple[str, tuple, tuple]] = []
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        if any(f"pipeshub:{s} " in sql[:80] or f"pipeshub:{s}*" in sql[:80] for s in ROOT_SITES):
            ran.append((sql, args, tuple(await self._con.fetchrow("SELECT " + ", ".join(f"current_setting('{s}')" for s in PLANNER)))))
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", spy)
    page = (await _roots(p, org, "u1"))[False]
    monkeypatch.setattr(uow.Tx, "_run", real)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    loops = 0
    try:
        assert ran
        for sql, args, settings in ran:
            async with con.transaction():
                await con.execute("SELECT set_config('app.org_id', $1, true)", org)
                for name, value in zip(PLANNER, settings, strict=True):      # planned as the browse planned it
                    await con.execute("SELECT set_config($1, $2, true)", name, value)
                plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args))
            scans = [x for x in plan_gate.nodes(plan) if x.get("Relation Name") in ("records", "node_keys")]
            # a scan that is no index search reads the table whatever the judges: never counted as a seek, it fails the test
            assert not (whole := [x["Node Type"] for x in scans if "Index" not in x.get("Node Type", "")]), (sql[:60], whole)
            loops += sum(int(x.get("Actual Loops", 1)) for x in scans)
    finally:
        await con.close()
    return len(page[0]), loops


async def test_the_roots_chain_tops_read_about_one_seek_per_judge_whatever_their_number(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads per candidate: a root of 200 and of 2,000 chain-tops, each judged by its own folder. Its judges are read by their keys once each (kg.root_judges) and the connector of
    them once, not mapped to ids and then sought once per collection (kg.keys_of, then kg.read_rows): at either size, about four seeks of kg's rows and keys per
    chain-top and browse (its judge's row, its id in each of the two other collections, since kg cannot decide an id held in two, and its own key, which the grants it is
    checked against are named by), whatever their number."""
    per = {}
    for n in (200, 2000):
        p, org = pg_provider, new_org()
        await _folders_world(p, pg_db, org, n)
        tops, loops = await _root_seeks(p, org, monkeypatch)
        assert tops == min(n, 50)
        per[n] = loops / (2 * n)      # two browses
    assert all(v <= 4.5 for v in per.values()), per


async def test_a_root_browse_from_kg_key_grants_reads_the_grants_keys_once_and_lists_what_one_from_ids_lists(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A root of 200 chain-tops, each file held alone in its own folder. When the page reads the viewer's grants from kg itself (no grants given: kg keys, matched by key),
    each browse hands every grant's key to one statement only, the read of the children (the arrows match one child of each row themselves); kg.keys_of maps none of them to ids. With the grants given as ids, the keys are mapped to
    ids for the match. Both list the same rows with the same arrows and counts."""
    import app.core.db.uow as uow
    p, org = pg_provider, new_org()
    await _folders_world(p, pg_db, org, 200)

    async def grant_keys(tx) -> set[int]:
        return {r["sk"] for r in await tx.fetch("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 3 AND id LIKE 'k%'", org)}
    with ctx(org):
        grants = await pg_db.run(grant_keys)
    handed: list[tuple[str, int]] = []
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        n = max((len(grants & set(a)) for a in args if isinstance(a, list | tuple)), default=0)
        if n:
            handed.append((sql.split("pipeshub:", 1)[-1].split()[0], n))
        return await real(self, op, sql, *args, internal=internal)
    shown = {}
    for given in (False, True):
        with ctx(org):
            acc = await p.get_knowledge_hub_access_v3("u1", org)
            kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"] if given else None, "user_key": "u1"}
            monkeypatch.setattr(uow.Tx, "_run", spy)
            shown[given] = _shown(await p.get_knowledge_hub_connector_page_v3("app1", org, limit=50, flatten=False, start_id="app1", start_type="app", **kw))
            monkeypatch.setattr(uow.Tx, "_run", real)
        every = [s for s, n in handed if n == len(grants)]
        if not given:
            assert every == ["kg.browse_children_held"], handed
            assert not any(s == "kg.keys_of" for s, _ in handed), handed
        else:
            assert "kg.keys_of" in every, handed
        handed.clear()
    assert len(shown[False][0]) == 50 and shown[False] == shown[True]


@pytest.mark.parametrize("why", ["hidden", "two collections"])
async def test_a_judge_kg_cannot_decide_is_asked_of_the_check_and_the_root_is_the_walks(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """Among the root's judges one kg cannot decide: a folder a restamp has hidden (``fence_job``), or one whose id is a record group's too (kg.read.decide leaves an id
    in two collections to the walk, whose answer is by id). It alone is asked of the access check, by its id, as every judge was, and the root lists what it lists when the
    check decides every judge."""
    p, org = pg_provider, new_org()
    await _folders_world(p, pg_db, org, 40, shared="f7" if why == "two collections" else None)
    if why == "hidden":
        await _admin("UPDATE kg.records SET fence_job = 1 WHERE org_id = $1 AND coll = 3 AND id = 'f7'", org)
    asked: list[set[str]] = []
    real = type(p).check_access

    async def spy(self, user_key, org_id, **kw) -> object:
        asked.append(set(kw.get("node_ids") or ()))
        return await real(self, user_key, org_id, **kw)
    monkeypatch.setattr(type(p), "check_access", spy)
    by_class = await _roots(p, org, "u1")
    judges = {f"f{i}" for i in range(40)}
    assert any("f7" in a for a in asked) and not any(a & (judges - {"f7"}) for a in asked), asked

    monkeypatch.setattr(grant_marks, "decide_sks", _walk_all)
    assert await _roots(p, org, "u1") == by_class


async def _walk_all(*_a: Any, **_kw: Any) -> grant_marks.Judged:  # noqa: ANN401
    return grant_marks.Judged()      # no row read: every judge is the check's, as before


async def test_the_groups_of_the_grants_are_asked_of_the_check_only_where_kg_cannot_say(pg_provider, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """The root of a connector asks of every record group the viewer holds something in whether they may open it: what is in an open one is listed there. kg's classes say it, by
    the groups' keys, and the check is asked by id only about the groups it alone can tell: one hidden by a restamp, one whose id is a record's too, and, of those the viewer's
    grants open, one with the mark of another organisation's group, which is also that of a group that carries access only. The root is the one the check gives when it is asked
    about every group. In each group, open to team1 (u1's) but for ``shut``, u1 holds a file alone."""
    p, org = pg_provider, new_org()
    plain, odd = ("open", "shut", "deleted", "gone"), ("fenced", "both", "only", "foreign")
    extra = {"gone": {"isDeletedAtSource": True}, "only": {"accessOnly": True}, "foreign": {"orgId": "0" * 24}}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": org, "name": "Org"}], "organizations")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org, **extra.get(g, {})} for g in (*plain, *odd)], "recordGroups")
        await p.batch_upsert_nodes([*(_rec(org, f"f-{g}", folder=True) for g in (*plain, *odd)), *(_rec(org, f"k-{g}") for g in (*plain, *odd)), _rec(org, "both")], "records")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u1@example.com"}], "users")
        await p.batch_upsert_nodes([{"_key": "team1", "orgId": org}], "teams")
        await p.batch_create_edges([edge(*t, relationshipType="PARENT_CHILD") for g in (*plain, *odd)
                                    for t in (("app1", "apps", g, "recordGroups"), (g, "recordGroups", f"f-{g}", "records"), (f"f-{g}", "records", f"k-{g}", "records"))], "nodeRelations")
        await p.batch_create_edges([*(edge(k, "records", g, "recordGroups") for g in (*plain, *odd) for k in (f"f-{g}", f"k-{g}")),
                                    *(edge(g, "recordGroups", "app1", "apps") for g in (*plain, *odd)), edge("u1", "users", org, "organizations")], "belongsTo")
        await p.batch_create_edges([edge("u1", "users", "team1", "teams", type="USER"), *(edge("u1", "users", f"k-{g}", "records", type="USER", role="READER") for g in (*plain, *odd)),
                                    *(edge("team1", "teams", g, "recordGroups", type="TEAM", role="READER") for g in (*plain, *odd) if g != "shut")], "permission")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
    await _admin("UPDATE graph.nodes SET doc = doc || '{\"isDeleted\": true}'::jsonb WHERE org_id = $1 AND coll = 'recordGroups' AND id = 'deleted'", org)
    assert (await flip(pg_db, org))[0] == 1
    await _admin("UPDATE kg.records SET fence_job = 1 WHERE org_id = $1 AND coll = 2 AND id = 'fenced'", org)
    asked: set[str] = set()
    real, real_groups = type(p).check_access, type(p)._kh_open_groups

    async def spy(self, user_key, org_id, **kw) -> object:
        asked.update(kw.get("node_ids") or ())
        return await real(self, user_key, org_id, **kw)

    async def groups(self, *args: Any) -> object:  # noqa: ANN401
        with monkeypatch.context() as m:      # the question about the groups alone: the page asks the check about other nodes, and an open group's arrow about that group
            m.setattr(type(p), "check_access", spy)
            return await real_groups(self, *args)
    monkeypatch.setattr(type(p), "_kh_open_groups", groups)
    for _ in range(3):      # nothing kept, then the groups' facts read and kept, then kept
        by_class = await _roots(p, org, "u1")
        assert asked == set(odd), asked
        asked.clear()
    listed = {i for i, _ in by_class[False][0]}
    assert {"k-shut", "k-deleted", "k-gone", "k-foreign"} <= listed and not listed & {"k-open", "k-fenced", "k-both"}, listed
    monkeypatch.setattr(grant_marks, "decide_sks", _walk_all)
    assert await _roots(p, org, "u1") == by_class
    assert set(plain) - {"deleted"} <= asked, asked
