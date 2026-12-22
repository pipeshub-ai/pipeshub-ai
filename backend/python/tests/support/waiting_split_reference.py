"""The reference of ``get_waiting_split_page``: what each of the three seeks returns, from the records alone, as a plain function.

The stores read it from indexes (Neo4j and ArangoDB: a label or a field the provider keeps while a record waits; PostgreSQL: partial indexes); this is the
statement of their contract that the fakes of the sweep's tests, the generated worlds of the equivalence test and the real-store cases all hold them to.
"""
from __future__ import annotations

from typing import Any

from app.services.graph_db.interface.graph_db_provider import WaitingRecordPage

WAITING = ("QUEUED", "NOT_STARTED")


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def split_page(
    records: list[dict[str, Any]], org_id: str, kind: str, status: str, connector_id: str | None, bound: float, after: tuple[float, str] | None, limit: int
) -> WaitingRecordPage:
    """The page of ``kind`` after ``after`` among ``records`` (documents with ``_key``)."""
    clock_after, id_after = after if after is not None else (0, "")
    chosen: list[tuple[float, str, dict[str, Any]]] = []
    for r in records:
        if r.get("orgId") != org_id or r.get("indexingStatus") != status or status not in WAITING:
            continue
        key = r.get("_key") or r.get("id") or ""
        if kind == "due":
            queued = _number(r.get("queuedAtTimestamp"))
            if r.get("connectorId") != connector_id or queued is None or queued > bound:
                continue
            clock = queued
        elif kind == "deferral":
            wait_ends = _number(r.get("retryNotBefore"))
            if r.get("deferralPending") is not True or wait_ends is None or wait_ends > bound:
                continue
            clock = wait_ends
        elif kind == "upload":
            if r.get("connectorId") != connector_id or r.get("strandRepublish") is not True:
                continue
            clock = 0.0
        else:
            raise ValueError(kind)
        if kind == "upload":
            if key <= id_after:
                continue
        elif not (clock > clock_after or (clock == clock_after and key > id_after)):
            continue
        chosen.append((clock, key.encode(), r))
    chosen.sort(key=lambda t: (t[0], t[1]))
    page = [dict(r) for _c, _k, r in chosen[: max(1, int(limit))]]
    last = chosen[min(len(chosen), max(1, int(limit))) - 1] if chosen else None
    return WaitingRecordPage(page, rows_read=len(page), last_key=(last[2].get("_key") or last[2].get("id")) if last else None,
                             last_clock=last[0] if last and kind != "upload" else None)
