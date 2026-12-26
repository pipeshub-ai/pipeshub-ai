"""The access check on PostgreSQL, rule by rule, against a real database: which nodes a user may open, as ``Neo4jProvider`` decides it.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import uuid
from typing import TYPE_CHECKING

import pytest

import app.core.db.uow as uow_module
import app.services.graph_db.postgres.access as access_module
from app.core.org_context import MissingOrgContext, OrgContext, bind, pop, push
from app.services.graph_db.interface.graph_db_provider import (
    PermissionVerificationUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

APP = "app1"


def _org() -> str:
    return uuid.uuid4().hex[:24]


class World:
    """A small graph written through the provider, in the ambient org."""

    def __init__(self, p, org: str) -> None:
        self.p, self.org = p, org

    async def nodes(self, coll: str, *docs: dict) -> None:
        await self.p.batch_upsert_nodes([{"orgId": self.org, **d} for d in docs], coll)

    async def edge(self, coll: str, f: tuple[str, str], t: tuple[str, str], **doc: str) -> None:
        await self.p.batch_create_edges([{"from_collection": f[0], "from_id": f[1], "to_collection": t[0], "to_id": t[1], **doc}], coll)

    async def child(self, parent: tuple[str, str], child: tuple[str, str], *, inherits: bool = True, rel: str = "PARENT_CHILD") -> None:
        await self.edge("nodeRelations", parent, child, relationshipType=rel)
        if inherits:
            await self.edge("inheritPermissions", child, parent)

    async def member(self, who: str, group: str, coll: str = "groups", type_: str = "USER") -> None:
        await self.edge("permission", ("users", who), (coll, group), type=type_, role="READER")

    async def allowed(self, user: str, *ids: str, org: str | None = None, **kw) -> set[str]:
        return set((await self.p.check_access(user, org or self.org, node_ids=list(ids), **kw)).node_ids)


@pytest.fixture
async def w(pg_provider, pg_db, org_ctx) -> AsyncIterator[World]:
    org = _org()
    with org_ctx(org):
        world = World(pg_provider, org)
        await world.nodes("users", {"_key": "u"}, {"_key": "other"})
        await world.nodes("apps", {"_key": APP, "type": "CONNECTOR", "isActive": True})
        await world.edge("permission", ("users", "u"), ("apps", APP), type="USER", role="READER")      # the connector gate
        yield world
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


def rec(key: str, **kw: object) -> dict:
    return {"_key": key, "connectorId": APP, "recordName": key, **kw}


async def test_an_org_limit_opens_a_connector_to_the_members_of_its_own_org_only(w: World) -> None:
    """accessLimit ORG: a member of the connector's org passes the gate with no link; a member of another org only does not, nor does a user whose
    link is all they have. Its records open to the member through APP_LEVEL."""
    await w.nodes("users", {"_key": "m", "userId": "uid-m"}, {"_key": "x", "userId": "uid-x"})
    await w.nodes("organizations", {"_key": w.org}, {"_key": "elsewhere"})
    await w.edge("belongsTo", ("users", "m"), ("organizations", w.org), entityType="ORGANIZATION")
    await w.edge("belongsTo", ("users", "x"), ("organizations", "elsewhere"), entityType="ORGANIZATION")
    await w.nodes("apps", {"_key": "lim", "type": "DRIVE", "permissionModel": "APP_LEVEL", "accessLimit": "ORG", "createdBy": "uid-x"})
    await w.edge("userAppRelation", ("users", "x"), ("apps", "lim"))
    await w.nodes("records", rec("r", connectorId="lim", accessRule="RESTRICTED"))
    await w.child(("apps", "lim"), ("records", "r"), inherits=False)
    assert await w.allowed("m", "lim", "r") == {"lim", "r"}
    assert await w.allowed("x", "lim", "r") == set()
    assert await w.allowed("u", "lim", "r") == set()                     # u belongs to no org


async def test_a_limited_connector_without_an_org_id_passes_the_gate_for_whom_its_limit_admits(w: World) -> None:
    """A limited connector the orgId backfill could not stamp is the org's only once the org links it (orgAppRelation); then its limit decides who
    passes the gate, finds it in entity search and sees it in the team list: CREATOR its creator alone, through a link they hold, ORG, which names no org, nobody. One whose
    orgId names another org stays out, limited or not, linked or not, and no list shows it, an admin's included."""
    await w.nodes("users", {"_key": "c", "userId": "uid-c"}, {"_key": "m", "userId": "uid-m"})
    await w.nodes("organizations", {"_key": w.org})
    for who in ("c", "m"):
        await w.edge("belongsTo", ("users", who), ("organizations", w.org), entityType="ORGANIZATION")
    limited = {"type": "DRIVE", "permissionModel": "APP_LEVEL", "createdBy": "uid-c", "scope": "team", "name": "lim", "createdAtTimestamp": 1}
    await w.nodes("apps", {"_key": "mine", "accessLimit": "CREATOR", "orgId": None, **limited},
                  {"_key": "empty", "accessLimit": "CREATOR", "orgId": "", **limited},
                  {"_key": "orgWide", "accessLimit": "ORG", "orgId": None, **limited},
                  {"_key": "foreign", "accessLimit": "CREATOR", "orgId": "elsewhere", **limited},
                  {"_key": "foreignOpen", "orgId": "elsewhere", **limited})
    apps = ("mine", "empty", "orgWide", "foreign", "foreignOpen")
    records = ["r-mine", "r-empty", "r-orgWide", "r-foreign", "r-foreignOpen"]
    for app in apps:
        await w.nodes("records", rec(f"r-{app}", connectorId=app))
        await w.child(("apps", app), ("records", f"r-{app}"))
        for who in ("c", "m"):      # the limit keeps m out whatever they hold
            await w.edge("userAppRelation", ("users", who), ("apps", app))

    async def reached_by(user_id: str) -> tuple[set[str], set[str]]:
        context = await w.p.get_entity_access_context(user_id, w.org)
        listed, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope="team")
        return {a["id"] for a in context["apps"]} & set(apps), {r["_key"] for r in listed} & set(apps)
    assert await w.allowed("c", *records) == set()                                # not linked by the org yet: nobody's
    assert await reached_by("uid-c") == (set(), set())
    for app in apps:
        await w.edge("orgAppRelation", ("organizations", w.org), ("apps", app))
    assert await w.allowed("c", *records) == {"r-mine", "r-empty"}
    assert await w.allowed("m", *records) == set()
    for user_id, reached in (("uid-c", {"mine", "empty"}), ("uid-m", set())):
        context = await w.p.get_entity_access_context(user_id, w.org)
        assert {a["id"] for a in context["apps"]} & set(apps) == reached, user_id
        listed, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope="team")
        assert {r["_key"] for r in listed} & set(apps) == reached, user_id
        listed, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id)      # no scope: the same limited ones
        assert {r["_key"] for r in listed} & set(apps) == reached, user_id
        for scope in ("team", None):
            listed, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope=scope, is_admin=True)
            assert {r["_key"] for r in listed} & set(apps) == {"mine", "empty", "orgWide"}, (user_id, scope)
        for limit, seen in ((True, reached), (False, {"mine", "empty", "orgWide"})):
            listed = await w.p.get_user_connector_instances("apps", user_id, w.org, "team", "personal", apply_access_limit=limit)
            assert {r["_key"] for r in listed} & set(apps) == seen, (user_id, limit)


