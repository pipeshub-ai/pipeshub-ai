"""How a worker fits a step's events into commits the journal accepts.

A commit carries at most ``MAX_COMMIT_EVENTS`` events (the contract's
``journal.maxCommitEvents``; Node refuses more) and at most
``COMMIT_EVENTS_MAX_BYTES`` of events on the wire (Node's commit route refuses a
body over ``COMMIT_MAX_BYTES`` with 413, and one of more than ``COMMIT_MAX_ITEMS``
array items and object keys with 400). A step that makes more is sent as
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

from harness_core.contracts import dump_contract
from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.journal.bounds import (
    COMMIT_EVENTS_MAX_BYTES,
    COMMIT_EVENTS_MAX_ITEMS,
    json_items,
)
from harness_core.journal.types import (
    Cancelled,
    CommitRejected,
    Complete,
    Fail,
    NewEvent,
    Quarantine,
    Suspend,
    Transition,
    Yield,
)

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


def transition_wire(transition: Transition) -> dict[str, JsonValue]:
    """The Node transition for a worker ``Transition`` (the S1 status plus its detail), as a commit's body carries it."""
    match transition:
        case Suspend(reason=reason, interaction_id=interaction_id):
            detail: dict[str, JsonValue] = {"kind": "suspend", "reason": reason}
            if interaction_id is not None:
                detail["interactionId"] = interaction_id
            status = "waiting_approval" if reason == "approval" else "paused"
            return {"status": status, "detail": detail}
        case Yield(not_before=not_before, reason=reason, checkpoint_ref=ref):
            detail = {"kind": "yield", "reason": reason, "notBefore": not_before}
            if ref is not None:
                detail["checkpointRef"] = ref
            return {"status": "queued", "detail": detail}
        case Complete(outcome=outcome, leaves_input=leaves_input, child_result=result, truncated_by=truncated_by):
            wire: dict[str, JsonValue] = {
                "status": "completed",
                "outcome": "needs_input" if outcome == "needs_input" else "answer",
            }
            if leaves_input:
                wire["leavesInput"] = True
            if truncated_by is not None:
                wire["truncatedBy"] = truncated_by
            if result is not None:
                wire["childResult"] = {
                    "resultRef": dump_contract(result.result_ref),
                    "labels": dict(result.labels),
                }
            return wire
        case Fail(error_type=error_type, message=message, servers=servers, memory_limit_mb=memory_limit_mb):
            wire = {"status": "failed", "errorType": error_type}
            failed: dict[str, JsonValue] = {"kind": "fail"}
            if message:
                failed["message"] = message
            if servers:
                failed["servers"] = list(servers)
            if memory_limit_mb is not None:
                failed["memoryLimitMb"] = memory_limit_mb
            wire["detail"] = failed
            return wire
        case Cancelled():
            return {"status": "cancelled"}
        case Quarantine(attempts=attempts, last_error_type=last_error_type):
            detail = {"kind": "quarantine", "attempts": attempts}
            if last_error_type:
                detail["lastErrorType"] = last_error_type
            return {
                "status": "failed",
                "errorType": last_error_type or "quarantined",
                "detail": detail,
            }
        case _:  # pragma: no cover - exhaustive
            raise CommitRejected(f"unknown transition {transition!r}")


def commit_body(
    command_id: str,
    attempt_id: str,
    fence: int,
    events: Iterable[NewEvent],
    transition: Transition | None = None,
) -> dict[str, JsonValue]:
    """A commit's body as the journal client sends it to Node's commit route."""
    body: dict[str, JsonValue] = {
        "commandId": command_id,
        "attemptId": attempt_id,
        "fence": fence,
        "events": [event_wire(event) for event in events],
        "legacyEvents": [],
        "outbox": [],
    }
    if transition is not None:
        body["transition"] = transition_wire(transition)
    return body


def json_bytes(value: object) -> int:
    """``value``'s size as httpx encodes a JSON body (compact, UTF-8, ``ensure_ascii=False``)."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def event_bytes(event: NewEvent) -> int:
    """``event``'s bytes in a commit's body."""
    return json_bytes(event_wire(event))


# An item's share of a commit's bytes: events that use up the item limit use up the byte limit too.
_ITEM_BYTES: Final = -(-COMMIT_EVENTS_MAX_BYTES // COMMIT_EVENTS_MAX_ITEMS)
# Items an event has without being charged for them, so an ordinary event is counted by its bytes alone.
_FREE_ITEMS: Final = 32


def _event_share(event: NewEvent) -> int:
    wire = event_wire(event)
    return max(json_bytes(wire) + 1, (json_items(wire)[0] - _FREE_ITEMS) * _ITEM_BYTES)


def commit_bytes(events: Iterable[NewEvent]) -> int:
    """What ``events`` take of a commit's body: each event and the comma after it, or its items' share of the body
    when that is more, so what fits by this number is within both of Node's limits."""
    return sum(_event_share(event) for event in events)


def _saved_bytes(slots: Mapping[str, JsonValue]) -> int:
    """What the ``loop.state_saved`` that closes a part with ``slots`` takes of it."""
    return commit_bytes([NewEvent(STATE_SAVED, {"slots": dict(slots)})]) if slots else 0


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
        return len(current) + count + (1 if merged else 0) <= limit and used + size + _saved_bytes(merged) <= max_bytes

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


def group(
    batch: Sequence[NewEvent | CommitUnit],
    limit: int = MAX_COMMIT_EVENTS,
    max_bytes: int = COMMIT_EVENTS_MAX_BYTES,
) -> list[list[CommitUnit]]:
    """``batch``'s units, in order, in the parts ``pack`` would make of them, kept as units: a caller that commits
    the last part later still tells its units apart. A unit larger than a commit is a part of its own (``pack``
    cuts it when it is committed)."""
    parts: list[list[CommitUnit]] = []
    current: list[CommitUnit] = []
    count = used = 0
    slots: dict[str, JsonValue] = {}
    for unit in units(batch):
        size = commit_bytes(unit.events)
        merged = {**slots, **unit.slots}
        over = count + unit.size + (1 if merged else 0) > limit or used + size + _saved_bytes(merged) > max_bytes
        if current and over:
            parts.append(current)
            current, count, used, merged = [], 0, 0, dict(unit.slots)
        current.append(unit)
        count, used, slots = count + unit.size, used + size, merged
    if current:
        parts.append(current)
    return parts


__all__ = [
    "MAX_COMMIT_EVENTS",
    "STATE_SAVED",
    "CommitUnit",
    "commit_body",
    "commit_bytes",
    "event_bytes",
    "event_wire",
    "group",
    "json_bytes",
    "pack",
    "transition_wire",
    "units",
]
