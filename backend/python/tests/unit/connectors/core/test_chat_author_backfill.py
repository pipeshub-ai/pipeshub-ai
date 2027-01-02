"""The chat-author backfill runs beside a chat connector's sync: it pages until the connector is stamped, stops when another
process holds it, and stops on a failed page, said once, leaving the cursor for the next start."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor import chat_author_backfill as runner
from app.utils.error_class import level_for
from tests.support.log_capture import failure_line


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "PAGE_PAUSE_SECONDS", 0)


def _graph(*answers: object, stamp: int | None = None, unmarked: bool | Exception = True) -> MagicMock:
    graph = MagicMock()
    graph.backfill_chat_authors = AsyncMock(side_effect=list(answers))
    graph.get_chat_author_stamps = AsyncMock(return_value={"app-1": stamp})
    graph.chat_records_unmarked = AsyncMock(side_effect=unmarked if isinstance(unmarked, Exception) else None,
                                            return_value=unmarked)
    graph.batch_update_nodes = AsyncMock(return_value=True)
    return graph


async def _run(graph: MagicMock, logger: logging.Logger) -> None:
    task = runner.start_chat_author_backfill(graph, "org-1", "app-1", logger)
    assert task is not None
    await task


async def test_it_pages_until_the_connector_is_stamped() -> None:
    graph = _graph(False, False, True)
    await _run(graph, logging.getLogger("t"))
    assert graph.backfill_chat_authors.await_count == 3
    graph.backfill_chat_authors.assert_awaited_with("org-1", "app-1", limit=runner.CHAT_AUTHORS_PAGE_SIZE)


async def test_it_stops_when_another_process_holds_the_connector() -> None:
    graph = _graph(False, None)
    await _run(graph, logging.getLogger("t"))
    assert graph.backfill_chat_authors.await_count == 2


async def test_a_failed_page_is_said_once_and_ends_the_run(caplog: pytest.LogCaptureFixture) -> None:
    graph = _graph(False, RuntimeError("SECRET-store-text"))
    with caplog.at_level(logging.DEBUG, logger="chat-authors-t"):
        await _run(graph, logging.getLogger("chat-authors-t"))
    assert graph.backfill_chat_authors.await_count == 2
    fields = failure_line(caplog.records, "chat_authors.page_failed", "internal", level_for("internal"), "SECRET-store-text",
                          handler="_run")
    assert fields.get("app_id") == "app-1" and fields.get("pages") == 1


async def test_a_second_start_while_one_runs_starts_nothing() -> None:
    gate = asyncio.Event()

    async def page(*_args: object, **_kwargs: object) -> bool:
        await gate.wait()
        return True

    graph = _graph()
    graph.backfill_chat_authors = AsyncMock(side_effect=page)
    first = runner.start_chat_author_backfill(graph, "org-1", "app-2", logging.getLogger("t"))
    assert runner.start_chat_author_backfill(graph, "org-1", "app-2", logging.getLogger("t")) is None
    gate.set()
    await first
    assert graph.backfill_chat_authors.await_count == 1


def test_a_store_that_is_not_a_graph_starts_nothing() -> None:
    assert runner.start_chat_author_backfill(None, "org-1", "app-3", logging.getLogger("t")) is None


async def test_the_processor_starts_it_on_its_own_graph_and_org() -> None:
    """Connectors start the backfill through the processor and never hold a graph provider of their own."""
    from app.connectors.core.base.data_processor.data_source_entities_processor import DataSourceEntitiesProcessor

    graph = _graph(True)
    processor = object.__new__(DataSourceEntitiesProcessor)
    processor.data_store_provider = MagicMock(graph_provider=graph)
    processor.org_id, processor.logger = "org-1", logging.getLogger("t")
    processor.start_chat_author_backfill("app-4")
    task = runner._running[("org-1", "app-4")]
    await task
    graph.backfill_chat_authors.assert_awaited_once_with("org-1", "app-4", limit=runner.CHAT_AUTHORS_PAGE_SIZE)


async def test_a_copied_connector_whose_chat_records_are_all_marked_is_stamped() -> None:
    graph = _graph(False, True, unmarked=False)
    await _run(graph, logging.getLogger("t"))
    graph.chat_records_unmarked.assert_awaited_once_with("org-1", "app-1")
    graph.batch_update_nodes.assert_awaited_once_with(
        [{"id": "app-1", runner.CHAT_AUTHORS_VERSION_FIELD: runner.CHAT_AUTHORS_VERSION}], "apps")


async def test_a_chat_record_no_write_has_marked_keeps_the_copied_stamp() -> None:
    graph = _graph(True, unmarked=True)
    await _run(graph, logging.getLogger("t"))
    graph.batch_update_nodes.assert_not_awaited()


async def test_a_copied_connector_is_settled_without_paging_again() -> None:
    graph = _graph(stamp=runner.CHAT_AUTHORS_COPIED_VERSION, unmarked=False)
    await _run(graph, logging.getLogger("t"))
    graph.backfill_chat_authors.assert_not_awaited()
    graph.batch_update_nodes.assert_awaited_once()


async def test_a_stamped_connector_reads_nothing_more() -> None:
    graph = _graph(stamp=runner.CHAT_AUTHORS_VERSION)
    await _run(graph, logging.getLogger("t"))
    graph.backfill_chat_authors.assert_not_awaited()
    graph.chat_records_unmarked.assert_not_awaited()


async def test_a_failed_settle_read_is_said_once_and_leaves_the_copied_stamp(caplog: pytest.LogCaptureFixture) -> None:
    graph = _graph(stamp=runner.CHAT_AUTHORS_COPIED_VERSION, unmarked=RuntimeError("SECRET-store-text"))
    with caplog.at_level(logging.DEBUG, logger="chat-authors-t"):
        await _run(graph, logging.getLogger("chat-authors-t"))
    graph.batch_update_nodes.assert_not_awaited()
    fields = failure_line(caplog.records, "chat_authors.settle_failed", "internal", level_for("internal"), "SECRET-store-text",
                          handler="_settle")
    assert fields.get("app_id") == "app-1"


def test_the_record_query_asks_for_more_than_the_copy() -> None:
    assert runner.CHAT_AUTHORS_VERSION == runner.CHAT_AUTHORS_COPIED_VERSION + 1
