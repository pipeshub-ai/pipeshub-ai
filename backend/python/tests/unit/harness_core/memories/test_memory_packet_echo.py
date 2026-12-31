"""Memory v2 B1: memory never echoes the conversation back. A passage whose words the request already holds (found whole,
whitespace collapsed, in a message of the same speaker) is not given by the pre-run packet nor by ``recall_memories``: it
takes no budget and leaves no reference. The test reads the rendered history, so a turn replayed whole, the kept head
of a cut turn, imported and pinned turns and answers-only turns all hold their words, while a compacted or dropped
turn does not and is given again. When the history cannot be rendered nothing is left out."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from harness_core.context.compiler import compacted_history
from harness_core.context.notes import RESOLVED_NOTES_FOLD_VERSION
from harness_core.context.ports import CompactionFailed
from harness_core.context.types import Compaction, HistoryItem, SeqSpan
from harness_core.journal import LegacyImport
from harness_core.journal.types import CompactAsk
from harness_core.kernel.core.messages import AssistantMessage, TextPart, UserMessage
from harness_core.kernel.durable.driver import _ClaimedRun
from harness_core.kernel.durable.transcript import PlainImportedHistory
from harness_core.memories.packet import (
    NONE_NOTE,
    PACKET_HEADER_REF,
    PACKET_SLOT,
    Held,
    MemoryPacketStep,
    PacketCandidate,
    Passage,
    packet_note,
)
from harness_core.memories.passage_recall import PassageRecall
from harness_core.memories.recall_tool import REPEATED_NOTE, RecallMemoriesTool
from harness_core.testing import Reply, ToolCallSpec
from harness_core.testing.model_types import Usage
from harness_core.testing.run_spec import minimal_run_spec
from tests.support.log_capture import logged_line
from tests.unit.harness_core.context.kernel_support import (
    WINDOW,
    answered,
    compiler,
    looked_up,
)
from tests.unit.harness_core.context.test_request_too_large import Window
from tests.unit.harness_core.context.test_resolved_notes import NotedHost, Resolver
from tests.unit.harness_core.durable.support import ORG, SESSION, World, reply, scripted
from tests.unit.harness_core.durable.test_slash2_c2_compact import WRITERS, Summaries
from tests.unit.harness_core.memories import test_recall_passages as recall
from tests.unit.harness_core.memories.test_memory_packet import (
    ANSWER,
    DATE,
    LOG,
    T0,
    VENUE,
    Gate,
    Index,
    _passage,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.kernel.core.messages import Message


def _step(gate: Gate, index: Index, run_id: str = "run-1") -> MemoryPacketStep:
    return MemoryPacketStep(gate, index, run_id=run_id, log=LOG)


def _refs(slot: Any) -> tuple[str, ...]:  # noqa: ANN401 - a journaled slot
    note = packet_note(slot)
    return () if note is None else note.refs[1:]


def _said(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextPart(text=text)])


async def test_pe1_a_turn_replayed_whole_is_not_given_each_speaker_against_its_own() -> None:
    gate = Gate([VENUE, DATE, ANSWER])
    # Spaces and line breaks differ: the words are compared with whitespace collapsed.
    held = [UserMessage(content="We picked the  lakeside\nvenue for the offsite."), _said(ANSWER.text)]
    slot = await _step(gate, Index([VENUE, DATE, ANSWER])).run_after_notes("offsite?", (), held)
    assert _refs(slot) == (DATE.candidate.ref,)
    # The person's words found only in an answer are not an echo of theirs.
    slot = await _step(gate, Index([VENUE])).run_after_notes("offsite?", (), [_said(VENUE.text)])
    assert _refs(slot) == (VENUE.candidate.ref,)


async def test_pe2_a_cut_turn_s_kept_head_is_not_given_its_cut_tail_is() -> None:
    said = "The offsite budget is 40k. " + "Details follow. " * 80 + "Catering is booked with Rosa's."
    key = f"{9:064x}"
    head = Passage(PacketCandidate(key, 0, 26), said[:26], "user", T0, "typed")
    tail_at = said.index("Catering")
    tail = Passage(PacketCandidate(key, tail_at, len(said)), said[tail_at:], "user", T0, "typed")
    # As the history window replays a long question: its first 1,000 characters and a mark.
    held = [UserMessage(content=said[:1_000].rstrip() + " [...]")]
    slot = await _step(Gate([head, tail]), Index([head, tail])).run_after_notes("budget?", (), held)
    assert _refs(slot) == (tail.candidate.ref,)


async def test_pe3_the_run_s_own_input_counts() -> None:
    slot = await _step(Gate([VENUE, DATE]), Index([VENUE, DATE])).run_after_notes(VENUE.text, (), [])
    assert _refs(slot) == (DATE.candidate.ref,)


async def test_pe4_an_echo_takes_no_budget_and_leaves_no_reference() -> None:
    held = [UserMessage(content=VENUE.text)]
    with_echo = await _step(Gate([VENUE, DATE]), Index([VENUE, DATE])).run_after_notes("offsite?", (), held)
    without = await _step(Gate([DATE]), Index([DATE])).run_after_notes("offsite?", (), held)
    assert json.dumps(with_echo, sort_keys=True) == json.dumps(without, sort_keys=True)
    assert VENUE.candidate.content_key not in json.dumps(with_echo)


async def test_pe5_only_echoes_is_none_and_the_log_counts_them(caplog: pytest.LogCaptureFixture) -> None:
    held = [UserMessage(content=VENUE.text), UserMessage(content=f"and {DATE.text}")]
    with caplog.at_level(logging.INFO):
        slot = await _step(Gate([VENUE, DATE]), Index([VENUE, DATE])).run_after_notes("offsite?", (), held)
    assert isinstance(slot, dict) and slot["outcome"] == "none" and slot["text"] == NONE_NOTE
    line = logged_line(caplog.records, logging.INFO, "memory.packet")
    assert (line.harness["echoed"], line.harness["shown"]) == (2, 0)


async def test_pe6_no_history_means_no_history_is_left_out_but_the_input_still_is() -> None:
    slot = await _step(Gate([VENUE]), Index([VENUE])).run_after_notes("offsite?", (), None)
    assert _refs(slot) == (VENUE.candidate.ref,)
    # The run's own input does not depend on the history: it is held even when the history is not known.
    slot = await _step(Gate([VENUE, DATE]), Index([VENUE, DATE])).run_after_notes(DATE.text, (), None)
    assert _refs(slot) == (VENUE.candidate.ref,)


async def test_pe7_the_same_inputs_give_the_same_slot_byte_for_byte() -> None:
    held = [UserMessage(content=VENUE.text), _said("ok")]
    slots = [
        json.dumps(await _step(Gate([VENUE, DATE, ANSWER]), Index([VENUE, DATE, ANSWER])).run_after_notes(
            "offsite?", (), held), sort_keys=True)
        for _ in range(2)
    ]
    assert slots[0] == slots[1]
    assert VENUE.candidate.ref not in slots[0]


# ---- through the driver: what the run's history holds, as it renders it ----


def _spec() -> Any:  # noqa: ANN401 - the contracts' spec type
    return minimal_run_spec(max_turns=30, fold_version=RESOLVED_NOTES_FOLD_VERSION)


async def _packet_run(world: World, run_id: str, found: Sequence[Passage], **kernel: Any) -> Any:  # noqa: ANN401
    gate = Gate(found)
    _, port = scripted(answered(100))
    k = world.kernel(port, pre_run=[_step(gate, Index(found), run_id)], **kernel)
    assert (await world.run(k, run_id)).status == "completed"
    (saved,) = [e.data["slots"][PACKET_SLOT] for e in world.events("loop.state_saved", run_id=run_id)
                if PACKET_SLOT in e.data["slots"]]
    return saved


async def test_pe8_driver_a_passage_an_earlier_turn_of_the_conversation_said_is_not_given() -> None:
    world = World()
    world.admit("run-1", text=VENUE.text, spec=_spec())
    _, port = scripted(reply(ANSWER.text))
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"
    world.admit("run-2", text="and the date?", spec=_spec())
    slot = await _packet_run(world, "run-2", [VENUE, ANSWER, DATE])
    assert _refs(slot) == (DATE.candidate.ref,)
    assert packet_note(slot) is not None and packet_note(slot).refs[0] == PACKET_HEADER_REF  # type: ignore[union-attr]


async def test_pe9_driver_imported_history_holds_its_words() -> None:
    world = World()
    legacy = [{"role": "user_query", "content": VENUE.text}, {"role": "bot_response", "content": ANSWER.text}]
    world.admit("run-1", text="and the date?", spec=_spec(), imported=LegacyImport(legacy, 2))
    slot = await _packet_run(world, "run-1", [VENUE, ANSWER, DATE])
    assert _refs(slot) == (DATE.candidate.ref,)


async def _pinned_run(*pinned_texts: str) -> Any:  # noqa: ANN401
    world = World()
    world.admit("run-1", text=VENUE.text, spec=_spec())
    _, port = scripted(reply("noted"))
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"
    world.admit("run-2", text="and the answer?", spec=_spec())
    pinned = tuple(
        row for text in pinned_texts
        for row in ({"role": "user_query", "content": text}, {"role": "bot_response", "content": "Noted."})
    )
    return await _packet_run(world, "run-2", [VENUE, DATE], pinned_history=pinned)


async def test_pe10_driver_pinned_turns_hold_their_words_and_a_dropped_turn_is_given() -> None:
    # The host pinned only the date turn: run-1's question is not in the request, so it is memory again.
    assert _refs(await _pinned_run(DATE.text)) == (VENUE.candidate.ref,)
    # The same run with run-1's turn pinned too: its words are in the request, so they are not memory.
    slot = await _pinned_run(VENUE.text, DATE.text)
    assert _refs(slot) == () and isinstance(slot, dict) and slot["outcome"] == "none"


async def test_pe11_driver_answers_only_history_holds_the_questions_and_answers() -> None:
    world = World()
    world.admit("run-1", text=VENUE.text, spec=_spec())
    _, port = scripted(reply(ANSWER.text))
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"
    world.admit("run-2", text="and the date?", spec=_spec())
    slot = await _packet_run(world, "run-2", [VENUE, ANSWER, DATE], answers_only_history=True)
    assert _refs(slot) == (DATE.candidate.ref,)


async def test_pe12_driver_a_compacted_turn_is_given_again() -> None:
    world = World(extension_writers=WRITERS)
    world.tools.add("lookup", _lookup, tags=[("category", "read")])  # type: ignore[arg-type]
    world.admit("run-1", text=VENUE.text, max_turns=12)
    _, port = scripted(looked_up(300, "q0"), looked_up(300, "q1"), answered(text="first answer"))
    assert (await world.run(world.kernel(port, context=compiler()), "run-1")).status == "completed"
    world.journal.admit("run-2", org_id=ORG, session_id=SESSION, spec=minimal_run_spec(max_turns=8),
                        input_text="and the per diem?", compact=CompactAsk())
    _, port = scripted(answered(text="second answer"))
    assert (await world.run(world.kernel(port, context=compiler(strategy=Summaries())), "run-2")).status == "completed"
    assert world.events("context.compacted", run_id="run-2"), "run-1's turn was compacted"
    world.admit("run-3", text="and the venue?", spec=_spec())
    # Run-2's question is still in run-3's request word for word: the filter is live on this path.
    per_diem = _passage(5, "and the per diem?", day=2)
    slot = await _packet_run(world, "run-3", [VENUE, DATE, per_diem], context=compiler())
    assert per_diem.candidate.ref not in _refs(slot), "a turn the request still holds is not memory"
    assert _refs(slot) == (DATE.candidate.ref, VENUE.candidate.ref), "a summary's words are not the turn's"


async def _lookup(args: Any, ctx: Any) -> Any:  # noqa: ANN401
    from harness_core.kernel.durable import ToolExecution

    return ToolExecution(status="ok", content={"text": f"{args['q']}:" + "x" * 3_000})


class FailsOnce(PlainImportedHistory):
    """The imported history's first rendering fails (a blob read, a storage hiccup); later ones succeed."""

    def __init__(self) -> None:
        self.calls = 0

    async def messages(self, transcript: bytes) -> list[Message]:
        self.calls += 1
        if self.calls == 1:
            raise OSError("storage unavailable")
        return await super().messages(transcript)


