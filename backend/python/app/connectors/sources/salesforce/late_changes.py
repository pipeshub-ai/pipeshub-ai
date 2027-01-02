"""Changes that Salesforce shows late.

It dates a change when its transaction begins and shows it when that has ended. So each sync reads the last minutes before
it once more (sync_window.py). What is there only then can be older than something its record's text says already, and by the
date alone that text has it too. Hence each sync notes the rows it was shown of those minutes: one that the next sync is
shown and that is not among them came since, whatever its date.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from app.connectors.sources.salesforce.rows import _parse_salesforce_timestamp
from app.connectors.sources.salesforce.sync_window import (
    CHECKPOINT_OVERLAP_MS,
    checkpoint_for,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

# Noted for one kind of record, about 70 KB. More change within five minutes only while somebody imports a lot.
_NOTED_AT_MOST = 2_000
_ID_PREFIX = 3


class ListedRows:
    """The rows one sync is shown of some kinds of records, and of what people say about these."""

    def __init__(self, noted: Mapping[str, Mapping[str, Any]], now_ms: int) -> None:
        """``noted``: what the last sync noted (``note``), by what the ids of a kind begin with. Without ``from`` no row of
        the kind counts as new. ``now_ms``: before this sync asks for the first list."""
        self._noted = {kind: (note.get("from"), frozenset(note.get("rows") or ())) for kind, note in noted.items()}
        self._unsure = {kind: note.get("unsure") for kind, note in noted.items()}
        self._from = checkpoint_for(now_ms) // 1000 * 1000      # a query asks for whole seconds
        self._rows: dict[str, dict[str, int]] = defaultdict(dict)      # by record, those the next sync is shown again
        self._written: set[str] = set()
        self._new: dict[str, str] = {}      # by record, the row that is not among those noted; "": it has several
        self._seen: dict[str, set[int]] = defaultdict(set)      # by record, when those noted changed

    def add(self, record_id: str, row_id: str, changed_at: str | None) -> None:
        """A row of the record itself, or of what somebody said about it."""
        noted = self._noted.get(record_id[:_ID_PREFIX])
        if noted is None:
            return
        since, rows = noted
        at = _parse_salesforce_timestamp(changed_at) or 0
        row = f"{row_id}:{at}"
        if row in rows:
            self._seen[record_id].add(at)
        elif since is not None and at >= since:
            self._new[record_id] = row if self._new.get(record_id, row) == row else ""
        if at >= self._from:
            self._rows[record_id][row] = at

    def lacks(self, record_id: str, version: str) -> bool:
        """Whether a text of this version, the date of its newest change, may say less than the rows do. One new row that alone
        is of that date gave it the version, so whoever had the text made was shown it."""
        row = self._new.get(record_id)
        return row is not None and (
            not row.endswith(f":{version}") or any(str(at) == version for at in self._seen.get(record_id, ())))

    def written(self, record_id: str, changed_at: str | None) -> None:
        """The record is written, and its text made again if it has to be. ``changed_at``: of its own row."""
        self.add(record_id, record_id, changed_at)
        self._written.add(record_id)

    def may_lack(self, record_id: str, newest: int) -> bool:
        """Whether a late change can have been overlooked in the text whose newest change is of then."""
        unsure = self._unsure.get(record_id[:_ID_PREFIX])
        return bool(unsure) and unsure[0] <= newest <= unsure[1]

    def note(self, kind: str, *, all_judged: bool) -> dict[str, Any]:
        """For the next sync. Of more rows than can be noted the oldest are left out, and ``unsure`` says in which time a late
        change can be overlooked. ``all_judged``: this sync had each text made again that may lack one."""
        rows = {
            row: at for record_id in self._written if record_id.startswith(kind)
            for row, at in self._rows.get(record_id, {}).items()
        }
        newest = sorted(rows, key=rows.__getitem__, reverse=True)
        since, unsure = self._from, None if all_judged else self._unsure.get(kind)
        if len(newest) > _NOTED_AT_MOST:
            since = rows[newest[_NOTED_AT_MOST]] + 1
            unsure = [unsure[0] if unsure else self._from, self._from + 2 * CHECKPOINT_OVERLAP_MS]
        return {"from": since, "rows": newest[:_NOTED_AT_MOST], "unsure": unsure, "keepOnFullSync": True}
