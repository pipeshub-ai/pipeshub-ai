"""PostgreSQL consumer: a record event is not handled before its ``_retry_not_before``, and its wait costs no attempt."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.core import envelope
from app.core.db.errors import ConnectionLost
from app.core.envelope import derive_key, max_age_seconds, sign
from app.core.org_context import OrgContext
from app.services.messaging.config import RedisStreamsConfig
from app.services.messaging.postgres import consumer as consumer_module
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery

if TYPE_CHECKING:
    from collections.abc import Iterator

KEY = derive_key("not-due-yet-test-secret")
TOPIC = "record-events"
CTX = OrgContext("org-a", "u1", "user", "jwt", "req-1")


class _Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


class _Queue:
    """In-memory rows that keep ``attempts`` and ``visible_at`` as the SQL does, on the test's clock."""

    def __init__(self, clock: _Clock, *payloads: dict[str, Any]) -> None:
        self.clock = clock
        self.rows = {
            i: {"value": json.dumps(sign(KEY, TOPIC, {"orgId": "org-a", **p}, CTX, event_type="deleteStoredDocuments")),
                "attempts": 0, "visible_at": 0.0, "admission": (None, None)}
            for i, p in enumerate(payloads, 1)
        }
        self.nacks: list[tuple[int, float, bool]] = []
        self.dead_ids: list[int] = []

    def claim_visible(self) -> list[Delivery]:
        out = []
        for i, row in self.rows.items():
            if row["visible_at"] <= self.clock.now:
                row["attempts"] += 1
                out.append(Delivery(TOPIC, i, row["attempts"], row["value"], None, *row["admission"]))
        return out

    async def admit(self, group: str, d: Delivery, ms: int, mac: str) -> bool:
        self.rows[d.message_id]["admission"] = (ms, mac)
        return True

    async def nack(self, group, d, delay, error="", *, refund=False, value=None, admission=None) -> bool:
        row = self.rows[d.message_id]
        self.nacks.append((d.message_id, delay, refund))
        row["attempts"] -= int(refund)
        row["visible_at"] = self.clock.now + delay
        row["value"] = value or row["value"]
        row["admission"] = admission or row["admission"]
        return True

    async def ack(self, group: str, d: Delivery) -> bool:
        del self.rows[d.message_id]
        return True

    async def dead(self, group: str, d: Delivery, error: str = "") -> bool:
        self.dead_ids.append(d.message_id)
        del self.rows[d.message_id]
        return True


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(time, "time", clock)
    return clock


@pytest.fixture(autouse=True)
def signing(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENVELOPE_SIGN", "true")
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")     # a stale envelope is refused, not only logged
    monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")

    async def keys() -> tuple[bytes, ...]:
        return (KEY,)

    envelope.configure(keys, KEY)
    yield
    envelope.configure(None)


def _consumer(queue: _Queue) -> tuple[PgMessagingConsumer, list[str]]:
    config = RedisStreamsConfig(topics=[TOPIC], group_id="g", client_id="c1")
    consumer = PgMessagingConsumer(logging.getLogger("not-due-yet"), config, indexing=True, queue=queue)  # type: ignore[arg-type]
    consumer.message_handler = object()  # type: ignore[assignment]
    handled: list[str] = []

    async def drive(parsed, _key) -> None:
        handled.append(parsed.payload["connectorId"])

    consumer._drive_indexing = AsyncMock(side_effect=drive)  # type: ignore[method-assign]
    return consumer, handled


async def _round(consumer: PgMessagingConsumer, queue: _Queue) -> None:
    await asyncio.gather(*(consumer._settle(d) for d in queue.claim_visible()))


async def test_a_message_waits_for_its_time_while_others_go_on(clock: _Clock) -> None:
    queue = _Queue(clock, {"connectorId": "waits", "_retry_not_before": clock.now + 120}, {"connectorId": "goes on"})
    consumer, handled = _consumer(queue)

    await _round(consumer, queue)

    assert handled == ["goes on"]
    assert queue.nacks == [(1, pytest.approx(120), True)]
    assert queue.rows[1]["attempts"] == 0
    assert consumer._paused_until == 0.0

    clock.now += 119
    await _round(consumer, queue)
    assert handled == ["goes on"] and len(queue.nacks) == 1     # not even claimed: no spinning

    clock.now += 2
    await _round(consumer, queue)
    assert handled == ["goes on", "waits"] and not queue.rows


async def test_a_wait_longer_than_the_envelope_and_the_attempt_limit_is_still_delivered(clock: _Clock) -> None:
    lifetime = max_age_seconds()
    queue = _Queue(clock, {"connectorId": "waits", "_retry_not_before": clock.now + lifetime * 4})
    consumer, handled = _consumer(queue)

    for _ in range(20):
        await _round(consumer, queue)
        if not queue.rows:
            break
        assert handled == []
        clock.now = queue.rows[1]["visible_at"]

    assert handled == ["waits"] and queue.dead_ids == []
    assert len(queue.nacks) > 3 and all(refund and delay <= lifetime * 2 / 3 for _, delay, refund in queue.nacks)


async def test_a_wait_gives_its_attempt_back_though_the_database_is_away_for_a_moment(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(consumer_module, "_NACK_RETRY_S", (0.0, 0.0))
    queue = _Queue(clock, {"connectorId": "waits", "_retry_not_before": clock.now + 120})
    consumer, handled = _consumer(queue)
    consumer.running = True
    nack, failures = queue.nack, [ConnectionLost("closed", retry_safe=True)] * 2

    async def away(*args: object, **kwargs: object) -> bool:
        if failures:
            raise failures.pop()
        return await nack(*args, **kwargs)

    queue.nack = away  # type: ignore[method-assign]
    await _round(consumer, queue)

    assert handled == [] and queue.rows[1]["attempts"] == 0
    assert queue.nacks == [(1, pytest.approx(120), True)]


@pytest.mark.parametrize("value", [1.0, 0, None, "", "soon", [], {}, "nan", "inf", 10**400])
async def test_a_past_or_malformed_time_is_handled_at_once(clock: _Clock, value: object) -> None:
    queue = _Queue(clock, {"connectorId": "now", "_retry_not_before": value})
    consumer, handled = _consumer(queue)

    await _round(consumer, queue)

    assert handled == ["now"] and queue.nacks == []
