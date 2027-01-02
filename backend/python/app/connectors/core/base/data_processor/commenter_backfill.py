"""The commenter backfill: commenters for the records a connector stored before it wrote them.

A connector that joins ``COMMENTER_WRITERS`` writes commenters for every record it reads from then on. The records it
stored before keep no count, so a commenter question over them is unknown, and the connector node is not stamped
``commentersBackfilled``. This pass reads them, a page at a time, after a sync has done its own work, through the
connector's own comment reader, and writes only the edges and the count: no record is indexed
again. It is paced, bounded per run, and resumes from a cursor the connector keeps. A pass that read every record
stamps the node; a pass that had to leave any record unread starts again from the first record, so the stamp never
covers a record without its commenters. A connector with no stored record when it first runs as a writer is stamped at
once: everything it stores from then on is written with its commenters, and that first sync makes no extra call.
A record that stores a ``commenterCount`` owes nothing and is not read: its ``commentersPartial`` is settled from the stored
count and its commenter edges. Every other record is marked partial before it is read, so one whose read or write fails, or
that the source changed since, stays marked until a write settles it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.commenters import (
    COMMENTERS_BACKFILL_VERSION,
    writes_commenters,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from app.models.entities import Commenter, Record

# Records asked per page: one listing page of stored records, then the connector's reads for them.
BACKFILL_PAGE_SIZE = 100
# Pause between pages, so the pass never takes a source's quota from a sync or a person.
BACKFILL_PAUSE_SECONDS = 0.5
# Time one run of the pass may take; the rest waits for the next sync. It is checked before each read chunk, so a run
# can pass it by one chunk.
BACKFILL_RUN_SECONDS = 300.0

# A reader's answer for a record that owes nothing: the source no longer has it, or it changed since it was stored (the
# next sync reads it with its commenters).
SETTLED = "settled"


@dataclass
class CommentersRead:
    """The commenters of one record and the people counted but not linked (``Record.commenters_unlinked``)."""

    commenters: list[Commenter]
    unlinked: int = 0


@dataclass
class BackfillCursor:
    """Where the pass is: the last stored record key it passed, and whether any record so far was left unread. A cursor
    another version of the pass saved starts it again: the records before its key never had this version's work."""

    after_key: str | None = None
    missed: bool = False

    def to_point(self) -> dict[str, object]:
        return {"afterKey": self.after_key or "", "missed": self.missed, "version": COMMENTERS_BACKFILL_VERSION}

    @classmethod
    def from_point(cls, point: dict | None) -> BackfillCursor:
        point = point or {}
        if point.get("version") != COMMENTERS_BACKFILL_VERSION:
            return cls()
        return cls(after_key=str(point.get("afterKey") or "") or None, missed=bool(point.get("missed")))


@dataclass
class BackfillRun:
    """What one run did, for its log line and tests."""

    pages: int = 0
    chunks: int = 0
    written: int = 0
    unread: int = 0
    done: bool = False
    restarted: bool = False
    stamps: list[str] = field(default_factory=list)


