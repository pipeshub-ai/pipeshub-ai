"""PA-8 unit cases: deltas, and a restore that keeps numbers and short ids."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.harness.citations import EVENT, CitationJournal
from app.utils.chat_helpers import CitationRefMapper, RecordIdShortener
from harness_core.journal import JournalEvent

if TYPE_CHECKING:
    from collections.abc import Callable


def _context(state: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
    return SimpleNamespace(tool_state=state if state is not None else {}, root_agent_spec=None)


def _event(seq: int, data: dict[str, Any]) -> JournalEvent:
    return JournalEvent(
        org_id="org-1", session_id="ses-1", stream_id="ses-1", seq=seq, run_id="run-1",
        attempt_id="att-1", fence=1, type=EVENT, schema_version=1, critical=False,
        ts="2026-10-01T12:00:00Z", writer="worker", visibility="owner", data=data,
    )


def test_ct1_deltas_carry_only_what_changed() -> None:
    mapper, shortener = CitationRefMapper(), RecordIdShortener()
    state: dict[str, Any] = {"citation_ref_mapper": mapper, "record_id_shortener": shortener}
    journal = CitationJournal(_context(state))
    assert journal.delta("c0") is None
    mapper.get_or_create_ref("https://x/1")
    shortener.get_or_create_short_id("record-aaaa")
    state["virtual_record_id_to_result"] = {"vr-1": {"id": "rec-1"}}
    state["known_record_ids"] = {"rec-1"}
    first = journal.delta("c1")
    assert first == {
        "callId": "c1",
        "refs": [{"url": "https://x/1", "ref": "ref1"}],
        "shortIds": [{"full": "record-aaaa", "short": "R1"}],
        "records": {"vr-1": {"id": "rec-1"}},
        "knownRecordIds": ["rec-1"],
    }
    mapper.get_or_create_ref("https://x/2")
    state["virtual_record_id_to_result"] = {"vr-1": {"id": "rec-1", "full": True}}
    second = journal.delta("c2")
    assert second == {
        "callId": "c2",
        "refs": [{"url": "https://x/2", "ref": "ref2"}],
        "records": {"vr-1": {"id": "rec-1", "full": True}},
    }


def test_ct1_containers_a_listing_named_ride_the_surfaced_ids_once() -> None:
    """Folders, record groups and apps a listing named by name alone (``note_named``) are journaled with the call's
    surfaced ids, so the run's label names them; a later call that names them again adds nothing."""
    from app.modules.agents.privacy.ledger import note_named

    state: dict[str, Any] = {"known_record_ids": {"rec-1"}}
    journal = CitationJournal(_context(state))
    note_named(state, records=["rec-2"], nodes=["folder-1", "app-1", ""])
    assert journal.delta("c1") == {"callId": "c1", "knownRecordIds": ["app-1", "folder-1", "rec-1", "rec-2"]}
    note_named(state, nodes=["folder-1"])
    assert journal.delta("c2") is None
    note_named(None, nodes=["folder-2"])
    assert journal.delta("c3") is None


async def test_ct1_something_no_id_can_name_is_journaled_once_and_outlives_a_restore() -> None:
    """An empty id leaves the run's label incomplete; restored, it is the mark again and never a record to fetch."""
    from app.harness.labels import citation_sources
    from app.modules.agents.privacy.ledger import UNNAMED_STATE_KEY, note_unnamed

    state: dict[str, Any] = {"known_record_ids": {"rec-1"}}
    journal = CitationJournal(_context(state))
    note_unnamed(state)
    first = journal.delta("c1")
    assert first == {"callId": "c1", "knownRecordIds": ["", "rec-1"]}
    assert citation_sources(first).complete is False
    assert citation_sources({"knownRecordIds": ["rec-1"]}).complete is True
    note_unnamed(state)
    assert journal.delta("c2") is None

    resumed: dict[str, Any] = {}
    other = CitationJournal(_context(resumed))
    await other.restore([_event(5, dict(first))])
    assert resumed["known_record_ids"] == {"rec-1"} and resumed[UNNAMED_STATE_KEY] is True
    assert other.delta("c3") is None


