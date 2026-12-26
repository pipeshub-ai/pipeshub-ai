"""The indexing lifespan starts the record status refresh only while something listens to its counts (the ops exporter, when
it is on), and cancels it at shutdown."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app import platform_events
from app.indexing_main import lifespan
from app.modules.indexing.record_status_metrics import COUNTED
from tests.unit.test_indexing_main import _make_container, _make_graph_provider

if TYPE_CHECKING:
    from collections.abc import Iterator


def _patches(refresh: Any) -> Iterator[Any]:  # noqa: ANN401
    container = _make_container()
    container._graph_provider = _make_graph_provider()
    yield patch("app.indexing_main.get_initialized_container", new_callable=AsyncMock, return_value=container)
    yield patch("app.indexing_main.recover_in_progress_records", new_callable=AsyncMock)
    yield patch("app.indexing_main.start_kafka_consumers", new_callable=AsyncMock, return_value=[])
    yield patch("app.indexing_main.stop_kafka_consumers", new_callable=AsyncMock)
    yield patch("app.modules.indexing.record_status_metrics.refresh_record_status", refresh)


async def _serve(listening: bool, refresh: Any, running: asyncio.Event | None = None) -> tuple[Any, list[asyncio.Task]]:  # noqa: ANN401
    """Run the lifespan once; the record status task it held while serving, and the tasks by that name then."""
    app = MagicMock()
    app.state = MagicMock()
    patches = list(_patches(refresh))
    for p in patches:
        p.start()
    unsubscribe = platform_events.on(COUNTED, lambda *_: None) if listening else None
    try:
        async with lifespan(app):
            if running is not None:
                await running.wait()
            task = app.state.record_status_task
            named = [t for t in asyncio.all_tasks() if t.get_name() == "record-status-metrics"]
    finally:
        if unsubscribe is not None:
            unsubscribe()
        for p in reversed(patches):
            p.stop()
    return task, named


async def test_with_nobody_listening_no_count_is_ever_started() -> None:
    refresh = MagicMock()
    task, named = await _serve(False, refresh)
    assert task is None and named == []
    refresh.assert_not_called()


async def test_with_a_listener_the_refresh_runs_while_serving_and_is_cancelled_at_shutdown() -> None:
    started = asyncio.Event()

    async def refresh(*_args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    task, named = await _serve(True, refresh, started)
    assert named == [task]
    assert task.done() and task.cancelled()
