"""A planned stop of the PostgreSQL queue consumer gives back the attempts of the claims it cut; a crash still counts.

The queue is an in-memory stand-in that keeps delivery rows the way ``queue.py``'s SQL does: a claim adds 1 to ``attempts``
and holds the row; ``nack``, ``ack``, ``dead`` and ``admit`` apply only while ``attempts`` and ``status = 'claimed'`` still
match the claim; ``nack(refund=True)`` takes the 1 off again. Each "process" is a fresh ``PgMessagingConsumer`` started and
stopped with its real ``start()`` and ``stop()``; the record consumer runs its handler on a real ``WorkerLoop``. The tests
wait for the handler to start, for a queue write and for ``stop()``, never for a fixed time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass, field
from logging import getLogger
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from app.services.messaging.config import (
    IndexingEvent,
    RedisStreamsConfig,
    messaging_env,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.postgres import consumer as pg_consumer
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery
from app.services.messaging.worker_loop import WorkerLoop
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

LOG = getLogger("pg-planned-stop")
TOPIC = "record-events"
FIRST = 7
SETTLE_S = 5.0
KINDS = pytest.mark.parametrize("indexing", [True, False], ids=["record_consumer", "simple_consumer"])


@dataclass
class _Row:
    value: str
    attempts: int = 0
    status: str = "ready"  # ready | claimed | dead | acked
    lapsed: bool = True  # a claimed row whose locked_until has passed: claimable again


@dataclass
class _Queue:
    """Delivery rows with ``queue.py``'s guards, claimed in message order. ``severed``: nothing sent lands (the process died)."""

    value: str
    more: int = 0
    rows: dict[int, _Row] = field(init=False)
    claims: list[int] = field(default_factory=list)  # the first row's attempt count at each of its claims
    nacks: list[tuple[int, float, bool]] = field(default_factory=list)  # (message id, delay, refund) of each nack sent
    severed: bool = False

    def __post_init__(self) -> None:
        self.rows = {FIRST + i: _Row(self.value) for i in range(1 + self.more)}

    @property
    def row(self) -> _Row:
        return self.rows[FIRST]

    def state(self) -> dict[int, tuple[int, str]]:
        return {mid: (r.attempts, r.status) for mid, r in self.rows.items()}

    def _holds(self, d: Delivery) -> bool:
        r = self.rows[d.message_id]
        return not self.severed and r.status == "claimed" and r.attempts == d.attempts

    async def ensure_group(self, *_a: object, **_k: object) -> bool:
        return False

    async def claim(self, _group, _topics, _consumer, limit, _visibility, *, ordered=False) -> list[Delivery]:
        out: list[Delivery] = []
        for mid, r in sorted(self.rows.items()):
            if len(out) >= limit or not (r.status == "ready" or (r.status == "claimed" and r.lapsed)):
                continue
            r.status, r.lapsed = "claimed", False
            r.attempts += 1
            if mid == FIRST:
                self.claims.append(r.attempts)
            out.append(Delivery(TOPIC, mid, r.attempts, r.value, f"rec-{mid}"))
        return out

    async def next_due(self, *_a: object) -> None:
        return None

    async def admit(self, _group, d, *_stamp) -> bool:
        return self._holds(d)

    async def extend(self, *_a: object) -> None:
        return None

    async def sweep(self) -> None:
        return None

    async def ack(self, _group, d) -> bool:
        if not self._holds(d):
            return False
        self.rows[d.message_id].status = "acked"
        return True

    async def nack(self, _group, d, delay, error="", *, refund=False, value=None, admission=None) -> bool:
        self.nacks.append((d.message_id, delay, refund))
        if not self._holds(d):
            return False
        r = self.rows[d.message_id]
        r.status = "ready"
        r.attempts -= 1 if refund else 0
        return True

    async def dead(self, _group, d, error="") -> bool:
        if not self._holds(d):
            return False
        self.rows[d.message_id].status = "dead"
        return True

    def lapse(self) -> None:
        """The claims' ``locked_until`` passed, as a dead or stopped process's claim does after ``claim_min_idle_ms``."""
        for r in self.rows.values():
            r.lapsed = True


