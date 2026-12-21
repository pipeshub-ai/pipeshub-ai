"""A failure in the consume loop says what it was: its type and stack, not only its text.

An indexing service restart was preceded by ``Error in consume_messages loop:`` with nothing after the colon: the
exception (a timeout) had no text, and the line logged only that, so nothing said what failed or where.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from tests.support.log_capture import logged_line
from tests.unit.services.messaging.test_redis_read_phase_parse_failure import (
    LOGGER,
    Sink,
    _consumer,
    _wired,
)

if TYPE_CHECKING:
    import pytest


async def test_a_loop_error_without_text_is_logged_with_its_type_and_stack(caplog: pytest.LogCaptureFixture) -> None:
    consumer = _consumer(Sink())
    await _wired(consumer, [])
    consumer._drain_pending = AsyncMock(return_value=False)
    reads = 0

    async def read(*_a: object, **_k: object) -> list:
        nonlocal reads
        reads += 1
        if reads > 1:
            consumer.running = False
            return []
        raise TimeoutError

    consumer._xreadgroup_grouped = read  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        await asyncio.wait_for(consumer._consume_loop(), timeout=10)

    line = logged_line(caplog.records, logging.ERROR, "Error in consume_messages loop")
    assert line.getMessage().startswith("Error in consume_messages loop"), "the words existing searches and alerts match stay in the message"
    assert "TimeoutError" in line.getMessage(), "in the line itself, not only in its stack"
    assert line.exc_info is not None and line.exc_info[0] is TimeoutError, "the stack says where it came from"
