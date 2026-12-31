"""A replica whose heavy permits are all out must not sit on heavy entries a peer could run.

Observed on a two-replica install: one replica, its heavy pool braked to two permits and both busy with
scanned documents, held nine delivered heavy entries (ownership refreshed, so no peer's claim could move
them) while the other replica had six free heavy permits and nothing to do.

Two rules, both driven here through the real dispatch budget, scheduler and governor gates:
* heavy work queues no more tasks behind its gate than it has permits;
* a heavy entry buffered past that, for longer than a short dwell, with every heavy permit out and another
  consumer in the group, is handed back to the stream (no attempt counted) so the peer can take it.
And the queue-age signal: the oldest unfinished event's age reaches the governor's ``waiting`` block, which
the ``pipeshub_governor_oldest_not_started_seconds`` series is read from, and a WARNING names it when high.
"""
from __future__ import annotations

import contextlib
import json
import logging
import time
from concurrent.futures import Future
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.capacity.classes import BIG_CLASSES, CostClass
from app.modules.parse_engine import wiring
from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.redis_streams import indexing_consumer as module
from app.services.messaging.redis_streams.indexing_consumer import (
    IndexingRedisStreamsConsumer,
)
from app.services.messaging.scheduling.interface import FairSchedulerConfig
from app.services.resource_governor.models import ParseTier, Pool
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.services.messaging.governor_test_helpers import make_test_governor

_FAIR = FairSchedulerConfig(
    enabled=True, key_fields=("orgId", "connectorId"), default_quantum=1,
    max_buffered_messages=2000, max_per_entity_messages=500, max_dwell_seconds=900.0, parallel_partitions=True,
)


def _consumer(peers: bool = True, peer_free: int = 10) -> IndexingRedisStreamsConsumer:
    consumer = IndexingRedisStreamsConsumer(
        logging.getLogger("test.heavy_overflow"),
        RedisStreamsConfig(host="h", port=6379, group_id="g", topics=["record-events"], batch_size=10),
        governor=make_test_governor(),
        fair_scheduler_config=_FAIR,
    )
    consumer.running = True
    consumer.redis = AsyncMock()
    consumer.redis.xinfo_consumers.return_value = [{"name": "peer", "pending": 0, "idle": 10, "inactive": 10}] if peers else []
    consumer.redis.get.return_value = str(peer_free).encode() if peers else None  # what the peer published as free heavy permits
    consumer._requeue_message = AsyncMock()
    return consumer


async def _buffer_heavy(
    consumer: IndexingRedisStreamsConsumer, count: int, *, age: float, size_mib: int | None = None
) -> None:
    enqueue = consumer._IndexingRedisStreamsConsumer__enqueue_message
    for i in range(count):
        await enqueue(
            "record-events", f"1-{i}",
            {"value": json.dumps({"eventType": "newRecord", "payload": {
                "recordId": f"r{i}", "orgId": "o", "connectorId": "c", "extension": "pdf", "mimeType": "application/pdf",
                **({"sizeInBytes": size_mib << 20} if size_mib else {})}})},
        )
    scheduler = consumer._scheduler
    old = time.monotonic() - age
    items = scheduler.purge(lambda _item: True)
    for stream, message_id, fields, parsed, _at in items:
        scheduler.enqueue(consumer.key_extractor.extract(parsed), (stream, message_id, fields, parsed, old))




def test_heavy_tier_queues_one_task_per_permit_not_eight() -> None:
    consumer = _consumer()
    heavy = consumer.governor.limit(Pool.INDEX_HEAVY)
    ceiling = concurrency.dispatch_budget(consumer).tiers[ParseTier.HEAVY].ceiling
    assert ceiling == max(2, heavy)
    # braked to the floor of two permits: no eight-deep queue behind them
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    assert concurrency.dispatch_budget(consumer).tiers[ParseTier.HEAVY].ceiling == 2


