"""The record-index projector: copies each record's resolved attributes into the record index (document v2) and back
onto the record in the graph (``rv``), and keeps both current as records change and go.

Per connector, each run either walks every record by key (the full pass) or reads the records changed since its
watermark (the feed):

- the full pass runs for a connector with no watermark (first run, upgrade, an emptied index), after a projection epoch
  bump, after a key's epoch moved or the key joined or left the catalog (re-projected with ``repair``), and to finish
  a pass a run left unfinished. A record written before the store bumped ``attrRev`` has no ``changedAt``, so only
  this pass ever finds it;
- the feed reads by ``(changedAt, key)`` from ``FEED_OVERLAP_MS`` before the watermark: a write whose transaction
  committed after a later one is read on the next run.

A page is read, built from one resolution per key, written to the index (fenced), then ``rv`` is written (guarded by
``attrRev``); the watermark moves over the contiguous prefix of pages that finished both writes, so a crash between
the two leaves the page to be read again, and the replay writes only what is missing.

Deletes come from the graph's deletion log, per org: a record's row becomes a tombstone, a connector or org row a purge,
run again ``PURGE_SECOND_PASS_S`` later for a page that was in flight elsewhere. The checkpoint stays
``DELETION_SETTLE_MS`` behind the store's clock, and a log trimmed past it is a gap closed by a sweep of the index.

Ships off (``RECORD_INDEX_V2_WRITE``): it runs only once the stores bump ``attrRev`` on every record write and log every
delete (``attr_rev.ATTR_REV_WRITE``), or the feed would miss changes for good.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from app.core.org_context import for_org, spawn_detached, spawn_in_request, system
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.modules.attributes.catalog_store import CatalogUnreadable
from app.modules.attributes.governance import NoGovernanceStore
from app.modules.attributes.keys import ANY_SOURCE, ORG_SCOPE
from app.modules.record_index.projection import core_row, project_record, type_row_of
from app.services.graph_db import attr_rev
from app.services.graph_db.deletion_log import (
    SCOPE_CONNECTOR,
    SCOPE_NODE,
    SCOPE_ORG,
    TOMBSTONE_TTL_S,
)
from app.services.graph_db.errors import is_write_conflict
from app.services.principal_lifecycle.org_state import org_erasable
from app.services.vector_db.record_index import stale_marker_scope
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from app.modules.attributes.definition import AttributeDefinition
    from app.modules.attributes.governance import GovernanceStore
    from app.modules.record_index.catalog import ScopedDefinitions
    from app.modules.record_index.projector_state import ProjectorState
    from app.services.vector_db.record_index import IndexWriterV2, InsertScope

logger = logging.getLogger(__name__)

#: Release switch. On only in a release after the one that turned ``attr_rev.ATTR_REV_WRITE`` on: a process of the
#: release before writes records without the bump, and the feed would never see those writes.
RECORD_INDEX_V2_WRITE = False
#: Page writers per index store, shared by every connector the process projects.
PROJECTOR_WRITE_CONCURRENCY = 16
PAGE_SIZE = 100
FEED_OVERLAP_MS = 120_000
#: Pages one run of a connector's full pass writes before it gives the next connector a turn.
MAX_FULL_PASS_PAGES_PER_RUN = 50
PURGE_SECOND_PASS_S = 1_200
#: The longest a deletion row is assumed to take from its stamp to its commit: the deletion checkpoint stays this far
#: behind the store's clock. The same bound as the feed's overlap; a server-side limit on graph writes is what makes it hold.
DELETION_SETTLE_MS = FEED_OVERLAP_MS
#: A store clock read slower than this is no clock: no deletion is applied that run.
STORE_CLOCK_TIMEOUT_S = 5.0
#: Pages of the index one run of a deletion-gap sweep reads before it gives the org's other work a turn.
MAX_GAP_SWEEP_PAGES_PER_RUN = 50
#: A page built from graph reads older than this is read again before it is written.
MAX_WRITE_READ_AGE_S = 600
#: A page whose catalog moved while it was built or written is rebuilt at most this many times in the run.
MAX_PAGE_REBUILDS = 3
#: How long after a replica first sees a key's epoch move it starts the repair pass for it: past the write deadline of any
#: page that checked the catalog before the change (``PROJECTOR_PAGE_WRITE_DEADLINE_S`` for its index write, as long again
#: for its ``rv`` write), so the repair's equal-fence writes are the last. The keys read ``stale`` meanwhile.
CATALOG_SETTLE_S = 180.0
PROJECTOR_INTERVAL_S = 5.0
TOMBSTONE_COLLECT_LIMIT = 5_000
#: The share of the event loop the full pass may hold beside indexing, and its longest pause.
FULL_PASS_LOOP_SHARE = 0.25
FULL_PASS_MAX_PAUSE_S = 2.0
#: Tries of one page's ``rv`` write when the store reports a write-write conflict (a concurrent write to the same
#: record): the write is guarded and idempotent, so it is sent again rather than stopping the connector's run.
RV_WRITE_ATTEMPTS = 3
RV_WRITE_RETRY_BASE_S = 0.05
JOB = "record_index_projector"


class StartRefusal(Enum):
    """Why the projector did not start for an index store."""

    NO_READER = "no_reader"
    COLLECTION_REFUSED = "collection_refused"


def switched_on() -> bool:
    return attr_rev.ATTR_REV_WRITE and RECORD_INDEX_V2_WRITE


class CatalogReader(Protocol):
    async def load_by_scope(self, org_id: str) -> ScopedDefinitions: ...

    async def load_scopes(self, org_id: str, scopes: Sequence[str]) -> list[AttributeDefinition]: ...


class Coverage(Protocol):
    """The projector's overlay on per-key coverage (``attributes.coverage.CoverageStore``)."""

    async def hold(self, org_id: str, connector_id: str, stale: Mapping[str, int], *, first_pass: bool) -> None: ...

    async def release(self, org_id: str, connector_id: str, upto: Mapping[str, int], *, first_pass: bool) -> None: ...


