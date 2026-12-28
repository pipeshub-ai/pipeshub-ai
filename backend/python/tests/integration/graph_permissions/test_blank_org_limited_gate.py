"""A limited connector without an orgId (one the orgId backfill could not stamp) is the org's that links it, and its limit
decides who passes the gate, who finds it in entity search and who sees it in the team list: CREATOR its creator alone, through
a link they hold, ORG nobody (it names no org). One only another org links, or whose orgId names another org, stays out. Needs the throwaway
stores of `docker-compose.yml`."""

from __future__ import annotations

import uuid

import pytest

from app.config.constants.arangodb import CollectionNames

from .fixture_graph import _node, app, bt, ip, nr, rec, rg, user_app
from .loaders import arango_shape, load_into_arango, load_into_neo4j

pytestmark = pytest.mark.integration

TS = 1700000000000


@pytest.fixture(params=["arango", "neo4j"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


async def test_a_limited_connector_without_an_org_id_passes_the_gate_for_whom_its_limit_admits(
    provider, neo4j_settings, arango_settings,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    org, other = f"org-q-{suffix}", f"org-r-{suffix}"
    creator, member = f"c-{suffix}", f"m-{suffix}"
    ids = {k: f"{k}-{suffix}" for k in ("c", "m", "limMine", "limOrg", "limThere", "limForeign", "limStamped", "limUnlinked", "open", "openForeign")}

    def _limited(key: str, limit: str, created_by: str, **props) -> dict:
        return app(ids[key], ids[key], connector="JIRA", app_group="Test", permissionModel="APP_LEVEL", accessLimit=limit,
                   createdBy=created_by, vectorMembershipBackfilled=True, **props)

    nodes = [
        _node("User", ids["c"], orgId=org, userId=creator, email=f"c-{suffix}@example.com", fullName="Creator"),
        _node("User", ids["m"], orgId=org, userId=member, email=f"m-{suffix}@example.com", fullName="Member"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        _node("Organization", other, with_org=False, name="B", accountType="enterprise", isActive=True),
        _limited("limMine", "CREATOR", creator, with_org=False), _limited("limOrg", "ORG", member, with_org=False),
        _limited("limThere", "CREATOR", creator, with_org=False), _limited("limForeign", "CREATOR", creator, orgId=other),
        _limited("limStamped", "CREATOR", creator, orgId=org), _limited("limUnlinked", "CREATOR", creator, orgId=org),
        app(ids["open"], ids["open"], connector="JIRA", app_group="Test", orgId=org, vectorMembershipBackfilled=True),
        app(ids["openForeign"], ids["openForeign"], connector="JIRA", app_group="Test", permissionModel="APP_LEVEL", orgId=other, vectorMembershipBackfilled=True),
    ]
    edges = [bt(ids["c"], org, entity_type="ORGANIZATION"), bt(ids["m"], org, entity_type="ORGANIZATION")] + [
        {"type": "ORG_APP_RELATION", "from": o, "to": ids[k], "props": {"createdAtTimestamp": TS}}
        for o, k in ((org, "limMine"), (org, "limOrg"), (other, "limThere"), (org, "limForeign"), (org, "limStamped"), (org, "limUnlinked"), (org, "open"), (org, "openForeign"))]
    # Both hold a link to every limited connector but one: the limit keeps the member out whatever they hold, and the creator
    # reads nothing of the one they hold no link to.
    edges += [user_app(ids[u], ids[k]) for u in ("c", "m") for k in ("limMine", "limOrg", "limThere", "limForeign", "limStamped", "openForeign")]
    for key in ("limMine", "limOrg", "limThere", "limForeign", "limStamped", "limUnlinked", "openForeign"):
        group, record = f"g-{ids[key]}", f"r-{ids[key]}"
        nodes += [rg(group, group, group_type="PROJECT", connector="JIRA", connectorId=ids[key], orgId=org),
                  rec(record, record, record_type="TICKET", connector_id=ids[key], orgId=org, virtualRecordId=f"v-{ids[key]}",
                      indexingStatus="COMPLETED")]
        edges += [nr(ids[key], group), bt(group, ids[key]), ip(group, ids[key]), nr(group, record), bt(record, group), ip(record, group)]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    ours = {ids[k] for k in ("limMine", "limOrg", "limThere", "limForeign", "limStamped", "limUnlinked", "openForeign")}

    for who, key, reached in ((creator, "c", {ids["limMine"], ids["limStamped"]}), (member, "m", set())):
        gated = {a.get("_key") or a.get("id") for a in await provider.get_gated_apps(ids[key], org)}
        assert gated & ours == reached, who
        found = await provider.get_accessible_virtual_record_ids(who, org, raise_on_error=True)
        assert set(found) & {f"v-{a}" for a in ours} == {f"v-{a}" for a in reached}, who
        for app_id in ours:
            got = await provider.check_record_access_with_details(who, org, f"r-{app_id}")
            assert (got is not None) == (app_id in reached), (who, app_id)
        context = await provider.get_entity_access_context(who, org)
        assert {a["id"] for a in context["apps"]} & ours == reached, who
        listed, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=org,
            user_id=who, scope="team", search=suffix, limit=50, is_admin=False)
        assert {d.get("_key") or d.get("id") for d in listed} & ours == reached, who
        # With no scope a member's list hides the limited team connectors whose limit does not name them: a creator is still
        # shown theirs with no link to it, to manage it. An unlimited one stays.
        listed, _ = await provider.get_filtered_connector_instances(
            collection=CollectionNames.APPS.value, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=org,
            user_id=who, search=suffix, limit=50, is_admin=False)
        named = reached | {ids["open"]} | ({ids["limUnlinked"]} if who == creator else set())
        assert {d.get("_key") or d.get("id") for d in listed} & (ours | {ids["open"]}) == named, who
        containers = await provider.get_accessible_containers(who, org)
        assert set(containers.app_ids) & ours == reached, who
        access = await provider.get_knowledge_hub_access_v3(ids[key], org)
        for app_id in reached:      # the connector's page lists its group for whom passes the gate
            page = await provider.get_knowledge_hub_connector_page_v3(
                app_id=app_id, org_id=org, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
                grants_by_connector=access["by_connector"], limit=50, flatten=False, sort_field="name", sort_dir="ASC",
                include_total=True)
            assert {row["id"] for row in page["rows"]} == {f"g-{app_id}"}, (who, app_id)


async def test_a_wide_connector_without_an_org_id_lists_its_children_in_every_order(
    neo4j_provider, neo4j_settings, monkeypatch,
) -> None:
    """A connector with more children than the split browse reads up front lists the rest from a window over its edges; a
    connector without an orgId that the org links is the start of that window too, in any order (Neo4j's split browse)."""
    suffix = uuid.uuid4().hex[:8]
    org, creator = f"org-w-{suffix}", f"c-{suffix}"
    wide, user = f"wide-{suffix}", f"u-{suffix}"
    groups = [f"g{i}-{suffix}" for i in range(4)]
    nodes = [
        _node("User", user, orgId=org, userId=creator, email=f"w-{suffix}@example.com", fullName="Creator"),
        _node("Organization", org, with_org=False, name="A", accountType="enterprise", isActive=True),
        app(wide, wide, connector="JIRA", app_group="Test", permissionModel="APP_LEVEL", accessLimit="CREATOR",
            createdBy=creator, vectorMembershipBackfilled=True, with_org=False),
        *(rg(g, g, group_type="PROJECT", connector="JIRA", connectorId=wide, orgId=org) for g in groups),
    ]
    edges = [bt(user, org, entity_type="ORGANIZATION"), user_app(user, wide),
             {"type": "ORG_APP_RELATION", "from": org, "to": wide, "props": {"createdAtTimestamp": TS}},
             *(e for g in groups for e in (nr(wide, g), bt(g, wide), ip(g, wide)))]
    await load_into_neo4j(neo4j_settings, nodes, edges)
    monkeypatch.setattr(neo4j_provider, "_KH_SPLIT_START_MAX", 1)      # every start with two children is wide
    access = await neo4j_provider.get_knowledge_hub_access_v3(user, org)
    assert wide in access["gated_app_ids"]
    for sort_dir in ("ASC", "DESC"):
        page = await neo4j_provider.get_knowledge_hub_connector_page_v3(
            app_id=wide, org_id=org, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
            grants_by_connector=access["by_connector"], limit=50, flatten=False, sort_field="name", sort_dir=sort_dir,
            include_total=True)
        assert {row["id"] for row in page["rows"]} == set(groups), sort_dir
