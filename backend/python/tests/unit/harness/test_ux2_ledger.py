"""UX2 VC-3, VC-6: a child's context starts from the label its parent passed (P2.5a), and imported history counts
by the label Node derived for it. Without either, the context is unknown, as before (fail closed)."""

from __future__ import annotations

from itertools import count
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from app.harness.labels import (
    HISTORY_LABELLED_EVENT,
    LabelSource,
    SessionSourceLedger,
    label_from_wire,
    own_work_label,
    spec_pins_history,
)
from harness_core.journal.types import JournalEvent
from harness_core.security.labels import label_of

if TYPE_CHECKING:
    from harness_core.contracts.generated.run_spec import RunSpec

_seq = count(1)
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


def event(type_: str, run: str, writer: str = "node", stream: str = "s", **data: object) -> JournalEvent:
    return JournalEvent.from_envelope(
        {
            "orgId": "o",
            "sessionId": "s",
            "streamId": stream,
            "seq": next(_seq),
            "runId": run,
            "type": type_,
            "schemaVersion": 1,
            "critical": False,
            "ts": "2026-10-09T00:00:00.000Z",
            "writer": writer,
            "visibility": "owner",
            "data": data,
        }
    )


PUBLIC = label_of((), complete=True)
PRIVATE = label_of({LabelSource("indexed", record_id="rec-1")}, complete=True)
UNKNOWN = label_of((), complete=False)


def child_stream() -> list[JournalEvent]:
    return [event("run.admitted", "child", stream="child", parentRunId="parent", principalRef="p", runKind="child")]


# VC-3


@pytest.mark.parametrize(
    ("inherited", "records"),
    [(PUBLIC, frozenset()), (PRIVATE, frozenset({"rec-1"})), (UNKNOWN, None), (None, None)],
)
def test_vc3_a_child_starts_from_what_its_parent_passed(inherited: object, records: frozenset[str] | None) -> None:
    ledger = SessionSourceLedger(inherited=inherited)  # type: ignore[arg-type]
    ledger.apply(child_stream())
    assert ledger.source_records("child") == records


def test_vc3_the_childs_own_work_joins_its_inheritance() -> None:
    ledger = SessionSourceLedger(inherited=PUBLIC)
    ledger.apply(
        [
            *child_stream(),
            event(
                "x.pipeshub.citations.recorded",
                "child",
                writer="worker",
                stream="child",
                records={"r": {"recordId": "rec-2", "connector": "CONFLUENCE", "recordName": "Plan"}},
            ),
        ]
    )
    assert ledger.source_records("child") == frozenset({"rec-2"})


def test_vc3_a_root_run_ignores_any_inheritance() -> None:
    ledger = SessionSourceLedger(inherited=UNKNOWN)
    ledger.apply([event("run.admitted", "root", principalRef="p", runKind="interactive")])
    assert ledger.source_records("root") == frozenset()


def test_vc3_the_context_label_is_what_a_child_inherits() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([event("run.admitted", "root", principalRef="p", runKind="interactive")])
    assert label_from_wire(ledger.context_label("root")) == PUBLIC


# VC-6


def imported(run: str, digest: str = DIGEST) -> JournalEvent:
    return event("session.imported", run, upToMessageSeq=4, transcriptDigest=digest)


def labelled(run: str, label: dict[str, object], digest: str = DIGEST, writer: str = "node") -> JournalEvent:
    return event(HISTORY_LABELLED_EVENT, run, writer=writer, transcriptDigest=digest, label=label)


@pytest.mark.parametrize(
    ("events", "records"),
    [
        # An import Node labelled: that label.
        (lambda: [imported("r"), labelled("r", {"complete": True, "sources": []})], frozenset()),
        (lambda: [imported("r"), labelled("r", {"complete": True, "sources": [{"kind": "attachment", "recordId": "att-1"}]})], frozenset({"att-1"})),
        # Node names what the run was given with no import of its own: that brings nothing in.
        (lambda: [labelled("r", {"complete": False, "sources": [{"kind": "indexed", "recordId": "rec-1"}]})], frozenset()),
        # Legacy answers in it: unknown.
        (lambda: [imported("r"), labelled("r", {"complete": False, "sources": []})], None),
        # No label (an older Node), a label for another import, or one a worker wrote: unknown.
        (lambda: [imported("r")], None),
        (lambda: [imported("r"), labelled("r", {"complete": True, "sources": []}, digest=OTHER)], None),
        (lambda: [imported("r"), labelled("r", {"complete": True, "sources": []}, writer="worker")], None),
    ],
)
def test_vc6_an_import_counts_by_the_label_node_derived(events: object, records: frozenset[str] | None) -> None:
    stream = [event("run.admitted", "r", principalRef="p", runKind="interactive"), *events()]  # type: ignore[operator]
    ledger = SessionSourceLedger()
    ledger.apply(stream)
    assert ledger.source_records("r") == records
    own = own_work_label(stream, "r")
    assert (own.complete and {s.record_id for s in own.sources}) == (records if records is not None else False)


