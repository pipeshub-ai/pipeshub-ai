"""The memory wake-up handler, the topic it reads, and the partition key every index call names."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.core.envelope import EnvelopeRejected, open_envelope, sign
from app.core.org_context import OrgContext, bind_optional, current_org_id
from app.exceptions.non_retryable import NonRetryableError
from app.modules.memory_index.items import InvalidPartitionKey, MemoryItem, PartitionKey
from app.modules.memory_index.projector import PassResult
from app.modules.memory_index.wakeup import MalformedWakeUp, MemoryWakeUpHandler
from app.services.messaging.config import REQUIRED_TOPICS, StreamMessage, Topic
from tests.support.log_capture import failure_line

WAKE = "memory_index.changed"  # MEMORY_INDEX_WAKE in Node's domain/memory-index.ts, the event type its outbox signs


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
    return StreamMessage(eventType=WAKE, payload={"partitionKey": partition}, org_ctx=ctx)


@pytest.mark.parametrize("message", [_wake(None, "person:u1"), _wake("", "person:u1"), _wake("o1", "x"), _wake("o1", None)])
async def test_a_malformed_wake_up_is_never_retried(message: StreamMessage) -> None:
    projector = AsyncMock()
    with pytest.raises(MalformedWakeUp) as caught:
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    assert isinstance(caught.value, NonRetryableError)
    projector.catch_up.assert_not_awaited()


@pytest.mark.parametrize("message", [
    # no context: the message's own orgId field is never read
    StreamMessage(eventType=WAKE, payload={"orgId": "other", "partitionKey": "person:u1"}),
    # with signing on, a context the consumer built from the unsigned payload (a stripped message, shadow mode)
    StreamMessage(eventType=WAKE, payload={"orgId": "other", "partitionKey": "person:u1"},
                  org_ctx=OrgContext("other", None, "service", "legacy-payload", "-")),
])
async def test_with_signing_on_an_unsigned_org_is_never_projected(message: StreamMessage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    projector = AsyncMock()
    with pytest.raises(MalformedWakeUp):
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
    projector.catch_up.assert_not_awaited()


@pytest.mark.parametrize("sign, source, delivered", [
    ("true", "envelope", True), ("true", "legacy-payload", False), ("false", "envelope", True), ("false", "legacy-payload", True),
])
async def test_the_generic_consumers_bound_context_is_the_one_used(
    sign: str, source: str, delivered: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kafka, Redis Streams and PostgreSQL build ``StreamMessage(**opened.message)`` with no ``org_ctx`` and bind the context
    around the handler instead (``message_log.bind_opened`` / ``bind_optional``): that binding is honoured; with signing on,
    a bound unsigned fallback is not."""
    monkeypatch.setenv("ENVELOPE_SIGN", sign)
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=True)
    message = StreamMessage(eventType=WAKE, payload={"partitionKey": "person:u1"})
    with bind_optional(OrgContext("o1", None, "service", source, "-")):
        if delivered:
            assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message) is True
            projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))
        else:
            with pytest.raises(MalformedWakeUp):
                await MemoryWakeUpHandler(projector, logging.getLogger("t"))(message)
            projector.catch_up.assert_not_awaited()


KEY = b"k" * 32
TOPIC = Topic.MEMORY_INDEX_EVENTS.value


def _node_wake_up(org: str) -> dict:
    """The wake-up as Node's outbox stores it (``memoryIndexWakeUp`` in ``domain/memory-index.ts``), before any signing."""
    return {"eventType": WAKE, "payload": {"orgId": org, "partitionKey": "person:u1"}}


async def _delivered(raw: dict) -> AsyncMock:
    """Open the message as the consumers do and hand it to the handler under the context they bind."""
    opened = await open_envelope(TOPIC, raw, keys=[KEY])
    projector = AsyncMock()
    projector.catch_up.return_value = PassResult(complete=True)
    with bind_optional(opened.ctx):
        assert await MemoryWakeUpHandler(projector, logging.getLogger("t"))(StreamMessage(**opened.message)) is True
    return projector


async def test_with_signing_off_a_default_installs_wake_up_is_projected(monkeypatch: pytest.MonkeyPatch) -> None:
    """ENVELOPE_SIGN defaults to false in Compose: Node sends the wake-up unsigned, and it must not wait for the hourly round."""
    monkeypatch.setenv("ENVELOPE_SIGN", "false")
    projector = await _delivered(_node_wake_up("o1"))
    projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))


