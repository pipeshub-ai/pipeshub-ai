"""The reason a record shows while its parse waits for a parsing slot."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services.parsing import wait_reason
from app.services.parsing.client import ParsingClient
from app.services.parsing.wait_reason import (
    bind_wait_reason_sink,
    note_parsing_capacity_wait,
    release_wait_reason_sink,
    settle_wait_reason,
)
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import Iterator

RECORDS = "records"
STARTED = 1_796_646_808_937  # this attempt's processingStartedAt
WRITE = (
    {"reason": WAITING_FOR_PARSING_CAPACITY},
    {"indexingStatus": "IN_PROGRESS", "processingStartedAt": STARTED, "reason": None},
)
CLEAR = (
    {"reason": None},
    {"indexingStatus": "IN_PROGRESS", "processingStartedAt": STARTED, "reason": WAITING_FOR_PARSING_CAPACITY},
)


class _Graph:
    """Applies ``update_node_fields_if_match`` to one stored record, as the stores do."""

    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.calls: list[tuple[dict, dict]] = []
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()  # set once a write has reached the store
        self.fail = False

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        assert (key, collection) == ("rec-1", RECORDS)
        self.calls.append((updates, expected))
        self.entered.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.fail:
            raise ConnectionError("graph down")
        if any(self.record.get(k) != v for k, v in expected.items()):
            return False
        self.record.update(updates)
        return True


@pytest.fixture(autouse=True)
def _no_sink_left() -> Iterator[None]:
    release_wait_reason_sink()
    wait_reason._late_writes.clear()
    yield
    release_wait_reason_sink()
    wait_reason._late_writes.clear()


def _task() -> asyncio.Task[bool]:
    """The write the bound sink has scheduled."""
    sink = wait_reason._sink.get()
    assert sink is not None and sink.task is not None
    return sink.task


def _bound(record: dict[str, Any] | None = None) -> _Graph:
    record = record if record is not None else {"indexingStatus": "IN_PROGRESS", "reason": None}
    record.setdefault("processingStartedAt", STARTED)  # what this attempt's start write stamped
    graph = _Graph(record)
    bind_wait_reason_sink("rec-1", graph, attempt_started_at=STARTED)
    return graph


async def _written() -> None:
    note_parsing_capacity_wait()
    await _task()


@pytest.mark.asyncio
async def test_written_once_and_settled() -> None:
    graph = _bound()

    await _written()
    note_parsing_capacity_wait()  # a second 429 while the first write is outstanding schedules nothing
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY
    assert graph.calls == [WRITE]

    await settle_wait_reason()
    assert graph.record["reason"] is None
    assert graph.calls == [WRITE, CLEAR]


@pytest.mark.asyncio
async def test_never_overwrites() -> None:
    graph = _bound({"indexingStatus": "IN_PROGRESS", "reason": "AUTO_INDEX_OFF text"})

    await _written()
    await settle_wait_reason()

    assert graph.record["reason"] == "AUTO_INDEX_OFF text"
    assert graph.calls == [WRITE]  # the write did not apply, so there is nothing to clear


@pytest.mark.asyncio
async def test_no_write_on_a_record_that_left_in_progress() -> None:
    graph = _bound({"indexingStatus": "COMPLETED", "reason": None})

    await _written()

    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_clear_requires_in_progress() -> None:
    graph = _bound()
    await _written()
    graph.record["indexingStatus"] = "FAILED"
    graph.record["reason"] = WAITING_FOR_PARSING_CAPACITY

    await settle_wait_reason()

    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY  # not ours to clear any more


@pytest.mark.asyncio
async def test_no_write_after_error() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    settling = asyncio.ensure_future(settle_wait_reason(clear=False))
    graph.hold.set()
    await settling

    # The write has landed before the caller goes on to write the failure reason; nothing was cleared.
    assert graph.calls == [WRITE]
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY


@pytest.mark.asyncio
async def test_no_sink() -> None:
    note_parsing_capacity_wait()
    await settle_wait_reason()  # nothing bound: both are no-ops


@pytest.mark.asyncio
async def test_settle_with_nothing_written_is_a_no_op() -> None:
    graph = _bound()

    await settle_wait_reason()

    assert graph.calls == []


@pytest.mark.asyncio
async def test_reset() -> None:
    graph = _bound()
    release_wait_reason_sink()

    tasks = asyncio.all_tasks()
    note_parsing_capacity_wait()

    assert asyncio.all_tasks() == tasks  # nothing was scheduled, so nothing can be written
    assert graph.calls == []


@pytest.mark.asyncio
async def test_rearm() -> None:
    graph = _bound()

    for _ in range(2):
        await _written()
        await settle_wait_reason()
    await _written()  # past the cap
    await settle_wait_reason()

    assert graph.calls == [WRITE, CLEAR, WRITE, CLEAR]


@pytest.mark.asyncio
async def test_rearm_only_after_write_done() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    with patch.object(wait_reason, "PENDING_WRITE_WAIT_S", 0.01):
        await settle_wait_reason()  # the write is still pending: timed out, nothing cleared
    note_parsing_capacity_wait()  # still outstanding: schedules nothing new
    assert graph.calls == [WRITE]

    graph.hold.set()
    await settle_wait_reason()  # now it finishes and clears
    assert graph.calls == [WRITE, CLEAR]
    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_a_failing_store_never_raises() -> None:
    graph = _bound()
    graph.fail = True

    await _written()
    await settle_wait_reason()
    await settle_wait_reason(clear=False)


class _SecretsConfigService:
    async def get_config(self, key, **kwargs) -> dict[str, str]:
        return {"scopedJwtSecret": "scoped-secret-for-tests"}


def _response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps({}).encode(), headers=headers or {})


@contextmanager
def _fake_http(client: ParsingClient, request_impl) -> Iterator[None]:
    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_httpx)
    mock_httpx.__aexit__ = AsyncMock(return_value=False)
    mock_httpx.request = request_impl
    with patch.object(client, "_make_client", return_value=mock_httpx):
        yield


@pytest.mark.asyncio
async def test_the_parsing_clients_429_wait_writes_it_once_and_the_settle_clears_it() -> None:
    graph = _bound()
    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=1, retry_delay=0.0, config_service=_SecretsConfigService()
    )
    seen: list[str | None] = []
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        sink = wait_reason._sink.get()
        if sink is not None and sink.task is not None:
            await sink.task  # the scheduled write has run, as it would during a real wait
        seen.append(graph.record["reason"])
        if calls <= 3:
            return _response(429, {"Retry-After": "0.001"})
        return _response(200)

    with _fake_http(client, _request):
        response = await client._post_json("/parse", {})
    assert response.status_code == 200

    assert seen[1:] == [WAITING_FOR_PARSING_CAPACITY] * 3
    assert graph.calls == [WRITE]  # three 429s, one write
    await settle_wait_reason()
    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_a_slow_write_arriving_after_the_run_ended_is_refused() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()

    graph.record["indexingStatus"] = "COMPLETED"  # the run ended while the write was in flight
    graph.hold.set()
    await _task()

    assert graph.record["reason"] is None
    assert wait_reason.clearing_fields() == {}  # nothing of ours is on the record


@pytest.mark.asyncio
async def test_the_run_end_write_clears_the_wait_text() -> None:
    assert wait_reason.clearing_fields() == {}  # no sink bound
    graph = _bound()
    assert wait_reason.clearing_fields() == {}  # nothing written yet

    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    assert wait_reason.clearing_fields() == {"reason": None}  # a write is in flight and may still land

    graph.hold.set()
    await _task()
    assert wait_reason.clearing_fields() == {"reason": None}  # landed

    await settle_wait_reason()
    assert wait_reason.clearing_fields() == {}  # cleared already


def test_the_chain_end_fields_carry_the_clear() -> None:
    from app.modules.indexing.embed_resume import cleared_fields

    assert "reason" not in cleared_fields()


@pytest.mark.asyncio
async def test_a_clear_that_fails_leaves_the_text_to_the_run_end_write() -> None:
    graph = _bound()
    await _written()
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY

    async def failing_clear(*_a: Any, **_k: Any) -> bool:  # noqa: ANN401
        raise ConnectionError("graph blip")

    graph.update_node_fields_if_match = failing_clear  # type: ignore[method-assign]
    await settle_wait_reason()

    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY  # the clear did not land
    assert wait_reason.clearing_fields() == {"reason": None}  # so the write that ends the run still takes it away


@pytest.mark.asyncio
async def test_a_write_with_an_unknown_outcome_is_cleared_at_the_run_end_and_by_the_settle() -> None:
    """A store that fails after the write may have applied it (a lost commit acknowledgement): nothing says the text is not there."""
    graph = _bound()
    original = graph.update_node_fields_if_match

    async def applies_then_fails(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        await original(*args, **kwargs)
        raise ConnectionError("the acknowledgement was lost")

    graph.update_node_fields_if_match = applies_then_fails  # type: ignore[method-assign]
    await _written()
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY
    assert wait_reason.clearing_fields() == {"reason": None}  # not "landed", yet the run-end write takes it away

    graph.update_node_fields_if_match = original  # type: ignore[method-assign]
    await settle_wait_reason()
    assert graph.record["reason"] is None  # the settle's clear is conditional on the text, so it is safe to try
    assert wait_reason.clearing_fields() == {}


@pytest.mark.asyncio
async def test_a_refused_write_is_not_an_unknown_one() -> None:
    graph = _bound({"indexingStatus": "IN_PROGRESS", "reason": "another text"})
    await _written()
    assert graph.calls == [WRITE]
    assert wait_reason.clearing_fields() == {}  # refused for certain: nothing of ours to take away


@pytest.mark.asyncio
async def test_a_write_still_in_flight_when_its_delivery_ends_is_passed_to_the_next_delivery() -> None:
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    late = _task()
    release_wait_reason_sink()  # the delivery ended with the write in flight
    assert not late.cancelled()  # a cancelled request may still be applied by the store, so it is left to finish

    _bound()  # the next delivery of the same record
    assert wait_reason.clearing_fields() == {"reason": None}  # it takes away what the late write may add

    graph.hold.set()
    await late
    assert graph.record["reason"] == WAITING_FOR_PARSING_CAPACITY  # it did land, after the delivery that made it
    assert wait_reason.clearing_fields() == {"reason": None}  # still owed: the run-end write has not been issued yet
    assert wait_reason.clearing_fields() == {"reason": None}  # still owed: the run-end write has not been issued yet
    assert wait_reason._late_writes == {}  # and is forgotten once done


@pytest.mark.asyncio
async def test_a_record_with_no_write_in_flight_starts_clean() -> None:
    _bound()
    assert wait_reason.clearing_fields() == {}


@pytest.mark.asyncio
async def test_a_predecessors_write_is_still_owed_a_clear_after_this_deliverys_own_settle() -> None:
    """The settle of this delivery's own write must not forget the earlier delivery's write that may still apply."""
    graph = _bound()
    gate = graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    late = _task()
    release_wait_reason_sink()

    graph.hold = None
    _bound(graph.record)  # next delivery, same record; the predecessor is still in flight
    await _written()
    await settle_wait_reason()  # this delivery's own write came and went
    assert graph.record["reason"] is None
    assert wait_reason.clearing_fields() == {"reason": None}  # the predecessor may still land after this

    gate.set()
    await late  # and it does
    assert wait_reason.clearing_fields() == {"reason": None}  # so the run-end write must take it away


@pytest.mark.asyncio
async def test_a_failing_store_is_logged_by_class_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    graph = _bound()
    graph.fail = True
    with caplog.at_level(logging.DEBUG, logger=wait_reason.logger.name):
        await _written()
    failure_line(caplog.records, "wait_reason.write_failed", "unavailable", logging.WARNING, "graph down")


@pytest.mark.asyncio
async def test_a_late_write_does_not_land_on_the_next_attempt_run_by_another_worker() -> None:
    """The next delivery may run in another process, which never hears of this one's late write (``_late_writes`` is
    per process), so its run-end write would not clear the text: the store must refuse the write instead."""
    graph = _bound()
    graph.hold = asyncio.Event()
    note_parsing_capacity_wait()
    await graph.entered.wait()
    late = _task()
    release_wait_reason_sink()
    wait_reason._late_writes.clear()  # what the other worker knows of it

    # That worker's attempt start: IN_PROGRESS again, with its own stamp, and no reason.
    graph.record.update({"indexingStatus": "IN_PROGRESS", "processingStartedAt": STARTED + 60_000, "reason": None})
    bind_wait_reason_sink("rec-1", graph, attempt_started_at=STARTED + 60_000)
    assert wait_reason.clearing_fields() == {}  # nothing it knows of to take away
    graph.hold.set()
    await late

    assert graph.record["reason"] is None


@pytest.mark.asyncio
async def test_no_sink_without_an_attempt_stamp() -> None:
    graph = _Graph({"indexingStatus": "IN_PROGRESS", "reason": None})
    bind_wait_reason_sink("rec-1", graph, attempt_started_at=None)

    note_parsing_capacity_wait()

    assert wait_reason._sink.get() is None
    assert graph.calls == []
