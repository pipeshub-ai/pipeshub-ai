"""StreamRetention: trims only behind every consumer group (KVM-01)."""
import logging
from collections.abc import AsyncIterator
from typing import Never

import fakeredis
import pytest

from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.redis_streams.producer import RedisStreamsProducer
from app.services.messaging.redis_streams.retention import StreamRetention, _id_key
from app.services.redis.lease_outcome import LeaseOutcome
from tests.support.log_capture import logged_line

S = "record-events.0"
log = logging.getLogger("retention-test")
UNREAD = "has no consumers and has read nothing"


class Lease:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    async def try_acquire(self) -> bool:
        return self.ok


class _Replay:
    """A pipeline that runs each queued command through the client object's own methods, in order."""

    def __init__(self, client) -> None:
        self._client, self._calls = client, []

    def __getattr__(self, name: str) -> object:
        def queue(*a: object, **k: object) -> "_Replay":
            self._calls.append((name, a, k))
            return self

        return queue

    async def execute(self, raise_on_error: bool = True) -> list:
        out = []
        for name, a, k in self._calls:
            try:
                out.append(await getattr(self._client, name)(*a, **k))
            except Exception as e:
                if raise_on_error:
                    raise
                out.append(e)
        return out


class Hooked:
    """A client whose pipeline goes through its own methods, so a test can patch or interpose any command a pass sends."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.log: list[tuple[str, tuple, dict]] = []

    def pipeline(self, transaction: bool = False) -> _Replay:
        return _Replay(self)

    def __getattr__(self, name: str) -> object:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        async def recorded(*a: object, **k: object) -> object:
            self.log.append((name, a, k))
            return await target(*a, **k)

        return recorded


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


async def fill(r, n: int) -> list[str]:
    pipe = r.pipeline()
    for i in range(n):
        pipe.xadd(S, {"value": str(i)})
    return await pipe.execute()


async def test_t1_backlog_is_never_trimmed_by_producer(redis) -> None:
    # No maxlen on write, and no group delivered anything: 600k never shrinks.
    config = RedisStreamsConfig()
    producer = RedisStreamsProducer(log, config)
    assert producer._xadd_trim(S) == {}
    await fill(redis, 3000)
    await redis.xgroup_create(S, "g", id="0")
    retention = StreamRetention(redis, log, Lease())
    assert not any((await retention.trim_once([S])).values())
    assert await redis.xlen(S) == 3000


async def test_t2_acked_entries_are_trimmed(redis) -> None:
    # ~ trimming drops whole radix nodes (100 entries), so use a stream larger than a node.
    ids = await fill(redis, 400)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=300)
    for i in ids[:250]:
        await redis.xack(S, "g", i)
    r = StreamRetention(redis, log, Lease())
    assert await r.safe_id(S) == ids[250]
    assert (await r.trim_once([S]))[S] > 0
    remaining = [i for i, _ in await redis.xrange(S)]
    # Stream ids compare numerically (ms, seq), not as strings.
    assert _id_key(remaining[0]) <= _id_key(ids[250]) and ids[250] in remaining and ids[399] in remaining
    assert len(remaining) < 400


async def test_t3_slowest_group_bounds_trimming(redis) -> None:
    ids = await fill(redis, 10)
    await redis.xgroup_create(S, "fast", id="0")
    await redis.xgroup_create(S, "slow", id="0")
    await redis.xreadgroup("fast", "c", {S: ">"}, count=10)
    await redis.xreadgroup("slow", "c", {S: ">"}, count=3)
    for i in ids[:3]:
        await redis.xack(S, "slow", i)
    for i in ids:
        await redis.xack(S, "fast", i)
    # slow has acked 0..2 and nothing pending: floor is its last-delivered (entry 2)
    assert await StreamRetention(redis, log, Lease()).safe_id(S) == ids[2]


async def test_t4_pending_of_crashed_consumer_is_kept(redis) -> None:
    ids = await fill(redis, 10)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "dead", {S: ">"}, count=2)  # never acked
    await redis.xreadgroup("g", "live", {S: ">"}, count=8)
    for i in ids[2:]:
        await redis.xack(S, "g", i)
    r = StreamRetention(redis, log, Lease())
    assert await r.safe_id(S) == ids[0]
    await r.trim_once([S])
    assert await redis.xlen(S) == 10
    await redis.xclaim(S, "g", "live", 0, ids[:2])
    for i in ids[:2]:
        await redis.xack(S, "g", i)
    assert await r.safe_id(S) == ids[9]


async def test_t5_no_group_stream_is_only_capped_and_alerts(redis, caplog) -> None:
    await fill(redis, 5)
    r = StreamRetention(redis, log, Lease(), alert_length=3)
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
    # Under the cap nothing goes; the alert still names the long stream.
    assert await redis.xlen(S) == 5
    assert "holds 5 entries" in caplog.text


async def test_stream_without_a_group_is_capped_by_length(redis) -> None:
    await fill(redis, 300)
    # fakeredis trims exactly; a real approximate trim removes whole nodes at or below the cap
    await StreamRetention(redis, log, Lease(), no_group_maxlen=100).trim_once([S])
    assert 100 <= await redis.xlen(S) < 300


async def test_unread_group_without_consumers_is_capped_by_length(redis, caplog) -> None:
    # A group made only to measure another pool's backlog must not lift the cap.
    await fill(redis, 300)
    await redis.xgroup_create(S, "judged", id="0")
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), no_group_maxlen=100, monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        assert 100 <= await redis.xlen(S) < 300  # the cap does not wait for the warning's grace
        assert UNREAD not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    assert "capped at 100 entries" in caplog.text and "holds back trimming" not in caplog.text


async def test_an_unread_group_whose_consumer_joins_before_the_next_pass_is_not_reported(redis, caplog) -> None:
    """A starting consumer makes its groups before it reads them, so a pass in between finds them without a consumer."""
    await fill(redis, 5)
    await redis.xgroup_create(S, "g", id="0")
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        await redis.xreadgroup("g", "c", {S: ">"}, count=1)
        now[0] += 60.0
        await r.trim_once([S])
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]


async def test_passes_a_second_apart_do_not_report_an_unread_group_before_the_grace(redis, caplog) -> None:
    await fill(redis, 5)
    await redis.xgroup_create(S, "g", id="0")
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await r.trim_once([S])
            now[0] += 1.0
        assert UNREAD not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    logged_line(caplog.records, logging.WARNING, "Consumer group g", S, UNREAD)


async def test_group_that_has_read_is_not_capped_by_length(redis) -> None:
    ids = await fill(redis, 300)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=1)
    await redis.xack(S, "g", ids[0])
    await StreamRetention(redis, log, Lease(), no_group_maxlen=100).trim_once([S])
    assert ids[1] in [e[0] for e in await redis.xrange(S)]


async def test_trim_once_stops_at_the_slowest_group(redis) -> None:
    """trim_once must use the lowest floor of all groups, not the highest."""
    ids = await fill(redis, 400)
    await redis.xgroup_create(S, "fast", id="0")
    await redis.xgroup_create(S, "slow", id="0")
    await redis.xreadgroup("fast", "c", {S: ">"}, count=400)
    for i in ids:
        await redis.xack(S, "fast", i)
    await redis.xreadgroup("slow", "c", {S: ">"}, count=1)
    await redis.xack(S, "slow", ids[0])
    await StreamRetention(redis, log, Lease()).trim_once([S])
    remaining = [e[0] for e in await redis.xrange(S)]
    # the slow group has only read entry 0: everything after it must stay, even though "fast" read it all
    assert ids[1] in remaining and ids[399] in remaining


async def test_t6_only_the_lease_holder_trims(redis) -> None:
    # Three replicas share one Redis; the real leader lock admits exactly one.
    # fakeredis[lua] runs the lock's Lua; each lock gets the shared client.
    locks = []
    for n in range(3):
        lock = VectorMembershipBackfillLeaderLock(log, RedisStreamsConfig(), f"r{n}", key="k")
        lock._redis = redis
        locks.append(lock)
    assert [await lock.try_acquire() for lock in locks] == [True, False, False]
    ids = await fill(redis, 4)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=4)
    for i in ids:
        await redis.xack(S, "g", i)
    assert await StreamRetention(redis, log, Lease(False)).trim_once([S]) == {}
    assert await redis.xlen(S) == 4


async def test_t7_cluster_safe_single_key_commands(redis) -> None:
    # Each stream is touched only via single-key commands, so hash tags/slots are unaffected.
    await fill(redis, 2)
    await redis.xgroup_create(S, "g", id="0")
    assert not any((await StreamRetention(redis, log, Lease()).trim_once([S, "missing-stream"])).values())


async def test_t8_maxlen_mode_keeps_legacy_cap(caplog) -> None:
    config = RedisStreamsConfig(retention_mode="maxlen", max_len=7)
    producer = RedisStreamsProducer(log, config)
    assert producer._xadd_trim(S) == {"maxlen": 7, "approximate": True}


async def test_every_produced_topic_is_in_the_trimmer_list(monkeypatch) -> None:
    import re
    from pathlib import Path

    from app.services.messaging.config import Topic
    from app.services.messaging.redis_streams.retention import retained_streams

    monkeypatch.setenv("FAIR_SCHEDULING_LANE_COUNT", "4")
    streams = set(retained_streams())
    node_types = Path(__file__).parents[5] / "nodejs/apps/src/libs/types/messaging.types.ts"
    enum_body = re.search(r"enum BrokerTopic \{(.*?)\}", node_types.read_text(), re.S).group(1)
    produced = set(re.findall(r"'([a-z-]+)'", enum_body)) | {t.value for t in Topic}
    for topic in produced - {"health-check"}:  # capped on write, never consumed
        assert topic in streams or any(s.startswith(f"{topic}.") for s in streams), topic
    assert {f"record-events.{i}" for i in range(4)} <= streams


def test_every_pipeline_stage_stream_is_in_the_trimmer_list() -> None:
    from app.modules.pipeline.registry import STAGE_NAMES
    from app.modules.pipeline.runtime import build_stage_registry
    from app.services.messaging.redis_streams.retention import retained_streams

    registry = build_stage_registry()
    assert registry.names() == STAGE_NAMES  # a stage added to the runtime is added to the trimmer's list
    produced = {registry.topic_for(name) for name in registry.names()}
    assert {"pipeline.classify", "pipeline.entities"} <= produced
    assert produced <= set(retained_streams())


def test_an_added_pipeline_stages_stream_is_trimmed_too(monkeypatch) -> None:
    from types import SimpleNamespace

    import app.edition_services as edition_services
    from app.services.messaging.redis_streams.retention import retained_streams

    monkeypatch.setattr(edition_services, "extra_pipeline_stages", lambda: ())
    before = set(retained_streams())
    added = SimpleNamespace(stage=SimpleNamespace(name="added"))
    monkeypatch.setattr(edition_services, "extra_pipeline_stages", lambda: (added,))
    assert set(retained_streams()) - before == {"pipeline.added"}


def test_the_editions_own_streams_are_trimmed_too(monkeypatch) -> None:
    import app.edition_services as edition_services
    from app.services.messaging.redis_streams.retention import retained_streams

    monkeypatch.setattr(edition_services, "extra_retained_streams", lambda: ())
    before = set(retained_streams())
    monkeypatch.setattr(edition_services, "extra_retained_streams", lambda: ("edition-events",))
    assert set(retained_streams()) - before == {"edition-events"}


async def test_group_without_consumers_is_named_in_a_warning(redis, caplog) -> None:
    await fill(redis, 3)
    await redis.xgroup_create(S, "abandoned", id="0")
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        now[0] += 60.0
        await r.trim_once([S])
    assert "abandoned" in caplog.text and S in caplog.text
    assert "abandoned" in {g["name"] for g in await redis.xinfo_groups(S)}  # never deleted


async def test_stalled_group_is_named_when_stream_is_over_alert_length(redis, caplog) -> None:
    await fill(redis, 5)
    await redis.xgroup_create(S, "slow", id="0")
    await redis.xreadgroup("slow", "c", {S: ">"}, count=1)
    with caplog.at_level(logging.WARNING):
        await StreamRetention(redis, log, Lease(), alert_length=2).trim_once([S])
    assert "slow" in caplog.text and "stalled" in caplog.text


async def test_old_redis_without_minid_logs_once_and_keeps_running(redis, caplog) -> None:
    from redis.exceptions import ResponseError

    ids = await fill(redis, 5)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=5)
    for i in ids:
        await redis.xack(S, "g", i)

    calls = []

    async def old_xtrim(*a, **k) -> Never:
        calls.append(1)
        raise ResponseError("syntax error")

    hooked = Hooked(redis)
    hooked.execute_command = old_xtrim
    r = StreamRetention(hooked, log, Lease())
    with caplog.at_level(logging.ERROR):
        assert await r.trim_once([S]) == {S: 0}
        await r.trim_once([S])
    assert len(calls) == 2  # the first call with LIMIT, then once without it; nothing after the latch
    assert caplog.text.count("Redis 6.2") == 1


async def test_loop_logs_failures_instead_of_swallowing_them(redis, caplog) -> None:
    import asyncio

    from app.services.messaging.redis_streams.retention import run_retention_loop

    class Boom:
        async def try_acquire(self) -> bool:
            raise RuntimeError("redis down")

    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(run_retention_loop(StreamRetention(redis, log, Boom()), [S], interval=0.01))
        await asyncio.sleep(0.1)
        task.cancel()
    assert caplog.text.count("redis down") == 1  # rate limited


async def _acked_stream(redis, n: int = 5) -> None:
    ids = await fill(redis, n)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=n)
    for i in ids:
        await redis.xack(S, "g", i)


async def test_transient_trim_error_does_not_disable_trimming(redis, caplog) -> None:
    from redis.exceptions import ReadOnlyError

    await _acked_stream(redis)
    real, calls = redis.execute_command, []

    async def flaky(*a, **k) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise ReadOnlyError("READONLY You can't write against a read only replica.")
        return await real(*a, **k)

    hooked = Hooked(redis)
    hooked.execute_command = flaky
    r = StreamRetention(hooked, log, Lease())
    with caplog.at_level(logging.WARNING):
        assert await r.trim_once([S]) == {}
        assert "Redis 6.2" not in caplog.text
        await r.trim_once([S])
    assert len(calls) == 2  # retried on the next pass


async def test_caught_up_group_is_not_called_stalled(redis, caplog) -> None:
    await _acked_stream(redis, 5)
    await redis.xgroup_create(S, "slow", id="0")
    await redis.xreadgroup("slow", "c2", {S: ">"}, count=1)
    r = StreamRetention(redis, log, Lease(), alert_length=2)
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
    assert "Consumer group slow" in caplog.text and "Consumer group g " not in caplog.text


async def test_missing_stream_is_a_debug_log(redis, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        await StreamRetention(redis, log, Lease()).trim_once(["not-created-yet"])
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_external_stream_without_a_reader_loses_entries_past_its_age(redis) -> None:
    for ms in (1_000, 2_000, 9_000, 10_000):
        await redis.xadd(S, {"v": str(ms)}, id=f"{ms}-0")
    r = StreamRetention(redis, log, Lease(), clock=lambda: 10.0)
    await r.trim_once([S], {S: 5_000})
    assert [e[0] for e in await redis.xrange(S)] == ["9000-0", "10000-0"]
    assert (await r.trim_once([S], {S: 5_000}))[S] == 0


async def test_age_limit_never_passes_a_reading_group(redis) -> None:
    for ms in (1_000, 2_000, 9_000):
        await redis.xadd(S, {"v": str(ms)}, id=f"{ms}-0")
    await redis.xgroup_create(S, "collector", id="0")
    await redis.xreadgroup("collector", "c", {S: ">"}, count=1)  # 1000-0 pending
    await StreamRetention(redis, log, Lease(), clock=lambda: 10.0).trim_once([S], {S: 5_000})
    assert await redis.xlen(S) == 3


async def test_stream_without_an_age_limit_keeps_old_entries(redis) -> None:
    for ms in (1_000, 2_000):
        await redis.xadd(S, {"v": str(ms)}, id=f"{ms}-0")
    await StreamRetention(redis, log, Lease(), clock=lambda: 10.0).trim_once([S], {"other": 1})
    assert await redis.xlen(S) == 2


def test_external_streams_come_from_the_edition(monkeypatch) -> None:
    import app.edition_services as edition_services
    from app.services.messaging.redis_streams.retention import external_streams

    monkeypatch.setattr(edition_services, "external_stream_max_age_ms", lambda settings=None: {"audit.0": 60_000})
    assert external_streams() == {"audit.0": 60_000}


async def test_stream_ages_follow_the_stored_settings_and_survive_a_failed_read(monkeypatch) -> None:
    import app.edition_services as edition_services
    from app.services.messaging.redis_streams.retention import ExternalStreamAges

    monkeypatch.setattr(edition_services, "external_stream_max_age_ms",
                        lambda settings=None: {} if settings is None else {"audit.0": settings.extra["auditMs"]})
    stored: dict = {"dataRetention": {"auditMs": 1_000}}

    class Config:
        async def get_config(self, *_a, **_k) -> dict:
            if stored is None:
                raise RuntimeError("kv down")
            return stored

    async def settings_config() -> Config:
        return Config()

    ages = ExternalStreamAges(settings_config)
    assert await ages() == {"audit.0": 1_000}
    stored = {"dataRetention": {"auditMs": 2_000}}
    assert await ages() == {"audit.0": 2_000}
    stored = None
    assert await ages() == {"audit.0": 2_000}


async def test_loop_reads_a_callable_age_limit_before_every_pass(redis) -> None:
    import asyncio

    from app.services.messaging.redis_streams.retention import run_retention_loop

    seen: list[object] = []

    class Spy(StreamRetention):
        async def trim_once(self, streams, max_age_ms=None):  # noqa: ANN202
            seen.append(max_age_ms)
            return {}

    calls = iter(range(100))

    async def ages() -> dict[str, int]:
        return {S: next(calls)}

    task = asyncio.create_task(run_retention_loop(Spy(redis, log, Lease()), [S], interval=0.01, max_age_ms=ages))
    await asyncio.sleep(0.05)
    task.cancel()
    assert seen[:2] == [{S: 0}, {S: 1}]


class OutcomeLease:
    """A lease that reports how the try went, as the real leader lock does."""

    def __init__(self, outcome: LeaseOutcome) -> None:
        self.outcome = outcome

    async def acquire(self) -> LeaseOutcome:
        return self.outcome

    async def try_acquire(self) -> bool:
        return self.outcome is LeaseOutcome.HELD


async def _acked_backlog(r, total: int, pending: int) -> list[str]:
    ids = await fill(r, total)
    await r.xgroup_create(S, "g", id="0")
    await r.xreadgroup("g", "c", {S: ">"}, count=total)
    for i in ids[: total - pending]:
        await r.xack(S, "g", i)
    return ids


async def test_a_lease_refused_at_the_memory_cap_still_trims_behind_the_consumers(redis, caplog) -> None:
    ids = await _acked_backlog(redis, 400, pending=5)
    r = StreamRetention(redis, log, OutcomeLease(LeaseOutcome.MEMORY_CAPPED))
    with caplog.at_level(logging.WARNING):
        trimmed = await r.trim_once([S])
        await r.trim_once([S])
    assert trimmed[S] > 0
    kept = [i for i, _ in await redis.xrange(S)]
    assert all(i in kept for i in ids[-5:])  # the pending ones
    logged_line(caplog.records, logging.WARNING, "memory limit")  # exactly one over the two passes


async def test_a_lease_held_by_someone_else_trims_nothing(redis) -> None:
    await _acked_backlog(redis, 400, pending=0)
    assert await StreamRetention(redis, log, OutcomeLease(LeaseOutcome.NOT_HELD)).trim_once([S]) == {}
    assert await redis.xlen(S) == 400


async def test_a_held_lease_trims_without_the_cap_warning(redis, caplog) -> None:
    await _acked_backlog(redis, 400, pending=0)
    with caplog.at_level(logging.WARNING):
        assert (await StreamRetention(redis, log, OutcomeLease(LeaseOutcome.HELD)).trim_once([S]))[S] > 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


class _Adversary(Hooked):
    """Wraps the client so a consumer acts (reads, acks) right before each of the pass's own reads and trims,
    and checks at every trim that nothing a group still needs (pending or unread) was removed by it."""

    def __init__(self, inner, rnd) -> None:
        super().__init__(inner)
        self._rnd, self.violations, self.trims = rnd, [], 0

    async def _consumer_acts(self) -> None:
        await self._inner.xreadgroup("g", f"c{self._rnd.randint(0, 2)}", {S: ">"}, count=self._rnd.randint(1, 40))
        pel = await self._inner.xpending_range(S, "g", "-", "+", 1000)
        ack_all = self._rnd.random() < 0.5  # an empty pending list is the case where only the read order protects a pass
        for e in pel:
            if ack_all or self._rnd.random() < 0.5:
                await self._inner.xack(S, "g", e["message_id"])

    async def xinfo_groups(self, *a, **k) -> object:
        await self._consumer_acts()
        return await self._inner.xinfo_groups(*a, **k)

    async def xpending(self, *a, **k) -> object:
        await self._consumer_acts()
        return await self._inner.xpending(*a, **k)

    async def _trim(self, method: str, stream: str, a: tuple, k: dict) -> object:
        """A consumer acts, then everything group ``g`` still needs (pending, or not yet delivered) is noted; after the
        trim every one of those entries must still be there."""
        await self._consumer_acts()
        self.trims += 1
        (group,) = await self._inner.xinfo_groups(stream)
        needed = {e["message_id"] for e in await self._inner.xpending_range(stream, "g", "-", "+", 1000)}
        needed |= {i for i, _ in await self._inner.xrange(stream, min=f"({group['last-delivered-id']}")}
        out = await getattr(self._inner, method)(*a, **k)
        gone = needed - {i for i, _ in await self._inner.xrange(stream)}
        if gone:
            self.violations.append(sorted(gone, key=_id_key)[:3])
        return out

    async def xtrim(self, name, *a, **k) -> object:
        return await self._trim("xtrim", name, (name, *a), k)

    async def execute_command(self, *a, **k) -> object:
        if a[0] != "EVAL":
            return await self._inner.execute_command(*a, **k)
        return await self._trim("execute_command", a[3], a, k)


async def test_unleased_passes_never_trim_above_what_a_consumer_acting_mid_pass_needs(redis) -> None:
    """Consumers act between a pass's reads and its trim: the trim decides from the state at the instant it runs."""
    import asyncio
    import random

    total_trims = 0
    for seed in range(25):
        await redis.flushall()
        await fill(redis, 400)
        await redis.xgroup_create(S, "g", id="0")
        spy = _Adversary(redis, random.Random(seed))
        passes = [StreamRetention(spy, log, OutcomeLease(LeaseOutcome.MEMORY_CAPPED)) for _ in range(3)]
        for _ in range(4):
            await asyncio.gather(*(p.trim_once([S]) for p in passes))
        assert not spy.violations, f"seed {seed}: {spy.violations[:3]}"
        total_trims += spy.trims
    assert total_trims > 50  # the oracle really ran