async def test_buffered_heavy_beyond_the_gate_is_handed_back_when_permits_are_out_and_a_peer_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    gate = consumer.governor.gate(Pool.INDEX_HEAVY)
    monkeypatch.setattr(type(gate), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 9, age=module._HEAVY_SHED_AFTER_SECONDS + 1)

    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()

    assert consumer._scheduler.pending_count == 2            # what heavy work may hold, its limit, stays
    assert consumer._requeue_message.await_count == 7
    assert consumer.redis.xack.await_count == 7
    kwargs = consumer._requeue_message.await_args.kwargs
    assert kwargs["retry_count"] == 0 and kwargs["delay_s"] == module._HEAVY_SHED_DELAY_SECONDS
    extra = kwargs["extra_payload"]                          # not a precision hand-back: no attempt counted
    assert extra["_heavy_sheds"] == 1 and extra["_first_enqueued_ms"] == 1.0   # counted per entry; the id's own time (1-0 -> 1 ms)
    assert "precision" not in json.dumps(extra)


async def test_nothing_is_handed_back_without_a_peer_or_with_a_free_permit_or_when_young(monkeypatch: pytest.MonkeyPatch) -> None:
    for peers, in_use, age in ((False, 2, 60.0), (True, 1, 60.0), (True, 2, 1.0)):
        consumer = _consumer(peers)
        consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
        gate = consumer.governor.gate(Pool.INDEX_HEAVY)
        monkeypatch.setattr(type(gate), "in_use", property(lambda _self, n=in_use: n))
        await _buffer_heavy(consumer, 9, age=age)
        await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
        assert consumer._requeue_message.await_count == 0, (peers, in_use, age)
        assert consumer._scheduler.pending_count == 9


@pytest.mark.parametrize("waiting", [ParseTier.HEAVY, CostClass.LARGE])
async def test_buffered_heavy_goes_to_a_peer_while_spawned_tasks_wait_out_a_backoff_for_every_free_permit(
    monkeypatch: pytest.MonkeyPatch, waiting: ParseTier | CostClass,
) -> None:
    """No permit is out, but two spawned tasks sleeping out a retry backoff (counted until ``admit()``) are in line for
    both: the dispatch budget will not start the buffered entries for minutes, so a peer with room takes them."""
    consumer = _consumer(peer_free=10)
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    assert consumer.governor.gate(Pool.INDEX_HEAVY).in_use == 0
    consumer.gate_waiters.add(waiting)
    consumer.gate_waiters.add(waiting)
    await _buffer_heavy(consumer, 4, age=module._HEAVY_SHED_AFTER_SECONDS + 1)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 4
    assert consumer._scheduler.pending_count == 0


async def test_a_lane_task_already_admitted_does_not_hide_a_free_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A priority lane keeps an admitted task in the waiter count until it ends (retained); it holds a permit, so it is
    in ``in_use`` already. One task out of two permits leaves one free: nothing is handed back, one permit is offered."""
    consumer = _consumer(peer_free=10)
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 6)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 1))
    consumer.gate_waiters.add(ParseTier.HEAVY)
    consumer.gate_waiters.retain(ParseTier.HEAVY)
    await _buffer_heavy(consumer, 4, age=module._HEAVY_SHED_AFTER_SECONDS + 1)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 0
    assert consumer._IndexingRedisStreamsConsumer__heavy_free_permits() == 1


async def test_not_started_heavy_work_held_never_exceeds_the_heavy_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two tasks already queued at the gate use the whole allowance: every buffered heavy entry goes."""
    consumer = _consumer(peer_free=10)
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    gate = consumer.governor.gate(Pool.INDEX_HEAVY)
    monkeypatch.setattr(type(gate), "in_use", property(lambda _self: 2))
    consumer.gate_waiters.add(ParseTier.HEAVY)
    consumer.gate_waiters.add(ParseTier.HEAVY)
    await _buffer_heavy(consumer, 4, age=60.0)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._scheduler.pending_count == 0
    assert consumer._requeue_message.await_count == 4