class Steps(Protocol):
    """A test's hold point between named steps of a page: ``page.read``, ``page.built``, ``index.written``,
    ``rv.written``, ``watermark``."""

    async def __call__(self, step: str, **ids: Any) -> None: ...  # noqa: ANN401


class Pacer(Protocol):
    def begin(self) -> None: ...

    async def pause(self) -> float: ...


class PageNotFinished(RuntimeError):
    """A page's writes could not all be proven; it is read again later and nothing past it counts as done."""


class _CatalogMoved(Exception):
    """The connector's catalog changed after the page was built and before it was written."""

    def __init__(self, fresh: _Catalog) -> None:
        super().__init__("the catalog moved before the page was written")
        self.fresh = fresh


@dataclass
class ProjectReport:
    connector_id: str
    mode: str = "feed"
    pages: int = 0
    read: int = 0
    written: int = 0
    inserted: int = 0
    superseded: int = 0
    rv_written: int = 0
    #: Records written after the cursor read them: left for the feed, which returns them with their newer ``changedAt``.
    moved: int = 0
    unfinished_pages: int = 0
    rebuilt_pages: int = 0
    finished: bool = True


@dataclass
class _Catalog:
    definitions: dict[str, AttributeDefinition]
    epochs: dict[str, int]
    #: The org's other scopes as the run read them: a record that moved here from another connector still carries that
    #: connector's keys. Kept when the connector's own scopes are read again.
    others: tuple[AttributeDefinition, ...] = ()


def _catalog(connector_id: str, own: Iterable[AttributeDefinition], others: tuple[AttributeDefinition, ...]) -> _Catalog:
    mine = list(own)
    return _Catalog({d.key: d for d in (*others, *mine)}, _connector_epochs(mine, connector_id), others)


def _scopes(connector_id: str) -> tuple[str, str, str]:
    """The scopes whose keys can sit on the connector's records: its own, and the pack, core and org keys every source
    shares. Another connector's keys are left out, so their changes start no pass here."""
    return (connector_id, ANY_SOURCE, ORG_SCOPE)


def _connector_epochs(definitions: Iterable[AttributeDefinition], connector_id: str) -> dict[str, int]:
    scopes = _scopes(connector_id)
    return {d.key: d.key_epoch for d in definitions if d.connector_id in scopes}


def _moved_keys(saved: Mapping[str, int] | None, now: Mapping[str, int]) -> list[str]:
    """Keys whose projection may differ from what documents hold: an epoch that moved, and a key added to or removed
    from the catalog since the epochs were saved (a key that comes back finds records still holding its values)."""
    if saved is None:
        return []
    return sorted(k for k in saved.keys() | now.keys() if saved.get(k) != now.get(k))


def _rev(raw: object) -> int:
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0