class AcquireReturnsBool:
    """A lease whose acquire() answers a bool, not an outcome: never taken as permission to trim."""

    async def acquire(self) -> bool:
        return False

    async def try_acquire(self) -> bool:
        return False


async def test_a_lease_that_does_not_answer_with_an_outcome_trims_nothing(redis) -> None:
    await _acked_backlog(redis, 400, pending=0)
    assert await StreamRetention(redis, log, AcquireReturnsBool()).trim_once([S]) == {}  # type: ignore[arg-type]
    assert await redis.xlen(S) == 400


# A consumer joining, or a group created, between the pass's reads and its trim must not lose entries it still needs
# (the decision to trim and the trim are one step).
async def _backlog_of(r, total: int) -> list[str]:
    ids = await fill(r, total)
    await r.xgroup_create(S, "g", id="0")
    await r.xreadgroup("g", "c", {S: ">"}, count=total)
    await r.xack(S, "g", *ids)
    return ids


class _Before(Hooked):
    """Runs ``act`` once, right before the first trim of the pass (the pass has read the groups by then)."""

    def __init__(self, inner, act) -> None:
        super().__init__(inner)
        self._act, self.acted = act, False

    async def _go(self, method: str, a: tuple, k: dict) -> object:
        if not self.acted:
            self.acted = True
            await self._act(self._inner)
        return await getattr(self._inner, method)(*a, **k)

    async def xtrim(self, *a, **k) -> object:
        return await self._go("xtrim", a, k)

    async def execute_command(self, *a, **k) -> object:
        if a[0] != "EVAL":
            return await self._inner.execute_command(*a, **k)
        return await self._go("execute_command", a, k)


