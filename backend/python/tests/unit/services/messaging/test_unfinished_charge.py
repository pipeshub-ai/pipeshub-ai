"""A crash is charged to a record by the company it kept when the process died.

A kill of the process that ran six records at once says little about each of them, so it charges each a share instead
of a whole attempt: a host that dies under load no longer convicts every record in flight after two kills, while a
record that was alone (or that keeps being running when the process dies) is still given up on after two, or five,
kills. The company is the number of records the dying process was running (its epoch's set in Redis), read by the
process that meets the attempt, not the number running when the record started. Built on the same fake Redis as
``test_unfinished_attempts.py``.
"""
from __future__ import annotations

import asyncio
import logging
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.distributed.interface import (
    ATTEMPT_UNIT,
    FIRST_CHARGE_FLOOR,
    LATER_CHARGE_FLOOR,
    attempt_charge,
)
from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.fail_safe_retry_tracker import FailSafeRetryTracker
from app.services.messaging.retry_manager import RetryManager
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line
from tests.unit.services.messaging.test_indexing_consumer_delivery import (
    InMemoryRetryTracker,
)
from tests.unit.services.messaging.test_unfinished_attempts import (
    Indexer,
    Sink,
    _consumer,
    _fields,
    _kafka_consumer,
    _run,
)

pytest.importorskip("fakeredis.aioredis")
from typing import TYPE_CHECKING

from fakeredis.aioredis import FakeRedis

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LOGGER = logging.getLogger("test-unfinished-charge")
LIMIT = concurrency.UNFINISHED_LIMIT


@pytest.fixture
def tracker() -> RetryManager:
    return RetryManager(LOGGER, redis_client=FakeRedis())


async def _die_running(tracker: RetryManager, records: list[str], epoch: str) -> None:
    """A process (*epoch*) that is running *records* when it is killed: each attempt started, none finished."""
    for record in records:
        await tracker.start_charged_attempt(record, epoch)


async def _crashes_survived(tracker: RetryManager, record_id: str, company: int) -> int:
    """Kill the process, with *company* records running, until the record is given up on; how many kills it ran through."""
    survived = 0
    while True:
        epoch = f"p{survived}"
        others = [f"{record_id}-{epoch}-other{i}" for i in range(company - 1)]
        score_before = await tracker.start_charged_attempt(record_id, epoch)
        if score_before >= LIMIT:
            return survived
        await _die_running(tracker, others, epoch)
        survived += 1
        assert survived < 50, "a record that keeps crashing the process must be given up on"


class TestCharge:
    def test_the_table(self) -> None:
        first = [attempt_charge(others, first=True) for others in (0, 1, 2, 3, 4, 5, 20)]
        later = [attempt_charge(others, first=False) for others in (0, 1, 2, 3, 4, 5, 20)]
        assert first == [6000, 3000, 2000, 1500, 1200, 1200, 1200]
        assert later == [6000, 3000, 3000, 3000, 3000, 3000, 3000]
        assert (ATTEMPT_UNIT, FIRST_CHARGE_FLOOR, LATER_CHARGE_FLOOR, LIMIT) == (6000, 1200, 3000, 12000)

    @pytest.mark.parametrize(("company", "survived"), [(1, 2), (2, 4), (3, 5), (4, 5), (6, 5), (30, 5)])
    async def test_a_record_that_keeps_crashing_the_process_is_given_up_on_after_at_most_five_kills(
        self, tracker, company: int, survived: int
    ) -> None:
        assert await _crashes_survived(tracker, "poison", company) == survived

    async def test_a_host_that_dies_under_load_does_not_convict_the_records_it_took_down(self, tracker) -> None:
        records = [f"r{i}" for i in range(6)]
        for crash in range(3):  # three kills of a process that was running all six
            await _die_running(tracker, records, f"p{crash}")
        scores = [await tracker.unfinished_score(r) for r in records]
        counts = [await tracker.unfinished_attempts(r) for r in records]
        assert all(0 < score < LIMIT for score in scores)
        assert counts == [3] * 6  # the whole-attempt rule would have given each up after two kills

    async def test_the_company_is_who_was_running_when_the_process_died_not_when_the_record_started(self, tracker) -> None:
        await tracker.start_charged_attempt("first", "p1")  # alone when it started
        for other in ("a", "b", "c", "d", "e"):
            await tracker.start_charged_attempt(other, "p1")  # the process then took on five more
        assert await tracker.unfinished_score("first") == FIRST_CHARGE_FLOOR

    async def test_records_that_finished_before_the_process_died_are_not_its_company(self, tracker) -> None:
        for record in ("r", "a", "b", "c", "d", "e"):
            await tracker.start_charged_attempt(record, "p1")
        for record in ("a", "b", "c", "d", "e"):
            await tracker.finish_charged_attempt(record, settled=False, epoch="p1")
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # alone at the crash

    async def test_an_attempt_the_process_lives_through_leaves_no_charge_and_no_company(self, tracker) -> None:
        await _die_running(tracker, ["r1"], "p0")
        before = await tracker.unfinished_score("r1")
        await tracker.start_charged_attempt("r1", "p1")
        await tracker.finish_charged_attempt("r1", settled=False, epoch="p1")
        assert await tracker.unfinished_score("r1") == before
        assert await tracker._client().hlen(tracker._build_key("p1", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)) == 0
        await tracker.finish_charged_attempt("r1", settled=True, epoch="p1")
        assert await tracker.unfinished_score("r1") == 0

    async def test_the_company_expires_like_the_count(self, tracker) -> None:
        await _die_running(tracker, ["r1"], "p0")
        for key in (tracker._entries_key("r1"), tracker._build_key("p0", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)):
            assert 0 < await tracker._client().ttl(key) <= tracker.ttl_seconds