class CommenterBackfill:
    """One connector's pass. ``processor`` is its ``DataSourceEntitiesProcessor``; ``record_types`` the record types
    whose text shows comments; ``read`` the connector's reader, which answers per record id
    a ``CommentersRead``, ``SETTLED``, or nothing for a record it could not read this time; ``load_cursor`` and ``save_cursor`` keep the cursor
    (the connector's sync point). ``read_chunk`` is how many records one ``read`` call takes: the run's time is checked
    before each chunk and the cursor saved after it, so a chunk is the most a run overruns by and the least it keeps.
    A reader that makes one call for many records (a bulk fetch) keeps the page size; one that reads record by record
    takes 1."""

    def __init__(
        self,
        processor: object,
        connector_id: str,
        connector_name: object,
        record_types: Collection[str],
        read: Callable[[list[Record]], Awaitable[dict[str, CommentersRead | str]]],
        load_cursor: Callable[[], Awaitable[dict | None]],
        save_cursor: Callable[[dict[str, object]], Awaitable[None]],
        logger: logging.Logger,
        *,
        clock: Callable[[], float] = time.monotonic,
        pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
        read_chunk: int = BACKFILL_PAGE_SIZE,
    ) -> None:
        self._processor = processor
        self._connector_id = connector_id
        self._connector_name = connector_name
        self._types = frozenset(record_types)
        self._read = read
        self._load = load_cursor
        self._save = save_cursor
        self._logger = logger
        self._clock = clock
        self._pause = pause
        self._chunk = max(1, read_chunk)

    def _applies(self) -> bool:
        return writes_commenters(self._connector_name)

    async def stamp_if_nothing_stored(self) -> bool:
        """Before a sync writes anything: stamp a connector that has no record stored yet, since everything this sync
        stores is written with its commenters. True when the node is stamped (now or before)."""
        if not self._applies():
            return False
        if await self._processor.commenters_backfilled(self._connector_id):
            return True
        if await self._load():
            return False
        first = await self._processor.get_records_by_status(self._connector_id, None, limit=1)
        if first:
            return False
        await self._processor.mark_commenters_backfilled(self._connector_id)
        self._logger.info("commenter_backfill.stamped_empty", extra={"connector_id": self._connector_id})
        return True

    async def run(self) -> BackfillRun:
        """Pass pages of stored records until the pass ends or this run's time is up. Never raises: a failure is
        logged once and the pass resumes from its cursor on the next run."""
        outcome = BackfillRun()
        if not self._applies():
            return outcome
        try:
            await self._run(outcome)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_failure(self._logger, "commenter_backfill.run_failed", exc, level=logging.WARNING,
                        include_error_text=False, connector_id=self._connector_id, pages=outcome.pages)
        self._logger.info("commenter_backfill.run_end", extra={
            "connector_id": self._connector_id, "pages": outcome.pages, "written": outcome.written,
            "unread": outcome.unread, "done": outcome.done, "restarted": outcome.restarted,
        })
        return outcome

    async def _run(self, outcome: BackfillRun) -> None:
        if await self._processor.commenters_backfilled(self._connector_id):
            outcome.done = True
            return
        cursor = BackfillCursor.from_point(await self._load())
        deadline = self._clock() + BACKFILL_RUN_SECONDS
        while self._clock() < deadline:
            if outcome.pages:
                await self._pause(BACKFILL_PAUSE_SECONDS)
            page = await self._processor.get_records_by_status(
                self._connector_id, None, limit=BACKFILL_PAGE_SIZE, after_key=cursor.after_key,
            )
            if not page:
                if cursor.missed:
                    # Some record was left unread: the stamp would claim it. Read them all again.
                    cursor = BackfillCursor()
                    await self._save(cursor.to_point())
                    outcome.restarted = True
                    return
                await self._processor.mark_commenters_backfilled(self._connector_id)
                await self._save(BackfillCursor().to_point())
                outcome.done = True
                return
            outcome.pages += 1
            wanted = [r for r in page if self._wanted(r)]
            # A stored count is the proof its commenters were written, whatever wrote it; the revision's shape is not
            # (a connector may write the newer revision without commenters). It also makes a restarted pass cheap.
            counted = await self._processor.records_with_commenter_count([r.id for r in wanted]) if wanted else set()
            await self._processor.settle_commenters_partial(sorted(counted))
            owed = [r for r in wanted if r.id not in counted]
            await self._processor.mark_partial([r.id for r in owed], EntityRelations.COMMENTED_BY)
            for start in range(0, len(owed), self._chunk):
                # Not before the run's first chunk, so every run moves the cursor however slow one chunk is.
                if (outcome.chunks or start) and self._clock() >= deadline:
                    return
                chunk = owed[start:start + self._chunk]
                await self._settle(chunk, await self._read(chunk), cursor, outcome)
                outcome.chunks += 1
                # Every record of the page up to here is handled: the owed ones read, the rest owed nothing.
                cursor.after_key = chunk[-1].id
                await self._save(cursor.to_point())
            cursor.after_key = page[-1].id
            await self._save(cursor.to_point())

    async def _settle(
        self, records: list[Record], answers: dict[str, CommentersRead | str], cursor: BackfillCursor, outcome: BackfillRun,
    ) -> None:
        for record in records:
            answer = answers.get(record.id)
            if answer == SETTLED:
                continue
            if isinstance(answer, CommentersRead) and await self._write(record, answer):
                outcome.written += 1
                continue
            outcome.unread += 1
            cursor.missed = True

    async def _write(self, record: Record, read: CommentersRead) -> bool:
        """Write one record's commenters. A failure leaves the record unread, for this pass to start again over it,
        and never stops the pass: one record the store refuses must not hold back every record after it."""
        try:
            await self._processor.link_record_commenters(record, read.commenters, unlinked=read.unlinked)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_failure(self._logger, "commenter_backfill.record_not_written", exc, level=logging.WARNING,
                        include_error_text=False, connector_id=self._connector_id, record_id=record.id)
            return False
        return True

    def _wanted(self, record: Record) -> bool:
        kind = getattr(record.record_type, "value", record.record_type)
        return kind in self._types and not record.is_placeholder