async def test_a_group_created_after_the_reads_and_before_the_trim_keeps_everything_it_has_not_read(redis) -> None:
    await _backlog_of(redis, 3000)

    async def create(r) -> None:
        await r.xgroup_create(S, "late", id="0")

    await StreamRetention(_Before(redis, create), log, Lease()).trim_once([S])
    assert await redis.xlen(S) == 3000  # the new group has read nothing: nothing may go


async def test_a_consumer_joining_an_uncovered_stream_after_the_reads_keeps_what_it_was_given(redis) -> None:
    await fill(redis, 3000)
    await redis.xgroup_create(S, "g", id="0")  # no consumer yet: the stream is capped by length when the pass reads it

    async def join(r) -> None:
        await r.xreadgroup("g", "c", {S: ">"}, count=300)

    await StreamRetention(_Before(redis, join), log, Lease(), no_group_maxlen=100).trim_once([S])
    pending = [e["message_id"] for e in await redis.xpending_range(S, "g", "-", "+", 1000)]
    present = {i for i, _ in await redis.xrange(S)}
    assert len(pending) == 300 and set(pending) <= present


async def test_ids_are_compared_by_number_not_as_text(redis) -> None:
    """``9-0`` is before ``300-0``, though as text it is after: the lowest floor of two groups is the number-wise one."""
    for i in range(1, 401):
        await redis.xadd(S, {"v": str(i)}, id=f"{i}-0")
    await redis.xgroup_create(S, "behind", id="9-0")
    await redis.xgroup_create(S, "ahead", id="300-0")
    await StreamRetention(redis, log, Lease()).trim_once([S])
    assert await redis.xlen(S) == 400  # the group at 9-0 still needs everything from there


