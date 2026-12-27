"""Connector instances and teams on PostgreSQL, against a real database, with the rules of ``Neo4jProvider``: an instance is the org's when its org
node has an edge to it, a personal one is its creator's alone, a team app reaches a user directly or through a team, names compare without case and
surrounding whitespace. Teams feed the access check (a team is a grantee), which is asked at the end.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from app.core import org_context
from app.core.org_context import MissingOrgContext, SystemContextNotAllowed

from .test_access import APP, World, rec
from .test_grants import failing
from .test_identity import _org, member
from .test_identity import w as _identity_world  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
def w(request: pytest.FixtureRequest) -> World:
    return request.getfixturevalue("_identity_world")


async def app(w: World, key: str, *, scope: str = "team", created_by: str = "uid-me", ts: int = 1, org_edge: bool = True, **doc: object) -> None:
    await w.nodes("apps", {"_key": key, "name": key, "type": "SLACK", "scope": scope, "createdBy": created_by, "createdAtTimestamp": ts, **doc})
    if org_edge:
        await w.edge("orgAppRelation", ("organizations", w.org), ("apps", key))


async def test_an_instance_is_the_orgs_only_through_its_org_node_and_a_personal_one_is_its_creators(w: World) -> None:
    await app(w, "team1")
    await app(w, "mine", scope="personal")
    await app(w, "theirs", scope="personal", created_by="uid-other")
    await app(w, "noedge", org_edge=False)
    await w.nodes("organizations", {"_key": "other-org-node"})
    await w.nodes("apps", {"_key": "foreign", "scope": "team"})
    await w.edge("orgAppRelation", ("organizations", "other-org-node"), ("apps", "foreign"))      # related to an org node that is not this org's
    got = {a["_key"] for a in await w.p.get_user_connector_instances("apps", "uid-me", w.org, "team", "personal")}
    assert got == {"team1", "mine"}
    assert await w.p.get_user_connector_instances("apps", "uid-me", _org(), "team", "personal") == []


async def test_filtered_instances_page_count_and_narrow_as_the_listing_does(w: World) -> None:
    await w.nodes("users", {"_key": "me", "userId": "uid-me"})
    await w.nodes("teams", {"_key": "tm"})
    await app(w, "direct", ts=5, isActive=True, isAuthenticated=True, isConfigured=True)
    await app(w, "viaTeam", ts=4, isActive=False)
    await app(w, "notMine", ts=3)
    await app(w, "personal", scope="personal", ts=2)
    await app(w, "kb", ts=1, type="KB")
    await w.edge("userAppRelation", ("users", "me"), ("apps", "direct"))
    await w.member("me", "tm", "teams")
    await w.edge("userAppRelation", ("teams", "tm"), ("apps", "viaTeam"))
    p = w.p

    async def keys(**kw: object) -> list[str]:
        rows, _ = await p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, "uid-me", **kw)
        return [r["_key"] for r in rows]
    assert await keys(scope="team", kb_connector_type="KB") == ["direct", "viaTeam"]                    # a team app the user reaches, newest first, not the KB
    assert await keys(scope="team", is_admin=True, kb_connector_type="KB") == ["direct", "viaTeam", "notMine"]
    assert await keys(scope="personal") == ["personal"]
    assert await keys(kb_connector_type="KB", exclude_kb=False) == ["direct", "viaTeam", "notMine", "personal", "kb"]
    assert await keys(is_active=True) == ["direct"] and await keys(is_authenticated=True) == ["direct"] and await keys(is_configured=True) == ["direct"]
    assert await keys(search="VIAT") == ["viaTeam"] and await keys(search=".*") == []                    # a search is text, not a pattern
    assert await keys(connector_type_filter="KB") == ["kb"] and await keys(allowed_connector_types=["KB"]) == ["kb"]
    rows, total = await p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, "uid-me", skip=1, limit=2, is_admin=True)
    assert [r["_key"] for r in rows] == ["viaTeam", "notMine"] and total == 5
    assert await p.get_filtered_connector_instances("apps", "orgAppRelation", _org(), "uid-me") == ([], 0)
    assert await p.get_filtered_connector_instances("apps", "orgAppRelation", "", "uid-me") == ([], 0)


async def test_the_team_list_has_a_limited_connector_only_for_whom_its_limit_admits(w: World) -> None:
    """accessLimit CREATOR lists a team connector for its creator alone, and only through a link they hold; ORG for every member of its own org,
    linked or not; a limit stored null is no limit. Anyone else's link to a limited connector lists nothing."""
    await w.nodes("users", {"_key": "me", "userId": "uid-me"}, {"_key": "you", "userId": "uid-you"})
    await w.nodes("organizations", {"_key": "elsewhere"})
    await w.edge("belongsTo", ("users", "you"), ("organizations", w.org), entityType="ORGANIZATION")
    await w.edge("belongsTo", ("users", "me"), ("organizations", "elsewhere"), entityType="ORGANIZATION")      # a member of another org only
    await app(w, "mineUnlinked", ts=5, accessLimit="CREATOR")                    # created by uid-me, nobody linked
    await app(w, "mineLimited", ts=4, accessLimit="CREATOR")                     # created by uid-me
    await app(w, "theirsLimited", ts=3, accessLimit="CREATOR", created_by="uid-you")
    await app(w, "orgWide", ts=2, accessLimit="ORG")
    await app(w, "cleared", ts=1, accessLimit=None)
    for who, key in (("me", "mineLimited"), ("me", "theirsLimited"), ("me", "cleared"), ("you", "mineLimited"), ("you", "theirsLimited")):
        await w.edge("userAppRelation", ("users", who), ("apps", key))

    async def keys(user_id: str) -> list[str]:
        rows, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope="team")
        return [r["_key"] for r in rows]
    assert await keys("uid-me") == ["mineLimited", "cleared"]                    # not the creator's link to theirsLimited; me belongs to another org only
    assert await keys("uid-you") == ["theirsLimited", "orgWide"]


