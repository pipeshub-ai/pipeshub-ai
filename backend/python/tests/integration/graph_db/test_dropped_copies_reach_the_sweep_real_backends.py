"""Records taken out of search whose event never got out are queued by the stranded-record sweep, and a
replacement copy still being written when they left cannot commit.

Against real Neo4j and ArangoDB: what the drop writes is what the sweep's indexed reads look for.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.indexing_main import _republish_stranded_records
from app.models.entities import Record
from app.modules.indexing.keep_old_copy import COMMITTABLE
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.conditions import EQ, NOT_TRUE, ONE_OF, Cond
from tests.integration.real_graph import connect_arango, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

LOGGER = logging.getLogger("dropped-copies-it")
RECORDS = CollectionNames.RECORDS.value


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    provider = await (connect_neo4j(LOGGER, monkeypatch) if request.param == "neo4j"
                      else connect_arango(LOGGER, "droppedcopies"))
    try:
        yield provider
    finally:
        await provider.disconnect()


@pytest.mark.parametrize("lost", ["event refused", "typed read fails", "existence read fails"])
async def test_the_sweep_queues_what_the_drop_could_not(
    graph: IGraphDBProvider, lost: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, connector = f"org-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    await graph.batch_upsert_nodes(
        [{"id": connector, "name": "n", "type": "Notion", "appGroup": "x", "scope": "team", "isActive": True,
          "orgId": org, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], CollectionNames.APPS.value)
    # Two pages with the same content, as a shared copy has: same content id and checksum.
    pages = [{"id": f"{connector}-{name}", "orgId": org, "recordName": name, "externalRecordId": f"x-{name}",
              "recordType": "WEBPAGE", "origin": "CONNECTOR", "connectorName": "NOTION", "connectorId": connector,
              "version": 0, "mimeType": "application/blocks", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
              "indexingStatus": "COMPLETED", "lastIndexTimestamp": 1, "virtualRecordId": "v-shared",
              "md5Checksum": "same", "hasIndexedCopy": True, "pendingVirtualRecordId": f"v-new-{name}"} for name in ("a", "b")]
    await graph.batch_upsert_nodes(pages, RECORDS)
    off = {**pages[0], "id": f"{connector}-off", "externalRecordId": "x-off", "indexingStatus": "AUTO_INDEX_OFF",
           "parseNowStatus": "STORED", "queuedAtTimestamp": 1}
    pages.append(off)
    await graph.batch_upsert_nodes([off], RECORDS)
    types = CollectionNames.WEBPAGES.value
    await graph.batch_upsert_nodes([{"id": p["id"], "orgId": org} for p in pages], types)
    await graph.batch_create_edges(
        [{"from_id": p["id"], "from_collection": RECORDS, "to_id": p["id"], "to_collection": types,
          "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for p in pages], CollectionNames.IS_OF_TYPE.value)

    sent: list[str] = []

    async def send_event(*, key: str, **_: Any) -> bool:  # noqa: ANN401
        sent.append(key)
        return True

    producer = MagicMock(send_event=send_event,
                         send_messages=AsyncMock(side_effect=lambda _t, messages: [False] * len(messages)))
    processor = DataSourceEntitiesProcessor(LOGGER, GraphDataStore(LOGGER, graph), MagicMock())
    processor.org_id, processor.messaging_producer = org, producer
    processor._access_changed = AsyncMock()
    failing = {"typed read fails": "get_typed_records_batch", "existence read fails": "get_existing_record_keys"}
    with monkeypatch.context() as patched:
        if lost == "typed read fails":
            patched.setattr(graph, failing[lost], AsyncMock(side_effect=ConnectionError("graph")))
        elif lost == "existence read fails":
            # The stores answer a failed existence read with nothing.
            patched.setattr(graph, failing[lost], AsyncMock(return_value=set()))
        records = [Record.from_arango_base_record(await graph.get_document(p["id"], RECORDS)) for p in pages]
        await processor.drop_indexed_copies(records, connector)
        await processor.queue_waiting_records(records, connector)

    pages.remove(off)
    stored = await graph.get_document(off["id"], RECORDS)
    assert stored["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value and not stored.get("parseNowStatus")
    assert not is_searchable_record(stored)
    for page in pages:
        stored = await graph.get_document(page["id"], RECORDS)
        assert stored["indexingStatus"] == ProgressStatus.NOT_STARTED.value and not is_searchable_record(stored)
        # The run that was writing v-new when the page left search: the conditions of SwapCommitter.commit.
        assert not await graph.update_node_fields_if(
            page["id"], RECORDS, {"virtualRecordId": page["pendingVirtualRecordId"]},
            [Cond("virtualRecordId", EQ, "v-shared"), Cond("pendingVirtualRecordId", EQ, page["pendingVirtualRecordId"]),
             Cond("indexingStatus", ONE_OF, list(COMMITTABLE)), Cond("isDeleted", NOT_TRUE)])

    async def direct(coroutine: Any) -> Any:  # noqa: ANN401
        return await coroutine

    async def sweep() -> None:
        await _republish_stranded_records(
            graph_provider=graph, logger=LOGGER, producer=producer, run_coordination=direct,
            concurrency_manager=None, page_size=100, org_id=org, owned_connectors=[connector])

    await sweep()
    assert sent == [], "not before they have waited long enough"
    for page in pages:
        await graph.update_node(page["id"], RECORDS, {"queuedAtTimestamp": 1})
    await sweep()
    assert sorted(sent) == sorted(p["id"] for p in pages)
