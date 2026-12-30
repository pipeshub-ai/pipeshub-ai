"""Users, orgs, the people behind an app, groups, roles and source-account links on PostgreSQL, against a real database.

The rules are those of ``Neo4jProvider``: the org is the ambient one, an email compares case-insensitively, an inactive user is still a user,
a user is an org member by an ``ENTITY=ORGANIZATION`` edge to the org's own node, a link to a source account is one per connector. What these
methods write feeds the access check, which is asked at the end.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core import org_context
from app.core.org_context import MissingOrgContext, OrgMismatch, SystemContextNotAllowed
from app.models.entities import (
    AppRole,
    AppUser,
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.in_memory_config import InMemoryConfigService

from .test_access import APP, World, rec

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


def _org() -> str:
    return uuid.uuid4().hex[:24]


@pytest.fixture
async def w(pg_provider, pg_db, org_ctx) -> AsyncIterator[World]:
    org = _org()
    with org_ctx(org):
        world = World(pg_provider, org)
        await world.nodes("organizations", {"_key": org, "isActive": True, "accountType": "enterprise"})
        await world.nodes("apps", {"_key": APP, "type": "JIRA", "isActive": True, "createdBy": "uid-creator"})
        await world.edge("orgAppRelation", ("organizations", org), ("apps", APP))
        yield world
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def member(w: World, key: str, **doc: object) -> None:
    await w.nodes("users", {"_key": key, **doc})
    await w.edge("belongsTo", ("users", key), ("organizations", w.org), entityType="ORGANIZATION")


async def test_a_user_is_found_by_user_id_and_by_email_whatever_the_case_active_or_not(w: World) -> None:
    await w.nodes("users", {"_key": "k1", "userId": "uid-1", "email": "Ann@Example.com", "isActive": False, "fullName": "Ann"})
    p = w.p
    assert (await p.get_user_by_user_id("uid-1"))["_key"] == "k1"
    assert await p.get_user_by_user_id("nope") is None
    got = await p.get_user_by_email("aNN@example.COM", org_id=w.org)
    assert got is not None and got.id == "k1" and got.is_active is False        # an inactive user is still a user
    assert await p.get_user_by_email("someone@else.com", org_id=w.org) is None


async def test_a_user_row_whose_own_org_id_is_another_org_or_blank_is_not_found_by_email(w: World) -> None:
    # Explain finds its viewer this way (ExplainService._in_org): the partition alone does not make a row this org's user, as on the
    # other stores, which filter on the user's own orgId.
    await w.nodes("users", {"_key": "mine", "userId": "uid-m", "email": "m@x.com"},
                  {"_key": "foreign", "userId": "uid-f", "email": "f@x.com", "orgId": "another-org"},
                  {"_key": "blank", "userId": "uid-b", "email": "b@x.com", "orgId": ""})
    p = w.p
    found = await p.get_users_by_emails(["m@x.com", "f@x.com", "b@x.com"], org_id=w.org)
    assert {e: u.id for e, u in found.items()} == {"m@x.com": "mine"}
    assert (await p.get_user_by_email("m@x.com", org_id=w.org)).id == "mine"
    assert await p.get_user_by_email("f@x.com", org_id=w.org) is None
    assert await p.get_user_by_email("b@x.com", org_id=w.org) is None


async def test_users_listed_for_an_org_are_its_members_by_edge_and_active_unless_asked(w: World) -> None:
    await member(w, "on", userId="a", isActive=True, email="on@x.com")
    await member(w, "off", userId="b", isActive=False, email="off@x.com")
    await w.nodes("users", {"_key": "stray", "userId": "c", "isActive": True, "email": "stray@x.com"})           # no org edge
    await w.nodes("organizations", {"_key": "someone-elses-org"})
    await w.nodes("users", {"_key": "elsewhere", "isActive": True})
    await w.edge("belongsTo", ("users", "elsewhere"), ("organizations", "someone-elses-org"), entityType="ORGANIZATION")
    assert {u["_key"] for u in await w.p.get_users(w.org)} == {"on"}
    assert {u["_key"] for u in await w.p.get_users(w.org, active=False)} == {"on", "off"}
    assert await w.p.get_users(_org()) == []                                      # another org's id reads nothing


async def test_a_failed_user_read_is_no_users_unless_asked_to_raise(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that must not read a failure as an empty org (the org gate's cleanup, a connector's ACL targets) asks to raise."""
    await member(w, "on", userId="a", isActive=True, email="on@x.com")
    rows = w.p._id_rows

    async def users_down(sql: str, *a: object, **k: object) -> list:
        if "pipeshub:graph.get_users" in sql:
            raise RuntimeError("store down")
        return await rows(sql, *a, **k)
    monkeypatch.setattr(w.p, "_id_rows", users_down)
    assert await w.p.get_users(w.org) == []
    with pytest.raises(RuntimeError):
        await w.p.get_users(w.org, raise_on_error=True)


async def test_organization_users_page_search_count_and_leave_out_service_accounts(w: World) -> None:
    for i, name in enumerate(["Cara", "Abe", "Bea", "Dan"]):
        await member(w, f"u{i}", userId=f"id{i}", fullName=name, email=f"{name.lower()}@x.com", isActive=True)
    await member(w, "svc", userId="idsvc", fullName="Bot", email="bot@service.pipeshub.internal", isActive=True, kind="service")
    await member(w, "inactive", userId="idin", fullName="Zed", email="zed@x.com", isActive=False)
    rows, total = await w.p.get_organization_users(w.org, page=1, limit=2)
    assert [r["name"] for r in rows] == ["Abe", "Bea"] and total == 4
    rows, total = await w.p.get_organization_users(w.org, page=2, limit=2)
    assert [r["name"] for r in rows] == ["Cara", "Dan"] and total == 4
    rows, total = await w.p.get_organization_users(w.org, search="BEA@")
    assert [r["name"] for r in rows] == ["Bea"] and total == 1                    # case-insensitive, on name or email
    rows, total = await w.p.get_organization_users(w.org, include_service_accounts=True)
    assert total == 5 and "Bot" in {r["name"] for r in rows}
    assert await w.p.get_organization_users(_org()) == ([], 0)


