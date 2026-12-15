"""The memory wake-up handler, the topic it reads, and the partition key every index call names."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.exceptions.non_retryable import NonRetryableError
from app.modules.memory_index.items import InvalidPartitionKey, MemoryItem, PartitionKey
from app.modules.memory_index.projector import PassResult
from app.modules.memory_index.wakeup import MalformedWakeUp, MemoryWakeUpHandler
from app.services.messaging.config import REQUIRED_TOPICS, Topic
from tests.support.log_capture import failure_line


def test_the_wake_up_topic_is_a_required_topic() -> None:
    assert Topic.MEMORY_INDEX_EVENTS.value == "memory-index-events"
    assert "memory-index-events" in REQUIRED_TOPICS


@pytest.mark.parametrize("raw", ["person:u1", "team:t-9", "person:a:b"])
def test_a_partition_key_round_trips(raw: str) -> None:
    assert str(PartitionKey.parse(raw)) == raw


@pytest.mark.parametrize("raw", [None, "", "u1", "person:", "org:o1", " person:u1", "person: u1", 5])
def test_a_malformed_partition_key_is_refused(raw: object) -> None:
    with pytest.raises(InvalidPartitionKey):
        PartitionKey.parse(raw)


def test_an_item_has_a_known_kind_an_id_and_a_version() -> None:
    p = PartitionKey("person", "u1")
    with pytest.raises(ValueError):
        MemoryItem("i", p, "note", "v", "line", "personal", "active")
    with pytest.raises(ValueError):
        MemoryItem("i", p, "part", "", "line", "personal", "active")


@pytest.mark.parametrize("message", [{}, {"orgId": "o1"}, {"orgId": "", "partitionKey": "person:u1"}, {"orgId": "o1", "partitionKey": "x"}])
async def test_a_malformed_wake_up_is_never_retried(message: dict) -> None:
    projector = AsyncMock()
    with pytest.raises(MalformedWakeUp) as caught:
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    assert isinstance(caught.value, NonRetryableError)
    projector.catch_up.assert_not_awaited()


async def test_a_wake_up_catches_up_its_partition_inside_its_org() -> None:
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=True)
    assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))({"orgId": "o1", "partitionKey": "person:u1"}) is True
    projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))


async def test_an_incomplete_pass_asks_for_the_wake_up_again() -> None:
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=False)
    assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))({"orgId": "o1", "partitionKey": "person:u1"}) is False


@pytest.mark.parametrize("kind, owner", [("org", "u1"), ("person", ""), ("person", " u1")])
def test_a_partition_key_built_directly_is_validated_like_a_parsed_one(kind: str, owner: str) -> None:
    with pytest.raises(InvalidPartitionKey):
        PartitionKey(kind, owner)


def test_no_delimiter_in_an_id_makes_two_items_share_a_point() -> None:
    from app.modules.memory_index.items import base_point_id

    assert base_point_id("o", PartitionKey("person", "u|x"), "y") != base_point_id("o", PartitionKey("person", "u"), "x|y")
    assert base_point_id("o", PartitionKey("person", "u"), "x") == base_point_id("o", PartitionKey("person", "u"), "x")


async def test_a_failed_catch_up_is_logged_once_without_its_text_and_raised(caplog: pytest.LogCaptureFixture) -> None:
    projector = AsyncMock()
    projector.catch_up.side_effect = RuntimeError("SECRET-store-text")
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))({"orgId": "o1", "partitionKey": "person:u1"})
    failure_line(caplog.records, "memory_index.catch_up_failed", "internal", logging.ERROR, "SECRET-store-text")