async def test_a_saturated_fleet_hands_nothing_back_and_a_gone_peer_counts_for_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that publishes no free permits (saturated) or published none lately (gone, still listed) takes nothing."""
    for published in ([b"0"], [None]):
        consumer = _consumer()
        consumer.redis.get.return_value = published[0]
        consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
        monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
        await _buffer_heavy(consumer, 6, age=60.0)
        await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
        assert consumer._requeue_message.await_count == 0, published
        assert consumer._scheduler.pending_count == 6


async def test_only_what_the_peers_report_free_is_handed_back_and_a_pod_never_counts_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer(peer_free=3)
    consumer.redis.xinfo_consumers.return_value = [
        {"name": consumer.consumer_name, "pending": 0, "idle": 1}, {"name": "peer", "pending": 0, "idle": 10},
    ]
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 9, age=60.0)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 3
    asked = [call.args[0] for call in consumer.redis.get.await_args_list]
    assert asked == ["heavy_free:g:peer"]                    # its own key is never read


async def test_an_entry_handed_back_enough_times_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 5, age=60.0)
    items = consumer._scheduler.purge(lambda _i: True)
    for stream, message_id, fields, parsed, at in items:
        parsed.payload["_heavy_sheds"] = module._HEAVY_SHED_MAX_PER_ENTRY
        consumer._scheduler.enqueue(consumer.key_extractor.extract(parsed), (stream, message_id, fields, parsed, at))
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 0 and consumer._scheduler.pending_count == 5


async def test_an_entry_waiting_out_its_own_delay_is_not_handed_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shed must respect ``_retry_not_before``."""
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 5, age=60.0)
    items = consumer._scheduler.purge(lambda _i: True)
    for stream, message_id, fields, parsed, at in items:
        parsed.payload["_retry_not_before"] = time.time() + 600
        consumer._scheduler.enqueue(consumer.key_extractor.extract(parsed), (stream, message_id, fields, parsed, at))
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 0


async def test_every_pod_publishes_its_free_heavy_permits_and_again_the_moment_they_change(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 6)
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 6)
    publish = consumer._IndexingRedisStreamsConsumer__publish_heavy_free
    await publish()
    key, value = consumer.redis.set.await_args.args
    assert key == f"heavy_free:g:{consumer.consumer_name}" and int(value) == 6
    assert consumer.redis.set.await_args.kwargs["ex"] == module._HEAVY_FREE_TTL_SECONDS
    await publish()
    assert consumer.redis.set.await_count == 1                  # nothing moved, heartbeat not due
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await publish()                                             # a permit was taken: published at once
    assert consumer.redis.set.await_count == 2 and int(consumer.redis.set.await_args.args[1]) == 4
    consumer._heavy_free_published = (4, time.monotonic() - module._HEAVY_FREE_HEARTBEAT_SECONDS - 1)
    await publish()                                             # heartbeat
    assert consumer.redis.set.await_count == 3


async def test_a_second_hand_back_is_sized_by_what_the_first_already_sent_against_the_same_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """The peer reports 2 free permits and stays at 2 while the copies wait out their delay: only 2 go out, not 2 every 5 s."""
    consumer = _consumer(peer_free=2)
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 8, age=60.0)
    shed = consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow
    for _ in range(4):
        consumer._last_heavy_shed = 0.0
        await shed()
    assert consumer._requeue_message.await_count == 2


async def test_what_the_peer_took_frees_room_again_and_old_hand_backs_are_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer(peer_free=2)
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 8, age=60.0)
    shed = consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow
    await shed()
    assert consumer._requeue_message.await_count == 2
    consumer.redis.get.return_value = b"0"                    # it started both: its free count fell to 0
    consumer._last_heavy_shed = 0.0
    await shed()
    consumer.redis.get.return_value = b"2"                    # one finished: 2 free again, nothing of ours in flight
    consumer._last_heavy_shed = 0.0
    await shed()
    assert consumer._requeue_message.await_count == 4
    # a report that never moves frees its room once the hand-backs are old enough to have arrived
    peer = next(iter(consumer._shed_sent))
    free, outstanding, _at = consumer._shed_sent[peer]
    consumer._shed_sent[peer] = (free, outstanding, time.monotonic() - module._HEAVY_SHED_OUTSTANDING_SECONDS - 1)
    consumer._last_heavy_shed = 0.0
    await shed()
    assert consumer._requeue_message.await_count == 6