async def test_organization_users_with_emails_hidden_match_and_count_by_name_only(w: World) -> None:
    await member(w, "a1", fullName="Ann Lee", email="zed@x.com", isActive=True)
    await member(w, "a2", fullName="zed.roe@x.com", email="zed.roe@x.com", isActive=True)      # the address stored as the name
    assert (await w.p.get_organization_users(w.org, search="zed"))[1] == 2                     # while shown
    for text in ("zed", "x.com", "ZED@x.com"):
        assert await w.p.get_organization_users(w.org, search=text, match_email=False) == ([], 0)
    rows, total = await w.p.get_organization_users(w.org, search="ANN", match_email=False)
    assert [r["name"] for r in rows] == ["Ann Lee"] and total == 1
    assert (await w.p.get_organization_users(w.org, match_email=False))[1] == 2                # no search: everyone


async def test_find_users_matches_a_person_by_email_or_name_words(w: World) -> None:
    await member(w, "a1", fullName="Ann  Lee", email="ann@x.com", firstName="Ann", lastName="Lee")
    await member(w, "a2", fullName="Ann Lee", email="ann@x.com")                         # the same person twice (two nodes)
    await member(w, "b1", fullName="Bob Stone", email="bob@x.com")
    assert {r["id"] for r in await w.p.find_users(w.org, "ANN@x.com")} == {"a1", "a2"}
    assert {r["id"] for r in await w.p.find_users(w.org, "bob")} == {"b1"}
    assert await w.p.find_users(w.org, "ann lee", limit=1) != []
    assert await w.p.find_users(w.org, "") == [] and await w.p.find_users(_org(), "ann") == []


async def test_find_users_with_emails_hidden_matches_no_address_and_no_local_part(w: World) -> None:
    await member(w, "a1", fullName="Ann Lee", email="zed@x.com")
    assert {r["id"] for r in await w.p.find_users(w.org, "zed")} == {"a1"}              # the local part, while shown
    assert await w.p.find_users(w.org, "ZED@x.com", match_email=False) == []
    assert await w.p.find_users(w.org, "zed", match_email=False) == []
    assert {r["id"] for r in await w.p.find_users(w.org, "ann", match_email=False)} == {"a1"}


async def test_the_orgs_and_their_apps(w: World, org_ctx) -> None:
    await w.nodes("apps", {"_key": "off", "type": "SLACK", "isActive": False})
    await w.edge("orgAppRelation", ("organizations", w.org), ("apps", "off"))
    assert [o["_key"] for o in await w.p.get_all_orgs()] == [w.org]
    assert await w.p.get_all_orgs(is_external=True) == []
    assert {a["_key"] for a in await w.p.get_org_apps(w.org)} == {APP}
    assert {a["_key"] for a in await w.p.get_org_apps(w.org, active_only=False)} == {APP, "off"}
    assert {a["_key"] for a in await w.p.get_org_apps(w.org, active_only=False, app_type="SLACK")} == {"off"}
    assert await w.p.get_org_apps(_org()) == []
    assert await w.p.get_account_type(w.org) == "enterprise" and await w.p.get_account_type(w.org, is_external=True) is None
    assert await w.p.get_account_type(_org()) is None
    token = org_context.push(None)
    try:
        with org_context.system("test.orgs"):
            assert w.org in {o["_key"] for o in await w.p.get_all_orgs()}                # every org, through the vetted read
    finally:
        org_context.pop(token)


async def test_graph_keys_by_user_ids_name_every_missing_user(w: World) -> None:
    await w.nodes("users", {"_key": "k1", "userId": "uid-1"})
    assert await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-1"], w.org, chunk_size=10) == {"uid-1": "k1"}
    with pytest.raises(ValueError, match="uid-2"):
        await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-1", "uid-2"], w.org, chunk_size=10)
    assert await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-1", "uid-2"], w.org, chunk_size=10, allow_missing=True) == {"uid-1": "k1"}


async def test_the_people_behind_an_app_are_the_orgs_members_linked_to_it(w: World) -> None:
    await member(w, "m", userId="um", email="m@x.com")
    await w.nodes("users", {"_key": "guest", "userId": "ug", "email": "g@x.com"})
    await w.edge("userAppRelation", ("users", "m"), ("apps", APP), sourceUserId="src-m")
    await w.edge("userAppRelation", ("users", "guest"), ("apps", APP))
    got = {u["_key"]: u for u in await w.p.get_app_users(w.org, APP)}
    assert set(got) == {"m"} and got["m"]["sourceUserId"] == "src-m" and got["m"]["appName"] == "JIRA"          # a guest has no org edge: as on Neo4j, not listed
    assert (await w.p.get_user_by_source_id("src-m", APP)).id == "m"
    assert await w.p.get_user_by_source_id("src-m", "other-app") is None
    await w.edge("userAppRelation", ("users", "m"), ("apps", "ghost-app"), sourceUserId="src-ghost")             # an edge to an app that is not there
    assert await w.p.get_user_by_source_id("src-ghost", "ghost-app") is None
    assert (await w.p.get_app_creator_user(APP)) is None                                    # created by a user that is not there
    await w.nodes("users", {"_key": "creator", "userId": "uid-creator", "email": "c@x.com"})
    assert (await w.p.get_app_creator_user(APP)).id == "creator"
    assert await w.p.get_app_users(_org(), APP) == []


