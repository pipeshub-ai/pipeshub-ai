"""Finding the issues and merge requests that GitLab no longer has, and the ones it shows again.

A listing only returns what exists, so a deleted item is never mentioned again, and one GitLab hid for a while
(a feature switched off, a role change) is not listed again until it changes. Above 10,000 items GitLab gives no
total either. So after each project's listing the check looks at the stored side and the visible side on its own,
a slice at a time, and a run never has to finish a pass:

- **D (deletions).** The stored iids are asked about 100 at a time (GraphQL, REST ``iids[]`` as the fallback).
  An iid GitLab does not show is looked up on its own. Only two 404s for that item, at least 15 minutes apart,
  remove it: the first is kept in the state (``confirm``) and dropped as soon as GitLab shows the item again.
- **R (come-backs).** A keyset scan of the items GitLab shows; one PipesHub lacks is fetched and stored.
- **The count** (``X-Total``, else a GraphQL count) schedules: two runs that disagree with it give the check
  a bigger budget for a day. One thing more: a count that reads 0 while PipesHub holds items of the project
  stops the run before it removes anything, and says so, for 24 hours from the first such run (``z0``); after that
  the per-item rule removes them and the check says so once more. A run whose count cannot be read keeps what the
  running clock says (held, or released); it never starts or clears the clock. A run whose listing shows a stored
  item clears the clock: GitLab plainly lists items, so its count is not 0. Nothing is re-listed or moved.

Cursors live in a small state document with compare-and-set (``deletion_state.py``). Every step can be repeated,
so a run that is stopped, rate limited, refused or cut off just continues where it was. No failure path removes:
only a confirmed 404 does, never a 5xx, a refusal, a timeout, an error answer or a stop.

Apart from deletions, stored items outside the sync's Created filter are removed too (the filter means "only these"),
by their stored creation time and without asking GitLab, once the same range was seen on two runs in a row.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.models.entities import RecordType
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.utils.error_class import log_skipped_part
from app.utils.time_conversion import get_epoch_timestamp_in_ms

from .common.utils import parse_item_id_from_url
from .constants import (
    DELETION_BAD_RUNS,
    DELETION_BATCH,
    DELETION_BOOST_DAY,
    DELETION_BOOST_RUN,
    DELETION_BOOST_SECONDS,
    DELETION_CALL_TIMEOUT_S,
    DELETION_CALLS_RUN,
    DELETION_CONFIRM_MAX,
    DELETION_COUNT_BREAKER,
    DELETION_COUNT_SKIP_S,
    DELETION_COUNT_TIMEOUT_S,
    DELETION_CREATED_REMOVALS_RUN,
    DELETION_INDEX_MAX_AGE_S,
    DELETION_INDEX_ROWS_MAX,
    DELETION_KIND_SECONDS,
    DELETION_LADDER_PAGES,
    DELETION_LAG_S,
    DELETION_MIN_LEFT_S,
    DELETION_PACE_GITLAB_COM_S,
    DELETION_PACE_OTHER_S,
    DELETION_RATE_WAIT_MAX_S,
    DELETION_RATE_WAIT_TRIES,
    DELETION_REST_WINDOW_SLACK,
    DELETION_RETRY_MAX,
    DELETION_RPOS_MAX,
    DELETION_RUN_RESERVE_S,
    DELETION_STATE_EVERY,
    DELETION_WATCHDOG_MIN_S,
    DELETION_WATCHDOG_REPEAT_S,
    DELETION_WINDOWS_MAX,
    DELETION_WINDOWS_MIN,
    DELETION_ZERO_HOLD_S,
)
from .deletion_index import (
    LIVE,
    TRASHED_BY_CONNECTOR,
    TRASHED_BY_USER,
    UNKNOWN_TIME,
    StoredIndex,
    book_of,
    can_be_in_range,
    refresh_lock,
    remember,
    touch,
)
from .deletion_state import DeletionStateStore, LoadedState, StateTooLarge
from .item_keys import issue_key, merge_request_key
from .runtime import CallPolicy, CallsStopped, call_policy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.connectors.sources.gitlab.connector import GitLabConnector
    from app.sources.client.gitlab.gitlab import GitLabResponse
    from app.sources.external.gitlab.gitlab_data_source import WorkItemRow

    from .listing import LeftWindow

_NOT_FOUND = 404
_TOO_MANY = 429
_HOUR_MS = 3_600_000
_DAY_MS = 24 * _HOUR_MS
_PROJECT_GONE = "project not found"


@dataclass(frozen=True)
class WorkItemKind:
    label: str
    record_type: str
    list_method: str
    get_method: str
    iid_arg: str
    group_suffixes: tuple[str, ...]
    gql: str                    # the kind as the data source's GraphQL reads name it
    key: Callable[[int | str], str]     # the key of the record of the item with this id


ISSUES = WorkItemKind("issue", RecordType.TICKET.value, "list_issues", "get_issue", "issue_iid",
                      ("-work-items", "-confidential-work-items"), "issues", issue_key)
MERGE_REQUESTS = WorkItemKind("merge request", RecordType.PULL_REQUEST.value, "list_merge_requests",
                              "get_merge_request", "mr_iid", ("-merge-requests",), "merge_requests", merge_request_key)


# ----------------------------------------------------------------------------------------------------------
# What the check reads of the connector's rate-limit layer (``c.rate``). These two functions are the only places it does.
# ----------------------------------------------------------------------------------------------------------

def _rate_stop(c: object, res: object) -> str | None:
    """Why the run is stopped by the rate-limit layer, or ``None``. Any reason, even one added later, ends the
    check for the run: it fails closed. A refusal (an answer made without a request) is never a GitLab failure.

    Until that layer exists this returns ``None``; once it does, the check reads the run's stop
    (``c.rate.stopped``) and names refusals here. A 429/504 status is a GitLab answer until then.
    """
    stopped = getattr(getattr(c, "rate", None), "stopped", None)
    return str(stopped) if stopped else None


def _run_deadline(c: object) -> float | None:
    """The run's deadline on the monotonic clock, or ``None`` (the rate-limit layer ships it switched off)."""
    deadline = getattr(getattr(c, "rate", None), "deadline", None)
    return float(deadline) if isinstance(deadline, (int, float)) else None


def _own_pacing(c: object) -> bool:
    """Whether the check paces and waits out a 429 itself: only until the rate-limit layer does it."""
    return getattr(c, "rate", None) is None


