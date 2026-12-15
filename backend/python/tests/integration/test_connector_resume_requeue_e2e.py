"""Turning a connector off and on again, against a real Neo4j and a real ArangoDB.

Records are written by the production ``DataSourceEntitiesProcessor`` and moved
by the production ``EntityEventService`` handlers, so the queries under test are
the providers' own: the narrowed, reason-stamping, trash-skipping disable
sweep (``reset_indexing_status_for_connector``), and the resume's
equality-filtered, key-cursor page read and conditional write
(``get_documents_paginated`` with ``after_key``, and
``update_nodes_fields_if_match``) with a null ``reason``.

Before the fix the pause turned every QUEUED (and FAILED, EMPTY, ...) record
into AUTO_INDEX_OFF with no reason, and turning the connector on queued none of
them again. Records the connector's filters keep out of auto-indexing are
AUTO_INDEX_OFF with no reason too, and must stay so.

Arango enforces the records schema strictly, so its run also proves every field
the resume writes is declared there.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/test_connector_resume_requeue_e2e.py -m integration

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.indexing_main import _republish_stranded_records
from app.models.entities import RecordGroupType, RecordType, TicketRecord
from app.modules.indexing.connector_off_events import connector_off_updates
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.messaging.kafka.handlers import entity as entity_module
from app.services.messaging.kafka.handlers.entity import EntityEventService
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import CONNECTOR_OFF
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ORG_ID = "org-resume-it"
ARANGO_DB = "resume_requeue_it"

logger = logging.getLogger("resume-requeue-it")


class _RecordingProducer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.refuse: set[str] = set()

    async def send_messages(self, topic: str, messages: list) -> list[bool]:
        if topic == "record-title-events":
            return [True] * len(messages)
        acked = []
        for key, message in messages:
            ok = key not in self.refuse
            if ok:
                self.sent.append((key, message))
            acked.append(ok)
        return acked

    async def send_event(self, topic: str, event_type: str, payload: dict, key: str | None = None) -> bool:
        self.sent.append((key, {"eventType": event_type, "payload": payload}))
        return True

    async def send_message(self, topic: str, message: dict, key: str | None = None) -> bool:
        self.sent.append((key, message))
        return True


async def _run(coro: object) -> object:
    return await coro


async def _remove_connector_data(graph: IGraphDBProvider, connector_id: str) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $c OR n.id = $c OR n.id = $o DETACH DELETE n",
            parameters={"c": connector_id, "o": ORG_ID},
        )
        return
    for collection, field in (
        (CollectionNames.RECORDS.value, "connectorId"),
        (CollectionNames.RECORD_GROUPS.value, "connectorId"),
        (CollectionNames.APPS.value, "_key"),
    ):
        await graph.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d.{field} == @c REMOVE d IN {collection}",
            {"c": connector_id},
        )
    # The organisation node and the edge from it to the app, written by the test.
    await graph.http_client.execute_aql(
        f"FOR e IN {CollectionNames.ORG_APP_RELATION.value} FILTER e._to == CONCAT('apps/', @c) REMOVE e IN {CollectionNames.ORG_APP_RELATION.value}",
        {"c": connector_id},
    )
    await graph.http_client.execute_aql(
        f"FOR d IN {CollectionNames.ORGS.value} FILTER d._key == @o REMOVE d IN {CollectionNames.ORGS.value}", {"o": ORG_ID},
    )


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch)
                if request.param == "neo4j"
                else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider


def _issue(connector_id: str, name: str) -> TicketRecord:
    now = get_epoch_timestamp_in_ms()
    return TicketRecord(
        org_id=ORG_ID,
        record_name=name,
        record_type=RecordType.TICKET,
        external_record_id=f"{name}-{uuid.uuid4().hex[:8]}",
        external_revision_id="1",
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA,
        connector_id=connector_id,
        mime_type="application/blocks",
        external_record_group_id="10039",
        record_group_type=RecordGroupType.PROJECT,
        created_at=now,
        updated_at=now,
    )


async def _set_active(graph: IGraphDBProvider, connector_id: str, active: bool) -> None:
    """What the toggle writes: turning sync on also stamps enabledAtTimestamp."""
    updates: dict = {"isActive": active}
    if active:
        updates["enabledAtTimestamp"] = get_epoch_timestamp_in_ms()
    await graph.update_node(connector_id, CollectionNames.APPS.value, updates)


async def test_pause_and_resume_requeue_only_what_the_pause_parked(graph: IGraphDBProvider) -> None:
    connector_id = f"resume-it-{uuid.uuid4().hex[:10]}"
    async with contextlib.AsyncExitStack() as cleanup:
        cleanup.push_async_callback(_remove_connector_data, graph, connector_id)
        now = get_epoch_timestamp_in_ms()
        await graph.batch_upsert_nodes(
            [{
                "id": connector_id,
                "name": "Jira",
                "type": "Jira",
                "appGroup": "Atlassian",
                "scope": "team",
                "isActive": True,
                "orgId": ORG_ID,
                "createdAtTimestamp": now,
                "updatedAtTimestamp": now,
            }],
            collection=CollectionNames.APPS.value,
        )
        # As a real connector creation writes it: the organisation's node and the edge from it to the app, which is how the organisation's apps are found.
        await graph.batch_upsert_nodes([{"id": ORG_ID, "name": "Resume IT organisation", "accountType": "enterprise", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}], CollectionNames.ORGS.value)
        await graph.batch_create_edges(
            [{"from_id": ORG_ID, "from_collection": CollectionNames.ORGS.value, "to_id": connector_id, "to_collection": CollectionNames.APPS.value,
              "createdAtTimestamp": now}],
            CollectionNames.ORG_APP_RELATION.value,
        )

        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id = ORG_ID
        processor.messaging_producer = _RecordingProducer()
        names = ["queued-1", "queued-2", "in-flight", "manual-only", "failed", "trashed", "refused"]
        issues = {name: _issue(connector_id, name) for name in names}
        await processor.on_new_records([(issue, []) for issue in issues.values()])
        ids = {name: issue.id for name, issue in issues.items()}

        async def stored(name: str) -> dict:
            doc = await graph.get_document(ids[name], CollectionNames.RECORDS.value)
            assert doc is not None, name
            return doc

        for name in names:
            assert (await stored(name))["indexingStatus"] == ProgressStatus.QUEUED.value, name
        await graph.update_node(ids["in-flight"], CollectionNames.RECORDS.value, {
            "indexingStatus": ProgressStatus.IN_PROGRESS.value,
            "parsingStatus": ProgressStatus.IN_PROGRESS.value,
        })
        # What a manual-indexing filter leaves behind: AUTO_INDEX_OFF, no reason.
        await graph.update_node(ids["manual-only"], CollectionNames.RECORDS.value, {
            "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
        })
        await graph.update_node(ids["failed"], CollectionNames.RECORDS.value, {
            "indexingStatus": ProgressStatus.FAILED.value,
            "reason": "parse error",
        })
        # Soft delete leaves a queued record's indexingStatus as it was.
        await graph.update_node(ids["trashed"], CollectionNames.RECORDS.value, {"isDeleted": True})

        producer = _RecordingProducer()
        container = MagicMock()
        container.messaging_producer = producer
        container.config_service.return_value.get_config = AsyncMock(return_value={})  # manual indexing off
        service = EntityEventService(logger, graph, container)

        await _set_active(graph, connector_id, False)
        with patch.object(entity_module, "get_coordinator", return_value=None):
            assert await service.process_event(
                "appDisabled", {"orgId": ORG_ID, "apps": ["jira"], "connectorId": connector_id}
            )

        for name in ("queued-1", "queued-2"):
            doc = await stored(name)
            assert doc["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value, name
            assert doc["reason"] == CONNECTOR_OFF, name
        assert (await stored("in-flight"))["indexingStatus"] == ProgressStatus.IN_PROGRESS.value
        assert (await stored("manual-only")).get("reason") is None
        failed = await stored("failed")
        assert (failed["indexingStatus"], failed["reason"]) == (ProgressStatus.FAILED.value, "parse error")
        trashed = await stored("trashed")
        assert trashed["indexingStatus"] == ProgressStatus.QUEUED.value
        assert trashed.get("reason") is None

        # The indexing handler parks the in-flight record while the connector is off.
        in_flight = await stored("in-flight")
        await graph.update_node(
            ids["in-flight"], CollectionNames.RECORDS.value, connector_off_updates(in_flight)
        )

        await _set_active(graph, connector_id, True)
        # The broker refuses one; it stays parked for the sweep below.
        producer.refuse = {ids["refused"]}
        # Two pages, so the key cursor is what reaches the later records.
        with patch.object(entity_module, "_REQUEUE_PAGE_SIZE", 2):
            assert await service._requeue_records_parked_while_off(connector_id) == 3

        assert {key for key, _ in producer.sent} == {ids["queued-1"], ids["queued-2"], ids["in-flight"]}
        for name in ("queued-1", "queued-2", "in-flight"):
            doc = await stored(name)
            assert doc["indexingStatus"] == ProgressStatus.QUEUED.value, name
            assert doc.get("reason") is None, name
            assert doc["queuedAtTimestamp"] >= now, name
        assert (await stored("in-flight"))["parsingStatus"] == ProgressStatus.NOT_STARTED.value

        manual = await stored("manual-only")
        assert manual["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert manual.get("reason") is None
        failed = await stored("failed")
        assert (failed["indexingStatus"], failed["reason"]) == (ProgressStatus.FAILED.value, "parse error")

        assert (await stored("trashed"))["indexingStatus"] == ProgressStatus.QUEUED.value
        refused = await stored("refused")
        assert (refused["indexingStatus"], refused["reason"]) == (ProgressStatus.AUTO_INDEX_OFF.value, CONNECTOR_OFF)

        # Only the refused one is still parked.
        assert await service._requeue_records_parked_while_off(connector_id) == 0

        # The stranded sweep is the net for it, once it is old enough. The
        # filtered record is just as old and must not be sent.
        for name in ("refused", "manual-only"):
            await graph.update_node(ids[name], CollectionNames.RECORDS.value, {
                "queuedAtTimestamp": 1, "updatedAtTimestamp": 1,
            })

        async def sweep() -> int:
            with patch.dict(os.environ, {"STRANDED_RECORD_REPUBLISH_AFTER_SECONDS": "3600"}):
                return await _republish_stranded_records(
                    graph_provider=graph,
                    logger=logger,
                    producer=producer,
                    run_coordination=_run,
                    concurrency_manager=None,
                    page_size=100,
                    org_id=ORG_ID,
                )

        sent_before = len(producer.sent)
        # Its own clocks are old, but the connector was turned on just now:
        # the turn-on re-queue may still be sending it.
        assert await sweep() == 0
        assert len(producer.sent) == sent_before
        # An hour after the turn-on, it is the sweep's.
        await graph.update_node(connector_id, CollectionNames.APPS.value, {"enabledAtTimestamp": 1})
        assert await sweep() == 1
        assert [key for key, _ in producer.sent[sent_before:]] == [ids["refused"]]
        assert (await stored("refused"))["lastRepublishedAt"] >= now
        assert (await stored("manual-only")).get("lastRepublishedAt") is None