async def test_the_app_user_links_include_guests_but_not_another_orgs_or_connectors(w: World, org_ctx, pg_db) -> None:
    await member(w, "m", userId="um", email="m@x.com")
    await w.nodes("users", {"_key": "guest", "userId": "ug", "email": "g@x.com"}, {"_key": "unnamed"}, {"_key": "elsewhere"})       # a guest has no org edge
    await w.nodes("apps", {"_key": "app2", "type": "JIRA", "isActive": True})
    await w.edge("userAppRelation", ("users", "m"), ("apps", APP), sourceUserId="src-m")
    await w.edge("userAppRelation", ("users", "guest"), ("apps", APP), sourceUserId="src-guest")
    await w.edge("userAppRelation", ("users", "unnamed"), ("apps", APP))                                    # a link the source names no user for
    await w.edge("userAppRelation", ("users", "elsewhere"), ("apps", "app2"), sourceUserId="src-else")     # another connector
    await w.nodes("people", {"_key": "person"})
    await w.edge("userAppRelation", ("people", "person"), ("apps", APP), sourceUserId="src-person")        # an external collaborator is no user
    other = _org()
    token = org_context.push(None)
    try:
        with org_ctx(other):
            theirs = World(w.p, other)
            await theirs.nodes("users", {"_key": "stranger"})
            await theirs.nodes("apps", {"_key": APP, "type": "JIRA", "isActive": True})
            await theirs.edge("userAppRelation", ("users", "stranger"), ("apps", APP), sourceUserId="src-stranger")      # another org
    finally:
        org_context.pop(token)
    assert {link["id"]: link["sourceUserId"] for link in await w.p.get_app_user_links(w.org, APP)} == {"m": "src-m", "guest": "src-guest"}
    assert {link["id"]: link["email"] for link in await w.p.get_app_user_links(w.org, APP)} == {"m": "m@x.com", "guest": "g@x.com"}
    assert {u["_key"] for u in await w.p.get_app_users(w.org, APP)} == {"m"}                                  # the members-only read is as it was
    assert await w.p.get_app_user_links(_org(), APP) == []
    token = org_context.push(None)                                                                            # the other org's rows go too
    try:
        with org_ctx(other):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", other), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", other), write=True)
    finally:
        org_context.pop(token)


def app_user(email: str, key: str, *, guest: bool = False, active: bool = False) -> AppUser:
    return AppUser(app_name=Connectors.JIRA, connector_id=APP, id=key, source_user_id=f"src-{key}", email=email, full_name=key, is_guest=guest, is_active=active)


async def test_synced_users_are_created_inactive_members_unless_guests_and_reused_by_email(w: World) -> None:
    await member(w, "existing", userId="ue", email="Old@X.com", isActive=True)
    await w.nodes("users", {"_key": "healme", "email": "healed@x.com", "isActive": False})
    await w.edge("belongsTo", ("users", "healme"), ("organizations", w.org), entityType="ORGANIZATION")        # an earlier sync made a guest a member
    await w.p.batch_upsert_app_users([app_user("old@x.com", "n1"), app_user("new@x.com", "n2"), app_user("NEW@x.com", "n3"),
                                      app_user("guest@x.com", "n4", guest=True), app_user("healed@x.com", "n5", guest=True)], org_id=w.org)
    users = {u["email"].lower(): u for u in await w.p.get_all_documents("users")}
    assert set(users) == {"old@x.com", "new@x.com", "guest@x.com", "healed@x.com"}       # case-insensitive: no second node for an address
    assert users["new@x.com"]["isActive"] is False and users["new@x.com"]["orgId"] == w.org
    assert users["old@x.com"]["_key"] == "existing"
    members = {u["_key"] for u in await w.p.get_users(w.org, active=False)}
    assert members == {"existing", "n2"}                                               # a guest is no member, and a healed one lost the edge
    linked = {u["_key"]: u["sourceUserId"] for u in await w.p.get_app_users(w.org, APP)}
    assert linked == {"existing": "src-n1", "n2": "src-n3"}                                  # the members; a guest is linked to the app but is no member
    assert {e["from_id"] for e in await w.p.get_edges_to_node(f"apps/{APP}", "userAppRelation")} == {"existing", "n2", "n4", "healme"}
    await w.p.batch_upsert_app_users([], org_id=w.org)                                                 # nothing to do


