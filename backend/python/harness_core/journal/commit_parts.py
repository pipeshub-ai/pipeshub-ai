"""How a worker fits a step's events into commits the journal accepts.

A commit carries at most ``MAX_COMMIT_EVENTS`` events (the contract's
``journal.maxCommitEvents``; Node refuses more) and at most
``COMMIT_EVENTS_MAX_BYTES`` of events on the wire (Node's commit route refuses a
body over ``COMMIT_MAX_BYTES`` with 413). A step that makes more is sent as
consecutive commits under the same attempt and fence. ``pack`` decides where
they are cut: a ``CommitUnit`` is what one piece of work journals and stays in
one commit, so a crash between two commits leaves that work either journaled
whole or not at all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from pydantic import JsonValue

from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.journal.bounds import COMMIT_EVENTS_MAX_BYTES
from harness_core.journal.types import NewEvent

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

MAX_COMMIT_EVENTS: Final[int] = RELEASE_DEFAULTS.journal.max_commit_events
STATE_SAVED: Final = "loop.state_saved"
_NO_SLOTS: Final[Mapping[str, JsonValue]] = MappingProxyType({})


@dataclass(frozen=True)
class CommitUnit:
    """Events that commit together, and the slots they set.

    The slots of every unit in a part are journaled as one ``loop.state_saved``
    at the part's end, so a unit's slots are never in a later commit than its
    events.
    """

    events: tuple[NewEvent, ...]
    slots: Mapping[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    @property
    def size(self) -> int:
        return len(self.events)


def event_wire(event: NewEvent) -> dict[str, JsonValue]:
    """``event`` as a commit's body carries it (the journal client sends this)."""
    wire: dict[str, JsonValue] = {
        "type": event.type,
        "schemaVersion": 1,
        "critical": event.critical,
        "visibility": event.visibility,
        "data": event.data,
    }
    if event.labels is not None:
        wire["labels"] = event.labels
    return wire


def json_bytes(value: object) -> int:
    """``value``'s size as httpx encodes a JSON body (compact, UTF-8, ``ensure_ascii=False``)."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def event_bytes(event: NewEvent) -> int:
    """``event``'s bytes in a commit's body."""
    return json_bytes(event_wire(event))


def commit_bytes(events: Iterable[NewEvent]) -> int:
    """What ``events`` take of a commit's body (each event and the comma after it)."""
    return sum(event_bytes(event) + 1 for event in events)


def units(events: Iterable[NewEvent | CommitUnit]) -> list[CommitUnit]:
    """Each bare event is a unit of its own."""
    return [e if isinstance(e, CommitUnit) else CommitUnit((e,)) for e in events]


def pack(
    batch: Sequence[NewEvent | CommitUnit],
    limit: int = MAX_COMMIT_EVENTS,
    max_bytes: int = COMMIT_EVENTS_MAX_BYTES,
) -> list[list[NewEvent]]:
    """``batch`` as consecutive parts of at most ``limit`` events and ``max_bytes`` on the wire, in order.

    A unit larger than a commit cannot be atomic: it is cut at event
    boundaries, first events first, and its slots go with its first piece. One
    event larger than ``max_bytes`` cannot be cut at all and goes in a part of
    its own: the bounds on what an event carries (``journal.bounds``) keep it
    under Node's limit.
    """
    if limit < 2:
        # One event and the slots it sets must fit together.
        raise ValueError(f"a commit holds at least two events, got {limit}")
    parts: list[list[NewEvent]] = []
    current: list[NewEvent] = []
    used = 0
    slots: dict[str, JsonValue] = {}

    def close() -> None:
        nonlocal current, used, slots
        if slots:
            current.append(NewEvent(STATE_SAVED, {"slots": slots}))
        if current:
            parts.append(current)
        current, used, slots = [], 0, {}

    def fits(count: int, size: int, adding: Mapping[str, JsonValue]) -> bool:
        merged = {**slots, **adding} if adding else slots
        saved = commit_bytes([NewEvent(STATE_SAVED, {"slots": merged})]) if merged else 0
        return len(current) + count + (1 if merged else 0) <= limit and used + size + saved <= max_bytes

    for unit in units(batch):
        sizes = [commit_bytes([event]) for event in unit.events]
        if current and not fits(unit.size, sum(sizes), unit.slots):
            close()
        if fits(unit.size, sum(sizes), unit.slots):
            current.extend(unit.events)
            used += sum(sizes)
            slots.update(unit.slots)
            continue
        adding: Mapping[str, JsonValue] = unit.slots
        for event, size in zip(unit.events, sizes, strict=True):
            if current and not fits(1, size, adding):
                close()
            current.append(event)
            used += size
            slots.update(adding)
            adding = _NO_SLOTS
    close()
    return parts


__all__ = [
    "MAX_COMMIT_EVENTS",
    "STATE_SAVED",
    "CommitUnit",
    "commit_bytes",
    "event_bytes",
    "event_wire",
    "json_bytes",
    "pack",
    "units",
]
