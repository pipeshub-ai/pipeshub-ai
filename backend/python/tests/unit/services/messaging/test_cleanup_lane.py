"""Cleanup events bound for record-events go to the priority topic, so an indexing backlog does not hold them back."""

from __future__ import annotations

import logging

import pytest

from app.config.constants.arangodb import EventTypes
from app.services.messaging.cleanup_lane import (
    CLEANUP_EVENT_TYPES,
    CleanupLaneProducer,
    cleanup_topic,
)
from app.services.messaging.config import MessageBrokerType, RedisStreamsConfig, Topic
from app.services.messaging.interface.producer import IMessagingProducer
from app.services.messaging.lanes.interface import LaneConfig
from app.services.messaging.messaging_factory import MessagingFactory

BASE, PRIORITY = Topic.RECORD_EVENTS.value, Topic.RECORD_EVENTS_PRIORITY.value


class _Inner(IMessagingProducer):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self.batches: list[tuple[str, int]] = []

    async def initialize(self) -> None: ...
    async def cleanup(self) -> None: ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def send_message(self, topic, message, key=None) -> bool:
        self.sent.append((topic, message.get("eventType"), key))
        return True

    async def send_event(self, topic, event_type, payload, key=None) -> bool:
        self.sent.append((topic, event_type, key))
        return True

    async def send_messages(self, topic, messages) -> list[bool]:
        self.batches.append((topic, len(messages)))
        return [m.get("eventType") != "fail" for _k, m in messages]


@pytest.mark.parametrize("event_type", sorted(CLEANUP_EVENT_TYPES))
@pytest.mark.parametrize("topic", [BASE, f"{BASE}.0", f"{BASE}.7"])
def test_cleanup_events_on_record_events_or_a_lane_go_to_the_priority_topic(topic: str, event_type: str) -> None:
    assert cleanup_topic(topic, event_type) == PRIORITY


@pytest.mark.parametrize("event_type", [
    EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value,
    # Not a delete of something gone: a record that stays must not have it overtake its own index events.
    EventTypes.DEINDEX_RECORD.value, EventTypes.SYNC_VECTOR_MEMBERSHIP.value, None,
])
def test_index_events_stay_on_their_lane(event_type: str | None) -> None:
    assert cleanup_topic(f"{BASE}.3", event_type) == f"{BASE}.3"


@pytest.mark.parametrize("topic", ["entity-events", f"{BASE}-retry", f"{BASE}.x", PRIORITY])
def test_other_topics_are_untouched(topic: str) -> None:
    assert cleanup_topic(topic, EventTypes.DELETE_RECORD.value) == topic


@pytest.mark.asyncio
async def test_each_send_path_routes() -> None:
    inner = _Inner()
    producer = CleanupLaneProducer(inner)
    await producer.send_event(BASE, EventTypes.DELETE_STORED_DOCUMENTS.value, {"orgId": "o"}, key="k")
    await producer.send_message(f"{BASE}.2", {"eventType": EventTypes.DELETE_RECORD.value, "payload": {}}, key="r")
    await producer.send_message(f"{BASE}.2", {"eventType": EventTypes.NEW_RECORD.value, "payload": {}}, key="r")
    assert inner.sent == [
        (PRIORITY, EventTypes.DELETE_STORED_DOCUMENTS.value, "k"),
        (PRIORITY, EventTypes.DELETE_RECORD.value, "r"),
        (f"{BASE}.2", EventTypes.NEW_RECORD.value, "r"),
    ]


@pytest.mark.asyncio
async def test_a_mixed_batch_is_split_and_answers_in_order() -> None:
    inner = _Inner()
    messages = [
        ("a", {"eventType": EventTypes.NEW_RECORD.value}),
        ("b", {"eventType": EventTypes.DELETE_RECORD.value}),
        ("c", {"eventType": "fail"}),
        ("d", {"eventType": EventTypes.SOFT_DELETE_RECORDS.value}),
    ]
    results = await CleanupLaneProducer(inner).send_messages(BASE, messages)
    assert results == [True, True, False, True]
    assert sorted(inner.batches) == [(BASE, 2), (PRIORITY, 2)]


@pytest.mark.asyncio
async def test_a_batch_with_one_destination_is_one_call() -> None:
    inner = _Inner()
    await CleanupLaneProducer(inner).send_messages(BASE, [("a", {"eventType": EventTypes.NEW_RECORD.value})] * 3)
    assert inner.batches == [(BASE, 3)]


def test_the_factory_wraps_the_broker_producer_and_the_switch_turns_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    log = logging.getLogger("t")
    config = RedisStreamsConfig(host="localhost", port=6379)
    monkeypatch.delenv("CLEANUP_EVENTS_PRIORITY_LANE", raising=False)
    wrapped = MessagingFactory.create_producer(log, config, MessageBrokerType.REDIS, lane_config=LaneConfig(lane_count=1))
    assert isinstance(wrapped, CleanupLaneProducer)
    laned = MessagingFactory.create_producer(log, config, MessageBrokerType.REDIS, lane_config=LaneConfig(lane_count=4))
    assert isinstance(laned.inner, CleanupLaneProducer), "inside the lane decorator, so lane stream names are seen"
    monkeypatch.setenv("CLEANUP_EVENTS_PRIORITY_LANE", "false")
    plain = MessagingFactory.create_producer(log, config, MessageBrokerType.REDIS, lane_config=LaneConfig(lane_count=1))
    assert not isinstance(plain, CleanupLaneProducer)