class TestMixedFleet:
    async def test_a_count_an_image_without_epochs_left_scores_a_whole_attempt_each(self, tracker) -> None:
        await tracker.start_attempt("r1")
        await tracker.start_attempt("r1")
        assert await tracker.unfinished_score("r1") == 2 * ATTEMPT_UNIT

    async def test_epochs_an_older_image_left_when_it_settled_the_record_never_count(self, tracker) -> None:
        await _die_running(tracker, [f"x{i}" for i in range(5)] + ["r1"], "p0")
        await tracker.finish_attempt("r1", settled=True)  # what an image without epochs does: the count only
        assert await tracker.unfinished_score("r1") == 0
        assert await tracker.start_charged_attempt("r1", "p1") == 0
        assert await tracker.unfinished_score("r1") == ATTEMPT_UNIT  # alone in p1: the stale entry is gone

    async def test_an_attempt_an_older_image_started_counts_beside_the_epochs(self, tracker) -> None:
        await tracker.start_attempt("r1")  # an older image: one unfinished attempt, no epoch
        assert await tracker.start_charged_attempt("r1", "p1") == ATTEMPT_UNIT
        assert await tracker.unfinished_score("r1") == ATTEMPT_UNIT + attempt_charge(0, first=True)

    async def test_a_poison_record_seen_by_both_images_is_still_bounded(self, tracker) -> None:
        for _ in range(2):
            await tracker.start_attempt("poison")  # two kills an older image counted
        assert await _crashes_survived(tracker, "poison", 6) == 0  # already at the limit


class TestRestartLoop:
    """V1: one consumer, killed over and over with its records still running, restarted each time.

    After a restart the entries a dead consumer held are redelivered first, so the recovered records start before the
    fresh ones. Whoever starts first is alone for a moment; the charge is by who was running when the process died.
    """

    @staticmethod
    async def _loop(slots: int, order: str, crashes: int = 20, parts: int = 83, seed: int = 7) -> dict[str, int]:
        tracker = RetryManager(LOGGER, redis_client=FakeRedis())
        rng = random.Random(seed)
        fresh = [f"part{i:03d}" for i in range(parts)]
        pending: list[str] = []
        survived: dict[str, int] = {}  # a given-up record: the kills it ran through
        kills: dict[str, int] = {}
        for crash in range(crashes):
            queue = pending + fresh if order == "recovered-first" else fresh + pending
            if order == "random":
                rng.shuffle(queue)
            running: list[str] = []
            suspect_running = False
            started: set[str] = set()
            for record in queue:
                if len(running) >= slots:
                    break
                score = await tracker.unfinished_score(record)
                suspect = 0 < score < LIMIT
                if suspect and suspect_running:
                    continue  # waits for the suspect lock without a permit: not charged
                before = await tracker.start_charged_attempt(record, f"p{crash}")
                started.add(record)
                if before >= LIMIT:
                    survived[record] = kills.get(record, 0)
                    await tracker.finish_charged_attempt(record, settled=True, epoch=f"p{crash}")
                    continue
                running.append(record)
                suspect_running = suspect_running or suspect
            for record in running:
                kills[record] = kills.get(record, 0) + 1
            fresh = [r for r in fresh if r not in started]
            pending = [r for r in pending if r not in started and r not in survived] + running
        return survived

    @pytest.mark.parametrize("slots", [2, 6])
    @pytest.mark.parametrize("order", ["recovered-first", "fresh-first", "random"])
    async def test_a_part_survives_at_least_four_kills_in_a_crash_loop(self, slots: int, order: str) -> None:
        survived = await self._loop(slots, order)
        assert all(kills >= 4 for kills in survived.values()), survived  # the whole-attempt rule gives up after two

    @pytest.mark.parametrize("slots", [2, 6])
    async def test_the_whole_attempt_rule_would_have_given_parts_up_after_two_kills(self, slots: int) -> None:
        """The control: with the company ignored (every crash charged as if alone) the same loop convicts after two."""
        original = attempt_charge
        try:
            import app.services.messaging.retry_manager as manager

            manager.attempt_charge = lambda others, *, first: ATTEMPT_UNIT  # type: ignore[assignment]
            survived = await self._loop(slots, "recovered-first")
        finally:
            manager.attempt_charge = original
        assert survived
        assert max(survived.values()) <= 2


class TestTrackerContract:
    async def test_a_tracker_that_does_not_weight_charges_a_whole_attempt_per_unfinished_one(self) -> None:
        class Plain(InMemoryRetryTracker):
            def __init__(self) -> None:
                super().__init__()
                self.n = 0

            async def unfinished_attempts(self, work_key: str) -> int:
                return self.n

            async def start_attempt(self, work_key: str) -> int:
                self.n += 1
                return self.n - 1

        plain = Plain()
        assert await plain.start_charged_attempt("k", "p0") == 0
        assert await plain.unfinished_score("k") == ATTEMPT_UNIT
        await plain.finish_charged_attempt("k", settled=False, epoch="p0")

    async def test_an_unreachable_store_never_gives_up_on_a_record(self) -> None:
        store = AsyncMock(spec=RetryManager)
        store.unfinished_score.side_effect = TimeoutError("down")
        store.start_charged_attempt.side_effect = TimeoutError("down")
        store.finish_charged_attempt.side_effect = TimeoutError("down")
        fail_safe = FailSafeRetryTracker(store, LOGGER, ttl_seconds=60)
        assert await fail_safe.unfinished_score("r1") == 0
        assert await fail_safe.start_charged_attempt("r1", "p0") == 0
        await fail_safe.finish_charged_attempt("r1", settled=False, epoch="p0")

    async def test_the_wrappers_turn_a_failure_into_unknown(self) -> None:
        host = SimpleNamespace(logger=LOGGER, _distributed_log_times={}, retry_manager=AsyncMock())
        host.retry_manager.unfinished_score.side_effect = TimeoutError("down")
        host.retry_manager.start_charged_attempt.side_effect = TimeoutError("down")
        assert await concurrency.unfinished_score(host, "k") == 0
        assert await concurrency.start_charged_attempt(host, "k") == 0

    def test_a_forked_process_is_another_epoch(self, monkeypatch) -> None:
        monkeypatch.setattr(concurrency._Epoch, "pid", None)  # restored with the test: no epoch leaks into the next one
        first = concurrency.process_epoch()
        assert concurrency.process_epoch() == first
        monkeypatch.setattr(concurrency.os, "getpid", lambda: -1)
        assert concurrency.process_epoch() != first