async def test_a_failed_publish_keeps_the_entry_and_a_failed_ack_is_named_for_what_it_is(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy is published, the ack fails: it stays buffered (it runs, safely, twice at worst) and the log names the ack."""
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    consumer.redis.xack.side_effect = RuntimeError("redis blip")
    await _buffer_heavy(consumer, 3, age=60.0)
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    logged_line(caplog.records, logging.WARNING, "could not acknowledge the original")
    assert_not_logged(caplog.records, "embedding precision")
    assert consumer._scheduler.pending_count == 3


async def test_a_failed_hand_back_keeps_the_entry_buffered(monkeypatch: pytest.MonkeyPatch) -> None:
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    gate = consumer.governor.gate(Pool.INDEX_HEAVY)
    monkeypatch.setattr(type(gate), "in_use", property(lambda _self: 2))
    consumer._requeue_message.side_effect = RuntimeError("broker down")
    await _buffer_heavy(consumer, 5, age=60.0)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._scheduler.pending_count == 5            # nothing lost: re-buffered, still pending in Redis
    assert consumer.redis.xack.await_count == 0


def _undelivered(consumer: IndexingRedisStreamsConsumer, entries: list[tuple[str, dict]]) -> None:
    consumer.redis.xinfo_groups.return_value = [{"name": "g", "last-delivered-id": "0-0"}]
    consumer.redis.xrange.return_value = [(i, {"value": json.dumps({"eventType": "newRecord", "payload": p})}) for i, p in entries]


async def test_queue_age_reaches_the_governor_waiting_block_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    consumer = _consumer()
    consumer.governor.add_waiting_source(consumer.queue_age)
    assert consumer.governor.stats()["waiting"]["oldest_not_started_s"] == 0.0
    now_ms = int(time.time() * 1000)
    _undelivered(consumer, [(f"{now_ms - 600_000}-0", {"recordId": "a"}), (f"{now_ms - 5_000}-0", {"recordId": "b"})])
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    waiting = consumer.governor.stats()["waiting"]
    assert 590 <= waiting["oldest_not_started_s"] <= 620
    logged_line(caplog.records, logging.WARNING, "indexing.queue_age_high", "lane=record-events")


@pytest.mark.parametrize(("not_before_in_s", "said"), [(120, "yes"), (-5, "no"), (None, "no")])
async def test_the_queue_age_warning_tells_a_retry_delay_from_a_backlog(
    not_before_in_s: int | None, said: str, caplog: pytest.LogCaptureFixture,
) -> None:
    consumer = _consumer()
    now_ms = int(time.time() * 1000)
    oldest = {"recordId": "a", **({} if not_before_in_s is None else {"_retry_not_before": time.time() + not_before_in_s})}
    # The younger entry waits out a delay too: only the oldest one decides.
    younger = {"recordId": "b", "_retry_not_before": time.time() + 120}
    _undelivered(consumer, [(f"{now_ms - 600_000}-0", oldest), (f"{now_ms - 5_000}-0", younger)])
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    logged_line(caplog.records, logging.WARNING, "indexing.queue_age_high", f"oldest_in_retry_delay={said}")


@pytest.mark.parametrize("place", ["buffered", "dispatched", "parked", "record_wait", "unread"])
async def test_the_queue_age_warning_says_where_the_oldest_event_waits(place: str, caplog: pytest.LogCaptureFixture) -> None:
    """One event waits in each place of the same lane: only the oldest one's place is named."""
    consumer = _consumer()
    now_ms = int(time.time() * 1000)

    def first_queued(where: str) -> int:
        return now_ms - (900_000 if where == place else 400_000)

    await _buffer_heavy(consumer, 2, age=1.0)
    buffered, parked = consumer._scheduler.purge(lambda _i: True)
    buffered[3].payload["_first_enqueued_ms"] = first_queued("buffered")
    consumer._scheduler.enqueue(consumer.key_extractor.extract(buffered[3]), buffered)
    parked[3].payload["_first_enqueued_ms"] = first_queued("parked")
    consumer._deferred_entries.append((*parked[:4], consumer.key_extractor.extract(parked[3]), time.monotonic()))
    consumer._dispatched[("record-events", "2-0")] = float(first_queued("dispatched"))
    consumer._wait_for_record_lease("rec-1", "record-events", "3-0", {"_first_enqueued_ms": first_queued("record_wait")})
    _undelivered(consumer, [(f"{first_queued('unread')}-0", {"recordId": "a"})])

    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    logged_line(caplog.records, logging.WARNING, "indexing.queue_age_high", f"oldest_waits_in={place}")


async def test_an_event_that_sleeps_out_its_retry_delay_in_its_task_is_said_to_wait_for_it(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In broker order (fair scheduling off) a handed-back event is spawned at once and waits inside its task."""
    consumer = _consumer()
    _undelivered(consumer, [])
    consumer.worker_loop = MagicMock()
    consumer._process_message_wrapper = MagicMock()  # type: ignore[method-assign]
    future: Future[bool] = Future()
    monkeypatch.setattr(module.asyncio, "run_coroutine_threadsafe", lambda *_a: future)
    payload = {"recordId": "a", "_retry_not_before": time.time() + 120}
    await consumer._start_processing_task(
        "record-events", f"{int(time.time() * 1000) - 600_000}-0", {"value": json.dumps({"eventType": "newRecord", "payload": payload})},
    )
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    logged_line(caplog.records, logging.WARNING, "indexing.queue_age_high", "oldest_in_retry_delay=yes")

    future.set_result(True)
    assert (consumer._dispatched, consumer._dispatched_not_before) == ({}, {})


async def test_a_running_event_is_not_counted_as_not_started() -> None:
    """Nothing buffered, queued at the gate or unread: the age is zero however long a record has been running."""
    consumer = _consumer()
    consumer.redis.xinfo_groups.return_value = [{"name": "g", "last-delivered-id": "9999999999999-0"}]
    consumer.redis.xrange.return_value = []
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert consumer.queue_age() == {"oldest_not_started_s": 0.0, "lanes": {}}


async def test_buffered_and_gate_queued_events_count_and_admission_stops_the_count() -> None:
    consumer = _consumer()
    consumer.redis.xinfo_groups.return_value = []
    await _buffer_heavy(consumer, 1, age=1.0)                         # buffered: id 1-0 is 1 ms past the epoch: very old
    consumer._dispatched[("record-events", "2-0")] = time.time() * 1000.0 - 30_000.0
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert consumer.queue_age()["oldest_not_started_s"] > 1_000_000   # the buffered one
    consumer._scheduler.purge(lambda _i: True)
    consumer._queue_age_read_at = 0.0
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert 29 <= consumer.queue_age()["oldest_not_started_s"] <= 40   # the gate-queued one
    consumer._dispatched.clear()                                      # admitted
    consumer._queue_age_read_at = 0.0
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert consumer.queue_age()["oldest_not_started_s"] == 0.0


async def test_a_handed_back_entry_keeps_the_age_it_first_had() -> None:
    consumer = _consumer()
    now_ms = int(time.time() * 1000)
    _undelivered(consumer, [(f"{now_ms}-0", {"recordId": "a", "_first_enqueued_ms": now_ms - 100_000})])
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert 99 <= consumer.queue_age()["oldest_not_started_s"] <= 110


@pytest.mark.parametrize("raw", ["abc", "0", "-5"])
async def test_a_bad_queue_age_threshold_falls_back_and_warns_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str) -> None:
    monkeypatch.setenv("INDEXING_QUEUE_AGE_WARN_SECONDS", raw)
    consumer = _consumer()
    now_ms = int(time.time() * 1000)
    _undelivered(consumer, [(f"{now_ms - 1_000}-0", {"recordId": "a"})])
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        for _ in range(3):
            consumer._queue_age_read_at = 0.0
            await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    logged_line(caplog.records, logging.WARNING, "INDEXING_QUEUE_AGE_WARN_SECONDS", "is not a positive number")


async def test_the_read_phase_runs_the_shed_and_the_age_refresh() -> None:
    """The wiring into the running consumer."""
    consumer = _consumer()
    shed, refresh = AsyncMock(), AsyncMock()
    consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow = shed
    consumer._IndexingRedisStreamsConsumer__refresh_queue_age = refresh
    consumer.redis.xreadgroup.return_value = []
    with contextlib.suppress(Exception):  # what follows the two calls is not under test
        await consumer._IndexingRedisStreamsConsumer__read_phase()
    shed.assert_awaited_once()
    refresh.assert_awaited_once()


async def test_start_registers_the_queue_age_with_the_governor() -> None:
    """The queue age is registered with the governor on start."""
    consumer = _consumer()
    consumer.initialize = AsyncMock()
    consumer._consume_loop = AsyncMock()
    consumer.running = False
    handler = AsyncMock()
    await consumer.start(handler)
    assert consumer.queue_age in consumer.governor._waiting_sources


async def test_the_advertised_free_count_is_the_fewer_of_free_permits_and_free_parse_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer whose parse slots are the bottleneck must not advertise room: an entry handed to it would only wait behind them."""
    consumer = _consumer()
    free = consumer._IndexingRedisStreamsConsumer__heavy_free_permits
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 6)
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 6)
    assert free() == 6
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 2)
    assert free() == 2                                          # parse slots are the bottleneck
    with monkeypatch.context() as patcher:                      # undo only this patch, not the autouse fixtures'
        patcher.setattr(type(consumer.governor.gate(Pool.HEAVY_PARSE)), "in_use", property(lambda _self: 2))
        assert free() == 0                                      # every parse slot taken
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 6)
    for _ in range(4):
        consumer.gate_waiters.add(ParseTier.HEAVY)
    consumer.gate_waiters.add(ParseTier.LIGHT)                  # a light waiter takes no heavy permit
    assert free() == 2                                          # tasks already queued at the gate use permits that are not out yet
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    assert free() == 0