async def test_pe13_driver_a_history_that_cannot_be_rendered_leaves_out_only_the_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    legacy = [{"role": "user_query", "content": VENUE.text}]
    world.admit("run-1", text=DATE.text, spec=_spec(), imported=LegacyImport(legacy, 1))
    history = FailsOnce()
    with caplog.at_level(logging.WARNING):
        slot = await _packet_run(world, "run-1", [VENUE, DATE], history=history)
    # The imported turn is not known, so it is served; the run's own input is still held.
    assert _refs(slot) == (VENUE.candidate.ref,)
    assert logged_line(caplog.records, logging.WARNING, "run.pre_run_history_unavailable").harness["errorType"] == "OSError"


class Counted(PlainImportedHistory):
    def __init__(self) -> None:
        self.calls = 0

    async def messages(self, transcript: bytes) -> list[Message]:
        self.calls += 1
        return await super().messages(transcript)


async def test_pe14_driver_the_imported_history_is_rendered_once_so_its_citation_refs_are_seeded_once() -> None:
    world = World()
    legacy = [{"role": "user_query", "content": VENUE.text}]
    world.admit("run-1", text="and the date?", spec=_spec(), imported=LegacyImport(legacy, 1))
    history = Counted()
    await _packet_run(world, "run-1", [VENUE, DATE], history=history)
    assert history.calls == 1, "the first request reuses the rendering the pre-run step read"


