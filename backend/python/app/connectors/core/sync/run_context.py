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

_run_sync_id: ContextVar[str | None] = ContextVar("run_sync_id", default=None)


def set_run_sync_id(run_sync_id: str | None) -> Token:
    return _run_sync_id.set(run_sync_id)


def get_run_sync_id() -> str | None:
    return _run_sync_id.get()


def reset_run_sync_id(token: Token) -> None:
    _run_sync_id.reset(token)


# The connectors whose permission writes the current scope (a sync run, or a reindex batch) has skipped. Each scope
# has its own set, shared by the tasks it creates and dropped with it, so overlapping scopes never touch each other.
_held_permission_skips: ContextVar[set[str] | None] = ContextVar("held_permission_skips", default=None)


def open_permission_skip_scope() -> Token:
    """Start a scope that reads the source and then writes what it read: a permission write skipped in it keeps it
    skipping to its end (``skips_permission_writes``). Close it with ``close_permission_skip_scope``."""
    return _held_permission_skips.set(set())


def close_permission_skip_scope(token: Token) -> None:
    _held_permission_skips.reset(token)


@contextmanager
def permission_skip_scope() -> Iterator[None]:
    """``open_permission_skip_scope`` around a block, such as one reindex batch."""
    token = open_permission_skip_scope()
    try:
        yield
    finally:
        close_permission_skip_scope(token)


def held_permission_skips() -> set[str] | None:
    """The current scope's skipped connectors, or None outside a scope (a webhook's write, for instance)."""
    return _held_permission_skips.get()


# The records a connector withheld on purpose in the current reindex batch (left NOT_STARTED, not to be queued this
# round: an issue that moved to another repository, say). The batch's recovery, which reindexes as stored what a failed
# connector left NOT_STARTED, leaves these alone.
_withheld_from_reindex: ContextVar[set[str] | None] = ContextVar("withheld_from_reindex", default=None)


@contextmanager
def reindex_withhold_scope() -> Iterator[set[str]]:
    """A reindex batch's scope: yields the ids its connector withholds (``withhold_from_reindex``)."""
    withheld: set[str] = set()
    token = _withheld_from_reindex.set(withheld)
    try:
        yield withheld
    finally:
        _withheld_from_reindex.reset(token)


def withhold_from_reindex(record_id: str) -> None:
    """Note that the connector leaves this record unqueued this round on purpose. Outside a reindex batch it does
    nothing."""
    withheld = _withheld_from_reindex.get()
    if withheld is not None:
        withheld.add(record_id)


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
    # Folders, users, items or pages that failed while the run went on (``error_class.log_skipped_part``).
    parts_failed: int = 0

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
            "parts_failed": self.parts_failed or None,
        }


_run_stats: ContextVar[SyncRunStats | None] = ContextVar("run_sync_stats", default=None)


def bind_run_stats(stats: SyncRunStats) -> Token:
    return _run_stats.set(stats)


def current_run_stats() -> SyncRunStats | None:
    return _run_stats.get()


def reset_run_stats(token: Token) -> None:
    _run_stats.reset(token)


def note_skipped_part() -> None:
    """Count a part of the source this run failed on and went past. Outside a run it does nothing."""
    stats = _run_stats.get()
    if stats is not None:
        stats.parts_failed += 1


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
