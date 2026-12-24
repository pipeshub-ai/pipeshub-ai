"""The record index as a target of the scope rewrite, back-fill and sweep.

A record's index document carries the same scope part as its vector points (`record_index.SCOPE_PART_KEYS`), computed per record by
`access.resolve_access`: a record the stamp rules refuse is written ``legacy`` on its own, never through the combined stamp of a virtual
record. The jobs write only the scope part, under ``scopeFence``; the document's attributes are the document writer's.

One call stamps a set of records of one connector, in rounds like the vector writes of the rewrite:

1. ``begin()`` (the caller's) reads the connector's structure generation and lease and returns the guard for that read; the fence is a time
   taken next, both before the graph is read;
2. the graph is read and the scope parts computed; the guard runs right before the write, which lands only where the stored fence is below
   this one;
3. the graph is read again and the documents read back: a record whose second read or stored part differs goes to the next round.

What is still not right after ``MAX_ROUNDS`` gets the stale marker (``legacy``, version 0) whatever fence it carries, read back, unless
another writer changed the document since this job read it before its last guard. A marker that does not land on a document nobody changed
raises `RecordIndexScopeIncomplete`: the caller's root stays pending (hidden) or its pass fails.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.modules.record_index.access import resolve_access
from app.services.permissions.scope_fields import (
    PATH_IDS_FIELD,
    SCOPE_STAMP_FIELD,
    Stamp,
)
from app.services.vector_db.membership import STALE_SCOPE
from app.services.vector_db.record_index import SCOPE_PART_KEYS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.vector_db.record_index import RecordIndex

logger = logging.getLogger(__name__)

MAX_ROUNDS = 3      # write + read-back rounds for one batch before what is left is marked stale
MAX_MOVES = 20      # times the connector may change under one batch before the batch is given up
BATCH = 200         # records per round
#: Stamps a pending root hides only through ``pathIds``.
NAMED_STAMPS = (Stamp.UNION.value, Stamp.INTERSECTION.value, Stamp.OVERRIDE.value)

class RecordIndexScopeIncomplete(RuntimeError):
    """A stale marker did not land on a document: its old scope part may still admit."""


@dataclass
class StampCount:
    written: int = 0
    legacy: int = 0      # documents written `legacy` (a record the stamp rules refuse): undecided for every filter
    stale: int = 0       # documents left on the stale marker

    def add(self, other: StampCount) -> None:
        self.written += other.written
        self.legacy += other.legacy
        self.stale += other.stale


def micros_now() -> int:
    return int(time.time() * 1_000_000)


def _same(a: object, b: object) -> bool:
    if isinstance(a, list | tuple) and isinstance(b, list | tuple):
        return sorted(map(str, a)) == sorted(map(str, b))
    return a == b


def holds(stored: Mapping[str, Any], want: Mapping[str, Any]) -> bool:
    """Whether a stored document's scope part is ``want`` (lists as sets; a missing list is empty)."""
    return all(_same(stored.get(k) if stored.get(k) is not None else ([] if isinstance(v, list) else None), v) for k, v in want.items())