class _Sink:
    def __init__(self) -> None:
        self.abandoned: list[tuple[str, int]] = []

    async def on_message_abandoned(self, _message, *, reason, attempts) -> None:
        self.abandoned.append((reason, attempts))


class _Handlers:
    """``hang``: runs until cancelled (a record mid-parse). ``complete``: processes the message. ``fail``: raises ``error``."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.completed: list[str] = []

    def hang(self, *, indexing: bool) -> Callable[..., Any]:
        async def record(_msg) -> AsyncIterator[SimpleNamespace]:
            self.started.set()
            await asyncio.sleep(3600)
            yield SimpleNamespace(event=IndexingEvent.INDEXING_COMPLETE)

        async def simple(_msg) -> bool:
            self.started.set()
            await asyncio.sleep(3600)
            return True

        return record if indexing else simple

    def complete(self, *, indexing: bool) -> Callable[..., Any]:
        async def record(msg) -> AsyncIterator[SimpleNamespace]:
            self.completed.append(msg.payload["recordId"])
            yield SimpleNamespace(event=IndexingEvent.INDEXING_COMPLETE)

        async def simple(msg) -> bool:
            self.completed.append(msg.payload["recordId"])
            return True

        return record if indexing else simple

    def fail(self, error: Exception) -> Callable[..., Any]:
        async def simple(_msg) -> bool:
            raise error

        return simple


@pytest.fixture
def worker() -> Iterator[WorkerLoop]:
    w = WorkerLoop(LOG, thread_name="pg-planned-stop-worker")
    yield w
    w.stop()


@pytest.fixture(autouse=True)
def three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")
    monkeypatch.setenv("PG_QUEUE_HANDBACK_BASE_S", "0")
    monkeypatch.setattr(pg_consumer, "listen_dsn", lambda: None)  # no LISTEN connection: the consumer polls the fake queue
    monkeypatch.setattr(messaging_env.__class__, "record_processing_timeout_for", lambda *_a, **_k: 600.0, raising=False)


def _message() -> str:
    return json.dumps({"eventType": "newRecord", "payload": {"recordId": "rec-1", "orgId": "org-a"}, "timestamp": 1})


def _process(queue: _Queue, sink: _Sink, worker: WorkerLoop | None, *, indexing: bool, batch: int = 1) -> PgMessagingConsumer:
    cfg = RedisStreamsConfig(topics=[TOPIC], group_id="g", client_id="c", block_ms=50, batch_size=batch)
    return PgMessagingConsumer(
        LOG, cfg, indexing=indexing, disposition_sink=sink if indexing else None, queue=queue,  # type: ignore[arg-type]
        worker=worker if indexing else None,
    )


async def _started(queue: _Queue, handlers: _Handlers, worker: WorkerLoop | None, *, indexing: bool, batch: int = 1) -> PgMessagingConsumer:
    c = _process(queue, _Sink(), worker, indexing=indexing, batch=batch)
    await c.start(handlers.hang(indexing=indexing))
    assert await asyncio.to_thread(handlers.started.wait, SETTLE_S), "the handler never started"
    return c


async def _planned_stop_mid_record(queue: _Queue, worker: WorkerLoop | None, *, indexing: bool) -> None:
    """One process: claims the message, starts it, and is stopped (SIGTERM, lifespan, consumer.stop())."""
    c = await _started(queue, _Handlers(), worker, indexing=indexing)
    await asyncio.wait_for(c.stop(), SETTLE_S)


async def _crash_mid_record(queue: _Queue, worker: WorkerLoop | None, *, indexing: bool) -> None:
    """One process that dies mid-record: nothing it would still send reaches the database (SIGKILL, OOM, power-off)."""
    c = await _started(queue, _Handlers(), worker, indexing=indexing)
    queue.severed = True
    await asyncio.wait_for(c.stop(), SETTLE_S)  # only frees the test's tasks: every write it tries is lost
    queue.severed = False
    queue.lapse()


async def _next_process_runs(queue: _Queue, sink: _Sink, worker: WorkerLoop | None, *, indexing: bool) -> list[str]:
    handlers = _Handlers()
    c = _process(queue, sink, worker, indexing=indexing)
    await c.start(handlers.complete(indexing=indexing))
    try:
        await until(lambda: queue.row.status in ("acked", "dead"), timeout=SETTLE_S)
    finally:
        await asyncio.wait_for(c.stop(), SETTLE_S)
    return handlers.completed


def _gated(write):  # noqa: ANN202
    """The first ``write`` applied at once and its reply held until ``release`` is set: a stop's cancel lands after the commit."""
    applied, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):  # noqa: ANN202
        result = await write(*args, **kwargs)
        if not applied.is_set():
            applied.set()
            await release.wait()
        return result

    return held, applied, release


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "stop cut short" in r.getMessage()]