async def test_synced_users_are_looked_up_by_the_vetted_email_read_and_the_statement_for_an_address_out_of_its_bounds(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from .test_kg_lookups import spy
    await member(w, "existing", userId="ue", email="Old@X.com", isActive=True)
    sent = spy(monkeypatch)
    await w.p.batch_upsert_app_users([app_user("old@x.com", "n1"), app_user("new@x.com", "n2")], org_id=w.org)
    assert "users_by_email_vetted" in sent and "users_by_email" not in sent
    assert {u["email"].lower(): u["_key"] for u in await w.p.get_all_documents("users")}["old@x.com"] == "existing"          # found, not duplicated
    sent.clear()
    await w.p.batch_upsert_app_users([app_user("e" * 1001 + "@x.com", "n3")], org_id=w.org)
    assert "users_by_email" in sent and "users_by_email_vetted" not in sent
    sent.clear()
    many = [f"u{i}@x.com" for i in range(1000)] + ["old@x.com"]          # past the function's bound: one statement, one snapshot, not two chunks
    rows = await w.p._users_by_email_rows(w.org, many, None)
    assert sent == ["users_by_email"] and {r["email"]: r["id"] for r in rows} == {"old@x.com": "existing"}
    await member(w, "b-dup", userId="ub", email="Dup@X.com", isActive=True)
    await member(w, "a-dup", userId="ua", email="dup@x.com", isActive=True)
    for emails in (["dup@x.com"], [*(f"u{i}@x.com" for i in range(1000)), "dup@x.com"]):          # the vetted read, then the statement
        assert [r["id"] for r in await w.p._users_by_email_rows(w.org, emails, None) if r["email"] == "dup@x.com"] == ["a-dup", "b-dup"]


async def test_a_source_account_already_linked_to_one_of_two_users_sharing_an_address_keeps_that_link(w: World) -> None:
    await member(w, "a-dup", userId="ua", email="dup@x.com", isActive=True)
    await member(w, "b-dup", userId="ub", email="Dup@X.com", isActive=True)
    await w.edge("userAppRelation", ("users", "b-dup"), ("apps", APP), sourceUserId="src-linked")
    await w.p.batch_upsert_app_users([app_user("dup@x.com", "linked")], org_id=w.org)          # source account src-linked, already linked to b-dup
    links = {(r["id"], r["sourceUserId"]) for r in await w.p.get_app_user_links(w.org, APP)}
    assert ("b-dup", "src-linked") in links and not any(i == "a-dup" for i, _ in links)          # kept, and never linked to a second user
    await w.p.batch_upsert_app_users([app_user("dup@x.com", "fresh")], org_id=w.org)           # an account with no link takes the first by id
    assert ("a-dup", "src-fresh") in {(r["id"], r["sourceUserId"]) for r in await w.p.get_app_user_links(w.org, APP)}


async def test_a_guest_linked_to_one_of_two_users_sharing_an_address_loses_only_that_users_membership(w: World) -> None:
    for key in ("a-g", "b-g"):
        await w.nodes("users", {"_key": key, "email": "g@x.com", "isActive": False})
        await w.edge("belongsTo", ("users", key), ("organizations", w.org), entityType="ORGANIZATION")
    await w.edge("userAppRelation", ("users", "b-g"), ("apps", APP), sourceUserId="src-gst")
    await w.p.batch_upsert_app_users([app_user("g@x.com", "gst", guest=True)], org_id=w.org)          # the guest's source account is linked to b-g
    members = {e["from_id"] for e in await w.p.get_edges_to_node(f"organizations/{w.org}", "belongsTo")}
    assert "a-g" in members and "b-g" not in members                                     # the linked user lost it, not the first by id


async def test_groups_and_roles_round_trip_in_the_ambient_org_whatever_the_model_says(w: World) -> None:
    g = AppUserGroup(app_name=Connectors.JIRA, connector_id=APP, source_user_group_id="ext-g", name="G", org_id="some-other-org")
    r = AppRole(app_name=Connectors.JIRA, connector_id=APP, source_role_id="ext-r", name="R", org_id="some-other-org")
    await w.p.batch_upsert_user_groups([g])
    await w.p.batch_upsert_app_roles([r])
    assert (await w.p.get_document(g.id, "groups"))["orgId"] == w.org and (await w.p.get_document(r.id, "roles"))["orgId"] == w.org
    assert (await w.p.get_user_group_by_external_id(APP, "ext-g")).id == g.id
    assert await w.p.get_user_group_by_external_id("other-app", "ext-g") is None
    assert [x.id for x in await w.p.get_user_groups(APP, w.org)] == [g.id] and await w.p.get_user_groups(APP, _org()) == []
    assert (await w.p.get_app_role_by_external_id(APP, "ext-r")).id == r.id
    await w.edge("belongsTo", ("users", "x"), ("groups", g.id))
    await w.edge("permission", ("users", "x"), ("groups", g.id), type="USER", role="READER")
    assert await w.p.delete_edges_to_groups("x", "users", "permission") == 1
    assert await w.p.get_edge("x", "users", g.id, "groups", "belongsTo") is not None             # other edge collections stay


async def test_a_users_directory_groups_are_theirs_and_those_of_the_account_they_signed_in_as(w: World) -> None:
    await w.nodes("users", {"_key": "me", "userId": "uid-me"}, {"_key": "src", "userId": "uid-src"})
    await w.nodes("groups", {"_key": "mine", "name": "Mine", "externalGroupId": "e1", "connectorId": APP, "connectorName": "JIRA"},
                  {"_key": "theirs", "name": "Theirs", "externalGroupId": "e2", "connectorId": APP, "connectorName": "JIRA"},
                  {"_key": "elsewhere", "name": "Other connector", "externalGroupId": "e3", "connectorId": "app2", "connectorName": "SLACK"})
    await w.member("me", "mine")
    await w.edge("authenticatedAs", ("users", "me"), ("users", "src"), connectorId=APP)
    await w.member("src", "theirs")
    await w.member("src", "elsewhere")
    got = await w.p.get_user_directory_groups("uid-me", w.org)
    assert [(g["externalId"], g["appName"]) for g in got] == [("e1", "JIRA"), ("e2", "JIRA")]         # not the account's groups of another connector
    assert await w.p.get_user_directory_groups("uid-me", w.org, app_names=["SLACK"]) == []
    assert await w.p.get_user_directory_groups("uid-me", _org()) == []


async def test_app_membership_is_create_only_and_the_all_team_edge_is_idempotent(w: World) -> None:
    await w.nodes("users", {"_key": "u1"})
    await w.p.ensure_app_membership("u1", "users", APP, is_external=False, source_user_id="s1")
    await w.p.ensure_app_membership("u1", "users", APP, is_external=True, source_user_id="s2")        # never downgrades a member
    edge = await w.p.get_edge("u1", "users", APP, "apps", "userAppRelation")
    assert edge["isExternalUser"] is False and edge["sourceUserId"] == "s1"
    await w.p.ensure_app_membership("ghost", "users", APP, is_external=False)                        # a missing end creates nothing
    assert await w.p.get_edge("ghost", "users", APP, "apps", "userAppRelation") is None
    await w.p.ensure_team_app_edge(APP, w.org)                                                       # no team yet: nothing
    assert await w.p.get_edge(f"all_{w.org}", "teams", APP, "apps", "userAppRelation") is None
    await w.nodes("teams", {"_key": f"all_{w.org}"})
    await w.p.ensure_team_app_edge("new-app", w.org)
    await w.p.ensure_team_app_edge("new-app", w.org)
    assert await w.p.get_document("new-app", "apps") is not None
    assert len(await w.p.get_edges_from_node(f"teams/all_{w.org}", "userAppRelation")) == 1
    await w.p.ensure_team_app_edge("other", _org())                                                  # another org's team is not this org's
    assert await w.p.get_document("other", "apps") is None


async def test_a_source_account_link_is_one_per_connector_and_refuses_another_org(w: World) -> None:
    await w.nodes("users", {"_key": "c"}, {"_key": "s1"}, {"_key": "s2"})
    await w.p.upsert_authenticated_as("c", "s1", APP, w.org)
    await w.p.upsert_authenticated_as("c", "s2", APP, w.org)                                          # repointed: the stale link goes
    await w.p.upsert_authenticated_as("c", "s2", APP, w.org)
    links = await w.p.get_edges_from_node("users/c", "authenticatedAs")
    assert [(e["to_id"], e["connectorId"], e["orgId"]) for e in links] == [("s2", APP, w.org)]
    await w.p.upsert_authenticated_as("c", "ghost", APP, w.org)                                       # a missing end changes nothing
    assert len(await w.p.get_edges_from_node("users/c", "authenticatedAs")) == 1
    with pytest.raises(OrgMismatch):
        await w.p.upsert_authenticated_as("c", "s1", APP, _org())
    assert await w.p.remove_authenticated_as(APP) is True and await w.p.remove_authenticated_as(APP) is False
    assert await w.p.get_edges_from_node("users/c", "authenticatedAs") == []


async def test_what_identity_writes_feeds_the_access_check(w: World) -> None:
    """A source account's grants open records for the user who signed in as it, until the link is removed; a synced group's members get its grants."""
    await member(w, "me", userId="uid-me", email="me@x.com")
    await w.nodes("users", {"_key": "src"})
    await w.nodes("records", rec("viaLink"), rec("viaGroup"))
    await w.edge("permission", ("users", "src"), ("records", "viaLink"), type="USER", role="READER")
    await w.p.ensure_app_membership("me", "users", APP, is_external=False)
    assert await w.allowed("me", "viaLink", "viaGroup") == set()                                      # a userAppRelation alone does not open a record
    await w.p.upsert_authenticated_as("me", "src", APP, w.org)
    assert await w.allowed("me", "viaLink", "viaGroup") == {"viaLink"}
    await w.p.remove_authenticated_as(APP)
    assert await w.allowed("me", "viaLink") == set()
    g = AppUserGroup(app_name=Connectors.JIRA, connector_id=APP, source_user_group_id="e", name="G")
    await w.p.batch_upsert_user_groups([g])
    await w.member("me", g.id)
    await w.edge("permission", ("groups", g.id), ("records", "viaGroup"), type="GROUP", role="READER")
    assert await w.allowed("me", "viaGroup") == {"viaGroup"}
    assert [a["_key"] for a in await w.p.get_user_apps("me")] == [APP]


CALLS = [
    ("get_user_by_user_id", ("u",)), ("get_user_by_email", ("a@b.c",)), ("get_users_by_emails", (["a@b.c"],)), ("get_org_apps", ("o",)), ("get_account_type", ("o",)), ("get_users", ("o",)),
    ("get_organization_users", ("o",)), ("find_users", ("o", "x")), ("get_graph_user_keys_by_mongo_user_ids", (["u"], "o")), ("get_user_by_source_id", ("s", "c")),
    ("get_app_users", ("o", "c")), ("get_app_user_links", ("o", "c")), ("batch_upsert_app_users", ([app_user("a@b.c", "k")],)), ("get_user_group_by_external_id", ("c", "e")),
    ("get_user_groups", ("c", "o")), ("get_user_directory_groups", ("u", "o")), ("get_app_role_by_external_id", ("c", "e")),
    ("batch_upsert_user_groups", ([AppUserGroup(app_name=Connectors.JIRA, connector_id="c", source_user_group_id="e", name="G")],)),
    ("delete_edges_to_groups", ("u", "users", "permission")), ("ensure_app_membership", ("u", "users", "c")),
    ("ensure_team_app_edge", ("c", "o")), ("upsert_authenticated_as", ("a", "b", "c", "o")), ("remove_authenticated_as", ("c",)),
    ("get_user_apps", ("u",)),
    ("add_user_to_all_team", ("o", "u")), ("ensure_all_team_with_users", ("o",)), ("check_api_toolset_in_use", ("i",)), ("check_mcp_instance_in_use", ("i",)), ("get_agents_using_mcp_instance", ("i", "o")),
    ("check_toolset_instance_in_use", ("i",)), ("check_connector_name_uniqueness", ("n", "team", "o", "u", "apps")),
    ("count_connector_instances_by_scope", ("apps", "team")),
    ("get_agent", ("a",)), ("get_agents_by_model_key", ("o", "m")), ("get_agents_by_web_search_provider", ("o", "p")),
    ("get_all_agents", ("u", "o")), ("update_agent", ("a", {"name": "n"}, "u", "o")), ("delete_agent", ("a", "u", "o")),
]


@pytest.mark.parametrize(("name", "args"), CALLS, ids=[c[0] for c in CALLS])
async def test_no_org_is_an_error_even_where_a_failed_read_answers_a_default(pg_provider, name: str, args: tuple) -> None:
    kwargs = ({"is_external": False} if name == "ensure_app_membership" else {"chunk_size": 10} if name == "get_graph_user_keys_by_mongo_user_ids"
              else {"org_id": "o"} if name in ("get_users_by_emails", "get_user_by_email", "batch_upsert_app_users") else {})
    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args, **kwargs)
    with org_context.system("test.no-org"), pytest.raises((SystemContextNotAllowed, MissingOrgContext)):
        await getattr(pg_provider, name)(*args, **kwargs)


