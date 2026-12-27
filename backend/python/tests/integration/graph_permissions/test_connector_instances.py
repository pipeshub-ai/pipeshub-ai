"""The connectors a user sees (tool presence, the connector list) come from
their own org only, on both backends."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest

from app.api.routes.chatbot import _attachment_caller, _records_owned_by
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.services.artifact_registry.access import AccessPolicy
from app.services.artifact_registry.models import Actor
from app.services.cache.interface import NoopAccessibleRecordsCache
from app.services.graph_db.common.utils import NOBODYS_ORG
from app.utils.chat_helpers import accessible_node_ids

from .fixture_graph import _node, app, bt, ip, nr, perm, rec, rg, user_app
from .loaders import arango_shape, load_into_arango, load_into_neo4j

pytestmark = pytest.mark.integration

TS = 1700000000000


@pytest.fixture(params=["arango", "neo4j"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


async def _link_orgs_to_apps(provider, pairs: dict[str, str]) -> None:
    """The org->app edge is what lists an App for an organization; each organization needs its own node and edge."""
    await provider.batch_upsert_nodes(
        [{"_key": org, "name": org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS}
         for org in pairs],
        collection=CollectionNames.ORGS.value,
    )
    await provider.batch_create_edges(
        [{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": key,
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS} for org, key in pairs.items()],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )


async def test_another_orgs_team_connectors_are_not_listed(provider) -> None:
    suffix = uuid.uuid4().hex[:8]
    mine, theirs = f"org-a-{suffix}", f"org-b-{suffix}"
    apps = [
        {"_key": f"pg-{org}", "orgId": org, "name": f"Postgres {org}", "type": Connectors.POSTGRESQL.value,
         "appGroup": "Database", "scope": "team", "isActive": True, "createdAtTimestamp": TS}
        for org in (mine, theirs)
    ]
    await provider.batch_upsert_nodes(apps, collection=CollectionNames.APPS.value)
    await _link_orgs_to_apps(provider, {mine: f"pg-{mine}", theirs: f"pg-{theirs}"})

    listed = await provider.get_user_connector_instances(
        collection=CollectionNames.APPS.value, user_id="u-1", org_id=mine,
        team_scope="team", personal_scope="personal",
    )

    ids = {a.get("_key") or a.get("id") for a in listed}
    assert f"pg-{mine}" in ids
    assert f"pg-{theirs}" not in ids


async def test_the_filtered_connector_list_stays_in_the_callers_org(provider) -> None:
    """``GET /api/v1/connectors/?scope=team`` (and /configured, /agents/active) list
    through ``get_filtered_connector_instances``, which ignored ``org_id``: an org
    admin listed every team connector in the database. An App with no orgId
    (not yet backfilled) is found through its org relation."""
    suffix = uuid.uuid4().hex[:8]
    mine, theirs = f"org-f-{suffix}", f"org-x-{suffix}"
    unstamped = f"unstamped-{suffix}"
    await provider.batch_upsert_nodes(
        [{"_key": org, "name": org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS}
         for org in (mine, theirs)],
        collection=CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": f"pgf-{org}", "orgId": org, "name": f"Postgres {org}", "type": Connectors.POSTGRESQL.value,
          "appGroup": "Database", "scope": "team", "isActive": True, "createdAtTimestamp": TS}
         for org in (mine, theirs)]
        + [{"_key": unstamped, "name": f"Unstamped {suffix}", "type": Connectors.POSTGRESQL.value,
            "appGroup": "Database", "scope": "team", "isActive": True, "createdAtTimestamp": TS}],
        collection=CollectionNames.APPS.value,
    )
    await provider.batch_create_edges(
        [{"from_id": mine, "from_collection": CollectionNames.ORGS.value, "to_id": unstamped,
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS}],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )
    await provider.batch_create_edges(
        [{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": f"pgf-{org}",
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS} for org in (mine, theirs)],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )

    docs, total = await provider.get_filtered_connector_instances(
        collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value,
        org_id=mine, user_id="u-1", scope="team", search=suffix, limit=50, is_admin=True,
    )
    ids = {d.get("_key") or d.get("id") for d in docs}
    assert f"pgf-{mine}" in ids and unstamped in ids
    assert f"pgf-{theirs}" not in ids
    assert total == len(ids)


async def test_a_connector_from_before_org_ids_gets_its_org_from_the_backfill(provider) -> None:
    """Apps created before instances carried an orgId: the backfill takes it from
    the one organization linked to the App. An App linked from two organizations
    is left alone (the listing itself goes by the org->app edge)."""
    suffix = uuid.uuid4().hex[:8]
    mine, theirs = f"org-c-{suffix}", f"org-d-{suffix}"
    legacy, shared = f"legacy-{suffix}", f"shared-{suffix}"
    await provider.batch_upsert_nodes(
        [{"_key": org, "name": org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS}
         for org in (mine, theirs)],
        collection=CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": key, "name": key, "type": Connectors.POSTGRESQL.value, "appGroup": "Database",
          "scope": "team", "isActive": True, "createdAtTimestamp": TS} for key in (legacy, shared)],
        collection=CollectionNames.APPS.value,
    )
    await provider.batch_create_edges(
        [{"from_id": org, "from_collection": CollectionNames.ORGS.value,
          "to_id": app_key, "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS}
         for org, app_key in ((mine, legacy), (mine, shared), (theirs, shared))],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )

    async def org_of(key: str) -> str | None:
        doc = await provider.get_document(key, CollectionNames.APPS.value)
        return (doc or {}).get("orgId")

    assert await org_of(legacy) is None and await org_of(shared) is None
    result = await provider.backfill_app_org_ids()
    assert result["backfilled"] >= 1 and result["ambiguous"] >= 1
    assert await org_of(legacy) == mine
    assert await org_of(shared) is None          # linked from two organizations: left alone
    assert (await provider.backfill_app_org_ids())["backfilled"] == 0


async def test_a_connector_that_two_orgs_link_is_its_creators_or_nobodys(provider) -> None:
    """Several organizations link a connector that names none: it gets the only one of them its creator has an account in,
    whether or not the creator has another account elsewhere. Any other is in neither organization's lists."""
    suffix = uuid.uuid4().hex[:8]
    mine, theirs, elsewhere = (f"org-{x}-{suffix}" for x in ("i", "j", "k"))
    accounts = {"here": (mine,), "away": (mine, elsewhere), "both": (mine, theirs), "stranger": (elsewhere,), "gone": ()}
    owned, unowned = {"here", "away"}, {"both", "stranger", "gone", "unnamed"}
    apps = {who: f"app-{who}-{suffix}" for who in owned | unowned}
    await provider.batch_upsert_nodes(
        [{"_key": org, "name": org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS}
         for org in (mine, theirs, elsewhere)], collection=CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": f"{who}-{org}", "userId": f"{who}-{suffix}", "orgId": org, "email": f"{who}-{org}@example.com", "isActive": True,
          "createdAtTimestamp": TS} for who, orgs in accounts.items() for org in orgs], collection=CollectionNames.USERS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": key, "name": f"{who} {suffix}", "type": Connectors.POSTGRESQL.value, "appGroup": "Database", "scope": "team", "isActive": True,
          "createdAtTimestamp": TS, **({} if who == "unnamed" else {"createdBy": f"{who}-{suffix}"})} for who, key in apps.items()],
        collection=CollectionNames.APPS.value,
    )
    await provider.batch_create_edges(
        [{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": key, "to_collection": CollectionNames.APPS.value,
          "createdAtTimestamp": TS} for org in (mine, theirs) for key in apps.values()], collection=CollectionNames.ORG_APP_RELATION.value,
    )

    async def listed(org: str) -> list[set[str]]:
        page, total = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value,
            org_id=org, user_id="u-1", scope="team", search=suffix, limit=50, is_admin=True,
        )
        assert total == len(page)
        own = await provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value, user_id="u-1", org_id=org, team_scope="team", personal_scope="personal",
        )
        return [{a.get("_key") or a.get("id") for a in rows} for rows in (page, own, await provider.get_org_apps(org, raise_on_error=True))]

    assert await listed(mine) == await listed(theirs) == [set()] * 3

    result = await provider.backfill_app_org_ids()
    assert {apps[who] for who in unowned} <= set(result["unowned"]) and not {apps[who] for who in owned} & set(result["unowned"])
    assert await listed(mine) == [{apps[who] for who in owned}] * 3
    assert await listed(theirs) == [set()] * 3
    for who, key in apps.items():
        doc = await provider.get_document(key, CollectionNames.APPS.value, raise_on_error=True)
        assert doc.get("orgId") == (mine if who in owned else None), who


