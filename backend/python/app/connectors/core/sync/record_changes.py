"""Listeners that hear which records a write created or changed, once that write committed.

A listener is told, after the outermost transaction of a write commits, the records it created or changed. A write that
rolled back is never reported. Listeners are called synchronously and never awaited, so a listener only hands the
changes on; an exception it raises is logged and the write goes on as if nothing listened.

"Committed" is the transaction block's own exit. With ``NEO4J_EXPLICIT_TRANSACTIONS=false`` each Neo4j statement commits on
its own, so a write that later fails in the same block can stay stored without being reported.

With no listener registered nothing is collected and the processor behaves as if this module did not exist.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from app.connectors.core.sync.run_context import RecordOutcome
    from app.models.entities import Record

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecordChange:
    """One record a committed write created or changed: identifiers only, never a name, path, link or source id."""

    record_id: str
    org_id: str | None
    origin: str | None
    outcome: RecordOutcome

    @classmethod
    def written(cls, record: Record, outcome: RecordOutcome) -> RecordChange:
        return cls(record_id=record.id, org_id=record.org_id or None, origin=_value(record.origin), outcome=outcome)


def _value(member: object) -> str | None:
    value = getattr(member, "value", member)
    return value if isinstance(value, str) and value else None


class RecordChangeListener(Protocol):
    def wants(self) -> bool:
        """Whether to hear the write starting now in this context. Asked before a write collects its changes, and again
        before each call to ``on_changes``."""
        ...

    def on_changes(self, changes: Sequence[RecordChange]) -> Collection[str]:
        """Hear committed changes. Returns the ids of written records whose indexing requests, published after this
        call, ask that their indexing outcome be reported (``recordEvents: true``)."""
        ...


_listeners: list[RecordChangeListener] = []


def register_record_change_listener(listener: RecordChangeListener) -> None:
    if listener not in _listeners:
        _listeners.append(listener)


def unregister_record_change_listener(listener: RecordChangeListener) -> None:
    with contextlib.suppress(ValueError):
        _listeners.remove(listener)


def _wants(listener: RecordChangeListener) -> bool:
    try:
        return listener.wants() is True
    except Exception as e:
        # It hears nothing of this write.
        error_class.log_failure(logger, "record_changes.wants_failed", e, include_error_text=False, listener=type(listener).__name__)
        return False


def collecting() -> bool:
    """Whether a write starting now notes its changes: some registered listener wants it."""
    return any(_wants(listener) for listener in tuple(_listeners))


def dispatch(changes: Sequence[RecordChange]) -> set[str]:
    """Hand committed changes to every listener that wants them. Returns the ids the listeners asked to have their
    indexing outcome reported. Never raises."""
    reported: set[str] = set()
    if not changes:
        return reported
    for listener in tuple(_listeners):
        if not _wants(listener):
            continue
        try:
            reported.update(listener.on_changes(changes) or ())
        except Exception as e:
            # The write is kept.
            error_class.log_failure(logger, "record_changes.listener_failed", e, include_error_text=False, listener=type(listener).__name__)
    return reported