class RecordIndexScope:
    def __init__(self, graph_provider: IGraphDBProvider, index: RecordIndex, *, now: Callable[[], int] = micros_now,
                 rounds: int = MAX_ROUNDS) -> None:
        self._graph, self._index, self._now, self._rounds = graph_provider, index, now, rounds

    async def stamp(self, org_id: str, connector_id: str, record_ids: Sequence[str], begin: Callable[[], Awaitable[Callable[[], Awaitable[None]]]],
                    *, moved: type[Exception] | tuple[type[Exception], ...] = ()) -> StampCount:
        """Stamp the documents of these records (the ones that have a document). ``begin`` is called before every graph read and returns the
        guard that must pass right before the write; a guard that raises ``moved`` (the connector changed after the read) costs no round, any
        other exception ends the call."""
        count = StampCount()
        if not record_ids or not await self._index.exists():
            return count
        ordered = sorted(set(record_ids))
        for i in range(0, len(ordered), BATCH):
            count.add(await self._batch(org_id, connector_id, ordered[i:i + BATCH], begin, moved))
        return count

    async def _batch(self, org_id: str, connector_id: str, ids: list[str], begin: Callable[[], Awaitable[Callable[[], Awaitable[None]]]],
                     moved: type[Exception] | tuple[type[Exception], ...]) -> StampCount:
        count = StampCount()
        todo = sorted(await self._index.read_scope(org_id, ids))      # only records that have a document
        rounds = moves = 0
        undecided: set[str] = set()
        while todo and rounds < self._rounds:
            guard = await begin()
            fence = self._now()
            undecided.clear()
            want = await self._project(org_id, todo, undecided=undecided)
            try:
                await guard()
            except moved:
                moves += 1
                if moves > MAX_MOVES:
                    break
                continue
            outcome = await self._index.write_scope(org_id, want, fence=fence)
            rounds += 1
            if not outcome.completed:
                continue
            again = await self._project(org_id, todo, undecided=undecided)
            stored = await self._index.read_scope(org_id, todo)
            # right when the stored part is what a read of the graph after the write says, whoever wrote it; a record whose access could
            # not be read is never right: two failed reads agree on a legacy part that says nothing of its scope
            done = [r for r in todo if r in stored and r not in undecided and holds(stored[r], want[r]) and holds(again[r], want[r])]
            for r in done:
                count.written += 1
                count.legacy += want[r].get(SCOPE_STAMP_FIELD) == Stamp.LEGACY.value
            todo = sorted(set(todo) - set(done) - (set(todo) - set(stored)))      # a document deleted meanwhile has nothing left to stamp
        if todo:
            # The marker is written without a fence: only while this job still holds the connector, and only on a document as it was read
            # before the guard passed, so a successor that stamps it after the guard (this job's lease ran out meanwhile) keeps its stamp.
            guard = await begin()
            observed = await self._index.read_scope(org_id, todo)
            with contextlib.suppress(*(moved if isinstance(moved, tuple) else (moved,))):
                await guard()
            marked = await self.mark_stale(org_id, todo, observed)
            count.stale += len(marked)
            if marked:
                logger.warning("record_index.scope_stale", extra={"connector_id": connector_id, "count": len(marked)})
        return count

    async def unnamed_change(self, org_id: str, record_ids: Sequence[str], roots: set[str]) -> bool:
        """Whether a document of these records would change and its stored stamp names none of ``roots`` in ``pathIds``: the hide by pending
        roots cannot cover it, so only a full pass may release the connector (`ScopeRewriteJob._unnamed_change` for the points)."""
        if not record_ids or not await self._index.exists():
            return False
        ids = sorted(set(record_ids))
        for i in range(0, len(ids), BATCH):
            batch = ids[i:i + BATCH]
            stored = await self._index.read_scope(org_id, batch)
            if not stored:
                continue
            want = await self._project(org_id, sorted(stored))
            for r, payload in stored.items():
                stamp, paths = payload.get(SCOPE_STAMP_FIELD), set(payload.get(PATH_IDS_FIELD) or [])
                if stamp in NAMED_STAMPS and not roots & paths and not holds(payload, want[r]):
                    return True
        return False

    async def _project(self, org_id: str, ids: Sequence[str], *, undecided: set[str] | None = None) -> dict[str, dict[str, Any]]:
        """The scope part of each record from one read of the graph. A record the graph no longer serves (deleted, another organisation) or
        cannot place gets the stale marker: its document waits for the delete path or the next pass, and admits nothing meanwhile. So does
        a record whose access could not be read (``undecided`` collects those ids), not the legacy part ``resolve_access`` falls back to."""
        docs = await self._graph.get_records_by_record_ids(list(ids), org_id, raise_on_error=True)
        access = await resolve_access(self._graph, org_id, docs or [])
        marker = STALE_SCOPE.to_payload()
        unread = set(access.undecided) & set(ids)
        if undecided is not None:
            undecided |= unread
        return {
            r: {k: v for k, v in access.payloads[r].items() if k in SCOPE_PART_KEYS} if r in access.payloads and r not in unread else dict(marker)
            for r in ids
        }

    async def mark_stale(self, org_id: str, ids: Sequence[str], observed: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """The stale marker on these documents whatever fence they carry, but only where each is still as ``observed`` (a `read_scope`
        answer) left it, read back. Returns the ids now on the marker. A document another writer changed since is that writer's to settle;
        one that is unchanged and still off the marker raises `RecordIndexScopeIncomplete`."""
        marker = STALE_SCOPE.to_payload()
        targets = [r for r in ids if r in observed]
        if not targets:
            return []
        outcome = await self._index.write_scope(org_id, dict.fromkeys(targets, marker), fence=None, unchanged=observed)
        stored = await self._index.read_scope(org_id, targets)
        marked = [r for r in targets if r in stored and holds(stored[r], marker)]
        left = [r for r in targets if r in stored and r not in marked and stored[r] == observed[r]]
        if not outcome.completed or left:
            raise RecordIndexScopeIncomplete(f"the stale marker did not land on {len(left) or len(targets)} record index document(s)")
        return marked
