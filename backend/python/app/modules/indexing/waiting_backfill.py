"""Give the records that were waiting before the waiting marker existed their marker and a numeric queue time, a page at a time.

The stranded-record sweep reads the records it can send from indexes that hold only waiting records with the marker (Neo4j: the label ``RecordWaiting``,
ArangoDB: ``waitingMarker``) and a numeric queue time. A record written by a release before them has neither. This walks each connector's waiting records by key
(the sweep's own keyset read), gives every one the marker and, where its queue time is not a number, a number from the best clock it has, and counts the rows it
had to repair. The clock of a row repaired: its own numeric string, else ``updatedAtTimestamp``, ``createdAtTimestamp``, ``lastRepublishedAt``, else the time of
the repair: never later than now, and the rule's decisions for the row change only through its back-off count restarting (a repaired queue time is after its last
re-send when it comes from ``lastRepublishedAt``-less rows).

Cycles that repair nothing are a hint that the records are marked, not proof that no replica of an earlier release is still writing unmarked ones: one that writes
now and then can leave any number of cycles clean. The operator's precondition, every replica on a release that keeps the marker, is the gate for turning the legacy
walk off; the count only tells the sweep when to stop walking once that is done.

The walk is resumable (the cursor of each connector and status is kept in the state), bounded per call (``max_pages``), and idempotent: marking a marked record
writes the same values.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.exceptions.graph_db_exceptions import GraphIndexNotReady

if TYPE_CHECKING:
    import logging

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

WAITING = ("QUEUED", "NOT_STARTED")


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value and abs(value) != float("inf") else None
    return None


def _clock(value: object) -> float | None:
    """A queue time the seeks of the waiting reads can find: a finite number at or after the epoch (they start at 0, as the vetted function's range does)."""
    number = _number(value)
    return number if number is not None and number >= 0 else None


def backfill_clock(record: dict[str, Any], now_ms: int) -> float:
    """The queue time to give a waiting record whose own is not a number.

    A record with a rate-limit wait pending (``retryNotBefore`` a number) keeps its wait due: the rule reads a queue time at or after ``retryNotBefore`` as "something
    acted on the record since", so the clock is held below it."""
    # A negative number is a clock that exists but precedes the epoch: it is clamped to 0 (due at once, as it always was), not replaced by another
    # timestamp, which would make a long-waiting record look recently queued.
    own = _number(record.get("queuedAtTimestamp"))
    clock = 0.0 if own is not None and own < 0 else _synthesized_clock(record, now_ms)
    not_before = _number(record.get("retryNotBefore"))
    if not_before is not None and clock >= not_before:
        clock = not_before - 1
    return clock


def _synthesized_clock(record: dict[str, Any], now_ms: int) -> float:
    queued = record.get("queuedAtTimestamp")
    if isinstance(queued, str):
        try:
            parsed = float(queued)
        except ValueError:
            parsed = None
        if parsed is not None and parsed == parsed and abs(parsed) != float("inf"):
            return min(parsed, float(now_ms))
    for name in ("updatedAtTimestamp", "createdAtTimestamp", "lastRepublishedAt"):
        value = _number(record.get(name))
        if value is not None:
            return min(value, float(now_ms))
    return float(now_ms)


def needs_deferral_flag(record: dict[str, Any], clock: float) -> bool:
    """Whether a record written without ``deferralPending`` has a rate-limit wait the sweep must still end: a numeric ``retryNotBefore`` that neither the queue time
    (the record's own when numeric, else the repaired ``clock``) nor the last re-send has reached."""
    not_before = _number(record.get("retryNotBefore"))
    if not_before is None or record.get("deferralPending") is True:
        return False
    queued = _number(record.get("queuedAtTimestamp"))
    for later in (queued if queued is not None else clock, _number(record.get("lastRepublishedAt"))):
        if later is not None and later >= not_before:
            return False
    return True


@dataclass
class BackfillState:
    """Where an organisation's backfill is: the cursor of each (connector, status) not yet finished, and what a finished cycle found."""

    cursors: dict[tuple[str, str], str] = field(default_factory=dict)
    finished: set[tuple[str, str]] = field(default_factory=set)
    repaired_this_cycle: int = 0
    last_cycle_repaired: int | None = None        # None until a cycle has finished

    def cycle_done(self, connectors: list[str]) -> bool:
        return all((c, s) in self.finished for c in connectors for s in WAITING)

    def restart(self) -> None:
        self.last_cycle_repaired = self.repaired_this_cycle
        self.repaired_this_cycle = 0
        self.cursors.clear()
        self.finished.clear()


async def backfill_waiting_markers(
    graph: IGraphDBProvider,
    logger: logging.Logger,
    org_id: str,
    connectors: list[str],
    state: BackfillState,
    *,
    page_size: int,
    max_pages: int,
    now_ms: int,
) -> int:
    """Up to ``max_pages`` pages of the cycle; returns the pages read. A page that cannot be read or written ends that connector's turn, said once."""
    pages = 0
    for connector_id in connectors:
        for status in WAITING:
            if (connector_id, status) in state.finished:
                continue
            while pages < max_pages:
                after = state.cursors.get((connector_id, status), "")
                try:
                    page = await graph.get_waiting_record_page(org_id, connector_id, status, after, page_size, count_foreign=False)
                except GraphIndexNotReady:
                    return pages
                except Exception as exc:
                    logger.warning("Waiting-marker backfill could not read connector %s (%s): %s", connector_id, status, type(exc).__name__)
                    break
                pages += 1
                unmarked = set(getattr(page, "unmarked", None) or ())            # rows the store says lack the marker, even with a numeric queue time
                needs = [r for r in page if (r.get("_key") or r.get("id")) and (_clock(r.get("queuedAtTimestamp")) is None or (r.get("_key") or r.get("id")) in unmarked)]
                # rows that need nothing for their queue time but carry a pending wait without the flag are repaired too
                flagged = [r for r in page if (r.get("_key") or r.get("id")) and r not in needs and needs_deferral_flag(r, float(_number(r.get("queuedAtTimestamp")) or 0))]
                needs = needs + flagged
                rows = [((r.get("_key") or r.get("id")), backfill_clock(r, now_ms)) for r in needs]
                deferring = [key for r, (key, clock) in zip(needs, rows) if needs_deferral_flag(r, clock)]
                if rows:
                    try:
                        written = await graph.mark_waiting_records(org_id, rows, deferring)
                    except Exception as exc:
                        logger.warning("Waiting-marker backfill could not write connector %s (%s): %s", connector_id, status, type(exc).__name__)
                        break
                    state.repaired_this_cycle += written if isinstance(written, int) else len(rows)
                last = getattr(page, "last_key", None) or ((page[-1].get("_key") or page[-1].get("id")) if page else None)
                if getattr(page, "rows_read", len(page)) < page_size or not last:
                    state.finished.add((connector_id, status))
                    break
                state.cursors[(connector_id, status)] = last
            if pages >= max_pages:
                return pages
    return pages