class CheckStopped(Exception):
    """The check ends for this run. Cursors stay at the last completed step; nothing is counted as a failure."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class ProjectUnreadable(Exception):
    """GitLab says the project is gone or unreadable: remove nothing (removing a project is the project sync's job)."""


class Clock:
    """Time as the check reads it; tests replace it."""

    def now_ms(self) -> int:
        return get_epoch_timestamp_in_ms()

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


SYSTEM_CLOCK = Clock()


class _Pacer:
    """Spaces the calls of every check of one (host, token account) until the rate-limit layer does it."""

    def __init__(self) -> None:
        self.next_at = 0.0


_PACERS: dict[tuple[str, str], _Pacer] = {}


def _is_gitlab_com(base: str) -> bool:
    """Whether ``base`` is gitlab.com itself: by host, so ``gitlab.company.com`` is not. A trailing dot is the same host."""
    try:
        return (urlsplit(base).hostname or "").rstrip(".") == "gitlab.com"
    except ValueError:
        return False


def _ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _dt_ms(value: datetime | None) -> int:
    if value is None:
        return -1
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _iso_ms(value: object) -> int:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def listed_iids(items: list[Any]) -> set[int]:
    """The iids a listing showed; an item without a whole-number iid is left out (the listing logs it already)."""
    out: set[int] = set()
    for item in items:
        try:
            out.add(int(getattr(item, "iid", None)))   # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return out


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


@dataclass
class _Run:
    """One reconcile of one project and kind."""

    project_id: int
    s: dict[str, Any]
    loaded: LoadedState
    store: DeletionStateStore
    index: StoredIndex
    now: int
    deadline: float
    hard: float                 # no call starts after this: the run deadline minus its reserve (inf without one)
    created: tuple[int, int]
    modified: tuple[int, int]
    created_dt: tuple[datetime | None, datetime | None]
    modified_dt: tuple[datetime | None, datetime | None]
    ingest: Any
    on_rows: Any
    cap: int = DELETION_CALLS_RUN
    d_limit: int = 0
    dw: int = 0
    rw: int = 0
    calls: int = 0
    removed: int = 0
    steps: int = 0
    count_read: bool = False
    delta: int = 0
    boost: bool = False
    spent_unboosted: int = 0
    base_calls: int = 0         # calls made before the windows (the count): an unboosted run makes them too
    boost_end: float = math.inf  # a boosted run makes no call past this: the day's allowance is spent
    gql_ok: int = 0
    gql_failed: int = 0
    rest_ok: int = 0
    unreadable: bool = False
    first_404s: int = 0         # first 404s this run recorded
    found: int = 0              # lookups this run that GitLab answered
    confirm_full: bool = False  # the D sweep stopped because the pending list is full
    hold: bool = False          # GitLab's count reads 0 for stored items: nothing is removed this run
    zero_released: bool = False  # the count has read 0 for 24 hours: the per-item rule runs again
    listed_stored: bool = False  # this sync's listing showed a stored item: GitLab's count is not 0
    problems: list[str] = field(default_factory=list)


class DeletedWorkItems:
    """Finds the issues (or merge requests) of a project deleted on GitLab and removes them; brings back the
    ones GitLab shows again."""

    def __init__(self, connector: GitLabConnector, kind: WorkItemKind, clock: Clock | None = None) -> None:
        self.c = connector
        self.kind = kind
        self.logger = connector.logger
        self.clock = clock or SYSTEM_CLOCK

    # ------------------------------------------------------------------ keys, index

    def _key(self, project_id: int) -> str:
        return generate_record_sync_point_key(
            Connectors.GITLAB.value, f"{project_id}{self.kind.group_suffixes[0]}-deletion-check", ""
        )

    def note_stored(self, project_id: int, record_updates: list[Any]) -> None:
        """This connector wrote these records: keep the index current (a stale index only costs calls)."""
        book = book_of(self.c)
        index = book.items.get((project_id, self.kind.label))
        if index is None:
            return
        for update in record_updates:
            record = getattr(update, "record", update)
            if str(getattr(record.record_type, "value", record.record_type)) != self.kind.record_type:
                continue
            try:
                iid = parse_item_id_from_url(getattr(record, "weburl", "") or "")
            except ValueError:
                continue
            index.add(iid, str(record.id), int(record.source_created_at or UNKNOWN_TIME),
                      int(record.source_updated_at or 0))

    async def _stored_rows(self, project_id: int) -> list[tuple[int, str, int, int, int]]:
        """The stored rows of this kind. A failed read raises: it is not an empty set."""
        c = self.c
        out: list[tuple[int, str, int, int, int]] = []
        async with c.data_store_provider.transaction() as tx_store:
            for suffix in self.kind.group_suffixes:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": c.connector_id, "externalGroupId": f"{project_id}{suffix}",
                             "recordType": self.kind.record_type},
                    return_fields=["_key", "externalRecordId", "webUrl", "isDeleted", "deleteSource",
                                   "sourceCreatedAtTimestamp", "sourceLastModifiedTimestamp"],
                    raise_on_error=True,
                )
                for node in nodes:
                    try:
                        iid = parse_item_id_from_url(node.get("webUrl") or "")
                    except ValueError:
                        continue
                    if not node.get("isDeleted"):
                        flag = LIVE
                    elif node.get("deleteSource") == "CONNECTOR":
                        flag = TRASHED_BY_CONNECTOR
                    else:
                        flag = TRASHED_BY_USER
                    created = node.get("sourceCreatedAtTimestamp")
                    out.append((iid, str(node.get("_key") or node.get("id")),
                                int(created) if created else UNKNOWN_TIME,
                                int(node.get("sourceLastModifiedTimestamp") or 0), flag))
        return out

    async def remove_all(self, project_id: int, before_removing: Callable[[int], Awaitable[None]]) -> int:
        """The feature is turned off in GitLab: remove every stored item of this kind with its attachments and
        return how many there were. ``before_removing(n)`` runs once the ``n`` live items are known and before the
        first one goes. A failed read or removal raises: an unreadable store is not an empty
        one, so the caller keeps its checkpoint and tries again."""
        nodes: list[dict[str, Any]] = []
        async with self.c.data_store_provider.transaction() as tx_store:
            for suffix in self.kind.group_suffixes:
                nodes += await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORDS.value,
                    filters={"connectorId": self.c.connector_id, "externalGroupId": f"{project_id}{suffix}",
                             "recordType": self.kind.record_type},
                    return_fields=["_key", "externalRecordId", "isDeleted"],
                    raise_on_error=True,
                )
        live = [n for n in nodes if not n.get("isDeleted")]
        await before_removing(len(live))
        for node in live:
            await self._remove(node)
        return len(live)

    async def remove_left(self, items: list[LeftWindow]) -> list[LeftWindow]:
        """GitLab changed these after the end date of the Modified filter: remove the stored ones, as a full sync leaves
        them out. Whoever lost one by that change (made confidential, an assignee taken off, moved) would keep it
        otherwise. Returns those that could not be removed."""
        c = self.c
        not_removed: list[LeftWindow] = []
        for start in range(0, len(items), c.batch_size):
            batch = items[start:start + c.batch_size]
            try:
                async with c.data_store_provider.transaction() as tx_store:
                    stored = await tx_store.get_records_by_external_ids(
                        c.connector_id, [self.kind.key(i.id) for i in batch], RecordVisibility.LIVE)
            except Exception as e:
                log_skipped_part(self.logger, e, "Could not look up %ss that left the Modified filter: %s",
                                 self.kind.label, type(e).__name__)
                not_removed += batch
                continue
            for item in batch:
                record = stored.get(self.kind.key(item.id))
                # An older version stores a merge request under the key of the issue with its id.
                if record is None or str(getattr(record.record_type, "value", record.record_type)) != self.kind.record_type:
                    continue
                try:
                    await self._remove({"id": record.id, "externalRecordId": record.external_record_id})
                except Exception as e:
                    log_skipped_part(self.logger, e, "Could not remove a %s that left the Modified filter: %s",
                                     self.kind.label, type(e).__name__)
                    not_removed.append(item)
        return not_removed

    async def _index(self, project_id: int, s: dict[str, Any], now: int, *, fresh_state: bool) -> StoredIndex:
        """The stored index, read in full only when it must be: first use, the start of a D pass, a fresh state,
        after a read error, after 36 h."""
        book = book_of(self.c)
        key = (project_id, self.kind.label)
        index = book.items.get(key)

        def stale(i: StoredIndex | None) -> bool:
            return (i is None or fresh_state or key in book.read_failed
                    or (s["dcur"] == 0 and i.pass_no != s["passes"])
                    or now - i.built_at > DELETION_INDEX_MAX_AGE_S * 1000)

        if not stale(index):
            touch(index)  # type: ignore[arg-type]
            return index  # type: ignore[return-value]
        read_no = book.reads.get(key, 0)
        async with refresh_lock():
            if book.reads.get(key, 0) != read_no and key in book.items:
                touch(book.items[key])   # another check of this project read it while this one waited
                return book.items[key]
            try:
                rows = await self._stored_rows(project_id)
            except Exception:
                book.read_failed.add(key)
                raise
            book.read_failed.discard(key)
            book.reads[key] = read_no + 1
            index = StoredIndex.build(rows, now, s["passes"])
            if index.shared:
                self.logger.warning(
                    "%s of project %s: %s iid(s) are held by more than one stored row; the deletion check leaves them alone",
                    self.kind.label, project_id, len(index.shared))
            remember(book, key, index, DELETION_INDEX_ROWS_MAX)
            return index

    # ------------------------------------------------------------------ calls

    async def _call(self, run: _Run, method: Callable[..., Any], *args: object, **kwargs: object) -> GitLabResponse:
        """One GitLab call: stop rules before and after, the pace (until the rate-limit layer paces), a vendor 429 waited out once
        it asks for little. Raises ``CheckStopped``; never counts a refusal or a stop as a failure."""
        c = self.c
        waits = 0
        while True:
            self._check_stop(run, None)
            if _own_pacing(c):
                await self._pace()
                self._check_stop(run, None)          # the pace slot may fall past the deadline
            run.calls += 1
            runner = c.runtime.ds_call_async if inspect.iscoroutinefunction(method) else c.runtime.ds_call
            try:
                # The policy also covers the attempts the runtime adds (a retry after a refresh, the credential check).
                with call_policy(CallPolicy(DELETION_CALL_TIMEOUT_S, lambda: self._attempt_stop(run))):
                    res = await runner(method, *args, _flag_rate_limit=False,
                                       **{"_gitlab_timeout": DELETION_CALL_TIMEOUT_S, **kwargs})
            except CallsStopped as e:
                raise CheckStopped(e.cause) from None
            reason = _rate_stop(c, res)
            if reason:
                raise CheckStopped(reason)
            if res.success or res.status_code != _TOO_MANY:
                return res
            wait = getattr(res, "retry_after", None)
            if (not _own_pacing(c) or wait is None or wait > DELETION_RATE_WAIT_MAX_S
                    or waits >= DELETION_RATE_WAIT_TRIES
                    or self.clock.monotonic() + wait + 2 >= run.deadline):
                raise CheckStopped("rate_limit")
            waits += 1
            await self.clock.sleep(wait + random.uniform(1.0, 2.0))

    async def _ingest(self, run: _Run, items: list[Any]) -> bool:
        """``run.ingest`` under the check's rules: each read the record builders make (notes, uploads) gets the
        check's budget, leaves the run's rate-limit mark alone and starts only before the deadline. A stop drops
        the batch being built, so its items stay missing and a later pass takes them."""
        def stop() -> str | None:
            try:
                self._check_stop(run, None)
            except CheckStopped as e:
                return e.cause
            return None

        try:
            with call_policy(CallPolicy(DELETION_CALL_TIMEOUT_S, stop)):
                return await run.ingest(items)
        except CallsStopped as e:
            raise CheckStopped(e.cause) from None

    def _attempt_stop(self, run: _Run) -> str | None:
        """Why one more attempt of a call already admitted must not start (the boost allowance counted the call)."""
        return _rate_stop(self.c, None) or ("deadline" if self.clock.monotonic() >= run.deadline else None)

    def _check_stop(self, run: _Run, res: object) -> None:
        reason = _rate_stop(self.c, res)
        if reason:
            raise CheckStopped(reason)
        if self.clock.monotonic() >= run.deadline:
            raise CheckStopped("deadline")
        if run.calls >= run.boost_end:
            raise CheckStopped("boost allowance spent")

    async def _pace(self) -> None:
        c = self.c
        account = getattr(c, "_token_account_id", None) or f"connector:{c.connector_id}"
        base = str(getattr(c, "_gitlab_base_url", "") or "")
        gap = DELETION_PACE_GITLAB_COM_S if _is_gitlab_com(base) else DELETION_PACE_OTHER_S
        pacer = _PACERS.setdefault((base, str(account)), _Pacer())
        now = self.clock.monotonic()
        slot = max(now, pacer.next_at)
        pacer.next_at = slot + gap
        if slot > now:
            await self.clock.sleep(slot - now)

    @staticmethod
    def _gone(res: GitLabResponse) -> bool:
        return _PROJECT_GONE in str(getattr(res, "error", "") or "").lower()

    async def _get(self, run: _Run, iid: int) -> str:
        """``"gone"`` (a 404 for the item), ``"there"`` or ``"retry"`` (any other answer)."""
        res = await self._call(run, getattr(self.c.data_source, self.kind.get_method),
                               project_id=run.project_id, **{self.kind.iid_arg: iid})
        if res.success:
            return "there"
        if res.status_code == _NOT_FOUND:
            if self._gone(res):
                raise ProjectUnreadable
            return "gone"
        return "retry"

    def _held(self, run: _Run, modified: int) -> bool:
        """A row changed within 15 minutes of now (either side) is not looked up: a lagging replica may not show it yet."""
        return abs(run.now - modified) <= DELETION_LAG_S * 1000 and modified > 0

    @staticmethod
    def _seen(run: _Run, iids: set[int]) -> None:
        """GitLab showed these items: a first 404 any of them had is void."""
        if run.s["confirm"]:
            run.s["confirm"] = [e for e in run.s["confirm"] if e[0] not in iids]

    # ------------------------------------------------------------------ removal

    async def _remove_row(self, run: _Run, iid: int) -> bool:
        """Remove the stored item with this iid. The caller has its second 404 (or the Created filter's second sighting)."""
        c = self.c
        row = run.index.row(iid)
        if row is None or row[3] != LIVE:
            return False
        key = row[0]
        async with c.data_store_provider.transaction() as tx_store:
            node = await tx_store.get_record_by_key(key, raise_on_error=True)
        if not node or node.get("isDeleted"):
            by_user = node and node.get("deleteSource") != "CONNECTOR"     # as _stored_rows reads it
            run.index.mark(iid, TRASHED_BY_USER if by_user else TRASHED_BY_CONNECTOR)
            return False
        try:
            same = parse_item_id_from_url(node.get("webUrl") or "") == iid
        except ValueError:
            same = False
        if not same:
            self.logger.warning("%s record %s no longer has iid %s; leaving it", self.kind.label, key, iid)
            return False
        await self._remove({"id": key, "externalRecordId": node.get("externalRecordId")})
        run.index.mark(iid, TRASHED_BY_CONNECTOR)
        run.removed += 1
        return True

    async def _remove(self, node: dict[str, Any]) -> None:
        """The item and the attachment records filed under it."""
        c = self.c
        record_id = node.get("id") or node.get("_key")
        external_id = node.get("externalRecordId")
        self.logger.debug("Removing %s %s: deleted on GitLab", self.kind.label, external_id)
        if external_id:
            for child in await c.data_entities_processor.get_records_by_parent(c.connector_id, external_id):
                if child.record_type == RecordType.FILE.value or child.record_type == RecordType.FILE:
                    await c.data_entities_processor.on_record_deleted(child.id)
        await c.data_entities_processor.on_record_deleted(record_id)

    # ------------------------------------------------------------------ the check

    async def reconcile(
        self,
        project_id: int,
        *,
        created_after: datetime | None,
        created_before: datetime | None,
        modified_after: datetime | None = None,
        modified_before: datetime | None = None,
        ingest: Callable[..., Awaitable[bool]],
        on_rows: Callable[..., Awaitable[None]] | None = None,
        listed: Iterable[int] = (),
    ) -> None:
        """Call after this sync's listing of the project was read and stored in full. ``ingest(items)`` stores
        REST items like the listing does (and reports whether it did); ``on_rows(kind, rows)`` receives what
        GitLab said of each item it read (the hook of later checks; unused here). ``listed``: the iids this sync's
        listing showed, a sighting like any other."""
        c, clock = self.c, self.clock
        if _rate_stop(c, None):
            return
        run_deadline = _run_deadline(c)
        mono = clock.monotonic()
        if run_deadline is not None and run_deadline - mono < DELETION_MIN_LEFT_S:
            return
        store = DeletionStateStore(c.record_sync_point, self._key(project_id), clock.now_ms)
        try:
            loaded = await store.load()
            s = dict(loaded.s)
            now = clock.now_ms()
            index = await self._index(project_id, s, now, fresh_state=loaded.fresh)
        except Exception as e:
            self.logger.warning("Deletion check of %ss of project %s skipped: the stored read failed (%s)",
                                self.kind.label, project_id, type(e).__name__)
            return
        hard = math.inf if run_deadline is None else run_deadline - DELETION_RUN_RESERVE_S
        run = _Run(
            project_id=project_id, s=s, loaded=loaded, store=store, index=index, now=now,
            deadline=min(mono + DELETION_KIND_SECONDS, hard), hard=hard,
            created=(_dt_ms(created_after), _dt_ms(created_before)),
            modified=(_dt_ms(modified_after), _dt_ms(modified_before)),
            created_dt=(created_after, created_before), modified_dt=(modified_after, modified_before),
            ingest=ingest, on_rows=on_rows,
        )
        listed = set(listed)
        self._seen(run, listed)
        run.listed_stored = any(index.row(iid) is not None for iid in listed)
        try:
            await self._steps(run)
        except CheckStopped as stop:
            self.logger.info("Deletion check of %ss of project %s ended for this run: %s",
                             self.kind.label, project_id, stop.cause)
        except ProjectUnreadable:
            self.logger.warning("Deletion check of %ss of project %s ended: GitLab says the project is not readable",
                                self.kind.label, project_id)
        await self._finish(run)

    async def _steps(self, run: _Run) -> None:
        s, now = run.s, run.now
        s.setdefault("gqf", 0)
        # 1: spacing of runs (smoothed), start times (a fresh state is not a stalled pass)
        last = int(s["last"] or 0)
        gap_ms = min(now - last, _DAY_MS) if last else _HOUR_MS
        s["ivl"] = _HOUR_MS if not last else (int(gap_ms) if not s["ivl"] else round(0.8 * s["ivl"] + 0.2 * gap_ms))
        s["d_start"] = s["d_start"] or now
        s["r_start"] = s["r_start"] or now
        live_n = run.index.live_count
        # 3 (first, so a count of 0 can hold every removal): the count hint
        await self._count_hint(run)
        held_n = len(run.index.live_in_range(run.created))
        if run.hold:
            run.problems.append(
                f"GitLab lists no {self.kind.label}s for project {run.project_id} while PipesHub holds {held_n}; "
                f"none are removed until this has lasted 24 hours, unless GitLab lists them again")
            return
        if run.zero_released and s["zrep"] != s["z0"]:   # once per clock, also when the first run past 24 h was cut short
            s["zrep"] = s["z0"]
            run.problems.append(
                f"GitLab has listed no {self.kind.label}s for project {run.project_id} for 24 hours while PipesHub "
                f"holds {held_n}; they are now removed, each after two 'not found' answers at least 15 minutes apart")
        # 2: Created filter
        cr = [run.created[0], run.created[1]]
        ranged = run.created != (-1, -1)
        if ranged and s["cr"] == cr:
            for iid in run.index.live_outside_range(run.created)[:DELETION_CREATED_REMOVALS_RUN]:
                await self._remove_row(run, iid)
        if s["cr"] != cr:
            s.update(rcur="", rafter=0, rpos=[0, []], rfb=0, rfail=0)
            s["cr"] = cr
        # budgets
        if now - s["bday"] >= _DAY_MS:
            s["bday"], s["bused"] = now, 0
        run.boost = s["susp"] >= 2 and s["bused"] < DELETION_BOOST_DAY
        extra = min(DELETION_BOOST_RUN, DELETION_BOOST_DAY - s["bused"]) if run.boost else 0
        hours = 24.0 if not last else min(24.0, (now - last) / _HOUR_MS)
        batches = math.ceil(live_n / DELETION_BATCH)
        want = math.ceil(batches * hours / 24)
        run.dw = _clamp(want, DELETION_WINDOWS_MIN[0], DELETION_WINDOWS_MAX)
        run.rw = _clamp(want, DELETION_WINDOWS_MIN[1], DELETION_WINDOWS_MAX)
        run.spent_unboosted = run.dw + run.rw
        run.base_calls = run.calls
        if run.boost:
            run.dw = run.rw = (run.dw + run.rw + extra) // 2
            run.boost_end = run.calls + run.spent_unboosted + DELETION_BOOST_DAY - s["bused"]
            run.deadline = min(run.deadline + DELETION_BOOST_SECONDS, run.hard)
        run.cap = DELETION_CALLS_RUN + extra
        r_share = run.cap // 3
        run.d_limit = run.cap - r_share
        # 4 / 5 / 6
        await self._retries(run)
        try:
            await self._d_phase(run)
        finally:
            if run.confirm_full and run.first_404s and not run.found:
                run.problems.append(
                    f"{len(s['confirm'])} {self.kind.label}s of project {run.project_id} answer 'not found' one by one "
                    f"while the project stays readable; each is removed if it still does 15 minutes later "
                    f"(at most {DELETION_CONFIRM_MAX} per run)")
        await self._r_phase(run)

    async def _finish(self, run: _Run) -> None:
        s, c = run.s, self.c
        s["last"] = run.now
        if run.boost:   # every call past the unboosted plan counts, lookups too: the allowance is never overspent
            s["bused"] += max(0, run.calls - run.base_calls - run.spent_unboosted)
        self._watchdog(run)
        if run.gql_ok == 0 and run.gql_failed > 0 and run.rest_ok > 0:
            s["gqf"] += 1       # GraphQL answered nothing while REST did: after 2 runs the check uses REST, until the pass ends
        elif run.gql_ok > 0:
            s["gqf"] = 0
        for problem in run.problems:
            c.note_sync_problem(problem)
        await self._persist(run)

    async def _persist(self, run: _Run) -> None:
        try:
            saved = await run.store.save(run.loaded, run.s)
        except StateTooLarge:
            self.logger.error("Deletion check state of project %s is over its size limit; not written", run.project_id)
            return
        if saved is not None:
            run.loaded = saved
            run.s.clear()
            run.s.update(saved.s)   # after a lost race this is the merge of both runs

    async def _step_done(self, run: _Run) -> None:
        run.steps += 1
        if run.steps % DELETION_STATE_EVERY == 0:
            run.s["last"] = run.now
            await self._persist(run)

    # ------------------------------------------------------------------ count

    async def _count_hint(self, run: _Run) -> None:
        """``X-Total`` if GitLab sends it, else the GraphQL count: a hint that schedules, never decides."""
        s, c = run.s, self.c
        if run.listed_stored:
            s["z0"] = 0
        if run.modified != (-1, -1):
            self._zero_verdict(run)   # a Modified bound changes what the listing holds: the count would mislead
            return
        total: int | None = None
        res = await self._call(run, getattr(c.data_source, self.kind.list_method), project_id=run.project_id,
                               created_after=run.created_dt[0], created_before=run.created_dt[1],
                               per_page=1, iterator=True)
        if res.success and res.data is not None:
            total = getattr(res.data, "total", None)
        if total is None and s["cskip"] <= run.now:
            cres = await self._call(run, c.data_source.count_work_items, run.project_id, self.kind.gql,
                                    run.created_dt[0], run.created_dt[1], _gitlab_timeout=DELETION_COUNT_TIMEOUT_S)
            if cres.success and cres.data is not None:
                total, s["cfail"] = cres.data.count, 0
            else:
                s["cfail"] += 1
                if s["cfail"] >= DELETION_COUNT_BREAKER:
                    s["cskip"], s["cfail"] = run.now + DELETION_COUNT_SKIP_S * 1000, 0
        if total is None:
            self._zero_verdict(run)
            return
        in_range = len(run.index.live_in_range(run.created))
        if int(total) == 0 and in_range > 0 and not run.listed_stored:   # an explicit 0, not an absent count
            s["z0"] = s["z0"] or run.now
            self._zero_verdict(run)
        else:
            s["z0"] = 0
        run.count_read = True
        run.delta = int(total) - in_range
        s["delta"] = run.delta
        suspect = run.delta != int(s["gap"] or 0)
        s["susp"] = s["susp"] + 1 if suspect else 0

    @staticmethod
    def _zero_verdict(run: _Run) -> None:
        """Hold while the count has read 0 for under 24 hours, release after. A missing count keeps the verdict of the
        running clock (it never starts or resets it), so a hold is never cut short and a release is still reported."""
        z0 = run.s["z0"]
        if z0 and run.index.live_in_range(run.created):
            run.hold = run.now - z0 < DELETION_ZERO_HOLD_S * 1000
            run.zero_released = not run.hold

    # ------------------------------------------------------------------ step 4: retries

    async def _retries(self, run: _Run) -> None:
        """The items with a first 404 (``confirm``, removed by a second one at least 15 minutes later) and those whose
        lookup failed (``retry``, where a 404 is a first one; one more failed lookup drops it), first."""
        s, now, lag = run.s, run.now, DELETION_LAG_S * 1000
        entries = [(iid, at) for iid, at in s["confirm"]] + [(iid, None) for iid in s["retry"]]
        confirm: dict[int, int] = {}
        retry: list[int] = []

        def keep(iid: int, at: int | None) -> None:
            if at is None:
                retry.append(iid)
            else:
                confirm[iid] = min(confirm.get(iid, at), at)

        pos = 0
        try:
            while pos < len(entries):
                iid, at = entries[pos]
                row = run.index.row(iid)
                if row is None or row[3] != LIVE:
                    pos += 1
                    continue
                if at is None and iid in confirm:
                    pos += 1                # its first 404 is already waiting: the lookup of that entry decides
                    continue
                if self._held(run, row[2]) or (at is not None and now - at < lag):
                    keep(iid, at)
                    pos += 1
                    continue
                outcome = await self._get(run, iid)
                pos += 1
                if outcome == "gone" and at is not None:
                    await self._remove_row(run, iid)
                elif outcome == "gone" and len(confirm) < DELETION_CONFIRM_MAX:
                    confirm[iid] = self.clock.now_ms()   # the GET's time, not the run's start
                    run.first_404s += 1
                elif outcome == "gone":      # a first 404 with ``confirm`` full: it waits as a retry
                    keep(iid, at)
                elif outcome == "there":
                    run.found += 1
                elif at is not None:         # a failed second lookup keeps the first 404 (``confirm`` is bounded)
                    keep(iid, at)
                # a retry whose lookup fails again is dropped: the D pass reaches it again, and a queue of lookups
                # that keep failing would hold every later batch
        finally:
            for iid, at in entries[pos:]:    # a stop: what was not reached stays queued
                keep(iid, at)
            s["confirm"] = sorted([iid, at] for iid, at in confirm.items())
            s["retry"] = sorted(set(retry))

    # ------------------------------------------------------------------ step 5: D

    async def _d_phase(self, run: _Run) -> None:
        s, idx = run.s, run.index
        done = 0
        while done < run.dw and run.calls < run.d_limit:
            batch = idx.next_live(s["dcur"], DELETION_BATCH)
            if not batch:
                self._d_pass_complete(run)
                return
            if self._bad_runs(s, batch[0]) >= DELETION_BAD_RUNS:
                s["dcur"] = batch[-1]
                done += 1
                continue
            if len(s["retry"]) >= DELETION_RETRY_MAX or len(s["confirm"]) >= DELETION_CONFIRM_MAX:
                run.confirm_full = len(s["confirm"]) >= DELETION_CONFIRM_MAX
                return
            if not await self._d_batch(run, batch):
                return
            s["dcur"] = batch[-1]
            done += 1
            await self._step_done(run)

    @staticmethod
    def _bad_runs(s: dict[str, Any], first: int) -> int:
        return next((runs for f, runs in s["bad"] if f == first), 0)

    def _bump_bad(self, run: _Run, first: int, batch: list[int]) -> None:
        s = run.s
        bad = dict(s["bad"])
        bad[first] = bad.get(first, 0) + 1
        s["bad"] = sorted([f, n] for f, n in bad.items())[:50]
        if bad[first] == DELETION_BAD_RUNS:
            run.problems.append(
                f"{len(batch)} of the {self.kind.label}s of project {run.project_id} could not be checked "
                f"(iids from {first}): GitLab keeps failing")

    async def _d_batch(self, run: _Run, batch: list[int]) -> bool:
        """One batch. A 404 is a first one: it waits in ``confirm`` for step 4 of a run 15 minutes later.
        ``False``: the sweep ends for this run (``confirm`` or ``retry`` is full). A batch cut short (that, or a stop)
        leaves the cursor after its last item handled, so the next run goes on from there."""
        s, idx = run.s, run.index
        present = await self._present(run, batch)
        if present is None:
            self._bump_bad(run, batch[0], batch)
            return True
        self._seen(run, present)
        pending = {iid for iid, _ in s["confirm"]}
        handled: int | None = None          # the last iid of the batch that needs nothing more in this pass
        try:
            for iid in batch:
                if iid in present or iid in pending:
                    handled = iid
                    continue
                row = idx.row(iid)
                if row is None or self._held(run, row[2]):
                    handled = iid
                    continue
                if len(s["confirm"]) >= DELETION_CONFIRM_MAX:
                    run.confirm_full = True
                    return False
                if len(s["retry"]) >= DELETION_RETRY_MAX:
                    return False
                outcome = await self._get(run, iid)
                if outcome == "gone":
                    s["confirm"] = [*s["confirm"], [iid, self.clock.now_ms()]]   # the GET's time
                    run.first_404s += 1
                elif outcome == "there":
                    run.found += 1
                elif outcome == "retry" and iid not in s["retry"]:
                    s["retry"] = [*s["retry"], iid]
                handled = iid
        finally:
            # A batch cut short keeps what it did: slow lookups that fail would otherwise end every run inside the
            # same batch, and the items after it would never be checked.
            if handled is not None and handled != batch[-1]:
                s["dcur"] = handled
        return True

    async def _present(self, run: _Run, batch: list[int]) -> set[int] | None:
        """The iids of ``batch`` GitLab shows: GraphQL, else REST; ``None`` when neither answered."""
        c, s = self.c, run.s
        if s["gqf"] < 2:
            res = await self._call(run, c.data_source.work_item_rows, run.project_id, self.kind.gql, batch)
            if res.success:
                run.gql_ok += 1
                if run.on_rows is not None:
                    await run.on_rows(self.kind.label, res.data.rows)
                return {r.iid for r in res.data.rows}
            if res.status_code == _NOT_FOUND and self._gone(res):
                raise ProjectUnreadable
            run.gql_failed += 1
        res = await self._call(run, getattr(c.data_source, self.kind.list_method), project_id=run.project_id,
                               iids=batch, state="all", per_page=DELETION_BATCH)
        if res.success:
            run.rest_ok += 1
            return {int(i.iid) for i in res.data or []}
        if res.status_code == _NOT_FOUND and self._gone(res):
            raise ProjectUnreadable
        return None

    def _d_pass_complete(self, run: _Run) -> None:
        s = run.s
        s["dcur"], s["passes"], s["d_start"], s["d_wd"] = 0, s["passes"] + 1, run.now, 0
        if run.count_read and s["rss"]:
            s["gap"], s["susp"], s["rss"] = run.delta, 0, False
        s["bad"] = [[f, min(n, DELETION_BAD_RUNS - 1)] for f, n in s["bad"]]
        s["gqf"] = min(s["gqf"], 1)   # each pass tries GraphQL again: one failing run returns to REST, a success ends it

    # ------------------------------------------------------------------ step 6: R

    async def _r_phase(self, run: _Run) -> None:
        s = run.s
        if s["gqf"] >= 2 and s["rfb"] == 0:
            s["rfb"] = 1
        pages = 0
        passes = s["rpasses"]
        while pages < run.rw and run.calls < run.cap and s["rpasses"] == passes:
            if not await (self._r_rest_window(run) if s["rfb"] >= 1 else self._r_page(run)):
                return
            pages += 1
            await self._step_done(run)

    def _r_start_args(self, run: _Run) -> dict[str, Any]:
        s = run.s
        after = run.created_dt[0]
        if s["rafter"]:
            floor = _ms_to_dt(s["rafter"])
            after = floor if after is None else max(after, floor)
        return {"created_after": after, "created_before": run.created_dt[1],
                "updated_after": run.modified_dt[0], "updated_before": run.modified_dt[1]}

    async def _r_page(self, run: _Run) -> bool:
        """One keyset page. ``False``: R ends for this run."""
        c, s = self.c, run.s
        res = await self._call(run, c.data_source.work_item_page, run.project_id, self.kind.gql,
                               s["rcur"] or None, **self._r_start_args(run))
        if not res.success:
            if res.status_code == _NOT_FOUND and self._gone(res):
                raise ProjectUnreadable
            run.gql_failed += 1
            s["rfail"] += 1
            if s["rfail"] == 1:
                return False
            return await self._ladder(run)
        run.gql_ok += 1
        return await self._take_page(run, res.data, full=True)

    def _past_rpos(self, s: dict[str, Any], row: WorkItemRow) -> bool:
        """``rpos`` holds GraphQL times (whole seconds), as the rows do, so the two compare exactly."""
        at, iids = s["rpos"]
        return not (row.created_ms < at or (row.created_ms == at and row.iid in iids))

    async def _take_page(self, run: _Run, page: Any, *, full: bool) -> bool:  # noqa: ANN401
        """Ingest what a page shows and PipesHub lacks, then move the cursor. ``False``: R ends for this run."""
        s = run.s
        self._seen(run, {r.iid for r in page.rows})
        rows = [r for r in page.rows if self._past_rpos(s, r)]
        if full and run.on_rows is not None:
            await run.on_rows(self.kind.label, page.rows)
        missing = self._missing(run, rows)
        if missing:
            res = await self._call(run, getattr(self.c.data_source, self.kind.list_method), project_id=run.project_id,
                                   iids=missing, state="all", per_page=DELETION_BATCH,
                                   created_after=run.created_dt[0], created_before=run.created_dt[1],
                                   updated_after=run.modified_dt[0], updated_before=run.modified_dt[1])
            if not res.success or not await self._ingest(run, list(res.data or [])):
                return False
        if page.rows:
            last = page.rows[-1]
            same = [r.iid for r in page.rows if r.created_ms == last.created_ms]
            if s["rpos"][0] == last.created_ms:
                same = [*s["rpos"][1], *same]
            s["rpos"] = [last.created_ms, same[-DELETION_RPOS_MAX:]]
        s["rfail"] = 0
        if page.has_next and page.end_cursor:
            s["rcur"] = page.end_cursor
            return True
        self._r_pass_end(run)
        return True

    def _r_pass_end(self, run: _Run) -> None:
        s = run.s
        s.update(rcur="", rafter=0, rpos=[0, []], rfb=0, rfail=0, rss=True, r_start=run.now, r_wd=0)
        s["rpasses"] += 1

    def _missing(self, run: _Run, rows: list[Any]) -> list[int]:
        """The iids GitLab shows that PipesHub should store: not stored live, not put in the trash by a person,
        not shared, and inside the Created and Modified ranges (decided from the row, before any fetch)."""
        idx = run.index
        out: list[int] = []
        for r in rows:
            iid = r.iid
            if iid in idx.shared:
                continue
            flag = idx.flag(iid)
            if flag in (LIVE, TRASHED_BY_USER):
                continue
            if not can_be_in_range(r.created_ms, *run.created):
                continue
            if not can_be_in_range(r.updated_ms, *run.modified):
                continue
            out.append(iid)
        return out[:DELETION_BATCH]

    async def _r_rest_window(self, run: _Run) -> bool:
        """REST mode: the iids from ``rfb`` on, 100 at a time, up to the highest stored iid + 10,000."""
        c, s = self.c, run.s
        start = s["rfb"]
        if start > run.index.max_iid + DELETION_REST_WINDOW_SLACK:
            self._r_pass_end(run)
            return True
        window = list(range(start, start + DELETION_BATCH))
        res = await self._call(run, getattr(c.data_source, self.kind.list_method), project_id=run.project_id,
                               iids=window, state="all", per_page=DELETION_BATCH,
                               created_after=run.created_dt[0], created_before=run.created_dt[1],
                               updated_after=run.modified_dt[0], updated_before=run.modified_dt[1])
        if not res.success:
            if res.status_code == _NOT_FOUND and self._gone(res):
                raise ProjectUnreadable
            return False
        items = list(res.data or [])
        rows = [self._rest_row(i) for i in items]
        self._seen(run, {r.iid for r in rows})
        if run.on_rows is not None:
            await run.on_rows(self.kind.label, rows)
        keep = set(self._missing(run, rows))
        todo = [i for i in items if int(i.iid) in keep]
        if todo and not await self._ingest(run, todo):
            return False
        s["rfb"] = start + DELETION_BATCH
        return True

    @staticmethod
    def _rest_row(item: Any) -> WorkItemRow:  # noqa: ANN401
        from app.sources.external.gitlab.gitlab_data_source import WorkItemRow

        author = getattr(item, "author", None)
        return WorkItemRow(
            iid=int(item.iid), created_ms=_iso_ms(item.created_at) // 1000 * 1000,
            updated_ms=_iso_ms(item.updated_at) // 1000 * 1000, notes_count=int(getattr(item, "user_notes_count", 0) or 0),
            author_state=author.get("state") if isinstance(author, dict) else None,
        )

    # ------------------------------------------------------------------ the ladder over a poison page

    async def _ladder(self, run: _Run) -> bool:
        """A page that keeps failing: minimal fields; else find the last good node and step over the next one
        through REST, resuming after it. At most 22 calls. ``False``: R ends for this run."""
        c, s = self.c, run.s
        args = self._r_start_args(run)
        after = s["rcur"] or None
        res = await self._call(run, c.data_source.work_item_page, run.project_id, self.kind.gql, after,
                               first=DELETION_BATCH, minimal=True, **args)
        if res.success:
            return await self._take_page(run, res.data, full=False)
        last_good, failed = await self._find_last_good(run, after, args)
        if failed and await self._resume_after(run, last_good, args):
            return True
        if s["rfail"] >= 3:
            s["rfb"] = 1     # the second ladder in a row without a resume point: REST windows for the rest of the pass
        return False

    async def _find_last_good(self, run: _Run, after: str | None, args: dict[str, Any]) -> tuple[Any, bool]:
        """Walk from the failing place in pages of 10, then of 1, until one fails: the node before it is the last
        good one. ``False`` in the second place: the failure did not repeat."""
        c = self.c
        last: Any = None
        cursor = after
        for size in (10, 1):
            failed = False
            for _ in range(DELETION_LADDER_PAGES):
                res = await self._call(run, c.data_source.work_item_page, run.project_id, self.kind.gql, cursor,
                                       first=size, minimal=True, **args)
                if not res.success:
                    failed = True
                    break
                if res.data.rows:
                    last = res.data.rows[-1]
                    # A good page is taken like any R page, so items on it before the failing node are not skipped
                    if not await self._take_page(run, res.data, full=False):
                        return last, False
                cursor = res.data.end_cursor
                if not res.data.has_next:
                    return last, False
            if not failed:
                return last, False
        return last, True

    async def _resume_after(self, run: _Run, last_good: Any, args: dict[str, Any]) -> bool:  # noqa: ANN401
        c, s = self.c, run.s
        lo_args = dict(args)
        if last_good is not None:
            lo_args["created_after"] = _ms_to_dt(last_good.created_ms)
        elif s["rpos"][1]:
            lo_args["created_after"] = _ms_to_dt(s["rpos"][0])
        res = await self._call(run, getattr(c.data_source, self.kind.list_method), project_id=run.project_id,
                               state="all", order_by="created_at", sort="asc", per_page=DELETION_BATCH, **lo_args)
        if not res.success:
            return False
        stretch = list(res.data or [])
        anchor_iid = last_good.iid if last_good is not None else (s["rpos"][1][-1] if s["rpos"][1] else None)
        if anchor_iid is None:
            at = 0
        else:
            ids = [int(i.iid) for i in stretch]
            if anchor_iid not in ids:
                return False
            at = ids.index(anchor_iid) + 1
        if at >= len(stretch):
            return False
        poison = stretch[at]
        poison_ms = _iso_ms(poison.created_at)
        if len(stretch) >= DELETION_BATCH and _iso_ms(stretch[-1].created_at) == poison_ms:
            return False      # the rest of P's millisecond is out of reach of this stretch: REST mode instead
        rows = [self._rest_row(i) for i in stretch]
        self._seen(run, {r.iid for r in rows})
        keep = set(self._missing(run, rows))
        todo = [i for i in stretch if int(i.iid) in keep]
        if todo and not await self._ingest(run, todo):
            return False
        s["rafter"] = poison_ms + 1
        s["rcur"] = ""
        s["rpos"] = [poison_ms // 1000 * 1000, [int(poison.iid)]]
        s["rfail"] = 0
        s["rskips"] += 1
        if s["rskips"] == 1:
            run.problems.append(
                f"{self.kind.label} {int(poison.iid)} of project {run.project_id} could not be read by the deletion "
                f"check's scan and was read through the list instead")
        else:
            self.logger.warning("Deletion check of project %s stepped over %s %s", run.project_id, self.kind.label,
                                int(poison.iid))
        return True

    # ------------------------------------------------------------------ step 8: watchdog

    def _watchdog(self, run: _Run) -> None:
        s, now = run.s, run.now
        n = run.index.live_count
        ivl = s["ivl"] or _HOUR_MS
        batches = math.ceil(n / DELETION_BATCH)
        hours = min(24.0, ivl / _HOUR_MS)
        for direction, start_key, wd_key, low in (("deletions", "d_start", "d_wd", DELETION_WINDOWS_MIN[0]),
                                                  ("come-backs", "r_start", "r_wd", DELETION_WINDOWS_MIN[1])):
            per_run = _clamp(math.ceil(batches * hours / 24), low, DELETION_WINDOWS_MAX)
            planned = math.ceil(batches / per_run) if batches else 1
            limit_ms = max(DELETION_WATCHDOG_MIN_S * 1000, 3 * planned * ivl)
            if now - s[start_key] > limit_ms and (s[wd_key] == 0 or now - s[wd_key] >= DELETION_WATCHDOG_REPEAT_S * 1000):
                since = datetime.fromtimestamp(s[start_key] / 1000, tz=timezone.utc).date().isoformat()
                run.problems.append(
                    f"{self.kind.label}s of project {run.project_id}: the deletion check ({direction}) has not "
                    f"completed a pass since {since}")
                s[wd_key] = now



class DeletionChecks:
    """The checks a sync schedules after each project's listings and runs once after the project's last step, so a
    slow check never sits between two listings."""

    def __init__(self, connector: GitLabConnector) -> None:
        self.c = connector
        self._pending: dict[int, dict[str, tuple[DeletedWorkItems, dict[str, Any]]]] = {}

    def clear(self) -> None:
        """A new sync: a check an earlier sync queued and never ran (it was stopped) would use that sync's listing."""
        self._pending.clear()

    def schedule(self, checker: DeletedWorkItems, project_id: int, **args: Any) -> None:  # noqa: ANN401
        self._pending.setdefault(project_id, {})[checker.kind.label] = (checker, args)

    async def run(self, project_id: int) -> None:
        pending = self._pending.pop(project_id, {})
        for checker, args in pending.values():
            try:
                await checker.reconcile(project_id, **args)
            except Exception as e:
                from app.connectors.core.base.connector.failure_notices import (
                    ReconnectRequiredError,
                )

                if isinstance(e, ReconnectRequiredError):
                    raise
                log_skipped_part(
                    logging.getLogger(__name__), e, "Deletion check of %ss of project %s failed: %s", checker.kind.label, project_id, type(e).__name__)
                self.c.note_sync_problem(f"{checker.kind.label}s of project {project_id}: the deletion check failed")
