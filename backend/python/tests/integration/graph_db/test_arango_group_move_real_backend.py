"""A stand-in group's grants move to the person it stood for (``migrate_group_to_user_by_external_id``), one of them into a record that is
gone: ArangoDB, where a grant can outlive its node. No grant is inserted into a node with no document (``GraphWriteError``), so that one is
left out; every other grant moves and the group goes. Runs in backend-matrix's ArangoDB job. Environment: ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.models.entities import AppUserGroup
from tests.integration.graph_db import grant_writers_support as gw
from tests.integration.real_graph import backend_unavailable, connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(180)]

R, U, P, G = gw.R, gw.U, gw.P, "groups"
JOB = "grant-writers"


@pytest.fixture
async def arango() -> AsyncIterator[Any]:
    try:
        provider = await connect_arango(logging.getLogger("arango-group-move-it"), "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    yield provider
    await provider.disconnect()


@pytest.mark.parametrize("gone", ["one", "all"])
async def test_a_group_with_a_grant_into_a_gone_record_moves_the_others(arango: Any, gone: str) -> None:  # noqa: ANN401
    w = await gw.seed(arango, 1, 1)
    user, group = w.users[0], f"gw-group-{w.conn}"
    kept, removed = ([w.shared], [w.replaced]) if gone == "one" else ([], [w.shared, w.replaced])
    logger = logging.getLogger("arango-group-move-it")
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, arango), AsyncMock())
    processor.org_id = w.org
    try:
        with for_org(w.org, job=JOB):
            await arango.batch_upsert_user_groups([AppUserGroup(id=group, org_id=w.org, app_name=Connectors.CONFLUENCE, connector_id=w.conn,
                                                                source_user_group_id="account-1", name="account-1")])
            await arango.batch_create_edges([{"from_id": group, "from_collection": G, "to_id": r, "to_collection": R, "type": "GROUP", "role": "WRITER",
                                              "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for r in (w.shared, w.replaced)], P)
            # the records only: their grants stay behind
            await arango.http_client.execute_aql("FOR d IN records FILTER d._key IN @keys REMOVE d IN records", {"keys": removed})

            await processor.migrate_group_to_user_by_external_id("account-1", f"{user}@example.com", w.conn)

            held = {e["_to"]: e["role"] for e in await arango.get_edges_from_node(f"{U}/{user}", P, raise_on_error=True) if e["_to"].startswith(f"{R}/")}
            assert held == {f"{R}/{r}": "WRITER" for r in kept}
            assert await arango.get_document(group, G) is None
            assert await arango.get_edges_from_node(f"{G}/{group}", P, raise_on_error=True) == []
    finally:
        with for_org(w.org, job=JOB):
            await arango.delete_edges_from(group, G, P)
            await arango.delete_nodes([group], G)
        await gw.remove(arango, w)
