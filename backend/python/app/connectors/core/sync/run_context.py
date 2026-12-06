"""Per-run identifier and tally for a sync.

A sync runs in the connectors process; the indexing process consumes the
`record-events` it publishes. A ContextVar set around a single `run_sync()` call
lets the record-event producers stamp the run's id onto every message without
threading it through each connector's signature, so downstream processing can
be correlated back to the run that produced it. ContextVars propagate into tasks
created after they are set, so one `set_run_sync_id` around the run covers the
whole downstream call tree. The run's `SyncRunStats` travels the same way, by
reference, so every task of the run adds to the one object its `sync_run.end`
line reads.
"""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import uuid4

_run_sync_id: ContextVar[str | None] = ContextVar("run_sync_id", default=None)


def set_run_sync_id(run_sync_id: str) -> Token:
    return _run_sync_id.set(run_sync_id)


def get_run_sync_id() -> str | None:
    return _run_sync_id.get()


def reset_run_sync_id(token: Token) -> None:
    _run_sync_id.reset(token)


_permission_scope_id: ContextVar[str | None] = ContextVar("permission_scope_id", default=None)


@contextmanager
def permission_skip_scope() -> Iterator[None]:
    """Work outside a sync run that reads the source and then writes what it read, such as a reindex batch: a
    permission write skipped in it keeps it skipping to its end, as a sync run does (``skips_permission_writes``)."""
    token = _permission_scope_id.set(str(uuid4()))
    try:
        yield
    finally:
        _permission_scope_id.reset(token)


def get_permission_scope_id() -> str | None:
    """The sync run, or else the ``permission_skip_scope``, that a held permission skip belongs to."""
    return _run_sync_id.get() or _permission_scope_id.get()


class RecordOutcome(StrEnum):
    NEW = "new"                # not stored before, or stored only as a placeholder
    UPDATED = "updated"        # stored before; its source revision changed, or it came back from the trash
    UNCHANGED = "unchanged"    # stored before with the same source revision, and saved again
    DELETED = "deleted"        # removed or sent to the trash, descendants included
    FAILED = "failed"          # a batch that failed for good, a record the schema refused, a delete the store refused


class SkipReason(StrEnum):
    """Why the processor did not store a record. Closed, so the field names stay bounded."""

    OWNED_ELSEWHERE = "owned_elsewhere"   # its id belongs to another org or connector
    IN_TRASH = "in_trash"                 # a user deleted it; the delete holds until the purge
    NOT_CONTENT = "not_content"           # a system file (lock file, Thumbs.db, ...)


@dataclass
class SyncRunStats:
    """What one sync run did, for its sync_run.end line."""

    records: Counter[RecordOutcome] = field(default_factory=Counter)
    skipped: Counter[SkipReason] = field(default_factory=Counter)
    backoff_wait_s: float = 0.0

    def add(self, other: "SyncRunStats") -> None:
        """Fold a committed transaction's record counts into this tally."""
        self.records.update(other.records)
        self.skipped.update(other.skipped)

    def end_fields(self) -> dict[str, int | None]:
        """The sync_run.end fields, None (left out of the line) for a zero."""
        return {
            **{f"records_{outcome}": self.records[outcome] or None for outcome in RecordOutcome},
            "records_skipped": self.skipped.total() or None,
            **{f"skipped_{reason}": self.skipped[reason] or None for reason in SkipReason},
            "backoff_wait_ms": round(self.backoff_wait_s * 1000) or None,
        }


_run_stats: ContextVar[SyncRunStats | None] = ContextVar("run_sync_stats", default=None)


def bind_run_stats(stats: SyncRunStats) -> Token:
    return _run_stats.set(stats)


def current_run_stats() -> SyncRunStats | None:
    return _run_stats.get()


def reset_run_stats(token: Token) -> None:
    _run_stats.reset(token)


def note_backoff_wait(seconds: float) -> None:
    """Add time this run's own calls kept its backoff gate shut. Outside a run it does nothing."""
    stats = _run_stats.get()
    if stats is not None and seconds > 0:
        stats.backoff_wait_s += seconds


# A graph transaction that timed out costs a whole transaction timeout before it fails (120 s by default on Neo4j), and a
# store that busy stays busy for a while. So a run gets two retries of a timed-out write in all, shared by every write of
# the run and every attempt of each, and a write that times out after that fails the run at once (stopReason graph_busy):
# a resync tries again, rather than one run spending minutes on every page.
TIMEOUT_RETRIES_PER_RUN = 2


@dataclass
class GraphTimeoutBudget:
    """The timed-out graph writes one sync run (or, outside a run, one outermost write) may still retry."""

    retries: int = TIMEOUT_RETRIES_PER_RUN

    def take(self) -> bool:
        if self.retries <= 0:
            return False
        self.retries -= 1
        return True


_timeout_budget: ContextVar[GraphTimeoutBudget | None] = ContextVar("graph_timeout_budget", default=None)


def bind_timeout_budget(budget: GraphTimeoutBudget) -> Token:
    return _timeout_budget.set(budget)


def current_timeout_budget() -> GraphTimeoutBudget | None:
    return _timeout_budget.get()


def reset_timeout_budget(token: Token) -> None:
    _timeout_budget.reset(token)
