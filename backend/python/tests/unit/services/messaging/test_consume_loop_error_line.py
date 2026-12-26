"""A failure in the consume loop says what it was: its type and, once it escalates, its stack.

An indexing service restart was preceded by ``Error in consume_messages loop:`` with nothing after the colon: the
exception (a timeout) had no text, and the line logged only that, so nothing said what failed or where. The loop reads
again a second later, so each failure is a WARNING that names its type, and a run of them escalates to an ERROR that
carries the stack (``message_log.LoopFailures``).
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from app.services.messaging import message_log
from app.utils.logger import log_record_fields
from tests.unit.services.messaging.test_redis_read_phase_parse_failure import (
    LOGGER,
    Sink,
    _consumer,
    _wired,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest


async def _fail_once(caplog: pytest.LogCaptureFixture) -> Sequence[logging.LogRecord]:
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
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await asyncio.wait_for(consumer._consume_loop(), timeout=10)
    return [r for r in caplog.records if r.getMessage() == "consumer.loop_failed"]


async def test_a_loop_error_without_text_is_a_warning_that_names_its_type(caplog: pytest.LogCaptureFixture) -> None:
    lines = await _fail_once(caplog)

    assert [r.levelno for r in lines] == [logging.WARNING], "the loop reads again: one failure does not page"
    assert log_record_fields(lines[0])["error_type"] == "TimeoutError", "in the line itself, not only in a stack"


async def test_an_escalated_loop_error_carries_its_stack(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(message_log.LoopFailures, "ERROR_EVERY", 1)

    lines = await _fail_once(caplog)

    assert [r.levelno for r in lines] == [logging.ERROR]
    assert log_record_fields(lines[0])["error_type"] == "TimeoutError"
    assert lines[0].exc_info is not None and lines[0].exc_info[0] is TimeoutError, "the stack says where it came from"
