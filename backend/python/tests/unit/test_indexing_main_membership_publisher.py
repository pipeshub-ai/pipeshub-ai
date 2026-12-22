"""The membership publisher as the indexing service starts it, and the consumer groups a clean entry has to cover."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import indexing_main
from app.services.messaging.config import MessageBrokerType


@pytest.mark.asyncio
async def test_the_postgres_broker_publishes_nothing_so_retention_stays_paused(caplog: pytest.LogCaptureFixture) -> None:
    """The queue keeps no durable record of who consumes it: a pod of an older build that claims and acks between two checks
    leaves no trace, and nothing in the database stops such a build from connecting. With no proof, nothing is published:
    the verdict stays stale, which holds artifact reads and pauses stored-record retention."""
    container = MagicMock()
    container.logger.return_value = logging.getLogger("membership-pg")
    with (
        patch.object(indexing_main, "get_message_broker_type", return_value=MessageBrokerType.POSTGRES),
        patch("app.services.messaging.membership.MembershipPublisher") as publisher,
        caplog.at_level(logging.INFO, logger="membership-pg"),
    ):
        await asyncio.wait_for(indexing_main.run_membership_publisher(container), timeout=2)

    publisher.assert_not_called()
    assert any("not published" in r.message and "retention" in r.message for r in caplog.records)


def test_the_expected_groups_are_every_configured_indexing_consumer_started_or_not() -> None:
    """Derived from the configuration, so a stage consumer that starts later (its topics are missing) is expected all the same."""
    record_config = SimpleNamespace(group_id="records_consumer_group", topics=["record-events.0", "record-events.1"])
    registry = SimpleNamespace(names=lambda: ("classify", "entities"), topic_for=lambda name: f"pipeline-{name}")

    assert indexing_main._indexing_groups(record_config, "record-events-priority", registry) == {
        "records_consumer_group": ["record-events.0", "record-events.1"],
        "records_priority_consumer_group": ["record-events-priority"],
        "pipeline_classify_group": ["pipeline-classify"],
        "pipeline_entities_group": ["pipeline-entities"],
        # The follower consumer is not a stage, so the registry does not list it: its group is expected all the same.
        "pipeline_followers_group": ["pipeline-followers"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("group_count", [4, 5])
async def test_one_publish_scans_redis_once_whatever_the_topic_count(group_count: int) -> None:
    """One publish walks the keyspace once and reads each stream's consumers once, however many groups and topics it
    covers, and still finds a lane stream's untagged consumer, for the live members and with the idle ones included."""
    import fakeredis

    from app.services.messaging import membership
    from app.services.redis import config as redis_config_module
    from app.services.redis import connection_provider_factory

    redis = fakeredis.FakeAsyncRedis()
    scans: list[dict] = []
    real_scan_iter = redis.scan_iter

    def counting_scan_iter(*args: object, **kwargs: object) -> object:
        scans.append(kwargs)
        return real_scan_iter(*args, **kwargs)

    redis.scan_iter = counting_scan_iter  # type: ignore[method-assign]
    # Not an AsyncMock: the client's method is a plain function that returns the awaitable.
    redis.xinfo_consumers = MagicMock(side_effect=redis.xinfo_consumers)  # type: ignore[method-assign]
    await redis.mset({f"messaging:indexed:{{r{i}}}": "1" for i in range(3_000)})
    groups = {f"group_{n}": [f"topic-{n}"] for n in range(group_count)}
    for n in range(group_count):
        for stream in (f"topic-{n}", f"topic-{n}.0", f"topic-{n}.1"):
            await redis.xadd(stream, {"k": "v"})
            await redis.xgroup_create(stream, f"group_{n}", id="0")
    await redis.xreadgroup("group_0", "old-pod", {"topic-0.1": ">"}, count=1)

    container = MagicMock()
    container.logger.return_value = logging.getLogger("membership-redis")
    container.kafka_consumers = []
    provider = MagicMock()
    provider.get_client.return_value = redis
    entries: list[dict] = []

    async def store(_config_service: object, _key: str, entry: dict, _ttl: int) -> None:
        entries.append(entry)

    async def publish_one_cycle(publisher: membership.MembershipPublisher) -> None:
        await publisher.publish_once()

    with (
        patch.object(indexing_main, "get_message_broker_type", return_value=MessageBrokerType.REDIS),
        patch.object(indexing_main.MessagingUtils, "_get_redis_config", AsyncMock(return_value={})),
        patch.object(redis_config_module.RedisConnectionConfig, "from_redis_config", return_value=None),
        patch.object(connection_provider_factory, "get_redis_provider", return_value=provider),
        patch.object(membership, "publish_entry", store),
        patch.object(membership.MembershipPublisher, "run", publish_one_cycle),
    ):
        membership.reset_registered_groups()
        membership.expect_groups(groups)
        try:
            await asyncio.wait_for(indexing_main.run_membership_publisher(container), timeout=10)
        finally:
            membership.reset_registered_groups()

    assert [(e["untagged"], e["untaggedAny"]) for e in entries] == [(["old-pod"], ["old-pod"])]
    assert len(scans) == 1
    read = [call.args for call in redis.xinfo_consumers.call_args_list]
    assert len(read) == len(set(read)) == 3 * group_count


@pytest.mark.asyncio
async def test_one_publish_describes_the_kafka_groups_once_and_reports_its_members_as_live_either_way() -> None:
    """Kafka's check has no idle notion, so its one answer is both lists."""
    from app.services.messaging import membership

    container = MagicMock()
    container.logger.return_value = logging.getLogger("membership-kafka")
    container.kafka_consumers = []
    entries: list[dict] = []

    async def store(_config_service: object, _key: str, entry: dict, _ttl: int) -> None:
        entries.append(entry)

    async def publish_one_cycle(publisher: membership.MembershipPublisher) -> None:
        await publisher.publish_once()

    with (
        patch.object(indexing_main, "get_message_broker_type", return_value=MessageBrokerType.KAFKA),
        patch.object(indexing_main.MessagingUtils, "create_producer_config_from_service", AsyncMock()),
        patch.object(membership, "kafka_untagged", AsyncMock(return_value=["old-pod"])) as described,
        patch.object(membership, "publish_entry", store),
        patch.object(membership.MembershipPublisher, "run", publish_one_cycle),
    ):
        membership.reset_registered_groups()
        membership.expect_groups({"records": ["record-events"]})
        try:
            await asyncio.wait_for(indexing_main.run_membership_publisher(container), timeout=10)
        finally:
            membership.reset_registered_groups()

    described.assert_awaited_once()
    assert [(e["untagged"], e["untaggedAny"]) for e in entries] == [(["old-pod"], ["old-pod"])]