class TestRedisConsumer:
    async def test_a_record_the_process_died_under_in_company_runs_again(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        for crash in range(2):  # two kills of a six-record process
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is True

        assert indexer.seen == ["r1"]
        assert sink.abandoned == []

    async def test_a_record_that_keeps_being_running_when_the_process_dies_is_given_up_on(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        for crash in range(5):
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False

        assert indexer.seen == []
        assert [record for record, _ in sink.abandoned] == ["r1"]
        assert await tracker.unfinished_score("r1") == 0

    async def test_a_record_that_was_alone_for_two_kills_is_given_up_on_as_before(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        for crash in range(2):
            await _die_running(tracker, ["r1"], f"p{crash}")

        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False
        assert sink.abandoned == [("r1", 2)]

    async def test_the_records_running_together_are_one_company_and_leave_none_behind(self, tracker) -> None:
        indexer = Indexer(tracker)
        consumer = _consumer(tracker, Sink(), indexer)
        epoch = concurrency.process_epoch()

        await asyncio.gather(*(consumer._process_message_wrapper("t", f"{i}-0", _fields(f"f{i}")) for i in range(3)))

        assert await tracker._client().hlen(tracker._build_key(epoch, prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)) == 0
        assert [await tracker.unfinished_score(f"f{i}") for i in range(3)] == [0, 0, 0]


class TestKafkaConsumer:
    async def test_a_record_the_process_died_under_in_company_runs_again(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _kafka_consumer(tracker, sink, indexer)
        for crash in range(2):
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")

        assert await _run(consumer, "r1") is True

        assert indexer.seen == ["r1"]
        assert sink.abandoned == []

    async def test_a_record_that_keeps_being_running_when_the_process_dies_is_given_up_on(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _kafka_consumer(tracker, sink, indexer)
        for crash in range(5):
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")

        assert await _run(consumer, "r1") is False

        assert indexer.seen == []
        assert [record for record, _ in sink.abandoned] == ["r1"]


class TestCompanyOutlivesItsEntry:
    async def test_the_set_of_a_dead_process_lives_as_long_as_an_entry_that_names_it(self, tracker) -> None:
        """A record's hash is refreshed by every later attempt, so an older process's running set must be too, or the
        crash that process left is charged as if the record had been alone. The time is the key's own TTL, not a wait."""
        for record in ("r", "a", "b", "c", "d", "e"):
            await tracker.start_charged_attempt(record, "p1")  # p1 dies with six records running
        running = tracker._build_key("p1", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)
        await tracker._client().expire(running, 5)  # the day has almost passed for p1's own keys
        await tracker.start_charged_attempt("r", "p2")  # a later attempt of r refreshes its hash, and the sets it names
        assert await tracker._client().ttl(running) > 5
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR + attempt_charge(0, first=False)


class TestReviewPoints:
    async def test_the_epoch_after_an_unmatched_legacy_attempt_is_charged_at_the_later_floor(self, tracker) -> None:
        await tracker.start_attempt("r1")  # an image without epochs: one unfinished attempt, no entry
        for crash in range(2):
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")
        assert await tracker.unfinished_score("r1") == ATTEMPT_UNIT + 2 * LATER_CHARGE_FLOOR == LIMIT

    async def test_epochs_are_ordered_by_the_records_own_sequence_not_by_a_clock(self, tracker, monkeypatch) -> None:
        """Company sizes 6, 1, 6 charge 1200 + 6000 + 3000 = 10200 in the order they happened. Written by clients whose clocks read 10000,
        9000, 11000 (a failover to a host with an earlier clock), a clock order would put the solo crash first and score 12000."""
        from types import SimpleNamespace

        import app.services.messaging.retry_manager as manager

        stamp = [0.0]  # one reading per crash: every start of a crash reads the same clock
        # What a clock-ordered build would read: the module's own ``time``. This build reads no clock, so the stub is never called.
        monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: stamp[0]), raising=False)
        stamp[0] = 10_000.0
        await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], "p0")
        stamp[0] = 9_000.0
        await _die_running(tracker, ["r"], "p1")
        stamp[0] = 11_000.0
        await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], "p2")
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR + ATTEMPT_UNIT + LATER_CHARGE_FLOOR == 10_200

    async def test_an_old_finish_does_not_take_back_a_newer_attempts_entries(self, tracker) -> None:
        """Distributed concurrency off: a delivery of the same record starts in the same epoch while the previous one is still
        cleaning up. The old finish compares its token and leaves the newer registration and the newer count alone."""
        await tracker.start_charged_attempt("r", "p1", "old")
        await tracker.start_charged_attempt("r", "p1", "new")  # a second delivery, same epoch
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="old")  # the old one ends, even settled
        assert await tracker.unfinished_attempts("r") == 1  # the newer attempt is still counted
        entry = await tracker._client().hget(tracker._entries_key("r"), "p1")
        assert entry is not None and entry.decode().endswith(":new")
        assert await tracker._client().hget(tracker._build_key("p1", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "r") == b"new"
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="new")
        assert await tracker.unfinished_attempts("r") == 0 and await tracker.unfinished_score("r") == 0

    async def test_a_finish_with_its_own_token_takes_back_its_entries(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "p1", "t1")
        await tracker.finish_charged_attempt("r", settled=False, epoch="p1", token="t1")
        assert await tracker.unfinished_attempts("r") == 0
        assert await tracker._client().hlen(tracker._build_key("p1", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)) == 0
        assert await tracker._client().exists(tracker._entries_key("r")) == 0

    async def test_a_running_set_that_is_gone_charges_the_floor_not_a_whole_attempt(self, tracker) -> None:
        for crash in range(2):
            await tracker.start_charged_attempt("r", f"p{crash}")
            await tracker._client().delete(tracker._build_key(f"p{crash}", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX))
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR + LATER_CHARGE_FLOOR
        assert await tracker.unfinished_score("r") < LIMIT

    async def test_the_give_up_reports_the_real_number_of_unfinished_attempts(self, tracker) -> None:
        sink, indexer = Sink(), Indexer(tracker)
        consumer = _consumer(tracker, sink, indexer)
        for crash in range(5):
            await _die_running(tracker, ["r1", "a", "b", "c", "d", "e"], f"p{crash}")
        assert await consumer._process_message_wrapper("t", "1-0", _fields("r1")) is False
        assert sink.abandoned == [("r1", 5)]
        kafka_sink, kafka_indexer = Sink(), Indexer(tracker)
        for crash in range(5):
            await _die_running(tracker, ["r2", "a", "b", "c", "d", "e"], f"q{crash}")
        assert await _run(_kafka_consumer(tracker, kafka_sink, kafka_indexer), "r2") is False
        assert kafka_sink.abandoned == [("r2", 5)]