async def test_ct1_records_a_call_only_counted_are_said_apart_and_outlive_a_restore() -> None:
    from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
    from app.harness.labels import brought_unnamed_reads, citation_sources, skill_labels
    from app.modules.agents.privacy.ledger import remember_counted
    from app.modules.agents.privacy.sources_read import sources_read_of_state

    state: dict[str, Any] = {"known_record_ids": {"rec-1"}, SKILL_LABELS_STATE: []}
    journal = CitationJournal(_context(state))
    remember_counted(state, ["rec-1", "rec-2", "rec-3"])
    first = journal.delta("c1") or {}
    assert first["knownRecordIds"] == ["rec-1", "rec-2", "rec-3"]
    (entry,) = first["skillLabels"]
    assert entry["skill"] == "harness/counted" and [s["recordId"] for s in entry["label"]["sources"]] == ["rec-2", "rec-3"]
    # Who may read the run's answer is judged by them as by the rest.
    assert {s.record_id for s in citation_sources(first).sources} == {"rec-1", "rec-2", "rec-3"}
    assert skill_labels(first) == [] and not brought_unnamed_reads(first)
    state["known_record_ids"].add("rec-2")
    second = journal.delta("c2")
    assert second == {"callId": "c2", "knownRecordIds": ["rec-2"]}
    assert journal.delta("c3") is None

    resumed: dict[str, Any] = {SKILL_LABELS_STATE: []}
    other = CitationJournal(_context(resumed))
    await other.restore([_event(5, dict(first)), _event(6, dict(second))])
    assert resumed["known_record_ids"] == {"rec-1", "rec-2"}
    assert sources_read_of_state(resumed) == {"recordIds": ["rec-1", "rec-2", "rec-3"], "complete": True, "counted": ["rec-3"]}
    assert other.delta("c4") is None

    # A journal that takes no such entry lists them as read.
    plain: dict[str, Any] = {}
    remember_counted(plain, ["rec-2"])
    assert CitationJournal(_context(plain)).delta("c1") == {"callId": "c1", "knownRecordIds": ["rec-2"]}


async def test_what_the_figures_of_a_call_rest_on_is_said_apart_from_the_known_ids_and_outlives_a_restore() -> None:
    from app.agents.agent_loop.skills.labelled_manager import SKILL_LABELS_STATE
    from app.harness.assembly.deep import _merge
    from app.harness.labels import (
        brought_unnamed_reads,
        citation_sources,
        own_record_ids,
    )
    from app.modules.agents.privacy.ledger import remember_counted, remember_tallied
    from app.modules.agents.privacy.sources_read import sources_read_of_state

    state: dict[str, Any] = {"known_record_ids": {"rec-1"}, SKILL_LABELS_STATE: []}
    journal = CitationJournal(_context(state))
    remember_tallied(state, ["rec-1", "rec-2", "rec-3", "rec-4"])
    remember_counted(state, ["rec-4"])
    first = journal.delta("c1") or {}
    # What reads the known ids alone (the asker's own replay, a deletion, their own file) finds none of them there.
    assert first["knownRecordIds"] == ["rec-1", "rec-4"] and own_record_ids(first) == {"rec-1", "rec-4"}
    counted, tallied = first["skillLabels"]
    assert counted["skill"] == "harness/counted" and tallied["skill"] == "harness/tallied"
    assert [s["recordId"] for s in tallied["label"]["sources"]] == ["rec-2", "rec-3"]
    # Who else may read the answer, or a file made of it, is judged by them as by the rest.
    label = citation_sources(first)
    assert label.complete and {s.record_id for s in label.sources} == {"rec-1", "rec-2", "rec-3", "rec-4"}
    assert not brought_unnamed_reads(first) and journal.delta("c2") is None

    read = {"recordIds": ["rec-1", "rec-2", "rec-3", "rec-4"], "complete": True, "counted": ["rec-4"], "tallied": ["rec-2", "rec-3"]}
    assert sources_read_of_state(state) == read
    resumed: dict[str, Any] = {SKILL_LABELS_STATE: []}
    other = CitationJournal(_context(resumed))
    await other.restore([_event(5, dict(first))])
    assert sources_read_of_state(resumed) == read and other.delta("c3") is None
    # A child's list reaches its parent the same way.
    parent: dict[str, Any] = {SKILL_LABELS_STATE: []}
    _merge(parent, first)
    assert sources_read_of_state(parent) == read
    _merge(alone := {SKILL_LABELS_STATE: []}, {"skillLabels": [tallied]})
    assert sources_read_of_state(alone) == {"recordIds": ["rec-2", "rec-3"], "complete": True, "tallied": ["rec-2", "rec-3"]}

    # A journal that takes no such entry lists them as read.
    plain: dict[str, Any] = {}
    remember_tallied(plain, ["rec-2"])
    assert CitationJournal(_context(plain)).delta("c1") == {"callId": "c1", "knownRecordIds": ["rec-2"]}