async def test_a_connector_that_one_org_links_is_checked_against_its_creator(provider) -> None:
    """The only link is not proof: another org's may have gone with that org. The creator's account in the linking org confirms it, an
    account only elsewhere refutes it, and no account at all leaves the link standing, named in the result."""
    suffix = uuid.uuid4().hex[:8]
    mine, elsewhere = f"org-l-{suffix}", f"org-m-{suffix}"
    accounts = {"here": (mine,), "both": (mine, elsewhere), "away": (elsewhere,), "gone": (), "unlinked": (mine,)}
    apps = {who: f"app-{who}-{suffix}" for who in accounts}
    await provider.batch_upsert_nodes(
        [{"_key": org, "name": org, "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS} for org in (mine, elsewhere)],
        collection=CollectionNames.ORGS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": f"{who}-{org}", "userId": f"{who}-{suffix}", "orgId": org, "email": f"{who}-{org}@example.com", "isActive": True,
          "createdAtTimestamp": TS} for who, orgs in accounts.items() for org in orgs], collection=CollectionNames.USERS.value,
    )
    await provider.batch_upsert_nodes(
        [{"_key": key, "name": key, "type": Connectors.POSTGRESQL.value, "appGroup": "Database", "scope": "team", "isActive": True,
          "createdAtTimestamp": TS, "createdBy": f"{who}-{suffix}"} for who, key in apps.items()], collection=CollectionNames.APPS.value,
    )
    await provider.batch_create_edges(
        [{"from_id": mine, "from_collection": CollectionNames.ORGS.value, "to_id": key, "to_collection": CollectionNames.APPS.value,
          "createdAtTimestamp": TS} for who, key in apps.items() if who != "unlinked"], collection=CollectionNames.ORG_APP_RELATION.value,
    )

    result = await provider.backfill_app_org_ids()

    assert {apps["away"], apps["unlinked"]} <= set(result["unowned"]) and apps["gone"] in result["unchecked"]
    assert not {apps[who] for who in ("here", "both", "gone")} & set(result["unowned"])
    assert not {apps[who] for who in ("here", "both", "away", "unlinked")} & set(result["unchecked"])
    stored = {who: (await provider.get_document(key, CollectionNames.APPS.value, raise_on_error=True)).get("orgId") for who, key in apps.items()}
    assert stored == {"here": mine, "both": mine, "gone": mine, "away": NOBODYS_ORG, "unlinked": None}
    listed = {a.get("_key") or a.get("id") for a in await provider.get_org_apps(mine, raise_on_error=True)}
    assert listed == {apps[who] for who in ("here", "both", "gone")}


