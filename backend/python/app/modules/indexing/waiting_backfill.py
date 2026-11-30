"""Give the records that were waiting before the waiting marker existed their marker and a numeric queue time, a page at a time.

The stranded-record sweep reads the records it can send from indexes that hold only waiting records with the marker (Neo4j: the label ``RecordWaiting``,
ArangoDB: ``waitingSince``) and a numeric queue time. A record written by a release before them has neither. This walks each connector's waiting records by key
(the sweep's own keyset read), gives every one the marker and, where its queue time is not a number, a number from the best clock it has, and counts the rows it
had to repair. The clock of a row repaired: its own numeric string, else ``updatedAtTimestamp``, ``createdAtTimestamp``, ``lastRepublishedAt``, else the time of
the repair: never later than now, and the rule's decisions for the row change only through its back-off count restarting (a repaired queue time is after its last
re-send when it comes from ``lastRepublishedAt``-less rows).

The walk is resumable (the cursor of each connector and status is kept in the state), bounded per call (``max_pages``), and idempotent: marking a marked record
writes the same values.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.exceptions.graph_db_exceptions import GraphIndexNotReady

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

WAITING = ("QUEUED", "NOT_STARTED")


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value and abs(value) != float("inf") else None
    return None


def backfill_clock(record: dict[str, Any], now_ms: int) -> float:
    """The queue time to give a waiting record whose own is not a number."""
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
                needs = [r for r in page if (r.get("_key") or r.get("id")) and (_number(r.get("queuedAtTimestamp")) is None or (r.get("_key") or r.get("id")) in unmarked)]
                rows = [((r.get("_key") or r.get("id")), backfill_clock(r, now_ms)) for r in needs]
                if rows:
                    try:
                        await graph.mark_waiting_records(org_id, rows)
                    except Exception as exc:
                        logger.warning("Waiting-marker backfill could not write connector %s (%s): %s", connector_id, status, type(exc).__name__)
                        break
                    state.repaired_this_cycle += len(rows)
                last = getattr(page, "last_key", None) or ((page[-1].get("_key") or page[-1].get("id")) if page else None)
                if getattr(page, "rows_read", len(page)) < page_size or not last:
                    state.finished.add((connector_id, status))
                    break
                state.cursors[(connector_id, status)] = last
            if pages >= max_pages:
                return pages
    return pages
