"""Starting a connector's delete: of concurrent requests only one marks it DELETING and publishes."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from app.connectors.services import connector_delete_request
from app.connectors.services.connector_delete_request import (
    ConnectorBusyError,
    ConnectorLeftMarkedError,
    request_connector_delete,
)
from app.connectors.services.storage_release import (
    StorageReleaseIntentError,
    delete_was_unconfirmed,
    list_pending_storage_releases,
)
from app.services.graph_db.conditions import Cond, holds
from app.utils.store_deadline import store_timeout
from harness_core.testing.virtual_time import on_virtual_time
from tests.support.in_memory_config import InMemoryConfigService

log = logging.getLogger("test")


class _Graph:
    """One app node; the conditional write checks and writes in one step, as the providers' statements do."""

    def __init__(self, status: str | None) -> None:
        self.node: dict[str, Any] | None = {"_key": "c1", "type": "RSS"}
        if status is not None:
            self.node["status"] = status
        self.marks = 0

    async def update_nodes_if(self, collection: str, updates_by_key: dict, conditions: list[Cond]) -> list[str]:
        await asyncio.sleep(0)
        if self.node is None or not all(holds(c, self.node) for c in conditions):
            return []
        self.node.update(updates_by_key["c1"])
        self.marks += 1
        return ["c1"]

    async def update_node(self, key: str, collection: str, updates: dict) -> bool:
        await asyncio.sleep(0)
        assert self.node is not None
        self.node.update(updates)
        self.marks += 1
        return True

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        await asyncio.sleep(0)
        return dict(self.node) if self.node is not None else None

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict) -> bool:
        assert self.node is not None
        if any(self.node.get(field) != value for field, value in expected.items()):
            return False
        self.node.update(updates)
        return True


class _Producer:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, topic: str, message: dict, key: str | None = None) -> bool:
        await asyncio.sleep(0)
        self.sent.append(message["eventType"])
        return True


def _instance(status: str | None) -> dict[str, Any]:
    return {"_key": "c1", "type": "RSS", "status": status, "isActive": True}