async def test_a_pending_entry_before_the_last_delivered_id_is_the_floor(redis) -> None:
    for i in range(1, 401):
        await redis.xadd(S, {"v": str(i)}, id=f"{i}-0")
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "c", {S: ">"}, count=399)  # 1-0 .. 399-0 delivered
    await redis.xack(S, "g", *[f"{i}-0" for i in range(1, 400) if i != 8])  # 8-0 stays pending
    await StreamRetention(redis, log, Lease()).trim_once([S])
    assert await redis.xlen(S) == 400  # 8-0 is pending: nothing from it up may go


async def test_a_group_with_no_consumer_but_a_cursor_past_the_start_still_holds_back_what_it_has_not_read(redis) -> None:
    """Unread means no consumer AND nothing delivered: a group made in the middle of the stream, or one whose consumer was
    deleted, has a cursor, and the entries after it are its to read."""
    ids = await fill(redis, 3000)
    await redis.xgroup_create(S, "made-in-the-middle", id=ids[1000])
    await StreamRetention(redis, log, Lease(), no_group_maxlen=100).trim_once([S])
    assert set(ids[1001:]) <= {i for i, _ in await redis.xrange(S)}


async def test_a_group_whose_consumer_was_deleted_still_holds_back_what_it_has_not_read(redis) -> None:
    ids = await fill(redis, 3000)
    await redis.xgroup_create(S, "g", id="0")
    await redis.xreadgroup("g", "gone", {S: ">"}, count=1000)
    await redis.xgroup_delconsumer(S, "g", "gone")  # its pending entries go with it; 2,000 are still unread
    await StreamRetention(redis, log, Lease(), no_group_maxlen=100).trim_once([S])
    assert set(ids[1000:]) <= {i for i, _ in await redis.xrange(S)}