class RecordIndexProjector:
    def __init__(
        self,
        graph: Any,  # noqa: ANN401 - IGraphDBProvider, or a test's in-memory graph
        writer: IndexWriterV2,
        state: ProjectorState,
        catalog: CatalogReader,
        *,
        store: str,
        verdicts: GovernanceStore | None = None,
        insert_scope: InsertScope = stale_marker_scope,
        coverage: Coverage | None = None,
        steps: Steps | None = None,
        pacer: Pacer | None = None,
        page_size: int = PAGE_SIZE,
        concurrency: asyncio.Semaphore | None = None,
        clock_ms: Callable[[], int] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._graph = graph
        self._writer = writer
        self._state = state
        self._catalog = catalog
        self._store = store
        self._verdicts = verdicts if verdicts is not None else NoGovernanceStore()
        self._insert_scope = insert_scope
        self._coverage = coverage
        self._steps = steps
        self._pacer = pacer
        self._page_size = page_size
        self._slots = concurrency if concurrency is not None else asyncio.Semaphore(PROJECTOR_WRITE_CONCURRENCY)
        self._clock_ms = clock_ms if clock_ms is not None else (lambda: int(time.time() * 1000))
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        #: Per org, the deletion rows this process applied above the checkpoint, by row id, with their time.
        self._applied: dict[str, dict[str, int]] = {}
        self._monotonic = monotonic
        #: Per connector, the key epochs whose move this process is waiting out, and when it first saw them. Kept in the
        #: process: a restart waits again, so a repair starts late, never early.
        self._settling: dict[tuple[str, str], tuple[dict[str, int], float]] = {}

    async def _step(self, step: str, **ids: Any) -> None:  # noqa: ANN401
        if self._steps is not None:
            await self._steps(step, **ids)

    def _lock(self, org_id: str, connector_id: str) -> asyncio.Lock:
        return self._locks.setdefault((org_id, connector_id), asyncio.Lock())

    def _connector_catalog(self, scoped: ScopedDefinitions, connector_id: str, cid: str) -> _Catalog:
        """The connector's view of the org's catalog. Its own scope and the two every source shares must be readable,
        or the run stops: a key with no definition would be projected as absent. Another connector's scope that cannot
        be read is left out, so a record that moved here projects without that connector's keys (they are counted as
        keys with no definition, and no coverage of this connector names them), rather than one rolled-back scope
        stopping every connector of the org."""
        own = _scopes(connector_id)
        for scope in own:
            if scope in scoped.unreadable:
                raise CatalogUnreadable(f"catalog scope {scope} of the connector could not be read") \
                    from scoped.unreadable[scope]
        if skipped := [s for s in scoped.unreadable if s not in own]:
            log_event(logger, "record_index.project.scope_unreadable", level=logging.WARNING, correlation_id=cid,
                      connector_id=connector_id, store=self._store, unreadable_scopes=len(skipped))
        return _catalog(connector_id, (d for s in own for d in scoped.scopes.get(s, ())),
                        tuple(scoped.definitions(skip=own)))

    async def _moved_catalog(self, org_id: str, connector_id: str, catalog: _Catalog) -> _Catalog | None:
        """The catalog again when the connector's key epochs differ from ``catalog``'s, else None. A page asks twice, so
        this reads the connector's three scopes only; the other connectors' scopes stay as the run read them."""
        definitions = await self._catalog.load_scopes(org_id, _scopes(connector_id))
        if _connector_epochs(definitions, connector_id) == catalog.epochs:
            return None
        return _catalog(connector_id, definitions, catalog.others)

    # one connector -------------------------------------------------------------------------------------------------

    async def run_connector(self, org_id: str, connector_id: str, *,
                            scoped: ScopedDefinitions | None = None) -> ProjectReport:
        """One run of the connector: a slice of its full pass when one is due, else the feed up to now. ``scoped`` is
        the org's catalog as this round read it; without it the run reads it."""
        async with self._lock(org_id, connector_id):
            return await self._run_connector(org_id, connector_id, scoped)

    async def _run_connector(self, org_id: str, connector_id: str, scoped: ScopedDefinitions | None) -> ProjectReport:
        cid = uuid.uuid4().hex[:12]
        # The epochs are read before the data: a page built from data read after an epoch moved is built at that epoch
        # or a later one, never at the one before.
        epoch = await self._state.proj_epoch(org_id)
        if scoped is None:
            scoped = await self._catalog.load_by_scope(org_id)
        catalog = self._connector_catalog(scoped, connector_id, cid)
        held = await self._state.load(org_id, connector_id, self._store) or {}
        if ((held.get("watermark") is not None or held.get("full") is not None)
                and not await self._writer.holds_any(org_id, connector_id)
                and await self._graph.get_connector_record_keys(org_id, connector_id, after_key=None, limit=1)):
            # An emptied index. A connector with no records holds no document either: that is not a reset. A first
            # pass that saved a cursor has no watermark yet; reading on from that cursor would skip what it wrote.
            log_event(logger, "record_index.project.reset", correlation_id=cid, connector_id=connector_id,
                      store=self._store)
            held = {}
        moved_keys = _moved_keys(held.get("key_epochs"), catalog.epochs)
        full = held.get("full")
        pass_due = (held.get("watermark") is None or held.get("epoch") != epoch
                    or (full is not None and not full.get("done")))
        if moved_keys and not pass_due and await self._settling_on(org_id, connector_id, catalog, moved_keys, cid):
            report = await self._feed(org_id, connector_id, epoch, catalog, held, cid)
            report.mode = "settling"
        elif pass_due or moved_keys:
            self._settling.pop((org_id, connector_id), None)
            report = await self._full_pass(org_id, connector_id, epoch, catalog, held, moved_keys, cid)
        else:
            report = await self._feed(org_id, connector_id, epoch, catalog, held, cid)
        await self._collect_tombstones(org_id, connector_id)
        quiet = report.written == 0 and report.rv_written == 0 and report.finished
        log_event(logger, "record_index.project.run", level=logging.DEBUG if quiet else logging.INFO, correlation_id=cid, connector_id=connector_id, store=self._store,
                  mode=report.mode, pages=report.pages, read=report.read, written=report.written,
                  superseded=report.superseded, rv_written=report.rv_written, moved=report.moved,
                  unfinished_pages=report.unfinished_pages, finished=report.finished)
        return report

    async def _settling_on(self, org_id: str, connector_id: str, catalog: _Catalog, moved_keys: Sequence[str],
                           cid: str) -> bool:
        """True while the move is younger than ``CATALOG_SETTLE_S`` on this process's clock: a page another replica
        checked before the change may still land, and a repair written before it would be overwritten by it. The keys
        are marked stale at once; the feed keeps running with the current catalog. Another move restarts the wait."""
        now = self._monotonic()
        seen = self._settling.get((org_id, connector_id))
        if seen is None or seen[0] != catalog.epochs:
            seen = (dict(catalog.epochs), now)
            self._settling[(org_id, connector_id)] = seen
            await self._hold_coverage(org_id, connector_id, catalog, moved_keys, first=False)
            log_event(logger, "record_index.project.settling", correlation_id=cid, connector_id=connector_id,
                      store=self._store, moved_keys=len(moved_keys))
        return now - seen[1] < CATALOG_SETTLE_S

    async def _full_pass(self, org_id: str, connector_id: str, epoch: int, catalog: _Catalog, held: dict[str, Any],
                         moved_keys: Sequence[str], cid: str) -> ProjectReport:
        report = ProjectReport(connector_id, mode="repair" if moved_keys else "full")
        full = held.get("full")
        if full is None or full.get("done") or full.get("epoch") != epoch:
            # A pass started at another projection epoch starts again: its earlier pages were written at that epoch.
            unfinished = full if full is not None and not full.get("done") else None
            full = {"after": None, "done": False, "epoch": epoch,
                    "repair": bool(moved_keys) or bool((unfinished or {}).get("repair")),
                    "first": held.get("watermark") is None or bool((unfinished or {}).get("first")),
                    "feed_from_ms": self._clock_ms(), "key_epochs": catalog.epochs}
            # Marked before the state that names the pass is saved: a crash between the two starts the pass again,
            # which marks the same keys again and releases them when it ends.
            await self._hold_coverage(org_id, connector_id, catalog, moved_keys, first=bool(full["first"]))
            held = held | {"full": full}
            await self._state.save(org_id, connector_id, self._store, held)

        ran_out = False

        async def pages() -> Any:  # noqa: ANN401
            nonlocal ran_out
            after = full.get("after")
            for _ in range(MAX_FULL_PASS_PAGES_PER_RUN):
                if self._pacer is not None:
                    await self._pacer.pause()
                rows = await self._graph.get_connector_record_keys(org_id, connector_id, after_key=after,
                                                                   limit=self._page_size)
                if not rows:
                    ran_out = True
                    return
                after = str(rows[-1]["_key"])
                yield rows, {"after": after}
                if len(rows) < self._page_size:
                    ran_out = True
                    return

        def save_cursor(cursor: Mapping[str, Any]) -> Awaitable[None]:
            full["after"] = cursor["after"]
            return self._state.save(org_id, connector_id, self._store, held)

        exhausted = await self._run_pages(org_id, connector_id, epoch, catalog, pages(), save_cursor, report,
                                          repair=bool(full.get("repair")), cid=cid)
        if not (exhausted and ran_out) or report.unfinished_pages:
            report.finished = False
            return report
        # Done: the feed takes over from the time the pass started (minus the overlap), so a record the pass read
        # before a later write is read again by the feed. The key epochs saved are those read when the pass started:
        # a key whose epoch moved during the pass has its holders re-projected by the next run.
        watermark = held.get("watermark") or {"changedAt": int(full["feed_from_ms"]) - FEED_OVERLAP_MS, "key": None}
        await self._release_coverage(org_id, connector_id, full["key_epochs"], first=bool(full.get("first")))
        await self._state.save(org_id, connector_id, self._store,
                               {"watermark": watermark, "epoch": epoch, "key_epochs": full["key_epochs"], "full": None})
        return report

    async def _feed(self, org_id: str, connector_id: str, epoch: int, catalog: _Catalog, held: dict[str, Any],
                    cid: str) -> ProjectReport:
        report = ProjectReport(connector_id)
        mark = held["watermark"]
        since = int(mark["changedAt"]) - FEED_OVERLAP_MS

        async def pages() -> Any:  # noqa: ANN401
            after: tuple[int, str] | None = None
            while True:
                rows = await self._graph.get_records_changed_since(org_id, connector_id, since_ms=since, after=after,
                                                                   limit=self._page_size)
                if not rows:
                    return
                last = rows[-1]
                after = (int(last["changedAt"]), str(last["_key"]))
                yield rows, {"changedAt": after[0], "key": after[1]}
                if len(rows) < self._page_size:
                    return

        def save_cursor(cursor: Mapping[str, Any]) -> Awaitable[None]:
            # Never backwards: the overlap re-reads rows below the stored watermark.
            current = held["watermark"]
            if (cursor["changedAt"], cursor["key"]) > (current["changedAt"], current["key"] or ""):
                held["watermark"] = dict(cursor)
            return self._state.save(org_id, connector_id, self._store, held)

        await self._run_pages(org_id, connector_id, epoch, catalog, pages(), save_cursor, report, repair=False, cid=cid)
        report.finished = not report.unfinished_pages
        return report

    async def _run_pages(self, org_id: str, connector_id: str, epoch: int, catalog: _Catalog, pages: Any,  # noqa: ANN401
                         save_cursor: Callable[[Mapping[str, Any]], Awaitable[None]], report: ProjectReport, *,
                         repair: bool, cid: str) -> bool:
        """Write ``pages`` with up to the store's page writers at once; the cursor moves over the finished prefix only.
        True when the pages ran out (rather than stopping at a page that failed)."""
        pending: deque[tuple[Mapping[str, Any], asyncio.Task[None]]] = deque()
        blocked = False
        failure: BaseException | None = None

        async def drain(*, wait_all: bool) -> None:
            nonlocal blocked, failure
            while pending and (wait_all or pending[0][1].done() or len(pending) >= PROJECTOR_WRITE_CONCURRENCY):
                cursor, task = pending.popleft()
                try:
                    await task
                except PageNotFinished:
                    report.unfinished_pages += 1
                    blocked = True
                    continue
                except Exception as exc:
                    blocked = True
                    failure = failure or exc
                    continue
                if not blocked:
                    await save_cursor(cursor)
                    await self._step("watermark", connector_id=connector_id)

        exhausted = True
        try:
            async for rows, cursor in pages:
                report.pages += 1
                report.read += len(rows)
                # Each page runs in a copy of the run's context, so it keeps the org the run is bound to.
                pending.append((cursor, spawn_in_request(
                    self._page(org_id, connector_id, epoch, catalog, rows, report, repair=repair, cid=cid))))
                await drain(wait_all=False)
                if failure is not None:
                    exhausted = False
                    break
            await drain(wait_all=True)
        finally:
            # A page read, a cursor save or a cancellation that ends the run early must not leave a page writing after
            # the run's lock is released: a purge that takes the lock next would race it.
            if left := [task for _, task in pending]:
                for task in left:
                    task.cancel()
                await asyncio.wait(left)
        if failure is not None:
            raise failure
        return exhausted and not blocked

    async def _page(self, org_id: str, connector_id: str, epoch: int, catalog: _Catalog, rows: Sequence[Mapping[str, Any]],
                    report: ProjectReport, *, repair: bool, cid: str) -> None:
        async with self._slots:
            # The page's own copy: a page beside it that finds the catalog changed replaces the shared one's epochs, and this
            # page would compare the reload with those instead of the ones it wrote with.
            snapshot = _Catalog(catalog.definitions, catalog.epochs, catalog.others)
            wrote = False
            for _ in range(MAX_PAGE_REBUILDS + 1):
                try:
                    await self._write_page(org_id, connector_id, epoch, snapshot, rows, report,
                                           repair=repair or wrote, cid=cid)
                except _CatalogMoved as moved:
                    # Changed while the page was built: rebuilt before anything is written.
                    fresh = moved.fresh
                else:
                    wrote = True
                    moved = await self._moved_catalog(org_id, connector_id, snapshot)
                    if moved is None:
                        return
                    fresh = moved
                    # Changed while the page was written: what it wrote may hold a value the key no longer admits (a
                    # key made row-only). Written again at the same fence with the new definitions.
                report.rebuilt_pages += 1
                snapshot = fresh
                catalog.definitions, catalog.epochs = fresh.definitions, fresh.epochs
            raise PageNotFinished("the catalog kept changing while the page was written")

    async def _write_page(self, org_id: str, connector_id: str, epoch: int, catalog: _Catalog,
                          rows: Sequence[Mapping[str, Any]], report: ProjectReport, *, repair: bool, cid: str) -> None:
        read_at = self._clock_ms()
        cursor_rev = {str(r["_key"]): _rev(r.get("attrRev")) for r in rows}
        keys = list(cursor_rev)
        nodes = await self._graph.get_nodes_by_field_in("records", "_key", keys, raise_on_error=True)
        # A record that moved to another connector since its key was read is that connector's to write: written here, it
        # would take the document back under this connector.
        same = [n for n in nodes if _rev(n.get(attr_rev.ATTR_REV)) == cursor_rev.get(str(n.get("_key")))
                and str(n.get("connectorId") or connector_id) == connector_id]
        report.moved += len(nodes) - len(same)
        if not same:
            return
        live_keys = [str(n["_key"]) for n in same]
        query_rows = await self._core_rows(same)
        verdicts = await self._verdicts.verdicts(org_id, live_keys)
        await self._step("page.read", connector_id=connector_id)
        projections = [project_record(n, query_rows.get(str(n["_key"])), org_id=org_id, connector_id=connector_id,
                                      proj_epoch=epoch, definitions=catalog.definitions,
                                      verdicts=verdicts.get(str(n["_key"]), ()))
                       for n in same]
        await self._step("page.built", connector_id=connector_id)
        if self._clock_ms() - read_at > MAX_WRITE_READ_AGE_S * 1000:
            raise PageNotFinished("the page's graph reads are too old to write")
        await self._org_writable(org_id)
        # Right before the write: a page then writes with a catalog at most one read old, and lands within the
        # writer's deadline of that read. The catalog settle rests on both.
        if (fresh := await self._moved_catalog(org_id, connector_id, catalog)) is not None:
            raise _CatalogMoved(fresh)
        outcome = await self._writer.upsert_attributes_fenced([p.document for p in projections],
                                                              insert_scope=self._insert_scope, repair=repair)
        report.written += len(outcome.written)
        report.inserted += len(outcome.inserted)
        report.superseded += len(outcome.superseded)
        await self._step("index.written", connector_id=connector_id)
        if outcome.unproven:
            log_event(logger, "record_index.project.unproven", level=logging.WARNING, correlation_id=cid,
                      connector_id=connector_id, store=self._store, unproven=len(outcome.unproven))
            raise PageNotFinished("the index did not prove every write of the page")
        rv_rows = [p.rv for p in projections if p.rv is not None]
        if rv_rows:
            await self._org_writable(org_id)
            report.rv_written += len(await self._write_resolved_values(org_id, rv_rows))
        await self._step("rv.written", connector_id=connector_id)
        log_event(logger, "record_index.project.page", level=logging.DEBUG, correlation_id=cid,
                  connector_id=connector_id, store=self._store, read=len(rows), written=len(outcome.written),
                  superseded=len(outcome.superseded), rv_rows=len(rv_rows), repair=repair)

    async def _core_rows(self, nodes: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """Each live node's core row, from the node and its type node read by key (the type node shares the record's
        key): reads every graph store serves, and only the fields the projection writes."""
        by_coll: dict[str, list[str]] = {}
        for node in nodes:
            if (kind := type_row_of(node.get("recordType"))) is not None:
                by_coll.setdefault(kind[0], []).append(str(node["_key"]))
        type_nodes: dict[tuple[str, str], Mapping[str, Any]] = {}
        for coll, keys in by_coll.items():
            for doc in await self._graph.get_nodes_by_field_in(coll, "_key", keys, raise_on_error=True):
                type_nodes[(coll, str(doc.get("_key") or doc.get("id")))] = doc
        rows: dict[str, dict[str, Any]] = {}
        for node in nodes:
            key, kind = str(node["_key"]), type_row_of(node.get("recordType"))
            row = core_row(node, type_nodes.get((kind[0], key)) if kind is not None else None)
            if row is not None:
                rows[key] = row
        return rows

    async def _write_resolved_values(self, org_id: str, rows: Sequence[Any]) -> list[str]:
        # The same deadline as the index write: the catalog settle counts on the rv write ending within it too.
        deadline = self._monotonic() + self._writer.capabilities().write_deadline_s
        for attempt in range(1, RV_WRITE_ATTEMPTS + 1):
            try:
                left = deadline - self._monotonic()
                if left <= 0:
                    raise PageNotFinished("the page's rv write ran past its deadline")
                return await asyncio.wait_for(self._graph.write_resolved_values(org_id, rows), left)
            except TimeoutError as exc:
                raise PageNotFinished("the page's rv write ran past its deadline") from exc
            except PageNotFinished:
                raise
            except Exception as exc:
                if attempt == RV_WRITE_ATTEMPTS or not is_write_conflict(exc):
                    raise
                await asyncio.sleep(RV_WRITE_RETRY_BASE_S * attempt)
        raise AssertionError("unreachable")

    async def _org_writable(self, org_id: str) -> None:
        """Right before each index, tombstone and ``rv`` write: an org being erased gets none, and one whose node cannot be
        read gets none either. The erase waits out a write already sent (``ORG_PURGE_PROJECTOR_QUIESCE_S``)."""
        try:
            erasable = await org_erasable(self._graph, org_id)
        except Exception as exc:
            raise PageNotFinished("the org's node could not be read") from exc
        if erasable:
            raise PageNotFinished("the org is being erased")

    # coverage ------------------------------------------------------------------------------------------------------

    async def _hold_coverage(self, org_id: str, connector_id: str, catalog: _Catalog, moved_keys: Sequence[str], *,
                             first: bool) -> None:
        """Before a pass: keys whose epoch moved read ``stale`` at their new epoch, and on a connector's first pass its
        ``indexed`` keys read ``building``, until the pass ends."""
        if self._coverage is None:
            return
        stale = {key: catalog.epochs[key] for key in moved_keys if key in catalog.epochs}
        if stale or first:
            await self._coverage.hold(org_id, connector_id, stale, first_pass=first)

    async def _release_coverage(self, org_id: str, connector_id: str, key_epochs: Mapping[str, int], *,
                                first: bool) -> None:
        if self._coverage is not None:
            await self._coverage.release(org_id, connector_id, key_epochs, first_pass=first)

    # deletes -------------------------------------------------------------------------------------------------------

    async def run_deletions(self, org_id: str) -> int:
        """Apply the org's deletion log since its checkpoint, then any purge whose second pass is due. Returns the rows
        applied.

        A row's time is taken in the deleting statement and the row shows only at commit, so a row stamped earlier can
        appear after a later one was read. The checkpoint therefore never passes the store's clock less
        ``DELETION_SETTLE_MS``: rows above that are applied at once and read again next run, skipped then through the
        rows this process applied (a node row applied twice changes nothing) and, for connector and org rows, through
        the ones the saved state remembers, so a purge runs once. No store clock, no deletion applied."""
        held = await self._state.load_deletions(org_id, self._store) or {"since": 0, "second": []}
        try:
            store_now = int(await asyncio.wait_for(self._graph.store_time(), STORE_CLOCK_TIMEOUT_S) * 1000)
        except Exception as exc:
            log_failure(logger, "record_index.project.no_store_clock", exc, include_error_text=False, store=self._store)
            return 0
        settled = store_now - DELETION_SETTLE_MS
        if not await self._close_deletion_gap(org_id, held):
            return 0
        seen = self._applied.setdefault(org_id, {})
        applied = 0
        start = int(held["since"])
        since, after = start, None
        while True:
            rows = await self._graph.read_deletion_log(org_id, since_ms=since, limit=self._page_size, after_row=after)
            if not rows:
                break
            purged = held.setdefault("purged", {})
            fresh = [r for r in rows if str(r["rowId"]) not in seen and str(r["rowId"]) not in purged]
            await self._apply_deletions(org_id, fresh, held)
            seen.update({str(r["rowId"]): int(r["deletedAt"]) for r in fresh})
            applied += len(fresh)
            since, after = int(rows[-1]["deletedAt"]), str(rows[-1]["rowId"])
            # Rows of the last row's time not read yet are read again from it; nothing above the settle is passed.
            self._move_deletion_checkpoint(org_id, held, min(settled, since))
            await self._state.save_deletions(org_id, self._store, held)
            if len(rows) < self._page_size:
                break
        # The trimmer stores its horizon before it deletes a row, so a row trimmed while this run read the log shows as
        # a horizon above where the read began. The rows below it were not all read: that is a gap, not progress.
        horizon = await self._state.trim_horizon(org_id)
        if horizon > start and await self._writer.holds_any(org_id, None):
            log_event(logger, "record_index.project.deletion_gap", level=logging.WARNING, store=self._store,
                      checkpoint=start, trimmed_before=horizon)
            held["gap"] = {"after": None, "horizon": horizon, "tombstoned": 0}
        else:
            self._move_deletion_checkpoint(org_id, held, settled)
        await self._state.save_deletions(org_id, self._store, held)
        now = self._clock_ms()
        due = [p for p in held.get("second", []) if int(p["due_ms"]) <= now]
        for purge in due:
            await self._purge(org_id, purge.get("connector"))
        if due:
            held["second"] = [p for p in held.get("second", []) if p not in due]
            await self._state.save_deletions(org_id, self._store, held)
        if applied or due:
            log_event(logger, "record_index.project.deletions", store=self._store, rows=applied, second_passes=len(due))
        return applied

    def _move_deletion_checkpoint(self, org_id: str, held: dict[str, Any], to_ms: int) -> None:
        """Never backwards. Rows below the checkpoint are never read again, so what remembers them is dropped."""
        held["since"] = max(int(held["since"]), int(to_ms))
        held.pop("after", None)
        floor = held["since"]
        held["purged"] = {k: at for k, at in (held.get("purged") or {}).items() if int(at) >= floor}
        seen = self._applied.get(org_id)
        if seen:
            self._applied[org_id] = {k: at for k, at in seen.items() if at >= floor}

    async def _close_deletion_gap(self, org_id: str, held: dict[str, Any]) -> bool:
        """True when the log can be read from the checkpoint. The trimmer removes rows by age alone; when its horizon is
        above the checkpoint and the index holds documents of the org, rows this reader never read are gone, and the
        documents of records deleted then are found by a sweep instead: every document whose record the graph no
        longer has is tombstoned. The checkpoint moves to the horizon only once the sweep ends; it resumes from its
        cursor."""
        gap = held.get("gap")
        if gap is None:
            horizon = await self._state.trim_horizon(org_id)
            if horizon <= int(held["since"]) or not await self._writer.holds_any(org_id, None):
                return True
            log_event(logger, "record_index.project.deletion_gap", level=logging.WARNING, store=self._store,
                      checkpoint=int(held["since"]), trimmed_before=horizon)
            gap = held["gap"] = {"after": None, "horizon": horizon, "tombstoned": 0}
            await self._state.save_deletions(org_id, self._store, held)
        for _ in range(MAX_GAP_SWEEP_PAGES_PER_RUN):
            rows = await self._writer.versions(org_id, None, after=gap.get("after"), limit=self._page_size)
            live = [v for v in rows if not v.tombstone]
            if live:
                found = await self._graph.get_nodes_by_field_in("records", "_key", [v.record_id for v in live],
                                                                 raise_on_error=True)
                have = {str(n.get("_key") or n.get("id")) for n in found}
                ghosts: dict[str, list[str]] = {}
                for v in live:
                    if v.record_id not in have:
                        ghosts.setdefault(v.connector_id, []).append(v.record_id)
                if ghosts:
                    now = self._clock_ms()
                    gap["tombstoned"] = int(gap.get("tombstoned", 0)) + sum(len(ids) for ids in ghosts.values())
                    await self._flush_deletes(org_id, ghosts, dict.fromkeys(ghosts, now))
            if rows:
                gap["after"] = rows[-1].record_id
            if len(rows) < self._page_size:
                log_event(logger, "record_index.project.deletion_gap_swept", store=self._store,
                          tombstoned=int(gap.get("tombstoned", 0)))
                # Up to the horizon as it is now, not as it was when the gap was found: a row the trimmer removed while
                # the sweep ran is a week old, so its record was gone before the sweep began and the sweep tombstoned it.
                # Stopping at the older horizon would find the newer one above the checkpoint and sweep for ever.
                self._move_deletion_checkpoint(org_id, held, max(int(gap["horizon"]),
                                                                 await self._state.trim_horizon(org_id)))
                held["gap"] = None
                await self._state.save_deletions(org_id, self._store, held)
                return True
            await self._state.save_deletions(org_id, self._store, held)
        return False

    async def _apply_deletions(self, org_id: str, rows: Sequence[Mapping[str, Any]], held: dict[str, Any]) -> None:
        by_connector: dict[str, list[str]] = {}
        deleted_at: dict[str, int] = {}
        for row in rows:
            if row.get("scope") == SCOPE_NODE and row.get("coll") == "records":
                connector = str(row.get("connectorId") or "")
                by_connector.setdefault(connector, []).append(str(row["nodeId"]))
                deleted_at[connector] = max(deleted_at.get(connector, 0), int(row["deletedAt"]))
            elif row.get("scope") in (SCOPE_CONNECTOR, SCOPE_ORG) or (
                    row.get("scope") == SCOPE_NODE and row.get("coll") == "apps" and row.get("connectorId")):
                # An app removed on its own (a legacy KB hub app after the migration) leaves a node row named by its id:
                # whatever its connector still holds is purged as a connector purge's would be.
                await self._flush_deletes(org_id, by_connector, deleted_at)
                connector = None if row.get("scope") == SCOPE_ORG else row.get("connectorId")
                await self._purge(org_id, connector)
                held.setdefault("second", []).append(
                    {"connector": connector, "due_ms": self._clock_ms() + PURGE_SECOND_PASS_S * 1000})
                # Saved at once: a replay of the row (it is read again until it settles) must not purge again.
                held.setdefault("purged", {})[str(row["rowId"])] = int(row["deletedAt"])
                await self._state.save_deletions(org_id, self._store, held)
        await self._flush_deletes(org_id, by_connector, deleted_at)

    async def _flush_deletes(self, org_id: str, by_connector: dict[str, list[str]], deleted_at: dict[str, int]) -> None:
        for connector, ids in by_connector.items():
            # Before each call: one that stalls can outlast the erase's wait, and the next must not land after it.
            await self._org_writable(org_id)
            outcome = await self._writer.delete_fenced(org_id, connector, ids, deleted_at_ms=deleted_at[connector])
            if outcome.unproven:
                raise PageNotFinished("the index did not prove every delete of the page")
        by_connector.clear()

    async def _purge(self, org_id: str, connector_id: str | None) -> None:
        # The barrier: no page of the connector (of any connector of the org) is in flight in this process while the
        # purge runs; a page in flight in another process is caught by the second pass.
        locks = ([self._lock(org_id, connector_id)] if connector_id is not None
                 else [lock for (org, _), lock in sorted(self._locks.items()) if org == org_id])
        async with contextlib.AsyncExitStack() as stack:
            for lock in locks:
                await stack.enter_async_context(lock)
            removed = await self._writer.purge(org_id, connector_id)
            if connector_id is not None:
                await self._state.clear(org_id, connector_id, self._store)
        log_event(logger, "record_index.project.purge", store=self._store, connector_id=connector_id or "",
                  removed=removed)

    async def _collect_tombstones(self, org_id: str, connector_id: str) -> None:
        held = await self._state.load_deletions(org_id, self._store)
        if not held or not held.get("since"):
            return
        await self._writer.collect_tombstones(org_id, connector_id,
                                              deleted_before_ms=int(held["since"]) - TOMBSTONE_TTL_S * 1000,
                                              limit=TOMBSTONE_COLLECT_LIMIT)

    # the loop ------------------------------------------------------------------------------------------------------

    async def run_org(self, org_id: str, connector_ids: Sequence[str]) -> None:
        if await org_erasable(self._graph, org_id):
            # The org erase removes its documents; a page written now could land after the erase's last check.
            log_event(logger, "record_index.project.org_erasable", level=logging.DEBUG, store=self._store)
            return
        await self.run_deletions(org_id)
        # Read once for the round, each scope once, however many connectors read it. A store failure stops the round.
        scoped = await self._catalog.load_by_scope(org_id) if connector_ids else None
        results = await asyncio.gather(*(self.run_connector(org_id, c, scoped=scoped) for c in connector_ids),
                                       return_exceptions=True)
        for connector_id, result in zip(connector_ids, results):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            if isinstance(result, GraphIndexNotReady):
                # The scan's index is missing or still building: the connector waits a round (the provider said so, once).
                log_event(logger, "record_index.project.index_not_ready", level=logging.DEBUG, connector_id=connector_id,
                          store=self._store)
            elif isinstance(result, Exception):
                log_failure(logger, "record_index.project.failed", result, include_error_text=False,
                            connector_id=connector_id, store=self._store)


async def start_projector_loop(
    graph: Any,  # noqa: ANN401
    writer: IndexWriterV2,
    state: ProjectorState,
    catalog: CatalogReader,
    *,
    store: str,
    org_ids: Callable[[], Awaitable[list[str]]],
    connector_ids: Callable[[str], Awaitable[list[str]]],
    interval_s: float = PROJECTOR_INTERVAL_S,
    **projector_kw: Any,  # noqa: ANN401
) -> asyncio.Task[None] | None:
    """Start the projector for one index store; None, with nothing created or read, while either switch is off, the
    store serves no reader, or it refused to start."""
    if not switched_on():
        return None
    if not writer.capabilities().serves_readers:
        log_event(logger, "record_index.project.refused", store=store, reason=StartRefusal.NO_READER.value)
        return None
    with system(JOB):  # the collection is the store's, not an org's
        check = await writer.ensure_collection()
    if not check.ok:
        log_event(logger, "record_index.project.refused", level=logging.WARNING, store=store,
                  reason=StartRefusal.COLLECTION_REFUSED.value)
        return None
    projector = RecordIndexProjector(graph, writer, state, catalog, store=store, **projector_kw)

    async def loop() -> None:
        while True:
            await project_all_orgs(projector, org_ids=org_ids, connector_ids=connector_ids, store=store)
            await asyncio.sleep(interval_s)

    return spawn_detached(loop(), name=JOB)


async def project_all_orgs(
    projector: RecordIndexProjector,
    *,
    org_ids: Callable[[], Awaitable[list[str]]],
    connector_ids: Callable[[str], Awaitable[list[str]]],
    store: str,
) -> None:
    """One round over every org: the orgs are listed in a system scope, and each org's work runs bound to that org, so
    a store that keeps each org's rows apart (PostgreSQL) reads and writes only that org's."""
    try:
        with system(JOB):
            orgs = await org_ids()
    except Exception as exc:
        log_failure(logger, "record_index.project.failed", exc, include_error_text=False, store=store)
        return
    for org_id in orgs:
        try:
            with for_org(org_id, job=JOB):
                await projector.run_org(org_id, await connector_ids(org_id))
        except Exception as exc:
            log_failure(logger, "record_index.project.failed", exc, include_error_text=False, store=store)