async def test_with_signing_on_a_signed_wake_up_is_projected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    signed = sign(KEY, TOPIC, {"orgId": "o1", "partitionKey": "person:u1"}, OrgContext("o1", None, "service", "test", "-"),
                  event_type=WAKE)
    projector = await _delivered(signed)
    projector.catch_up.assert_awaited_once_with("o1", PartitionKey("person", "u1"))


@pytest.mark.parametrize("tamper", ["org", "payload"])
async def test_a_tampered_signed_wake_up_is_refused(tamper: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    signed = sign(KEY, TOPIC, {"orgId": "o1", "partitionKey": "person:u1"}, OrgContext("o1", None, "service", "test", "-"),
                  event_type=WAKE)
    if tamper == "org":
        signed["ctx"]["orgId"] = "o2"
    else:
        signed["payload"] = signed["payload"].replace("person:u1", "person:u2")
    with pytest.raises(EnvelopeRejected) as caught:
        await open_envelope(TOPIC, signed, keys=[KEY])
    assert caught.value.reason == "bad_signature"


async def test_with_signing_on_a_stripped_wake_up_is_refused_even_in_shadow_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")
    opened = await open_envelope(TOPIC, _node_wake_up("o1"), keys=[KEY])   # shadow mode lets the envelope layer through
    projector = AsyncMock()
    with bind_optional(opened.ctx), pytest.raises(MalformedWakeUp):
        await MemoryWakeUpHandler(projector, logging.getLogger("t"))(StreamMessage(**opened.message))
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


# -- a wake-up is a hint: only a partition Node marked gets a pass and state ----------------------------------------------

async def _forged(world: object, partition: str, monkeypatch: pytest.MonkeyPatch) -> bool:
    """An unsigned wake-up (signing off) for ``partition`` of the world's org, through the handler, as a broker writer sends it."""
    monkeypatch.setenv("ENVELOPE_SIGN", "false")
    message = StreamMessage(eventType=WAKE, payload={"partitionKey": partition})
    with bind_optional(OrgContext(world.org, None, "service", "legacy-payload", "-")):  # type: ignore[attr-defined]
        return await MemoryWakeUpHandler(world.projector(), logging.getLogger("t"))(message)  # type: ignore[attr-defined]


async def test_a_forged_wake_up_for_a_made_up_partition_leaves_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.in_memory_vector_db import InMemoryVectorDBService
    from tests.support.memory_index_contract import World

    world = World(InMemoryVectorDBService(), "in-memory")
    ensure = AsyncMock(wraps=world.index.ensure)
    monkeypatch.setattr(world.index, "ensure", ensure)
    assert await _forged(world, "person:made-up", monkeypatch) is True
    ensure.assert_not_awaited()
    assert await world.watermarks.get(world.index.collection, world.org, PartitionKey("person", "made-up")) is None
    assert await world.watermarks.orgs() == set()   # nothing the round's org discovery would list


async def test_a_wake_up_for_a_marked_partition_with_no_live_item_still_moves_its_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every item erased: Node's sequence moved, and the watermark must reach it or coverage reads the index as lagging."""
    from tests.support.in_memory_vector_db import InMemoryVectorDBService
    from tests.support.memory_index_contract import PERSON, World

    world = World(InMemoryVectorDBService(), "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1))
    world.authority.erase(world.org, PERSON, "item-1")
    assert await _forged(world, str(PERSON), monkeypatch) is True
    mark = await world.watermarks.get(world.index.collection, world.org, PERSON)
    assert mark is not None and mark.seq == world.authority.head(world.org, PERSON) == 2


async def test_a_wake_up_whose_feed_cannot_say_reconciles_the_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.in_memory_vector_db import InMemoryVectorDBService
    from tests.support.memory_index_contract import PERSON, World

    world = World(InMemoryVectorDBService(), "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1))
    monkeypatch.setattr(world.authority, "changes_since", AsyncMock(return_value=None))   # a reset: the partition is real
    assert await _forged(world, str(PERSON), monkeypatch) is True
    assert await world.held(PERSON) == {"item-1": "v1"}