@KINDS
async def test_three_planned_stops_mid_record_do_not_give_the_record_up(worker, indexing: bool) -> None:
    queue, sink = _Queue(_message()), _Sink()
    for _ in range(3):
        await _planned_stop_mid_record(queue, worker, indexing=indexing)
    completed = await _next_process_runs(queue, sink, worker, indexing=indexing)
    assert (queue.row.status, completed, sink.abandoned, queue.claims) == ("acked", ["rec-1"], [], [1, 1, 1, 1])


@KINDS
async def test_a_planned_stop_gives_back_the_attempt_its_claim_counted_at_once(worker, indexing: bool) -> None:
    queue = _Queue(_message())
    await _planned_stop_mid_record(queue, worker, indexing=indexing)
    assert queue.state() == {FIRST: (0, "ready")}
    assert queue.nacks == [(FIRST, 0.0, True)]


async def test_a_planned_stop_keeps_the_crash_before_it(worker) -> None:
    queue = _Queue(_message())
    await _crash_mid_record(queue, worker, indexing=True)
    await _planned_stop_mid_record(queue, worker, indexing=True)
    assert queue.state() == {FIRST: (1, "ready")}


async def test_control_three_crashes_mid_record_still_give_the_record_up(worker) -> None:
    """A process that dies sends nothing, so its claim stays counted (the real SIGKILL runs are in test_consumer_kill.py)."""
    queue, sink = _Queue(_message()), _Sink()
    for _ in range(3):
        await _crash_mid_record(queue, worker, indexing=True)
    completed = await _next_process_runs(queue, sink, worker, indexing=True)
    assert (queue.claims, queue.row.status, completed) == ([1, 2, 3, 4], "dead", [])
    assert sink.abandoned == [("delivery attempts exhausted", 4)]


async def test_a_planned_stop_gives_back_the_claims_of_a_batch_it_never_started() -> None:
    """A simple consumer claims a batch and runs it one row at a time: the stop cuts the first; the others never started."""
    queue = _Queue(_message(), more=2)
    c = await _started(queue, _Handlers(), None, indexing=False, batch=10)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.state() == {FIRST: (0, "ready"), FIRST + 1: (0, "ready"), FIRST + 2: (0, "ready")}


async def test_a_second_stop_sends_nothing() -> None:
    queue = _Queue(_message())
    c = await _started(queue, _Handlers(), None, indexing=False)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    sent = list(queue.nacks)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    assert (sent, queue.nacks) == ([(FIRST, 0.0, True)], sent)


async def test_a_stop_with_nothing_held_touches_no_row() -> None:
    queue = _Queue(_message())
    queue.row.status = "acked"  # nothing to claim
    c = _process(queue, _Sink(), None, indexing=False)
    await c.start(_Handlers().complete(indexing=False))
    await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.nacks == []


async def test_a_give_back_that_fails_leaves_the_attempt_counted_and_says_so(worker, caplog) -> None:
    queue = _Queue(_message())
    c = await _started(queue, _Handlers(), worker, indexing=True)

    async def down(*_a, **_k):  # noqa: ANN202
        raise ConnectionError("database going away")

    queue.nack = down  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.state() == {FIRST: (1, "claimed")}
    assert _warnings(caplog) == [
        "Could not give back 1 of the 1 claim(s) the stop cut short (ConnectionError); their attempts may stay counted"
    ]


