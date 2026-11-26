"""The abandoned knowledge base upload sweep: what it hands to the stored-documents consumer, and how it pages."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.janitor.kb_abandoned_uploads import KbAbandonedUploads
from app.services.janitor.settings import HOUR_MS, RetentionSettings, TaskSettings
from app.services.janitor.task import JanitorContext

NOW = 1_000 * 24 * HOUR_MS
CUTOFF = NOW - 24 * HOUR_MS


def _ctx(graph, *, cursor=None, dry_run=False) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(),
        graph_provider=graph,
        config_service=MagicMock(),
        raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env={}),
        task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=cursor or {},
        attempts=MagicMock(),
        now_ms=NOW,
        logger=logging.getLogger("test"),
    )


def _graph(*, orgs=("o1",), linked=frozenset()) -> MagicMock:
    graph = MagicMock()

    async def _orgs(*, active, raise_on_error, is_external=False) -> list[dict]:
        return [] if is_external else [{"_key": o} for o in orgs]

    graph.get_all_orgs = AsyncMock(side_effect=_orgs)
    graph.get_linked_document_ids = AsyncMock(side_effect=lambda ids: {d for d in ids if d in linked})
    return graph


def _task(pages, producer=None) -> tuple[KbAbandonedUploads, MagicMock, MagicMock]:
    storage = MagicMock()
    storage.page_kb_uploads = AsyncMock(side_effect=list(pages))
    producer = producer or MagicMock(send_messages=AsyncMock(side_effect=lambda topic, msgs: [True] * len(msgs)))
    task = KbAbandonedUploads(storage_factory=lambda ctx: storage, producer=lambda ctx: producer)
    return task, storage, producer


def _items(*ids) -> list[dict]:
    return [{"_id": i, "createdAt": 1, "awaitingDirectUpload": False, "tags": {}} for i in ids]


def _published_ids(producer) -> list[str]:
    out: list[str] = []
    for call in producer.send_messages.await_args_list:
        topic, messages = call.args
        assert topic == "record-events"
        for _key, event in messages:
            assert event["eventType"] == "deleteStoredDocuments"
            payload = event["payload"]
            assert payload["recheck"] == "anyLink"
            assert payload["reason"] == "abandonedUpload"
            assert "connectorId" not in payload
            out.extend(payload["documentIds"])
    return out


async def test_unlinked_old_uploads_published() -> None:
    task, storage, producer = _task([(_items("a", "b"), None)])
    result = await task.run_batch(_ctx(_graph()))
    assert sorted(_published_ids(producer)) == ["a", "b"]
    assert (result.processed, result.deleted, result.failed) == (2, 2, 0)
    kwargs = storage.page_kb_uploads.await_args.kwargs
    assert kwargs["created_before"] == CUTOFF
    assert kwargs["after"] is None


async def test_linked_uploads_kept() -> None:
    task, _storage, producer = _task([(_items("a", "b", "c"), None)])
    result = await task.run_batch(_ctx(_graph(linked={"a", "c"})))
    assert _published_ids(producer) == ["b"]
    assert (result.deleted, result.skipped) == (1, 2)


async def test_graph_error_deletes_nothing() -> None:
    graph = _graph()
    graph.get_linked_document_ids = AsyncMock(side_effect=RuntimeError("graph down"))
    task, _storage, producer = _task([(_items("a"), None)])
    result = await task.run_batch(_ctx(graph))
    producer.send_messages.assert_not_awaited()
    assert result.failed == 1
    assert result.deleted == 0
    assert result.cursor is None


async def test_refused_publish_keeps_the_cursor() -> None:
    producer = MagicMock(send_messages=AsyncMock(return_value=[False]))
    task, _storage, _ = _task([(_items("a"), None)], producer=producer)
    result = await task.run_batch(_ctx(_graph()))
    assert result.failed == 1
    assert result.cursor is None


async def test_dry_run_publishes_nothing() -> None:
    task, _storage, producer = _task([(_items("a", "b"), None)])
    result = await task.run_batch(_ctx(_graph(), dry_run=True))
    producer.send_messages.assert_not_awaited()
    assert result.deleted == 2


async def test_first_cycle_starts_at_zero() -> None:
    task, storage, _ = _task([([], None)])
    await task.run_batch(_ctx(_graph()))
    assert storage.page_kb_uploads.await_args.kwargs["created_after"] == 0


async def test_window_advances_checked_through() -> None:
    task, storage, _ = _task([([], None), ([], None)])
    result = await task.run_batch(_ctx(_graph(orgs=("o1", "o2"))))
    assert result.more is True
    assert result.cursor["checkedThrough"] == {"o1": CUTOFF}
    assert result.cursor["orgIndex"] == 1
    last = await task.run_batch(_ctx(_graph(orgs=("o1", "o2")), cursor=result.cursor))
    assert last.more is False
    assert last.cursor["checkedThrough"] == {"o1": CUTOFF, "o2": CUTOFF}
    assert last.cursor["orgIds"] == []
    # The next cycle looks again from an hour before where the last one stopped.
    task2, storage2, _ = _task([([], None)])
    await task2.run_batch(_ctx(_graph(orgs=("o1",)), cursor=last.cursor))
    assert storage2.page_kb_uploads.await_args.kwargs["created_after"] == CUTOFF - HOUR_MS


async def test_pages_of_one_org_share_the_cutoff_and_continue_after_the_last_row() -> None:
    nxt = {"afterPath": "p", "afterId": "a" * 24}
    task, storage, _ = _task([(_items("a"), nxt)])
    first = await task.run_batch(_ctx(_graph()))
    assert first.more is True
    assert first.cursor["after"] == nxt
    assert first.cursor["cutoff"] == CUTOFF
    assert "o1" not in first.cursor["checkedThrough"]

    task2, storage2, _ = _task([([], None)])
    later = _ctx(_graph(), cursor=first.cursor)
    later.now_ms = NOW + 5 * HOUR_MS
    done = await task2.run_batch(later)
    kwargs = storage2.page_kb_uploads.await_args.kwargs
    assert kwargs["after"] == nxt
    assert kwargs["created_before"] == CUTOFF
    assert done.cursor["checkedThrough"] == {"o1": CUTOFF}


async def test_no_graph_raises() -> None:
    task, _storage, _ = _task([])
    with pytest.raises(RuntimeError):
        await task.run_batch(_ctx(None))