@pytest.mark.parametrize("waiting", [ParseTier.HEAVY, CostClass.LARGE, CostClass.HUGE, CostClass.SMALL])
async def test_tasks_queued_under_a_cost_class_are_not_advertised_as_free(waiting: ParseTier | CostClass) -> None:
    """With PARSE_ADMISSION=classes a heavy-format task waits at the gate under its cost class, not ParseTier.HEAVY,
    yet takes an INDEX_HEAVY permit once admitted. Two such waiters on a limit of two leave nothing to offer a peer;
    the same holds for two ParseTier.HEAVY waiters (the default admission)."""
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    consumer.governor._registry.set(Pool.HEAVY_PARSE, 6)
    assert consumer.governor.gate(Pool.INDEX_HEAVY).in_use == 0
    consumer.gate_waiters.add(waiting)
    consumer.gate_waiters.add(waiting)
    assert consumer._IndexingRedisStreamsConsumer__heavy_free_permits() == 0
    await consumer._IndexingRedisStreamsConsumer__publish_heavy_free()
    consumer.redis.set.assert_awaited_once()
    assert consumer.redis.set.await_args.args[1] == 0           # what peers read: no free heavy permit here


@pytest.mark.parametrize("size_mib", [300, 3000])
async def test_class_admission_big_entries_are_handed_back_like_heavy_ones(monkeypatch: pytest.MonkeyPatch, size_mib: int) -> None:
    """With PARSE_ADMISSION=classes a heavy-format file is dispatched under its cost class (large, huge), not
    ParseTier.HEAVY; its overflow must still go to a peer, and its queued tasks count against the heavy limit."""
    monkeypatch.setenv("PARSE_ADMISSION", "classes")
    wiring.reset_for_tests()
    try:
        assert wiring.level_for("pdf", "application/pdf", size_mib << 20) in BIG_CLASSES  # not ParseTier.HEAVY
        consumer = _consumer()
        consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
        monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
        await _buffer_heavy(consumer, 9, age=module._HEAVY_SHED_AFTER_SECONDS + 1, size_mib=size_mib)
        await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
        assert consumer._scheduler.pending_count == 2
        assert consumer._requeue_message.await_count == 7

        # two tasks already queued under their class use the whole allowance: everything buffered goes
        consumer = _consumer()
        consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
        monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
        consumer.gate_waiters.add(CostClass.LARGE)
        consumer.gate_waiters.add(CostClass.HUGE)
        await _buffer_heavy(consumer, 4, age=60.0, size_mib=size_mib)
        await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
        assert consumer._scheduler.pending_count == 0
        assert consumer._requeue_message.await_count == 4
    finally:
        monkeypatch.delenv("PARSE_ADMISSION", raising=False)
        wiring.reset_for_tests()


