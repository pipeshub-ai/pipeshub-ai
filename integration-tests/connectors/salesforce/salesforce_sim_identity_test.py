# pyright: ignore-file

"""Salesforce: which PipesHub user a Salesforce user's access lands on (simulator only, Neo4j graph).

PipesHub's graph does not stop two User nodes from having the same e-mail in one org: a connector that lists a
person with no PipesHub user yet writes an inactive placeholder (batch_upsert_app_users: look up by e-mail, create
when missing), and two connectors listing the same person at the same time can each create one. The person's
login stays on one node; the others are inactive placeholders.

  TC-SF-ID-01  with an inactive placeholder beside a person's login (same e-mail, same org), the person's
               per-record access still lands on their login (KNOWN BUG: it lands on the newest node)
  TC-SF-ID-02  three connectors syncing the same new people at the same time leave one User node per e-mail
               (the race below, through the product; whether their user syncs overlap depends on timing)
  TC-SF-ID-03  two transactions writing the same new person as a connector does (batch_upsert_app_users), the
               second one reading before the first commits, leave one User node (KNOWN BUG: two)
"""

import asyncio
import logging
import time
import uuid

import pytest
import pytest_asyncio

from connectors.salesforce.access import _access_diff, _simulated_only  # type: ignore[import-not-found]
from connectors.salesforce.conftest import (  # type: ignore[import-not-found]
    add_salesforce_connector,
    remove_salesforce_connector,
)
from connectors.salesforce.constants import SYNC_TIMEOUT_SEC  # type: ignore[import-not-found]
from connectors.salesforce.scenario import DOMAIN, email, scenario  # type: ignore[import-not-found]
from helper.graph_provider_utils import wait_for_sync_completion
from pipeshub_client import PipeshubClient

logger = logging.getLogger("salesforce-sim-identity")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.salesforce,
    pytest.mark.salesforce_sim,
    pytest.mark.asyncio(loop_scope="session"),
]

RACE_PEOPLE = 100
RACE_CONNECTORS = 3


def _neo4j_only(graph_provider) -> None:
    if not hasattr(graph_provider, "client") or "neo4j" not in type(graph_provider).__name__.lower():
        pytest.skip("writes and counts User nodes with Cypher: Neo4j only")


async def _cypher(graph_provider, query: str, **params) -> list:
    return await graph_provider.client.execute_query(query, params)


@pytest.fixture(scope="module")
def org_id(pipeshub_client: PipeshubClient) -> str:
    return pipeshub_client.org_id


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def placeholder(salesforce_source, salesforce_base_org, salesforce_users, graph_provider, org_id):
    """An inactive placeholder User for maya beside her login, as a connector writes one, listed after the login
    by the look-up the connector makes (``get_nodes_by_field_in``: the e-mail index returns equal e-mails in node
    order, and Neo4j may hand a new node a freed, lower id, so it is written again until it comes last)."""
    _simulated_only(salesforce_source)
    _neo4j_only(graph_provider)
    mail = email("maya")
    key = ""
    for _ in range(10):
        key = f"sf-it-placeholder-{uuid.uuid4().hex[:12]}"
        now = int(time.time() * 1000)
        await graph_provider.batch_upsert_nodes(
            [{"id": key, "email": mail, "orgId": org_id, "isActive": False, "fullName": "maya Rao",
              "userId": f"sf-placeholder-{key}", "connectorStub": True, "createdAtTimestamp": now,
              "updatedAtTimestamp": now}],
            collection="users")
        listed = await _cypher(graph_provider, "MATCH (n:User) WHERE n.email IN $values RETURN n.id AS id",
                               values=[mail])
        if listed and listed[-1]["id"] == key and len(listed) == 2:
            break
        await _cypher(graph_provider, "MATCH (u:User {id: $id}) DETACH DELETE u", id=key)
        key = ""
    assert key, "could not write a placeholder listed after maya's login"
    yield key
    await _cypher(graph_provider, "MATCH (u:User {id: $id}) DETACH DELETE u", id=key)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def salesforce_connector(placeholder, salesforce_connector):
    """The conftest's connector, first synced after the placeholder (above) is written."""
    return salesforce_connector