async def test_a_creator_with_no_link_to_a_limited_connector_reads_nothing_of_it_and_is_still_listed_it(w: World) -> None:
    """accessLimit CREATOR takes everyone else out and adds nobody: a creator the connector gave no link reads none of its records, not even one granted
    to them, as before it was limited. The list with no scope still shows it, so the creator can manage it. With a link they read what the record
    rules give them and no more, for the limit leaves the connector's own permission model."""
    await w.nodes("users", {"_key": "c", "userId": "uid-c"})
    await w.nodes("organizations", {"_key": w.org})
    await w.edge("belongsTo", ("users", "c"), ("organizations", w.org), entityType="ORGANIZATION")
    await w.nodes("apps", {"_key": "lim", "type": "DRIVE", "permissionModel": "RECORD_LEVEL", "accessLimit": "CREATOR", "createdBy": "uid-c", "scope": "team",
                           "name": "lim", "createdAtTimestamp": 1})
    await w.edge("orgAppRelation", ("organizations", w.org), ("apps", "lim"))
    for key in ("mine", "theirs"):
        await w.nodes("records", rec(key, connectorId="lim", accessRule="RESTRICTED"))
        await w.child(("apps", "lim"), ("records", key))
    await w.edge("permission", ("users", "c"), ("records", "mine"), type="USER", role="READER")
    assert await w.allowed("c", "lim", "mine", "theirs") == set()
    listed, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, "uid-c")
    assert "lim" in {r["_key"] for r in listed}
    await w.edge("userAppRelation", ("users", "c"), ("apps", "lim"))
    assert await w.allowed("c", "lim", "mine", "theirs") == {"lim", "mine"}
    # APP_LEVEL stored beside the limit, as an earlier release wrote it, opens nothing more.
    assert await w.p.update_node("lim", "apps", {"permissionModel": "APP_LEVEL"})
    assert await w.allowed("c", "lim", "mine", "theirs") == {"lim", "mine"}


async def test_entity_search_reaches_a_linked_app_only_when_it_is_the_orgs(w: World) -> None:
    """A user-app link reaches an unlimited app in entity search only when the app is the org's: its orgId names the org, or it has none and the
    org links it. One whose orgId names another org, or blank and linked by no one here, stays out whatever links it."""
    await w.nodes("users", {"_key": "c", "userId": "uid-c"})
    apps = {"own": {"orgId": w.org}, "foreign": {"orgId": "elsewhere"}, "blankLinked": {"orgId": None}, "blankUnlinked": {"orgId": None}}
    await w.nodes("apps", *({"_key": k, "type": "DRIVE", "permissionModel": "APP_LEVEL", "name": k, **v} for k, v in apps.items()))
    for app in apps:
        await w.edge("userAppRelation", ("users", "c"), ("apps", app))
    for app in ("own", "blankLinked"):
        await w.edge("orgAppRelation", ("organizations", w.org), ("apps", app))
    context = await w.p.get_entity_access_context("uid-c", w.org)
    assert {a["id"] for a in context["apps"]} & set(apps) == {"own", "blankLinked"}


async def test_a_user_with_no_gate_or_no_grant_opens_nothing(w: World) -> None:
    await w.nodes("records", rec("r"))
    await w.child(("apps", APP), ("records", "r"))
    assert await w.allowed("other", "r", APP) == set()           # no path from the user to the connector
    assert await w.allowed("", "r") == set()                      # no identity
    assert await w.allowed("nobody", "r") == set()                # not a node of the graph