async def test_two_connectors_of_one_creator_and_source_account_are_two_links(w: World) -> None:
    await w.nodes("users", {"_key": "c"}, {"_key": "s"})
    await w.nodes("apps", {"_key": "app2", "type": "SLACK", "isActive": True})
    await w.p.upsert_authenticated_as("c", "s", APP, w.org)
    await w.p.upsert_authenticated_as("c", "s", "app2", w.org)
    assert sorted(e["connectorId"] for e in await w.p.get_edges_from_node("users/c", "authenticatedAs")) == sorted([APP, "app2"])
    await w.p.upsert_authenticated_as("c", "s", APP, w.org)                                  # touching one leaves the other
    assert len(await w.p.get_edges_from_node("users/c", "authenticatedAs")) == 2
    assert await w.p.remove_authenticated_as(APP) is True
    assert [e["connectorId"] for e in await w.p.get_edges_from_node("users/c", "authenticatedAs")] == ["app2"]
    # the same through the generic writer, as the conformance loader and a connector write them
    await w.p.batch_create_edges([{"from_id": "c", "from_collection": "users", "to_id": "s", "to_collection": "users", "connectorId": "app3"},
                                  {"from_id": "c", "from_collection": "users", "to_id": "s", "to_collection": "users", "connectorId": "app4"}], "authenticatedAs")
    assert len(await w.p.get_edges_from_node("users/c", "authenticatedAs")) == 3


