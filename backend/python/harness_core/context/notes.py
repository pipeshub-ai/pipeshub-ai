"""The host's notes (P4.11): context that holds until it changes, journaled as history when it is new.

A provider's prompt cache reuses a prefix only where an earlier request ended (P4.11's simulator, checked against
P4.10's sample). A volatile message after the history, which each next request removes, therefore leaves nothing
reusable but the system and tools. A note instead is journaled once, where it first applies (before the run's input
when the run starts, after the history when it appears mid-run), and every later request repeats its bytes.

A resolved note (``HostBands.resolved_notes``, fold version 9) sits in the same place but is journaled as its key,
references and hash (``context.noted``). Its text comes from the host's resolver on every compile, so the journal
holds none of it and an item that may no longer be shown becomes a marker at the next request.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harness_core.kernel.core.messages import TextPart, UserMessage

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import JsonValue

    from harness_core.kernel.core.messages import Message

# Loop slot holding the note texts this run journaled, in order.
NOTES_SLOT = "context.notes"
# Notes ride in a user-role message only because the history has no other role for them; they are the host's words.
NOTE_HEADER = "Context from the system, not a message from the user:"


def note_message(texts: Sequence[str]) -> str:
    """The texts as one note; empty when there are none."""
    joined = "\n\n".join(text for text in texts if text)
    return f"{NOTE_HEADER}\n\n{joined}" if joined else ""


# What a reference the resolver no longer answers for renders as.
MISSING_NOTE_ITEM = "[An item of this note is no longer available.]"
# What every reference renders as while the resolver cannot answer: unknown for now, never "withdrawn".
UNAVAILABLE_NOTE_ITEM = "[This note could not be loaded right now.]"
# What a note the host handed over malformed is replaced by in the request it was meant for; nothing is journaled.
INVALID_NOTE = "[A note could not be shown.]"
# What an earlier note renders as once a later note with its key is journaled: the model never sees both.
REPLACED_NOTE = "[A note replaced by a later one.]"
# What a summary is given for a resolved note it covers: its text stays out of the journal, and the note is
# journaled again after the summary.
SUMMARISED_NOTE = "[A note, shown again after this summary.]"
# The first fold version whose runs journal resolved notes; a run pinned below it takes them in the tail.
RESOLVED_NOTES_FOLD_VERSION = 9


def resolved_items(refs: Sequence[str], texts: Mapping[str, str]) -> list[str]:
    """Each reference's text, or the marker where the resolver gave none."""
    return [texts.get(ref) or MISSING_NOTE_ITEM for ref in refs]


def resolved_note_text(refs: Sequence[str], texts: Mapping[str, str]) -> str:
    """A resolved note's message."""
    return note_message(resolved_items(refs, texts))


def note_reference(refs: Sequence[str]) -> str:
    """What a trace, a transcript or any other record keeps for a resolved note: its references, never its text."""
    return f"[resolved note: {', '.join(refs)}]"


def resolved_note_message(refs: Sequence[str], text: str) -> UserMessage:
    """A resolved note as the model reads it, tagged with its references for every other reader."""
    return UserMessage(content=text, injected=True, note_refs=tuple(refs))


def journaled_notes(value: JsonValue | None) -> tuple[str, ...]:
    return tuple(str(text) for text in value) if isinstance(value, list) else ()


def held(history: Sequence[Message], text: str) -> bool:
    """Whether a note carrying ``text`` is in ``history`` (a compaction may have summarised it away)."""
    return any(isinstance(m, UserMessage) and m.injected and text in _text(m) for m in history)


def new_notes(notes: Sequence[str], journaled: Sequence[str]) -> tuple[str, ...]:
    """The host's notes this run has not journaled yet, in the host's order."""
    seen = set(journaled)
    return tuple(dict.fromkeys(text for text in notes if text and text not in seen))


def _text(message: Message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(p.text for p in content if isinstance(p, TextPart))


__all__ = [
    "INVALID_NOTE",
    "MISSING_NOTE_ITEM",
    "NOTES_SLOT",
    "NOTE_HEADER",
    "REPLACED_NOTE",
    "RESOLVED_NOTES_FOLD_VERSION",
    "SUMMARISED_NOTE",
    "UNAVAILABLE_NOTE_ITEM",
    "held",
    "journaled_notes",
    "new_notes",
    "note_message",
    "note_reference",
    "resolved_items",
    "resolved_note_message",
    "resolved_note_text",
]