async def test_peer_capacity_is_read_with_per_key_gets_so_a_cluster_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Redis Cluster the peers' keys fall in different slots and MGET refuses them; two peers still give room."""
    consumer = _consumer()
    consumer.redis.xinfo_consumers.return_value = [
        {"name": "peer-1", "pending": 0, "idle": 10}, {"name": "peer-2", "pending": 0, "idle": 10},
    ]
    consumer.redis.mget.side_effect = RuntimeError("keys in different slots")
    consumer.redis.get.return_value = b"3"
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 9, age=60.0)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 6          # 3 free on each of 2 peers
    assert consumer.redis.mget.await_count == 0


@pytest.mark.parametrize("field", ["_heavy_sheds", "_retry_not_before"])
async def test_a_malformed_shed_field_does_not_abort_the_purge(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    """A payload value that is not a number must neither raise inside the purge nor lose the entries already taken out."""
    consumer = _consumer()
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 6, age=60.0)
    scheduler = consumer._scheduler
    items = scheduler.purge(lambda _item: True)
    for stream, message_id, fields, parsed, at in items:
        if message_id == "1-0":
            parsed.payload[field] = "bad"
        scheduler.enqueue(consumer.key_extractor.extract(parsed), (stream, message_id, fields, parsed, at))
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._scheduler.pending_count + consumer._requeue_message.await_count == 6   # nothing lost
    assert consumer._requeue_message.await_count >= 3
    assert consumer.redis.xack.await_count == consumer._requeue_message.await_count


