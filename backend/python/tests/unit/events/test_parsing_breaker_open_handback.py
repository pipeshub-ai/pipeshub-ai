"""The parsing circuit's fail-fast says the service is unavailable, so the record waits instead of being charged."""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.events import DedupDecision
from app.services.base_client import ServiceUnavailableError
from app.services.parsing.outage import dependency_outage
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
)


async def test_the_open_circuit_failure_is_a_refusal_that_sent_nothing() -> None:
    ep, _, processor, gp = _make_event_processor()
    ep.parsing_client = MagicMock(circuit_open=True)
    ep.extraction_client = MagicMock()
    ep.sink_orchestrator = MagicMock()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "connectorName": "SLACK", "mimeType": "text/markdown"}
    processor._mark_record = AsyncMock()
    with patch.dict(os.environ, {"USE_PARSING_SERVICE": "true"}), \
         patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                      return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)):
        events = ep.on_event(_make_event_payload(extension="md", mime_type="text/markdown", buffer=b"# a\n", record_name="a.md"))
        with pytest.raises(ServiceUnavailableError) as raised:
            await _drain(events)
    assert raised.value.delivered is False
    assert dependency_outage(raised.value).wait_s == 0.0
