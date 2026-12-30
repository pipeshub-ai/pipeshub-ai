"""The Slack connectors' chat-author backfill runs beside the sync: it pages until the connector is stamped, stops when another
process holds it, and stops on a failed page, said once, leaving the cursor for the next start."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.sources.slack.common import chat_author_backfill as runner


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "PAGE_PAUSE_SECONDS", 0)


def _graph(*answers: object) -> MagicMock:
    graph = MagicMock()
    graph.backfill_chat_authors = AsyncMock(side_effect=list(answers))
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


async def test_a_failed_page_is_said_once_and_ends_the_run() -> None:
    graph = _graph(False, RuntimeError("store down"))
    with patch.object(runner.error_class, "log_failure") as said:
        await _run(graph, logging.getLogger("t"))
    assert graph.backfill_chat_authors.await_count == 2
    said.assert_called_once()
    assert said.call_args.args[1] == "chat_authors.page_failed"
    assert said.call_args.kwargs["include_error_text"] is False


async def test_a_second_start_while_one_runs_starts_nothing() -> None:
    gate = asyncio.Event()

    async def page(*_args: object, **_kwargs: object) -> bool:
        await gate.wait()
        return True

    graph = MagicMock()
    graph.backfill_chat_authors = AsyncMock(side_effect=page)
    first = runner.start_chat_author_backfill(graph, "org-1", "app-2", logging.getLogger("t"))
    assert runner.start_chat_author_backfill(graph, "org-1", "app-2", logging.getLogger("t")) is None
    gate.set()
    await first
    assert graph.backfill_chat_authors.await_count == 1


def test_a_store_that_is_not_a_graph_starts_nothing() -> None:
    assert runner.start_chat_author_backfill(None, "org-1", "app-3", logging.getLogger("t")) is None
