"""A record whose parse waits for a parsing slot says so while it is IN_PROGRESS, driven through the real event processor."""
from __future__ import annotations

import asyncio
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.indexing.embed_resume import cleared_fields
from app.modules.indexing.parse_now_marker import ParseNowRun, begin_run, end_run
from app.services.parsing import wait_reason
from app.services.parsing.wait_reason import note_parsing_capacity_wait
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY
from tests.unit.attempt_start import attempt_start_via
from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_data,
    _make_event_processor,
    _make_parse_result,
)

STORED_REASON = "Automatic indexing is off for this connector."


def _graph(record: dict[str, Any]) -> MagicMock:
    """A graph over one stored record: plain writes merge, conditional writes check what they expect."""
    graph = MagicMock()
    graph.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(record))
    graph.get_departments = AsyncMock(return_value=[])
    graph.batch_upsert_nodes = AsyncMock(return_value=True)
    graph.batch_update_nodes = AsyncMock(return_value=True)
    graph.find_duplicate_records = AsyncMock(return_value=[])
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])  # nobody else holds its id

    async def update_node(_key, _collection, fields) -> bool:
        record.update(fields)
        return True

    async def if_match(_key, _collection, updates, expected) -> bool:
        if any(record.get(k) != v for k, v in expected.items()):
            return False
        record.update(updates)
        return True

    graph.update_node = AsyncMock(side_effect=update_node)
    graph.update_node_fields_if_match = AsyncMock(side_effect=if_match)
    graph.write_attempt_start = attempt_start_via(graph)
    return graph


def _record(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "_key": "rec-1", "orgId": "org-1", "recordName": "test.pdf", "recordType": "FILE", "indexingStatus": "NOT_STARTED",
        "mimeType": "application/pdf", "connectorName": None, "origin": "UPLOAD", "externalRecordId": "ext-rec-1",
        "connectorId": "connector-1", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **extra,
    }


def _processor(record: dict[str, Any], parse) -> Any:  # noqa: ANN401
    parsing_client = MagicMock()
    parsing_client.circuit_open = False
    parsing_client.parse = AsyncMock(side_effect=parse)
    extraction_client = MagicMock()
    extraction_client.classify = AsyncMock(return_value=None)
    return _make_event_processor(
        parsing_client=parsing_client, extraction_client=extraction_client, sink_orchestrator=_indexing_sink(),
        graph_provider=_graph(record),
    )


async def _drain(ep) -> None:
    async for _ in ep.on_event(_make_event_data()):
        pass


def _waiting_then(outcome):  # noqa: ANN202
    """A parse that waits on a 429 (as the client's callback reports it), looks at the record, then ends as told."""
    seen: list[Any] = []

    async def parse(**_kwargs: Any) -> Any:  # noqa: ANN401
        note_parsing_capacity_wait()
        await asyncio.sleep(0.01)
        seen.append(parse.record.get("reason"))
        return outcome()

    return parse, seen


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_in_progress_then_cleared() -> None:
    record = _record()
    parse, seen = _waiting_then(_make_parse_result)
    parse.record = record
    ep = _processor(record, parse)

    await _drain(ep)

    assert seen == [WAITING_FOR_PARSING_CAPACITY]
    assert record["reason"] is None
    assert [c.args[2] for c in _reason_writes(ep)] == [{"reason": WAITING_FOR_PARSING_CAPACITY}, {"reason": None}]
    # Both hold only in the attempt this delivery started: the stamp its start write put on the record.
    assert record["processingStartedAt"] is not None
    assert {c.args[3]["processingStartedAt"] for c in _reason_writes(ep)} == {record["processingStartedAt"]}


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_store_only_untouched() -> None:
    record = _record(reason=STORED_REASON)
    parse, seen = _waiting_then(_make_parse_result)
    parse.record = record
    ep = _processor(record, parse)
    ep.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=[])

    begin_run(ParseNowRun(store_only=True, content_rev="rev"))
    try:
        await _drain(ep)
    finally:
        end_run()

    assert seen == [STORED_REASON]
    assert record["reason"] == STORED_REASON
    assert _reason_writes(ep) == []


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_error_no_late_write() -> None:
    record = _record()

    def boom() -> Any:  # noqa: ANN401
        raise RuntimeError("parser failed")

    parse, seen = _waiting_then(boom)
    parse.record = record
    ep = _processor(record, parse)
    ep.graph_provider.update_node_fields_if_match.side_effect = _slow(ep.graph_provider.update_node_fields_if_match.side_effect)

    with pytest.raises(RuntimeError):
        await _drain(ep)

    # The write landed before the error left the parse, and nothing wrote after the failure path could have.
    assert record["reason"] == WAITING_FOR_PARSING_CAPACITY  # landed before the error left the parse, not after
    assert len(_reason_writes(ep)) == 1
    await asyncio.sleep(0.05)
    assert len(_reason_writes(ep)) == 1


