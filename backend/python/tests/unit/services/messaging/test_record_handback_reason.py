"""A record handed back to wait for parsing capacity keeps saying so while it is queued; any other transient failure does not."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.services.base_client import ServiceUnavailableError
from app.services.docling.client import DoclingNotServing
from app.utils.user_errors import RETRY_SCHEDULED, WAITING_FOR_PARSING_CAPACITY
from tests.support.raised import raised_from
from tests.unit.services.messaging.test_record_handler import _make_handler
from tests.unit.services.messaging.test_record_handler_password import (
    _failing_record,
    _run,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _record_meeting(handler, error: Exception) -> dict:
    record = _failing_record(handler, error)

    async def on_event(*_a, **_k) -> AsyncGenerator:
        record["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
        raise error
        yield  # pragma: no cover

    handler.event_processor.on_event = MagicMock(side_effect=on_event)
    return record


@pytest.mark.asyncio
async def test_queued_reason_kept() -> None:
    handler = _make_handler()
    error = raised_from(
        DoclingNotServing("Docling is not serving"),
        ServiceUnavailableError("DoclingService parse_pdf failed after 3 attempts", delivered=False),
    )
    record = _record_meeting(handler, error)

    await _run(handler, final=False)

    assert record["indexingStatus"] == ProgressStatus.QUEUED.value
    assert record["reason"] == WAITING_FOR_PARSING_CAPACITY


@pytest.mark.asyncio
async def test_a_plain_transient_failure_keeps_the_generic_text() -> None:
    handler = _make_handler()
    record = _record_meeting(handler, ConnectionError("blip"))

    await _run(handler, final=False)

    assert record["indexingStatus"] == ProgressStatus.QUEUED.value
    assert record["reason"] == RETRY_SCHEDULED
