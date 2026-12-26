"""A tool call whose sources cannot be saved: the run says its sources are incomplete, and the next call catches up."""

from __future__ import annotations

from typing import Any

import pytest

from app.harness.citations import CitationJournal
from app.harness.labels import citation_sources
from app.utils.chat_helpers import CitationRefMapper, RecordIdShortener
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


async def test_a_run_resumed_after_a_failed_delta_numbers_on_from_what_the_model_was_shown() -> None:
    refs, shorts = CitationRefMapper(), RecordIdShortener()
    for i in range(3):
        refs.get_or_create_ref(f"https://x/{i}")
        shorts.get_or_create_short_id(f"rec-{i}")
    journal = CitationJournal(_context({"citation_ref_mapper": refs, "record_id_shortener": shorts}))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CitationJournal, "_request_state_delta", lambda *_: len(True))  # type: ignore[arg-type]
        failed = journal.delta("c1")
    assert failed is not None
    resumed: dict[str, Any] = {"record_id_shortener": RecordIdShortener()}
    await CitationJournal(_context(resumed)).restore([_event(5, failed)])
    assert resumed["citation_ref_mapper"].get_or_create_ref("https://x/new") == "ref4"
    assert resumed["record_id_shortener"].get_or_create_short_id("rec-new") == "R4"
    # The next call still saves all of them.
    later = journal.delta("c2")
    assert later is not None
    assert [r["ref"] for r in later["refs"]] == ["ref1", "ref2", "ref3"]  # type: ignore[index, union-attr, call-overload]
