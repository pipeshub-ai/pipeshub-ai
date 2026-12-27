"""P7.3 × P4, MEM-V2 V1.5: with the context compiler on (``HARNESS_CONTEXT_COMPILER``), recalled memory is the
standing note: never in the cached system or pinned bands nor the volatile tail, the same on every turn while the
memories stand, and the run's recall still journaled once."""

from __future__ import annotations

from harness_core.context.compiler import TAIL_HEADER
from harness_core.context.notes import RESOLVED_NOTES_FOLD_VERSION, note_message
from harness_core.logs import HarnessLog
from harness_core.memories import (
    MEMORY_SLOT,
    InMemoryMemorySource,
    MemoryContextHost,
    MemoryNoteResolver,
    MemoryRecallStep,
    RecalledMemory,
)
from harness_core.memories.render import HEADER, render_entry
from harness_core.testing.run_spec import minimal_run_spec
from tests.unit.harness_core.context.kernel_support import (
    SYSTEM,
    Host,
    answered,
    compiler,
    looked_up,
)
from tests.unit.harness_core.durable.support import World, scripted

LOG = HarnessLog.named("tests.memories")
PREF = RecalledMemory(
    "mem_pref", "user", "preference", "Prefers answers in German.", {"complete": True, "sources": []}
)


async def test_cb1_the_memory_is_the_standing_note_on_every_turn_and_never_a_cached_band_or_the_tail() -> None:
    """MEM-V2 V1.5: once a resolved note, never in the tail; still never in the system or pinned bands."""
    world = World()
    world.admit(text="what should I wear?", spec=minimal_run_spec(max_turns=30, fold_version=RESOLVED_NOTES_FOLD_VERSION))
    source = InMemoryMemorySource([PREF])
    text = note_message([HEADER, render_entry(PREF)])
    _, port = scripted(looked_up(500, "weather"), answered(600))
    kernel = world.kernel(
        port,
        pre_run=[MemoryRecallStep(source, log=LOG)],
        context=compiler(MemoryContextHost(Host())),
        notes=MemoryNoteResolver(source, log=LOG),
    )
    assert (await world.run(kernel)).status == "completed"
    assert len(port.calls) == 2
    for turn, call in enumerate(port.calls, start=1):
        last = call.messages[-1]
        assert last.content == f"{TAIL_HEADER}\n\nNow: turn {turn}."
        assert call.system == SYSTEM
        assert [m.content for m in call.messages].count(text) == 1
    saved = [e for e in world.events("loop.state_saved") if MEMORY_SLOT in (e.data.get("slots") or {})]  # type: ignore[operator]
    assert len(saved) == 1


async def test_cb2_without_a_recall_the_host_s_bands_are_unchanged() -> None:
    world = World()
    world.admit(text="hello")
    _, port = scripted(answered(100))
    kernel = world.kernel(port, context=compiler(MemoryContextHost(Host())))
    assert (await world.run(kernel)).status == "completed"
    assert port.calls[0].messages[-1].content == f"{TAIL_HEADER}\n\nNow: turn 1."