async def test_every_gate_entry_point_admits_the_same_apps(provider, neo4j_settings, arango_settings) -> None:
    """The connector gate has one definition: the hub (v3 and v2 contexts), the
    connector list for agents and the containers all see the same Apps. Through
    a team's user-app relation too, and never another org's."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-g-{suffix}", f"org-h-{suffix}"
    ids = {name: f"{name}-{suffix}" for name in ("u", "t", "g", "direct", "team", "group", "kb", "outside", "foreign")}

    def _app(key: str, connector: str, app_org: str = org) -> dict:
        return app(ids[key], key, connector=connector, app_group="Test", orgId=app_org)

    nodes = [
        _node("User", ids["u"], orgId=org, userId=f"m-{suffix}", email=f"g-{suffix}@example.com", fullName="Gate"),
        _node("Teams", ids["t"], orgId=org, name="Team"),
        _node("Group", ids["g"], orgId=org, name="Group"),
        _node("Organization", org, with_org=False, name="Org", accountType="enterprise", isActive=True),
        _app("direct", "DRIVE"), _app("team", "SLACK"), _app("group", "JIRA"), _app("kb", "KB"),
        _app("outside", "CONFLUENCE"), _app("foreign", "DRIVE", app_org=other),
    ]
    edges = [
        perm(ids["u"], ids["t"]), perm(ids["u"], ids["g"]), bt(ids["u"], org, entity_type="ORGANIZATION"),
        user_app(ids["u"], ids["direct"]), user_app(ids["t"], ids["team"]),
        perm(ids["g"], ids["group"], grant_type="GROUP"), perm(ids["t"], ids["kb"], grant_type="TEAM"),
        {"type": "ORG_APP_RELATION", "from": org, "to": ids["outside"], "props": {"createdAtTimestamp": TS}},
        user_app(ids["u"], ids["foreign"]),
    ]
    arango = provider.__class__.__name__.startswith("Arango")
    if arango:
        await load_into_arango(arango_settings, nodes, edges)
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    expected = {ids["direct"], ids["team"], ids["group"], ids["kb"]}
    user_key = ids["u"]

    v3 = await provider.get_knowledge_hub_access_v3(user_key, org)
    v2 = await provider.get_knowledge_hub_access_context_v2(user_key, org)
    user_apps = await provider.get_user_apps(user_key)
    gated = await provider.get_gated_apps(user_key, org)
    types = await provider.get_accessible_connector_types(f"m-{suffix}", org)

    assert set(v3["gated_app_ids"]) == expected
    assert set(v2["gated_app_ids"]) == expected
    assert {a.get("id") or a.get("_key") for a in user_apps} == expected
    assert {a.get("id") or a.get("_key") for a in gated} == expected
    assert set(types) == {"DRIVE", "SLACK", "JIRA", "KB"}
    assert set(v3["grantee_ids"]) == {ids["u"], ids["t"], ids["g"], org}
    assert await provider.get_gated_apps(user_key, "") == []


async def test_the_connectors_page_lists_a_limited_connector_for_whom_its_limit_admits(provider, neo4j_settings, arango_settings) -> None:
    """``GET /connectors/active``, ``/inactive`` (``get_user_connector_instances``) and ``/``, ``/configured``, ``/agents/active``,
    ``/user-access/mine`` (``get_filtered_connector_instances``) for a member: a limited connector only when it is of the request's org
    and its limit names them (CREATOR its creator, with no link to it either, ORG a member by the edge to that org, any other value nobody); an unlimited one as before. The limit is weighed on the person's own node in the request org only (its orgId names
    it): ``eve``'s own orgId is this org but her membership edge is to another, ``uone`` is the reverse, and neither gets the ORG
    connector (RULE-L23/L24). With the limit not applied (an admin) every one of the org is listed."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-n-{suffix}", f"org-o-{suffix}"
    arango = provider.__class__.__name__.startswith("Arango")
    uid = {name: f"m-{name}-{suffix}" for name in ("ann", "bob", "eve", "uone")}
    key = {name: f"{name}-{suffix}" for name in ("open", "byAnn", "orgWide", "cleared", "foreign", "junk", "annPersonal")}

    def _app(name: str, limit: object = None, *, app_org: str = org, scope: str = "team", created_by: str = uid["bob"]) -> dict:
        props = {"orgId": app_org, "createdBy": created_by, "accessLimit": limit}
        return app(key[name], name, connector="DRIVE", app_group="Test", scope=scope, **props)

    apps = [_app("open"), _app("byAnn", "CREATOR", created_by=uid["ann"]), _app("orgWide", "ORG"), _app("cleared"),
            _app("foreign", "ORG", app_org=other), _app("annPersonal", "CREATOR", scope="personal", created_by=uid["ann"])]
    if not arango:  # Arango's app schema refuses any other value
        apps.append(_app("junk", "SOMEONE"))
    nodes = [
        _node("Organization", org, with_org=False, name="Org", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="Other", accountType="enterprise", isActive=True),
        *(_node("User", f"k-{n}-{suffix}", orgId=(other if n == "uone" else org), userId=uid[n], email=f"{n}-{suffix}@example.com",
                fullName=n) for n in uid),
        *apps,
    ]
    edges = [
        *(bt(f"k-{n}-{suffix}", other if n == "eve" else org, entity_type="ORGANIZATION") for n in uid),
        *({"type": "ORG_APP_RELATION", "from": org, "to": a["id"], "props": {"createdAtTimestamp": TS}} for a in apps),
    ]
    if arango:
        await load_into_arango(arango_settings, nodes, edges)
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    local = {v: k for k, v in key.items()}

    async def listed(user: str, *, limited: bool) -> tuple[set[str], set[str]]:
        mine = await provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value, user_id=uid[user], org_id=org, team_scope="team", personal_scope="personal",
            apply_access_limit=limited)
        page, total = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=org,
            user_id=uid[user], limit=100, is_admin=not limited, apply_access_limit=limited)
        assert total == len(page)
        return ({local[a.get("_key") or a.get("id")] for a in mine}, {local[a.get("_key") or a.get("id")] for a in page})

    # "foreign" names the other org, so it is in none of this org's lists, limit applied or not, although this org links it.
    team = {"open", "byAnn", "orgWide", "cleared"} | (set() if arango else {"junk"})
    expected = {
        "ann": {"open", "byAnn", "orgWide", "cleared", "annPersonal"},
        "bob": {"open", "orgWide", "cleared"},
        "eve": {"open", "cleared"},
        "uone": {"open", "cleared"},
    }
    for user, names in expected.items():
        assert await listed(user, limited=True) == (names, names), user
        everything = team | ({"annPersonal"} if user == "ann" else set())
        assert await listed(user, limited=False) == (everything, everything), user


