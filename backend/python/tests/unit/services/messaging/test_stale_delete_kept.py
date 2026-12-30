"""A ``deleteRecord`` refused for its age names its record to the janitor, on every broker's indexing consumer.

The record is gone from the graph by then and nothing sends the message again, so without the entry the record's stored
model results would stay in storage for good.
"""
from __future__ import annotations

import json
import time
from logging import getLogger
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import conversation_redaction_intents as intents
from app.core import envelope
from app.core.org_context import OrgContext
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery
from tests.support.record_handler import make_record_handler
from tests.unit.services.messaging import test_kafka_indexing_poison_offset as on_kafka
from tests.unit.services.messaging import (
    test_redis_read_phase_parse_failure as on_redis,
)
from tests.unit.services.messaging.test_record_conversation_redaction import Kv

TOPIC = "record-events"
KEY = b"k" * 32
DAYS = 24 * 3600
BROKERS = pytest.mark.parametrize("broker", ["kafka", "redis", "postgres"])


@pytest.fixture(autouse=True)
def _signed_messages_are_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    async def keys() -> list[bytes]:
        return [KEY]

    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setattr(envelope, "_keys", keys)


def _signed(event_type: str = "deleteRecord", *, age: float = 1000, key: bytes = KEY, **payload: object) -> dict[str, Any]:
    body = {"orgId": "org-1", "recordId": "r1", "connectorId": "c1", "virtualRecordId": "v1", **payload}
    ctx = OrgContext("org-1", None, "service", "test", "req-1")
    return envelope.sign(key, TOPIC, body, ctx, event_type=event_type, issued_at=int(time.time() - age))


class Broker:
    """One broker's indexing consumer over the real record handler and a key-value store."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.kv = Kv()
        self.handler = make_record_handler()
        self.handler.config_service = self.kv
        self.handler.event_processor.graph_provider.get_document = AsyncMock(return_value=None)
        self.queue = MagicMock(dead=AsyncMock(return_value=True), ack=AsyncMock(), nack=AsyncMock())

    async def refuse(self, message: dict[str, Any], attempts: int = 1) -> None:
        """Read the message, which must not be handed on. Raises where the consumer leaves it for another read."""
        if self.name == "kafka":
            assert await on_kafka._parse(on_kafka._consumer(fair=True, sink=self.handler), on_kafka._record(message)) is None
        elif self.name == "redis":
            consumer = on_redis._consumer(self.handler)
            assert await consumer._parse_message("1-0", {"value": json.dumps(message)}, TOPIC) is None
        else:
            consumer = PgMessagingConsumer(
                getLogger("t"), RedisStreamsConfig(topics=[TOPIC], group_id="g"), indexing=True, disposition_sink=self.handler,
            )
            consumer.message_handler = AsyncMock()
            consumer.queue = self.queue
            await consumer._run_one(Delivery(topic=TOPIC, message_id=1, attempts=attempts, value=json.dumps(message), key=None))
            consumer.message_handler.assert_not_called()

    @property
    def entries(self) -> list[dict[str, Any]]:
        return [v for k, v in self.kv.kv.items() if k.startswith(intents.DIRECTORY)]


@BROKERS
@pytest.mark.parametrize("age", [1000, 30 * DAYS])
async def test_a_stale_delete_leaves_one_entry_however_often_it_is_read(broker: str, age: float) -> None:
    world, message = Broker(broker), _signed(age=age)

    for _ in range(3):
        await world.refuse(message)

    if broker == "postgres":      # still refused, not run or retried
        assert world.queue.dead.await_count == 3
        world.queue.ack.assert_not_awaited()
        world.queue.nack.assert_not_awaited()
    [entry] = world.entries
    assert (entry["orgId"], entry["connectorId"], entry["recordIds"]) == ("org-1", "c1", ["r1"])
    assert entry["armed"] is True and entry["confirmed"] is True
    await world.refuse(_signed(age=age))      # another delete of the same id, a later life's
    assert len(world.entries) == 2


@BROKERS
async def test_the_signed_organisation_counts_when_the_payload_names_none(broker: str) -> None:
    world = Broker(broker)
    await world.refuse(_signed(orgId=None))
    assert [e["orgId"] for e in world.entries] == ["org-1"]


@BROKERS
@pytest.mark.parametrize("refused", ["forged", "unsigned", "tampered", "other_org", "future", "other_event"])
async def test_no_other_refused_message_leaves_an_entry(broker: str, refused: str) -> None:
    good = _signed()
    message = {
        "forged": _signed(key=b"x" * 32),
        "unsigned": {"eventType": "deleteRecord", "payload": {"orgId": "org-1", "recordId": "r1"}},
        "tampered": {**good, "payload": good["payload"].replace("r1", "r2")},
        "other_org": _signed(orgId="org-2"),
        "future": _signed(age=-1000),
        "other_event": _signed("deindexRecord"),
    }[refused]
    world = Broker(broker)

    await world.refuse(message)

    assert world.entries == []


@BROKERS
async def test_a_delete_that_cannot_be_saved_is_read_again(broker: str) -> None:
    world, message = Broker(broker), _signed()
    save, world.kv.create_config_if_absent = world.kv.create_config_if_absent, AsyncMock(side_effect=ConnectionError("store down"))

    if broker == "postgres":
        await world.refuse(message, attempts=3)      # the last one: the attempt is given back
        assert world.queue.nack.await_args.kwargs["refund"] is True
        world.queue.dead.assert_not_awaited()
    else:
        with pytest.raises(ConnectionError):
            await world.refuse(message)

    world.kv.create_config_if_absent = save
    await world.refuse(message)
    assert len(world.entries) == 1
