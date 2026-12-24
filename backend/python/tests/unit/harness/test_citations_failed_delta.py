"""A tool call whose sources cannot be saved: the run says its sources are incomplete, and the next call catches up."""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
from app.harness.citations import TRIMMED_KEY, CitationJournal
from app.harness.labels import citation_sources
from app.utils.chat_helpers import CitationRefMapper, RecordIdShortener
from harness_core.journal.bounds import CONTAINER_MAX_ITEMS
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


MEMORY = {"skill": "memory:m1", "label": {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-memory"}]}}


@pytest.mark.parametrize("fails", [False, True], ids=["cut", "failed"])
def test_a_looked_up_memory_beside_sources_that_were_cut_is_named_and_the_sources_stay_incomplete(fails: bool) -> None:
    # A publication's record is not the same source as its bare id: one that is dropped cannot be named by it.
    published = [{"id": f"r{i}", "connector_name": "DRIVE", "publicationId": f"p{i}"} for i in range(CONTAINER_MAX_ITEMS + 1)]
    state: dict[str, Any] = {SKILL_LABELS_STATE: [MEMORY], "tool_records": published}
    journal = CitationJournal(_context(state))
    if fails:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(CitationJournal, "_request_state_delta", lambda *_: len(True))  # type: ignore[arg-type]
            failed = journal.delta("c1")
        assert failed is not None and citation_sources(failed).complete is False
    delta = journal.delta("c2")
    assert delta is not None
    assert {TRIMMED_KEY: True} in delta["toolRecords"]  # type: ignore[operator]
    assert delta["skillLabels"] == [MEMORY]
    assert citation_sources(delta).complete is False


def test_an_entry_the_journal_cannot_hold_and_a_failure_after_it_are_both_caught_up() -> None:
    state: dict[str, Any] = {"virtual_record_id_to_result": {"v1": {"id": "r1", "size": float("nan")}, "v2": {"id": "r2"}}}
    journal = CitationJournal(_context(state))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CitationJournal, "_request_state_delta", lambda *_: len(True))  # type: ignore[arg-type]
        assert journal.delta("c1") == {"toolRecords": [{"trimmed": True}], "callId": "c1"}
    assert journal.delta("c2") == {"callId": "c2", "records": {"v1": {"id": "r1", "trimmed": True}, "v2": {"id": "r2"}}}
    assert journal.delta("c3") is None