async def test_a_limited_team_connector_without_an_org_id_is_listed_for_whom_its_limit_admits(w: World) -> None:
    """A connector from before apps carried an orgId keeps its limit: CREATOR lists it for its creator alone, through their link; ORG names no org, so nobody."""
    await w.nodes("users", {"_key": "me", "userId": "uid-me"}, {"_key": "you", "userId": "uid-you"})
    for who in ("me", "you"):
        await w.edge("belongsTo", ("users", who), ("organizations", w.org), entityType="ORGANIZATION")
    await app(w, "mineBlank", ts=3, accessLimit="CREATOR", orgId=None)          # created by uid-me
    await app(w, "mineEmpty", ts=2, accessLimit="CREATOR", orgId="")
    await app(w, "orgBlank", ts=1, accessLimit="ORG", orgId=None)
    for who in ("me", "you"):
        for key in ("mineBlank", "mineEmpty", "orgBlank"):
            await w.edge("userAppRelation", ("users", who), ("apps", key))

    async def keys(user_id: str) -> list[str]:
        rows, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope="team")
        return [r["_key"] for r in rows]
    assert await keys("uid-me") == ["mineBlank", "mineEmpty"]
    assert await keys("uid-you") == []
    for user_id, reached in (("uid-me", {"mineBlank", "mineEmpty"}), ("uid-you", set())):      # the lists that apply the limit agree
        mine = await w.p.get_user_connector_instances("apps", user_id, w.org, "team", "personal", apply_access_limit=True)
        page, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, limit=100, apply_access_limit=True)
        ours = {"mineBlank", "mineEmpty", "orgBlank"}
        assert {r["_key"] for r in mine} & ours == reached and {r["_key"] for r in page} & ours == reached, user_id