def test_a_delta_says_its_records_were_read_as_a_service_agent() -> None:
    def delta(state: dict[str, Any], *, names_reader: bool = True) -> dict[str, Any] | None:
        journal = CitationJournal(_context({"known_record_ids": {"rec-1"}, "user_id": "asker", **state}), names_reader=names_reader)
        return journal.delta("c1")

    service = {"service_agent": True, "knowledge_user_id": "agent-account"}
    assert delta(service) == {"callId": "c1", "knownRecordIds": ["rec-1"], "asAgent": True}
    # A server that does not know the field, the person's own reads, and an agent that reads as the person asking.
    assert "asAgent" not in (delta(service, names_reader=False) or {})
    assert "asAgent" not in (delta({"knowledge_user_id": "agent-account"}) or {})
    assert "asAgent" not in (delta({**service, "knowledge_user_id": "asker"}) or {})


async def test_ct2_a_restore_keeps_numbers_short_ids_and_logs_the_rebuild(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    events = [
        _event(5, {"callId": "c1", "refs": [{"url": "https://x/1", "ref": "ref1"}, {"url": "https://x/2", "ref": "ref2"}],
                   "shortIds": [{"full": "record-aaaa", "short": "R1"}],
                   "records": {"vr-1": {"id": "rec-1"}},
                   "finalResults": [{"virtual_record_id": "vr-1", "block_index": 0, "content": "a"}],
                   "knownRecordIds": ["rec-1"]}),
    ]
    state: dict[str, Any] = {"record_id_shortener": RecordIdShortener()}
    journal = CitationJournal(_context(state))
    await journal.restore(events)
    mapper = state["citation_ref_mapper"]
    assert mapper.ref_to_url == {"ref1": "https://x/1", "ref2": "https://x/2"}
    assert mapper.get_or_create_ref("https://x/3") == "ref3", "numbering continues"
    assert state["record_id_shortener"].resolve("R1") == "record-aaaa"
    assert state["record_id_shortener"].get_or_create_short_id("record-bbbb") == "R2"
    assert state["virtual_record_id_to_result"] == {"vr-1": {"id": "rec-1"}}
    assert state["known_record_ids"] == {"rec-1"}
    # What was restored is not journaled again; only what comes after it.
    assert journal.delta("c2") == {"callId": "c2", "refs": [{"url": "https://x/3", "ref": "ref3"}], "shortIds": [{"full": "record-bbbb", "short": "R2"}]}
    rebuilt = [r for r in caplog.records if getattr(r, "harness_event", None) == "citations.rebuilt"]
    assert len(rebuilt) == 1
    assert rebuilt[0].harness["refs"] == 2 and rebuilt[0].harness["records"] == 1  # type: ignore[attr-defined]
    assert "https://x/1" not in rebuilt[0].getMessage()


async def test_ct3_a_resumed_attempt_keeps_the_id_recovery_list_and_fetch_selection() -> None:
    """SYNC3: main's search and fetch keep per-request state the model sees again (the ids an
    unresolved fetch points back at, in the order shown; the records already fetched with
    selection). A resumed attempt restores both as the first attempt left them."""
    from app.agents.actions.knowledge_graph.ops.fetch import FETCH_SELECTED_RECORDS_KEY
    from app.modules.agents.qna.chat_state import remember_record_ids

    state: dict[str, Any] = {}
    journal = CitationJournal(_context(state))
    remember_record_ids(state, ["rec-1", "rec-2"], names={"rec-1": "Plan", "rec-2": "Budget"})
    state.setdefault(FETCH_SELECTED_RECORDS_KEY, set()).add("rec-1")
    first = journal.delta("c1")
    remember_record_ids(state, ["rec-2"])  # re-shown: moves to the newest end
    second = journal.delta("c2")
    assert first is not None and second is not None
    assert second["knownRecordNames"] == [{"id": "rec-1", "name": "Plan"}, {"id": "rec-2", "name": "Budget"}]
    assert "fetchSelectedRecords" not in second

    resumed: dict[str, Any] = {}
    other = CitationJournal(_context(resumed))
    await other.restore([_event(5, dict(first)), _event(6, dict(second))])
    assert list(resumed["known_record_names"].items()) == list(state["known_record_names"].items())
    assert resumed[FETCH_SELECTED_RECORDS_KEY] == {"rec-1"}
    assert other.delta("c3") is None, "what was restored is not journaled again"


async def test_ct4_a_resumed_attempt_counts_only_the_nudges_the_run_journaled() -> None:
    """A continued turn is not a nudge: the gate's budget comes from the journaled nudge texts."""
    import hashlib

    from app.agents.agent_loop.hooks.completion_gate import (
        _EMPTY_RESPONSE_NUDGE,
        _PROMISE_NUDGE,
    )

    def message(seq: int, text: str) -> JournalEvent:
        digest = f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"
        return _event(seq, {"role": "user", "textRef": {"hash": digest}, "isFinal": False, "injected": True}).model_copy(
            update={"type": "message.completed"}
        )

    context = SimpleNamespace(tool_state={}, root_agent_spec=None, completion_gate_nudges=0)
    await CitationJournal(context).restore(
        [message(3, _EMPTY_RESPONSE_NUDGE), message(4, "a deadline note"), message(5, _PROMISE_NUDGE)]
    )
    assert context.completion_gate_nudges == 2


def _rec(rid: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": rid, "virtual_record_id": f"vr-{rid}", **extra}


async def _journaled_then_restored(steps: list[list[dict[str, Any]]]) -> tuple[list[Any], list[Any]]:
    """Each step sets the run's ``tool_records`` (as the tools leave it) and journals a delta; then a fresh attempt
    restores every delta. ``(the run's list, the restored list)``."""
    state: dict[str, Any] = {}
    journal = CitationJournal(_context(state))
    events: list[JournalEvent] = []
    for seq, records in enumerate(steps, 1):
        state["tool_records"] = records
        if (delta := journal.delta(f"c{seq}")) is not None:
            events.append(_event(seq, dict(delta)))
    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore(events)
    return state["tool_records"], resumed.get("tool_records") or []


async def test_ct5_tool_records_round_trip_when_a_record_is_shown_again() -> None:
    """A record shown again moves to the end (``dedupe_append_tool_records``), so the list is not only appended to: the
    journal carries what changed and a restore rebuilds the same list, in order, with every record."""
    from app.agents.actions.knowledge_graph.ops.results import (
        dedupe_append_tool_records,
    )

    a, b, c = _rec("a"), _rec("b"), _rec("c")
    first = dedupe_append_tool_records([], [a, b])
    run, restored = await _journaled_then_restored([first, dedupe_append_tool_records(first, [c, a])])
    assert [r["id"] for r in run] == ["b", "c", "a"]
    assert restored == run


async def test_ct5_a_replaced_record_round_trips_and_only_it_is_journaled_again() -> None:
    """A record shown again with newer content replaces its copy; the delta carries that record alone (the journal
    stays the size of what the call showed), and the restore holds the newer copy where the run holds it."""
    from app.agents.actions.knowledge_graph.ops.results import (
        dedupe_append_tool_records,
    )

    a, b, c = _rec("a"), _rec("b"), _rec("c")
    newer_b = _rec("b", record_name="B v2")
    state: dict[str, Any] = {"tool_records": [a, b, c]}
    journal = CitationJournal(_context(state))
    first = journal.delta("c1")
    state["tool_records"] = dedupe_append_tool_records(state["tool_records"], [newer_b])
    second = journal.delta("c2")
    assert second == {"callId": "c2", "toolRecords": [newer_b]}
    resumed: dict[str, Any] = {}
    other = CitationJournal(_context(resumed))
    await other.restore([_event(1, dict(first or {})), _event(2, dict(second))])
    assert resumed["tool_records"] == [a, c, newer_b] == state["tool_records"]
    assert other.delta("c3") is None, "what was restored is not journaled again"


async def test_ct5_a_listing_row_listed_again_round_trips_with_every_fact() -> None:
    """A record listed again keeps one row quoting both listings, moved to the end: the list keeps its length, and the
    restore still holds the joined row."""
    from app.agents.actions.knowledge_graph.ops.results import (
        dedupe_append_tool_records,
    )
    from app.utils.citations import LISTED_FACTS_KEY

    row_a, row_b = _rec("a", **{LISTED_FACTS_KEY: "amount: 10"}), _rec("b", **{LISTED_FACTS_KEY: "amount: 20"})
    again_a = _rec("a", **{LISTED_FACTS_KEY: "amount: 10 · owner: Ann"})
    first = dedupe_append_tool_records([], [row_a, row_b])
    run, restored = await _journaled_then_restored([first, dedupe_append_tool_records(first, [again_a])])
    assert [r[LISTED_FACTS_KEY] for r in run] == ["amount: 20", "amount: 10 · owner: Ann"]
    assert restored == run


async def test_ct5_a_journal_of_appends_restores_as_before() -> None:
    """A journal written when ``toolRecords`` was only ever appended restores to the same list."""
    a, b, c = _rec("a"), _rec("b"), _rec("c")
    resumed: dict[str, Any] = {}
    await CitationJournal(_context(resumed)).restore(
        [_event(1, {"callId": "c1", "toolRecords": [a, b]}), _event(2, {"callId": "c2", "toolRecords": [c]})]
    )
    assert resumed["tool_records"] == [a, b, c]


async def test_ct5_a_record_no_longer_held_stays_restored() -> None:
    """No tool drops a shown record without showing it again; if one did, the journal says so whole and the restore
    keeps the dropped record too (the run did read it), in front of the run's list."""
    a, b, c = _rec("a"), _rec("b"), _rec("c")
    run, restored = await _journaled_then_restored([[a, b, c], [a, c]])
    assert run == [a, c]
    assert restored == [b, a, c]


def _file(name: str, rows: int = 3) -> dict[str, Any]:
    blocks = [{"index": i, "type": "text", "data": f"{name} row {i}"} for i in range(rows)]
    return {"id": name, "record_name": name, "block_containers": {"blocks": blocks, "block_groups": []}}


async def test_a_record_already_saved_is_not_copied_again_with_every_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every call looks at every record the run has read: copying each one again held up the whole service."""
    import app.harness.citations as module

    copies: list[str] = []
    plain = module._plain_record
    monkeypatch.setattr(module, "_plain_record", lambda value: copies.append(value["id"]) or plain(value))
    records = {f"v{i}": _file(f"rec-{i}") for i in range(20)}
    records["large"] = _file("rec-large", rows=6000)
    state: dict[str, Any] = {"virtual_record_id_to_result": dict(records)}
    journal = CitationJournal(_context(state))
    first = journal.delta("c0")
    assert first is not None and len(cast("dict[str, Any]", first["records"])) == 21
    for call in range(1, 50):
        # As a search does: a new map with the old records in it, and one more.
        state["virtual_record_id_to_result"] = {**state["virtual_record_id_to_result"], f"n{call}": _file(f"new-{call}")}
        delta = journal.delta(f"c{call}")
        assert delta is not None and list(cast("dict[str, Any]", delta["records"])) == [f"n{call}"]
    assert len(copies) == len(set(copies)) == 21 + 49

    # A run resumed elsewhere has them saved already.
    resumed: dict[str, Any] = {}
    again = CitationJournal(_context(resumed))
    await again.restore([_event(1, first)])
    copies.clear()
    assert again.delta("c") is None
    assert copies == []


@pytest.mark.parametrize("change", [
    lambda r: r.update(context_metadata="Shared with you"),
    lambda r: r.pop("record_name"),
    lambda r: r["block_containers"]["blocks"].append({"index": 3, "type": "text", "data": "more"}),
    lambda r: r["block_containers"]["blocks"].__setitem__(1, {"index": 1, "type": "text", "data": "other"}),
    lambda r: r.update(block_containers={"blocks": [], "block_groups": [{"index": 0}]}),
])
def test_a_record_changed_after_it_was_saved_is_saved_again(change: Callable[[dict[str, Any]], object]) -> None:
    record = _file("rec-1")
    journal = CitationJournal(_context({"virtual_record_id_to_result": {"v1": record}}))
    assert journal.delta("c1") is not None
    change(record)
    delta = journal.delta("c2")
    assert delta is not None and delta["records"] == {"v1": record}
    assert journal.delta("c3") is None


def test_a_record_read_again_unchanged_is_not_saved_again() -> None:
    state: dict[str, Any] = {"virtual_record_id_to_result": {"v1": _file("rec-1")}}
    journal = CitationJournal(_context(state))
    assert journal.delta("c1") is not None
    state["virtual_record_id_to_result"] = {"v1": _file("rec-1")}
    assert journal.delta("c2") is None


def test_a_fresh_journal_on_the_same_state_names_every_record_again() -> None:
    """A request's label and a file's sources are asked of a journal of their own, whatever another one has saved."""
    state: dict[str, Any] = {"virtual_record_id_to_result": {"v1": _file("rec-1"), "v2": _file("rec-2")}}
    journal = CitationJournal(_context(state))
    saved = journal.delta("c1")
    assert journal.delta("c2") is None
    assert saved is not None
    for _ in range(2):
        assert CitationJournal(_context(state)).delta() == {"records": saved["records"]}


class _Text:
    """Content that says when it is copied."""

    def __init__(self, copies: list[str]) -> None:
        self._copies = copies

    def __str__(self) -> str:
        self._copies.append("copied")
        return "what the document says"


def test_a_journal_asked_only_for_its_sources_names_the_same_ones_and_copies_no_content() -> None:
    from app.harness.labels import citation_sources, own_record_ids

    copies: list[str] = []
    text = _Text(copies)
    live = {"id": "live:drive:f1", "sourceKind": "live", "connector": "DRIVE", "externalRecordId": "f1", "connectorId": "c1"}
    state: dict[str, Any] = {
        "virtual_record_id_to_result": {
            "v1": {"id": "rec-1", "summary": text, "block_containers": {"blocks": [{"data": text}], "block_groups": []}},
            "v2": {"id": "rec-2", "publicationId": "pub-1", "block_containers": {"blocks": [{"data": text}]}},
            "v3": None,
        },
        "tool_records": [{"_key": "rec-3", "connectorName": "ATTACHMENTS", "content": text}, {**live, "content": text}],
        "final_results": [{"metadata": {"recordId": "rec-4", "recordType": "ARTIFACT", "blockText": text}, "content": text}],
        "web_records": [{"url": "https://x/1", "sourceKind": "web", "content": text}],
        "known_record_ids": {"rec-5"},
    }
    sources = CitationJournal(_context(state), sources_only=True).delta() or {}
    assert copies == []
    whole = CitationJournal(_context(state)).delta() or {}
    assert copies != []
    label = citation_sources(sources)
    assert label == citation_sources(whole) and label.complete is True and len(label.sources) == 6
    assert own_record_ids(sources) == own_record_ids(whole) == {"rec-1", "rec-2", "rec-3", "rec-4", "rec-5"}


@pytest.mark.parametrize("entry", [
    {"content": "names nothing"},
    {"id": "rec-\ud800"},
    {"metadata": {"title": "names nothing"}, "id": "rec-1"},
    "not a record",
])
@pytest.mark.parametrize("field", ["tool_records", "final_results", "virtual_record_id_to_result"])
def test_a_journal_asked_only_for_its_sources_is_incomplete_where_the_whole_one_is(field: str, entry: object) -> None:
    from app.harness.labels import citation_sources

    state: dict[str, Any] = {field: {"v1": entry} if field == "virtual_record_id_to_result" else [entry]}
    for sources_only in (False, True):
        label = citation_sources(CitationJournal(_context(state), sources_only=sources_only).delta() or {})
        assert label.complete is False


def test_a_ref_restored_for_an_address_already_known_is_not_given_to_another() -> None:
    mapper = CitationRefMapper()
    mapper.restore([("https://e.com/\ufffd", "ref1"), ("https://e.com/\ufffd", "ref2")])
    assert mapper.get_or_create_ref("https://e.com/new") == "ref3"
