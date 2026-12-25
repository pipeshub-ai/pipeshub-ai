"""KafkaAdmin closes its admin client on every exit path, a failed start included, and creates topics that carry the
broker's own time.

The indexing service retries stage-topic creation in the background while it fails, so a
client left open by a failed start would accumulate for as long as the broker refuses.
"""

import logging
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiokafka.errors import KafkaConnectionError

from app.services.messaging.kafka.admin import KafkaAdmin
from tests.support.log_capture import logged_line

if TYPE_CHECKING:
    from app.services.messaging.kafka.config.kafka_config import KafkaProducerConfig


def _client(start_error: BaseException | None = None) -> MagicMock:
    client = MagicMock()
    client.start = AsyncMock(side_effect=start_error)
    client.close = AsyncMock()
    client.list_topics = AsyncMock(return_value=["pipeline.classify"])
    client.create_topics = AsyncMock()
    return client


def _admin() -> KafkaAdmin:
    return KafkaAdmin(logging.getLogger("test"), cast("KafkaProducerConfig", MagicMock()), partitions=1)


@pytest.mark.asyncio
async def test_a_start_that_fails_still_closes_the_client() -> None:
    client = _client(KafkaConnectionError("Unable to bootstrap from localhost:9092"))
    with patch.object(KafkaAdmin, "_client", return_value=client):
        with pytest.raises(KafkaConnectionError):
            await _admin().ensure_topics_exist(["pipeline.classify"])
        with pytest.raises(KafkaConnectionError):
            await _admin().list_topics()

    assert client.close.await_count == 2


@pytest.mark.asyncio
async def test_existing_topics_are_not_created_again() -> None:
    client = _client()
    with patch.object(KafkaAdmin, "_client", return_value=client):
        await _admin().ensure_topics_exist(["pipeline.classify"])

    client.create_topics.assert_not_awaited()
    client.close.assert_awaited_once()


def _answer(*errors: tuple[str, int]) -> MagicMock:
    return MagicMock(topic_errors=[(topic, code, None) for topic, code in errors])


@pytest.mark.asyncio
async def test_a_new_topic_carries_the_brokers_time() -> None:
    client = _client()
    client.list_topics = AsyncMock(side_effect=[[], ["pipeline.classify"]])
    client.create_topics = AsyncMock(return_value=_answer(("pipeline.classify", 0)))
    with patch.object(KafkaAdmin, "_client", return_value=client):
        await _admin().ensure_topics_exist(["pipeline.classify"])

    [topic] = client.create_topics.await_args.args[0]
    assert (topic.name, topic.topic_configs) == ("pipeline.classify", {"message.timestamp.type": "LogAppendTime"})
    client.create_topics.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [40, 44])  # INVALID_CONFIG, POLICY_VIOLATION
async def test_a_broker_that_refuses_the_setting_still_gets_its_topic(code: int, caplog: pytest.LogCaptureFixture) -> None:
    client = _client()
    client.list_topics = AsyncMock(side_effect=[[], ["pipeline.classify", "pipeline.entities"]])
    client.create_topics = AsyncMock(
        side_effect=[_answer(("pipeline.classify", code), ("pipeline.entities", 0)), _answer(("pipeline.classify", 0))]
    )
    with patch.object(KafkaAdmin, "_client", return_value=client), caplog.at_level(logging.WARNING):
        await _admin().ensure_topics_exist(["pipeline.classify", "pipeline.entities"])

    again = client.create_topics.await_args_list[1].args[0]
    assert [(t.name, t.topic_configs) for t in again] == [("pipeline.classify", {})]
    logged_line(caplog.records, logging.WARNING, "LogAppendTime", "pipeline.classify")


@pytest.mark.asyncio
async def test_another_creation_error_is_not_tried_again_without_the_setting() -> None:
    client = _client()
    client.list_topics = AsyncMock(return_value=[])
    client.create_topics = AsyncMock(return_value=_answer(("pipeline.classify", 38)))  # INVALID_REPLICATION_FACTOR
    with (
        patch.object(KafkaAdmin, "_client", return_value=client),
        patch("app.services.messaging.kafka.admin._VISIBILITY_DELAY_S", 0),
        pytest.raises(RuntimeError, match="were not created"),
    ):
        await _admin().ensure_topics_exist(["pipeline.classify"])

    client.create_topics.assert_awaited_once()
