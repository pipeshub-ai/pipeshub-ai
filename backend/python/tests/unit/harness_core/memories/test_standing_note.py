"""MEM-V2 V1.5 (T-18f, host half): the standing layer is a resolved note. The pre-run step journals which memories
the run was given and a hash, never their text; each request resolves them through the run's ``MemorySource`` as it
stands then, so a memory that is no longer served leaves the next request as a marker. With the context compiler on,
the memories are the ``memory.standing`` note (journaled as references at fold version 9, in the tail below it);
without it, the turn shaper resolves the same items before the run's input."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from harness_core.context.notes import (
    MISSING_NOTE_ITEM,
    REPLACED_NOTE,
    RESOLVED_NOTES_FOLD_VERSION,
    UNAVAILABLE_NOTE_ITEM,
    note_message,
)
from harness_core.logs import HarnessLog
from harness_core.memories import (
    MEMORY_SLOT,
    InMemoryMemorySource,
    MemoryContextHost,
    MemoryContextShaper,
    MemoryNoteResolver,
    MemoryRecallStep,
    RecalledMemory,
)
from harness_core.memories.recall import (
    HEADER_REF,
    STANDING_NOTE_KEY,
    memory_ref,
    memory_text,
    standing_note,
)
from harness_core.memories.render import HEADER
from harness_core.memories.unavailable import UNAVAILABLE_NOTE
from harness_core.testing.durable_ports import PassThroughTurnShaper
from harness_core.testing.run_spec import minimal_run_spec
from tests.support.log_capture import assert_not_logged, logged_line
from tests.unit.harness_core.context.kernel_support import (
    Host,
    answered,
    compiler,
    looked_up,
)
from tests.unit.harness_core.context.test_resolved_notes import _journal_text
from tests.unit.harness_core.durable.support import World, scripted

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import pytest

    from harness_core.kernel.durable.ports import ModelCall

LOG = HarnessLog.named("tests.memories")
PREF = RecalledMemory("mem_pref", "user", "preference", "Prefers answers in German.", {"complete": True, "sources": []})
TEAM = RecalledMemory("mem_team", "user", "fact", "Works on the Atlas team.", {"complete": True, "sources": []})
ENTRY_PREF = '<memory id="mem_pref" scope="user" kind="preference">Prefers answers in German.</memory>'
ENTRY_TEAM = '<memory id="mem_team" scope="user" kind="fact">Works on the Atlas team.</memory>'
NOTE = note_message([HEADER, ENTRY_PREF, ENTRY_TEAM])


def _spec(fold_version: int = RESOLVED_NOTES_FOLD_VERSION) -> Any:  # noqa: ANN401 - the spec type is the contracts'
    return minimal_run_spec(max_turns=30, fold_version=fold_version)


async def _compiled(world: World, source: InMemoryMemorySource, *replies: object, run_id: str = "run-1",
                    fold_version: int = RESOLVED_NOTES_FOLD_VERSION, text: str = "what should I wear?") -> list[ModelCall]:
    world.admit(run_id, text=text, spec=_spec(fold_version))
    _, port = scripted(*replies)  # type: ignore[arg-type]
    kernel = world.kernel(
        port,
        pre_run=[MemoryRecallStep(source, log=LOG)],
        context=compiler(MemoryContextHost(Host())),
        notes=MemoryNoteResolver(source, log=LOG),
    )
    assert (await world.run(kernel, run_id)).status == "completed"
    return port.calls


def _texts(call: ModelCall) -> list[str]:
    return [m.content for m in call.messages if isinstance(m.content, str)]


async def test_sn1_compiler_at_fold_9_the_memories_are_one_resolved_note_and_the_journal_holds_no_text() -> None:
    world = World()
    calls = await _compiled(world, InMemoryMemorySource([PREF, TEAM]), looked_up(500, "weather"), answered(600))
    for call in calls:
        assert _texts(call).count(NOTE) == 1
        assert all("Prefers answers in German." not in t for t in _texts(call)[-1:]), "not in the per-request tail"
    noted = world.events("context.noted")
    assert [(e.data["key"], e.data["refs"]) for e in noted] == [
        (STANDING_NOTE_KEY, [HEADER_REF, memory_ref("mem_pref"), memory_ref("mem_team")]),
    ]
    journal = await _journal_text(world)
    assert "Prefers answers in German." not in journal and "Atlas" not in journal
    slot = next(e.data["slots"][MEMORY_SLOT] for e in world.events("loop.state_saved") if MEMORY_SLOT in (e.data.get("slots") or {}))
    assert slot["text"] == UNAVAILABLE_NOTE, "only the fixed note an older worker shows"
    assert all(UNAVAILABLE_NOTE not in t for c in calls for t in _texts(c))
    assert [e["memoryId"] for e in slot["entries"]] == ["mem_pref", "mem_team"]


async def test_sn2_a_run_pinned_below_fold_9_gets_the_same_text_in_the_tail_and_no_noted_event() -> None:
    world = World()
    calls = await _compiled(world, InMemoryMemorySource([PREF, TEAM]), answered(300), fold_version=RESOLVED_NOTES_FOLD_VERSION - 1)
    # Below fold 9 the kernel sends the resolved text unjournaled after the tail; nothing is journaled for it.
    assert NOTE in _texts(calls[0])
    assert world.events("context.noted") == []
    assert "Prefers answers in German." not in await _journal_text(world)


async def test_sn3_a_memory_forgotten_mid_run_is_a_marker_from_the_next_request_on() -> None:
    world = World()
    source = InMemoryMemorySource([PREF, TEAM])
    world.admit("run-1", text="plan my week", spec=_spec())
    _, port = scripted(looked_up(500, "calendar"), answered(600))

    class Forgets(MemoryNoteResolver):
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            if self.asked == 1:
                source.forget("mem_team")
            return await super().resolve(refs)

    kernel = world.kernel(port, pre_run=[MemoryRecallStep(source, log=LOG)], context=compiler(MemoryContextHost(Host())),
                          notes=Forgets(source, log=LOG))
    assert (await world.run(kernel, "run-1")).status == "completed"
    first, second = (_texts(c) for c in port.calls)
    assert NOTE in first
    assert note_message([HEADER, ENTRY_PREF, MISSING_NOTE_ITEM]) in second
    assert all("Atlas" not in t for t in second)


async def test_sn4_a_memory_store_that_cannot_answer_renders_unavailable_and_the_run_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    source = InMemoryMemorySource([PREF])
    world.admit("run-1", text="hello", spec=_spec())
    _, port = scripted(answered(100))
    class Down(MemoryNoteResolver):
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            source.down = True
            return await super().resolve(refs)

    kernel = world.kernel(port, pre_run=[MemoryRecallStep(source, log=LOG)], context=compiler(MemoryContextHost(Host())),
                          notes=Down(source, log=LOG))
    with caplog.at_level(logging.DEBUG):
        assert (await world.run(kernel, "run-1")).status == "completed"
    assert note_message([UNAVAILABLE_NOTE_ITEM, UNAVAILABLE_NOTE_ITEM]) in _texts(port.calls[0])
    logged_line(caplog.records, logging.WARNING, "context.notes_unavailable")
    assert_not_logged(caplog.records, "Prefers answers in German", "German")


async def test_sn5_without_the_compiler_the_shaper_resolves_the_same_items_before_the_input() -> None:
    world = World()
    source = InMemoryMemorySource([PREF, TEAM])
    world.admit("run-1", text="what should I wear?", spec=_spec())
    _, port = scripted(looked_up(500, "weather"), answered(600))

    class Forgets(MemoryNoteResolver):
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            if self.asked == 1:
                source.forget("mem_pref")
            return await super().resolve(refs)

    shaper = MemoryContextShaper(PassThroughTurnShaper(), Forgets(source, log=LOG))
    kernel = world.kernel(port, pre_run=[MemoryRecallStep(source, log=LOG)], shaper=shaper)
    assert (await world.run(kernel, "run-1")).status == "completed"
    first, second = port.calls
    at = first.input_index
    assert at is not None and first.messages[at - 1].content == NOTE
    assert first.messages[at - 1].injected
    assert first.messages[at - 1].note_refs == (HEADER_REF, memory_ref("mem_pref"), memory_ref("mem_team"))
    assert note_message([HEADER, MISSING_NOTE_ITEM, ENTRY_TEAM]) in _texts(second)
    assert "Prefers answers in German." not in await _journal_text(world)


async def test_sn6_the_standing_note_is_journaled_once_per_session_and_again_when_what_it_holds_changes() -> None:
    world = World()
    source = InMemoryMemorySource([PREF])
    await _compiled(world, source, answered(100), run_id="run-1")
    await _compiled(world, source, answered(100), run_id="run-2")
    assert len(world.events("context.noted")) == 1
    await _compiled(world, InMemoryMemorySource([PREF, TEAM]), answered(100), run_id="run-3")
    hashes = [e.data["hash"] for e in world.events("context.noted")]
    assert len(hashes) == 2 and hashes[0] != hashes[1]


async def test_sn7_nothing_recalled_no_note_and_no_message() -> None:
    world = World()
    calls = await _compiled(world, InMemoryMemorySource([]), answered(100))
    assert world.events("context.noted") == []
    assert all(HEADER not in t for t in _texts(calls[0]))


def test_sn8_the_note_is_a_function_of_the_slot_and_its_hash_follows_what_it_holds() -> None:
    one = MemoryRecallStep.slot_for([PREF])
    again = MemoryRecallStep.slot_for([PREF])
    edited = MemoryRecallStep.slot_for([RecalledMemory("mem_pref", "user", "preference", "Prefers English.", {})])
    assert standing_note(one) == standing_note(again)
    assert standing_note(one).hash != standing_note(edited).hash
    assert standing_note(MemoryRecallStep.slot_for([])) is None
    assert standing_note({"text": "an old run's slot"}) is None
    assert "Prefers" not in json.dumps(one)


async def test_sn9_the_resolver_serves_only_what_the_run_is_still_given_and_its_header() -> None:
    source = InMemoryMemorySource([PREF, TEAM])
    resolver = MemoryNoteResolver(source, log=LOG)
    got = await resolver.resolve([HEADER_REF, memory_ref("mem_pref"), memory_ref("mem_other"), "unrelated"])
    # TEAM is still given to the run, but this note did not ask for it.
    assert got == {HEADER_REF: HEADER, memory_ref("mem_pref"): ENTRY_PREF}
    assert await resolver.resolve([memory_ref("mem_team")]) == {memory_ref("mem_team"): ENTRY_TEAM}


async def test_sn9b_the_note_shows_the_day_a_memory_was_learned_in_the_person_s_zone() -> None:
    # 2026-12-20T23:59:59.999Z: 2026-12-21 in Tokyo.
    dated = RecalledMemory("mem_move", "user", "fact", "Moved to Lisbon.", learned_at=1_797_811_199_999)
    source = InMemoryMemorySource([dated, PREF])
    resolver = MemoryNoteResolver(source, zone=ZoneInfo("Asia/Tokyo"), log=LOG)
    got = await resolver.resolve([memory_ref("mem_move"), memory_ref("mem_pref")])
    assert got[memory_ref("mem_move")] == (
        '<memory id="mem_move" scope="user" kind="fact" learned="2026-12-21">Moved to Lisbon.</memory>'
    )
    assert got[memory_ref("mem_pref")] == ENTRY_PREF
    utc = await MemoryNoteResolver(source, log=LOG).resolve([memory_ref("mem_move")])
    assert 'learned="2026-12-20"' in utc[memory_ref("mem_move")]


async def test_sn10_on_the_shaped_path_a_store_that_cannot_answer_renders_unavailable_and_logs_no_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    source = InMemoryMemorySource([PREF])
    world.admit("run-1", text="hello", spec=_spec())
    _, port = scripted(answered(100))

    class Down(MemoryNoteResolver):
        async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
            source.down = True
            return await super().resolve(refs)

    shaper = MemoryContextShaper(PassThroughTurnShaper(), Down(source, log=LOG), log=LOG)
    with caplog.at_level(logging.DEBUG):
        kernel = world.kernel(port, pre_run=[MemoryRecallStep(source, log=LOG)], shaper=shaper)
        assert (await world.run(kernel, "run-1")).status == "completed"
    assert note_message([UNAVAILABLE_NOTE_ITEM, UNAVAILABLE_NOTE_ITEM]) in _texts(port.calls[0])
    logged_line(caplog.records, logging.WARNING, "memory.note_unavailable")
    assert_not_logged(caplog.records, "Prefers answers in German", "German")


async def test_sn11_an_older_worker_s_slot_with_text_is_still_the_tail_s_first_part() -> None:
    from harness_core.kernel.durable.ports import ModelCall

    host = MemoryContextHost(Host())
    old_slot = {"text": "Remembered: answers in German.", "entries": []}
    state = SimpleNamespace(slots={})
    bands = await host.bands(ModelCall(messages=[], slots={MEMORY_SLOT: old_slot}), 1, state)  # type: ignore[arg-type]
    assert bands.tail[0] == "Remembered: answers in German."
    assert bands.resolved_notes == ()


def test_sn12_a_memory_whose_id_could_not_be_a_reference_is_left_out_of_the_note_and_the_entries() -> None:
    """The ``context.noted`` contract refuses a reference outside ``Id``: such a memory would drop the whole note."""
    odd = RecalledMemory("mem/with/slashes", "user", "fact", "Odd id.", {})
    slot = MemoryRecallStep.slot_for([PREF, odd])
    note = standing_note(slot)
    assert note is not None and note.refs == (HEADER_REF, memory_ref("mem_pref"))
    assert [e["memoryId"] for e in slot["entries"]] == ["mem_pref"]  # type: ignore[index, union-attr]


async def _shaped(world: World, source: InMemoryMemorySource, run_id: str) -> tuple[list[ModelCall], MemoryNoteResolver]:
    """A run with the context compiler off, the kernel given the note resolver as assembly gives it."""
    world.admit(run_id, text="and tomorrow?", spec=_spec())
    _, port = scripted(answered(100))
    resolver = MemoryNoteResolver(source, log=LOG)
    kernel = world.kernel(
        port,
        pre_run=[MemoryRecallStep(source, log=LOG)],
        shaper=MemoryContextShaper(PassThroughTurnShaper(), resolver),
        notes=resolver,
    )
    assert (await world.run(kernel, run_id)).status == "completed"
    return port.calls, resolver


async def test_sn13_compiler_off_after_a_journaled_standing_note_the_model_reads_it_once_from_one_recall() -> None:
    """The compiler flag is read per attempt: a session whose standing note was journaled under the compiler, then
    shaped without it, holds that note in its history already; the shaper adds no second copy and asks no second time."""
    world = World()
    source = InMemoryMemorySource([PREF, TEAM])
    await _compiled(world, source, answered(100), run_id="run-1")
    calls, resolver = await _shaped(world, source, "run-2")
    assert _texts(calls[0]).count(NOTE) == 1
    assert sum(HEADER in t for t in _texts(calls[0])) == 1
    assert resolver.asked == 1


async def test_sn14_compiler_off_with_a_different_standing_note_journaled_the_earlier_one_reads_as_replaced() -> None:
    world = World()
    await _compiled(world, InMemoryMemorySource([PREF]), answered(100), run_id="run-1")
    calls, _ = await _shaped(world, InMemoryMemorySource([PREF, TEAM]), "run-2")
    texts = _texts(calls[0])
    assert sum(HEADER in t for t in texts) == 1, "the model never reads two standing notes"
    assert texts.count(NOTE) == 1
    assert note_message([REPLACED_NOTE]) in texts
    at = calls[0].input_index
    assert at is not None and calls[0].messages[at - 1].content == NOTE


def test_sn15_an_older_worker_resuming_a_reference_only_slot_says_memory_could_not_be_checked() -> None:
    """A worker that reads only the slot's ``text`` cannot resolve the note: it tells the model memory could not be
    checked (never "nothing remembered"), and the slot still holds no memory text. This build reads the note instead."""
    slot = MemoryRecallStep.slot_for([PREF, TEAM])
    old_worker_reads = slot["text"]
    assert old_worker_reads == UNAVAILABLE_NOTE
    assert "German" not in json.dumps(slot) and "Atlas" not in json.dumps(slot)
    assert memory_text({MEMORY_SLOT: slot}) == ""
    assert "text" not in MemoryRecallStep.slot_for([])
