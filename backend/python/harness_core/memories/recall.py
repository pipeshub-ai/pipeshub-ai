"""Recalled memory in a durable run (P7.3), as the standing note (MEM-V2 V1.5).

``MemoryRecallStep`` is a pre-run step: the first attempt asks the run's ``MemorySource`` and journals, as the slot
``pre_run.memory``, which memories the run is given and the standing note naming them (``standing_note``: its key,
references and a hash, never their text). A later attempt reads the slot back and never asks again. Each request
then resolves the note through ``MemoryNoteResolver``, which asks the source what the run is still given: a memory
forgotten or no longer served since renders as a marker, and the journal never holds memory text.

With the context compiler on, ``MemoryContextHost`` hands the note to the kernel as a resolved note (journaled as
references at fold version 9, in the tail below it). Without it, ``MemoryContextShaper`` resolves it the same way and
puts it right before the run's input on each turn, as an injected user message (data, not the system prompt), so the
earlier history keeps its cache-stable prefix. A slot an older worker journaled with the text itself is still given
as that text.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from harness_core.context.notes import (
    REPLACED_NOTE,
    UNAVAILABLE_NOTE_ITEM,
    note_message,
    resolved_note_message,
    resolved_note_text,
)
from harness_core.context.types import ResolvedNote
from harness_core.journal.inline import content_digest
from harness_core.kernel.core.messages import UserMessage
from harness_core.kernel.durable.slots import PRE_RUN_SLOT_PREFIX
from harness_core.memories.render import (
    HEADER,
    MemoryRenderLimits,
    RenderedMemories,
    render_entry,
    render_memories,
)
from harness_core.memories.types import MemoryUnavailable
from harness_core.memories.unavailable import (
    UNAVAILABLE_NOTE,
    MemoryUncheckedAtAdmission,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import tzinfo

    from pydantic import JsonValue

    from harness_core.context.types import HostBands
    from harness_core.kernel.core.messages import Message
    from harness_core.kernel.durable.context_compiler import ContextHost
    from harness_core.kernel.durable.ports import ModelCall, TurnShaper
    from harness_core.kernel.fold import RunState
    from harness_core.logs import HarnessLog
    from harness_core.memories.ports import MemorySource
    from harness_core.memories.types import RecalledMemory

MEMORY_STEP = "memory"
MEMORY_SLOT = PRE_RUN_SLOT_PREFIX + MEMORY_STEP


# The standing note's key, and the reference of its header (what the items are and that they are data).
STANDING_NOTE_KEY = "memory.standing"
HEADER_REF = "memory:header"
_MEMORY_REF = "memory:"
# The ``Id`` of the event contracts: a memory whose id could not be a reference is never given as one.
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def memory_ref(memory_id: str) -> str:
    """The standing note's reference to one memory."""
    return _MEMORY_REF + memory_id


def memory_slot(rendered: RenderedMemories, *, unavailable: bool = False) -> dict[str, JsonValue]:
    """What the pre-run commit journals: per memory shown, its id, scope, kind and label; the standing note naming them
    (its references and a hash of what they say); never their text."""
    shown = [m for m in rendered.shown if _REF.match(memory_ref(m.memory_id))]
    entries: list[JsonValue] = [
        {"memoryId": m.memory_id, "scope": m.scope, "kind": m.kind, "label": dict(m.label)} for m in shown
    ]
    slot: dict[str, JsonValue] = {
        "entries": entries,
        "chars": rendered.chars,
        "truncated": rendered.truncated,
    }
    if shown:
        said = json.dumps([[m.memory_id, m.scope, m.kind, m.content] for m in shown], ensure_ascii=False, separators=(",", ":"))
        slot["note"] = {
            "key": STANDING_NOTE_KEY,
            "refs": [HEADER_REF, *(memory_ref(m.memory_id) for m in shown)],
            "hash": content_digest(said.encode("utf-8")),
        }
        # A worker that reads only ``text`` (an older one resuming the run) says memory could not be checked, never
        # that nothing is remembered; a worker that reads the note ignores it.
        slot["text"] = UNAVAILABLE_NOTE
    if unavailable:
        slot["unavailable"] = True
        # The model is told memory could not be checked: an outage is never shown to it as nothing remembered.
        slot["text"] = UNAVAILABLE_NOTE
    return slot


