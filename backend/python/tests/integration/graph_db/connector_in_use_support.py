"""Which agents hold up the delete of a connector, on a real store: ``check_connector_in_use`` with ``agents_that_can_use``.

``test_connector_in_use_real_backends.py`` runs it on Neo4j and ArangoDB, ``postgres/test_connector_in_use.py`` on PostgreSQL.
"""

from __future__ import annotations

import contextlib
import secrets
import uuid
from typing import TYPE_CHECKING

from app.config.constants.arangodb import AccessLimit, CollectionNames, Connectors
from app.core.org_context import for_org
from app.modules.agents.knowledge_scope import agents_that_can_use, connector_uses
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ORGS, USERS, APPS = CollectionNames.ORGS.value, CollectionNames.USERS.value, CollectionNames.APPS.value
AGENTS, KNOWLEDGE = CollectionNames.AGENT_INSTANCES.value, CollectionNames.AGENT_KNOWLEDGE.value

# Agent: who made it, and the account a service agent is bound to. "removed" is an account that was removed, "gone" one without a record.
_AGENTS = {
    "creators": ("creator", {}),
    "colleagues": ("colleague", {}),
    "orphan": ("removed", {}),
    "service": ("creator", {"isServiceAccount": True}),
    "bound": ("creator", {"isServiceAccount": True, "serviceAccountUserId": "account"}),
    "unbacked": ("creator", {"isServiceAccount": True, "serviceAccountUserId": "gone"}),
}
# Connector: its fields, and the agents that hold up its delete.
_CONNECTORS = {
    "personal": ({"type": "Google Drive", "scope": "personal"}, {"creators"}),
    "limited": ({"type": "Google Drive", "scope": "team", "accessLimit": AccessLimit.CREATOR.value}, {"creators"}),
    "everyone": ({"type": "Google Drive", "scope": "team", "accessLimit": AccessLimit.ORG.value}, set(_AGENTS)),
    "team": ({"type": "Google Drive", "scope": "team"}, set(_AGENTS)),
    "collection": ({"type": Connectors.KNOWLEDGE_BASE.value, "scope": "personal"}, {"creators", "unbacked"}),
    # The colleague and the service account were given this one.
    "shared": ({"type": Connectors.KNOWLEDGE_BASE.value, "scope": "personal"}, {"creators", "colleagues", "bound", "unbacked"}),
    # Off and hidden: no access check admits anybody, so an agent of anybody counts; a service agent never searches this one.
    "switched-off": ({"type": "Google Drive", "scope": "personal", "recordsWhenOff": "hide", "adminOffAt": 1}, {"creators", "colleagues", "orphan"}),
    # The limit is read without the access check: weighed as if it were on.
    "limited-off": ({"type": "Google Drive", "scope": "team", "accessLimit": AccessLimit.CREATOR.value, "recordsWhenOff": "hide",
                     "adminOffAt": 1}, {"creators"}),
}