# ---- recall_memories: the current request ----


def _recall(gate: recall.Gate, index: recall.Index, held: list[Message]) -> RecallMemoriesTool:
    return RecallMemoriesTool(None, [], passages=PassageRecall(gate, index, log=LOG), held=held)


async def _no_wait(seconds: float) -> None:
    del seconds


def _recalled(call_id: str) -> Reply:
    return Reply(tool_calls=[ToolCallSpec(id=call_id, name="recall_memories", args={"query": "offsite"})],
                 usage=Usage(input_tokens=300, output_tokens=10))


async def _recall_mid_run(*, compiled: bool, observed: bool = True) -> tuple[list[str], Window]:
    """Run-1 said VENUE; run-2 recalls "offsite" twice, grows past the window so run-1's turn is compacted, recalls
    again."""
    world = World(extension_writers=WRITERS)
    world.tools.add("lookup", _lookup, tags=[("category", "read")])  # type: ignore[arg-type]
    held: list[Message] = []
    # One tool across the requests, as a run holds it: its query cache and shown passages carry over.
    tool = _recall(recall.Gate([VENUE, DATE]), recall.Index([VENUE, DATE]), held)
    answers: list[str] = []

    async def recall_memories(args: Any, _ctx: Any) -> Any:  # noqa: ANN401
        from harness_core.kernel.durable import ToolExecution

        answers.append(str((await tool.execute(query=args["query"])).data))
        return ToolExecution(status="ok", content={"text": answers[-1]})

    world.tools.add("recall_memories", recall_memories, tags=[("category", "read")])  # type: ignore[arg-type]
    world.admit("run-1", text=VENUE.text, max_turns=4)
    _, port = scripted(reply("noted"))
    assert (await world.run(world.kernel(port, context=compiler() if compiled else None), "run-1")).status == "completed"
    world.admit("run-2", text="and the date?", max_turns=12)
    _, port = scripted(_recalled("call-r0"), _recalled("call-r0b"), *(looked_up(300, f"q{i}") for i in range(5)), _recalled("call-r1"),
                       answered())
    window = Window(port, limit=14_000)
    context = {"context": compiler(strategy=Summaries())} if compiled else {
        "compactor": compiler(strategy=Summaries()), "auto_compact": True}
    observer = (lambda call: held.__setitem__(slice(None), call.messages)) if observed else None
    kernel = world.kernel(window, request_observer=observer, sleep=_no_wait, **context)  # type: ignore[arg-type]
    assert (await world.run(kernel, "run-2")).status == "completed"
    assert window.refused >= 1 and world.events("context.compacted", run_id="run-2"), "run-1's turn was compacted"
    return answers, window