NO_CONSUMERS = "has no consumers; it holds back trimming"


async def _group_left_by_its_consumer(r) -> None:
    """A group that has read, whose only consumer is gone: what a consumer that stops (it deletes itself) leaves."""
    ids = await fill(r, 5)
    await r.xgroup_create(S, "g", id="0")
    await r.xreadgroup("g", "c", {S: ">"}, count=2)
    await r.xack(S, "g", *ids[:2])
    await r.xgroup_delconsumer(S, "g", "c")


async def test_a_group_found_empty_on_one_pass_only_is_not_reported(redis, caplog) -> None:
    """A stop, a restart or an idle removal between two passes empties a group for a moment: that is not a warning."""
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        await redis.xreadgroup("g", "c", {S: ">"}, count=1)  # the consumer reads again before the next pass
        now[0] += 60.0
        await r.trim_once([S])
    assert NO_CONSUMERS not in caplog.text


async def test_a_group_still_empty_on_the_next_pass_is_reported(redis, caplog) -> None:
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        assert NO_CONSUMERS not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    assert f"Consumer group g on stream {S} {NO_CONSUMERS}" in caplog.text


async def test_passes_a_second_apart_do_not_report_an_empty_group_before_the_grace(redis, caplog) -> None:
    """A pass that ended on its budget is followed by the next after a second: two such passes are not two minutes."""
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await r.trim_once([S])
            now[0] += 1.0
        assert NO_CONSUMERS not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    assert NO_CONSUMERS in caplog.text