def standing_note(slot: JsonValue | None) -> ResolvedNote | None:
    """The standing note a run's slot names; None when it was given nothing (or is an older worker's slot)."""
    note = slot.get("note") if isinstance(slot, dict) else None
    if not isinstance(note, dict):
        return None
    key, refs, digest = note.get("key"), note.get("refs"), note.get("hash")
    if not isinstance(key, str) or not isinstance(digest, str) or not isinstance(refs, list) or not refs:
        return None
    return ResolvedNote(key, tuple(str(ref) for ref in refs), digest)


def memory_text(slots: Mapping[str, JsonValue]) -> str:
    """The text journaled in the slot: an older worker's rendered memories, or the note that memory could not be
    checked; empty for a slot that names a standing note or recalled nothing."""
    slot = slots.get(MEMORY_SLOT)
    if not isinstance(slot, dict) or standing_note(slot) is not None:
        return ""
    text = slot.get("text")
    return text if isinstance(text, str) else ""


class MemoryRecallStep:
    """Pre-run step ``memory``: recall, render, journal."""

    key = MEMORY_STEP

    def __init__(
        self,
        source: MemorySource,
        *,
        limits: MemoryRenderLimits | None = None,
        zone: tzinfo | None = None,
        log: HarnessLog,
    ) -> None:
        self._source = source
        self._limits = limits
        self._zone = zone
        self._log = log

    @staticmethod
    def slot_for(memories: Sequence[RecalledMemory], limits: MemoryRenderLimits | None = None) -> dict[str, JsonValue]:
        """The slot for a run given ``memories``."""
        return memory_slot(render_memories(memories, limits))

    async def run(self, input_text: str) -> JsonValue:
        try:
            recalled = await self._source.recall()
        except MemoryUnavailable as exc:
            # A run without its memories is still the user's run: it goes on, and says so.
            self._log.warning("memory.recall_unavailable", reason=MemoryUnavailable.reason_code, errorType=type(exc).__name__)
            slot = memory_slot(render_memories(()), unavailable=True)
            # The host told the person already when it could not check memory at admission; only an outage that
            # starts after admission is the run's to tell them about.
            if isinstance(exc, MemoryUncheckedAtAdmission):
                slot["atAdmission"] = True
            return slot
        rendered = render_memories(recalled, self._limits, zone=self._zone)
        self._log.info(
            "memory.recalled",
            pinned=len(recalled),
            shown=len(rendered.shown),
            chars=rendered.chars,
            truncated=rendered.truncated,
        )
        return memory_slot(rendered)


class MemoryNoteResolver:
    """``NoteResolver`` of the standing note: each memory reference's text while the run is still given that memory,
    and the header's. Asks the source once per request (``recall`` answers what is still there); a reference to a memory
    it no longer gives is left out, so the kernel renders a marker. Raises ``MemoryUnavailable`` when the source cannot
    answer: the request then reads the note as unavailable, never as withdrawn."""

    def __init__(self, source: MemorySource, *, zone: tzinfo | None = None, log: HarnessLog) -> None:
        self._source = source
        self._zone = zone
        self._log = log
        self.asked = 0

    async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
        self.asked += 1
        texts: dict[str, str] = {}
        if HEADER_REF in refs:
            texts[HEADER_REF] = HEADER
        wanted = {ref for ref in refs if ref.startswith(_MEMORY_REF) and ref != HEADER_REF}
        if wanted:
            for memory in await self._source.recall():
                ref = memory_ref(memory.memory_id)
                if ref in wanted:
                    texts[ref] = render_entry(memory, self._zone)
        return texts


def _is_standing_note(message: Message) -> bool:
    """A resolved standing note in the history: every one names the header first, and no other note names it."""
    return isinstance(message, UserMessage) and bool(message.note_refs) and message.note_refs[0] == HEADER_REF