@pytest.mark.parametrize(
    "label",
    [{"complete": False, "sources": []}, {"complete": True, "sources": [{"kind": "attachment", "recordId": "att-1"}]}, None],
)
def test_a_run_whose_host_pinned_its_history_counts_no_import(label: dict[str, object] | None) -> None:
    """A pinned run's model is given its host's earlier turns, never the journal's: what Node imported at its admission
    (old-loop answers, labelled or not) never reached it, and its host labels what it pinned."""
    stream = [
        event("run.admitted", "r", principalRef="p", runKind="interactive"),
        imported("r"),
        *([labelled("r", label)] if label is not None else []),
    ]
    assert own_work_label(stream, "r", history_pinned=True) == PUBLIC
    # The same run unpinned: the import counts, as before.
    assert own_work_label(stream, "r") != PUBLIC


def test_a_pinned_run_still_counts_its_own_work() -> None:
    stream = [
        event("run.admitted", "r", principalRef="p", runKind="interactive"),
        imported("r"),
        event(
            "x.pipeshub.citations.recorded",
            "r",
            writer="worker",
            records={"x": {"recordId": "rec-2", "connector": "CONFLUENCE", "recordName": "Plan"}},
        ),
    ]
    own = own_work_label(stream, "r", history_pinned=True)
    assert own.complete and {source.record_id for source in own.sources} == {"rec-2"}


def test_vc6_a_finished_run_that_imported_counts_by_its_answer() -> None:
    """A later run reads the importing run by the label its answer recorded, which includes the import."""
    stream = [
        event("run.admitted", "r1", principalRef="p", runKind="interactive"),
        imported("r1"),
        labelled("r1", {"complete": True, "sources": []}),
        event("x.pipeshub.answer.finalized", "r1", writer="worker", label={"complete": True, "sources": []}),
        event("run.completed", "r1", outcome="answered"),
        event("run.admitted", "r2", principalRef="p", runKind="interactive"),
    ]
    ledger = SessionSourceLedger()
    ledger.apply(stream)
    assert ledger.source_records("r2") == frozenset()


def test_a_pinned_runs_outcome_gathers_no_import() -> None:
    """The outcome lists what the run gathered: a pinned run's model never received the session's imported history,
    so an import's records are no ``SourceGathered`` of its outcome. The session policy ledger stays conservative."""
    from app.harness.assembly.assembler import outcome_feed
    from harness_core.engines.outcome.gathered import gathered_sources

    stream = [
        event("run.admitted", "r", principalRef="p", runKind="interactive"),
        imported("r"),
        labelled("r", {"complete": True, "sources": [{"kind": "indexed", "recordId": "rec-imported"}]}),
    ]
    session = SessionSourceLedger()
    session.apply(stream)
    assert gathered_sources(outcome_feed(session, "r", pinned=False), "r") != ()
    assert gathered_sources(outcome_feed(session, "r", pinned=True), "r") == ()
    # The session's own ledger still counts the import, as before.
    assert session.source_records("r") == frozenset({"rec-imported"})


def _spec_pinned(run: str, earlier_turns: str | None) -> JournalEvent:
    extension: dict[str, object] = {"via": "session"}
    if earlier_turns is not None:
        extension["history"] = {"earlierTurns": earlier_turns}
    return event("run.spec_pinned", run, specDigest="d", spec={"extensions": {"x.pipeshub": extension}})