async def test_an_empty_group_seen_before_a_consumer_came_back_starts_over(redis, caplog) -> None:
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    r = StreamRetention(redis, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])  # empty
        await redis.xreadgroup("g", "c", {S: ">"}, count=1)
        now[0] += 60.0
        await r.trim_once([S])  # a consumer again
        await redis.xgroup_delconsumer(S, "g", "c")
        now[0] += 60.0
        await r.trim_once([S])  # empty again: the first pass of a new spell
    assert NO_CONSUMERS not in caplog.text


async def test_a_pass_without_the_lease_forgets_the_empty_groups_seen_before_it(redis, caplog) -> None:
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    lease = Lease()
    r = StreamRetention(redis, log, lease, monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        lease.ok = False
        now[0] += 600.0
        assert await r.trim_once([S]) == {}  # another replica leads: this one reads nothing
        lease.ok = True
        now[0] += 600.0
        await r.trim_once([S])  # leading again: its first look at the group
        assert NO_CONSUMERS not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    assert NO_CONSUMERS in caplog.text


@pytest.mark.parametrize("fails", ["lease", "reads"])
async def test_a_pass_that_raises_forgets_the_empty_groups_seen_before_it(redis, caplog, monkeypatch, fails) -> None:
    await _group_left_by_its_consumer(redis)
    now = [0.0]
    client, lease = Hooked(redis), Lease()
    r = StreamRetention(client, log, lease, monotonic=lambda: now[0])

    def down(*_a, **_k) -> Never:
        raise ConnectionError("redis down")

    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])
        now[0] += 60.0
        with monkeypatch.context() as m:
            m.setattr(*((lease, "try_acquire") if fails == "lease" else (client, "pipeline")), down)
            with pytest.raises(ConnectionError):
                await r.trim_once([S])
        now[0] += 60.0
        await r.trim_once([S])  # the first look at the group since the failed pass
        assert NO_CONSUMERS not in caplog.text
        now[0] += 60.0
        await r.trim_once([S])
    assert NO_CONSUMERS in caplog.text