class MemoryContextShaper:
    """Wraps the product's turn shaper; adds the standing note before the run's input, resolved for this request."""

    def __init__(self, inner: TurnShaper, notes: MemoryNoteResolver | None = None, *, log: HarnessLog | None = None) -> None:
        self._inner = inner
        self._notes = notes
        self._log = log

    async def shape(self, call: ModelCall, turn: int, state: RunState) -> ModelCall:
        shaped = await self._inner.shape(call, turn, state)
        # A standing note journaled while the compiler was on (its flag is read per attempt) is already in the
        # history, resolved for this request: the model must read one standing note, from one recall.
        held = [i for i, m in enumerate(shaped.messages) if _is_standing_note(m)]
        note = standing_note(shaped.slots.get(MEMORY_SLOT))
        if note is not None and any(shaped.messages[i].note_refs == note.refs for i in held):
            return shaped
        message = await self._message(shaped.slots)
        if message is None:
            return shaped
        messages = list(shaped.messages)
        for i in held:
            messages[i] = UserMessage(content=note_message([REPLACED_NOTE]), injected=True)
        # Without a known input position the notes go first, never between a tool call and its result.
        at = shaped.input_index if shaped.input_index is not None else 0
        messages.insert(at, message)
        index = at + 1 if shaped.input_index is not None else None
        return replace(shaped, messages=messages, input_index=index)

    async def _message(self, slots: Mapping[str, JsonValue]) -> UserMessage | None:
        note = standing_note(slots.get(MEMORY_SLOT))
        if note is None or self._notes is None:
            text = memory_text(slots)
            return UserMessage(content=text, injected=True) if text else None
        try:
            text = resolved_note_text(note.refs, await self._notes.resolve(note.refs))
        except Exception as exc:
            # As the kernel does for a resolved note: the request goes, every item read as unavailable for now.
            if self._log is not None:
                self._log.warning("memory.note_unavailable", reason=MemoryUnavailable.reason_code, errorType=type(exc).__name__)
            text = note_message([UNAVAILABLE_NOTE_ITEM] * len(note.refs))
        return resolved_note_message(note.refs, text)

    async def enter(self, turn: int, state: RunState) -> None:
        await self._inner.enter(turn, state)

    def __getattr__(self, name: str) -> object:
        return cast("object", getattr(self._inner, name))


class MemoryContextHost:
    """With the context compiler on (P4): the standing note as a resolved note in the notes band.

    The kernel journals it as references at fold version 9, once per session until what it holds changes, and puts
    its text in the volatile tail for a run pinned below 9. A slot an older worker journaled with the text itself is
    the tail's first part, as before.
    """

    def __init__(self, inner: ContextHost) -> None:
        self._inner = inner

    async def bands(self, call: ModelCall, turn: int, state: RunState) -> HostBands:
        bands = await self._inner.bands(call, turn, state)
        slots = {**state.slots, **call.slots}
        note = standing_note(slots.get(MEMORY_SLOT))
        if note is not None:
            return replace(bands, resolved_notes=(note, *bands.resolved_notes))
        text = memory_text(slots)
        if not text:
            return bands
        return replace(bands, tail=(text, *bands.tail))

    def __getattr__(self, name: str) -> object:
        return cast("object", getattr(self._inner, name))


def with_memory(instructions: str, rendered: RenderedMemories) -> str:
    """An engine's instructions with the recalled text appended: input text, never a file it can rewrite."""
    if not rendered.text:
        return instructions
    return f"{instructions}\n\n{rendered.text}" if instructions else rendered.text


__all__ = [
    "HEADER_REF",
    "MEMORY_SLOT",
    "MEMORY_STEP",
    "STANDING_NOTE_KEY",
    "MemoryContextHost",
    "MemoryContextShaper",
    "MemoryNoteResolver",
    "MemoryRecallStep",
    "memory_ref",
    "memory_slot",
    "memory_text",
    "standing_note",
    "with_memory",
]