async def test_a_published_copy_is_counted_even_when_the_ack_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy is out, the original stays pending and buffered: it carries the count, so the cap bounds the copies."""
    consumer = _consumer(peer_free=1)
    consumer.redis.xack.side_effect = RuntimeError("ack lost")
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 3, age=60.0)
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 1
    kept = consumer._scheduler.purge(lambda _i: True)
    assert sorted(i[3].payload.get("_heavy_sheds") or 0 for i in kept) == [0, 0, 1]
    # the peer is charged for the copy that went out, so a second pass sends nothing more against the same report
    _last, outstanding, _at = next(iter(consumer._shed_sent.values()))
    assert outstanding == 1


async def test_a_parked_entry_counts_in_the_queue_age() -> None:
    consumer = _consumer()
    consumer.redis.xinfo_groups.return_value = []
    await _buffer_heavy(consumer, 1, age=1.0)
    (item,) = consumer._scheduler.purge(lambda _i: True)
    now_ms = int(time.time() * 1000)
    item[3].payload["_first_enqueued_ms"] = now_ms - 200_000
    consumer._deferred_entries.append((item[0], item[1], item[2], item[3], consumer.key_extractor.extract(item[3]), time.monotonic()))
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert 195 <= consumer.queue_age()["oldest_not_started_s"] <= 215


async def test_the_fifo_loop_refreshes_the_queue_age() -> None:
    """Without the fair scheduler the read phase never runs; the loop's own turn still reads the age."""
    consumer = _consumer()
    consumer._scheduler = None
    refresh = AsyncMock(side_effect=lambda: setattr(consumer, "running", False))
    consumer._IndexingRedisStreamsConsumer__refresh_queue_age = refresh
    consumer._wait_out_backpressure = AsyncMock()
    consumer._drain_pending = AsyncMock()
    consumer._IndexingRedisStreamsConsumer__refresh_held_ownership = AsyncMock()
    consumer._IndexingRedisStreamsConsumer__retry_unhanded_when_due = AsyncMock()
    with contextlib.suppress(Exception):
        await consumer._consume_loop()
    refresh.assert_awaited()


