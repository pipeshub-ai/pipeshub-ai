"""A run ends its record only while the record holds the copy the run started from (``run_copy``)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.events import events as events_module
from app.events.events import EventProcessor
from app.events.processor import Processor
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.indexing import run_copy
from app.modules.indexing.record_diagnostics import write_with_revision_rule
from app.modules.indexing.run_copy import RecordLeftCopy
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Graph:
    """One stored record; ``lost`` applies a write but answers that nothing matched, as a retried statement does."""

    def __init__(self, **doc: object) -> None:
        self.doc: dict | None = {"_key": "r1", **doc}
        self.lost = False

    async def get_document(self, _key: str, _collection: str, **_: object) -> dict | None:
        return dict(self.doc) if self.doc is not None else None

    async def update_node(self, _key: str, _collection: str, fields: dict) -> bool:
        if self.doc is None:
            return False
        self.doc.update(fields)
        return True

    async def update_node_fields_if_match(self, key: str, collection: str, fields: dict, expected: dict) -> bool:
        if self.doc is None or any(self.doc.get(k) != v for k, v in expected.items()):
            return False
        await self.update_node(key, collection, fields)
        return not self.lost


@pytest.fixture(autouse=True)
def _no_run() -> Iterator[None]:
    token = run_copy._run.set(None)
    yield
    run_copy._run.reset(token)


@pytest.fixture
def no_scope_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fence around records that share a copy needs an organisation and more of the graph; it is not under test."""
    monkeypatch.setattr(events_module, "scope_fields_enabled", lambda: False)


async def test_the_record_read_after_the_download_must_hold_the_copy_read_before_it() -> None:
    run_copy.begin("r1", {"virtualRecordId": "X"})
    run_copy.enter("r1", {"virtualRecordId": "X"})
    with pytest.raises(RecordLeftCopy):
        run_copy.enter("r1", {"virtualRecordId": "Y"})  # the second download of one delivery is held to it too


async def test_a_run_without_a_download_starts_from_the_record_as_it_is_read() -> None:
    run_copy.enter("r1", {"virtualRecordId": "X"})
    run_copy.enter("r1", {"virtualRecordId": "Y"})
    assert run_copy.held("r1").vrid == "Y" and run_copy.held("r2") is None


async def test_a_move_applies_only_from_the_copy_held_and_is_seen_outside_its_task() -> None:
    graph = _Graph(virtualRecordId=None)
    run_copy.begin("r1", graph.doc)
    assert await asyncio.create_task(run_copy.write_while_held(graph, "r1", {"virtualRecordId": "X"}))
    assert run_copy.held("r1").vrid == "X"
    graph.doc["virtualRecordId"] = "dropped"
    with pytest.raises(RecordLeftCopy):
        await run_copy.write_while_held(graph, "r1", {"virtualRecordId": "Z"})
    assert graph.doc["virtualRecordId"] == "dropped"


async def test_a_move_whose_answer_was_lost_stands_and_a_deleted_record_is_not_one_that_left() -> None:
    graph = _Graph(virtualRecordId="X")
    run_copy.begin("r1", graph.doc)
    graph.lost = True
    assert await run_copy.write_while_held(graph, "r1", {"virtualRecordId": "Z"}) is True
    graph.doc = None
    assert await run_copy.write_while_held(graph, "r1", {"virtualRecordId": "W"}) is False


async def test_the_same_copy_with_another_status_is_not_this_write() -> None:
    """Another delivery moved the record to the same copy but has not indexed it."""
    graph = _Graph(virtualRecordId="X", indexingStatus="IN_PROGRESS")
    run_copy.begin("r1", graph.doc)
    graph.doc["virtualRecordId"] = "Z"
    with pytest.raises(RecordLeftCopy):
        await run_copy.write_while_held(graph, "r1", {"virtualRecordId": "Z", "indexingStatus": "COMPLETED"})


def test_a_refused_run_is_handed_back_and_no_attempt_is_counted() -> None:
    error = RecordLeftCopy("r1")
    assert isinstance(error, RequeueWithoutAttempt) and isinstance(error, IndexingError)
    assert not error.pauses_consumer and "r1" in str(error)
    assert MessageErrorClassifier.classify_by_exception(error) == MessageErrorType.TRANSIENT


async def test_outside_a_run_the_write_is_a_plain_update() -> None:
    graph = _Graph(virtualRecordId="X")
    assert await run_copy.write_while_held(graph, "r1", {"reason": None})