async def _request(
    graph: _Graph, producer: _Producer, status: str | None, settings: InMemoryConfigService | None = None,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> bool | None:
    return await request_connector_delete(
        graph, producer, "o1", "c1", _instance(status), config_service=settings or InMemoryConfigService(), actor="u1", logger=log,
        recheck=recheck,
    )


async def test_of_three_concurrent_requests_one_marks_and_publishes() -> None:
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()
    # Each request read IDLE before any of them wrote.
    started = await asyncio.gather(*(_request(graph, producer, "IDLE", settings) for _ in range(3)))
    assert sorted(started) == [False, False, True]
    assert graph.marks == 1
    assert producer.sent.count("rss.delete") == 1
    assert producer.sent.count("appDisabled") == 1
    assert graph.node is not None and graph.node["status"] == "DELETING"
    # And only the one that marked it records a delete: a record always means a confirmed one.
    assert len(await list_pending_storage_releases(settings)) == 1


async def test_a_connector_with_no_status_is_marked_once() -> None:
    graph, producer = _Graph(None), _Producer()
    started = await asyncio.gather(*(_request(graph, producer, None) for _ in range(2)))
    assert sorted(started) == [False, True]
    assert producer.sent.count("rss.delete") == 1


async def test_a_status_a_sync_moved_meanwhile_is_read_again() -> None:
    graph, producer = _Graph("SYNCING"), _Producer()
    assert await _request(graph, producer, "IDLE") is True
    assert graph.node is not None and graph.node["status"] == "DELETING"
    assert producer.sent == ["appDisabled", "rss.delete"]


async def test_a_connector_already_deleting_is_neither_marked_nor_published() -> None:
    graph, producer = _Graph("DELETING"), _Producer()
    assert await _request(graph, producer, "DELETING") is False
    assert await _request(graph, producer, "IDLE") is False
    assert graph.marks == 0
    assert producer.sent == []


async def test_a_connector_already_gone_is_not_published() -> None:
    graph, producer = _Graph("IDLE"), _Producer()
    graph.node = None
    assert await _request(graph, producer, "IDLE") is False
    assert producer.sent == []


async def test_a_delete_is_recorded_before_any_event_goes_out() -> None:
    graph, settings, seen = _Graph("IDLE"), InMemoryConfigService(), []

    class _Watching(_Producer):
        async def send_message(self, topic: str, message: dict, key: str | None = None) -> bool:
            seen.append(len(await list_pending_storage_releases(settings)))
            return await super().send_message(topic, message, key)

    assert await _request(graph, _Watching(), "IDLE", settings) is True
    assert seen == [1, 1]


def _then_cancelled(call: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[None]]:
    async def cancelled(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 - whatever the call takes
        await call(*args, **kwargs)
        raise asyncio.CancelledError
    return cancelled


async def _refuse() -> None:
    raise ValueError("somebody was given it")


async def test_a_refused_recheck_clears_the_mark_and_sends_nothing() -> None:
    graph, producer, settings, seen = _Graph("IDLE"), _Producer(), InMemoryConfigService(), []

    async def recheck() -> None:
        assert graph.node is not None
        seen.append(graph.node["status"])
        await _refuse()

    with pytest.raises(ValueError, match="somebody"):
        await _request(graph, producer, "IDLE", settings, recheck)
    assert seen == ["DELETING"]
    assert graph.node is not None and graph.node["status"] is None
    assert producer.sent == []
    assert await list_pending_storage_releases(settings) == []


async def test_the_mark_is_cleared_once_a_store_that_was_away_answers_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_delete_request, "_CLEAR_RETRY_SECONDS", (0, 0))
    graph, producer, clear, failures = _Graph("IDLE"), _Producer(), _Graph.update_node_fields_if_match, [1, 2]

    async def away_at_first(*args: object) -> bool:
        if failures:
            failures.pop()
            raise ConnectionError("the store is away")
        return await clear(graph, *args)

    async def recheck() -> None:
        raise ConnectionError("the store is away")
    monkeypatch.setattr(graph, "update_node_fields_if_match", away_at_first)
    with pytest.raises(ConnectionError):
        await _request(graph, producer, "IDLE", recheck=recheck)
    assert graph.node["status"] is None
    assert not failures and producer.sent == []


async def test_a_refused_recheck_leaves_the_mark_of_a_newer_delete() -> None:
    graph = _Graph("IDLE")

    async def recheck() -> None:
        assert graph.node is not None
        graph.node["updatedAtTimestamp"] += 1
        await _refuse()

    with pytest.raises(ValueError, match="somebody"):
        await _request(graph, _Producer(), "IDLE", recheck=recheck)
    assert graph.node is not None and graph.node["status"] == "DELETING"


async def test_a_request_that_is_cancelled_during_the_recheck_clears_the_mark() -> None:
    graph, producer = _Graph("IDLE"), _Producer()

    async def recheck() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _request(graph, producer, "IDLE", recheck=recheck)
    assert graph.node is not None and graph.node["status"] is None
    assert producer.sent == []


async def test_a_request_that_is_cancelled_while_it_marks_clears_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()
    monkeypatch.setattr(graph, "update_nodes_if", _then_cancelled(graph.update_nodes_if))
    with pytest.raises(asyncio.CancelledError):
        await _request(graph, producer, "IDLE", settings)
    assert graph.node is not None and graph.node["status"] is None
    assert producer.sent == [] and await list_pending_storage_releases(settings) == []


@pytest.mark.parametrize("cancelled_at", ["record", "appDisabled"])
async def test_a_request_that_is_cancelled_once_the_recheck_passed_stays_confirmed(
    monkeypatch: pytest.MonkeyPatch, cancelled_at: str,
) -> None:
    """The mark and the record are what the storage-release loop finishes the delete by."""
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()

    async def recheck() -> None:
        pass

    if cancelled_at == "record":
        record = _then_cancelled(connector_delete_request.record_pending_storage_release)
        monkeypatch.setattr(connector_delete_request, "record_pending_storage_release", record)
    else:
        monkeypatch.setattr(producer, "send_message", _then_cancelled(producer.send_message))
    with pytest.raises(asyncio.CancelledError):
        await _request(graph, producer, "IDLE", settings, recheck)
    assert graph.node is not None and graph.node["status"] == "DELETING"
    assert "rss.delete" not in producer.sent
    assert len(await list_pending_storage_releases(settings)) == 1


@pytest.mark.parametrize("ended_by", ["a refusal", "a cancel"])
async def test_a_refused_delete_whose_mark_stays_records_and_sends_nothing(ended_by: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The storage-release loop clears a mark whose request said that it was not confirmed yet."""
    monkeypatch.setattr(connector_delete_request, "_CLEAR_RETRY_SECONDS", (0, 0))
    graph, producer, settings, tries = _Graph("IDLE"), _Producer(), InMemoryConfigService(), []

    async def away(*_: object, **__: object) -> bool:
        tries.append(1)
        raise ConnectionError("the store is away")

    async def cancelled() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(graph, "update_node_fields_if_match", away)
    refused = ended_by == "a refusal"
    with pytest.raises(ConnectorLeftMarkedError if refused else asyncio.CancelledError) as ended:
        await _request(graph, producer, "IDLE", settings, _refuse if refused else cancelled)
    assert isinstance(ended.value.__cause__, ValueError) is refused
    assert graph.node is not None and graph.node["status"] == "DELETING"
    assert len(tries) == 3 and producer.sent == []
    assert await list_pending_storage_releases(settings) == []
    assert await delete_was_unconfirmed(settings, "o1", "c1")


async def test_a_delete_that_cannot_be_noted_as_unconfirmed_marks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    graph, settings = _Graph("IDLE"), InMemoryConfigService()
    monkeypatch.setattr(settings, "set_config", AsyncMock(return_value=False))
    with pytest.raises(StorageReleaseIntentError):
        await _request(graph, _Producer(), "IDLE", settings, _refuse)
    assert graph.marks == 0


async def test_a_request_that_is_cancelled_while_the_delete_event_goes_out_keeps_the_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """The event may have been sent, and then the connector is deleted."""
    graph, producer = _Graph("IDLE"), _Producer()
    send = producer.send_message

    async def cancelled(topic: str, message: dict, key: str | None = None) -> bool:
        await send(topic, message, key)
        if message["eventType"] == "rss.delete":
            raise asyncio.CancelledError
        return True

    monkeypatch.setattr(producer, "send_message", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _request(graph, producer, "IDLE")
    assert graph.node is not None and graph.node["status"] == "DELETING"


@pytest.mark.parametrize("fails_at", ["recheck", "record"])
async def test_the_mark_is_cleared_when_the_requests_task_group_is_cancelled_while_the_store_is_slow(
    monkeypatch: pytest.MonkeyPatch, fails_at: str,
) -> None:
    """As under an HTTP middleware: the task group cancels the request again at every wait, the clean-up's included."""
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()
    clear, reached = graph.update_node_fields_if_match, asyncio.Event()

    async def slow_clear(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 - whatever the call takes
        reached.set()
        for _ in range(20):
            await asyncio.sleep(0)
        return await clear(*args, **kwargs)

    async def recheck() -> None:
        if fails_at == "recheck":
            reached.set()
            await asyncio.Event().wait()

    async def refused(*_: object, **__: object) -> None:
        raise ConnectionError("the settings store is away")

    monkeypatch.setattr(graph, "update_node_fields_if_match", slow_clear)
    monkeypatch.setattr(connector_delete_request, "record_pending_storage_release", refused)
    went_on = False

    async def request() -> None:
        nonlocal went_on
        await _request(graph, producer, "IDLE", settings, recheck)
        went_on = True

    async with anyio.create_task_group() as group:
        group.start_soon(request)
        await reached.wait()
        group.cancel_scope.cancel()

    # The group has ended, so nothing of the request runs any more: the clean-up was awaited, not left behind.
    assert graph.node is not None and graph.node["status"] is None
    assert not went_on


class _TimedOutError(Exception):
    """What a store's client raises once the server ended the statement at its limit and rolled it back."""

    log_error_class = "timeout"


@pytest.mark.parametrize("held_for", ["the mark", "the clearing of the mark"])
async def test_a_connector_held_by_another_write_keeps_nobody_waiting(held_for: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_delete_request, "REQUEST_WAIT_SECONDS", 0.2)
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()
    limits: list[float | None] = []

    async def held(*_: object) -> None:
        limits.append(store_timeout(None))
        await asyncio.sleep(limits[-1] or 0)
        raise _TimedOutError

    recheck = None
    if held_for == "the mark":
        graph.update_nodes_if = held  # type: ignore[method-assign]
    else:
        graph.update_node_fields_if_match = held  # type: ignore[method-assign]
        monkeypatch.setattr(connector_delete_request, "_CLEAR_RETRY_SECONDS", (0, 0))

        async def recheck() -> None:
            raise RuntimeError("an agent uses it now")

    asked = _request(graph, producer, "IDLE", settings, recheck)
    if held_for == "the mark":
        with pytest.raises(ConnectorBusyError):
            await asked
        assert len(limits) == 1  # it does not wait for the same lock again to clear a mark that was rolled back
        assert graph.node == {"_key": "c1", "type": "RSS", "status": "IDLE"}
        assert producer.sent == [] and await list_pending_storage_releases(settings) == []
    else:
        with pytest.raises(ConnectorLeftMarkedError):
            await asked
        assert producer.sent == []
    assert all(limit is not None and limit <= 0.2 for limit in limits)
    assert store_timeout(None) is None


@pytest.mark.parametrize("failure", [TimeoutError, _TimedOutError], ids=["this side gave up", "a second try met a lock"])
async def test_a_mark_that_was_written_unanswered_is_cleared(failure: type[Exception]) -> None:
    graph = _Graph("IDLE")
    write = graph.update_nodes_if

    async def written_unanswered(*args: Any) -> None:  # noqa: ANN401
        await write(*args)
        raise failure

    graph.update_nodes_if = written_unanswered  # type: ignore[method-assign]
    with pytest.raises(ConnectorBusyError):
        await _request(graph, _Producer(), "IDLE")
    assert graph.node is not None and graph.node["status"] is None


@on_virtual_time
async def test_a_graph_that_never_answers_ends_the_wait() -> None:
    graph = _Graph("IDLE")

    async def silent(*_: object) -> None:
        await asyncio.Event().wait()

    clear, graph.update_node_fields_if_match = graph.update_node_fields_if_match, silent  # type: ignore[method-assign]
    unmarked = await asyncio.wait_for(connector_delete_request._unmark(graph, "c1", 1, logging.getLogger("t")), 60)
    assert unmarked is None
    graph.update_node_fields_if_match = clear  # type: ignore[method-assign]
    graph.update_nodes_if = silent  # type: ignore[method-assign]
    with pytest.raises(ConnectorBusyError):
        await asyncio.wait_for(_request(graph, _Producer(), "IDLE"), 60)
    assert graph.node == {"_key": "c1", "type": "RSS", "status": "IDLE"}


async def test_a_request_cancelled_while_it_reads_whether_it_marked_still_clears_the_mark() -> None:
    graph, reading = _Graph("IDLE"), asyncio.Event()
    write, read = graph.update_nodes_if, graph.get_document

    async def written_unanswered(*args: Any) -> None:  # noqa: ANN401
        await write(*args)
        raise _TimedOutError

    async def slow_read(*args: Any, **kwargs: Any) -> dict | None:  # noqa: ANN401
        reading.set()
        for _ in range(20):
            await asyncio.sleep(0)
        return await read(*args, **kwargs)

    graph.update_nodes_if, graph.get_document = written_unanswered, slow_read  # type: ignore[method-assign]
    async with anyio.create_task_group() as group:
        group.start_soon(_request, graph, _Producer(), "IDLE")
        await reading.wait()
        group.cancel_scope.cancel()
    assert graph.node is not None and graph.node["status"] is None


@pytest.mark.parametrize("rechecks", [True, False])
async def test_a_mark_nobody_can_tell_of_is_not_a_delete_before_the_recheck(rechecks: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_delete_request, "_CLEAR_RETRY_SECONDS", (0,))
    graph, producer, settings = _Graph("IDLE"), _Producer(), InMemoryConfigService()

    async def away(*_: object, **__: object) -> None:
        raise ConnectionError("the store is away")

    graph.update_nodes_if = graph.update_node_fields_if_match = away  # type: ignore[method-assign]
    if rechecks:
        with pytest.raises(ConnectorLeftMarkedError):
            await _request(graph, producer, "IDLE", settings, _refuse)
        assert producer.sent == []
    else:
        assert await _request(graph, producer, "IDLE", settings) is None
        assert producer.sent == ["rss.delete"]