class TestAtomicFinish:
    """One script settles a finish, so no interleaving of another attempt's start can lose its count or its entry, and a failure
    cannot leave half a cleanup ."""

    async def test_a_start_between_the_compare_and_the_deletes_cannot_lose_its_count_or_entry(self, tracker) -> None:
        """A starts, A's finish begins, B (same record, same epoch) starts before A's writes: with one script B starts before or after
        the whole finish. Before: A's token does not match, so only A's own count is taken back. After: B counts afresh."""
        await tracker.start_charged_attempt("r", "p1", "tokA")
        original = tracker._script
        interleaved: list[bool] = []

        def script_then_start(source: str) -> Callable[..., Awaitable[object]]:  # B starts right before A's finish script runs
            script = original(source)
            if interleaved or "'DECR'" not in source:
                return script

            async def run(**kwargs: object) -> object:
                interleaved.append(True)
                await tracker.start_charged_attempt("r", "p1", "tokB")
                return await script(**kwargs)

            return run

        tracker._script = script_then_start  # type: ignore[method-assign]
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="tokA")
        tracker._script = original  # type: ignore[method-assign]
        assert interleaved
        assert await tracker.unfinished_attempts("r") == 1  # B's attempt is still counted
        assert (await tracker._client().hget(tracker._entries_key("r"), "p1")).endswith(b":tokB")
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # B, alone, if the process dies now

    async def test_an_unsettled_finish_leaves_the_history_it_found(self, tracker) -> None:
        """History p0 (company 6) and p1 (alone), then p2 runs and finishes unsettled: the score is the history, and nothing else."""
        await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], "p0")
        await _die_running(tracker, ["r"], "p1")
        history = await tracker.unfinished_score("r")
        await tracker.start_charged_attempt("r", "p2", "t2")
        await tracker.finish_charged_attempt("r", settled=False, epoch="p2", token="t2")
        assert await tracker.unfinished_score("r") == history == FIRST_CHARGE_FLOOR + ATTEMPT_UNIT
        assert await tracker.unfinished_attempts("r") == 2

    async def test_a_settle_leaves_no_key_behind(self, tracker) -> None:
        for crash in range(3):
            await _die_running(tracker, ["r", "a", "b"], f"p{crash}")
        for record in ("r", "a", "b"):
            await tracker.start_charged_attempt(record, "p9", f"t-{record}")
            await tracker.finish_charged_attempt(record, settled=True, epoch="p9", token=f"t-{record}")
        keys = [key async for key in tracker._client().scan_iter("*")]
        # the running sets of the three dead processes are what remains: they expire, and they name records that no longer have entries
        assert sorted(k.decode() for k in keys) == sorted(
            tracker._build_key(f"p{crash}", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX) for crash in range(3)
        )

    async def test_an_unsettled_finish_of_the_only_attempt_leaves_no_sequence_key(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "p1", "t1")
        await tracker.finish_charged_attempt("r", settled=False, epoch="p1", token="t1")
        assert [key async for key in tracker._client().scan_iter("*")] == []


class TestUnreadableCompany:
    async def test_a_set_left_under_the_old_name_is_not_read(self, tracker) -> None:
        """An earlier build kept the running records as a SET under ``messaging:running:<epoch>``; the hash has a name of its own."""
        await tracker._client().sadd(tracker._build_key("p0", prefix="messaging:running"), "r", "a", "b", "c", "d", "e")
        await tracker.start_charged_attempt("r", "p0")
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # the hash says alone; the stale set is ignored, never WRONGTYPE

    async def test_a_company_that_cannot_be_read_charges_the_floor(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "p0")
        await tracker._client().set(tracker._build_key("p0", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "not a hash")  # WRONGTYPE
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR
        await tracker.start_charged_attempt("r", "p1")  # the next start does not raise either
        assert await tracker.unfinished_score("r") < LIMIT


class TestSettle:
    """A settle means the record succeeded, so its crash history goes; never a newer live attempt's state."""

    async def test_a_settle_with_its_own_token_leaves_no_key(self, tracker) -> None:
        await _die_running(tracker, ["r", "a", "b"], "p0")
        await tracker.start_charged_attempt("r", "p1", "t1")
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="t1")
        client = tracker._client()
        assert await client.exists(tracker._build_key("r", prefix=RetryManager.UNFINISHED_KEY_PREFIX), tracker._entries_key("r")) == 0
        assert await tracker.unfinished_attempts("a") == 1  # the other records' histories are theirs

    async def test_a_settle_with_a_stale_token_ends_the_history_but_keeps_the_newer_attempt(self, tracker) -> None:
        await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], "p0")  # a crash in company of six
        await tracker.start_charged_attempt("r", "p1", "old")
        await tracker.start_charged_attempt("r", "p1", "new")  # a delivery that started during the old one's cleanup
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="old")
        assert await tracker.unfinished_attempts("r") == 1  # the history (p0) is gone; the newer attempt is counted once
        entries = await tracker._client().hgetall(tracker._entries_key("r"))
        assert sorted(k.decode() for k in entries) == ["_seq", "p1", "~new"] and entries[b"p1"].endswith(b":new")
        # the newer attempt crashes now: scored as a first attempt, alone in its process
        assert await tracker.unfinished_score("r") == attempt_charge(0, first=True)

    async def test_a_finish_whose_registration_is_gone_takes_back_nothing(self, tracker) -> None:
        await _die_running(tracker, ["r", "a"], "p0")
        await tracker.start_charged_attempt("r", "p1", "t1")
        await tracker._client().hdel(tracker._entries_key("r"), "~t1")  # the registration is lost (a failover, an expiry)
        before = await tracker._client().hgetall(tracker._entries_key("r"))
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="t1")
        assert await tracker._client().hgetall(tracker._entries_key("r")) == before
        assert await tracker.unfinished_attempts("r") == 2