@pytest.mark.parametrize("stored_rev", ["rev-1", "rev-0", None])
async def test_a_write_of_the_revision_applies_only_on_the_copy_expected(stored_rev: str | None) -> None:
    graph = _Graph(virtualRecordId="Y", contentRev=stored_rev)
    fields = {"contentRev": "rev-1", "indexingStatus": "COMPLETED"}
    assert not await write_with_revision_rule(graph, "r1", "records", fields, {"virtualRecordId": "X"})
    assert "indexingStatus" not in graph.doc
    assert await write_with_revision_rule(graph, "r1", "records", fields, {"virtualRecordId": "Y"})


@pytest.mark.usefixtures("no_scope_fence")
@pytest.mark.parametrize("fields", [{"md5Checksum": "m"}, {"indexingStatus": "QUEUED"}, {"virtualRecordId": "Z"}, {"indexingStatus": "COMPLETED"},
                                    {"indexingStatus": "COMPLETED", "contentRev": "rev-1"}, {"indexingStatus": "EMPTY"}])
async def test_the_event_processors_writes_are_refused_for_a_record_that_left(fields: dict) -> None:
    graph = _Graph(virtualRecordId="X")
    processor = EventProcessor(MagicMock(), MagicMock(), graph, MagicMock())
    run_copy.begin("r1", graph.doc)
    graph.doc["virtualRecordId"] = "dropped"
    with pytest.raises(RecordLeftCopy):
        await processor.update_record_fields({"_key": "r1", "virtualRecordId": "X"}, fields)
    assert graph.doc == {"_key": "r1", "virtualRecordId": "dropped"}


@pytest.mark.usefixtures("no_scope_fence")
async def test_a_stale_run_does_not_start_an_attempt_on_a_record_that_left() -> None:
    graph = _Graph(virtualRecordId="X", indexingStatus="NOT_STARTED")
    graph.write_attempt_start = AsyncMock(return_value=False)
    processor = EventProcessor(MagicMock(), MagicMock(), graph, MagicMock())
    run_copy.begin("r1", graph.doc)
    graph.doc["virtualRecordId"] = "dropped"
    with pytest.raises(RecordLeftCopy):
        await processor.mark_record_status({"_key": "r1", "virtualRecordId": "X"}, ProgressStatus.IN_PROGRESS)
    assert graph.write_attempt_start.await_args.kwargs == {"expected": {"virtualRecordId": "X"}}


@pytest.mark.usefixtures("no_scope_fence")
async def test_a_started_attempt_ends_the_run_s_right_over_a_switched_off_record() -> None:
    graph = _Graph(virtualRecordId="X", indexingStatus="AUTO_INDEX_OFF")
    graph.write_attempt_start = AsyncMock(return_value=True)
    processor = EventProcessor(MagicMock(), MagicMock(), graph, MagicMock())
    run_copy.begin("r1", graph.doc)
    assert not run_copy.switched_off_since("r1", graph.doc)
    await processor.mark_record_status({"_key": "r1", "virtualRecordId": "X"}, ProgressStatus.IN_PROGRESS)
    assert run_copy.switched_off_since("r1", graph.doc)


@pytest.mark.usefixtures("no_scope_fence")
async def test_an_attach_that_fails_after_the_drop_does_not_put_the_old_copy_back() -> None:
    graph = _Graph(virtualRecordId="twin")
    processor = EventProcessor(MagicMock(), MagicMock(), graph, MagicMock())
    run_copy.begin("r1", graph.doc)
    graph.doc["virtualRecordId"] = "dropped"
    assert await processor._restore_identity_after_failed_attach("r1", {"virtualRecordId": "before"}, None) is False
    assert graph.doc["virtualRecordId"] == "dropped"


async def test_a_page_read_as_empty_before_the_drop_is_not_marked_empty() -> None:
    graph = _Graph(virtualRecordId="X", indexingStatus="NOT_STARTED")
    host = SimpleNamespace(graph_provider=graph, sink_orchestrator=AsyncMock(), indexing_pipeline=AsyncMock(), logger=MagicMock())
    run_copy.begin("r1", graph.doc)
    graph.doc["virtualRecordId"] = "dropped"
    with pytest.raises(RecordLeftCopy):
        await Processor._mark_record(host, "r1", ProgressStatus.EMPTY)
    assert graph.doc["indexingStatus"] == "NOT_STARTED"