@pytest.mark.parametrize("earlier_turns", ["pinned"])
def test_a_later_run_counts_a_pinned_runs_answer_unknown(earlier_turns: str) -> None:
    """A pinned run's answer label counts its own work only, not the turns its host pinned, yet a later run of the
    session reads its answer: the later run's context counts it unknown, never as complete."""
    stream = [
        event("run.admitted", "r1", principalRef="p", runKind="interactive"),
        _spec_pinned("r1", earlier_turns),
        event("x.pipeshub.answer.finalized", "r1", writer="worker", label={"complete": True, "sources": []}),
        event("run.completed", "r1", outcome="answered"),
        event("run.admitted", "r2", principalRef="p", runKind="interactive"),
        _spec_pinned("r2", None),
    ]
    ledger = SessionSourceLedger()
    ledger.apply(stream)
    assert not ledger.label_for("r2").complete
    assert ledger.source_records("r2") is None


@pytest.mark.parametrize("earlier_turns", [None, "answers"])
def test_a_later_run_counts_an_unpinned_runs_answer_by_its_label(earlier_turns: str | None) -> None:
    stream = [
        event("run.admitted", "r1", principalRef="p", runKind="interactive"),
        _spec_pinned("r1", earlier_turns),
        event("x.pipeshub.answer.finalized", "r1", writer="worker", label={"complete": True, "sources": []}),
        event("run.completed", "r1", outcome="answered"),
        event("run.admitted", "r2", principalRef="p", runKind="interactive"),
    ]
    ledger = SessionSourceLedger()
    ledger.apply(stream)
    assert ledger.source_records("r2") == frozenset()


@pytest.mark.parametrize("told", [False, True])
def test_a_pinned_runs_own_context_is_unknown_but_its_answer_counts_its_own_work(told: bool) -> None:
    """The run's model was given the turns its host pinned, which no journal event names: its context (what the flow
    rule, a classification and a child it asks for read) is unknown, while the label its answer records still counts
    its own work only. ``told``: the ledger learns the pin from the claim's spec before it reads the stream."""
    stream = [event("run.admitted", "r1", principalRef="p", runKind="interactive")]
    if not told:
        stream.append(_spec_pinned("r1", "pinned"))
    ledger = SessionSourceLedger(pinned_run="r1" if told else None)
    ledger.apply(stream)
    assert not ledger.label_for("r1").complete
    assert ledger.source_records("r1") is None
    assert ledger.classified_sources("r1") is None
    assert ledger.context_label("r1")["complete"] is False
    assert ledger.answer_label("r1")["complete"] is True
    assert ledger.answer_label("r1")["sources"] == []


@pytest.mark.parametrize("earlier_turns", [None, "answers"])
def test_an_unpinned_runs_own_context_stays_its_own_work(earlier_turns: str | None) -> None:
    stream = [event("run.admitted", "r1", principalRef="p", runKind="interactive"), _spec_pinned("r1", earlier_turns)]
    ledger = SessionSourceLedger()
    ledger.apply(stream)
    assert ledger.source_records("r1") == frozenset()
    assert ledger.context_label("r1")["complete"] is True


def test_a_child_on_its_pinned_parents_stream_is_unknown() -> None:
    """A run whose in-progress ancestor on the same stream was pinned: its goal came from that context."""
    stream = [
        event("run.admitted", "r1", principalRef="p", runKind="interactive"),
        _spec_pinned("r1", "pinned"),
        event("x.pipeshub.answer.finalized", "r1", writer="worker", label={"complete": True, "sources": []}),
        event("run.admitted", "c1", principalRef="p", runKind="interactive", parentRunId="r1"),
    ]
    ledger = SessionSourceLedger(inherited=label_from_wire({"complete": True, "sources": []}))
    ledger.apply(stream)
    assert ledger.source_records("c1") is None


def test_the_claims_spec_says_whether_its_host_pinned_the_earlier_turns() -> None:
    def spec(history: object) -> RunSpec:
        extension: dict[str, object] = {"via": "session"} if history is None else {"via": "session", "history": history}
        return cast("RunSpec", SimpleNamespace(extensions={"x.pipeshub": extension}))

    assert spec_pins_history(spec({"earlierTurns": "pinned"}))
    assert not spec_pins_history(spec({"earlierTurns": "answers"}))
    assert not spec_pins_history(spec(None))
    assert not spec_pins_history(cast("RunSpec", SimpleNamespace(extensions=None)))
