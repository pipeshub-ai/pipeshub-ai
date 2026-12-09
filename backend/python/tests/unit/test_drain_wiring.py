"""The two startup lines that switch the stop-notice re-send on are pinned: removing either one fails here.

The notice is installed by the parsing service's startup, and the retry tracker is bound to the event processor by the
indexing service's consumer startup. Everything else about the feature is tested against the pieces themselves; these
tests pin that the pieces are connected.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.messaging.config import MessageBrokerType
from tests.support.log_capture import failure_line


class _Stop(Exception):
    """Raised by a stub to end a startup right after the line under test."""


@pytest.mark.asyncio
async def test_the_parsing_startup_installs_the_shutdown_gate_with_the_stop_notice() -> None:
    from app.parsing_main import lifespan

    installed = MagicMock()
    with (
        patch("app.parsing_main.install_shutdown_gate", installed),
        patch("app.parsing_main._get_initialized_container", new=AsyncMock(side_effect=_Stop)),
        pytest.raises(_Stop),
    ):
        async with lifespan(MagicMock()):
            pass
    from app.services.parsing.drain import set_drain_notice

    installed.assert_called_once_with(on_stop=set_drain_notice)


@pytest.mark.asyncio
async def test_the_indexing_startup_binds_the_tracker_to_its_retry_manager() -> None:
    from app.indexing_main import start_kafka_consumers

    retry_manager = MagicMock(initialize=AsyncMock(), close=AsyncMock())
    bound = AsyncMock()
    container = MagicMock()
    with (
        patch("app.indexing_main.get_message_broker_type", return_value=MessageBrokerType.KAFKA),
        patch("app.indexing_main.MessagingUtils._get_redis_config", new=AsyncMock(return_value=MagicMock())),
        patch("app.indexing_main.MessagingFactory.create_retry_manager", return_value=retry_manager),
        patch(
            "app.indexing_main.MessagingUtils.create_record_consumer_config",
            new=AsyncMock(return_value=SimpleNamespace(group_id="g", topics=["t"])),
        ),
        patch("app.indexing_main._bind_drain_requeue_tracker", bound),
        patch("app.indexing_main._bind_fleet_state", new=AsyncMock(side_effect=_Stop)),
        pytest.raises(_Stop),
    ):
        await start_kafka_consumers(container)
    bound.assert_awaited_once()
    assert bound.await_args.args[1] is retry_manager


@pytest.mark.asyncio
async def test_the_binding_gives_the_event_processor_the_tracker() -> None:
    from app.indexing_main import _bind_drain_requeue_tracker

    processor = SimpleNamespace(drain_requeue_tracker=None)
    tracker = object()
    container = SimpleNamespace(_event_processor=None, event_processor=AsyncMock(return_value=processor))
    await _bind_drain_requeue_tracker(container, tracker, logging.getLogger("t"))
    assert processor.drain_requeue_tracker is tracker


@pytest.mark.asyncio
async def test_a_failed_binding_is_logged_without_the_error_text(caplog: pytest.LogCaptureFixture) -> None:
    from app.indexing_main import _bind_drain_requeue_tracker

    container = SimpleNamespace(_event_processor=None, event_processor=MagicMock(side_effect=RuntimeError("secret-detail")))
    with caplog.at_level(logging.WARNING):
        await _bind_drain_requeue_tracker(container, object(), logging.getLogger("t"))
    failure_line(caplog.records, "index.drain_tracker_bind_failed", "internal", logging.WARNING, "secret-detail")


def test_the_parsing_shutdown_joins_the_cut_parses_before_it_closes_what_they_write_through() -> None:
    # Kills: a shutdown that closes the fleet, pools and stores first, while a parse cut at the drain deadline is still
    # flushing its manifest through them (uvicorn does not track the child task that runs the clean-up).
    import ast
    import inspect

    from app import parsing_main

    tree = ast.parse(inspect.getsource(parsing_main.lifespan))
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef))
    calls = [
        (n.lineno, ast.unparse(n.func)) for n in ast.walk(func) if isinstance(n, ast.Call)
    ]
    yield_line = next(n.lineno for n in ast.walk(func) if isinstance(n, ast.Yield))
    join = [line for line, name in calls if name == "join_unwinding_parses"]
    closers = [line for line, name in calls if name in {"bind_fleet_redis", "shutdown_parse_pool", "shutdown_docling_pool", "governor.stop"}]
    assert len(join) == 1 and join[0] > yield_line
    assert closers and all(join[0] < line for line in closers if line > yield_line)
