"""A tool call whose sources cannot be saved: the run says its sources are incomplete, and the next call catches up."""

from __future__ import annotations

from typing import Any

import pytest

from app.harness.citations import CitationJournal
from app.harness.labels import citation_sources
from tests.unit.harness.test_citations import _context, _event


async def test_a_delta_that_cannot_be_built_leaves_the_sources_incomplete_and_is_caught_up_later(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state: dict[str, Any] = {"known_record_ids": {"rec-1"}, "virtual_record_id_to_result": {"vr-1": {"id": "rec-1"}}}
    journal = CitationJournal(_context(state))
    state["known_record_names"] = {"rec-1": "Plan"}
    # Fails after the records and their ids were counted.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CitationJournal, "_request_state_delta", lambda *_: len(True))  # type: ignore[arg-type]
        failed = journal.delta("c1")
    assert failed == {"toolRecords": [{"trimmed": True}], "callId": "c1"}
    assert citation_sources(failed).complete is False
    assert "citations.delta_failed" in caplog.text
    assert journal.delta("c2") == {
        "callId": "c2",
        "records": {"vr-1": {"id": "rec-1"}},
        "knownRecordIds": ["rec-1"],
        "knownRecordNames": [{"id": "rec-1", "name": "Plan"}],
    }
    # A resumed run's tools never see the entry; what it hands on still says its sources are incomplete.
    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore([_event(5, failed)])
    assert not resumed.get("tool_records")
    assert citation_sources(CitationJournal(_context(resumed)).delta() or {}).complete is False
