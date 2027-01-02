"""On PostgreSQL: a Zendesk requester, granted READ on their ticket, reads none of the tags, agent-only status label,
assignee, submitting agent or agent group name Zendesk hides from them, once the connector re-reads a ticket stored
before ticket model 3 (the Neo4j and ArangoDB run is ``../test_zendesk_end_user_fields_real_backends.py``).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import uuid

import pytest

from app.core.org_context import OrgContext, bind
from tests.integration.graph_db.zendesk_end_user_fields_support import (
    AGENT_GROUP_NAME,
    TICKET_ID,
    build_world,
    check_refresh_clears_an_outside_agents_person_edges,
    check_refresh_clears_what_zendesk_hides,
    check_refresh_stores_no_priority_where_zendesk_has_none,
)

from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


@pytest.fixture(autouse=True)
def _strict_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own writes, so the record schema is enforced (the folder turns it off for its hand-built graphs)."""
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")


@pytest.mark.parametrize("check", [
    check_refresh_clears_what_zendesk_hides, check_refresh_clears_an_outside_agents_person_edges,
    check_refresh_stores_no_priority_where_zendesk_has_none,
], ids=["member_agent", "outside_agent_person_node", "no_priority"])
async def test_a_refreshed_ticket_holds_nothing_zendesk_hides_from_its_requester(
    pg_provider, pg_db, monkeypatch, check
) -> None:
    monkeypatch.setenv("PG_RUNTIME_SERVICE", "connectors")
    org = uuid.uuid4().hex[:24]
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        try:
            world = await build_world(pg_provider, with_org_node=False, org_id=org)
            await check(world)
        finally:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def test_the_requester_finds_their_ticket_at_the_app_root_and_never_the_folder_name(pg_provider, pg_db, monkeypatch) -> None:
    """The Knowledge Hub listing, served from kg once the connector is promoted: the ticket is listed to its
    requester at the app root, and no page names the agent group."""
    monkeypatch.setenv("PG_RUNTIME_SERVICE", "connectors")
    org = uuid.uuid4().hex[:24]
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        try:
            world = await build_world(pg_provider, with_org_node=False, org_id=org)
            await check_refresh_clears_what_zendesk_hides(world)
        except BaseException:
            await _drop(pg_db, org)
            raise
    try:
        promoted, connectors = await flip(pg_db, org)
        assert promoted == connectors == 1, "the connector was not promoted to kg, so the listing is not kg's"
        requester = world.users["requester"]["id"]
        with bind(OrgContext(org, None, "job", "job:test", "t")):
            ticket = await world.connector.data_entities_processor.get_record_by_external_id(
                connector_id=world.connector_id, external_record_id=str(TICKET_ID)
            )
            access = await pg_provider.get_knowledge_hub_access_v3(requester, org)
            kw = {"grantee_ids": access["grantee_ids"], "gated_app_ids": access["gated_app_ids"],
                  "grants_by_connector": access["by_connector"], "user_key": requester}
            pages = {
                flatten: await pg_provider.get_knowledge_hub_connector_page_v3(
                    world.connector_id, org, limit=50, flatten=flatten, start_id=world.connector_id, start_type="app",
                    filters={}, **kw,
                )
                for flatten in (False, True)
            }
        assert [row["id"] for row in pages[False]["rows"]] == [ticket.id]
        assert ticket.id in {row["id"] for row in pages[True]["rows"]}
        for page in pages.values():
            assert AGENT_GROUP_NAME not in json.dumps(page, default=str)
    finally:
        await _drop(pg_db, org)


async def _drop(pg_db, org: str) -> None:
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
