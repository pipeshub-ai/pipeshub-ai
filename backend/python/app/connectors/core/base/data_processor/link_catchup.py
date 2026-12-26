"""The link catch-up: keys the records a build without link keys wrote after the backfill had passed them.

A build without link writes (a rollback, or an old pod beside a new one in a rolling upgrade) saves records with no
key rows and leaves an older link-aware save's keys in place when it moves a record: the stored row then lives at the
keys of an address it no longer shows. The backfill reads each record once, by id, and marks the org done, so it
never sees those writes.

**Windows.** A link-aware build stamps each sync run's start on the connector's app document, in the write that
records the start (``RUN_FOR``, ``RUN_VERSION``). A build without link writes records the start and leaves the stamp
alone, so a connector whose last start is not its stamp ran without link writes. Its records written since its last
stamped start are owed (``CATCH_UP_FROM``); with no stamp at all, those written since the org's backfill began (the
backfill read every record written before). The time is moved back by ``CLOCK_SKEW_MS``: a record's write time is its
writer's clock, the stamps the claim store's.

**Who opens one.** A link-aware run start, before its stamp replaces the evidence (``run_start_fields``), then flags
the org (``ORG_OWED_AT`` on the backfill marker); and the reconciler, once per org per process after the org's
backfill is done, for a connector whose last run no link-aware start followed (``CatchUp.org_step``).

**The walk.** Every record of the connector written in the window, keyed or not, by ``(updatedAtTimestamp, id)`` on
the record change index, through ``plan_backfill_page``: a row is written only when the keys of its stored address do
not give its stored digest, and only while that digest is still stored. A record's write time is set before its
batch commits, so a run without link writes commits records behind a walk's cursor: no window is walked while such a
run is running (the connector is running and its start is not stamped), and a cursor saved under another run start
is not resumed, the walk starting again from the window's start; so is one saved without the walk's counts (an
earlier build's), which cannot say whether the pages behind it held references. A window closes when the walk has
reached the newest write and no run without link writes can still be writing; the close stamps that start, so the
same evidence never opens it again. In steady state no window is open and no org is flagged: the reconciler reads
nothing beyond the backfill marker it reads already.

**References** come from the source's content and cannot be rebuilt from a stored row (a holder's ``LINK`` children
excepted, which the walk plans as the backfill does). A holder an older build re-saved keeps the references a
link-aware save stored before, so the connector must read it again: the close owes a full sync
(``pendingFullSync``, in the same compare-and-set), and the connector's next run reads every record with its links.
Only when both hold: the window was opened from a stamped start (``STAMP_HISTORY`` on the ``catchup:<connector>``
state, written before the window with ``HISTORY_KNOWN``; a window from the backfill's start follows no link-aware run,
so no stored reference can be stale; a window an earlier build opened without that record takes the stamp the
connector shows as its history), and the walk read a row with a stored ``linkRefsDigest`` (a connector that reads no
links never pays). The reconciler never starts a sync.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.data_processor.record_refs import LINK_KEYS_VERSION
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.resume_claim import UNKNOWN_START_SKEW_SECONDS
from app.exceptions.graph_db_exceptions import GraphWriteError
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RUN_FOR = "linkKeysRunFor"
RUN_VERSION = "linkKeysRunVersion"
CATCH_UP_FROM = "linkCatchUpFrom"
# The per-org backfill marker is a link state object of this kind, never read as a holder.
CURSOR_KIND = "cursor"
# On the org's backfill marker: a connector of the org may have a window open.
ORG_OWED_AT = "catchUpOwedAt"
BACKFILL_STARTED_AT = "backfillStartedAt"
CATCH_UP_KIND = "catchup"
# On the ``catchup:<connector>`` state: the stamped start a window was owed from, kept until the window closes.
STAMP_HISTORY = "stampedHistoryAt"
# On the same state: this build wrote the window's history (``STAMP_HISTORY``, or none when no stamp preceded it). A
# window open without it was written by an earlier build that recorded none.
HISTORY_KNOWN = "stampHistoryKnown"
ROWS_READ = "rowsRead"
REFS_ROWS = "refsRows"
CATCH_UP_PAGE = 500
# Pods' clocks may be this far from the claim store's and still be in the contract.
CLOCK_SKEW_MS = UNKNOWN_START_SKEW_SECONDS * 1000
_RUNNING = (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value)
_STARTED = ConnectorStateKeys.LAST_SYNC_STARTED_AT
_APPS = CollectionNames.APPS.value
_STATES = CollectionNames.LINK_STATES.value


def marker_id(org_id: str) -> str:
    return f"reconcile:{org_id}"


def cursor_id(connector_id: str) -> str:
    return f"catchup:{connector_id}"


def stamped_for(app: dict) -> Any:  # noqa: ANN401
    """The start of the connector's last run known to have written link keys, or None."""
    return app.get(RUN_FOR) if app.get(RUN_VERSION) == LINK_KEYS_VERSION else None