class TestScripts:
    async def test_a_script_cache_that_was_flushed_still_works(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "p1", "t1")
        await tracker._client().script_flush()  # a failover or a restart: the server forgot every script
        await tracker.finish_charged_attempt("r", settled=False, epoch="p1", token="t1")
        await tracker.start_charged_attempt("r", "p2", "t2")
        assert await tracker.unfinished_attempts("r") == 1

    async def test_the_scripts_are_registered_once_per_client(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "p1", "t1")
        first = {source: script for source, (_client, script) in tracker._scripts.items()}
        await tracker.finish_charged_attempt("r", settled=False, epoch="p1", token="t1")
        await tracker.start_charged_attempt("r", "p2", "t2")
        assert all(tracker._scripts[source][1] is script for source, script in first.items())


class TestHousekeeping:
    async def test_a_failed_ttl_refresh_of_an_older_set_does_not_fail_the_start(self, tracker, caplog) -> None:
        await _die_running(tracker, ["r", "a"], "p0")
        await _die_running(tracker, ["r"], "p1")
        client = tracker._client()
        real_expire = client.expire

        async def expire(key: str, *args: object, **kwargs: object) -> object:
            if key.endswith(":p0"):
                raise ConnectionError("down")
            return await real_expire(key, *args, **kwargs)

        client.expire = expire  # type: ignore[method-assign]
        with caplog.at_level(logging.WARNING):
            score = await tracker.start_charged_attempt("r", "p2")
        client.expire = real_expire  # type: ignore[method-assign]
        assert score == attempt_charge(1, first=True) + attempt_charge(0, first=False)  # company of two, then alone
        line = logged_line(caplog.records, logging.WARNING, "retry.running_set_ttl_refresh_failed")
        assert (log_record_fields(line)["outcome"], log_record_fields(line)["error_class"]) == ("failure", "unavailable")

    async def test_an_unreadable_company_is_logged_through_the_failure_logger_and_charges_the_floor(self, tracker, caplog) -> None:
        await tracker.start_charged_attempt("r", "p0")
        await tracker._client().set(tracker._build_key("p0", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "not a hash")
        with caplog.at_level(logging.WARNING):
            assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR
        line = logged_line(caplog.records, logging.WARNING, "retry.running_set_unreadable")
        assert (log_record_fields(line)["outcome"], log_record_fields(line)["error_class"]) == ("failure", "internal")


class TestSettleKeepsLaterAttempts:
    async def test_a_settle_keeps_a_live_attempt_of_another_process_that_started_later(self, tracker) -> None:
        """A succeeded while B (another process, another epoch) had started after it: B's entry and one count stay, so a crash of B right
        after is charged, as a first attempt (no free crash)."""
        await tracker.start_charged_attempt("r", "pA", "tA")
        await tracker.start_charged_attempt("r", "pB", "tB")
        await tracker.finish_charged_attempt("r", settled=True, epoch="pA", token="tA")
        assert await tracker.unfinished_attempts("r") == 1
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # B alone in its process: a first attempt, charged whole

    async def test_a_settle_drops_the_attempts_that_started_before_it(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "pB", "tB")  # an earlier attempt that never finished: history
        await tracker.start_charged_attempt("r", "pA", "tA")
        await tracker.finish_charged_attempt("r", settled=True, epoch="pA", token="tA")
        assert await tracker.unfinished_attempts("r") == 0
        assert await tracker._client().exists(tracker._entries_key("r")) == 0


class TestReviewRound9:
    async def test_an_attempt_that_never_registered_cannot_erase_other_attempts(self, tracker) -> None:
        """The running-set write failed before the start script, so the attempt has no registration: its settle deletes nothing."""
        await tracker.start_charged_attempt("r", "pQ", "tQ")
        await tracker.start_charged_attempt("r", "pR", "tR")
        await tracker.finish_charged_attempt("r", settled=True, epoch="pX", token="never-registered")
        assert await tracker.unfinished_attempts("r") == 2
        assert sorted(k.decode() for k in await tracker._client().hkeys(tracker._entries_key("r"))) == ["_seq", "pQ", "pR", "~tQ", "~tR"]

    async def test_a_stale_settle_keeps_an_attempt_that_started_after_it_in_another_process(self, tracker) -> None:
        """A starts in epoch P (sequence 1), Q in another process (2), P's replacement (3). A settles with its stale token: its boundary is its
        own sequence, so Q (started after A) stays and charges when it crashes."""
        await tracker.start_charged_attempt("r", "P", "A")
        await tracker.start_charged_attempt("r", "Q", "tQ")
        await tracker.start_charged_attempt("r", "P", "A2")
        await tracker.finish_charged_attempt("r", settled=True, epoch="P", token="A")
        assert sorted(k.decode() for k in await tracker._client().hkeys(tracker._entries_key("r"))) == ["P", "Q", "_seq", "~A2", "~tQ"]
        assert await tracker.unfinished_attempts("r") == 2
        assert await tracker.unfinished_score("r") == 2 * ATTEMPT_UNIT  # both later attempts, each alone in its process, crashed

    async def test_a_live_attempt_of_this_process_is_not_part_of_what_a_waiting_delivery_is_judged_by(self, tracker) -> None:
        """Four crashes in company of six, then attempt A (running, in this process), then a delivery of the same record that started while
        A is still unfinished (distributed concurrency off: the in-process claim is the only lock). Its score is the four crashes
        (10200, under the limit), not the crashes plus A (which would be 13200 or more and give the record up)."""
        for crash in range(4):
            await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], f"p{crash}")
        history = await tracker.unfinished_score("r")
        assert history == FIRST_CHARGE_FLOOR + 3 * LATER_CHARGE_FLOOR < LIMIT
        assert await tracker.start_charged_attempt("r", "live", "tA") == history  # A starts
        assert await tracker.start_charged_attempt("r", "live", "tB") == history  # the waiting delivery
        await tracker.finish_charged_attempt("r", settled=True, epoch="live", token="tA")  # A succeeded
        assert await tracker.unfinished_attempts("r") == 1  # B still counts: a crash of it is a first attempt