@pytest.mark.parametrize("compiled", [True, False], ids=["compiler_on", "compiler_off"])
async def test_pe15_driver_recall_leaves_out_what_the_request_holds_and_gives_back_a_turn_compacted_mid_run(
    compiled: bool,
) -> None:
    (first, again, second), window = await _recall_mid_run(compiled=compiled)
    assert DATE.text in first and VENUE.text not in first, "run-1's turn is in the request: not memory"
    assert again == REPEATED_NOTE, "asked again while the request still holds VENUE: searched already"
    last = window.sent[-1].messages
    assert not any(isinstance(m, UserMessage) and not m.injected and m.content == VENUE.text for m in last)
    # The turn is a summary now, so its words are memory again. The same query is not "searched already" (the first
    # answer left out what the request held); DATE was given by the first call.
    assert VENUE.text in second and DATE.text not in second and second != REPEATED_NOTE


@pytest.mark.parametrize("compiled", [True, False], ids=["compiler_on", "compiler_off"])
async def test_pe15b_driver_with_no_request_observer_the_held_turn_is_served(compiled: bool) -> None:
    (first, *_), _ = await _recall_mid_run(compiled=compiled, observed=False)
    assert VENUE.text in first


async def test_pe16_recall_with_no_request_seen_leaves_nothing_out() -> None:
    text = str((await _recall(recall.Gate([VENUE]), recall.Index([VENUE]), []).execute(query="offsite")).data)
    assert VENUE.text in text




