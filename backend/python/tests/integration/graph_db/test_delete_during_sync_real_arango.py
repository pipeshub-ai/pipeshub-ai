"""Deleting a connector while its sync writes waits for the sync's transaction, on ArangoDB as on Neo4j and PostgreSQL.

A sync transaction that writes grants holds the connector's ``apps`` document until it commits (``common.grant_locks``):
seconds for a slice of 100 records. The delete marks the same document DELETING. ArangoDB refuses a write of a held
document after about a second, and the mark gave up after six refusals, so the delete answered 500.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait arango-graph-it
  cd backend/python && ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_delete_during_sync_real_arango.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.services.connector_delete_request import request_connector_delete
from tests.integration.real_graph import backend_unavailable, connect_arango
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(120)]

logger = logging.getLogger("delete-during-sync-it")
APPS, ORGS = CollectionNames.APPS.value, CollectionNames.ORGS.value
# What a grant write does to the connector's document (``_lock_docs_aql``).
LOCK = f'FOR d IN {APPS} FILTER d._key == @k REPLACE d WITH UNSET(d, "_id", "_key", "_rev") IN {APPS} OPTIONS {{ skipDocumentValidation: true }} RETURN 1'


@pytest.fixture
async def connector() -> AsyncIterator[tuple[Any, dict]]:
    try:
        graph = await connect_arango(logger, "delete_during_sync_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    run = uuid.uuid4().hex[:10]
    now = {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    app = {"_key": f"nc-{run}", "id": f"nc-{run}", "name": "Files", "type": "Nextcloud", "appGroup": "Nextcloud", "scope": "team",
           "orgId": f"org-{run}", "isActive": True, "status": "SYNCING", **now}
    await graph.batch_upsert_nodes([{"_key": app["orgId"], "id": app["orgId"], "name": "it", "accountType": "individual",
                                     "isActive": True, **now}], ORGS)
    await graph.batch_upsert_nodes([app], APPS)
    yield graph, app
    await graph.delete_nodes([app["id"]], APPS)
    await graph.delete_nodes([app["orgId"]], ORGS)
    await graph.disconnect()


async def _sync(graph: Any, app_id: str, started: asyncio.Event, *, slices: int, seconds: float) -> None:  # noqa: ANN401
    """Slices as a sync writes them: each a transaction that holds the connector's document to its commit."""
    for _ in range(slices):
        txn = await graph.begin_transaction(read=[], write=[APPS, ORGS])
        try:
            await graph.http_client.execute_aql(LOCK, {"k": app_id}, txn_id=txn)
            started.set()
            await asyncio.sleep(seconds)
            await graph.commit_transaction(txn)
        except BaseException:      # the delete got through, or failed, and the test ends the sync, at whatever step
            await asyncio.shield(graph.rollback_transaction(txn))
            raise
        await asyncio.sleep(0.05)      # the next slice's lookups, before its first grant


# The second sync would run for longer than the mark waits: only a delete that gets in between two of its slices passes.
@pytest.mark.parametrize(("slices", "seconds"), [(1, 9.0), (60, 1.5)], ids=["one-long-slice", "slices-back-to-back"])
async def test_the_delete_waits_for_the_syncs_transaction(connector: tuple[Any, dict], slices: int, seconds: float) -> None:
    graph, app = connector
    producer, started = MagicMock(send_message=AsyncMock()), asyncio.Event()
    sync = asyncio.create_task(_sync(graph, app["id"], started, slices=slices, seconds=seconds))
    await started.wait()
    asked = time.monotonic()
    try:
        deleted = await request_connector_delete(
            graph, producer, app["orgId"], app["id"], app, config_service=InMemoryConfigService(), actor="u1", logger=logger,
        )
        waited = time.monotonic() - asked
    finally:
        sync.cancel()
        await asyncio.gather(sync, return_exceptions=True)

    assert deleted is True
    assert (await graph.get_document(app["id"], APPS))["status"] == "DELETING"
    assert [c.kwargs["message"]["eventType"] for c in producer.send_message.await_args_list] == ["appDisabled", "nextcloud.delete"]
    assert waited >= seconds - 0.5, "the sync's transaction committed first"
