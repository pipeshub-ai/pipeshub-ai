"""An index event for a chat attachment or an agent artifact is acknowledged without a run.

Such records are read where they were made and never indexed; their per-org connector ids
(``attachments_<org>``, ``coding_sandbox_<org>``) name no app, so a run could only fail them as
"connector deleted" and dead-letter the event.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import EventTypes
from tests.unit.services.messaging.test_record_handler_parse_now import (
    DRAINED,
    Harness,
    _payload,
    _record,
)

ARTIFACT = {
    "recordType": "ARTIFACT", "connectorName": "CODING_SANDBOX", "connectorId": "coding_sandbox_org-1",
    "origin": "UPLOAD", "indexingStatus": "NOT_STARTED", "mimeType": "text/csv", "extension": None,
}
ATTACHMENT = {
    "recordType": "FILE", "connectorName": "ATTACHMENTS", "connectorId": "attachments_org-1",
    "origin": "UPLOAD", "indexingStatus": "NOT_STARTED", "mimeType": "text/plain", "extension": "txt",
}


@pytest.mark.parametrize("fields", [ARTIFACT, ATTACHMENT], ids=["artifact", "attachment"])
@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (EventTypes.REINDEX_RECORD.value, {"parseNow": True}),
        (EventTypes.REINDEX_RECORD.value, {"parseNow": None, "requestedByUserId": None}),
        (EventTypes.NEW_RECORD.value, {"parseNow": None, "requestedByUserId": None}),
    ],
    ids=["parse-now", "reindex", "new"],
)
async def test_chat_content_event_is_drained_without_a_run(fields: dict[str, Any], event_type: str, payload: dict[str, Any]) -> None:
    harness = Harness(_record(**fields), connector={})

    events = await harness.run(
        _payload(connectorId=fields["connectorId"], connectorName=fields["connectorName"], **payload), event_type,
    )

    assert events == DRAINED
    harness.download.assert_not_awaited()
    assert harness.runs == []
    # Nothing is written: the record stays NOT_STARTED, neither FAILED nor marked.
    assert harness.writes() == []
    harness.graph.batch_update_nodes.assert_not_awaited()