async def test_pe17_recall_a_query_nothing_was_held_from_is_still_answered_once() -> None:
    tool = _recall(recall.Gate([VENUE]), recall.Index([VENUE]), [UserMessage(content="unrelated")])
    assert VENUE.text in str((await tool.execute(query="offsite")).data)
    assert str((await tool.execute(query="offsite")).data) == REPEATED_NOTE


async def test_pe18_driver_with_a_pending_compact_nothing_is_counted_as_held() -> None:
    world = World(extension_writers=WRITERS)
    world.tools.add("lookup", _lookup, tags=[("category", "read")])  # type: ignore[arg-type]
    world.admit("run-1", text=VENUE.text, max_turns=12)
    _, port = scripted(looked_up(300, "q0"), looked_up(300, "q1"), answered(text="first answer"))
    assert (await world.run(world.kernel(port, context=compiler()), "run-1")).status == "completed"
    # The person's /compact runs after pre-run: run-1's turn is summarised before the first request sees it.
    world.journal.admit("run-2", org_id=ORG, session_id=SESSION, spec=_spec(), input_text="and the date?",
                        compact=CompactAsk())
    slot = await _packet_run(world, "run-2", [VENUE, DATE], context=compiler(strategy=Summaries()))
    assert world.events("context.compacted", run_id="run-2"), "run-1's turn was compacted"
    assert _refs(slot) == (DATE.candidate.ref, VENUE.candidate.ref)


# ---- the first request's planned auto-compaction, applied at pre-run ----


