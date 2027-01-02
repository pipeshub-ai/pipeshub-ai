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
from app.models.chat_pins import CHANNEL_PINS_PROPERTY, CHANNEL_PINS_READ_AT_PROPERTY
from app.models.entities import MessageRecord, RecordGroup, RecordGroupType, RecordType
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import field_value
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.utils.clock import use_clock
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
async def store_on(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, str, str, dict]]:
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
    async with store_on(request.param, monkeypatch) as made:
        yield made


def _channel(org: str, run: str, name: str, **fields: Any) -> RecordGroup:  # noqa: ANN401
    return RecordGroup(id=f"{run}-{name}", org_id=org, name=name, external_group_id=f"C-{name}", connector_name=SLACK,
                       connector_id=f"{run}-slack", group_type=RecordGroupType.SLACK_CHANNEL, **fields)


def _message(org: str, run: str, name: str, channel: str | None) -> MessageRecord:
    return MessageRecord(id=f"{run}-{name}", org_id=org, record_name=name, record_type=RecordType.MESSAGE,
                         external_record_id=f"ext-{name}", version=1, origin=OriginTypes.CONNECTOR, connector_name=SLACK,
                         connector_id=f"{run}-slack", indexing_status=ProgressStatus.COMPLETED.value,
                         record_group_id=channel, root_record_group_id=channel)


def _kind_and_sharing(row: dict[str, Any]) -> dict[str, Any]:
    channel = row.get("channel") or {}
    return {k: channel.get(k) for k in ("channelType", "channelSharing")}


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
    assert _kind_and_sharing(rows[f"{run}-in-shared"]) == {"channelType": "PUBLIC", "channelSharing": "EXTERNAL"}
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
    assert _kind_and_sharing(rows[0]) == {"channelType": "DM", "channelSharing": "NONE"}


NOW = 1_767_225_600_000
PARENT, REPLY, LATER = "1767200000.000100", "1767200050.000200", "1767200090.000300"


async def test_a_chat_row_carries_its_channels_pins_and_its_own_range(store: tuple[Any, str, str, dict]) -> None:
    """The pair is written to the channel group as the connector writes it (``batch_update_nodes``), a later listing of the
    channel keeps it, and each record's pinned follows from the row alone."""
    graph, org, run, made = store
    channel, unread = _channel(org, run, "general", channel_type="PUBLIC"), _channel(org, run, "unread")
    await graph.batch_upsert_record_groups([channel, unread])
    made[C.RECORD_GROUPS.value] = {channel.id, unread.id}
    await graph.batch_update_nodes([{"id": channel.id, CHANNEL_PINS_PROPERTY: [f"{PARENT}:{REPLY}"],
                                     CHANNEL_PINS_READ_AT_PROPERTY: NOW - 60_000}], C.RECORD_GROUPS.value)
    await graph.batch_upsert_record_groups([_channel(org, run, "general", channel_type="PUBLIC")])

    def record(name: str, group: str, start: str, end: str, *, thread: str | None = None) -> MessageRecord:
        r = _message(org, run, name, group)
        r.start_ts, r.end_ts, r.in_thread, r.thread_id = start, end, thread is not None, thread
        return r

    records = [record("channel", channel.id, PARENT, LATER), record("thread", channel.id, PARENT, LATER, thread=PARENT),
               record("other-thread", channel.id, PARENT, LATER, thread=LATER), record("elsewhere", unread.id, PARENT, LATER)]
    await graph.batch_upsert_records(records)
    made[C.RECORDS.value] = {r.id for r in records}
    rows = {r["_key"]: r for r in await graph.get_record_query_rows(
        org, admitted=AdmittedIds.for_system_job(org, [r.id for r in records]), pushdown=Pushdown())}
    shown = rows[f"{run}-thread"]
    assert (shown["channel"][CHANNEL_PINS_PROPERTY], shown["channel"][CHANNEL_PINS_READ_AT_PROPERTY]) == (
        [f"{PARENT}:{REPLY}"], NOW - 60_000)
    assert ((shown["message"]["startTs"], shown["message"]["endTs"], shown["message"]["threadId"])
            == (PARENT, LATER, PARENT))
    assert _kind_and_sharing(shown)["channelType"] == "PUBLIC"
    with use_clock(lambda: NOW):
        got = {name: field_value(rows[f"{run}-{name}"], "pinned") for name in ("channel", "thread", "other-thread", "elsewhere")}
    assert got == {"channel": "FALSE", "thread": "TRUE", "other-thread": "FALSE", "elsewhere": None}