async def test_the_app_and_what_inherits_from_it_open_and_what_does_not_inherit_stays_shut(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP, "groupName": "g"})
    await w.nodes("records", rec("inh"), rec("loose"), rec("deep"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    await w.child(("recordGroups", "g"), ("records", "inh"))
    await w.child(("recordGroups", "g"), ("records", "loose"), inherits=False)
    await w.child(("records", "inh"), ("records", "deep"), rel="ATTACHMENT")
    assert await w.allowed("u", APP, "g", "inh", "deep", "loose") == {APP, "g", "inh", "deep"}


async def test_the_access_rule_decides_what_inheriting_and_a_grant_each_open(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("strict", accessRule="STRICT"), rec("restricted", accessRule="RESTRICTED"), rec("unknown", accessRule="WEIRD"),
                  rec("granted_restricted", accessRule="RESTRICTED"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    for k in ("strict", "restricted", "unknown", "granted_restricted"):
        await w.child(("recordGroups", "g"), ("records", k))
    await w.edge("permission", ("users", "u"), ("records", "granted_restricted"), type="USER", role="READER")
    assert await w.allowed("u", "strict", "restricted", "unknown", "granted_restricted") == {"strict", "granted_restricted"}


async def test_group_role_and_team_membership_expand_and_only_a_user_edge_is_membership(w: World) -> None:
    await w.nodes("groups", {"_key": "grp"}, {"_key": "notmine"})
    await w.nodes("roles", {"_key": "rol", "connectorId": APP})
    await w.nodes("teams", {"_key": "tm"})
    await w.nodes("records", rec("viaGroup"), rec("viaRole"), rec("viaTeam"), rec("viaWrongEdge"), rec("viaNonMember"))
    await w.member("u", "grp")
    await w.member("u", "rol", "roles")
    await w.member("u", "tm", "teams")
    await w.member("u", "notmine", type_="GROUP")                 # an edge of another type is not membership
    for who, k in (("groups", "grp"), ("roles", "rol"), ("teams", "tm")):
        await w.edge("permission", (who, k), ("records", {"groups": "viaGroup", "roles": "viaRole", "teams": "viaTeam"}[who]), type=who[:-1].upper(), role="READER")
    await w.edge("permission", ("groups", "notmine"), ("records", "viaWrongEdge"), type="GROUP", role="READER")
    await w.edge("permission", ("groups", "nobody-here"), ("records", "viaNonMember"), type="GROUP", role="READER")
    assert await w.allowed("u", "viaGroup", "viaRole", "viaTeam", "viaWrongEdge", "viaNonMember") == {"viaGroup", "viaRole", "viaTeam"}
    access = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert set(access["grantee_ids"]) == {"u", "grp", "rol", "tm"} and access["gated_app_ids"] == [APP]


async def test_an_organization_grant_counts_only_with_an_organization_type(w: World) -> None:
    await w.nodes("organizations", {"_key": "o1"})
    await w.nodes("records", rec("orgShared"), rec("orgOther"))
    await w.edge("belongsTo", ("users", "u"), ("organizations", "o1"), entityType="ORGANIZATION")
    await w.edge("permission", ("organizations", "o1"), ("records", "orgShared"), type="ORG", role="READER")
    await w.edge("permission", ("organizations", "o1"), ("records", "orgOther"), type="USER", role="READER")
    assert await w.allowed("u", "orgShared", "orgOther") == {"orgShared"}


async def test_deleted_nodes_and_stubs_are_not_opened_except_a_stub_asked_by_id(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("gone", isDeleted=True, virtualRecordId="v1"), rec("stub", isPlaceholder=True, virtualRecordId="v2"),
                  rec("real", virtualRecordId="v3"), rec("under_gone"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    for k in ("gone", "stub", "real"):
        await w.child(("recordGroups", "g"), ("records", k))
    await w.child(("records", "gone"), ("records", "under_gone"))
    got = await w.p.check_access("u", w.org, node_ids=["gone", "stub", "real", "under_gone"], virtual_record_ids=["v1", "v2", "v3"])
    assert set(got.node_ids) == {"stub", "real"} and got.placeholder_ids == {"stub"}      # a deleted node is never opened, nor is what hangs only under it
    assert got.records_by_vrid == {"v3": "real"}                   # a stub reached only by its virtual record id is not cited


async def test_the_virtual_record_lookup_admits_what_the_plain_statement_admitted(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The vetted read of graph_0004 and the plain statement answer alike, whichever side a record falls on: deleted, stub (asked or not), another
    org's claim, no virtual record id, two records for one id."""
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("gone", isDeleted=True, virtualRecordId="v1"), rec("stub", isPlaceholder=True, virtualRecordId="v2"),
                  rec("real", virtualRecordId="v3"), rec("twin", virtualRecordId="v3"), rec("asked_stub", isPlaceholder=True, virtualRecordId="v6"),
                  rec("foreign", virtualRecordId="v4", orgId="someone-else"), rec("nov"), rec("shut", virtualRecordId="v7", accessRule="RESTRICTED"))
    await w.nodes("records", {**rec("claimless", virtualRecordId="v8"), "orgId": None})
    for k in ("gone", "stub", "real", "twin", "asked_stub", "foreign", "nov", "shut", "claimless"):
        await w.child(("recordGroups", "g"), ("records", k))
    await w.child(("apps", APP), ("recordGroups", "g"))
    asks = [{"node_ids": ["asked_stub"], "virtual_record_ids": ["v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8"]}, {"node_ids": [], "virtual_record_ids": ["v3"]},
            {"node_ids": ["real"], "virtual_record_ids": ["nope"]}, {"node_ids": ["stub"], "virtual_record_ids": ["v2"]}]
    new = [await w.p.check_access("u", w.org, **a) for a in asks]
    monkeypatch.setattr("app.services.graph_db.postgres.access._VRID_PAGE", 0)          # a page can never be short: every ask takes the plain statement
    old = [await w.p.check_access("u", w.org, **a) for a in asks]
    for n, o, a in zip(new, old, asks, strict=True):
        assert (set(n.node_ids), n.placeholder_ids, n.records_by_vrid.keys()) == (set(o.node_ids), o.placeholder_ids, o.records_by_vrid.keys()), a
    assert set(new[0].records_by_vrid) == {"v3"} and new[0].records_by_vrid["v3"] in {"real", "twin"}      # only a live, readable record is cited by its virtual record id


async def test_a_record_whose_virtual_record_id_moves_between_pages_is_returned_once(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a writable transaction each page of the vetted read is its own statement (read committed): a record moved from the first page's id to the second's,
    committed between the two, matches both pages and must still come back once, as the one statement returned it."""
    await w.nodes("records", rec("r", virtualRecordId="v1"))
    await w.child(("apps", APP), ("records", "r"))
    monkeypatch.setattr(access_module, "_VRID_IDS", 1)      # one id per page
    fetch, moved = uow_module.Tx.fetch, []

    async def moved_after_the_first_page(self, sql: str, *args: object) -> list:
        rows = await fetch(self, sql, *args)
        if not moved and "pipeshub:graph.records_by_virtual_id" in sql:
            moved.append(list(args[0]))
            await _elsewhere(lambda: w.nodes("records", rec("r", virtualRecordId="v2")))
        return rows
    monkeypatch.setattr(uow_module.Tx, "fetch", moved_after_the_first_page)
    tid = await w.p.begin_transaction([], [])
    try:
        rows = await w.p._kh_v3_accessible_rows("u", w.org, [], ["v1", "v2"], access=None, transaction=tid)
    finally:
        await w.p.rollback_transaction(tid)
    assert moved == [["v1"]]                                           # the move landed between the two pages
    assert [r["id"] for r in rows] == ["r"]


async def test_a_numeric_connector_id_names_its_app_as_postgresql_reads_it_on_both_arms(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A connectorId stored as a JSON number names the app whose id is PostgreSQL's text of it ("0.0000001", never Python's "1e-07"), on the vetted read
    and the statement alike: a member of that knowledge base opens the record, and a user who is not a member does not."""
    await w.nodes("apps", {"_key": "0.0000001", "type": "KB"}, {"_key": "1e-07", "type": "CONNECTOR", "isActive": True})
    await w.edge("permission", ("users", "u"), ("apps", "0.0000001"), type="USER", role="READER")
    await w.edge("permission", ("users", "other"), ("apps", "1e-07"), type="USER", role="READER")
    await w.nodes("records", {"_key": "n", "connectorId": 0.0000001, "virtualRecordId": "v1", "recordName": "n"})
    await w.edge("belongsTo", ("records", "n"), ("apps", "0.0000001"))
    await w.edge("permission", ("users", "other"), ("records", "n"), type="USER", role="READER")
    for page in (5000, 0):                                   # the vetted read, then the plain statement
        monkeypatch.setattr("app.services.graph_db.postgres.access._VRID_PAGE", page)
        assert (await w.p.check_access("u", w.org, virtual_record_ids=["v1"])).records_by_vrid == {"v1": "n"}, page
        assert (await w.p.check_access("other", w.org, virtual_record_ids=["v1"])).records_by_vrid == {}, page


async def test_a_flag_the_database_cannot_read_fails_the_check_as_the_cast_did(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A virtual record whose ``isDeleted`` is no boolean must not read as live: both the vetted read and the statement refuse, alike."""
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("odd", virtualRecordId="v1", isDeleted="garbage"), rec("fine", virtualRecordId="v2"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    for k in ("odd", "fine"):
        await w.child(("recordGroups", "g"), ("records", k))
    for page in (5000, 0):                                   # the vetted read, then the plain statement
        monkeypatch.setattr("app.services.graph_db.postgres.access._VRID_PAGE", page)
        with pytest.raises(PermissionVerificationUnavailableError):
            await w.p.check_access("u", w.org, virtual_record_ids=["v1"])


async def test_a_record_of_a_knowledge_base_opens_by_membership_of_its_own_app_only(w: World) -> None:
    await w.nodes("apps", {"_key": "kb1", "type": "KB"}, {"_key": "kb2", "type": "KB"})
    await w.edge("permission", ("users", "u"), ("apps", "kb1"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("apps", "kb2"), type="USER", role="READER")
    await w.nodes("records", {"_key": "in1", "connectorId": "kb1"}, {"_key": "in2", "connectorId": "kb2"}, {"_key": "cross", "connectorId": "kb1"})
    await w.edge("belongsTo", ("records", "in1"), ("apps", "kb1"))
    await w.edge("belongsTo", ("records", "in2"), ("apps", "kb2"))
    await w.edge("belongsTo", ("records", "cross"), ("apps", "kb2"))      # filed in another knowledge base than the one it names
    assert await w.allowed("u", "in1", "in2", "cross") == {"in1", "in2"}


async def test_a_grant_is_a_seed_only_when_it_is_open_live_and_of_the_connector(w: World) -> None:
    await w.nodes("records", rec("open"), rec("emptyRule", accessRule=""), rec("restricted", accessRule="RESTRICTED"), rec("dead", isDeleted=True),
                  {"_key": "elsewhere", "connectorId": "app2"})
    await w.nodes("apps", {"_key": "app2", "type": "CONNECTOR"})
    for k in ("open", "emptyRule", "restricted", "dead", "elsewhere"):
        await w.edge("permission", ("users", "u"), ("records", k), type="USER", role="READER")
    assert await w.allowed("u", "open", "emptyRule", "restricted", "dead", "elsewhere") == {"open"}


async def test_below_a_seed_every_hop_must_be_open_and_inherit(w: World) -> None:
    await w.nodes("records", rec("seed"), rec("kid"), rec("kidNoInherit"), rec("kidStrict", accessRule="STRICT"), rec("grandkid"))
    await w.edge("permission", ("users", "u"), ("records", "seed"), type="USER", role="READER")
    await w.child(("records", "seed"), ("records", "kid"))
    await w.child(("records", "seed"), ("records", "kidNoInherit"), inherits=False)
    await w.child(("records", "seed"), ("records", "kidStrict"))
    await w.child(("records", "kid"), ("records", "grandkid"))
    assert await w.allowed("u", "seed", "kid", "kidNoInherit", "kidStrict", "grandkid") == {"seed", "kid", "grandkid"}


async def test_a_declared_scope_opens_what_hangs_in_it_when_the_declaration_is_granted(w: World) -> None:
    await w.nodes("recordGroups", {"_key": "decl", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"}, {"_key": "sub", "connectorId": APP},
                  {"_key": "decl2", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"})
    await w.nodes("records", rec("inDecl"), rec("inSub"), rec("underOther"))
    await w.child(("apps", APP), ("recordGroups", "decl"), inherits=False)
    await w.child(("recordGroups", "decl"), ("recordGroups", "sub"), inherits=False)
    await w.edge("belongsTo", ("records", "inDecl"), ("recordGroups", "decl"))
    await w.edge("belongsTo", ("records", "inSub"), ("recordGroups", "sub"))
    await w.edge("belongsTo", ("records", "underOther"), ("recordGroups", "decl2"))
    await w.edge("permission", ("users", "u"), ("recordGroups", "decl"), type="USER", role="READER")
    assert await w.allowed("u", "inDecl", "inSub", "underOther", "sub") == {"inDecl", "inSub", "sub"}


async def test_the_declared_groups_of_a_connector_are_read_by_the_vetted_function_and_by_the_statement_at_its_bound(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from .test_kg_lookups import spy
    await w.nodes("recordGroups", {"_key": "decl", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"}, {"_key": "gone", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL", "isDeleted": True})
    await w.nodes("records", rec("inDecl"))
    await w.child(("apps", APP), ("recordGroups", "decl"), inherits=False)
    await w.edge("belongsTo", ("records", "inDecl"), ("recordGroups", "decl"))
    await w.edge("permission", ("users", "u"), ("recordGroups", "decl"), type="USER", role="READER")
    from app.services.graph_db.postgres import access as access_sql

    async def reach() -> set:
        return (await w.p._q(lambda tx: access_sql.reachable_records(tx, w.org, {"by_connector": {APP: ["decl"]}}, [APP]), None))[0]
    sent = spy(monkeypatch)
    assert "inDecl" in await reach()          # the granted declaration opens what belongs to it
    assert "declared_record_groups" in sent and "access_declared_groups" not in sent
    sent.clear()
    monkeypatch.setattr("app.services.graph_db.postgres.access._DECLARED_BOUND", 0)          # a read that reaches the bound may be partial: the statement answers the same
    assert "inDecl" in await reach()
    assert "access_declared_groups" in sent          # the function was asked first, and its answer at the bound was not trusted


async def test_a_source_account_the_user_authenticated_as_adds_its_grants_inside_that_connector(w: World) -> None:
    await w.nodes("users", {"_key": "src"}, {"_key": "notauser"})
    await w.nodes("groups", {"_key": "srcgrp"})
    await w.nodes("records", rec("viaSrc"), rec("viaBadge"), rec("viaBogus"), {"_key": "foreign", "connectorId": "app2"})
    await w.nodes("apps", {"_key": "app2", "type": "CONNECTOR"})
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src"), connectorId=APP)
    await w.member("src", "srcgrp")
    await w.edge("permission", ("users", "src"), ("records", "viaSrc"), type="USER", role="READER")
    await w.edge("permission", ("groups", "srcgrp"), ("records", "viaBadge"), type="GROUP", role="READER")
    await w.edge("permission", ("users", "src"), ("records", "foreign"), type="USER", role="READER")      # inside that connector only
    await w.edge("authenticatedAs", ("users", "other"), ("groups", "srcgrp"), connectorId=APP)          # a link to something that is not a user
    assert await w.allowed("u", "viaSrc", "viaBadge", "foreign") == {"viaSrc", "viaBadge"}
    assert await w.allowed("other", "viaBadge") == set()


async def test_a_linked_source_account_holds_only_its_own_grants_and_not_those_of_a_user_that_shares_its_id(w: World) -> None:
    """The link's grants are read by collection and id: a users node that happens to share the account's id is another principal."""
    await w.nodes("sourceAccounts", {"_key": "acct", "connectorId": APP, "sourceUserId": "s1", "state": "listed",
                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.nodes("users", {"_key": "acct"})
    await w.nodes("records", rec("viaAccount"), rec("viaNamesake"))
    await w.edge("authenticatedAs", ("users", "u"), ("sourceAccounts", "acct"), connectorId=APP)
    await w.edge("permission", ("sourceAccounts", "acct"), ("records", "viaAccount"), type="USER", role="READER")
    await w.edge("permission", ("users", "acct"), ("records", "viaNamesake"), type="USER", role="READER")
    assert await w.allowed("u", "viaAccount", "viaNamesake") == {"viaAccount"}          # grants read per node
    access = await w.p.get_knowledge_hub_access_v3("u", w.org)                           # every grant read in one statement
    assert {"viaAccount", "viaNamesake"} & set(access["by_connector"][APP]) == {"viaAccount"}
    assert await w.allowed("u", "viaAccount", "viaNamesake", access=access) == {"viaAccount"}


async def test_a_source_account_that_shares_a_users_id_gives_that_user_nothing_without_a_link(w: World) -> None:
    """The user's own grants are read by bare id: a SourceAccount with the user's id is not the user, and grants only through a link."""
    await w.nodes("sourceAccounts", {"_key": "u", "connectorId": APP, "sourceUserId": "s1", "state": "listed",
                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.nodes("records", rec("viaNamesake"))
    await w.edge("permission", ("sourceAccounts", "u"), ("records", "viaNamesake"), type="USER", role="READER")
    access = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert "viaNamesake" not in access["by_connector"].get(APP, [])
    assert await w.allowed("u", "viaNamesake") == set()


async def test_a_withdrawn_source_account_gives_the_linked_user_nothing(w: World) -> None:
    """Withdrawal keeps the account, its grants and the sign-in link (for when it is listed again), but a withdrawn account links nobody."""
    await w.nodes("apps", {"_key": "app2", "type": "CONNECTOR", "isActive": True})
    await w.nodes("sourceAccounts", {"_key": "acct", "connectorId": "app2", "sourceUserId": "s1", "state": "withdrawn",
                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.nodes("records", {"_key": "viaAccount", "connectorId": "app2", "recordName": "viaAccount"})
    await w.edge("authenticatedAs", ("users", "u"), ("sourceAccounts", "acct"), connectorId="app2", via="authenticator")
    await w.edge("permission", ("sourceAccounts", "acct"), ("records", "viaAccount"), type="USER", role="READER")
    access = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert access["gated_app_ids"] == [APP] and "app2" not in access["by_connector"]
    assert await w.allowed("u", "viaAccount") == set()


async def _linked_account_world(w: World, *, state: str, account_connector: str = APP) -> None:
    """A user linked through authenticatedAs to a source account that holds a USER grant on a record group of ``APP``; the user reaches ``APP`` and ``other-app`` as apps."""
    await w.nodes("users", {"_key": "lu", "userId": "uid-lu"})
    await w.nodes("apps", {"_key": "other-app", "type": "CONNECTOR", "isActive": True})
    for app in (APP, "other-app"):
        await w.edge("userAppRelation", ("users", "lu"), ("apps", app))
    await w.nodes("recordGroups", {"_key": "rgHere", "connectorId": APP}, {"_key": "rgElsewhere", "connectorId": "other-app"})
    await w.nodes("sourceAccounts", {"_key": "acct", "connectorId": account_connector, "sourceUserId": "s1", "state": state,
                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.edge("authenticatedAs", ("users", "lu"), ("sourceAccounts", "acct"), connectorId=account_connector, via="authenticator")
    await w.edge("permission", ("sourceAccounts", "acct"), ("recordGroups", "rgHere"), type="USER", role="READER")
    await w.edge("permission", ("sourceAccounts", "acct"), ("recordGroups", "rgElsewhere"), type="USER", role="READER")


async def test_the_entity_access_context_gives_a_user_the_record_groups_a_linked_source_account_holds_in_its_connector(w: World) -> None:
    """A listed source account the user is linked to adds its grants, inside the link's connector only: a record group of another connector it holds stays out."""
    await _linked_account_world(w, state="listed")
    context = await w.p.get_entity_access_context("uid-lu", w.org)
    assert {"rgHere", "rgElsewhere"} & set(context["record_group_ids"]) == {"rgHere"}


async def test_the_entity_access_context_gives_a_user_nothing_through_a_withdrawn_source_account(w: World) -> None:
    """A withdrawn account keeps its grants and its link, but links nobody."""
    await _linked_account_world(w, state="withdrawn")
    context = await w.p.get_entity_access_context("uid-lu", w.org)
    assert {"rgHere", "rgElsewhere"} & set(context["record_group_ids"]) == set()


async def test_only_principals_can_be_grantees_of_the_gate(w: World) -> None:
    """An edge out of a node of another collection that shares a grantee's id is not the grantee's."""
    await w.nodes("apps", {"_key": "gated2", "type": "CONNECTOR"})
    await w.nodes("records", {"_key": "u", "connectorId": "gated2"}, {"_key": "r2", "connectorId": "gated2"})        # a record whose id is the user's
    await w.edge("permission", ("records", "u"), ("apps", "gated2"), type="USER", role="READER")
    await w.edge("permission", ("records", "u"), ("records", "r2"), type="USER", role="READER")
    access = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert access["gated_app_ids"] == [APP] and "r2" not in access["by_connector"].get(APP, [])
    assert await w.allowed("u", "gated2", "r2") == set()


async def test_a_chat_attachment_outside_every_app_opens_only_by_a_grant_on_the_record(w: World) -> None:
    await w.nodes("records", {"_key": "att", "connectorId": "gone-app", "origin": "UPLOAD"}, {"_key": "att2", "connectorId": "gone-app", "origin": "UPLOAD"},
                  {"_key": "conn", "connectorId": "gone-app", "origin": "CONNECTOR"})
    await w.edge("permission", ("users", "u"), ("records", "att"), type="USER", role="OWNER")
    await w.edge("permission", ("users", "u"), ("records", "conn"), type="USER", role="OWNER")
    assert await w.allowed("u", "att", "att2", "conn") == {"att"}


async def test_a_chat_attachment_opens_by_the_users_own_grant_and_not_by_a_source_accounts_that_shares_its_id(w: World) -> None:
    """The attachment's grants are read from the user's own holders: a SourceAccount with the user's id is not the user, linked or not."""
    await w.nodes("sourceAccounts", {"_key": "u", "connectorId": APP, "sourceUserId": "s1", "state": "listed",
                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    await w.nodes("records", {"_key": "viaNamesake", "connectorId": "gone-app", "origin": "UPLOAD"},
                  {"_key": "own", "connectorId": "gone-app", "origin": "UPLOAD"})
    await w.edge("permission", ("sourceAccounts", "u"), ("records", "viaNamesake"), type="USER", role="OWNER")
    await w.edge("permission", ("users", "u"), ("records", "own"), type="USER", role="OWNER")
    assert await w.allowed("u", "viaNamesake", "own") == {"own"}


async def test_another_org_is_nobodys_and_a_node_of_another_org_is_not_there(w: World) -> None:
    await w.nodes("records", rec("r"))
    await w.child(("apps", APP), ("records", "r"))
    assert await w.allowed("u", "r") == {"r"}
    assert await w.allowed("u", "r", org=_org()) == set()                  # a different org asked of the ambient one
    stranger = _org()
    token = push(None)
    try:
        with bind(OrgContext(stranger, None, "job", "job:test", "t")):         # the same ids under another org see nothing
            assert (await w.p.check_access("u", stranger, node_ids=["r", APP])).node_ids == frozenset()
    finally:
        pop(token)
    await w.p.update_node("r", "records", {"orgId": _org()})                # a record whose own orgId names another org is not this org's
    assert await w.allowed("u", "r") == set()


async def test_a_call_without_an_org_fails_instead_of_denying(pg_provider) -> None:
    with pytest.raises(PermissionVerificationUnavailableError):      # check_access never answers "nothing" for a graph that could not answer
        await pg_provider.check_access("u", "o", node_ids=["r"])
    with pytest.raises(MissingOrgContext):
        await pg_provider.get_knowledge_hub_access_v3("u", "o")


async def test_an_access_with_a_grant_probe_reads_its_grants_from_the_nodes_as_neo4j_does(w: World) -> None:
    """``probe`` (``Neo4jProvider._kh_grants_by_probe``): a live record or group of the probe's connector a grantee holds a permission on (an organisation's when its type shares
    with the organisation) is granted, the rest of ``by_connector`` is not read, and ``cross`` adds the other connectors' grants, as ids or as holders to test on each node
    (``_kh_cross_by_probe``). The same nodes open as for the grants the access read lists."""
    await w.nodes("apps", {"_key": "app2", "type": "CONNECTOR", "isActive": True})
    await w.edge("permission", ("users", "u"), ("apps", "app2"), type="USER", role="READER")
    await w.nodes("teams", {"_key": "t"})
    await w.nodes("organizations", {"_key": "o"})
    await w.member("u", "t", "teams")
    await w.edge("belongsTo", ("users", "u"), ("organizations", "o"), entityType="ORGANIZATION")
    await w.nodes("records", rec("direct"), rec("byTeam"), rec("orgShared"), rec("orgOther"), rec("gone", isDeleted=True), rec("none"), rec("other", connectorId="app2"))
    for r in ("direct", "byTeam", "orgShared", "orgOther", "gone", "none"):
        await w.child(("apps", APP), ("records", r), inherits=False)      # opened only by a grant on the record (a seed)
    await w.child(("apps", "app2"), ("records", "other"), inherits=False)
    await w.edge("permission", ("users", "u"), ("records", "direct"), type="USER", role="READER")
    await w.edge("permission", ("teams", "t"), ("records", "byTeam"), type="TEAM", role="READER")
    await w.edge("permission", ("organizations", "o"), ("records", "orgShared"), type="ORG", role="READER")
    await w.edge("permission", ("organizations", "o"), ("records", "orgOther"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "gone"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "other"), type="USER", role="READER")
    ids = ["direct", "byTeam", "orgShared", "orgOther", "gone", "none", "other"]
    listed = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert await w.allowed("u", *ids, access=listed) == {"direct", "byTeam", "orgShared", "other"}
    probe = {"grantee_ids": listed["grantee_ids"], "gated_app_ids": listed["gated_app_ids"], "by_connector": {"app2": ["none"]},      # by_connector is not read
             "probe": {"connector_id": APP, "grantees": ["u", "t", "o"]}}
    assert await w.allowed("u", *ids, access=probe) == {"direct", "byTeam", "orgShared"}
    assert await w.allowed("u", *ids, access={**probe, "cross": ["other"]}) == {"direct", "byTeam", "orgShared", "other"}
    assert await w.allowed("u", *ids, access={**probe, "cross": {"probe": ["app2"], "common": [], "scoped": {"app2": ["u"]}}}) == {"direct", "byTeam", "orgShared", "other"}
    assert await w.allowed("u", *ids, access={**probe, "cross": {"probe": ["app2"], "common": ["u"], "scoped": {}}}) == {"direct", "byTeam", "orgShared", "other"}
    assert await w.allowed("u", *ids, access={**probe, "cross": {"probe": ["app2"], "common": [], "scoped": {APP: ["u"]}}}) == {"direct", "byTeam", "orgShared"}
    assert await w.allowed("u", *ids, access={**probe, "probe": {"connector_id": APP, "grantees": []}}) == set()


async def test_a_null_in_a_document_is_a_missing_field_for_the_rule_and_the_flags(w: World, pg_db) -> None:
    """A stored JSON null reads as absent (the SQL arms coalesce, Neo4j has no null property): a granted record with a null rule is an OPEN seed."""
    await w.nodes("records", rec("nullRule"), rec("nullDeleted"), rec("nullOrigin"))
    for k in ("nullRule", "nullDeleted", "nullOrigin"):
        await w.edge("permission", ("users", "u"), ("records", k), type="USER", role="READER")

    async def set_null(tx, key: str, field: str) -> None:
        await tx.execute("UPDATE graph.nodes SET doc = jsonb_set(doc, ARRAY[$3::text], 'null'::jsonb) WHERE org_id = $1 AND coll = 'records' AND id = $2", w.org, key, field)
    await pg_db.run(lambda tx: set_null(tx, "nullRule", "accessRule"), write=True)
    await pg_db.run(lambda tx: set_null(tx, "nullDeleted", "isDeleted"), write=True)
    await pg_db.run(lambda tx: set_null(tx, "nullOrigin", "origin"), write=True)
    assert await w.allowed("u", "nullRule", "nullDeleted", "nullOrigin") == {"nullRule", "nullDeleted", "nullOrigin"}


async def test_a_check_given_no_access_reads_the_grants_of_the_nodes_it_decides_not_every_grant(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A check with no ``access`` reads the gate and then the permission edges of the nodes it meets, never every grant the user holds; it admits exactly
    what the same check does with every grant listed (``get_knowledge_hub_access_v3``), over grants to the user, a group, a team, the organization (of a sharing
    type and not), a source account and its group, on records of a gated and an ungated connector, deleted, under a seed and of RESTRICTED, PARENT_AND_GRANT and STRICT rules."""
    await w.nodes("users", {"_key": "src"})
    await w.nodes("groups", {"_key": "grp"}, {"_key": "srcgrp"})
    await w.nodes("teams", {"_key": "tm"})
    await w.nodes("organizations", {"_key": "o1"})
    await w.nodes("apps", {"_key": "shut", "type": "CONNECTOR"})
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("seed"), rec("belowSeed"), rec("pag", accessRule="PARENT_AND_GRANT"), rec("pagUngranted", accessRule="PARENT_AND_GRANT"),
                  rec("restricted", accessRule="RESTRICTED"), rec("strict", accessRule="STRICT"), rec("byTeam"), rec("orgShared"), rec("orgOther"),
                  rec("viaSrc"), rec("viaSrcGrp"), rec("gone", isDeleted=True), rec("plain"), {"_key": "elsewhere", "connectorId": "shut"})
    await w.member("u", "grp")
    await w.member("u", "tm", "teams")
    await w.edge("belongsTo", ("users", "u"), ("organizations", "o1"), entityType="ORGANIZATION")
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src"), connectorId=APP)
    await w.member("src", "srcgrp")
    await w.child(("recordGroups", "g"), ("records", "seed"))          # g does not reach the app: only grants open what hangs under it
    for k in ("belowSeed", "pag", "pagUngranted", "restricted"):
        await w.child(("records", "seed"), ("records", k))
    await w.edge("permission", ("groups", "grp"), ("records", "seed"), type="GROUP", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "pag"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "strict"), type="USER", role="READER")
    await w.edge("permission", ("teams", "tm"), ("records", "byTeam"), type="TEAM", role="READER")
    await w.edge("permission", ("organizations", "o1"), ("records", "orgShared"), type="ORG", role="READER")
    await w.edge("permission", ("organizations", "o1"), ("records", "orgOther"), type="USER", role="READER")
    await w.edge("permission", ("users", "src"), ("records", "viaSrc"), type="USER", role="READER")
    await w.edge("permission", ("groups", "srcgrp"), ("records", "viaSrcGrp"), type="GROUP", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "gone"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("records", "elsewhere"), type="USER", role="READER")
    ids = ["seed", "belowSeed", "pag", "pagUngranted", "restricted", "strict", "byTeam", "orgShared", "orgOther", "viaSrc", "viaSrcGrp", "gone", "plain", "elsewhere"]
    want = {"seed", "belowSeed", "pag", "byTeam", "orgShared", "viaSrc", "viaSrcGrp"}      # strict: granted, but STRICT is no seed and it reaches no app
    listed = await w.p.get_knowledge_hub_access_v3("u", w.org)
    assert await w.allowed("u", *ids, access=listed) == want

    async def every_grant(*_a: object, **_k: object) -> None:
        raise AssertionError("a check given no access read every grant the user holds")
    monkeypatch.setattr("app.services.graph_db.postgres.access.granted_targets", every_grant)
    for one in ids:      # one node at a time too: each is decided from its own edges and its ancestors'
        assert await w.allowed("u", one) == {one} & want, one
    assert await w.allowed("u", *ids) == want
    assert await w.allowed("other", *ids) == set()


async def _moved_grant_world(w: World) -> None:
    """R and C are RESTRICTED: R opens only when R and C are both granted (each hop up needs the node's own grant). The tests move the one grant from R to C."""
    await w.nodes("recordGroups", {"_key": "g", "connectorId": APP})
    await w.nodes("records", rec("c", accessRule="RESTRICTED"), rec("r", accessRule="RESTRICTED"))
    await w.child(("apps", APP), ("recordGroups", "g"))
    await w.child(("recordGroups", "g"), ("records", "c"))
    await w.child(("records", "c"), ("records", "r"))
    await w.edge("permission", ("users", "u"), ("records", "r"), type="USER", role="READER")


async def _elsewhere(make) -> None:
    """Commit ``make()`` on connections of its own while a check's unit is open, as another request would (in the check's own context a unit cannot open
    inside another)."""
    ctx = contextvars.copy_context()
    ctx.run(uow_module._current_tx.set, None)
    await asyncio.get_running_loop().create_task(make(), context=ctx)


async def _move_grant(w: World, pg_db) -> None:
    """Committed between two statements of a check: the grant on R becomes one on C."""
    async def move() -> None:
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND to_id = 'r'", w.org), write=True)
        await w.edge("permission", ("users", "u"), ("records", "c"), type="USER", role="READER")
    await _elsewhere(move)


async def test_a_check_reads_one_state_a_grant_moved_between_its_reads_opens_nothing_neither_state_opens(w: World, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Grants read per node come from the check's one snapshot: a check that read R's grant before the move and C's after it would join two states and open R."""
    await _moved_grant_world(w)
    assert await w.allowed("u", "r") == set()                         # before: R granted, C not
    see, calls = access_module.Grants.see, []

    async def moved_after_the_first_read(self, tx, org, ids) -> None:
        await see(self, tx, org, ids)
        calls.append(list(ids))
        if len(calls) == 1:
            await _move_grant(w, pg_db)
    monkeypatch.setattr(access_module.Grants, "see", moved_after_the_first_read)
    assert await w.allowed("u", "r") == set()
    assert len(calls) > 1                                              # the move landed between the check's grant reads
    monkeypatch.setattr(access_module.Grants, "see", see)
    assert await w.allowed("u", "r") == set()                         # after: C granted, R not
    await w.edge("permission", ("users", "u"), ("records", "r"), type="USER", role="READER")
    assert await w.allowed("u", "r") == {"r"}                         # both granted: the world does open R


async def test_a_check_reads_one_state_a_membership_swapped_after_the_gate_opens_nothing(w: World, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate (who the user is) and the grants are one snapshot: a group the user left, granted after the gate was read, opens nothing."""
    await w.nodes("groups", {"_key": "grp"})
    await w.nodes("records", rec("r"))
    await w.member("u", "grp")
    gate, swapped = type(w.p)._gate_rows, []

    async def swapped_after_the_gate(self, tx, org, user_key) -> tuple | None:
        out = await gate(self, tx, org, user_key)

        async def swap() -> None:
            await pg_db.run(lambda t: t.execute("DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND from_id = 'u' AND to_id = 'grp'", w.org), write=True)
            await w.edge("permission", ("groups", "grp"), ("records", "r"), type="GROUP", role="READER")
        if not swapped:
            swapped.append(True)
            await _elsewhere(swap)
        return out
    monkeypatch.setattr(type(w.p), "_gate_rows", swapped_after_the_gate)
    assert await w.allowed("u", "r") == set()                          # before: a member, no grant; after: a grant, no member
    assert swapped, "the gate was not read through _gate_rows"
    monkeypatch.setattr(type(w.p), "_gate_rows", gate)
    assert await w.allowed("u", "r") == set()
    await w.member("u", "grp")
    assert await w.allowed("u", "r") == {"r"}


async def test_a_check_inside_a_writable_transaction_reads_every_grant_in_one_statement(w: World, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writable transaction reads at read committed, statement by statement: its check reads the grants whole, once, so a grant moved during the check cannot join
    two states."""
    await _moved_grant_world(w)
    see, calls = access_module.Grants.see, []

    async def moved_after_the_first_read(self, tx, org, ids) -> None:
        await see(self, tx, org, ids)
        calls.append(self.probing)
        if len(calls) == 1:
            await _move_grant(w, pg_db)
    monkeypatch.setattr(access_module.Grants, "see", moved_after_the_first_read)
    tid = await w.p.begin_transaction([], [])
    try:
        assert set((await w.p.check_access("u", w.org, node_ids=["r"], transaction=tid)).node_ids) == set()
    finally:
        await w.p.rollback_transaction(tid)
    assert calls and not any(calls)                                    # every grant listed up front, none read per node


async def test_a_writable_transactions_check_reads_the_users_and_the_linked_accounts_grants_as_one_state(w: World, pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a writable transaction (read committed: a snapshot per statement) the grants are listed up front. The user's own grant on R and a source account's
    grant on R's parent C are read as one state: a move of the one grant from the user on R to the linked account on C, committed right after the user's
    own grants were read, must not leave both in the list (R opens only when R and C are both granted)."""
    await _moved_grant_world(w)
    await w.nodes("users", {"_key": "src"})
    await w.edge("authenticatedAs", ("users", "u"), ("users", "src"), connectorId=APP)
    fetch, moved = uow_module.Tx.fetch, []

    async def move() -> None:
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND to_id = 'r'", w.org), write=True)
        await w.edge("permission", ("users", "src"), ("records", "c"), type="USER", role="READER")

    async def moved_after_the_users_grants(self, sql: str, *args: object) -> list:
        rows = await fetch(self, sql, *args)
        if not moved and ("pipeshub:graph.access_grant_edges" in sql or "pipeshub:graph.access_grants_all" in sql):
            moved.append(sql.split("*/")[0])
            await _elsewhere(move)
        return rows
    monkeypatch.setattr(uow_module.Tx, "fetch", moved_after_the_users_grants)
    tid = await w.p.begin_transaction([], [])
    try:
        assert set((await w.p.check_access("u", w.org, node_ids=["r"], transaction=tid)).node_ids) == set()
    finally:
        await w.p.rollback_transaction(tid)
    assert moved                                                       # the move landed right after the user's own grants were read
    monkeypatch.setattr(uow_module.Tx, "fetch", fetch)
    assert await w.allowed("u", "r") == set()                         # after: C granted through the account, R not
    await w.edge("permission", ("users", "u"), ("records", "r"), type="USER", role="READER")
    assert await w.allowed("u", "r") == {"r"}                         # both: the world does open R