async def test_the_time_a_pass_spends_trimming_does_not_count_towards_the_grace(redis, caplog) -> None:
    """The grace is between two reads of the group; the audit runs after the trims, which may take long."""
    await _group_left_by_its_consumer(redis)
    now, trim_seconds = [0.0], [0.0]

    async def slow_trim(*a, **k) -> object:
        now[0] += trim_seconds[0]
        return await redis.execute_command(*a, **k)

    client = Hooked(redis)
    client.execute_command = slow_trim
    r = StreamRetention(client, log, Lease(), monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        await r.trim_once([S])  # read at 0
        now[0] += 1.0
        trim_seconds[0] = 100.0
        await r.trim_once([S])  # read at 1, audited at 101
        assert now[0] == 101.0 and NO_CONSUMERS not in caplog.text
        await r.trim_once([S])  # read at 101
    assert NO_CONSUMERS in caplog.text


async def test_a_group_that_never_read_is_reported_at_once_beside_one_that_reads(redis, caplog) -> None:
    """The grace is for a consumer that stopped; a group nobody ever joined holds back trimming from the first pass."""
    await fill(redis, 5)
    await redis.xgroup_create(S, "reads", id="0")
    await redis.xreadgroup("reads", "c", {S: ">"}, count=2)
    await redis.xgroup_create(S, "never", id="0")
    with caplog.at_level(logging.WARNING):
        await StreamRetention(redis, log, Lease(), monotonic=lambda: 0.0).trim_once([S])
    assert f"Consumer group never on stream {S} {NO_CONSUMERS}" in caplog.text
    assert "Consumer group reads" not in caplog.text