async def test_a_limited_connector_is_judged_on_the_persons_node_in_the_request_org(
    provider, neo4j_settings, arango_settings,
) -> None:
    """One person (one userId) has a user node in each of two orgs, the other org's stored first, so a lookup by userId alone
    finds it. Every read that gates org A's limited connectors must judge them on the org-A node: the connector list, the
    entity access context, search (record ids, containers, connector types) and the record check. The creator's and the company
    connector pass, someone else's creator-limited one does not, and nothing linked to the org-B node (an unlimited app of
    org B) comes back under org A. The connector lists that apply the limit judge it on that node too: ``s``, whose org-B node
    (stored first) holds a membership edge into org A and whose org-A node holds none, is not admitted to the company connector."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-l-{suffix}", f"org-m-{suffix}"
    person, second = f"p-{suffix}", f"s-{suffix}"
    ids = {name: f"{name}-{suffix}" for name in ("there", "here", "sThere", "sHere", "mine", "company", "theirs", "foreign")}

    def _limited(key: str, limit: str, created_by: str, connector: str = "JIRA") -> dict:
        return app(ids[key], ids[key], connector=connector, app_group="Test", orgId=org, permissionModel="APP_LEVEL",
                   accessLimit=limit, createdBy=created_by, vectorMembershipBackfilled=True)

    def _content(key: str, connector: str) -> tuple[list[dict], list[dict]]:
        """A group and an indexed record under the app ``key``, open to whoever passes its gate."""
        group, record = f"g-{ids[key]}", f"r-{ids[key]}"
        return ([rg(group, group, group_type="PROJECT", connector=connector, connectorId=ids[key], orgId=org),
                 rec(record, record, record_type="TICKET", connector_id=ids[key], orgId=org, virtualRecordId=f"v-{ids[key]}",
                     indexingStatus="COMPLETED")],
                [nr(ids[key], group), bt(group, ids[key]), ip(group, ids[key]), nr(group, record), bt(record, group), ip(record, group)])

    nodes = [
        _node("User", ids["there"], orgId=other, userId=person, email=f"there-{suffix}@example.com", fullName="There"),
        _node("User", ids["sThere"], orgId=other, userId=second, email=f"sthere-{suffix}@example.com", fullName="S there"),
        _node("User", ids["sHere"], orgId=org, userId=second, email=f"shere-{suffix}@example.com", fullName="S here"),
        _node("User", ids["here"], orgId=org, userId=person, email=f"here-{suffix}@example.com", fullName="Here"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="B", accountType="enterprise", isActive=True),
        _limited("mine", "CREATOR", person), _limited("company", "ORG", f"someone-{suffix}"),
        _limited("theirs", "CREATOR", f"someone-{suffix}", connector="CONFLUENCE"),
        app(ids["foreign"], ids["foreign"], connector="DRIVE", app_group="Test", orgId=other),
    ]
    edges = [
        bt(ids["here"], org, entity_type="ORGANIZATION"), bt(ids["there"], other, entity_type="ORGANIZATION"),
        user_app(ids["there"], ids["foreign"]),
        bt(ids["sThere"], other, entity_type="ORGANIZATION"), bt(ids["sThere"], org, entity_type="ORGANIZATION"),
        user_app(ids["here"], ids["mine"]), user_app(ids["here"], ids["theirs"]),
    ] + [{"type": "ORG_APP_RELATION", "from": o, "to": ids[k], "props": {"createdAtTimestamp": TS}}
         for o, k in ((org, "mine"), (org, "company"), (org, "theirs"), (other, "foreign"))]
    for key, connector in (("mine", "JIRA"), ("company", "JIRA"), ("theirs", "CONFLUENCE")):
        more_nodes, more_edges = _content(key, connector)
        nodes += more_nodes
        edges += more_edges
    # A chat attachment the org-A node uploaded: the upload writes its OWNER edge from that node.
    nodes.append(rec(f"att-{suffix}", f"att-{suffix}", connector_id=ids["mine"], orgId=org, origin="UPLOAD"))
    edges.append(perm(ids["here"], f"att-{suffix}", role="OWNER"))
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    reached = {ids["mine"], ids["company"]}

    docs, total = await provider.get_filtered_connector_instances(
        collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value,
        org_id=org, user_id=person, scope="team", search=suffix, limit=50, is_admin=False,
    )
    assert {d.get("_key") or d.get("id") for d in docs} == reached
    assert total == len(reached)

    ours = {ids[k] for k in ("mine", "company", "theirs")}

    async def limited_lists(user: str) -> tuple[set[str], set[str]]:
        mine = await provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value, user_id=user, org_id=org, team_scope="team", personal_scope="personal",
            apply_access_limit=True)
        page, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=org,
            user_id=user, search=suffix, limit=50, apply_access_limit=True)
        return ({a.get("_key") or a.get("id") for a in mine} & ours, {a.get("_key") or a.get("id") for a in page} & ours)
    assert await limited_lists(person) == (reached, reached)
    assert await limited_lists(second) == (set(), set())

    context = await provider.get_entity_access_context(person, org)
    assert context["user_key"] == ids["here"]
    assert {a["id"] for a in context["apps"]} == reached

    found = await provider.get_accessible_virtual_record_ids(person, org, raise_on_error=True)
    assert set(found) == {f"v-{ids['mine']}", f"v-{ids['company']}"}
    containers = await provider.get_accessible_containers(person, org)
    assert set(containers.app_ids) & {ids[k] for k in ("mine", "company", "theirs", "foreign")} == reached
    assert set(await provider.get_accessible_connector_types(person, org)) == {"JIRA"}
    assert await provider.check_record_access_with_details(person, org, f"r-{ids['company']}") is not None
    assert await provider.check_record_access_with_details(person, org, f"r-{ids['mine']}") is not None
    assert await provider.check_record_access_with_details(person, org, f"r-{ids['theirs']}") is None

    # The attachment's uploader may delete it, and owns it to share it onward: both read the org-A node.
    caller = SimpleNamespace(state=SimpleNamespace(user={"orgId": org, "userId": person}))
    assert await _attachment_caller(caller, provider) == (org, ids["here"], False)
    assert await _records_owned_by(provider, org, person, [f"att-{suffix}"]) == {f"att-{suffix}"}

    # The Knowledge Hub's top level: the browse reads the person in this org, so this org's company-limited connector
    # is listed, and the other org's connector is not.
    hub = await KnowledgeHubService(logging.getLogger(__name__), provider).get_nodes(user_id=person, org_id=org, limit=100)
    assert hub.success, hub.error
    listed = {item.id for item in hub.items}
    assert ids["company"] in listed and ids["mine"] in listed
    assert ids["theirs"] not in listed and ids["foreign"] not in listed
    # Opening a record (the content route and chat context) and the artifact policy find the person the same way.
    assert await accessible_node_ids(provider, {f"r-{ids[k]}" for k in ("mine", "company", "theirs")}, person, org) == {
        f"r-{ids['mine']}", f"r-{ids['company']}"}
    assert await AccessPolicy(provider).resolve_user_key(Actor(org_id=org, user_id=person)) == ids["here"]


async def test_a_person_is_found_in_the_request_org_by_their_node_there_never_by_a_membership_edge_alone(
    provider, neo4j_settings, arango_settings,
) -> None:
    """A person counts for an org only through their own node there (``cypher_user_in_org`` / ``aql_user_in_org``, as the stores' org
    isolation reads it; since 4c77ad5833 and 769eb118a4, scenarios RULE-L23 and RULE-L24). ``p`` has a node in each org, and its
    org-B node, stored first, also holds a membership edge into org A: every read under org A takes the org-A node. ``q`` has one
    node, whose own orgId names org B, with its only membership edge into org A: the edge does not make it a person of org A, so,
    like ``r`` (one node of org B with its edge to org B), nothing of org A is listed or reached for it, not even the connector
    ``q`` created or the one open to the org. ``q``'s org-B node also holds org B's own unlimited connectors (one direct, one
    APP_LEVEL through a team) and a collection of org B shared with it: none of them is org A's, so none is listed or reached
    under org A."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-l-{suffix}", f"org-m-{suffix}"
    p, q, r = (f"{x}-{suffix}" for x in ("p", "q", "r"))
    ids = {name: f"{name}-{suffix}" for name in ("pThere", "pHere", "qNode", "rNode", "pMine", "qMine", "company", "theirs",
                                                 "qTeam", "qDrive", "qLevel", "qKb")}

    def _limited(key: str, limit: str, created_by: str) -> dict:
        return app(ids[key], ids[key], connector="JIRA", app_group="Test", orgId=org, permissionModel="APP_LEVEL",
                   accessLimit=limit, createdBy=created_by, vectorMembershipBackfilled=True)

    nodes = [
        _node("User", ids["pThere"], orgId=other, userId=p, email=f"pthere-{suffix}@example.com", fullName="P there"),
        _node("User", ids["pHere"], orgId=org, userId=p, email=f"phere-{suffix}@example.com", fullName="P here"),
        _node("User", ids["qNode"], orgId=other, userId=q, email=f"q-{suffix}@example.com", fullName="Q"),
        _node("User", ids["rNode"], orgId=other, userId=r, email=f"r-{suffix}@example.com", fullName="R"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="B", accountType="enterprise", isActive=True),
        _limited("pMine", "CREATOR", p), _limited("qMine", "CREATOR", q), _limited("company", "ORG", f"someone-{suffix}"),
        _limited("theirs", "CREATOR", f"someone-{suffix}"),
        # Org B's own, on q's org-B node: unlimited, so only the request org keeps them out of org A.
        _node("Teams", ids["qTeam"], orgId=other, name="Q team"),
        app(ids["qDrive"], ids["qDrive"], connector="DRIVE", app_group="Test", orgId=other),
        app(ids["qLevel"], ids["qLevel"], connector="JIRA", app_group="Test", orgId=other, permissionModel="APP_LEVEL"),
        app(ids["qKb"], ids["qKb"], connector="KB", app_group="Test", orgId=other),
        rec(f"r-{ids['qKb']}", "kb file", origin="UPLOAD", connector_id=ids["qKb"], orgId=other,
            virtualRecordId=f"v-{ids['qKb']}", indexingStatus="COMPLETED"),
    ]
    edges = [
        bt(ids["pHere"], org, entity_type="ORGANIZATION"), bt(ids["pThere"], other, entity_type="ORGANIZATION"),
        bt(ids["pThere"], org, entity_type="ORGANIZATION"), bt(ids["qNode"], org, entity_type="ORGANIZATION"),
        bt(ids["rNode"], other, entity_type="ORGANIZATION"),
        user_app(ids["pHere"], ids["pMine"]), user_app(ids["qNode"], ids["qMine"]),
        user_app(ids["qNode"], ids["qDrive"]), perm(ids["qNode"], ids["qTeam"]), user_app(ids["qTeam"], ids["qLevel"]),
        perm(ids["qNode"], ids["qKb"], role="OWNER"), bt(f"r-{ids['qKb']}", ids["qKb"]),
    ] + [{"type": "ORG_APP_RELATION", "from": org, "to": ids[k], "props": {"createdAtTimestamp": TS}}
         for k in ("pMine", "qMine", "company", "theirs")] + [
        {"type": "ORG_APP_RELATION", "from": other, "to": ids[k], "props": {"createdAtTimestamp": TS}} for k in ("qDrive", "qLevel", "qKb")]
    for key in ("pMine", "qMine", "company", "theirs"):
        group, record = f"g-{ids[key]}", f"r-{ids[key]}"
        nodes += [rg(group, group, group_type="PROJECT", connector="JIRA", connectorId=ids[key], orgId=org),
                  rec(record, record, record_type="TICKET", connector_id=ids[key], orgId=org, virtualRecordId=f"v-{ids[key]}",
                      indexingStatus="COMPLETED")]
        edges += [nr(ids[key], group), bt(group, ids[key]), ip(group, ids[key]), nr(group, record), bt(record, group), ip(record, group)]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)

    async def listed(person: str) -> set[str]:
        docs, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value,
            org_id=org, user_id=person, scope="team", search=suffix, limit=50, is_admin=False,
        )
        return {d.get("_key") or d.get("id") for d in docs}

    for person, node, own in ((p, "pHere", "pMine"),):
        reached = {ids[own], ids["company"]}
        assert await listed(person) == reached, person
        team_keys = getattr(provider, "_get_user_accessible_team_app_keys", None) or provider._get_user_accessible_team_app_ids
        assert set(await team_keys(person, org)) == reached, person
        context = await provider.get_entity_access_context(person, org)
        assert context["user_key"] == ids[node], person
        assert {a["id"] for a in context["apps"]} == reached, person
        assert set(await provider.get_accessible_virtual_record_ids(person, org, raise_on_error=True)) == {f"v-{a}" for a in reached}
        for key in ("pMine", "qMine", "company", "theirs"):
            got = await provider.check_record_access_with_details(person, org, f"r-{ids[key]}")
            assert (got is not None) == (ids[key] in reached), (person, key)

    for stranger in (q, r):      # q's edge into org A is not a node of org A
        assert await listed(stranger) == set(), stranger
        team_keys = getattr(provider, "_get_user_accessible_team_app_keys", None) or provider._get_user_accessible_team_app_ids
        assert not set(await team_keys(stranger, org)), stranger
        assert not ((await provider.get_entity_access_context(stranger, org)) or {}).get("apps"), stranger
        assert not await provider.get_accessible_virtual_record_ids(stranger, org, raise_on_error=True), stranger
        for key in ("pMine", "qMine", "company", "theirs"):
            assert await provider.check_record_access_with_details(stranger, org, f"r-{ids[key]}") is None, (stranger, key)


