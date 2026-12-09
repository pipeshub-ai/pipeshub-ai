"""On ArangoDB, the permission-role statements build one plan, not one per order of their grant-path loops.

Each grant path (group, role, team, organisation) once walked the record and its ancestors in a loop of
its own beside the loop over the user's grants. The optimizer tried both orders of every such pair: 2^4
plans of the whole statement, each about 200 nodes once the organisation checks were added, so planning
took ~0.4 s per permitted-records window. EXPLAIN's plan count shows it without timing anything.

  ARANGO_IT_URL=http://127.0.0.1:18529 pytest tests/integration/graph_db/test_permission_role_plan_count_arango.py -m integration
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityType
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

pytestmark = [pytest.mark.integration, pytest.mark.arango_only]

logger = logging.getLogger("permission-role-plan-count-it")
ARANGO_DB = "permission_plan_it"
# One plan today; a single new pair of interchangeable loops would make two. The 2^n blow-up is what fails.
MAX_PLANS = 2


@pytest.fixture(params=["arango"])
async def provider() -> AsyncIterator[ArangoHTTPProvider]:
    try:
        graph = await connect_arango(logger, ARANGO_DB)
    except Exception as exc:
        backend_unavailable("arango", exc)
    try:
        yield graph
    finally:
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            await disconnect()


async def _plans_created(provider: ArangoHTTPProvider, query: str, bind_vars: dict[str, Any]) -> int:
    client = provider.http_client
    session = await client._get_session()
    used = {k: v for k, v in bind_vars.items() if f"@{k}" in query}
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                            json={"query": query, "bindVars": used}) as resp:
        body = await resp.json()
    assert resp.status == 200, body
    return body["stats"]["plansCreated"]


_BINDS = {
    "users_col": CollectionNames.USERS.value, "user_key": "nobody", "org_id": "org-plan", "limit": 5, "offset": 0,
    "refs": [{"id": "r1", "connectorIds": ["c1"]}], "app_level_connector_ids": [], "within": None,
    "window": 100, "scan_cap": 1000, "completed": "COMPLETED",
}


@pytest.mark.parametrize("entity_type", [EntityType.RECORD.value, EntityType.DEPARTMENT.value])
async def test_the_permitted_records_statement_plans_once(provider: ArangoHTTPProvider, entity_type: str) -> None:
    query = provider._permitted_entity_records_aql(entity_type, filter_record_types=False)
    assert await _plans_created(provider, query, _BINDS) <= MAX_PLANS


@pytest.mark.parametrize(("node_type", "collection"), [
    ("record", CollectionNames.RECORDS.value),
    ("recordGroup", CollectionNames.RECORD_GROUPS.value),
])
async def test_a_role_subquery_plans_once(provider: ArangoHTTPProvider, node_type: str, collection: str) -> None:
    query = (f"LET u = DOCUMENT(@users_col, @user_key) FOR n IN {collection} LIMIT 1 "
             f"{provider._get_permission_role_aql(node_type, 'n', 'u')} RETURN permission_role")
    assert await _plans_created(provider, query, _BINDS) <= MAX_PLANS