async def test_a_downstream_pause_keeps_the_queue_age_fresh_and_can_warn(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is read while a downstream 429 pauses reads, so the read phase's refresh does not run: the pause's own wait
    must read the age, or the high-age warning cannot fire for as long as the pause lasts."""
    consumer = _consumer()
    consumer.backpressure_coordinator = object()  # type: ignore[assignment]  # only checked for presence here
    consumer._IndexingRedisStreamsConsumer__refresh_held_ownership = AsyncMock()
    pauses = iter([5.0, 5.0, 0.0])
    monkeypatch.setattr(consumer, "downstream_read_pause", lambda: next(pauses, 0.0))
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(module.concurrency, "read_pausing_services", lambda *_a, **_k: ["docling"])
    now_ms = int(time.time() * 1000)
    _undelivered(consumer, [(f"{now_ms - 600_000}-0", {"recordId": "a"})])
    with caplog.at_level(logging.WARNING, logger="test.heavy_overflow"):
        await consumer._wait_out_backpressure()
    assert 590 <= consumer.queue_age()["oldest_not_started_s"] <= 620
    logged_line(caplog.records, logging.WARNING, "indexing.queue_age_high", "lane=record-events")


async def test_an_entry_waiting_for_its_busy_record_counts_in_the_queue_age_until_it_runs() -> None:
    """The second event of a record this process is already running is refused and parked, and its dispatch tracking ends
    with the refusal: it must still count, with the time it first queued, until it runs."""
    consumer = _consumer()
    consumer.redis.xinfo_groups.return_value = []
    now_ms = time.time() * 1000.0
    assert consumer._claim_record_or_wait("rec-1", "record-events", "5-0") is True    # the running one
    consumer._dispatched[("record-events", "6-0")] = now_ms - 400_000.0                # the second, queued 400 s ago
    assert consumer._claim_record_or_wait("rec-1", "record-events", "6-0") is False   # parked behind it
    consumer._dispatched.pop(("record-events", "6-0"))                                # the wrapper returned
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert 395 <= consumer.queue_age()["oldest_not_started_s"] <= 420
    consumer._in_flight_record_ids.discard("rec-1")                                   # the first one ends
    assert consumer._claim_record_or_wait("rec-1", "record-events", "6-0") is True    # the parked one runs now
    consumer._queue_age_read_at = 0.0
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert consumer.queue_age()["oldest_not_started_s"] == 0.0


async def test_a_hand_back_is_charged_only_to_peers_that_read_its_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replicas reading different lane subsets share the base stream. A lane-0 entry goes back to lane 0, so a peer that
    reads only lane 1 cannot take it: its free permits must not be spent on that entry."""
    consumer = _consumer()
    consumer.config.topics = ["record-events", "record-events.lane.0"]
    readers = {"record-events": [{"name": "lane-1-peer"}, {"name": "lane-0-peer"}], "record-events.lane.0": [{"name": "lane-0-peer"}]}
    consumer.redis.xinfo_consumers.side_effect = lambda topic, _group: readers[topic]
    consumer.redis.get.side_effect = lambda key: b"5" if key.endswith(":lane-1-peer") else b"1"
    consumer.governor._registry.set(Pool.INDEX_HEAVY, 2)
    monkeypatch.setattr(type(consumer.governor.gate(Pool.INDEX_HEAVY)), "in_use", property(lambda _self: 2))
    await _buffer_heavy(consumer, 6, age=60.0)
    scheduler = consumer._scheduler
    items = scheduler.purge(lambda _item: True)
    for _stream, message_id, fields, parsed, at in items:  # every entry was read from lane 0
        scheduler.enqueue(consumer.key_extractor.extract(parsed), ("record-events.lane.0", message_id, fields, parsed, at))
    await consumer._IndexingRedisStreamsConsumer__shed_heavy_overflow()
    assert consumer._requeue_message.await_count == 1           # the lane-0 peer's one free permit, not the lane-1 peer's five
    assert consumer._shed_sent["lane-0-peer"][1] == 1 and consumer._shed_sent["lane-1-peer"][1] == 0


async def test_a_handed_back_entry_waiting_on_a_lease_keeps_the_age_it_first_had() -> None:
    """A lease wait parks the entry after its dispatch tracking ended (the index gate was held), and a handed-back entry's
    stream id is its republish time: the age comes from the time it first queued, carried in its payload."""
    consumer = _consumer()
    consumer.redis.xinfo_groups.return_value = []
    now_ms = int(time.time() * 1000)
    consumer._wait_for_record_lease("rec-1", "record-events", f"{now_ms}-0", {"_first_enqueued_ms": now_ms - 500_000})
    await consumer._IndexingRedisStreamsConsumer__refresh_queue_age()
    assert 495 <= consumer.queue_age()["oldest_not_started_s"] <= 520