class TestOutstandingAttemptsOfOneProcess:
    """Distributed concurrency off: the in-process claim goes before the tracker cleanup, so several attempts of one record can be registered in
    one epoch at once. They are running attempts, never crashes."""

    async def test_every_outstanding_attempt_of_this_process_is_left_out_not_only_the_latest(self, tracker) -> None:
        await _die_running(tracker, ["r"], "p0")  # one real crash, alone: 6000
        await tracker.start_charged_attempt("r", "live", "tA")
        await tracker.start_charged_attempt("r", "live", "tB")  # A and B both still await their finish
        assert await tracker.start_charged_attempt("r", "live", "tC") == ATTEMPT_UNIT  # only the one real crash

    async def test_the_suspect_decision_leaves_out_this_processs_running_attempts_too(self, tracker) -> None:
        for crash in range(4):
            await _die_running(tracker, ["r", "a", "b", "c", "d", "e"], f"p{crash}")
        history = await tracker.unfinished_score("r")
        await tracker.start_charged_attempt("r", "live", "tA")
        assert await tracker.unfinished_score("r") > LIMIT  # seen by another process, the running attempt looks like a crash
        assert await tracker.unfinished_score("r", "live") == history  # seen by its own process, it does not

    async def test_every_retained_later_attempt_keeps_its_own_count(self, tracker) -> None:
        """A, B and C of one epoch; A settles while B and C are registered; B then finishes unsettled: C is still counted and charged."""
        for token in ("A", "B", "C"):
            await tracker.start_charged_attempt("r", "P", token)
        await tracker.finish_charged_attempt("r", settled=True, epoch="P", token="A")
        assert await tracker.unfinished_attempts("r") == 2  # B and C
        await tracker.finish_charged_attempt("r", settled=False, epoch="P", token="B")
        assert await tracker.unfinished_attempts("r") == 1  # C
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # C, if the process dies now, alone


async def test_the_postgres_tracker_takes_the_epoch_and_the_token_and_counts_no_crash() -> None:
    """``PgRetryTracker`` keeps the interface's unweighted defaults: the optional epoch and token are accepted, nothing is ever given up on."""
    from unittest.mock import MagicMock

    from app.services.pg_state import PgRetryTracker

    pg = PgRetryTracker(MagicMock())
    assert await pg.unfinished_score("r", "p0") == 0
    assert await pg.start_charged_attempt("r", "p0", "t0") == 0
    await pg.finish_charged_attempt("r", settled=False, epoch="p0", token="t0")
    assert await pg.unfinished_score("r", "p0") == 0