async def test_graph_keys_by_user_ids_only_name_users_of_the_org_asked(w: World) -> None:
    await w.nodes("users", {"_key": "k1", "userId": "uid-1"})
    await w.p.batch_upsert_nodes([{"_key": "k2", "userId": "uid-2", "orgId": "someone-else"}], "users")
    assert await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-1"], w.org, chunk_size=10) == {"uid-1": "k1"}
    with pytest.raises(ValueError, match="uid-2"):
        await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-1", "uid-2"], w.org, chunk_size=10)
    for no_org in (None, ""):  # no org asked is refused, never "any user of this graph"
        with pytest.raises(ValueError, match="org_id is required"):
            await w.p.get_graph_user_keys_by_mongo_user_ids(["uid-2"], no_org, chunk_size=10)


async def test_an_address_is_lowered_by_the_database_alone_so_the_stored_and_the_asked_side_agree(w: World) -> None:
    """Python's lower() and the database's can differ on non-ASCII letters (and the database's on its locale): one node per address, whichever agrees."""
    a, b = "\u00c9L\u00c8VE@X.com", "\u00e9l\u00e8ve@x.COM"
    same = await w.p._q(lambda tx: tx.fetchval("SELECT lower($1::text) = lower($2::text)", a, b), None)
    await w.p.batch_upsert_app_users([app_user(a, "n1"), app_user(b, "n2")], org_id=w.org)
    nodes = await w.p.get_all_documents("users")
    assert (len(nodes) == 1) is bool(same)
    assert (await w.p.get_user_by_email(b, org_id=w.org)).id == ("n1" if same else "n2")            # the lookup by address resolves as the batch did
    assert [r["id"] for r in await w.p.find_users(w.org, b)] == (["n1"] if same else ["n2"])


async def test_a_withdrawn_user_gets_the_link_back_when_the_next_listing_shows_the_user(w: World) -> None:
    """The self-healing the withdrawal relies on, through the real processor: save, withdraw, save again."""
    from types import SimpleNamespace

    await member(w, "m", userId="um", email="m@x.com")
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    listed = app_user("m@x.com", "m")

    async def links() -> set[str]:
        return {u.id for u in await processor.get_app_user_links(APP)}

    await processor.on_new_app_users([listed])
    assert await links() == {"m"}
    assert [u.email for u in await processor.get_app_user_links(APP)] == ["m@x.com"]
    await processor.withdraw_app_user_access(APP, [SimpleNamespace(id="m")])
    assert await links() == set()
    await processor.on_new_app_users([listed])                                  # the next listing shows the user again
    assert await links() == {"m"}