async def test_a_limited_team_connector_is_listed_only_for_the_users_own_row_in_this_org(w: World) -> None:
    """A user counts for an org only through their own row there, whose orgId names it, as on ArangoDB and Neo4j (RULE-L23/L24):
    ``u1``'s row sits in this org's partition but its orgId names another org, so it gets nothing here, though it created ``byU1``
    and holds the membership edge to this org. ``u2``'s own row is this org's: its creator limit admits ``byU2``, and ``orgWide``
    needs the membership edge to this org, which ``u2`` lacks. A connector of the other org is never listed here, whoever created it."""
    await w.nodes("users", {"_key": "u1", "userId": "uid-u1", "orgId": "elsewhere"}, {"_key": "u2", "userId": "uid-u2", "orgId": w.org})
    await w.nodes("organizations", {"_key": "elsewhere"})
    await w.edge("belongsTo", ("users", "u1"), ("organizations", w.org), entityType="ORGANIZATION")
    await w.edge("belongsTo", ("users", "u2"), ("organizations", "elsewhere"), entityType="ORGANIZATION")
    await app(w, "byU1", ts=5, accessLimit="CREATOR", created_by="uid-u1")
    await app(w, "byU2", ts=4, accessLimit="CREATOR", created_by="uid-u2")
    await app(w, "orgWide", ts=3, accessLimit="ORG")
    await app(w, "theirsByU1", ts=2, accessLimit="CREATOR", created_by="uid-u1", orgId="elsewhere")      # another org's connector
    await app(w, "theirsOrgWide", ts=1, accessLimit="ORG", orgId="elsewhere")
    for user in ("u1", "u2"):
        for key in ("byU1", "byU2", "orgWide", "theirsByU1", "theirsOrgWide"):
            await w.edge("userAppRelation", ("users", user), ("apps", key))                                 # only the creator's own link counts on one limited to them

    async def keys(user_id: str) -> list[str]:
        rows, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, user_id, scope="team")
        return [r["_key"] for r in rows]
    assert await keys("uid-u1") == []
    assert await keys("uid-u2") == ["byU2"]


async def test_the_connectors_page_lists_a_limited_connector_for_whom_its_limit_admits(w: World) -> None:
    """``GET /connectors/active``, ``/inactive`` (``get_user_connector_instances``) and ``/``, ``/configured``, ``/agents/active``,
    ``/user-access/mine`` (``get_filtered_connector_instances``) for a member: a limited connector only when it is of the request's org and its
    limit names them (CREATOR its creator, with no link to it either, ORG a member by the edge to that org, any other value nobody); an
    unlimited one as before. The limit is judged on the user's own row in this org only (its orgId names it). With the limit not applied (an
    admin) every one of the org is listed. ``eve``'s own orgId is this org but her membership edge is to another; ``uone`` is the reverse, so no limit
    admits either of them (RULE-L23/L24)."""
    await w.nodes("organizations", {"_key": "elsewhere"})
    users = {"ann": w.org, "bob": w.org, "eve": w.org, "uone": "elsewhere"}
    await w.nodes("users", *({"_key": n, "userId": f"uid-{n}", "orgId": org} for n, org in users.items()))
    for n in users:
        await w.edge("belongsTo", ("users", n), ("organizations", "elsewhere" if n == "eve" else w.org), entityType="ORGANIZATION")
    await app(w, "open", ts=7)
    await app(w, "byAnn", ts=6, accessLimit="CREATOR", created_by="uid-ann")
    await app(w, "orgWide", ts=5, accessLimit="ORG")
    await app(w, "cleared", ts=4, accessLimit=None)
    await app(w, "junk", ts=3, accessLimit="SOMEONE")
    await app(w, "foreign", ts=2, accessLimit="ORG", orgId="elsewhere")                # linked to this org, stamped another
    await app(w, "annPersonal", ts=1, scope="personal", accessLimit="CREATOR", created_by="uid-ann")

    async def listed(user: str, *, limited: bool) -> tuple[set[str], set[str]]:
        mine = await w.p.get_user_connector_instances("apps", f"uid-{user}", w.org, "team", "personal", apply_access_limit=limited)
        page, total = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, f"uid-{user}", limit=100, is_admin=not limited, apply_access_limit=limited)
        assert total == len(page)
        return {a["_key"] for a in mine}, {a["_key"] for a in page}

    team = {"open", "byAnn", "orgWide", "cleared", "junk"}      # not "foreign": a connector belongs to one organization's list, for an admin too
    expected = {"ann": {"open", "byAnn", "orgWide", "cleared", "annPersonal"}, "bob": {"open", "orgWide", "cleared"},
                "eve": {"open", "cleared"}, "uone": {"open", "cleared"}}
    for user, names in expected.items():
        assert await listed(user, limited=True) == (names, names), user
        everything = team | ({"annPersonal"} if user == "ann" else set())
        assert await listed(user, limited=False) == (everything, everything), user
    # an admin's team list with the limit applied: still only what the limit names
    rows, _ = await w.p.get_filtered_connector_instances("apps", "orgAppRelation", w.org, "uid-bob", scope="team", is_admin=True, apply_access_limit=True)
    assert {r["_key"] for r in rows} == {"open", "orgWide", "cleared"}


