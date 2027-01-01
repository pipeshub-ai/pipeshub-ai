"""On Neo4j, ArangoDB and PostgreSQL: a chat record's row carries the kind and sharing of its channel (the record's root
record group), and a save of the channel that did not read them keeps what an earlier one stored.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, PG_CORE_URL (a backend the job names that is
unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import MessageRecord, RecordGroup, RecordGroupType, RecordType
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("chat-channel-it")
C = CollectionNames
SLACK = Connectors.SLACK_WORKSPACE


@contextlib.asynccontextmanager
async def chat_store(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
    """A graph on ``backend``, an org and run id, and the ids made (removed on exit). A file that uses it declares its own
    backend-parametrised fixture, so the CI step that selects a file's PostgreSQL cases finds that file."""
    async with contextlib.AsyncExitStack() as cleanup:
        run = f"cc-{uuid.uuid4().hex[:10]}"
        org = f"org-{run}"
        if backend == "postgres":
            graph, _db, org = await cleanup.enter_async_context(connect_postgres(logger))
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, "chat_channel_it"))
            except Exception as exc:  # reported as a skip or a failure by backend_unavailable
                backend_unavailable(backend, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
        made: dict[str, set[str]] = {}

        async def remove() -> None:
            for collection, ids in made.items():
                await graph.delete_nodes_and_edges(sorted(ids), collection)
        cleanup.push_async_callback(remove)
        yield graph, org, run, made


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
    async with chat_store(request.param, monkeypatch) as made:
        yield made


def _channel(org: str, run: str, name: str, **fields: Any) -> RecordGroup:  # noqa: ANN401
    return RecordGroup(id=f"{run}-{name}", org_id=org, name=name, external_group_id=f"C-{name}", connector_name=SLACK,
                       connector_id=f"{run}-slack", group_type=RecordGroupType.SLACK_CHANNEL, **fields)


def _message(org: str, run: str, name: str, channel: str | None) -> MessageRecord:
    return MessageRecord(id=f"{run}-{name}", org_id=org, record_name=name, record_type=RecordType.MESSAGE,
                         external_record_id=f"ext-{name}", version=1, origin=OriginTypes.CONNECTOR, connector_name=SLACK,
                         connector_id=f"{run}-slack", indexing_status=ProgressStatus.COMPLETED.value,
                         record_group_id=channel, root_record_group_id=channel)


async def test_a_chat_row_carries_its_channels_kind_and_sharing(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    shared = _channel(org, run, "partners", channel_type="PUBLIC", channel_sharing="EXTERNAL")
    older = _channel(org, run, "older")
    await graph.batch_upsert_record_groups([shared, older])
    made[C.RECORD_GROUPS.value] = {shared.id, older.id}
    records = [_message(org, run, "in-shared", shared.id), _message(org, run, "in-older", older.id),
               _message(org, run, "no-channel", None)]
    await graph.batch_upsert_records(records)
    made[C.RECORDS.value] = {r.id for r in records}

    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [r.id for r in records]), pushdown=Pushdown())}
    assert (rows[f"{run}-in-shared"].get("channel") or {}) == {"channelType": "PUBLIC", "channelSharing": "EXTERNAL"}
    # A channel stored before the kind and sharing were: both unread, never a value.
    assert not any((rows[f"{run}-in-older"].get("channel") or {}).values())
    assert not any((rows[f"{run}-no-channel"].get("channel") or {}).values())


async def test_a_save_that_did_not_read_the_kind_and_sharing_keeps_them(store: tuple[Any, str, str, dict]) -> None:
    graph, org, run, made = store
    said = _channel(org, run, "dm", channel_type="DM", channel_sharing="NONE")
    await graph.batch_upsert_record_groups([said])
    made[C.RECORD_GROUPS.value] = {said.id}
    await graph.batch_upsert_record_groups([_channel(org, run, "dm")])
    record = _message(org, run, "m", said.id)
    await graph.batch_upsert_records([record])
    made[C.RECORDS.value] = {record.id}
    rows = await graph.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, [record.id]), pushdown=Pushdown())
    assert rows[0]["channel"] == {"channelType": "DM", "channelSharing": "NONE"}
