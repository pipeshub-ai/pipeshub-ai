"""Which topic a user's reindex publishes to (priority for <= 100 records inside `priority_reindex()`, normal otherwise),
and that forceReindex survives. Pure unit test of `DataSourceEntitiesProcessor.reindex_existing_records` with a recording producer."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus  # noqa: F401
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    PRIORITY_REINDEX_MAX_RECORDS,
    DataSourceEntitiesProcessor,
    priority_reindex,
)
from app.services.messaging.config import Topic


class _Rec:
    def __init__(self, i: int, **flags: object) -> None:
        self.id = f"recev-rx-{i}"
        self.record_name = self.id
        self.is_internal = flags.get("internal", False)
        self.is_placeholder = flags.get("placeholder", False)
        self.virtual_record_id = f"vr-{i}"

    def to_kafka_record(self) -> dict:
        return {"recordId": self.id, "orgId": "recev-org", "connectorId": "recev-c1", "virtualRecordId": self.virtual_record_id}


def _processor(published: list) -> DataSourceEntitiesProcessor:
    p = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), AsyncMock())

    async def send(topic: str, messages: list) -> list[bool]:
        published.append((topic, messages))
        return [True] * len(messages)

    p.messaging_producer = MagicMock(send_messages=AsyncMock(side_effect=send))
    p.data_store_provider = MagicMock(get_existing_record_keys=AsyncMock(side_effect=lambda ids: set(ids)))
    p._mark_queued_after_publish = AsyncMock()
    return p


@pytest.mark.parametrize(("n", "inside", "topic"), [
    (1, True, Topic.RECORD_EVENTS_PRIORITY.value),
    (PRIORITY_REINDEX_MAX_RECORDS, True, Topic.RECORD_EVENTS_PRIORITY.value),
    (PRIORITY_REINDEX_MAX_RECORDS + 1, True, Topic.RECORD_EVENTS.value),
    (150, True, Topic.RECORD_EVENTS.value),
    (1, False, Topic.RECORD_EVENTS.value),          # a platform reindex (no user) stays on the backlog topic
    (150, False, Topic.RECORD_EVENTS.value),
])
async def test_topic_by_size_and_origin(n: int, inside: bool, topic: str) -> None:
    published: list = []
    p = _processor(published)
    records = [_Rec(i) for i in range(n)]
    if inside:
        with priority_reindex():
            ids = await p.reindex_existing_records(records)
    else:
        ids = await p.reindex_existing_records(records)
    assert len(ids) == n and len(published) == 1
    assert published[0][0] == topic
    assert all(m["payload"]["forceReindex"] is True and m["eventType"] == "reindexRecord" for _k, m in published[0][1])


async def test_internal_and_placeholder_records_do_not_count_toward_the_100() -> None:
    published: list = []
    p = _processor(published)
    records = [_Rec(i) for i in range(100)] + [_Rec(1000 + i, internal=True) for i in range(5)] + [_Rec(2000, placeholder=True)]
    with priority_reindex():
        await p.reindex_existing_records(records)
    assert published[0][0] == Topic.RECORD_EVENTS_PRIORITY.value and len(published[0][1]) == 100


async def test_a_batched_walk_of_150_records_goes_in_batches_the_walk_chooses() -> None:
    """The user's reindex of a tree is walked in batches (event_service); each batch is its own call. Two batches of 75 are each under 100,
    so each goes to the priority topic: 150 records land on it, ahead of the backlog. Documents the per-call (not per-request) rule."""
    published: list = []
    p = _processor(published)
    with priority_reindex():
        await p.reindex_existing_records([_Rec(i) for i in range(75)])
        await p.reindex_existing_records([_Rec(100 + i) for i in range(75)])
    assert [t for t, _ in published] == [Topic.RECORD_EVENTS_PRIORITY.value] * 2