async def test_one_failed_give_back_does_not_stop_the_others(caplog) -> None:
    queue = _Queue(_message(), more=2)
    c = await _started(queue, _Handlers(), None, indexing=False, batch=10)
    real = queue.nack

    async def second_fails(group, d, *a, **k):  # noqa: ANN202
        if d.message_id == FIRST + 1:
            raise ConnectionError("database going away")
        return await real(group, d, *a, **k)

    queue.nack = second_fails  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.state() == {FIRST: (0, "ready"), FIRST + 1: (1, "claimed"), FIRST + 2: (0, "ready")}
    assert [m.split(" claim(s)")[0] for m in _warnings(caplog)] == ["Could not give back 1 of the 3"]


async def test_a_give_back_that_hangs_does_not_hold_the_stop(worker, caplog, monkeypatch) -> None:
    monkeypatch.setattr(pg_consumer, "RELEASE_TIMEOUT_S", 0.2)
    queue = _Queue(_message())
    c = await _started(queue, _Handlers(), worker, indexing=True)
    never = asyncio.Event()

    async def hangs(*_a, **_k):  # noqa: ANN202
        await never.wait()

    queue.nack = hangs  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.state() == {FIRST: (1, "claimed")}
    assert [m for m in _warnings(caplog) if "(TimeoutError)" in m and "may stay counted" in m]


async def test_a_stop_after_the_message_was_acknowledged_gives_nothing_back() -> None:
    queue = _Queue(_message())
    queue.ack, applied, release = _gated(queue.ack)  # type: ignore[method-assign]
    c = _process(queue, _Sink(), None, indexing=False)
    await c.start(_Handlers().complete(indexing=False))
    await asyncio.wait_for(applied.wait(), SETTLE_S)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    release.set()
    assert queue.state() == {FIRST: (1, "acked")}


async def test_a_stop_after_a_counted_retry_gives_nothing_back() -> None:
    queue = _Queue(_message())
    queue.nack, applied, release = _gated(queue.nack)  # type: ignore[method-assign]
    c = _process(queue, _Sink(), None, indexing=False)
    await c.start(_Handlers().fail(RuntimeError("transient")))
    await asyncio.wait_for(applied.wait(), SETTLE_S)  # the counted nack committed; its reply is still on the way
    await asyncio.wait_for(c.stop(), SETTLE_S)
    release.set()
    assert queue.state() == {FIRST: (1, "ready")}


async def test_a_stop_never_resets_a_claim_another_consumer_took_after_a_hand_back() -> None:
    """A hand-back gives the attempt back (attempts 0, ready); another pod claims the row (attempts 1, its claim). The stop's
    cancel then lands while the hand-back's reply is on the way: a give-back of this delivery (attempts 1) would match the
    other pod's live claim, so it must not be sent."""
    queue = _Queue(_message())
    queue.nack, applied, release = _gated(queue.nack)  # type: ignore[method-assign]
    c = _process(queue, _Sink(), None, indexing=False)
    await c.start(_Handlers().fail(RequeueWithoutAttempt("waiting", delay_s=0.0)))
    await asyncio.wait_for(applied.wait(), SETTLE_S)
    assert queue.state() == {FIRST: (0, "ready")}
    assert await queue.claim("g", [TOPIC], "other-pod", 1, 30.0)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    release.set()
    assert queue.state() == {FIRST: (1, "claimed")}
    assert [refund for _mid, _delay, refund in queue.nacks] == [True]  # the hand-back only
    assert c._refunding == set()  # the mark ends with its delivery: it would otherwise grow with every hand-back


async def test_a_cancel_that_is_not_a_stop_gives_nothing_back(worker) -> None:
    queue = _Queue(_message())
    c = await _started(queue, _Handlers(), worker, indexing=True)
    for t in list(c._tasks):
        t.cancel()
    assert await until(lambda: not c._tasks, timeout=SETTLE_S)
    await asyncio.wait_for(c.stop(), SETTLE_S)
    assert queue.state() == {FIRST: (1, "claimed")}
    assert queue.nacks == []
