"""get_slack_message_records_in_span on real Neo4j and ArangoDB.

The Slack Workspace connector deletes what this returns once a full read of the
channel no longer holds it, so a record must come back only when its whole span
(first to last message, in ms) lies inside the asked one, in the asked group of
the asked connector, live and a message. The PostgreSQL case is in
``postgres/test_lookups.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import MessageRecord, Record, RecordType
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "slack_message_span_it"
RECORDS = CollectionNames.RECORDS.value
CHANNEL = "C0SPAN"

logger = logging.getLogger("slack-message-span-it")


@dataclass
class _Graph:
    graph: IGraphDBProvider
    org_id: str
    connector_id: str
    ids: list[str] = field(default_factory=list)

    async def message(
        self, name: str, first_ms: int | None, last_ms: int | None, *, group: str = CHANNEL,
        connector_id: str | None = None, record_type: RecordType = RecordType.MESSAGE, deleted: bool = False,
    ) -> str:
        record = MessageRecord(
            id=str(uuid.uuid4()), org_id=self.org_id, record_name=name, record_type=record_type,
            external_record_id=f"ext-{name}", external_record_group_id=group, external_revision_id=f"rev-{name}",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=connector_id or self.connector_id, source_created_at=first_ms, source_updated_at=last_ms,
        )
        doc = record.to_arango_base_record()
        if deleted:
            doc["isDeleted"] = True
        assert await self.graph.batch_upsert_nodes([doc], RECORDS)
        self.ids.append(record.id)
        return record.external_record_id


@pytest.fixture(params=["neo4j", "arango"])
async def span(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Graph]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)

        run = uuid.uuid4().hex[:10]
        g = _Graph(graph, f"org-span-{run}", f"conn-span-{run}")

        async def remove() -> None:
            with contextlib.suppress(Exception):
                await graph.delete_nodes_and_edges(list(g.ids), RECORDS)

        cleanup.push_async_callback(remove)
        yield g


async def test_only_live_messages_of_the_group_wholly_inside_the_span_are_returned(span: _Graph) -> None:
    inside_late = await span.message("inside-late", 1_700, 1_900)
    inside = await span.message("inside", 1_000, 1_000)
    edges = await span.message("edges", 1_000, 2_000)
    await span.message("starts-before", 999, 1_500)
    await span.message("ends-after", 1_500, 2_001)
    await span.message("no-end", 1_500, None)
    await span.message("no-start", None, 1_500)
    await span.message("other-channel", 1_500, 1_500, group="C0OTHER")
    await span.message("thread", 1_500, 1_500, group=f"thread_{CHANNEL}_1.0")
    await span.message("other-connector", 1_500, 1_500, connector_id=f"{span.connector_id}-2")
    await span.message("a-file", 1_500, 1_500, record_type=RecordType.FILE)
    await span.message("trashed", 1_500, 1_500, deleted=True)

    found = await span.graph.get_slack_message_records_in_span(span.connector_id, CHANNEL, 1_000, 2_000)

    assert {r.external_record_id for r in found} == {inside, edges, inside_late}
    assert found[-1].external_record_id == inside_late, "oldest first"
    assert all(isinstance(r, Record) and r.record_type == RecordType.MESSAGE for r in found)
    by_id = {r.external_record_id: r for r in found}
    assert by_id[edges].source_created_at == 1_000 and by_id[edges].source_updated_at == 2_000
    assert by_id[edges].external_revision_id == "rev-edges"


async def test_a_thread_group_is_asked_on_its_own(span: _Graph) -> None:
    group = f"thread_{CHANNEL}_1.0"
    reply = await span.message("reply", 1_500, 1_600, group=group)
    await span.message("in-channel", 1_500, 1_600)

    found = await span.graph.get_slack_message_records_in_span(span.connector_id, group, 1_000, 2_000)

    assert [r.external_record_id for r in found] == [reply]


async def test_an_empty_span_returns_nothing(span: _Graph) -> None:
    await span.message("only", 1_500, 1_600)

    assert await span.graph.get_slack_message_records_in_span(span.connector_id, CHANNEL, 1_601, 3_000) == []
