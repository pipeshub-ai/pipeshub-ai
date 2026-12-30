"""A tool call whose sources cannot be saved: the run says its sources are incomplete, and the next call catches up."""

from __future__ import annotations

from copy import copy
from typing import Any

import pytest

from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
from app.harness.citations import (
    TRIMMED_KEY,
    CitationJournal,
    _numbers_in,
    citations_event,
)
from app.harness.labels import citation_sources
from app.utils.chat_helpers import CitationRefMapper, RecordIdShortener
from harness_core.contracts import canonical_json
from harness_core.journal.bounds import CONTAINER_MAX_ITEMS
from harness_core.logs import HarnessLog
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


BROKEN = "https://x/\ud800"


class _Unreadable:
    def __str__(self) -> str:
        raise RuntimeError("no text")


def _failed_delta(journal: CitationJournal, call_id: str) -> dict[str, Any]:
    """A delta whose gathering stops after everything before the per-request state was counted."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CitationJournal, "_request_state_delta", lambda *_: len(True))  # type: ignore[arg-type]
        failed = journal.delta(call_id)
    assert failed is not None
    return failed


def _counted(journal: CitationJournal) -> dict[str, Any]:
    return {name: copy(value) for name, value in vars(journal).items() if name not in ("_context", "_registry", "_log")}


def test_a_broken_address_costs_the_other_refs_nothing_and_the_newest_always_stays() -> None:
    first, second = {"url": "https://x/1", "ref": "ref1"}, {"url": "https://x/2", "ref": "ref2"}
    third = {"url": "https://x/3", "ref": "ref3"}
    assert _numbers_in([first, {"url": BROKEN, "ref": "ref2"}, third]) == [first, third]
    assert _numbers_in([first, second, {"url": BROKEN, "ref": "ref3"}]) == [first, second, {"url": "https://x/?", "ref": "ref3"}]


@pytest.mark.parametrize("failed", [False, True], ids=["saved", "failed"])
@pytest.mark.parametrize(
    "urls",
    [["https://x/1", BROKEN, "https://x/3"], ["https://x/1", "https://x/2", BROKEN]],
    ids=["middle", "newest"],
)
async def test_a_run_resumed_after_a_broken_address_never_gives_a_number_twice(urls: list[str], failed: bool) -> None:
    refs = CitationRefMapper()
    for url in urls:
        refs.get_or_create_ref(url)
    journal = CitationJournal(_context({"citation_ref_mapper": refs}))
    delta = _failed_delta(journal, "c1") if failed else journal.delta("c1")
    assert delta is not None
    saved = citations_event(delta, log=HarnessLog.named("test.citations")).data
    _ = canonical_json(saved)
    assert citation_sources(saved).complete is False

    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore([_event(5, dict(saved))])
    after: CitationRefMapper = resumed["citation_ref_mapper"]
    unsaved = [url for url in urls if url not in after.url_to_ref]
    assert after.get_or_create_ref("https://x/new") == "ref4"
    # An address that was not saved gets a new number too, never one the model saw for something else.
    assert [after.get_or_create_ref(url) for url in unsaved] == [f"ref{5 + i}" for i in range(len(unsaved))]


def test_a_record_whose_text_cannot_be_read_costs_the_others_nothing() -> None:
    state: dict[str, Any] = {
        "virtual_record_id_to_result": {"v1": {"id": "r1", "extra": _Unreadable()}, "v2": {"id": "r2"}},
        "final_results": [{"metadata": {"recordId": "r3"}, "score": _Unreadable()}],
    }
    journal = CitationJournal(_context(state))
    delta = journal.delta("c1")
    assert delta == {
        "callId": "c1",
        "records": {"v1": {"id": "r1", "trimmed": True}, "v2": {"id": "r2"}},
        "finalResults": [{"metadata": {"recordId": "r3"}, "trimmed": True}],
    }
    assert citation_sources(delta).complete is True
    state["known_record_ids"] = {"r4"}
    assert journal.delta("c2") == {"callId": "c2", "knownRecordIds": ["r4"]}


def test_a_delta_that_cannot_be_gathered_counts_nothing_and_the_next_one_carries_everything() -> None:
    refs, shorts = CitationRefMapper(), RecordIdShortener()
    refs.get_or_create_ref("https://x/1")
    shorts.get_or_create_short_id("r1")
    state: dict[str, Any] = {
        "citation_ref_mapper": refs,
        "record_id_shortener": shorts,
        "virtual_record_id_to_result": {"v1": {"id": "r1"}},
        "final_results": [{"metadata": {"recordId": "r1"}, "content": "a"}],
        "tool_records": [{"id": "r2"}],
        "web_records": [{"url": "https://x/1", "sourceKind": "web"}],
        "known_record_ids": {"r3"},
        "known_record_names": {"r3": "Plan"},
    }
    journal = CitationJournal(_context(state))
    before = _counted(journal)
    for call_id in ("c1", "c2"):
        assert citation_sources(_failed_delta(journal, call_id)).complete is False
        assert _counted(journal) == before

    everything = journal.delta("c3")
    assert everything is not None
    assert everything == CitationJournal(_context(state)).delta("c3")
    assert set(everything) == {
        "callId", "refs", "shortIds", "records", "finalResults", "toolRecords", "webRecords", "knownRecordIds", "knownRecordNames",
    }
    assert journal.delta("c4") is None


def test_a_failed_delta_says_its_records_were_read_as_a_service_agent() -> None:
    state: dict[str, Any] = {
        "service_agent": True, "knowledge_user_id": "agent-account", "user_id": "asker", "known_record_ids": {"r1"},
    }
    incomplete = {"callId": "c1", "toolRecords": [{"trimmed": True}]}
    assert _failed_delta(CitationJournal(_context(state), names_reader=True), "c1") == {**incomplete, "asAgent": True}
    # A server that does not know the field, and records read as the person asking.
    assert _failed_delta(CitationJournal(_context(state)), "c1") == incomplete
    assert _failed_delta(CitationJournal(_context({**state, "service_agent": False}), names_reader=True), "c1") == incomplete


def test_a_childs_sources_that_cannot_be_narrowed_are_incomplete_not_empty() -> None:
    def fails(_: object) -> Any:  # noqa: ANN401
        raise RuntimeError("cannot narrow")

    assert CitationJournal(_context({"tool_records": [{"id": "r1"}]})).cited(fails) == {"toolRecords": [{"trimmed": True}]}