def owed_from(app: dict, backfill_started_at: int | None) -> int | None:
    """When the connector's records start to be owed a catch-up, read from its app document, or None when nothing is.

    Owed when its last run start is not stamped: from its last stamped start, or with none, from the org backfill's
    start (``None``: the backfill has not begun, and will read every record as it stands when it passes it)."""
    started = app.get(_STARTED)
    if started is None:
        return None
    stamp = stamped_for(app)
    if stamp is not None and stamp == started:
        return None
    base = stamp if stamp is not None else backfill_started_at
    if base is None:
        return None
    return max(0, int(base) - CLOCK_SKEW_MS)


def _earlier(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else min(a, b)


@dataclass(frozen=True)
class RunStart:
    """The fields a link-aware run start adds to its start write, and whether they open (or widen) a window."""

    fields: dict[str, Any]
    owes: bool


async def run_start_fields(graph: IGraphDBProvider, org_id: str | None, connector_id: str, started_at: int,
                           logger: logging.Logger) -> RunStart:
    """Read before the start write: the stamp, and the window the previous run owes when it was not stamped.

    A read that fails stamps nothing: the evidence that the previous run was not stamped stays, and so does this
    run's own start without a stamp, so the reconciler opens the window instead (one that also covers this run)."""
    try:
        # Without raise_on_error a failed read answers None, and a stamp over it erases the evidence.
        app = await graph.get_document(connector_id, _APPS, raise_on_error=True)
        marker = await graph.get_document(marker_id(org_id), _STATES, raise_on_error=True) if org_id else None
    except Exception as exc:
        error_class.log_failure(logger, "link_catchup.run_start_read_failed", exc, include_error_text=False,
                                connector_id=connector_id)
        return RunStart({}, owes=False)
    if not org_id:
        return RunStart({}, owes=False)
    app = app if isinstance(app, dict) else {}
    marker = marker if isinstance(marker, dict) else None
    owed = owed_from(app, backfill_start(marker) if _current(marker) else None)
    fields: dict[str, Any] = {RUN_FOR: started_at, RUN_VERSION: LINK_KEYS_VERSION}
    if owed is not None:
        try:
            await note_stamp_history(graph, org_id, connector_id, stamped_for(app))
        except Exception as exc:
            # Not stamped: the unstamped start stays, and the reconciler records the history when it opens it.
            error_class.log_failure(logger, "link_catchup.history_write_failed", exc, include_error_text=False,
                                    connector_id=connector_id)
            return RunStart({}, owes=False)
        fields[CATCH_UP_FROM] = _earlier(app.get(CATCH_UP_FROM), owed)
    # A window still open is flagged again: a flag lost after an earlier start is not waited on until a restart.
    return RunStart(fields, owes=owed is not None or app.get(CATCH_UP_FROM) is not None)


async def note_stamp_history(graph: IGraphDBProvider, org_id: str, connector_id: str, stamp: Any) -> None:  # noqa: ANN401
    """Record, before the window it belongs to is written, whether a link-aware run started before it (``stamp``, or
    None): references that run stored may have been overwritten. A history already recorded is kept: a window widened
    from no stamp still follows the stamped start it was opened from. Raises when the write fails."""
    key = cursor_id(connector_id)
    ensure_written("the link catch-up stamp history", result=await graph.batch_upsert_nodes(
        [{"_key": key, "id": key, "orgId": org_id, "kind": CATCH_UP_KIND, HISTORY_KNOWN: True,
          **({STAMP_HISTORY: stamp} if stamp is not None else {})}], _STATES))


def ensure_written(what: str, *, result: bool | None) -> None:
    """A batch upsert can answer False instead of raising (ArangoDB does, on a document it refuses): a write the
    caller relies on raises then, as it does when the store raises."""
    if not result:
        raise GraphWriteError(f"The graph database did not save {what}")


def carried_stamp(app: dict | None, started_at: int) -> dict[str, Any]:
    """The stamp for a start written by a link-aware writer other than the run start (a resume licence, a user-link
    pass), from the app document it read: stamped when the start it replaces was stamped or there was none, and
    otherwise nothing, so the run start that follows still finds the unstamped start's debt."""
    app = app or {}
    started = app.get(_STARTED)
    if started is None or stamped_for(app) == started:
        return {RUN_FOR: started_at, RUN_VERSION: LINK_KEYS_VERSION}
    return {}


def backfill_start(marker: dict) -> int:
    """When the org's backfill began, from its current marker. A marker written before the start was recorded gives
    0: the start is unknown, so the window reaches back to every record rather than to none."""
    return int(marker.get(BACKFILL_STARTED_AT) or 0)


def _current(marker: dict | None) -> bool:
    return marker is not None and marker.get("linkKeysVersion") == LINK_KEYS_VERSION


async def flag_org(graph: IGraphDBProvider, org_id: str, now_ms: int) -> None:
    """Tell the reconciler a connector of ``org_id`` has a window open. Written after the window: the reconciler
    clears the flag before it reads the org's connectors, so a window written before the flag is always read."""
    key = marker_id(org_id)
    ensure_written("the link catch-up flag", result=await graph.batch_upsert_nodes(
        [{"_key": key, "id": key, "orgId": org_id, "kind": CURSOR_KIND, ORG_OWED_AT: now_ms}], _STATES))


async def flag_org_after_start(graph: IGraphDBProvider, org_id: str | None, logger: logging.Logger) -> None:
    """``flag_org`` for a run start that opened a window. A failure is logged and the run goes on: the window is
    stored, and the reconciler reads every org's connectors once after it starts."""
    if not org_id:
        return
    try:
        await flag_org(graph, org_id, get_epoch_timestamp_in_ms())
    except Exception as exc:
        error_class.log_failure(logger, "link_catchup.flag_failed", exc, include_error_text=False)


@dataclass(frozen=True)
class CatchUpStep:
    """One org's catch-up in a tick: whether every window of it is closed, and how many pages it read."""

    done: bool
    pages: int


class CatchUp:
    """The reconciler's catch-up. ``write_page`` is the backfill's page write (plan, then the digest-conditional rows,
    in one unit of work)."""

    def __init__(self, graph: IGraphDBProvider, logger: logging.Logger, write_page: Callable[[str, list[dict]], Awaitable[None]],
                 *, clock_ms: Callable[[], int] = get_epoch_timestamp_in_ms, monotonic: Callable[[], float]) -> None:
        self.graph = graph
        self.logger = logger
        self.write_page = write_page
        self.clock_ms = clock_ms
        self.monotonic = monotonic
        # Orgs whose connectors this process has read once: after that only a flag makes it read them again.
        self.scanned: set[str] = set()
        # Set once the record change index is seen online; until then no window is walked.
        self._index_online = False

    def owes(self, org_id: str, marker: dict) -> bool:
        return org_id not in self.scanned or bool(marker.get(ORG_OWED_AT))

    async def org_step(self, org_id: str, marker: dict, *, pages: int, deadline: float | None) -> CatchUpStep:
        """Open the windows the org's connectors show, and walk them for up to ``pages`` pages. Inside ``for_org``.

        A step that fails leaves the org owed: its flag may be cleared already, and a scanned org with no flag is not
        read again until a run start flags it or the process restarts."""
        try:
            return await self._org_step(org_id, marker, pages=pages, deadline=deadline)
        except BaseException:
            self.scanned.discard(org_id)
            with contextlib.suppress(Exception):
                await flag_org(self.graph, org_id, self.clock_ms())
            raise

    async def _org_step(self, org_id: str, marker: dict, *, pages: int, deadline: float | None) -> CatchUpStep:
        if marker.get(ORG_OWED_AT):
            # Cleared before the connectors are read: a window opened after this read sets it again.
            await flag_org_clear(self.graph, org_id)
        apps = await self.graph.get_org_apps(org_id, active_only=False, raise_on_error=True) or []
        self.scanned.add(org_id)
        backfill_started = backfill_start(marker)
        read, open_left, online = 0, False, None
        for app in sorted(apps, key=lambda a: str(a.get("_key") or a.get("id"))):
            connector_id = str(app.get("_key") or app.get("id"))
            if online is False or read >= pages or (read and deadline is not None and self.monotonic() >= deadline):
                open_left = open_left or app.get(CATCH_UP_FROM) is not None or owed_from(app, backfill_started) is not None
                continue
            start = app.get(CATCH_UP_FROM)
            if start is None:
                start = owed_from(app, backfill_started)
                if start is None:
                    continue
                await note_stamp_history(self.graph, org_id, connector_id, stamped_for(app))
                if not await self.graph.update_node_fields_if_match(
                        connector_id, _APPS, {CATCH_UP_FROM: start},
                        {_STARTED: app.get(_STARTED), RUN_FOR: app.get(RUN_FOR), CATCH_UP_FROM: None}):
                    open_left = True
                    continue
            if _unstamped_running(app):
                # A run without link writes commits records in no order of their write times, so a walk beside it
                # leaves behind it records that commit later. The window is walked once that run has stopped.
                open_left = True
                continue
            if online is None:
                online = await self._change_index_online()
                if not online:
                    open_left = True
                    continue
            used, closed = await self._walk(org_id, connector_id, app, int(start), pages - read, deadline)
            read += used
            open_left = open_left or not closed
        if open_left:
            await flag_org(self.graph, org_id, self.clock_ms())
        return CatchUpStep(done=not open_left, pages=read)

    async def _walk(self, org_id: str, connector_id: str, app: dict, start: int, pages: int,
                    deadline: float | None) -> tuple[int, bool]:
        """Up to ``pages`` pages of the window, from where the last walk of it stopped. Returns the pages read and
        whether the window is closed."""
        key = cursor_id(connector_id)
        cursor = await self.graph.get_document(key, _STATES, raise_on_error=True) or {}
        if not cursor.get(HISTORY_KNOWN):
            # Opened by a build that recorded no history: whether a link-aware run started before it is not known,
            # so a stamp the connector shows counts as one. Read as none, the close dropped the full sync it owes.
            await note_stamp_history(self.graph, org_id, connector_id, stamped_for(app))
        run_start = app.get(_STARTED)
        # A cursor saved under another run start is behind a run that may have written records before it, and one
        # without its counts would close over the references behind it unread: walk the window again from its start.
        resumed = (cursor.get("from") == start and cursor.get("runStart") == run_start
                   and all(cursor.get(n) is not None for n in (ROWS_READ, REFS_ROWS)))
        since, after = (cursor.get("afterTs"), cursor.get("afterId") or "") if resumed else (start, "")
        since = start if since is None else since
        counts = {n: int(cursor.get(n) or 0) if resumed else 0 for n in (ROWS_READ, REFS_ROWS)}
        read = 0
        while read < pages and not (read and deadline is not None and self.monotonic() >= deadline):
            rows = await self.graph.link_catchup_page(org_id, connector_id, since, after, CATCH_UP_PAGE)
            read += 1
            if rows:
                await self.write_page(org_id, rows)
                since, after = rows[-1]["updatedAtTimestamp"], str(rows[-1]["id"])
                counts[ROWS_READ] += len(rows)
                counts[REFS_ROWS] += sum(1 for r in rows if r.get("linkRefsDigest") is not None)
                await self.graph.batch_upsert_nodes([{"_key": key, "id": key, "orgId": org_id, "kind": CATCH_UP_KIND,
                                                      "from": start, "runStart": run_start, "afterTs": since,
                                                      "afterId": after, **counts}], _STATES)
            if len(rows or []) < CATCH_UP_PAGE:
                return read, await self._close(org_id, connector_id, app, start, counts)
        return read, False

    async def _change_index_online(self) -> bool:
        """Whether the walk may read: the ``(connectorId, updatedAtTimestamp)`` index exists and is built. A page read
        without it is a scan of every record of the label or collection, so a window waits, open, until it is."""
        if self._index_online:
            return True
        try:
            # Idempotent, and built in the background where the engine can.
            await self.graph.ensure_record_change_index()
            self._index_online = bool(await self.graph.record_change_index_online())
        except Exception as exc:
            error_class.log_failure(self.logger, "link_catchup.index_check_failed", exc, level=logging.WARNING,
                                    include_error_text=False)
            return False
        if not self._index_online:
            self.logger.info("link_catchup.index_not_online")
        return self._index_online

    async def _close(self, org_id: str, connector_id: str, app: dict, start: int, counts: dict[str, int]) -> bool:
        """Close the window once no run without link writes can still be writing: the connector is not running, or
        its running start is stamped. Only while the connector shows the start and window read with ``app``. The
        full sync the window owes is written by the same compare-and-set: a close that is lost writes neither, and
        a closed window never drops its debt."""
        started = app.get(_STARTED)
        if _unstamped_running(app):
            return False
        key = cursor_id(connector_id)
        # Read after the walk: a run start records the history before it writes the window it belongs to.
        # A failed read is not "no history": read as one, the close would drop the full sync the window owes.
        history = (await self.graph.get_document(key, _STATES, raise_on_error=True) or {}).get(STAMP_HISTORY)
        owes_full_sync = history is not None and counts[REFS_ROWS] > 0
        closed = await self.graph.update_node_fields_if_match(
            connector_id, _APPS,
            {RUN_FOR: started, RUN_VERSION: LINK_KEYS_VERSION,
             **({ConnectorStateKeys.PENDING_FULL_SYNC: True} if owes_full_sync else {})},
            {_STARTED: started, CATCH_UP_FROM: start, "status": app.get("status")}, unset=(CATCH_UP_FROM,))
        if not closed:
            return False
        self.logger.info("link_catchup.window_closed", extra={
            "connector_id": connector_id, "rows_read": counts[ROWS_READ], "refs_rows": counts[REFS_ROWS],
            "stamp_history": history is not None, "full_sync_owed": owes_full_sync})
        with contextlib.suppress(Exception):
            await self.graph.batch_upsert_nodes([{"_key": key, "id": key, "orgId": org_id, "kind": CATCH_UP_KIND,
                                                  "from": None, "runStart": None, "afterTs": None, "afterId": None,
                                                  ROWS_READ: None, REFS_ROWS: None}], _STATES)
            # Only the history this close read: one a run start wrote since belongs to a window it reopens.
            await self.graph.update_node_fields_if_match(key, _STATES, {STAMP_HISTORY: None, HISTORY_KNOWN: None},
                                                         {STAMP_HISTORY: history, HISTORY_KNOWN: True})
        return True


def _unstamped_running(app: dict) -> bool:
    """Whether a run without link writes may still be writing the connector's records."""
    return app.get("status") in _RUNNING and stamped_for(app) != app.get(_STARTED)


async def flag_org_clear(graph: IGraphDBProvider, org_id: str) -> None:
    key = marker_id(org_id)
    await graph.batch_upsert_nodes([{"_key": key, "id": key, "orgId": org_id, ORG_OWED_AT: None}], _STATES)