async def test_a_new_account_that_takes_an_address_reads_nothing_the_old_one_was_granted(w: World) -> None:
    """A source account deleted and re-created with the same address has a new source id: the PipesHub user keeps
    no grant of this connector written for the old one, after the link moves to the new id. Another user's grant and
    another connector's records stay; ``remove_user_access_to_connector`` runs on PostgreSQL too."""
    await member(w, "m", userId="um", email="m@x.com")
    await member(w, "k", userId="uk", email="k@x.com")
    await w.nodes("apps", {"_key": "other-app", "type": "JIRA", "isActive": True})
    await w.nodes("records", rec("mine"), rec("kept"), {**rec("elsewhere"), "connectorId": "other-app"})
    for target in (("records", "mine"), ("records", "elsewhere")):
        await w.edge("permission", ("users", "m"), target, type="USER", role="READER")
    await w.edge("permission", ("users", "k"), ("records", "kept"), type="USER", role="READER")
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    await processor.on_new_app_users([app_user("m@x.com", "m"), app_user("k@x.com", "k")])
    assert await w.allowed("m", "mine") == {"mine"}

    renewed = app_user("m@x.com", "m").model_copy(update={"source_user_id": "src-m-new"})
    await processor.on_new_app_users([renewed, app_user("k@x.com", "k")])

    assert {u.source_user_id for u in await processor.get_app_user_links(APP)} == {"src-m-new", "src-k"}
    assert await w.allowed("m", "mine", "kept") == set()
    assert await w.allowed("k", "kept") == {"kept"}
    targets = {e["_to"] for e in await w.p.get_edges_from_node("users/m", "permission")}
    assert "records/elsewhere" in targets and "records/mine" not in targets


async def test_a_link_already_rewritten_to_the_new_account_still_takes_the_old_accounts_grants(w: World) -> None:
    """The link was moved to the new id by a write that skipped the check (an earlier release linked by address
    alone): the id this connector last linked the address to tells the change of hands."""
    await member(w, "m", userId="um", email="m@x.com")
    await w.nodes("records", rec("mine"))
    await w.edge("permission", ("users", "m"), ("records", "mine"), type="USER", role="READER")
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    await processor.on_new_app_users([app_user("m@x.com", "m")])
    renewed = app_user("m@x.com", "m").model_copy(update={"source_user_id": "src-m-new"})
    await w.p.batch_upsert_app_users([renewed], org_id=w.org)
    assert await w.allowed("m", "mine") == {"mine"}

    await processor.on_new_app_users([renewed])

    assert await w.allowed("m", "mine") == set()


@pytest.mark.skipif(os.environ.get("PERM_SOURCE_ACCOUNTS") == "1",
                    reason="the registry's hand-over; with accounts the address links the new one once the old one is withdrawn (test_source_account_writers)")
async def test_a_group_rewrite_after_an_address_changed_hands_admits_only_the_account_holding_it(w: World) -> None:
    """After the processor saw m@x.com pass to a new account, a group listing the deleted account does not make the
    PipesHub user a member again; the same group listing the new account does."""
    await member(w, "m", userId="um", email="m@x.com")
    await w.nodes("records", rec("doc"))
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    group = AppUserGroup(app_name=Connectors.JIRA, connector_id=APP, source_user_group_id="ext-team", name="Team")
    old, new = app_user("m@x.com", "m"), app_user("m@x.com", "m").model_copy(update={"source_user_id": "src-m-new"})
    await processor.on_new_app_users([old])
    await processor.on_new_user_groups([(group, [old])])
    stored = await w.p.get_user_group_by_external_id(APP, "ext-team")
    await w.edge("permission", ("groups", stored.id), ("records", "doc"), type="GROUP", role="READER")
    assert await w.allowed("m", "doc") == {"doc"}

    await processor.on_new_app_users([new])
    assert await w.allowed("m", "doc") == set()

    await processor.on_new_user_groups([(group, [old])])
    assert await w.allowed("m", "doc") == set()

    await processor.on_new_user_groups([(group, [new])])
    assert await w.allowed("m", "doc") == {"doc"}