def _reason_writes(ep) -> list:
    return [c for c in ep.graph_provider.update_node_fields_if_match.await_args_list if "reason" in c.args[2]]


def _slow(inner):  # noqa: ANN202
    async def call(*args, **kwargs):  # noqa: ANN202
        await asyncio.sleep(0.05)  # still pending when the parse fails
        return await inner(*args, **kwargs)

    return call


class _FailingToClose:
    """An inner generator that ends at once and whose close fails: a cleanup step in on_event's finally that raises."""

    def __aiter__(self) -> _FailingToClose:
        return self

    async def __anext__(self) -> Any:  # noqa: ANN401
        raise StopAsyncIteration

    async def aclose(self) -> None:
        raise RuntimeError("cleanup failed")


def _release_target() -> Any:  # noqa: ANN401
    return wait_reason


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_sink_released() -> None:
    record = _record()

    async def parse(**_kwargs: Any) -> Any:  # noqa: ANN401
        note_parsing_capacity_wait()
        return _make_parse_result()

    await _drain(_processor(record, parse))

    assert _release_target()._sink.get() is None


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_sink_released_when_cleanup_raises() -> None:
    """The sink is let go first in the finally: a later cleanup step that raises cannot leave it bound."""
    record = _record()

    async def parse(**_kwargs: Any) -> Any:  # noqa: ANN401
        return _make_parse_result()

    ep = _processor(record, parse)
    wait_reason.bind_wait_reason_sink("rec-1", ep.graph_provider, attempt_started_at=1)  # bound by the delivery, which this stand-in skips
    with (
        patch.object(ep, "_dispatch_event", lambda *_a, **_k: _FailingToClose()),
        pytest.raises(RuntimeError),
    ):
        await _drain(ep)

    assert _release_target()._sink.get() is None


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_no_write_after_release() -> None:
    record = _record()

    async def parse(**_kwargs: Any) -> Any:  # noqa: ANN401
        return _make_parse_result()

    ep = _processor(record, parse)
    await _drain(ep)
    before = len(_reason_writes(ep))

    tasks = asyncio.all_tasks()
    note_parsing_capacity_wait()  # a wait after the delivery ended

    assert asyncio.all_tasks() == tasks  # nothing was scheduled
    assert len(_reason_writes(ep)) == before
    assert record.get("reason") is None


@pytest.mark.asyncio
@patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"})
async def test_late_write_cleared_at_run_end() -> None:
    """A wait write that is still pending when the parse ends is taken away by the write that ends the run, whether it
    lands before it (the run's end clears it) or after (the status guard refuses it)."""
    for landing in ("before_end", "after_end"):
        record = _record()

        async def parse(**_kwargs: Any) -> Any:  # noqa: ANN401
            note_parsing_capacity_wait()
            return _make_parse_result()

        ep = _processor(record, parse)
        real = ep.graph_provider.update_node_fields_if_match.side_effect

        wait_started, release = asyncio.Event(), asyncio.Event()
        wait_write_done = asyncio.Event()

        async def slow(key, collection, updates, expected, _real=real, _started=wait_started, _release=release, _done=wait_write_done):  # noqa: ANN202
            if updates.get("reason") != WAITING_FOR_PARSING_CAPACITY:
                return await _real(key, collection, updates, expected)
            _started.set()
            await _release.wait()
            try:
                return await _real(key, collection, updates, expected)
            finally:
                _done.set()

        ep.graph_provider.update_node_fields_if_match.side_effect = slow

        async def end_the_run(  # noqa: ANN202
            *_a: Any, _ep=ep, _landing=landing, _started=wait_started, _release=release, _done=wait_write_done, **_k: Any,  # noqa: ANN401
        ):
            await _started.wait()  # the settle gave up waiting meanwhile: the write is still held
            if _landing == "before_end":
                _release.set()
                await _done.wait()
            await _ep.graph_provider.update_node(
                "rec-1", "records", {"indexingStatus": "COMPLETED", **cleared_fields()},
            )
            if _landing == "after_end":
                _release.set()
                await _done.wait()

        ep.sink_orchestrator.index = AsyncMock(side_effect=end_the_run)
        with patch.object(wait_reason, "PENDING_WRITE_WAIT_S", 0.02):
            await _drain(ep)
        await wait_write_done.wait()

        assert record["indexingStatus"] == "COMPLETED", landing
        assert record.get("reason") is None, landing
