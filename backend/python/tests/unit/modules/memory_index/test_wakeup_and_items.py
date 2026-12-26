"""The memory wake-up handler, the topic it reads, and the partition key every index call names."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.core.org_context import OrgContext, bind_optional, current_org_id
from app.exceptions.non_retryable import NonRetryableError
from app.modules.memory_index.items import InvalidPartitionKey, MemoryItem, PartitionKey
from app.modules.memory_index.projector import PassResult
from app.modules.memory_index.wakeup import MalformedWakeUp, MemoryWakeUpHandler
from app.services.messaging.config import REQUIRED_TOPICS, StreamMessage, Topic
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
        MemoryItem("i", p, "note", "v", "line", "personal", "active", said_at_ms=1)
    with pytest.raises(ValueError):
        MemoryItem("i", p, "part", "", "line", "personal", "active", said_at_ms=1)


@pytest.mark.parametrize("said_at_ms", [None, -1, 1.5, "1766400000000", True])
def test_an_item_says_when_it_was_said_in_epoch_ms(said_at_ms: object) -> None:
    with pytest.raises(ValueError):
        MemoryItem("i", PartitionKey("person", "u1"), "part", "v", "line", "personal", "active", said_at_ms=said_at_ms)  # type: ignore[arg-type]


@pytest.mark.parametrize("spans", [((0, 5),), ((2, 2),), ((-1, 2),), ((3, 1),), ((0, 2), (0, 2)), ((0, 1.5),)])
def test_a_span_is_a_non_empty_unique_range_of_the_line(spans: object) -> None:
    with pytest.raises(ValueError):
        MemoryItem("i", PartitionKey("person", "u1"), "part", "v", "line", "personal", "active", said_at_ms=1, spans=spans)  # type: ignore[arg-type]


def test_an_item_without_spans_is_one_span_over_its_whole_line() -> None:
    item = MemoryItem("i", PartitionKey("person", "u1"), "part", "v", "line", "personal", "active", said_at_ms=1)
    assert item.point_spans() == ((0, 4),)
    split = MemoryItem("i", PartitionKey("person", "u1"), "part", "v", "line", "personal", "active", said_at_ms=1, spans=((2, 4), (0, 2)))
    assert split.point_spans() == ((2, 4), (0, 2))


def _wake(org: str | None, partition: object) -> StreamMessage:
    ctx = OrgContext(org, None, "service", "envelope", "-") if org is not None else None
    return StreamMessage(eventType="memoryIndexWakeUp", payload={"partitionKey": partition}, org_ctx=ctx)


@pytest.mark.parametrize("message", [_wake(None, "person:u1"), _wake("", "person:u1"), _wake("o1", "x"), _wake("o1", None)])
async def test_a_malformed_wake_up_is_never_retried(message: StreamMessage) -> None:
    projector = AsyncMock()
    with pytest.raises(MalformedWakeUp) as caught:
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    assert isinstance(caught.value, NonRetryableError)
    projector.catch_up.assert_not_awaited()


@pytest.mark.parametrize("message", [
    # no context: the consumer's fallback would read the unsigned payload.orgId
    StreamMessage(eventType="memoryIndexWakeUp", payload={"orgId": "other", "partitionKey": "person:u1"}),
    # a context the consumer built from the unsigned payload (legacy-payload)
    StreamMessage(eventType="memoryIndexWakeUp", payload={"orgId": "other", "partitionKey": "person:u1"},
                  org_ctx=OrgContext("other", None, "service", "legacy-payload", "-")),
])
async def test_an_unsigned_org_is_never_projected(message: StreamMessage) -> None:
    projector = AsyncMock()
    with pytest.raises(MalformedWakeUp):
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    projector.catch_up.assert_not_awaited()


@pytest.mark.parametrize("source, delivered", [("envelope", True), ("legacy-payload", False)])
async def test_the_generic_consumers_bound_context_is_the_one_used(source: str, delivered: bool) -> None:
    """Kafka, Redis Streams and PostgreSQL build ``StreamMessage(**opened.message)`` with no ``org_ctx`` and bind the verified
    context around the handler instead (``message_log.bind_opened`` / ``bind_optional``): that binding is honoured, a bound
    unsigned fallback is not."""
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=True)
    message = StreamMessage(eventType="memoryIndexWakeUp", payload={"partitionKey": "person:u1"})
    with bind_optional(OrgContext("o1", None, "service", source, "-")):
        if delivered:
            assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message) is True
            projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))
        else:
            with pytest.raises(MalformedWakeUp):
                await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
            projector.catch_up.assert_not_awaited()


async def test_the_org_is_the_envelopes_verified_one_never_the_unsigned_field() -> None:
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=True)
    message = _wake("o1", "person:u1")
    message.orgId = "someone-else"
    await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))


async def test_a_wake_up_catches_up_its_partition_inside_its_org() -> None:
    seen: list[str | None] = []

    async def catch_up(org_id: str, partition: PartitionKey) -> PassResult:
        seen.append(current_org_id())
        return PassResult(complete=True)

    projector = AsyncMock()
    projector.catch_up.side_effect = catch_up
    assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))(_wake("o1", "person:u1")) is True
    projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))
    assert seen == ["o1"]


async def test_an_incomplete_pass_asks_for_the_wake_up_again() -> None:
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=False)
    assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))(_wake("o1", "person:u1")) is False


async def test_a_failed_catch_up_is_logged_once_without_its_text_and_raised(caplog: pytest.LogCaptureFixture) -> None:
    projector = AsyncMock()
    projector.catch_up.side_effect = RuntimeError("SECRET-store-text")
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(_wake("o1", "person:u1"))
    failure_line(caplog.records, "memory_index.catch_up_failed", "internal", logging.ERROR, "SECRET-store-text")


@pytest.mark.parametrize("kind, owner", [("org", "u1"), ("person", ""), ("person", " u1")])
def test_a_partition_key_built_directly_is_validated_like_a_parsed_one(kind: str, owner: str) -> None:
    with pytest.raises(InvalidPartitionKey):
        PartitionKey(kind, owner)


def test_no_delimiter_in_an_id_makes_two_items_share_a_point() -> None:
    from app.modules.memory_index.items import base_point_id

    p = PartitionKey("person", "u")
    assert base_point_id("o", PartitionKey("person", "u|x"), "y", (0, 1)) != base_point_id("o", p, "x|y", (0, 1))
    assert base_point_id("o", p, "x", (0, 1)) == base_point_id("o", p, "x", (0, 1))


def test_each_span_of_a_part_has_a_point_id_of_its_own() -> None:
    from app.modules.memory_index.items import base_point_id

    p = PartitionKey("person", "u")
    assert len({base_point_id("o", p, "x", s) for s in ((0, 4), (0, 2), (2, 4), (1, 4))}) == 4