class Spied:
    """Records the reductions planned without resolving notes: the ones pre-run asks for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.planned: list[Any] = []
        real = _ClaimedRun._planned_reduction

        async def spy(run: _ClaimedRun, ctx: Any, **kw: Any) -> Any:  # noqa: ANN401
            planned = await real(run, ctx, **kw)
            if kw.get("resolve") is False:
                self.planned.append(planned[0])
            return planned

        monkeypatch.setattr(_ClaimedRun, "_planned_reduction", spy)


class Refuses:
    async def compact(self, request: Any) -> Any:  # noqa: ANN401
        raise CompactionFailed("no summary")


def _reducer(compiled: bool, strategy: Any = None, host: Any = None) -> dict[str, Any]:  # noqa: ANN401
    made = compiler(host, strategy=strategy if strategy is not None else Summaries())
    return {"context": made} if compiled else {"compactor": made, "auto_compact": True}


async def _first_request_compacts(
    measured: int, *, compiled: bool = False, strategy: Any = None  # noqa: ANN401
) -> tuple[World, Any]:
    """Run-1 said VENUE over two lookups; run-2's answer (ANSWER) was counted at ``measured`` tokens; run-3's packet
    is planned against the compaction its first request runs."""
    world = World(extension_writers=WRITERS)
    world.tools.add("lookup", _lookup, tags=[("category", "read")])  # type: ignore[arg-type]
    world.admit("run-1", text=VENUE.text, max_turns=12, spec=_spec())
    _, port = scripted(looked_up(300, "q0"), looked_up(300, "q1"), answered(300, text="first answer"))
    assert (await world.run(world.kernel(port), "run-1")).status == "completed"
    world.admit("run-2", text="and the headcount?", spec=_spec())
    _, port = scripted(answered(measured, text=ANSWER.text))
    assert (await world.run(world.kernel(port), "run-2")).status == "completed"
    world.admit("run-3", text="and the venue?", spec=_spec())
    slot = await _packet_run(world, "run-3", [VENUE, ANSWER, DATE], **_reducer(compiled, strategy))
    return world, slot


@pytest.mark.parametrize("compiled", [False, True], ids=["shaped", "compiler_on"])
async def test_pe19_driver_a_turn_the_first_request_compacts_is_given_a_kept_turn_is_not(
    compiled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    spied = Spied(monkeypatch)
    world, slot = await _first_request_compacts(int(WINDOW * 0.9), compiled=compiled)
    (compacted,) = world.events("context.compacted", run_id="run-3")
    assert world.events("context.noted") == [], "no note in the tail the ladder sizes"
    assert VENUE.candidate.ref in _refs(slot), "run-1's turn is only a summary in run-3's first request"
    assert ANSWER.candidate.ref not in _refs(slot), "run-2's kept turn is still in the request: not memory"
    (planned,) = spied.planned
    assert planned is not None and planned.kind == "compact"
    assert {"fromSeq": planned.span.from_seq, "toSeq": planned.span.to_seq} == compacted.data["range"]


async def test_pe20_driver_a_summary_that_fails_still_gives_a_valid_packet() -> None:
    world, slot = await _first_request_compacts(int(WINDOW * 0.9), strategy=Refuses())
    assert world.events("context.compacted", run_id="run-3") == []
    note = packet_note(slot)
    assert note is not None and note.refs[0] == PACKET_HEADER_REF
    assert ANSWER.candidate.ref not in _refs(slot) and DATE.candidate.ref in _refs(slot)


async def test_pe21_driver_below_the_threshold_nothing_changes_and_replay_gives_the_same_slot() -> None:
    slots = []
    for kernel in ({"compiled": False}, {"compiled": False}, {"compiled": True}):
        world, slot = await _first_request_compacts(int(WINDOW * 0.7), **kernel)
        assert world.events("context.compacted", run_id="run-3") == []
        assert _refs(slot) == (DATE.candidate.ref,), "every earlier turn is still in the request"
        slots.append(json.dumps(slot, sort_keys=True))
    assert slots[0] == slots[1]


def test_pe22_an_empty_summary_adds_nothing_held_counts() -> None:
    old = HistoryItem(1, 2, (UserMessage(content=VENUE.text), _said("old answer")))
    asked = HistoryItem(3, 3, (UserMessage(content="queued question"),), user_input=True)
    kept = HistoryItem(4, 5, (UserMessage(content=DATE.text), _said(ANSWER.text)))
    messages = compacted_history([old, asked, kept], (Compaction(SeqSpan(1, 3), ""),))[0]
    assert Held.of(messages) == Held.of([UserMessage(content="queued question"), *kept.messages])


def _texts(note_chars: int) -> dict[str, str]:
    return {"item_1": "Kept: " + "a" * note_chars, "item_2": "Kept: the team is Atlas."}


async def _noted_run(
    note_chars: int, *, compiled: bool, early: bool, text: str = "and the venue?"
) -> tuple[World, Any]:
    """Run-1 said VENUE over two lookups; run-2's answer (ANSWER) was counted above the compaction line; a resolved note
    is journaled by run-2 (in the tail the ladder sizes) or, with ``early``, by run-1 (before it)."""
    world = World(extension_writers=WRITERS)
    world.tools.add("lookup", _lookup, tags=[("category", "read")])  # type: ignore[arg-type]

    def noting(port: Any, noted: bool) -> Any:  # noqa: ANN401
        if not noted:
            return world.kernel(port)
        return world.kernel(port, context=compiler(NotedHost()), notes=Resolver(texts=_texts(note_chars)))

    world.admit("run-1", text=VENUE.text, max_turns=12, spec=_spec())
    _, port = scripted(looked_up(300, "q0"), looked_up(300, "q1"), answered(300, text="first answer"))
    assert (await world.run(noting(port, early), "run-1")).status == "completed"
    world.admit("run-2", text="and the headcount?", spec=_spec())
    _, port = scripted(answered(int(WINDOW * 0.9), text=ANSWER.text))
    assert (await world.run(noting(port, not early), "run-2")).status == "completed"
    assert world.events("context.noted", run_id="run-1" if early else "run-2"), "the note is journaled"
    world.admit("run-3", text=text, spec=_spec())
    kernel = _reducer(compiled, host=NotedHost())
    slot = await _packet_run(world, "run-3", [VENUE, ANSWER, DATE], notes=Resolver(texts=_texts(note_chars)), **kernel)
    return world, slot


@pytest.mark.parametrize("compiled", [False, True], ids=["shaped", "compiler_on"])
async def test_pe23a_driver_a_note_in_the_sized_tail_counts_no_history_as_held(
    compiled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    # Unresolved at pre-run, the note's size is unknown, and it can move where the first request's span ends
    # (planned 4-9 against a journaled 4-15 at 8,000 characters): so nothing is counted as held, at every size.
    slots = []
    for note_chars in (40, 4_000, 8_000):
        with caplog.at_level(logging.INFO):
            world, slot = await _noted_run(note_chars, compiled=compiled, early=False, text=DATE.text)
        assert world.events("context.compacted", run_id="run-3"), "run-3's first request compacts"
        note = packet_note(slot)
        assert note is not None and note.refs[0] == PACKET_HEADER_REF
        # No history is held, so both turns are served; the run's own input (DATE's words) still is held.
        assert _refs(slot) == (ANSWER.candidate.ref, VENUE.candidate.ref)
        line = logged_line(caplog.records, logging.INFO, "run.pre_run_history_unresolved")
        assert line.harness["notes"] == 1
        caplog.clear()
        slots.append(json.dumps(slot, sort_keys=True))
    assert len(set(slots)) == 1, "the note's size cannot change what pre-run believes"


@pytest.mark.parametrize("compiled", [False, True], ids=["shaped", "compiler_on"])
async def test_pe23b_driver_a_note_before_the_sized_tail_keeps_the_filter_live(
    compiled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    spied = Spied(monkeypatch)
    world, slot = await _noted_run(8_000, compiled=compiled, early=True)
    (compacted,) = world.events("context.compacted", run_id="run-3")
    (planned,) = spied.planned
    assert planned is not None and planned.kind == "compact"
    assert {"fromSeq": planned.span.from_seq, "toSeq": planned.span.to_seq} == compacted.data["range"]
    assert VENUE.candidate.ref in _refs(slot), "run-1's turn is only a summary in run-3's first request"
    assert ANSWER.candidate.ref not in _refs(slot), "run-2's kept turn is still in the request: not memory"
