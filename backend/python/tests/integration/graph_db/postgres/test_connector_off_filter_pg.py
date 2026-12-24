"""The read-time connector-off filter on PostgreSQL, as the indexing consumers run it: from a read loop with no org bound,
through the indexing service's login, where every graph read and write needs the org of the messages it is for.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_TEST_INDEXING_URL (the indexing login), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import EventTypes, OriginTypes, ProgressStatus
from app.core import org_context
from app.core.db import DbConfig, KernelDB
from app.modules.indexing.connector_off_events import GraphConnectorOffFilter
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.messaging.config import StreamMessage
from app.services.messaging.connector_off import (
    ConnectorOffResult,
    settle_connector_off,
)
from app.utils.user_errors import CONNECTOR_OFF

from .test_access import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def indexing_provider(pg_required: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PostgresGraphProvider]:
    url = os.environ.get("PG_TEST_INDEXING_URL")
    if not url:
        pytest.skip("PG_TEST_INDEXING_URL is not set")
    monkeypatch.setenv("PG_CORE_URL", url)
    db = KernelDB(DbConfig.from_env("indexing"))
    await db.start()
    yield PostgresGraphProvider(logging.getLogger("pg-graph"), db)
    await db.close()


@pytest.fixture
async def world(pg_provider, pg_db, org_ctx) -> AsyncIterator[World]:
    org = uuid.uuid4().hex[:24]
    yield World(pg_provider, org)
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def _seed_turned_off_connector(world: World, org_ctx) -> tuple[str, str]:
    app, record = f"app-{uuid.uuid4().hex[:12]}", f"rec-{uuid.uuid4().hex[:12]}"
    with org_ctx(world.org):
        await world.nodes("apps", {"_key": app, "type": "CONNECTOR", "isActive": False})
        await world.nodes("records", {
            "_key": record, "connectorId": app, "origin": OriginTypes.CONNECTOR.value, "recordName": record,
            "indexingStatus": ProgressStatus.QUEUED.value, "extractionStatus": ProgressStatus.NOT_STARTED.value,
        })
    return app, record


def _new_record(app: str, record: str, ctx: org_context.OrgContext | None) -> StreamMessage:
    payload = {"recordId": record, "connectorId": app, "extension": "txt", "mimeType": "text/plain"}
    return StreamMessage(eventType=EventTypes.NEW_RECORD.value, payload=payload, org_ctx=ctx)


async def _read_pass(provider: PostgresGraphProvider, messages: list[StreamMessage]) -> ConnectorOffResult:
    """Run as the consumers' read loops run it: a detached task with no org context at all."""
    async def run() -> ConnectorOffResult:
        assert org_context.peek() is None
        result = await settle_connector_off(GraphConnectorOffFilter(provider, logging.getLogger("t"), 15.0), messages, logging.getLogger("t"))
        assert org_context.peek() is None
        return result
    return await asyncio.create_task(run(), context=contextvars.Context())


async def test_a_turned_off_connectors_queued_event_is_settled_under_its_own_org(world: World, org_ctx, indexing_provider) -> None:
    app, record = await _seed_turned_off_connector(world, org_ctx)

    result = await _read_pass(indexing_provider, [_new_record(app, record, org_context.OrgContext(world.org, None, "service", "envelope", "-"))])

    assert result.settled == frozenset({0})
    assert result.by_connector == {(app, "off"): 1}
    with org_ctx(world.org):
        stored = await world.p.get_document(record, "records")
    assert stored["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
    assert stored["reason"] == CONNECTOR_OFF


async def test_an_event_with_no_org_of_its_own_is_left_to_the_handler(world: World, org_ctx, indexing_provider) -> None:
    app, record = await _seed_turned_off_connector(world, org_ctx)

    result = await _read_pass(indexing_provider, [_new_record(app, record, None)])

    assert result.settled == frozenset()
    with org_ctx(world.org):
        stored = await world.p.get_document(record, "records")
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value


async def test_a_record_moved_to_a_connector_that_is_on_after_the_read_is_left_to_the_handler(
    world: World, org_ctx, indexing_provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conditional write names the connector the batch judged, so a move that leaves the status alone still stops it."""
    app, record = await _seed_turned_off_connector(world, org_ctx)
    other = f"app-{uuid.uuid4().hex[:12]}"
    with org_ctx(world.org):
        await world.nodes("apps", {"_key": other, "type": "CONNECTOR", "isActive": True})
    read = indexing_provider.get_nodes_by_field_in

    async def read_then_move(collection: str, *args: object, **kwargs: object) -> list[dict]:
        docs = await read(collection, *args, **kwargs)
        if collection == "records":
            await world.p.update_node_fields_if_match(record, "records", {"connectorId": other}, {"connectorId": app})
        return docs

    monkeypatch.setattr(indexing_provider, "get_nodes_by_field_in", read_then_move)
    result = await _read_pass(indexing_provider, [_new_record(app, record, org_context.OrgContext(world.org, None, "service", "envelope", "-"))])

    assert result.settled == frozenset()
    with org_ctx(world.org):
        stored = await world.p.get_document(record, "records")
    assert stored["connectorId"] == other
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value and "reason" not in stored
