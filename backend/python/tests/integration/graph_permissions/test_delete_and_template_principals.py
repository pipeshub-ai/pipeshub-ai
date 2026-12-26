"""On a real Neo4j: who may delete a synced record at a person's request, and whose teams open a template."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import DeleteSource

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = pytest.mark.integration

ORG, OTHER = "dtp-org", "dtp-other"
SEED = """
CREATE (me:User {id: 'dtp-me', userId: 'dtp-person', orgId: $org, email: 'dtp@example.com', isActive: true}),
       (twin:User {id: 'dtp-twin', userId: 'dtp-person', orgId: $other, email: 'dtp@example.com', isActive: true}),
       (mine:Teams {id: 'dtp-mine', orgId: $org}), (theirs:Teams {id: 'dtp-theirs', orgId: $other}),
       (gone:SourceAccount {id: 'dtp-gone', orgId: $org, connectorId: 'dtp-c', state: 'withdrawn'}),
       (account:SourceAccount {id: 'dtp-account', orgId: $org, connectorId: 'dtp-c'}),
       (group:Group {id: 'dtp-group', orgId: $org}),
       (me)-[:PERMISSION {type: 'USER', role: 'READER'}]->(mine),
       (twin)-[:PERMISSION {type: 'USER', role: 'READER'}]->(theirs),
       (me)-[:AUTHENTICATED_AS {connectorId: 'dtp-c'}]->(gone),
       (me)-[:AUTHENTICATED_AS {connectorId: 'dtp-c'}]->(account),
       (account)-[:PERMISSION {type: 'USER', role: 'READER'}]->(group),
       (mine)-[:PERMISSION {type: 'TEAM', role: 'READER'}]->(:AgentTemplate {id: 'dtp-t-mine', name: 'Mine'}),
       (theirs)-[:PERMISSION {type: 'TEAM', role: 'READER'}]->(:AgentTemplate {id: 'dtp-t-theirs', name: 'Theirs'})
WITH me, mine, gone, account, group
UNWIND [['dtp-r-none', null, null], ['dtp-r-reader', me, 'READER'], ['dtp-r-writer', me, 'WRITER'],
        ['dtp-r-team', mine, 'WRITER'], ['dtp-r-account', account, 'OWNER'], ['dtp-r-group', group, 'WRITER'],
        ['dtp-r-gone', gone, 'OWNER']] AS row
CREATE (r:Record {id: row[0], orgId: $org, connectorId: 'dtp-c', connectorName: 'BOX', origin: 'CONNECTOR',
                  recordName: row[0], externalRecordId: row[0], recordType: 'FILE', version: 0, isDeleted: false})
WITH r, row[1] AS holder, row[2] AS role WHERE holder IS NOT NULL
CREATE (holder)-[:PERMISSION {type: 'USER', role: role}]->(r)
"""


@pytest.fixture
async def store(neo4j_provider: Neo4jProvider) -> AsyncIterator[Neo4jProvider]:
    drop = "MATCH (n) WHERE n.id STARTS WITH 'dtp-' DETACH DELETE n"
    await neo4j_provider.client.execute_query(drop)
    await neo4j_provider.client.execute_query(SEED, parameters={"org": ORG, "other": OTHER})
    yield neo4j_provider
    await neo4j_provider.client.execute_query(drop)


async def _there(store: Neo4jProvider, record_id: str) -> bool:
    return bool(await store.client.execute_query("MATCH (r:Record {id: $id}) RETURN r.id AS id", parameters={"id": record_id}))


@pytest.mark.parametrize(("record_id", "allowed"), [
    ("dtp-r-none", False), ("dtp-r-reader", False), ("dtp-r-gone", False),
    ("dtp-r-writer", True), ("dtp-r-team", True), ("dtp-r-account", True), ("dtp-r-group", True),
])
async def test_a_person_deletes_a_synced_record_with_a_deleting_role_only(
    store: Neo4jProvider, record_id: str, *, allowed: bool
) -> None:
    result = await store.delete_record(record_id, "dtp-person", ORG)
    assert (result["success"], await _there(store, record_id)) == (allowed, not allowed), result
    if not allowed:
        assert result["code"] == 403


async def test_a_connectors_own_delete_asks_for_no_role(store: Neo4jProvider) -> None:
    result = await store.delete_record("dtp-r-none", "dtp-person", ORG, delete_source=DeleteSource.CONNECTOR)
    assert result["success"] is True and not await _there(store, "dtp-r-none")


async def test_a_template_opens_through_the_teams_of_this_organizations_user_only(store: Neo4jProvider) -> None:
    mine = await store.get_template("dtp-t-mine", "dtp-me", raise_on_error=True)
    assert mine is not None and mine["access_type"] == "TEAM"
    assert await store.get_template("dtp-t-theirs", "dtp-me", raise_on_error=True) is None
    assert await store.get_template("dtp-t-theirs", "dtp-twin", raise_on_error=True) is not None