async def check(graph: IGraphDBProvider, *, without_owner_counts: bool) -> None:
    """``without_owner_counts``: whether the store names an agent whose creator has no user record. PostgreSQL does, by the
    agent's own organization; Neo4j and ArangoDB know its organization only from that record."""
    run = uuid.uuid4().hex[:10]
    org, other = secrets.token_hex(12), secrets.token_hex(12)  # the only shape PostgreSQL takes
    now = get_epoch_timestamp_in_ms()
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    seeded: dict[str, list[str]] = {ORGS: [org], USERS: [], APPS: [], AGENTS: [], KNOWLEDGE: []}

    def key(name: str, collection: str) -> str:
        seeded[collection].append(f"{name}-{run}")
        return f"{name}-{run}"

    people = {who: key(who, USERS) for who in ("creator", "colleague", "account", "removed")}
    agents = {name: key(f"agent-{name}", AGENTS) for name in (*_AGENTS, "deleted", "ownerless")}
    apps = {name: key(f"app-{name}", APPS) for name in _CONNECTORS}
    links = [(agent, app, key(f"source-{agent}-{app}", KNOWLEDGE)) for agent in agents for app in apps]
    try:
        with for_org(org, job="it"):
            assert await graph.batch_upsert_nodes([{"_key": org, "accountType": "individual", "isActive": True, "name": org}], ORGS)
            assert await graph.batch_upsert_nodes([
                {"_key": k, "userId": f"uid-{k}", "orgId": org, "email": f"{k}@example.com", "isActive": who != "removed"}
                for who, k in people.items()
            ], USERS)
            assert await graph.batch_upsert_nodes([
                {"_key": apps[name], "orgId": org, "name": name, "appGroup": "Google Workspace", "isActive": True,
                 "createdBy": f"uid-{people['creator']}", **stamps, **fields}
                for name, (fields, _) in _CONNECTORS.items()
            ], APPS)
            assert await graph.batch_create_edges([
                {"from_id": org, "from_collection": ORGS, "to_id": k, "to_collection": APPS, "createdAtTimestamp": now} for k in apps.values()
            ], CollectionNames.ORG_APP_RELATION.value)
            assert await graph.batch_create_edges([
                {"from_id": people[who], "from_collection": USERS, "to_id": apps["shared"], "to_collection": APPS,
                 "type": "USER", "role": "READER", **stamps} for who in ("colleague", "account")
            ], CollectionNames.PERMISSION.value)
            plain = {"description": "d", "startMessage": "s", "systemPrompt": "p", "models": [], "isDeleted": False, **stamps}
            docs = [
                {"_key": agents[name], "name": name, "createdBy": people[made_by], **plain, **fields}
                for name, (made_by, fields) in _AGENTS.items()
            ] + [{"_key": agents["deleted"], "name": "deleted", "createdBy": people["creator"], **plain, "isDeleted": True}]
            docs.append({"_key": agents["ownerless"], "name": "ownerless", "createdBy": f"gone-{run}", **plain})
            for doc in docs:
                if "serviceAccountUserId" in doc:
                    doc["serviceAccountUserId"] = f"uid-{people.get(doc['serviceAccountUserId'], f'gone-{run}')}"
            assert await graph.batch_upsert_nodes(docs, AGENTS)
            assert await graph.batch_upsert_nodes([
                {"_key": k, "connectorId": apps[app], "filters": "{}", "createdBy": people["creator"], **stamps} for _, app, k in links
            ], KNOWLEDGE)
            assert await graph.batch_create_edges([
                {"from_id": agents[agent], "from_collection": AGENTS, "to_id": k, "to_collection": KNOWLEDGE, **stamps} for agent, _, k in links
            ], CollectionNames.AGENT_HAS_KNOWLEDGE.value)

            ownerless = {"ownerless"} if without_owner_counts else set()
            named = {agents[a]: a for a in {*_AGENTS, *ownerless}}
            for name, (_, expected) in _CONNECTORS.items():
                naming = await graph.check_connector_in_use(apps[name])
                assert {a["id"]: a["name"] for a in naming} == named, name
                using = await agents_that_can_use(graph, apps[name], naming, org)
                assert {a["name"] for a in using} == expected | ownerless, name

            # What a delete compares once the connector is marked: the mark changes nothing in it, a new grant does.
            shared, naming = apps["shared"], await graph.check_connector_in_use(apps["shared"])
            uses = await connector_uses(graph, shared, naming)
            assert await graph.update_node(shared, APPS, {"status": "DELETING"})
            assert await connector_uses(graph, shared, await graph.check_connector_in_use(shared)) == uses
            assert await graph.batch_create_edges([
                {"from_id": people["creator"], "from_collection": USERS, "to_id": shared, "to_collection": APPS,
                 "type": "USER", "role": "READER", **stamps}], CollectionNames.PERMISSION.value)
            assert await connector_uses(graph, shared, await graph.check_connector_in_use(shared)) != uses

        # An agent of another organization that names the same connectors holds up nothing here, and is not told of.
        foreign = await _agent_of_another_organization(graph, other, apps, run)
        with for_org(org, job="it"):
            for name in _CONNECTORS:
                assert {a["id"] for a in await graph.check_connector_in_use(apps[name])} == set(named), name
        with for_org(other, job="it"):
            for name in _CONNECTORS:
                assert [a["id"] for a in await graph.check_connector_in_use(apps[name])] == [foreign], name
    finally:
        for of, docs_of in ((org, seeded), (other, _foreign_keys(other, apps, run))):
            with for_org(of, job="it"):
                for collection, keys in docs_of.items():
                    with contextlib.suppress(Exception):
                        await graph.delete_nodes_and_edges(keys, collection)


def _foreign_keys(org: str, apps: dict[str, str], run: str) -> dict[str, list[str]]:
    return {ORGS: [org], USERS: [f"foreigner-{run}"], AGENTS: [f"agent-foreign-{run}"], KNOWLEDGE: [f"source-foreign-{app}" for app in apps.values()]}


async def _agent_of_another_organization(graph: IGraphDBProvider, org: str, apps: dict[str, str], run: str) -> str:
    keys, now = _foreign_keys(org, apps, run), get_epoch_timestamp_in_ms()
    stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    (person,), (agent,) = keys[USERS], keys[AGENTS]
    with for_org(org, job="it"):
        assert await graph.batch_upsert_nodes([{"_key": org, "accountType": "individual", "isActive": True, "name": org}], ORGS)
        assert await graph.batch_upsert_nodes([
            {"_key": person, "userId": f"uid-{person}", "orgId": org, "email": f"{person}@example.com", "isActive": True}], USERS)
        assert await graph.batch_upsert_nodes([
            {"_key": agent, "name": "foreign", "createdBy": person, "description": "d", "startMessage": "s", "systemPrompt": "p",
             "models": [], "isDeleted": False, **stamps}], AGENTS)
        assert await graph.batch_upsert_nodes([
            {"_key": k, "connectorId": app, "filters": "{}", "createdBy": person, **stamps}
            for k, app in zip(keys[KNOWLEDGE], apps.values(), strict=True)], KNOWLEDGE)
        assert await graph.batch_create_edges([
            {"from_id": agent, "from_collection": AGENTS, "to_id": k, "to_collection": KNOWLEDGE, **stamps} for k in keys[KNOWLEDGE]
        ], CollectionNames.AGENT_HAS_KNOWLEDGE.value)
    return agent