class TestSalesforceIdentity:

    @pytest.mark.order(1)
    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: salesforce/connector.py _sync_permissions_edges builds email_to_user_id from every User node with "
        "the e-mail (dict comprehension, the last node wins), so the per-record PERMISSION edges go to an inactive "
        "placeholder instead of the person's login, who then reads only products."))
    async def test_tc_sf_id_01_access_lands_on_the_login(self, placeholder, salesforce_source, salesforce_connector,
                                                         salesforce_users, graph_provider, org_id):
        edges = await _cypher(graph_provider, "MATCH (u:User {id: $id})-[:PERMISSION]->(r:Record {connectorId: $c}) "
                                              "RETURN count(r) AS n", id=placeholder, c=salesforce_connector)
        logger.info("per-record edges on the placeholder: %s", edges[0]["n"])
        maya = {email("maya"): salesforce_users[email("maya")]}
        problems = await _access_diff(salesforce_source, graph_provider, salesforce_connector, maya, org_id)
        assert not problems and edges[0]["n"] == 0, (edges[0]["n"], problems[:10])

    @pytest.mark.order(2)
    @pytest.mark.xfail(strict=False, reason=(
        "KNOWN BUG (a race, so not strict): Neo4jProvider.batch_upsert_app_users looks a person up by e-mail and "
        "creates a placeholder when none is found, with no uniqueness on (orgId, email) for User nodes; two "
        "connectors syncing the same new person at once both create one."))
    async def test_tc_sf_id_02_concurrent_first_syncs_make_one_user_per_person(
            self, salesforce_source, pipeshub_client, graph_provider, tmp_path_factory):
        _simulated_only(salesforce_source)
        _neo4j_only(graph_provider)
        tag = uuid.uuid4().hex[:6]
        org = scenario(salesforce_source.admin_email)
        people = [f"race{tag}.{i:02d}@{DOMAIN}" for i in range(RACE_PEOPLE)]
        org["users"] += [{"key": f"race{i}", "first": f"race{i}", "last": "Person", "role": "rep", "email": mail}
                         for i, mail in enumerate(people)]
        salesforce_source.load(org)
        connectors: list[str] = []
        try:
            for _ in range(RACE_CONNECTORS):
                connectors.append(await add_salesforce_connector(salesforce_source, pipeshub_client,
                                                                 tmp_path_factory.mktemp("salesforce-race")))
            for connector_id in connectors:  # back to back: both first syncs list the same new people
                pipeshub_client.toggle_sync(connector_id, enable=True)
            await asyncio.gather(*(wait_for_sync_completion(pipeshub_client, graph_provider, c,
                                                            timeout=SYNC_TIMEOUT_SEC) for c in connectors))
            rows = await _cypher(graph_provider, "MATCH (u:User) WHERE u.email IN $emails "
                                                 "RETURN u.email AS email, count(u) AS n", emails=people)
            counts = {r["email"]: r["n"] for r in rows}
            twice = {m: n for m, n in counts.items() if n > 1}
            logger.info("User nodes per new person: %d people, %d with more than one", len(counts), len(twice))
            assert len(counts) == RACE_PEOPLE and not twice, twice
        finally:
            for connector_id in connectors:
                await remove_salesforce_connector(salesforce_source, pipeshub_client, graph_provider, connector_id)
            await _cypher(graph_provider, "MATCH (u:User) WHERE u.email IN $emails DETACH DELETE u", emails=people)

    @pytest.mark.order(3)
    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: Neo4jProvider.batch_upsert_app_users looks the person up by e-mail and creates a User node "
        "when none is found, and nothing makes (orgId, email) unique for User nodes, so a second writer that "
        "looked before the first committed creates a second node for the same person in the same org."))
    async def test_tc_sf_id_03_concurrent_writes_of_one_new_person(self, salesforce_source, salesforce_connector,
                                                                   graph_provider, org_id):
        from app.config.constants.arangodb import Connectors  # noqa: PLC0415 - backend on sys.path (conftest)
        from app.models.entities import AppUser  # noqa: PLC0415

        mail = f"race{uuid.uuid4().hex[:6]}@{DOMAIN}"

        def person() -> AppUser:
            return AppUser(app_name=Connectors.SALESFORCE, connector_id=salesforce_connector, org_id=org_id,
                           source_user_id="005RACE", email=mail, full_name="Race Person")
        first = await graph_provider.begin_transaction([], ["users"], explicit=True)
        second = await graph_provider.begin_transaction([], ["users"], explicit=True)
        try:
            await graph_provider.batch_upsert_app_users([person()], transaction=first, org_id=org_id)
            # The second writer looks the person up while the first has not committed (it then waits for the
            # first's lock on the org node, to add its own membership edge).
            late = asyncio.create_task(
                graph_provider.batch_upsert_app_users([person()], transaction=second, org_id=org_id))
            await asyncio.sleep(2)
            await graph_provider.commit_transaction(first)
            await asyncio.wait_for(late, timeout=60)
            await graph_provider.commit_transaction(second)
            rows = await _cypher(graph_provider, "MATCH (u:User) WHERE u.email = $e AND u.orgId = $o "
                                                 "RETURN count(u) AS n", e=mail, o=org_id)
            logger.info("User nodes for one person written twice at once: %d", rows[0]["n"])
            assert rows[0]["n"] == 1, rows[0]["n"]
        finally:
            for tx in (first, second):
                try:
                    await graph_provider.rollback_transaction(tx)
                except Exception as e:  # noqa: BLE001 - a committed transaction has nothing to roll back
                    logger.debug("rollback of %s: %s", tx, e)
            await _cypher(graph_provider, "MATCH (u:User {email: $e}) DETACH DELETE u", e=mail)