async def test_a_person_in_two_orgs_is_judged_on_their_node_in_the_request_org(pg_provider, pg_db, org_ctx) -> None:
    """The same userId has a user node in another organization too, a member there and linked there to a team connector. Here the limited
    connectors are listed and reached for this org's node: the creator's and the company one, not someone else's, and nothing of the other org."""
    here, there = World(pg_provider, _org()), World(pg_provider, _org())
    try:
        with org_ctx(there.org):
            await there.nodes("organizations", {"_key": there.org, "isActive": True, "accountType": "enterprise"})
            await member(there, "there", userId="uid-me")
            await app(there, "foreign", ts=9)
            await there.edge("userAppRelation", ("users", "there"), ("apps", "foreign"))
        with org_ctx(here.org):
            await here.nodes("organizations", {"_key": here.org, "isActive": True, "accountType": "enterprise"})
            await member(here, "here", userId="uid-me")
            await app(here, "mineLimited", ts=3, accessLimit="CREATOR", permissionModel="APP_LEVEL")
            await app(here, "orgWide", ts=2, accessLimit="ORG", created_by="uid-you", permissionModel="APP_LEVEL")
            await app(here, "theirsLimited", ts=1, accessLimit="CREATOR", created_by="uid-you", permissionModel="APP_LEVEL", type="CONFLUENCE")
            for key in ("mineLimited", "orgWide", "theirsLimited"):
                await here.nodes("records", rec(f"r-{key}", connectorId=key, virtualRecordId=f"v-{key}", indexingStatus="COMPLETED",
                                                origin="CONNECTOR", recordType="FILE"))
                await here.child(("apps", key), ("records", f"r-{key}"))
                if key != "orgWide":
                    await here.edge("userAppRelation", ("users", "here"), ("apps", key))      # the limit keeps them out of theirsLimited all the same

            rows, _ = await pg_provider.get_filtered_connector_instances("apps", "orgAppRelation", here.org, "uid-me", scope="team")
            assert [r["_key"] for r in rows] == ["mineLimited", "orgWide"]
            context = await pg_provider.get_entity_access_context("uid-me", here.org)
            assert context["user_key"] == "here"
            assert {a["id"] for a in context["apps"]} == {"mineLimited", "orgWide"}
            # search and the record check: the same gate, on this org's node
            assert set(await pg_provider.get_accessible_virtual_record_ids("uid-me", here.org, raise_on_error=True)) == {"v-mineLimited", "v-orgWide"}
            assert set(await pg_provider.get_accessible_connector_types("uid-me", here.org)) == {"SLACK"}
            assert await pg_provider.check_record_access_with_details("uid-me", here.org, "r-orgWide") is not None
            assert await pg_provider.check_record_access_with_details("uid-me", here.org, "r-theirsLimited") is None
    finally:
        for o in (here.org, there.org):
            with org_ctx(o):
                await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
                await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def test_a_failed_connector_list_is_empty_unless_asked_and_another_org_is_never_an_error(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await app(w, "team1")
    lists = {"get_user_connector_instances": ("apps", "uid-me", w.org, "team", "personal"),
             "get_filtered_connector_instances": ("apps", "orgAppRelation", w.org, "uid-me")}
    absent = {"get_user_connector_instances": [], "get_filtered_connector_instances": ([], 0)}
    monkeypatch.setattr(w.p, "_q", failing)
    for name, args in lists.items():
        assert await getattr(w.p, name)(*args) == absent[name]
        with pytest.raises(RuntimeError):                   # a route asks for the failure: [] would read "no connectors"
            await getattr(w.p, name)(*args, raise_on_error=True)
        assert await getattr(w.p, name)(*args[:2], _org(), *args[3:], raise_on_error=True) == absent[name]   # another org: absent, read nothing


async def test_a_connector_name_clashes_by_scope_ignoring_case_and_surrounding_whitespace(w: World) -> None:
    await app(w, "t1", name="  Sales Slack \t")
    await app(w, "p1", scope="personal", name="Mine", created_by="uid-me")
    p = w.p
    assert await p.check_connector_name_exists("apps", " sales slack", "team", org_id=w.org) is True
    assert await p.check_connector_name_exists("apps", "SALES SLACK", "team", org_id=w.org, exclude_connector_id="t1") is False
    assert await p.check_connector_name_exists("apps", "sales slack", "team") is False                       # a team name is looked up under an org
    assert await p.check_connector_name_exists("apps", "sales slack", "team", org_id=_org()) is False
    assert await p.check_connector_name_exists("apps", "mine", "personal", user_id="uid-me") is True
    assert await p.check_connector_name_exists("apps", "mine", "personal", user_id="uid-other") is False
    assert await p.check_connector_name_exists("apps", "mine", "team", org_id=w.org) is False


async def test_connector_status_and_use(w: World) -> None:
    await app(w, "c1", isActive=False, isAgentActive=True)
    await app(w, "c2")
    assert await w.p.batch_update_connector_status("apps", ["c1", "c2", "nope"], is_active=True, is_agent_active=False) == 2
    got = await w.p.get_document("c1", "apps")
    assert got["isActive"] is True and got["isAgentActive"] is False
    assert await w.p.batch_update_connector_status("apps", [], is_active=True, is_agent_active=True) == 0
    await w.nodes("agentKnowledge", {"_key": "k1", "connectorId": "c1"})
    await w.nodes("agentInstances", {"_key": "a1", "name": "Helper"}, {"_key": "a2", "name": "Helper", "createdBy": "me", "isServiceAccount": True, "serviceAccountUserId": "u-svc"}, {"_key": "gone", "name": "Old", "isDeleted": True})
    for a in ("a1", "a2", "gone"):
        await w.edge("agentHasKnowledge", ("agentInstances", a), ("agentKnowledge", "k1"))
    assert sorted(await w.p.check_connector_in_use("c1"), key=lambda a: a["id"]) == [                        # two agents with one name count apart
        {"id": "a1", "name": "Helper", "createdBy": None, "isServiceAccount": False, "serviceAccountUserId": None},
        {"id": "a2", "name": "Helper", "createdBy": "me", "isServiceAccount": True, "serviceAccountUserId": "u-svc"}]
    assert await w.p.check_connector_in_use("c2") == []


async def _team(w: World, key: str, *, owner: str | None = None, ts: int = 1, org: str | None = None, **doc: object) -> None:
    await w.p.batch_upsert_nodes([{"_key": key, "name": key, "description": f"about {key}", "createdBy": "me", "createdAtTimestamp": ts, "orgId": org or w.org, **doc}], "teams")
    if owner:
        await w.edge("permission", ("users", owner), ("teams", key), type="USER", role="OWNER", createdAtTimestamp=ts)


async def test_a_users_teams_carry_their_active_members_and_what_the_user_may_do(w: World) -> None:
    await member(w, "me", userId="uid-me", fullName="Me", email="me@x.com", isActive=True)
    await member(w, "ann", userId="uid-ann", fullName="Ann", email="ann@x.com", isActive=True)
    await member(w, "off", userId="uid-off", isActive=False)
    await member(w, "bot", userId="uid-bot", isActive=True, kind="service", email="bot@service.pipeshub.internal")
    await _team(w, "t1", owner="me", ts=2, createdBy="me")
    await _team(w, f"all_{w.org}", ts=1)
    await w.edge("permission", ("users", "me"), ("teams", f"all_{w.org}"), type="USER", role="READER")
    for u, role in (("ann", "READER"), ("off", "READER"), ("bot", "READER")):
        await w.edge("permission", ("users", u), ("teams", "t1"), type="USER", role=role)
    await _team(w, "t2", ts=3)
    await w.edge("permission", ("users", "ann"), ("teams", "t2"), type="USER", role="OWNER")             # not the user's
    teams, total = await w.p.get_user_teams("me")
    assert [t["id"] for t in teams] == ["t1", f"all_{w.org}"] and total == 2
    t1 = teams[0]
    assert sorted(m["userEmail"] for m in t1["members"]) == ["ann@x.com", "me@x.com"] and t1["memberCount"] == 2           # active people only, no bot
    assert (t1["canEdit"], t1["canDelete"], t1["canManageMembers"]) == (True, True, True)
    assert (teams[1]["canEdit"], teams[1]["canDelete"]) == (False, False)
    assert (await w.p.get_user_teams("me", include_service_accounts=True))[0][0]["memberCount"] == 3        # the bot, when asked for
    assert [t["id"] for t in (await w.p.get_user_teams("me", search="ABOUT t1"))[0]] == ["t1"]
    assert [t["id"] for t in (await w.p.get_user_teams("me", created_by="nobody"))[0]] == []
    assert (await w.p.get_user_teams("me", page=2, limit=1))[0][0]["id"] == f"all_{w.org}"
    everyone, n = await w.p.get_user_teams("me", org_id=w.org, is_org_admin=True)
    assert {t["id"] for t in everyone} == {"t1", "t2", f"all_{w.org}"} and n == 3 and all(t["canEdit"] for t in everyone)
    assert [t["canDelete"] for t in everyone if t["id"] == f"all_{w.org}"] == [False]               # the All team is never deleted
    assert await w.p.get_user_teams("me", org_id=_org(), is_org_admin=True) == ([], 0)


async def test_a_users_team_roles_are_the_teams_of_the_org_they_are_in_with_their_role(pg_provider, pg_db, org_ctx) -> None:
    """As Neo4j: every team of the org the user has a permission edge to, ordered by team key; another org's rows never show."""
    mine, other = _org(), _org()
    with org_ctx(other):                                                                        # the same keys in another org, written first
        o = World(pg_provider, other)
        await o.nodes("users", {"_key": "me"})
        await o.nodes("teams", {"_key": "t1"}, {"_key": "tx"})
        for t in ("t1", "tx"):
            await o.edge("permission", ("users", "me"), ("teams", t), type="USER", role="OWNER")
    try:
        with org_ctx(mine):
            w = World(pg_provider, mine)
            await member(w, "me", userId="uid-me", isActive=True)
            await member(w, "ann", userId="uid-ann", isActive=True)
            await _team(w, "t2", owner="me")
            await _team(w, "t1")
            await w.edge("permission", ("users", "me"), ("teams", "t1"), type="USER", role="READER")
            await _team(w, "t3", owner="ann")                                                   # not the user's
            await pg_provider.batch_upsert_nodes([{"_key": "orphan", "name": "orphan"}], "teams")  # no orgId: Neo4j's team.orgId filter drops it
            await w.edge("permission", ("users", "me"), ("teams", "orphan"), type="USER", role="OWNER")
            assert await pg_provider.get_user_team_roles("me", mine) == [{"teamId": "t1", "role": "READER"}, {"teamId": "t2", "role": "OWNER"}]
            assert await pg_provider.get_user_team_roles("ann", mine) == [{"teamId": "t3", "role": "OWNER"}]
            assert await pg_provider.get_user_team_roles("nobody", mine) == []
            assert await pg_provider.get_user_team_roles("me", other) == []                    # another org than the bound one reads nothing
    finally:
        for org in (mine, other):
            with org_ctx(org):
                await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
                await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def test_the_skills_and_control_plane_membership_reads_answer_on_postgres(w: World) -> None:
    """Both routes used to answer 503 here: the store had no team-role read."""
    import logging

    import app.edition_config  # noqa: F401 - binds the routes in the order their imports need
    from app.api.routes import skills as skills_routes
    from app.api.routes.control_plane_drivers import user_teams

    await member(w, "me", userId="uid-me", isActive=True)
    await _team(w, "t1", owner="me")
    assert await skills_routes._team_roles(w.p, "me", w.org, logging.getLogger("skills")) == {"t1": "OWNER"}
    assert await user_teams("uid-me", {"orgId": w.org}, w.p) == {"teams": [{"teamId": "t1", "role": "OWNER"}]}
    assert await user_teams("uid-nobody", {"orgId": w.org}, w.p) == {"teams": []}


async def test_a_team_without_an_org_cannot_be_deleted_by_anyone(w: World) -> None:
    """Neo4j compares the id with ``'all_' + orgId``: null for a team with no orgId, so nothing is true."""
    await member(w, "me", userId="uid-me", isActive=True)
    await w.p.batch_upsert_nodes([{"_key": "orphan", "name": "orphan", "createdAtTimestamp": 1}], "teams")
    await w.edge("permission", ("users", "me"), ("teams", "orphan"), type="USER", role="OWNER")
    t = (await w.p.get_user_teams("me"))[0][0]
    assert (t["canEdit"], t["canDelete"]) == (True, False)


async def test_one_team_its_members_search_and_the_removal_of_members(w: World) -> None:
    for k, name in (("me", "Me"), ("ann", "Ann"), ("bea", "Bea")):
        await member(w, k, userId=f"uid-{k}", fullName=name, email=f"{k}@x.com", isActive=True)
    await _team(w, "t1", owner="me")
    for u in ("ann", "bea"):
        await w.edge("permission", ("users", u), ("teams", "t1"), type="USER", role="READER")
    one = await w.p.get_team_with_users("t1", w.org, "me")
    assert one["memberCount"] == 3 and one["canEdit"] is True
    assert (await w.p.get_team_with_users("t1", w.org, "ann"))["canEdit"] is False
    assert (await w.p.get_team_with_users("t1", w.org, "ann", is_org_admin=True))["canEdit"] is True
    assert await w.p.get_team_with_users("nope", w.org, "me") is None and await w.p.get_team_with_users("t1", _org(), "me") is None
    page = await w.p.get_team_users("t1", w.org, "me", search="BE", page=1, limit=5)
    assert [m["userEmail"] for m in page["members"]] == ["bea@x.com"] and page["memberCount"] == 1
    assert await w.p.find_team_by_name(w.org, "  T1 ") == {"id": "t1", "name": "t1"}
    assert await w.p.find_team_by_name(w.org, "t1", exclude_team_id="t1") is None and await w.p.find_team_by_name(_org(), "t1") is None
    info = await w.p.get_team_owner_removal_info("t1", ["me", "ann"])
    assert info == {"owners_being_removed": ["me"], "total_owner_count": 1, "inactive_owners": []}
    gone = await w.p.delete_team_member_edges("t1", ["ann", "nobody"])
    assert [(e["from_id"], e["to_id"], e["role"]) for e in gone] == [("ann", "t1", "READER")]
    assert (await w.p.get_team_with_users("t1", w.org, "me"))["memberCount"] == 2


async def test_only_active_users_count_as_a_teams_owners(w: World) -> None:
    await member(w, "me", userId="uid-me", isActive=True)
    await member(w, "off", userId="uid-off", isActive=True, isDisabled=True)
    await member(w, "gone", userId="uid-gone", isActive=False)
    await _team(w, "t1", owner="me")
    for u in ("off", "gone"):
        await w.edge("permission", ("users", u), ("teams", "t1"), type="USER", role="OWNER")
    info = await w.p.get_team_owner_removal_info("t1", ["me", "off"])
    assert (sorted(info["owners_being_removed"]), info["total_owner_count"], info["inactive_owners"]) == (["me", "off"], 1, ["off"])
    roles = await w.p.get_team_permissions_and_owner_count("t1", ["me", "off", "gone"])
    assert (roles["owner_count"], sorted(roles["inactive_owners"])) == (1, ["gone", "off"])
    assert roles["permissions"] == {"me": "OWNER", "off": "OWNER", "gone": "OWNER"}


async def test_a_team_is_a_grantee_of_the_access_check(w: World) -> None:
    """A user's team gates the apps it is linked to, and a team's grant opens records (a knowledge base opens everything it holds)."""
    await member(w, "me", userId="uid-me", isActive=True)
    await _team(w, "tm", owner="me")
    await w.nodes("apps", {"_key": "kb1", "type": "KB"}, {"_key": "app9", "type": "SLACK"})
    await w.nodes("records", {"_key": "inKb", "connectorId": "kb1"}, rec("viaTeamGrant"))
    await w.edge("belongsTo", ("records", "inKb"), ("apps", "kb1"))
    assert await w.allowed("me", "kb1", "app9", "inKb", "viaTeamGrant") == set()
    await w.edge("permission", ("teams", "tm"), ("apps", "kb1"), type="TEAM", role="READER")
    await w.edge("userAppRelation", ("teams", "tm"), ("apps", APP))                      # the connector gate of the record below
    await w.p.ensure_team_app_edge("app9", w.org)                                       # only the All team gets one; this team is not it
    await w.edge("userAppRelation", ("teams", "tm"), ("apps", "app9"))
    await w.edge("permission", ("teams", "tm"), ("records", "viaTeamGrant"), type="TEAM", role="READER")
    assert await w.allowed("me", "kb1", "app9", "inKb", "viaTeamGrant") == {"kb1", "app9", "inKb", "viaTeamGrant"}
    await w.p.delete_team_member_edges("tm", ["me"])                                    # leaving the team closes all of it
    assert await w.allowed("me", "kb1", "app9", "inKb", "viaTeamGrant") == set()


CALLS = [
    ("get_user_connector_instances", ("apps", "u", "o", "team", "personal")), ("get_filtered_connector_instances", ("apps", "orgAppRelation", "o", "u")),
    ("check_connector_name_exists", ("apps", "n", "personal")), ("batch_update_connector_status", ("apps", ["c"])), ("check_connector_in_use", ("c",)),
    ("get_user_teams", ("u",)), ("get_team_with_users", ("t", "o", "u")), ("find_team_by_name", ("o", "n")), ("get_team_users", ("t", "o", "u")),
    ("delete_team_member_edges", ("t", ["u"])), ("get_team_owner_removal_info", ("t", ["u"])), ("get_user_team_roles", ("u", "o")),
]


@pytest.mark.parametrize(("name", "args"), CALLS, ids=[c[0] for c in CALLS])
async def test_no_org_is_an_error_even_where_a_failed_read_answers_a_default(pg_provider, name: str, args: tuple) -> None:
    kwargs = {"is_active": True, "is_agent_active": True} if name == "batch_update_connector_status" else {}
    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args, **kwargs)
    with org_context.system("test.no-org"), pytest.raises((SystemContextNotAllowed, MissingOrgContext)):
        await getattr(pg_provider, name)(*args, **kwargs)
    if name.endswith("_connector_instances"):
        with pytest.raises(MissingOrgContext):
            await getattr(pg_provider, name)(*args, raise_on_error=True)


async def test_names_compare_with_the_databases_lower_on_both_sides_even_beyond_ascii(w: World) -> None:
    """The stored and the asked name are lowered by the same function; what it makes equal is a clash, in whatever locale the database runs."""
    a, b = "Équipe", "éQUIPE"
    same = await w.p._q(lambda tx: tx.fetchval("SELECT lower($1::text) = lower($2::text)", a, b), None)
    await app(w, "t1", name=a)
    await _team(w, "tn", name=a)
    assert await w.p.check_connector_name_exists("apps", b, "team", org_id=w.org) is bool(same)
    assert (await w.p.find_team_by_name(w.org, b) is not None) is bool(same)