async def test_a_user_withdrawn_with_their_grants_reads_nothing_even_through_the_org_team(w: World) -> None:
    """``drop_grants``: the withdrawn user's own grants on the connector's records, groups and roles go with the
    link, so the org's All team passing the gate opens nothing of theirs; another user's grant and another
    connector's records are left alone."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore

    await member(w, "m", userId="um", email="m@x.com")
    await member(w, "k", userId="uk", email="k@x.com")
    await w.nodes("apps", {"_key": "other-app", "type": "JIRA", "isActive": True})
    await w.nodes("records", rec("mine"), rec("kept"), {**rec("elsewhere"), "connectorId": "other-app"})
    await w.nodes("roles", {"_key": "role-1", "connectorId": APP})
    for target in (("records", "mine"), ("roles", "role-1"), ("records", "elsewhere")):
        await w.edge("permission", ("users", "m"), target, type="USER", role="READER")
    await w.edge("permission", ("users", "k"), ("records", "kept"), type="USER", role="READER")
    await w.edge("permission", ("roles", "role-1"), ("records", "kept"), type="ROLE", role="READER")
    await w.nodes("teams", {"_key": f"all_{w.org}"})
    await w.member("m", f"all_{w.org}", coll="teams")
    await w.edge("userAppRelation", ("teams", f"all_{w.org}"), ("apps", APP))           # the gate, open to the org
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    await processor.on_new_app_users([app_user("m@x.com", "m"), app_user("k@x.com", "k")])
    assert await w.allowed("m", "mine", "kept") == {"mine", "kept"}

    await processor.withdraw_app_user_access(APP, [SimpleNamespace(id="m")], drop_grants=True)
    assert await w.allowed("m", "mine", "kept") == set()
    assert await w.allowed("k", "kept") == {"kept"}
    targets = {(e["_to"]) for e in await w.p.get_edges_from_node("users/m", "permission")}
    assert targets == {"records/elsewhere", f"teams/all_{w.org}"}


async def test_withdrawing_the_org_team_from_the_app_leaves_unlinked_users_nothing(w: World) -> None:
    """An All-team edge an earlier release opened for content a source shows to anyone: while it stands, a user with no
    account in the source reads the ORG grant and any grant left on them; once withdrawn, only a linked user reads."""
    import logging
    from unittest.mock import AsyncMock, MagicMock

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore

    await member(w, "m", userId="um", email="m@x.com", isActive=True)
    await member(w, "s", userId="us", email="s@x.com", isActive=True)
    await w.nodes("organizations", {"_key": w.org})
    await w.nodes("records", rec("hers"), rec("left"), rec("public"))
    await w.edge("permission", ("users", "m"), ("records", "hers"), type="USER", role="READER")
    await w.edge("permission", ("users", "s"), ("records", "left"), type="USER", role="READER")
    await w.edge("permission", ("organizations", w.org), ("records", "public"), type="ORG", role="READER")
    await w.nodes("teams", {"_key": f"all_{w.org}"})
    for who in ("m", "s"):
        await w.member(who, f"all_{w.org}", coll="teams")
    # the link decision reads and saves the connector's account state through the config service, which is async
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    await processor.on_new_app_users([app_user("m@x.com", "m")])

    await processor.ensure_team_app_edge(APP)                               # as an earlier release left it
    assert await w.allowed("s", "left", "public") == {"left", "public"}

    await processor.withdraw_team_app_edge(APP)
    assert not await w.p.get_edge(f"all_{w.org}", "teams", APP, "apps", "userAppRelation")
    assert await w.allowed("s", "hers", "left", "public") == set()
    assert await w.allowed("m", "hers", "left", "public") == {"hers", "public"}
    await processor.withdraw_team_app_edge(APP)                               # nothing left to withdraw: no error
    assert await w.allowed("m", "hers", "public") == {"hers", "public"}


async def test_the_configuring_user_reads_through_the_source_account_only_while_it_is_linked(w: World) -> None:
    """The user who configured a connector reads what its source account reads (``authenticatedAs``). The account's grant is
    written by the processor, as a sync writes it: on the account's user, or on its SourceAccount with the source-account
    writers on. Once the account is withdrawn with its grants, the link alone still passes the gate to the ORG grant, except
    with the writers on, where a withdrawn account links nobody. Removing the link, as the Jira Cloud sync does once the
    account is ineligible, leaves them nothing."""
    await w.nodes("organizations", {"_key": w.org})
    await member(w, "admin", userId="u-admin", email="admin@x.com", isActive=True)
    await member(w, "sa", userId="u-sa", email="sa@x.com", isActive=False)
    await w.nodes("records", rec("public"))
    await w.edge("permission", ("organizations", w.org), ("records", "public"), type="ORG", role="READER")
    processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), w.p),
                                            InMemoryConfigService())      # empty: no one listed
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    await processor.on_new_app_users([app_user("sa@x.com", "sa")])
    space = RecordGroup(org_id=w.org, name="Project", external_group_id="project-1", connector_name=Connectors.JIRA, connector_id=APP,
                        group_type=RecordGroupType.DRIVE, inherit_permissions=False)
    await processor.on_new_record_groups([(space, [])])
    own = FileRecord(id=str(uuid.uuid4()), org_id=w.org, record_name="own", record_type=RecordType.FILE,
                     record_group_type=RecordGroupType.DRIVE.value, external_record_group_id="project-1", external_record_id="own-1",
                     version=0, origin=OriginTypes.CONNECTOR.value, connector_name=Connectors.JIRA, connector_id=APP, is_file=True,
                     extension="pdf", mime_type="application/pdf", inherit_permissions=False, rewrite_permissions=True)
    await processor.on_new_records([(own, [Permission(email="sa@x.com", external_id="src-sa", type=PermissionType.READ,
                                                      entity_type=EntityType.USER)])])
    assert await w.allowed("admin", own.id, "public") == set()

    await processor.link_authenticator_to_source_user(APP, "u-admin", "sa@x.com", "src-sa", Connectors.JIRA, presence=Presence.UNKNOWN)
    assert await w.allowed("admin", own.id, "public") == {own.id, "public"}
    assert await processor.get_linked_source_user_id(APP, "u-admin") == "src-sa"      # the account the link points at
    await processor.withdraw_app_user_access(APP, [app_user("sa@x.com", "sa")], drop_grants=True)
    accounts_on = os.environ.get("PERM_SOURCE_ACCOUNTS") == "1"
    assert await w.allowed("admin", own.id, "public") == (set() if accounts_on else {"public"})   # a withdrawn account links nobody
    await processor.unlink_authenticator(APP)
    assert await w.allowed("admin", own.id, "public") == set()


async def test_a_link_written_in_an_open_transaction_is_read_inside_it(w: World) -> None:
    await member(w, "m", userId="um", email="m@x.com")
    txn = await w.p.begin_transaction(read=[], write=[], explicit=True)
    try:
        await w.p.ensure_app_membership("m", "users", APP, is_external=False, source_user_id="src-tx", transaction=txn)
        inside = {link["id"] for link in await w.p.get_app_user_links(w.org, APP, transaction=txn)}
    finally:
        await w.p.rollback_transaction(txn)
    assert inside == {"m"}
    assert await w.p.get_app_user_links(w.org, APP) == []



@pytest.mark.parametrize(("name", "args"), [("get_user_by_email", ("a@b.c",)), ("get_entity_id_by_email", ("a@b.c",)),
                                            ("bulk_get_entity_ids_by_email", (["a@b.c"],)), ("batch_upsert_app_users", ([app_user("a@b.c", "k")],))])
async def test_an_org_argument_of_none_is_refused_even_inside_an_org(w: World, name: str, args: tuple) -> None:
    """These methods require the org: None or empty is an error, never the ambient org by default."""
    for empty in (None, ""):
        with pytest.raises(MissingOrgContext, match="org argument is required"):
            await getattr(w.p, name)(*args, org_id=empty)