class _PassThroughCache(NoopAccessibleRecordsCache):
    """An enabled accessible-records cache that always computes: search takes its cached paths (on Neo4j, the
    collections a person reaches are read apart from their records), and every answer is fresh."""

    @property
    def enabled(self) -> bool:
        return True


@pytest.mark.parametrize("cache", ["live", "cached"])
async def test_search_reads_the_collections_of_the_persons_node_in_the_request_org(
    provider, neo4j_settings, arango_settings, cache: str,
) -> None:
    """One person has a user node in each of two orgs, the other org's stored first, and owns a collection in each; the org-A
    node also holds a grant on a collection of org B. Search asked in org A returns the upload of org A's collection only,
    with the accessible-records cache off and on."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-k-{suffix}", f"org-n-{suffix}"
    person = f"p-{suffix}"
    nodes = [
        _node("User", f"there-{suffix}", orgId=other, userId=person, email=f"there-{suffix}@example.com", fullName="There"),
        _node("User", f"here-{suffix}", orgId=org, userId=person, email=f"here-{suffix}@example.com", fullName="Here"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="B", accountType="enterprise", isActive=True),
    ]
    edges = [bt(f"here-{suffix}", org, entity_type="ORGANIZATION"), bt(f"there-{suffix}", other, entity_type="ORGANIZATION")]
    for side, kb_org in (("here", org), ("there", other)):
        kb, upload = f"kb-{side}-{suffix}", f"u-{side}-{suffix}"
        nodes += [app(kb, kb, connector="KB", app_group="Collections", orgId=kb_org, vectorMembershipBackfilled=True),
                  rec(upload, upload, connector_id=kb, orgId=kb_org, origin="UPLOAD", virtualRecordId=f"v-{upload}",
                      indexingStatus="COMPLETED")]
        edges += [perm(f"{side}-{suffix}", kb, role="OWNER"), bt(upload, kb)]
    # A collection of org B that the org-A node holds a grant on: an edge across orgs no writer makes. Search in org A
    # must still leave it out.
    nodes += [app(f"kb-x-{suffix}", f"kb-x-{suffix}", connector="KB", app_group="Collections", orgId=other,
                  vectorMembershipBackfilled=True),
              rec(f"u-x-{suffix}", f"u-x-{suffix}", connector_id=f"kb-x-{suffix}", orgId=other, origin="UPLOAD",
                  virtualRecordId=f"v-u-x-{suffix}", indexingStatus="COMPLETED")]
    edges += [perm(f"here-{suffix}", f"kb-x-{suffix}", role="OWNER"), bt(f"u-x-{suffix}", f"kb-x-{suffix}")]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)

    kept = getattr(provider, "accessible_records_cache", None)
    provider.accessible_records_cache = _PassThroughCache() if cache == "cached" else None
    try:
        found = await provider.get_accessible_virtual_record_ids(person, org, raise_on_error=True)
    finally:
        provider.accessible_records_cache = kept
    assert set(found) == {f"v-u-here-{suffix}"}


async def test_a_connector_without_an_org_id_is_the_org_s_that_links_it(provider, neo4j_settings, arango_settings) -> None:
    """A connector from before Apps carried an orgId, which the backfill left blank (linked from two orgs), is still org A's
    when org A links it: a member reaches it, directly or through a team, as the admin's connector list shows it. One that
    only org B links is not org A's, and neither is one whose orgId names org B, whatever links it. A limit set on such a
    connector still holds: CREATOR keeps the links of its creator alone, and ORG, which names no org, admits nobody."""
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-n-{suffix}", f"org-o-{suffix}"
    person, peer = f"m-{suffix}", f"v-{suffix}"
    ids = {name: f"{name}-{suffix}" for name in ("u", "v", "t", "here", "viaTeam", "there", "foreign", "kbHere", "kbThere",
                                                 "limMine", "limOrg", "limThere")}

    def _legacy(key: str, connector: str = "DRIVE", **props) -> dict:
        return app(ids[key], ids[key], connector=connector, app_group="Test", with_org=False, **props)

    nodes = [
        _node("User", ids["u"], orgId=org, userId=person, email=f"n-{suffix}@example.com", fullName="Member"),
        _node("User", ids["v"], orgId=org, userId=peer, email=f"v-{suffix}@example.com", fullName="Peer"),
        _node("Teams", ids["t"], orgId=org, name="Team"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="B", accountType="enterprise", isActive=True),
        _legacy("here"), _legacy("viaTeam"), _legacy("there"), _legacy("kbHere", "KB"), _legacy("kbThere", "KB"),
        _legacy("limMine", accessLimit="CREATOR", createdBy=person), _legacy("limThere", accessLimit="CREATOR", createdBy=person),
        _legacy("limOrg", accessLimit="ORG", createdBy=peer),
        app(ids["foreign"], ids["foreign"], connector="DRIVE", app_group="Test", orgId=other),
    ] + [rec(f"r-{ids[k]}", k, origin="UPLOAD", connector_id=ids[k], orgId=org, virtualRecordId=f"v-{ids[k]}",
             indexingStatus="COMPLETED") for k in ("kbHere", "kbThere")]
    edges = [
        bt(ids["u"], org, entity_type="ORGANIZATION"), bt(ids["v"], org, entity_type="ORGANIZATION"), perm(ids["u"], ids["t"]),
        user_app(ids["u"], ids["here"]), user_app(ids["t"], ids["viaTeam"]), user_app(ids["u"], ids["there"]),
        user_app(ids["u"], ids["foreign"]), *(user_app(ids["u"], ids[k]) for k in ("limMine", "limOrg", "limThere")),
        perm(ids["u"], ids["kbHere"], role="OWNER"), perm(ids["u"], ids["kbThere"], role="OWNER"),
        bt(f"r-{ids['kbHere']}", ids["kbHere"]), bt(f"r-{ids['kbThere']}", ids["kbThere"]),
    ] + [{"type": "ORG_APP_RELATION", "from": o, "to": ids[k], "props": {"createdAtTimestamp": TS}}
         for o, k in ((org, "here"), (org, "viaTeam"), (org, "kbHere"), (org, "foreign"), (org, "limMine"), (org, "limOrg"),
                      (other, "there"), (other, "kbThere"), (other, "limThere"))]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    connectors = {ids[k] for k in ("here", "viaTeam", "there", "foreign", "limMine", "limOrg", "limThere")}
    team_keys = getattr(provider, "_get_user_accessible_team_app_keys", None) or provider._get_user_accessible_team_app_ids
    for who, reached in ((person, {ids["here"], ids["viaTeam"], ids["limMine"]}), (peer, set())):
        assert set(await team_keys(who, org)) == reached, who
        docs, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value,
            org_id=org, user_id=who, scope="team", search=suffix, limit=50, is_admin=False,
        )
        assert {d.get("_key") or d.get("id") for d in docs} == reached, who
        context = await provider.get_entity_access_context(who, org)
        assert {a["id"] for a in context["apps"]} & connectors == reached, who
        limited = {ids[k] for k in ("limMine", "limOrg", "limThere")}
        mine = await provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value, user_id=who, org_id=org, team_scope="team", personal_scope="personal",
            apply_access_limit=True)
        page, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=org,
            user_id=who, search=suffix, limit=50, apply_access_limit=True)
        assert {a.get("_key") or a.get("id") for a in mine} & limited == reached & limited, who
        assert {a.get("_key") or a.get("id") for a in page} & limited == reached & limited, who
    mapped = await provider._get_kb_virtual_ids(person, org, raise_on_error=True)
    assert set(mapped) == {f"v-{ids['kbHere']}"}