class TestPreviousRegistrationShape:
    async def test_a_registration_written_without_an_epoch_still_reads_and_is_cleaned(self, tracker) -> None:
        """An earlier build wrote ``~<token>`` as the bare sequence. It reads as a registration of no epoch (never one of this process's), and a
        finish with its token takes it back and leaves no key."""
        client, entries = tracker._client(), tracker._entries_key("r")
        await client.set(tracker._build_key("r", prefix=RetryManager.UNFINISHED_KEY_PREFIX), 1)
        await client.hset(entries, mapping={"_seq": 1, "p0": "1:old", "~old": "1"})
        await client.hset(tracker._build_key("p0", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "r", "old")
        assert await tracker.unfinished_score("r", "other") == ATTEMPT_UNIT  # p0 died alone
        assert await tracker.start_charged_attempt("r", "p1", "new") == ATTEMPT_UNIT
        await tracker.finish_charged_attempt("r", settled=True, epoch="p0", token="old")
        await tracker.finish_charged_attempt("r", settled=True, epoch="p1", token="new")
        assert [k.decode() async for k in client.scan_iter("*") if b"unfinished" in k] == []


class TestWaitingDeliveryIsNotASuspect:
    """Distributed concurrency off: a delivery that waits for the in-process claim reads the tracker while the previous attempt of the record
    is still unfinished. That running attempt is no crash, so the delivery is not a suspect and does not queue on the suspect lock."""

    async def test_redis_consumer(self, tracker) -> None:
        consumer = _consumer(tracker, Sink(), Indexer(tracker))
        await consumer._suspects.acquire()  # another suspect is running: a suspect would wait here
        await tracker.start_charged_attempt("r1", concurrency.process_epoch(), "live")  # the running attempt of this process
        assert await asyncio.wait_for(consumer._process_message_wrapper("t", "1-0", _fields("r1")), 5) is True

    async def test_kafka_consumer(self, tracker) -> None:
        consumer = _kafka_consumer(tracker, Sink(), Indexer(tracker))
        await consumer._suspects.acquire()
        await tracker.start_charged_attempt("r1", concurrency.process_epoch(), "live")
        assert await asyncio.wait_for(_run(consumer, "r1"), 5) is True

    async def test_a_record_that_really_crashed_is_still_a_suspect(self, tracker) -> None:
        """The control: the same lock held, but the record has a crash behind it: it waits for the suspect lock."""
        consumer = _consumer(tracker, Sink(), Indexer(tracker))
        await consumer._suspects.acquire()
        await _die_running(tracker, ["r1"], "p0")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(consumer._process_message_wrapper("t", "1-0", _fields("r1")), 0.5)


class TestScoreReadIsOneStep:
    async def test_the_count_and_the_hash_are_read_together(self, tracker) -> None:
        """A finish landing between a count read and a hash read would leave the count high and the registration gone. The score is read by one
        script on the two keys, so there is no second call to land in."""
        await _die_running(tracker, ["r"], "p0")
        await tracker.start_charged_attempt("r", "live", "tA")
        calls: list[str] = []
        original_script, original_attempts, original_hgetall = tracker._script, tracker.unfinished_attempts, tracker._client().hgetall

        def spy(source: str):  # noqa: ANN202
            calls.append("script")
            return original_script(source)

        async def attempts(work_key: str) -> int:
            calls.append("count")
            return await original_attempts(work_key)

        async def hgetall(*args: object, **kwargs: object) -> object:
            calls.append("hash")
            return await original_hgetall(*args, **kwargs)

        tracker._script, tracker.unfinished_attempts = spy, attempts  # type: ignore[method-assign]
        tracker._client().hgetall = hgetall  # type: ignore[method-assign]
        score = await tracker.unfinished_score("r", "live")
        tracker._script, tracker.unfinished_attempts = original_script, original_attempts  # type: ignore[method-assign]
        tracker._client().hgetall = original_hgetall  # type: ignore[method-assign]
        assert score == ATTEMPT_UNIT  # the one real crash; the running attempt is left out
        assert calls == ["script"]


async def _duplicates_die(tracker: RetryManager, record: str, epoch: str, copies: int, others: list[str] | None = None) -> None:
    """A process (*epoch*) running *copies* overlapping attempts of *record* (and *others*, one attempt each) when it is killed."""
    for copy in range(copies):
        await tracker.start_charged_attempt(record, epoch, f"{epoch}-t{copy}")
    for other in others or []:
        await tracker.start_charged_attempt(other, epoch, f"{epoch}-{other}")


class TestOneCrashPerDeadProcess:
    """Several attempts of one record in one process (the in-process claim goes before the tracker cleanup) die together: one crash, not one each."""

    async def test_three_duplicates_that_die_together_are_charged_as_one_crash(self, tracker) -> None:
        for record in ("r", "x1", "x2", "x3", "x4", "x5"):
            await tracker.start_charged_attempt(record, "D", f"D-{record}")  # one crash in company six: the first, at its floor
        await _duplicates_die(tracker, "r", "E", copies=3)  # E died running r three times, nothing else
        charged = await tracker.start_charged_attempt("r", "G", "G-t")
        assert charged == FIRST_CHARGE_FLOOR + attempt_charge(0, first=False) < LIMIT  # not 3 x ATTEMPT_UNIT on top of D's
        assert await tracker.unfinished_attempts("r") == 5  # the count is still every attempt (an image that does not weight reads it)

    async def test_the_crash_is_charged_by_the_company_the_process_kept(self, tracker) -> None:
        await _duplicates_die(tracker, "r", "E", copies=3, others=["a", "b", "c", "d", "e"])
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR  # six records were running, however many attempts of r

    async def test_each_dead_process_is_one_crash_whatever_it_ran_of_the_record(self, tracker) -> None:
        await _duplicates_die(tracker, "r", "E", copies=3)
        await _duplicates_die(tracker, "r", "F", copies=2)
        assert await tracker.unfinished_score("r") == 2 * ATTEMPT_UNIT == LIMIT  # two crashes of a record alone: given up, as before

    async def test_a_lone_record_with_duplicates_is_still_given_up_on_after_two_kills(self, tracker) -> None:
        survived = 0
        while await tracker.start_charged_attempt("poison", f"p{survived}", f"p{survived}-0") < LIMIT:
            for copy in (1, 2):
                await tracker.start_charged_attempt("poison", f"p{survived}", f"p{survived}-{copy}")
            survived += 1
            assert survived < 50
        assert survived == 2

    async def test_a_crowded_record_with_duplicates_is_still_given_up_on_after_five_kills(self, tracker) -> None:
        survived = 0
        while True:
            epoch = f"p{survived}"
            if await tracker.start_charged_attempt("poison", epoch, f"{epoch}-0") >= LIMIT:
                break
            await _duplicates_die(tracker, "poison", epoch, copies=2, others=[f"{epoch}-o{i}" for i in range(5)])
            survived += 1
            assert survived < 50
        assert survived == 5

    async def test_duplicates_whose_latest_attempt_finished_are_still_one_crash(self, tracker) -> None:
        """The latest attempt's entry went with its finish; the older registrations of the same process still name it."""
        for token in ("A", "B", "C"):
            await tracker.start_charged_attempt("r", "E", token)
        await tracker.finish_charged_attempt("r", settled=False, epoch="E", token="C")
        assert await tracker.unfinished_attempts("r") == 2
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # A and B died with E: one crash, and r was alone in E

    async def test_attempts_an_older_image_left_beside_a_dead_process_are_still_whole_attempts(self, tracker) -> None:
        await tracker.start_attempt("r")  # an image without epochs
        await _duplicates_die(tracker, "r", "E", copies=3)
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT + attempt_charge(0, first=False)

    async def test_registrations_an_earlier_build_wrote_without_an_epoch_are_whole_attempts_each(self, tracker) -> None:
        client, entries = tracker._client(), tracker._entries_key("r")
        await client.set(tracker._build_key("r", prefix=RetryManager.UNFINISHED_KEY_PREFIX), 2)
        await client.hset(entries, mapping={"_seq": 2, "~old1": "1", "~old2": "2"})
        assert await tracker.unfinished_score("r") == 2 * ATTEMPT_UNIT

    async def test_the_duplicates_of_this_process_are_still_no_crash(self, tracker) -> None:
        await _duplicates_die(tracker, "r", "live", copies=3)
        assert await tracker.unfinished_score("r", "live") == 0
        assert await tracker.unfinished_score("r") == ATTEMPT_UNIT  # another process meets them as one crash, alone

    async def test_a_lone_record_whose_later_duplicate_finished_is_still_given_up_on_after_two_kills(self, tracker) -> None:
        """A duplicate that finishes must not empty the process's running set while an older attempt of the record still runs."""
        survived = 0
        while True:
            epoch = f"p{survived}"
            if await tracker.start_charged_attempt("poison", epoch, f"{epoch}-0") >= LIMIT:
                break
            await tracker.start_charged_attempt("poison", epoch, f"{epoch}-1")
            await tracker.finish_charged_attempt("poison", settled=False, epoch=epoch, token=f"{epoch}-1")
            survived += 1
            assert survived < 50
        assert survived == 2

    async def test_a_count_below_the_registrations_charges_the_newest_epochs_only(self, tracker) -> None:
        """Older registrations the count no longer covers are stale: the newest epoch is charged, the older one not."""
        await _duplicates_die(tracker, "r", "E", copies=3)  # alone: 6000 if it were charged
        await _duplicates_die(tracker, "r", "F", copies=1, others=["a", "b", "c", "d", "e"])  # company of six: 1200
        await tracker._client().set(tracker._build_key("r", prefix=RetryManager.UNFINISHED_KEY_PREFIX), 1)
        assert await tracker.unfinished_score("r") == FIRST_CHARGE_FLOOR

    async def test_a_survivor_that_finishes_before_the_repoint_leaves_no_running_member(self, tracker) -> None:
        """Order B-start, B-finish script, A-finish (whole), A's release, B's release: B's release names a survivor that is gone."""
        await tracker.start_charged_attempt("r", "E", "A")
        await tracker.start_charged_attempt("r", "E", "B")
        original, interleaved = tracker._script, False

        def script(source: str) -> object:
            real = original(source)
            if source != _release_source():
                return real

            async def call(*, keys: list, args: list) -> object:
                nonlocal interleaved
                if not interleaved and args[1] == "B":
                    interleaved = True
                    await tracker.finish_charged_attempt("r", settled=False, epoch="E", token="A")  # A runs to its end first
                return await real(keys=keys, args=args)

            return call

        tracker._script = script
        await tracker.finish_charged_attempt("r", settled=False, epoch="E", token="B")
        assert interleaved
        running = tracker._build_key("E", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)
        assert await tracker._client().hget(running, "r") is None
        await tracker.start_charged_attempt("r", "E", "C")  # a lone record later in E is alone
        assert await tracker._client().hlen(running) == 1

    async def test_a_finish_never_repoints_to_another_process_attempt(self, tracker) -> None:
        await tracker.start_charged_attempt("r", "E", "e1")
        await tracker.start_charged_attempt("r", "F", "f1")
        await tracker.finish_charged_attempt("r", settled=False, epoch="E", token="e1")
        assert await tracker._client().hget(tracker._build_key("E", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "r") is None
        assert await tracker._client().hget(tracker._build_key("F", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX), "r") is not None

    async def test_the_release_script_without_a_survivor_deletes(self, tracker) -> None:
        key = tracker._build_key("E", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)
        await tracker._client().hset(key, "r", "tok")
        assert await tracker._script(_release_source())(keys=[key], args=["r", "tok"]) == 1
        assert await tracker._client().hget(key, "r") is None


def _release_source() -> str:
    from app.services.messaging.retry_manager import _HDEL_IF_TOKEN_SCRIPT

    return _HDEL_IF_TOKEN_SCRIPT


class TestAThirdCopyKeepsTheRunningMember:
    """Three copies of one record in one process: the copy a finish hands the running member to finishes first, and the third still runs."""

    @pytest.mark.parametrize("others", [0, 1])
    async def test_the_third_copy_still_counts_as_running_and_the_crash_is_one(self, tracker, others: int) -> None:
        for token in ("A", "B", "C"):
            await tracker.start_charged_attempt("r", "E", token)
        for i in range(others):
            await tracker.start_charged_attempt(f"x{i}", "E", f"E-x{i}")
        original, handed_to = tracker._script, ""

        def script(source: str) -> object:
            real = original(source)
            if source != _release_source():
                return real

            async def call(*, keys: list, args: list) -> object:
                nonlocal handed_to
                if not handed_to and args[1] == "C":
                    handed_to = args[2]
                    await tracker.finish_charged_attempt("r", settled=False, epoch="E", token=handed_to)  # the survivor ends first
                return await real(keys=keys, args=args)

            return call

        tracker._script = script
        await tracker.finish_charged_attempt("r", settled=False, epoch="E", token="C")
        tracker._script = original
        assert handed_to in ("A", "B")
        third = "B" if handed_to == "A" else "A"
        running = tracker._build_key("E", prefix=RetryManager.EPOCH_RUNNING_KEY_PREFIX)
        assert await tracker._client().hget(running, "r") == third.encode()  # the third copy still runs: the record stays in E's set
        assert await tracker._client().hlen(running) == 1 + others
        # E dies with the third copy running: one crash, by the company E kept
        assert await tracker.unfinished_score("r") == attempt_charge(others, first=True)
