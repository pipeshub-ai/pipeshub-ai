"""The one writing path of a custom source: gather the facts, ask ``rules``, carry out what it answers.

Entries are written in groups, one graph transaction each. In a group: the ledger rows are claimed, the facts read
and, if anything is to be written, the source's counter is raised and everything is read again under the source's
lock, before the first write. So a delete mark, a switch, a moved parent or a revoked credential is either seen, or
waits for this commit and then finds what was written. No ledger row is claimed after the counter. A group of which
every entry is unchanged only marks its rows and leaves the source alone.

This module holds no rule about versions, access or deletes.
"""

import asyncio
import copy
import itertools
import logging
import random
import time
from collections import Counter, deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol

from app import edition_services
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.indexing_off_deindex import DeindexScope
from app.connectors.core.base.data_store.graph_data_store import (
    GraphTransactionStore,
    retried_work,
)
from app.connectors.sources.custom_source import attributes as schema_values
from app.connectors.sources.custom_source import (
    busy,
    graph_writes,
    old_text,
    people,
    rules,
    watch,
)
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    AccessWrite,
    Body,
    Change,
    Content,
    Decision,
    DeleteTarget,
    Entity,
    Facts,
    Grant,
    IngestContext,
    LedgerRow,
    Outcome,
    Problem,
    SourceState,
    Warn,
    Writes,
    lower_address,
)
from app.core.org_context import spawn_in_request
from app.models.entities import (
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.modules.indexing.replaced_content import (
    replaced_revision,
    without_a_copy,
    without_derived,
)
from app.services.graph_db.common.record_visibility import HAS_INDEXED_COPY
from app.services.graph_db.ingest_rows import (
    DetailsRow,
    IngestRows,
    RowKey,
    SessionRow,
    ingest_rows_for,
)
from app.services.graph_db.push_rows import WaitingRow
from app.services.messaging.config import Topic
from app.services.messaging.record_titles import DELETE as TITLE_DELETE
from app.services.messaging.record_titles import EVENT_TYPE as TITLE_EVENT
from app.services.messaging.record_titles import UPSERT as TITLE_UPSERT
from app.services.messaging.record_titles import (
    build_record_title_message,
    clean_record_title,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

logger = logging.getLogger(__name__)

GROUP_ENTRIES = 25
GROUP_GRANTS = 5_000
RETRY_SECONDS = 60.0
# Above this many open cascade deletes, every addition waits.
MAX_OPEN_DELETES = 100
_PG_CONNECTIONS = 4
_CHAIN = 64
_PAGE = 500
_BAD_IDS = 20  # ids that cannot be stored, named on a held full sync
MAX_CASCADE = 500  # the most entries under one that a delete takes with it; more is a job
_BROKER_SECONDS = 2.0  # the longest a push waits for the broker to take what is owed
_BROKER_PAUSE = 30.0  # after a failure, before the next try
# The longest a push waits after each commit for the caches, the broker and its pacing together. It holds no turn then.
_AFTER_SECONDS = 10.0
_CACHE_SECONDS = 3.0  # of those, for dropping cached access: the push goes on, and waits for the rest before its answer
# The longest it waits for that rest. The saved lists get a full try in it (8 seconds); counters on a Redis that does not
# answer are tried for 40, which no answer can wait for.
_DROP_SECONDS = 10.0
_ANSWER_SECONDS = 11.0  # a push is answered this long after its ``deadline``, the last moment at which a group begins
_GROUPS = CollectionNames.GROUPS.value
_RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
_DETAIL_FIELDS = ("type", "people", "links", "fields")

Entry = Change | AccessChange | DeleteTarget
Guard = Callable[[GraphTransactionStore, SourceState], Awaitable[None]]


class RequestRefused(RuntimeError):
    """Nothing of the request may be written. ``code`` is a code of a whole request; ``message`` replaces its text."""

    log_error_class = "conflict"  # an answer to the client, not a fault of ours

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Stored:
    """A body as ``content`` stored it, not yet part of anything."""

    upload_id: str
    document_id: str
    size: int
    sha256: str
    name: str
    mime_type: str


class ContentStore(Protocol):
    async def store_inline(self, ctx: IngestContext, owner_id: str, body: Body) -> Stored:
        """Store the text or blocks of the item whose ledger id is ``owner_id``, as ``ready``."""
        ...

    async def read_ref(self, ctx: IngestContext, owner_id: str, ref: str) -> Stored:
        """The checked file behind a ``contentRef``; raises ``RequestRefused`` when it is not this item's."""
        ...

    async def keep(
        self, tx: GraphTransactionStore, org_id: str, connector_id: str, upload_id: str, document_id: str,
    ) -> None:
        """``ready`` to ``kept``; a file already kept with that document stays. Raises when it is neither."""
        ...

    async def release(self, tx: GraphTransactionStore, org_id: str, connector_id: str, document_id: str) -> None:
        """The upload behind ``document_id`` goes to ``removing``."""
        ...


@dataclass(frozen=True)
class WrittenOutcome(Outcome):
    # Addresses this entry's write overwrote on its edges: they wait now.
    replaced: tuple[str, ...] = ()


# ---------------------------------------------------------------- turns


@dataclass(eq=False)
class _Waiter:
    rank: tuple[bool, bool, int]
    source: str
    background: bool
    granted: asyncio.Future


class Turns:
    """Who may write to the database next, in this process.

    One writing transaction per source, taken before a connection. With ``connections``, that many for all sources,
    of which background work holds at most ``background`` while a push waits. Removals go first.
    """

    def __init__(
        self,
        connections: int | None = None,
        *,
        background: int = 2,
        backlog: Callable[[], Awaitable[int]] | None = None,
        backlog_limit: int = 100_000,
        backlog_seconds: float = 60.0,
        pause_seconds: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._connections, self._background = connections, background
        self._backlog, self._limit = backlog, backlog_limit
        self._window, self._pause = backlog_seconds, pause_seconds
        self._clock, self._sleep = clock, sleep
        self._busy: set[str] = set()
        self._background_used = 0
        self._waiting: list[_Waiter] = []
        self._order = itertools.count()
        self._samples: deque[tuple[float, int]] = deque()

    @asynccontextmanager
    async def take(
        self, source: str, *, background: bool = False, removal: bool = False,
    ) -> AsyncIterator[Callable[[], None]]:
        """Gives what returns the turn before the end of the block."""
        waiter = _Waiter(
            (not removal, background, next(self._order)), source, background,
            asyncio.get_running_loop().create_future(),
        )
        returned = False

        def give_back() -> None:
            nonlocal returned
            if returned:
                return
            returned = True
            if waiter in self._waiting:  # given up before its turn
                self._waiting.remove(waiter)
            else:
                self._busy.discard(source)
                self._background_used -= waiter.background
            self._grant()

        self._waiting.append(waiter)
        self._grant()
        try:
            await waiter.granted
            yield give_back
        finally:
            give_back()

    def _grant(self) -> None:
        for waiter in sorted(self._waiting, key=lambda w: w.rank):
            if self._connections is not None and len(self._busy) >= self._connections:
                return
            if waiter.source in self._busy or waiter.granted.done():
                continue
            if (
                waiter.background and self._connections is not None
                and self._background_used >= self._background
                and any(not w.background for w in self._waiting)
            ):
                continue
            self._busy.add(waiter.source)
            self._background_used += waiter.background
            self._waiting.remove(waiter)
            waiter.granted.set_result(None)

    async def before_content(self) -> None:
        """Wait a little before new content while the change log is long and has grown for a minute.
        Removals never ask."""
        if self._backlog is None:
            return
        now, length = self._clock(), await self._backlog()
        self._samples.append((now, length))
        # The first sample stays the newest one that is a whole window old.
        while len(self._samples) > 1 and self._samples[1][0] <= now - self._window:
            self._samples.popleft()
        then, before = self._samples[0]
        if length > self._limit and now - then >= self._window and length > before:
            await self._sleep(self._pause)


_OWED = "owedEvents"
_TURNS: dict[bool, Turns] = {}


def _process_turns(provider: object) -> Turns:
    postgres = type(provider).__name__ == "PostgresGraphProvider"
    if postgres not in _TURNS:
        _TURNS[postgres] = Turns(_PG_CONNECTIONS if postgres else None)
    return _TURNS[postgres]


async def _to_the_end(work: Coroutine) -> dict:
    """``work`` runs to its end also when the caller is cancelled, which then learns of the cancel afterwards: a
    commit is never cut off from its cache drop and events."""
    task = spawn_in_request(work, name="custom-source-commit")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("a custom source write failed after its request was cancelled (%s)", type(error).__name__)
        raise


# ---------------------------------------------------------------- one request


@dataclass
class _Request:
    """What the groups of one request know of each other."""

    # Access that reaches further than one item changed: a text replaced after that is new to somebody.
    widened: bool = False
    late: set[str] = field(default_factory=set)  # what a group waited for in vain: the later ones do not wait again
    answer_by: float | None = None  # of ``time.monotonic``
    dropping: set[asyncio.Task] = field(default_factory=set)  # cached access still being dropped


class _After:
    """What is left of the time a push may wait for what follows one of its commits."""

    def __init__(self, request: _Request) -> None:
        self._request, self._late, self._begun = request, request.late, time.monotonic()
        self._until = self._begun + _AFTER_SECONDS
        if request.answer_by is not None:
            self._until = min(self._until, request.answer_by)

    def _left(self, until: float) -> float:
        return max(0.0, until - time.monotonic())

    async def dropped(self, drop: Coroutine) -> bool:
        """Whether ``drop`` ended in time. It is not cut off: what is cached of access has to go, so the push waits for it
        again before it is answered. What fails in there is tried again until the entries expire."""
        task = spawn_in_request(drop, name="custom-source-drop-access")
        _DROPPING.add(task)
        task.add_done_callback(_DROPPING.discard)
        seconds = 0.0 if "cache" in self._late else self._left(min(self._until, self._begun + _CACHE_SECONDS))
        done, _ = await asyncio.wait([task], timeout=seconds)
        if done:
            task.result()
        else:
            self._late.add("cache")
            self._request.dropping.add(task)
        return bool(done)

    async def sent(self, what: str, send: Callable[[], Awaitable[object]]) -> bool:
        """Whether ``send`` ended in time; it is cut off when it did not, and ``what`` is not tried again for this push."""
        seconds = 0.0 if what in self._late else self._left(self._until)
        if not seconds:
            return False
        try:
            async with asyncio.timeout(seconds) as limit:
                await send()
        except TimeoutError:
            if not limit.expired():
                raise
            self._late.add(what)
            return False
        return True


_DROPPING: set[asyncio.Task] = set()  # kept here so that they are not collected while they run


@dataclass
class _Work:
    index: int
    entry: Entry
    request: _Request = field(default_factory=lambda: _Request())
    # Why it was given up: the error's name, and whether to send it again is all it takes (a row another write held).
    fault: tuple[str, bool] | None = None

    @property
    def entity(self) -> Entity:
        return self.entry.entity

    @property
    def external_id(self) -> str:
        return self.entry.external_id

    @property
    def change(self) -> Change | None:
        return self.entry if isinstance(self.entry, Change) else None

    def grants(self) -> tuple[Grant, ...]:
        """Every grant the entry would store, to look up."""
        entry = self.entry
        if isinstance(entry, AccessChange):
            return entry.add
        if isinstance(entry, Change) and entry.access not in (UNSET, None):
            return entry.access.grants
        return ()

    def size(self) -> int:
        entry = self.entry
        return len(self.grants()) + (len(entry.remove) if isinstance(entry, AccessChange) else 0)

    @property
    def may_add(self) -> bool:
        """Whether the entry could let somebody in."""
        entry = self.entry
        if isinstance(entry, AccessChange):
            return bool(entry.add)
        return isinstance(entry, Change) and entry.mode == "apply" and entry.access not in (UNSET, None)

    @property
    def removal(self) -> bool:
        entry = self.entry
        if isinstance(entry, DeleteTarget):
            return True
        if isinstance(entry, AccessChange):
            return bool(entry.remove) and not entry.add
        return entry.mode == "remove_only"

    def refused(self, code: str, *, retryable: bool = False, message: str | None = None) -> WrittenOutcome:
        details = {"message": message} if message else {}
        return WrittenOutcome(self.index, self.entity, self.external_id, error=Problem(code, retryable, details))


def _may_relink(work: _Work, row: LedgerRow | None) -> bool:
    """Whether the entry may follow its place again, which a push without ``access`` does as well."""
    return work.change is not None and row is not None and row.access_state == "unresolved"


class _Narrowed:
    narrowed = False
    after: _After | None = None


@dataclass(frozen=True)
class _OpenDeletes:
    """The source's cascade deletes under way: their roots and everything above those, or too many to tell."""

    roots: frozenset[str] = frozenset()
    above: frozenset[str] = frozenset()
    any_open: bool = False
    too_many: bool = False


#: The entry it is kept with, the key it is sent under, the message.
_Owed = tuple[str, str, dict]


@dataclass
class _Tell:
    """What the other services are told once the transaction has committed, as for any connector's records."""

    events: list[tuple[Record, str]] = field(default_factory=list)
    deleted: list[dict] = field(default_factory=list)  # ``deleteRecord`` payloads, as the delete answered them
    owed: list[_Owed] = field(default_factory=list)  # what could not join the transaction and is not yet sent
    gone: list[str] = field(default_factory=list)
    gone_groups: list[str] = field(default_factory=list)  # ids of removed containers
    titled: dict[str, Record] = field(default_factory=dict)
    moved: dict[str, str] = field(default_factory=dict)  # items now in another container: id to virtual record id
    opened: bool = False  # access or place of a stored entry was written: somebody may read more now
    paused: bool = False  # the source takes only removals: nobody is opened for what its entries name
    # Items whose text was taken out: the consumer removes what was indexed, unless another record still names it.
    deindex: DeindexScope = field(default_factory=lambda: DeindexScope(dry_run=False, eligible=set()))


@dataclass
class _Group:
    """What one transaction holds. Thrown away when it is run again."""

    ctx: IngestContext
    tx: GraphTransactionStore
    source: SourceState
    rows: dict[str, LedgerRow]
    fresh: set[str]
    holders: dict[str, people.Holder]
    uploads: dict[str, Stored | Problem]
    deltas: Counter
    tell: _Tell
    narrowed: bool = False
    session: SessionRow | None = None
    # See ``_Request``; and the items whose earlier copy this transaction left readable.
    widened: bool = False
    replaced: set[str] = field(default_factory=set)
    # Items whose text went with this write: what was read out of it goes at the end.
    reread: set[str] = field(default_factory=set)
    # Read only after the source is locked, and only for a group that may add readers.
    deletes: _OpenDeletes = _OpenDeletes()

    def id(self, entity: Entity, external_id: str) -> str:
        return rules.internal_id(self.ctx.org_id, self.ctx.connector_id, entity, external_id)

    def node(self, entity: Entity, node_id: str) -> graph_writes.Node:
        return graph_writes.Node(self.ctx.org_id, self.ctx.connector_id, entity, node_id)


class _TreeChanged(Exception):
    """Something was added under an entry being deleted before its source was held: run the group again."""


class _TextReplaced(Exception):
    """The text sent was the stored one when it was compared, so it was not stored again; another push replaced it before
    the row was locked: store it, and run the group again."""


class _GuardRefused(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        # A guard's own expected stop keeps its class in the rollback's log line.
        self.log_error_class = getattr(error, "log_error_class", None)


def _cascades(work: _Work) -> bool:
    return isinstance(work.entry, DeleteTarget) and work.entry.cascade


def _by_topic(owed: list[_Owed]) -> dict[str, list[_Owed]]:
    out: dict[str, list[_Owed]] = {}
    for one in owed:
        title = one[2]["eventType"] == TITLE_EVENT
        out.setdefault(Topic.RECORD_TITLE_EVENTS.value if title else "record-events", []).append(one)
    return out


def _told(message: dict) -> tuple:
    """An owed event without the stamps a producer may add to it."""
    return message["eventType"], message["timestamp"], message["payload"]


def _place(row: LedgerRow) -> tuple[str | None, str | None]:
    """The pending pair of a move under way, else the current one."""
    if row.pending_container is not None or row.pending_parent is not None:
        return row.pending_container, row.pending_parent
    return row.container, row.parent


def _epoch_ms(value: str | None) -> int | None:
    return None if value is None else int(datetime.fromisoformat(value).timestamp() * 1000)


def _counted(row: LedgerRow) -> str | None:
    """The total of the source this row is part of."""
    if row.state == "live":
        return f"{row.entity}s"
    return "undefined" if row.state == "undefined" else None


def _fresh(row: LedgerRow) -> bool:
    """Just inserted by the claim: every saved row has one of these."""
    return row.state == "undefined" and row.version is None and row.expires_at is None and row.session is None


def _wants_write(writes: Writes | None) -> bool:
    return writes is not None and bool(
        writes.content or writes.body or writes.access or writes.remove or writes.cut_children or writes.needs_job
    )


async def _own_app(tx: GraphTransactionStore, ctx: IngestContext) -> dict | None:
    """The source's own document, and only if it is the caller's organization's."""
    apps = await tx.get_nodes_by_field_in(
        CollectionNames.APPS.value, "_key", [ctx.connector_id], None, raise_on_error=True
    )
    return next((a for a in apps or [] if a.get("orgId") == ctx.org_id), None)


def _source_state(app: dict) -> SourceState:
    """The source as read without its lock: enough to see that a group writes nothing."""
    return SourceState(
        status=app.get("status") or "",
        mode=app.get("ingestMode") or "",
        paused=app.get("isActive") is False,
        org_grants=bool(app.get("orgGrantsAllowed")),
        credentials=tuple(app.get("ingestCredentials") or ()),
        removing_lists=app.get("removingLists") or 0,
        removals_left=app.get("removalsLeft") or 0,
        round=app.get("ingestRound") or 0,
        restore_id=app.get("restoreId"),
    )


def check_source(ctx: IngestContext, source: SourceState | None) -> SourceState:
    if source is None or source.mode != "push":
        raise RequestRefused("not_found")
    if source.status == "DELETING":
        raise RequestRefused("source_deleting")
    if ctx.client_id not in source.credentials:
        raise RequestRefused("not_authenticated")
    return source


# content.py still imports the old name.
_check_source = check_source


class Writer:
    def __init__(
        self,
        processor: DataSourceEntitiesProcessor,
        content: ContentStore,
        drop_access: Callable[[str, str], Awaitable[None]],
        ask: people.Ask,
        *,
        open_people: Callable[[str, Sequence[str]], object] | None = None,
        turns: Turns | None = None,
        retry_seconds: float = RETRY_SECONDS,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        """``drop_access(org_id, connector_id)`` drops the cached access of the source. ``ask`` says who
        has each address (``push_addresses.asker``). ``open_people(org_id, account_ids)`` starts the opening of
        accounts that were granted something and that nobody has opened yet (``doors.open_soon``), and returns at once."""
        self._processor = processor
        self._store = processor.data_store_provider
        self._provider = self._store.graph_provider
        self._rows: IngestRows = ingest_rows_for(self._provider)
        self._content = content
        self._drop = drop_access
        self._ask = ask
        self._open_people = open_people
        self._turns = turns or _process_turns(self._provider)
        self._retry_seconds = retry_seconds
        self._now = now_ms
        self._telling: Counter[str] = Counter()  # entries whose owed messages this process is sending now
        self._broker_after = 0.0  # ``time.monotonic`` before which nothing owed is sent

    # -- requests ------------------------------------------------------------------------------------------------

    async def apply(
        self, ctx: IngestContext, changes: Sequence[Change], guard: Guard | None = None, *,
        deadline: float | None = None, background: bool = False,
    ) -> list[Outcome]:
        """One outcome per change, in the order sent. ``deadline`` is of ``time.monotonic``."""
        return await self._request(ctx, changes, guard, deadline=deadline, background=background)

    async def change_access(
        self, ctx: IngestContext, changes: Sequence[AccessChange], guard: Guard | None = None, *,
        deadline: float | None = None, background: bool = False,
    ) -> list[Outcome]:
        return await self._request(ctx, changes, guard, deadline=deadline, background=background)

    async def delete(
        self, ctx: IngestContext, targets: Sequence[DeleteTarget], guard: Guard | None = None, *,
        deadline: float | None = None, background: bool = False,
    ) -> list[Outcome]:
        return await self._request(ctx, targets, guard, deadline=deadline, background=background)

    @asynccontextmanager
    async def dropping_access(self, ctx: IngestContext) -> AsyncIterator[_Narrowed]:
        """Set ``narrowed`` inside; the source's cached access is then dropped on the way out."""
        state = _Narrowed()
        try:
            yield state
        finally:
            if state.narrowed:
                await self._drop_quietly(ctx, state.after)

    async def _drop_quietly(self, ctx: IngestContext, after: _After | None = None) -> None:
        """What narrowed is committed: a cache that cannot be dropped expires by itself, the write did not fail."""
        try:
            await (after or _After(_Request())).dropped(self._drop(ctx.org_id, ctx.connector_id))
        except Exception as error:
            logger.error(
                "custom source %s: cached access was not dropped (%s)", ctx.connector_id, type(error).__name__
            )

    async def _request(
        self, ctx: IngestContext, entries: Sequence[Entry], guard: Guard | None, *,
        deadline: float | None, background: bool,
    ) -> list[Outcome]:
        if not (ctx.org_id and ctx.connector_id and ctx.client_id):
            raise ValueError("a write needs an org, a source and a credential")
        try:
            # A few at a time: a broker that is down must not hold every write back for long.
            await self.send_unsent(ctx.org_id, ctx.connector_id, limit=10)
        except Exception as error:
            logger.warning("custom source %s: unsent events were not retried (%s)", ctx.connector_id, type(error).__name__)
        request = _Request(answer_by=None if deadline is None else deadline + _ANSWER_SECONDS)
        work = [_Work(i, e, request) for i, e in enumerate(entries)]
        seen = Counter((w.entity, w.external_id) for w in work)
        out: dict[int, Outcome] = {
            w.index: w.refused("duplicate_id") for w in work if seen[(w.entity, w.external_id)] > 1
        }
        committed = False
        try:
            for group in _groups(_parents_first([w for w in work if w.index not in out])):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                tries = busy.Tries()
                out.update(await self._write(ctx, group, guard, deadline=deadline, background=background, tries=tries))
                committed = True
                if tries.over:
                    break  # the source is still held: the other groups would wait as long, one after another
        except (RequestRefused, _GuardRefused) as refused:
            # Groups already committed are answered; the rest were not written.
            if not committed:
                raise (refused.error if isinstance(refused, _GuardRefused) else refused) from None
        finally:
            self._log_unwritten(ctx, work)
        await self._dropped(ctx, request)
        for entry in work:
            out.setdefault(entry.index, entry.refused("not_processed", retryable=True))
        return [out[w.index] for w in work]

    async def _dropped(self, ctx: IngestContext, request: _Request) -> None:
        """Nobody is told that access is gone while what is cached of it is still being dropped, as long as time allows.
        The write stands whatever becomes of that, so nothing here fails it."""
        if not request.dropping:
            return
        seconds = _DROP_SECONDS
        if request.answer_by is not None:
            seconds = max(0.0, min(seconds, request.answer_by - time.monotonic()))
        done, late = await asyncio.wait(request.dropping, timeout=seconds)
        for task in done:
            # Cancelled: the service stops.
            error = asyncio.CancelledError() if task.cancelled() else task.exception()
            if error is not None:
                logger.error("custom source %s: cached access was not dropped (%s)", ctx.connector_id, type(error).__name__)
        if late:
            logger.error("custom source %s: answered while cached access is still being dropped", ctx.connector_id)

    def _log_unwritten(self, ctx: IngestContext, work: list[_Work]) -> None:
        """One line for the request. A busy row is no fault: the client repeats those entries."""
        faults = [w.fault for w in work if w.fault]
        if not faults:
            return
        logger.log(
            logging.WARNING if all(busy_row for _, busy_row in faults) else logging.ERROR,
            "custom source %s: %d entries were not written (%s)", ctx.connector_id, len(faults),
            ", ".join(f"{name}: {n}" for name, n in sorted(Counter(name for name, _ in faults).items())),
        )

    # -- full sync -----------------------------------------------------------------------------------------------

    @property
    def rows(self) -> IngestRows:
        return self._rows

    def writing(self) -> AbstractAsyncContextManager:
        return self._processor.write_transaction()

    async def _named_session(self, tx: object, ctx: IngestContext, named: set[str]) -> SessionRow:
        """The open session every named push belongs to, renewed. Unknown, another source's and closed are one answer."""
        session = await self._rows.lock_session(tx.txn, ctx.org_id, ctx.connector_id)
        now = self._now()
        if session is None or named != {session.session_id} or (session.expires_at or 0) <= now:
            raise RequestRefused("session_closed")
        session = replace(session, expires_at=now + rules.SESSION_IDLE_MS)
        await self._rows.save_session(tx.txn, ctx.org_id, session)
        return session

    async def seen_in_session(
        self, ctx: IngestContext, session_id: str, keys: Sequence[tuple[str, str]], bad_ids: Sequence[str] = (),
    ) -> None:
        """Entries the client sent and that were not saved are still marked as sent, so a full sync does not take them.
        ``bad_ids`` are ids that cannot be stored, kept so a held full sync can name them."""
        with retried_work():
            async with self.writing() as tx:
                found = await self._claim_keys(tx, ctx, keys)
                new = sum(map(_fresh, found))
                session = await self._named_session(tx, ctx, {session_id})
                source = check_source(ctx, await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {}))
                if found:
                    # A new row has the life of any undefined one, so the clean-up takes it and its count again.
                    until = self._now() + rules.UNDEFINED_MS
                    await tx.save_ingest_rows(ctx.org_id, [
                        replace(
                            row, round=source.round, session=session_id,
                            expires_at=until if _fresh(row) else row.expires_at,
                        )
                        for row in found
                    ])
                if new:
                    await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {"undefined": new})
                if bad_ids:
                    kept = list(dict.fromkeys([*session.counts.get("badIds", ()), *bad_ids]))[:_BAD_IDS]
                    await self._rows.save_session(
                        tx.txn, ctx.org_id, replace(session, counts={**session.counts, "badIds": kept})
                    )

    async def with_access(self, ctx: IngestContext, rows: Sequence[LedgerRow]) -> set[str]:
        """Which of these groups and containers have something stored that gives access."""
        found: set[str] = set()
        async with self.writing() as tx:
            waiting = await tx.push_rows().read_waiting(tx.txn, ctx.org_id, ctx.connector_id, [r.id for r in rows])
            found |= {w.entry_id for w in waiting}
            for row in rows:
                node = graph_writes.Node(ctx.org_id, ctx.connector_id, row.entity, row.id)
                if await graph_writes.stored_grants(tx, node) or (
                    row.entity == "container" and await tx.get_edges_from_node(
                        f"{node.collection}/{row.id}", CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True
                    )
                ):
                    found.add(row.id)
        return found

    async def not_removed(self, ctx: IngestContext, keys: Sequence[tuple[str, str]], round_: int) -> None:
        """What a full sync left in place is shown among the problems."""
        with retried_work():
            async with self.writing() as tx:
                found = await self._claim_keys(tx, ctx, keys)
                await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {})
                if left := [replace(r, problem=rules.NOT_REMOVED) for r in found if r.state == "live" and r.round < round_]:
                    await tx.save_ingest_rows(ctx.org_id, left)

    async def _claim_keys(self, tx: object, ctx: IngestContext, keys: Sequence[tuple[str, str]]) -> list[LedgerRow]:
        wanted = [
            RowKey(rules.internal_id(ctx.org_id, ctx.connector_id, entity, external), entity, external)
            for entity, external in dict.fromkeys(keys)
        ]
        if not wanted:
            return []
        return list((await tx.lock_ingest_rows(ctx.org_id, ctx.connector_id, wanted)).values())

    # -- one group -----------------------------------------------------------------------------------------------

    async def _write(
        self, ctx: IngestContext, group: list[_Work], guard: Guard | None, *,
        deadline: float | None, background: bool, tries: busy.Tries | None = None,
    ) -> dict[int, Outcome]:
        removal = all(w.removal for w in group)
        end = time.monotonic() + self._retry_seconds
        if deadline is not None:
            end = min(end, deadline)
        uploads: dict[str, Stored | Problem] = {}
        # ArangoDB: a lock one attempt lost is taken first by the next one.
        with retried_work():
            return await self._attempts(
                ctx, group, guard, deadline=deadline, background=background, removal=removal, end=end, uploads=uploads,
                tries=tries or busy.Tries(),
            )

    async def _attempts(
        self, ctx: IngestContext, group: list[_Work], guard: Guard | None, *, deadline: float | None,
        background: bool, removal: bool, end: float, uploads: dict[str, Stored | Problem], tries: busy.Tries,
    ) -> dict[int, Outcome]:
        attempt, crowded = 0, False
        while True:
            tries.begin()
            try:
                if crowded:
                    await old_text.drain(self._store, ctx.org_id, ctx.connector_id, until=end, begins=tries.begin)
                    crowded = False
                    tries.begin()
                granted = {lower_address(g.email) for w in group for g in w.grants() if g.type == "user"}
                removed = {
                    lower_address(g.email) for w in group if isinstance(w.entry, AccessChange)
                    for g in w.entry.remove if g.type == "user"
                } - granted
                holders = await people.resolve(self._store, ctx.org_id, [*granted, *removed], self._ask)
                # Looked up only to find whose grant goes: no person is made for an address being removed.
                holders.update({a: people.Holder() for a in removed if holders[a].kind == "pen"})
                if not removal:
                    await self._turns.before_content()
                    await self._store_content(ctx, group, uploads)
                async with self._turns.take(ctx.connector_id, background=background, removal=removal) as give_back:
                    if deadline is not None and time.monotonic() >= deadline:
                        return {w.index: w.refused("not_processed", retryable=True) for w in group}
                    tries.begin()  # neither the texts stored nor the turn waited for was a refused write
                    return await _to_the_end(self._commit(ctx, group, guard, holders, uploads, give_back))
            except (RequestRefused, _GuardRefused):
                raise
            except Exception as error:
                too_many = isinstance(error, old_text.TooManyOldTexts)
                crowded = crowded or too_many
                if too_many or self._again(error):
                    attempt += 1
                    # Nobody waits for the clean-up's own writes (no deadline): those keep trying until ``end``. Too many old
                    # texts are no refusal: the next try hides them first, or the same push would end here every time.
                    if time.monotonic() < end and (deadline is None or too_many or tries.again()):
                        watch.retried()
                        await asyncio.sleep(random.uniform(0, min(0.02 * 2 ** min(attempt, 6), 1.0)))
                        continue
                elif len(group) > 1:
                    # One entry's fault must not keep the other ones out.
                    outcomes = {}
                    for entry in group:
                        if deadline is not None and time.monotonic() >= deadline:
                            outcomes[entry.index] = entry.refused("not_processed", retryable=True)
                            continue
                        try:
                            outcomes.update(
                                await self._write(ctx, [entry], guard, deadline=deadline, background=background)
                            )
                        except (RequestRefused, _GuardRefused):
                            if not outcomes:
                                raise
                            # What the entries before this one saved is still answered.
                            for rest in group:
                                outcomes.setdefault(rest.index, rest.refused("not_processed", retryable=True))
                            break
                    return outcomes
                for entry in group:
                    entry.fault = type(error).__name__, too_many or self._provider.is_write_conflict(error)
                return {w.index: w.refused("not_processed", retryable=True) for w in group}

    async def _commit(
        self, ctx: IngestContext, group: list[_Work], guard: Guard | None,
        holders: dict[str, people.Holder], uploads: dict[str, Stored | Problem],
        give_back: Callable[[], None],
    ) -> dict[int, Outcome]:
        """One transaction, and what follows from its commit. The turn is given back in between: caches and the broker may
        be slow, and a removal, or another source, must not wait for them."""
        request = group[0].request
        try:
            async with self.dropping_access(ctx) as access:
                try:
                    with watch.timed_commit():
                        outcomes, tell, access.narrowed = await self._transaction(ctx, group, guard, holders, uploads)
                finally:
                    give_back()
                access.after = after = _After(request)
        except Exception as error:
            # It may be committed: the next try would answer "unchanged", and nothing would be dropped.
            if getattr(error, "commit_outcome_unknown", False):
                await self._drop_quietly(ctx, _After(request))
            raise
        # A process that dies here leaves new content NOT_STARTED, which the stranded-record sweep sends again, and the
        # rest owed on the entries' rows.
        await self._tell(ctx.org_id, ctx.connector_id, tell, holders, after)
        return outcomes

    @property
    def content(self) -> ContentStore:
        return self._content

    def _processor_of(self, org_id: str) -> DataSourceEntitiesProcessor:
        """The processor bound to one organization: what it publishes then names it."""
        processor = copy.copy(self._processor)
        # Past any setter: one may hand the organization on to objects the copy shares with the original.
        object.__setattr__(processor, "org_id", org_id)
        return processor

    async def _tell(
        self, org_id: str, connector_id: str, tell: _Tell, holders: Mapping[str, people.Holder],
        after: _After | None = None,
    ) -> None:
        """What follows a commit. Each step on its own, and none raises: the write stands, and the next try would find
        everything "unchanged" and tell nobody. What is owed stays on the rows until it is sent. All of
        it together takes at most what ``after`` has left: access goes first, new content last. What of that was not sent
        stays NOT_STARTED for the sweep. No turn orders the messages of two pushes: whoever gets one reads the item as it
        is stored by then."""
        processor, after = self._processor_of(org_id), after or _After(_Request())

        async def access_changed() -> None:
            await after.dropped(processor._access_changed([connector_id]))

        async def owed() -> None:
            # Cut off, also in the write that forgets what was sent: it is still owed, and sent again.
            if not await after.sent("owed", lambda: self._send_owed(org_id, connector_id, tell.owed)):
                logger.warning("custom source %s: what is owed is sent later, the broker takes too long", connector_id)

        async def new_content() -> None:
            if not await after.sent("content", lambda: processor.publish_record_events(tell.events)):
                logger.warning("custom source %s: %d new texts are left to the sweep for stranded records, the broker takes too long",
                               connector_id, len(tell.events))

        async def open_people() -> None:
            # Whoever is still closed, because what opens people at a source's creation was cut short, reads this soon too.
            closed = {h.answer.account_id for h in holders.values() if not h.is_open}
            if closed and self._open_people is not None and not tell.paused:
                self._open_people(org_id, sorted(closed))

        steps: list[tuple[bool, str, Callable[[], Awaitable[object]]]] = [
            (bool(tell.moved) or tell.opened, "a change of access", access_changed),
            (bool(tell.owed), "what is owed", owed),
            (True, "people to open", open_people),
            (bool(tell.events), "new content", new_content),
        ]
        for due, what, step in steps:
            if not due:
                continue
            try:
                await step()
            except Exception as error:
                # What is owed is stored until it is told: a row held by another write only means that it is told again.
                again = what == "what is owed" and self._provider.is_write_conflict(error)
                logger.log(logging.WARNING if again else logging.ERROR, "custom source %s: %s %s (%s)", connector_id, what,
                           "will be told again" if again else "was not announced after a write", type(error).__name__)

    def _announced(self, state: _Group, processor: DataSourceEntitiesProcessor) -> list[_Owed]:
        """Everything the group's write has to tell, apart from new content. The receivers read the graph again, so one
        sent late or twice does no harm."""
        org, source_id, tell = state.ctx.org_id, state.ctx.connector_id, state.tell
        now = get_epoch_timestamp_in_ms()

        def title(node_id: str, name: str | None, group_id: str | None, event: str, *, group: bool = False) -> _Owed:
            return node_id, node_id, build_record_title_message(
                org_id=org, record_id=node_id, record_name=name, connector_id=source_id, record_group_id=group_id,
                event_type=event, timestamp=now, group=group,
            )

        return [
            *((key, key, message) for key, message in processor._delete_messages({"payloads": tell.deleted})),
            *((key, key, message) for key, message in tell.deindex.events),
            *((node_id, vrid, {
                "eventType": EventTypes.SYNC_VECTOR_MEMBERSHIP.value, "timestamp": now,
                "payload": {"virtualRecordId": vrid, "orgId": org, "connectorId": source_id},
            }) for node_id, vrid in tell.moved.items()),
            *(title(r.id, clean_record_title(r.record_name), r.record_group_id, TITLE_UPSERT)
              for r in tell.titled.values() if processor._has_title_point(r)),
            *(title(node_id, None, None, TITLE_DELETE) for node_id in tell.gone),
            *(title(node_id, None, None, TITLE_DELETE, group=True) for node_id in tell.gone_groups),
        ]

    # What could not join the transaction is kept on the entry's row until the broker has it: after the commit nothing
    # else knows what was indexed for it, or that its title or place changed.

    async def _keep_owed(self, state: _Group, owed: list[_Owed]) -> None:
        org, source_id, txn = state.ctx.org_id, state.ctx.connector_id, state.tx.txn
        by_record: dict[str, list] = {}
        for node_id, key, message in owed:
            by_record.setdefault(node_id, []).append([key, message])
        rows = await self._rows.read_rows(txn, org, source_id, list(by_record))
        details = await self._rows.read_details(txn, org, source_id, list(rows))
        await state.tx.save_ingest_rows(org, [replace(row, retry_at=self._now()) for row in rows.values()])
        kept = []
        for node_id in rows:
            old = details.get(node_id) or DetailsRow(org, source_id, node_id, None, None)
            facts = dict(old.facts or {})
            # A list: a second delete must not take the place of one still owed.
            facts[_OWED] = [*facts.get(_OWED, []), *by_record[node_id]]
            kept.append(replace(old, facts=facts))
        await state.tx.save_ingest_details(org, kept)

    async def _send_owed(self, org_id: str, connector_id: str, owed: list[_Owed]) -> int:
        """Send in one go and forget what the broker took; for how many records nothing of it was refused. After a
        failure nothing is tried for a while, so that pushes do not wait for a broker that is down."""
        if time.monotonic() < self._broker_after:
            return 0
        sent: dict[str, list] = {}
        refused: set[str] = set()

        async def send(topic: str, part: list[_Owed]) -> None:
            try:
                taken = await asyncio.wait_for(
                    self._processor.messaging_producer.send_messages(topic, [(key, m) for _, key, m in part]),
                    _BROKER_SECONDS,
                )
            except Exception as error:
                logger.warning("custom source %s: events were not sent (%s)", connector_id, type(error).__name__)
                taken = []
            for (node_id, _, message), ok in itertools.zip_longest(part, taken, fillvalue=False):
                if ok:
                    sent.setdefault(node_id, []).append(_told(message))
                else:
                    refused.add(node_id)

        nodes = {node_id for node_id, _, _ in owed}
        self._telling.update(nodes)
        try:
            await asyncio.gather(*(send(topic, part) for topic, part in _by_topic(owed).items()))
            return await self._sent(org_id, connector_id, sent, refused)
        finally:
            self._telling -= Counter(nodes)

    async def _sent(self, org_id: str, connector_id: str, sent: dict[str, list], refused: set[str]) -> int:
        if refused:
            self._broker_after = time.monotonic() + _BROKER_PAUSE
        if sent:
            async with self._store.transaction(explicit=True) as tx:
                await self._forget_owed(tx, org_id, connector_id, sent)
        return len(sent.keys() - refused)

    async def _forget_owed(
        self, tx: GraphTransactionStore, org_id: str, connector_id: str, sent: dict[str, list],
    ) -> None:
        found = await self._rows.read_rows(tx.txn, org_id, connector_id, list(sent))
        keys = [RowKey(row.id, row.entity, row.external_id) for row in found.values()]
        rows = await tx.lock_ingest_rows(org_id, connector_id, keys)
        details = await self._rows.read_details(tx.txn, org_id, connector_id, list(rows))
        done, kept = [], []
        for node_id, old in details.items():
            facts = dict(old.facts or {})
            # What the row was given meanwhile is still owed.
            left = [m for m in facts.pop(_OWED, []) if _told(m[1]) not in sent[node_id]]
            if left:
                facts[_OWED] = left
            else:
                done.append(replace(rows[node_id], retry_at=None))
            kept.append(replace(old, facts=facts))
        await tx.save_ingest_rows(org_id, done)
        await tx.save_ingest_details(org_id, kept)

    async def send_unsent(self, org_id: str, connector_id: str | None = None, limit: int = _PAGE) -> int:
        """Send what the broker did not take, of one organization or one of its sources; for how many records."""
        page = await self._rows.page_due(org_id, "retry", self._now(), None, limit, connector_id)
        by_source: dict[str, list[str]] = {}
        for row in page.rows:
            if not self._telling[row.id]:  # else the write that owes it is sending it
                by_source.setdefault(row.connector_id, []).append(row.id)
        sent = 0
        for source_id, ids in by_source.items():
            async with self._store.transaction(explicit=True) as tx:
                details = await self._rows.read_details(tx.txn, org_id, source_id, ids)
            owed = [
                (node_id, key, message)
                for node_id, d in details.items() for key, message in (d.facts or {}).get(_OWED, [])
            ]
            if owed:
                sent += await self._send_owed(org_id, source_id, owed)
        return sent

    def _again(self, error: Exception) -> bool:
        provider = self._provider
        return isinstance(error, (people.PeopleChanged, _TreeChanged, _TextReplaced)) or provider.is_write_conflict(error) \
            or provider.is_transient_error(error, explicit=True)

    async def _store_content(self, ctx: IngestContext, group: list[_Work], uploads: dict[str, Stored | Problem]) -> None:
        """Look up every referenced file, and store the other bodies that are not the stored ones, before the
        transaction. A referenced file then carries its hash: the ref itself is new with every upload."""
        bodies: dict[str, tuple[Body, str]] = {}
        referring: dict[str, _Work] = {}
        for work in group:
            change = work.change
            if work.entity != "item" or change is None or change.mode != "apply" \
                    or change.content in (UNSET, None):
                continue
            body = change.content.body
            if body not in (UNSET, None) and body.kind != "none":
                owner = rules.internal_id(ctx.org_id, ctx.connector_id, "item", work.external_id)
                if body.kind == "ref":
                    referring[owner] = work
                if owner not in uploads:
                    bodies[owner] = (body, rules.digests(change).body)
        if bodies:
            async with self._store.transaction(explicit=True) as tx:
                rows = await self._rows.read_rows(tx.txn, ctx.org_id, ctx.connector_id, list(bodies))
                app = await _own_app(tx, ctx)
                paused = app is not None and _source_state(app).paused
            for owner, (body, digest) in bodies.items():
                if body.kind == "ref":
                    try:
                        uploads[owner] = await self._content.read_ref(ctx, owner, body.ref)
                    except RequestRefused as refused:
                        # One entry's reference, not the request.
                        uploads[owner] = Problem(refused.code, False)
                    continue
                row = rows.get(owner)
                if row is None or row.state != "live" or row.body_digest != digest:
                    if paused:  # nothing new is kept for a paused source, also if it is resumed before the write
                        uploads[owner] = Problem("source_paused", False)
                        continue
                    try:
                        uploads[owner] = await self._content.store_inline(ctx, owner, body)
                    except RequestRefused as refused:
                        if refused.code != "not_supported_yet":
                            raise
                        # The storage cannot keep a body. Entries without one, and removals, are still written.
                        uploads[owner] = Problem(refused.code, False, {"message": refused.message})
        for owner, work in referring.items():
            if isinstance(upload := uploads.get(owner), Stored):
                content = work.entry.content
                body = replace(content.body, sha256=upload.sha256)
                work.entry = replace(work.entry, content=replace(content, body=body))

    async def _transaction(
        self, ctx: IngestContext, group: list[_Work], guard: Guard | None,
        holders: dict[str, people.Holder], uploads: dict[str, Stored | Problem],
    ) -> tuple[dict[int, Outcome], _Tell, bool]:
        async with self._processor.write_transaction() as tx:
            keys = self._keys(ctx, group)
            rows = await tx.lock_ingest_rows(ctx.org_id, ctx.connector_id, [
                *keys, *await self._heirs(ctx, tx, group), *await self._subtrees(ctx, tx, group),
            ])
            app = await _own_app(tx, ctx)
            state = _Group(
                ctx, tx, check_source(ctx, None if app is None else _source_state(app)), rows,
                {i for i, r in rows.items() if _fresh(r)}, holders, uploads, Counter(), _Tell(),
                widened=any(w.request.widened for w in group),
            )
            # Locked before the source, like every row.
            if named := {w.change.session for w in group if w.change is not None and w.change.session is not None}:
                state.session = await self._named_session(tx, ctx, named)
            # A row the claim inserted is counted, so it writes the source too.
            writes, saves = bool(state.fresh), False
            for work in group:
                if writes:
                    break
                row = rows.get(state.id(work.entity, work.external_id))
                if row is not None:
                    decided = (await self._decide(state, work, row))[0].writes
                    writes, saves = _wants_write(decided), saves or decided is not None
            if saves and not writes:
                # Only the row is saved, and it carries the source's round: read that under the lock a full sync
                # raises it under, or one that opened since the read above takes the entry as not sent.
                state.source = check_source(
                    ctx, await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {})
                )
            if writes:
                state.source = check_source(
                    ctx, await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, {})
                )
                # A paused source writes nothing on a person: what it keeps was recorded when it was first granted.
                state.holders = await people.recheck(tx, ctx.org_id, holders, record=not state.source.paused)
                if any(w.may_add or _may_relink(w, rows.get(state.id(w.entity, w.external_id))) for w in group):
                    state.deletes = await self._open_deletes(state)
            if guard is not None:
                try:
                    await guard(tx, state.source)
                except Exception as error:
                    raise _GuardRefused(error) from error

            outcomes: dict[int, Outcome] = {}
            for work in group:
                row = state.rows.get(state.id(work.entity, work.external_id))
                outcomes[work.index] = (
                    work.refused("not_processed", retryable=True) if row is None
                    else await self._entry(state, work, row)
                )
            # Claimed and left as it was: nothing refers to it.
            state.tell.paused = state.source.paused
            if unused := [i for i in state.fresh if _fresh(state.rows[i])]:
                await tx.delete_ingest_rows(ctx.org_id, ctx.connector_id, unused)
            if deltas := {k: v for k, v in state.deltas.items() if v}:
                await tx.touch_ingest_source(ctx.org_id, ctx.connector_id, deltas)
            await tx.drop_derived_data(state.reread)
            if state.reread and (forget := edition_services.custom_source_edition().on_text_replaced) is not None:
                await forget(tx, ctx.org_id, state.reread)
            processor = self._processor_of(ctx.org_id)
            for topic, owed in _by_topic(self._announced(state, processor)).items():
                if not await processor._publish_with_commit(tx, [(key, message) for _, key, message in owed], topic):
                    state.tell.owed += owed
            if state.tell.owed:
                await self._keep_owed(state, state.tell.owed)
        for work in group:
            work.request.widened |= state.widened
        return outcomes, state.tell, state.narrowed

    def _keys(self, ctx: IngestContext, group: list[_Work]) -> list[RowKey]:
        """The entries' rows, and those of parents and groups they may need a stand-in for."""
        keys: dict[str, RowKey] = {}

        def add(entity: Entity, external_id: str) -> None:
            key = rules.internal_id(ctx.org_id, ctx.connector_id, entity, external_id)
            keys[key] = RowKey(key, entity, external_id)

        for work in group:
            add(work.entity, work.external_id)
            change = work.change
            if change is not None and work.entity == "item" and change.parent not in (UNSET, None):
                add("item", change.parent)
            for grant in work.grants():
                if grant.type == "group":
                    add("group", grant.id)
        return list(keys.values())

    async def _heirs(self, ctx: IngestContext, tx: GraphTransactionStore, group: list[_Work]) -> list[RowKey]:
        """The children of items that may move or go: their rows are marked then, so they are claimed now."""
        above = [
            rules.internal_id(ctx.org_id, ctx.connector_id, "item", w.external_id) for w in group
            if w.entity == "item" and (
                isinstance(w.entry, DeleteTarget)
                or (w.change is not None and (w.change.container, w.change.parent) != (UNSET, UNSET))
            )
        ]
        if not above:
            return []
        page = await self._rows.children(tx.txn, ctx.org_id, ctx.connector_id, above, None, _PAGE)
        return [RowKey(r.id, r.entity, r.external_id) for r in page.rows]

    async def _subtrees(self, ctx: IngestContext, tx: GraphTransactionStore, group: list[_Work]) -> list[RowKey]:
        """What deletes with ``cascade`` would take along."""
        keys = []
        for work in group:
            if _cascades(work):
                top = rules.internal_id(ctx.org_id, ctx.connector_id, work.entity, work.external_id)
                under = await self._under(tx, ctx.org_id, ctx.connector_id, top) or {}
                keys += [RowKey(r.id, r.entity, r.external_id) for r in under.values()]
        return keys

    async def _under(
        self, tx: GraphTransactionStore, org_id: str, connector_id: str, top: str,
    ) -> dict[str, LedgerRow] | None:
        """Every row at any depth under ``top``, by id; None when there are more than ``MAX_CASCADE``."""
        found: dict[str, LedgerRow] = {}
        level = [top]
        while level:
            below, after = [], None
            while True:
                page = await self._rows.children(tx.txn, org_id, connector_id, level, after, _PAGE)
                for row in page.rows:
                    if row.id != top and row.id not in found:
                        found[row.id] = row
                        below.append(row.id)
                if len(found) > MAX_CASCADE:
                    return None
                if (after := page.next) is None:
                    break
            level = below
        return found

    # -- facts ---------------------------------------------------------------------------------------------------

    async def _read(self, state: _Group, ids: Sequence[str]) -> dict[str, LedgerRow]:
        ctx = state.ctx
        return await self._rows.read_rows(state.tx.txn, ctx.org_id, ctx.connector_id, list(ids)) if ids else {}

    async def _ancestors(self, state: _Group, node_id: str) -> list[LedgerRow]:
        ctx = state.ctx
        return await self._rows.ancestors(state.tx.txn, ctx.org_id, ctx.connector_id, node_id, _CHAIN)

    async def _open_deletes(self, state: _Group) -> _OpenDeletes:
        """Read after the source is locked: a delete mark writes the source, so none can be on its way."""
        ctx = state.ctx
        roots = await self._rows.open_deletes(state.tx.txn, ctx.org_id, ctx.connector_id, MAX_OPEN_DELETES + 1)
        if len(roots) > MAX_OPEN_DELETES:
            return _OpenDeletes(any_open=True, too_many=True)
        above: set[str] = set()
        for root in roots:
            above |= await self._over(state, root)
        return _OpenDeletes(frozenset(r.id for r in roots), frozenset(above), any_open=bool(roots))

    async def _over(self, state: _Group, row: LedgerRow) -> set[str]:
        """Everything above ``row``: its parents, and the containers of all of them; pending places too."""
        chain = [row, *await self._ancestors(state, row.id)]
        above = {r.id for r in chain[1:]}
        containers = set()
        for r in chain:
            if row.entity != "group":
                above.update(
                    state.id(r.entity, p) for p in (r.parent, r.pending_parent) if p is not None
                )
            containers.update(
                state.id("container", c) for c in (r.container, r.pending_container) if c is not None
            )
        for container in containers:
            above.add(container)
            above.update(r.id for r in await self._ancestors(state, container))
        return above

    async def _facts(self, state: _Group, work: _Work, row: LedgerRow) -> Facts:
        ctx, tx, change = state.ctx, state.tx, work.change
        txn, org, source_id, entity = tx.txn, ctx.org_id, ctx.connector_id, work.entity
        placed = _place(row) if row.state in ("live", "deleting") else (None, None)
        container = placed[0] if change is None or change.container is UNSET else change.container
        parent = placed[1] if change is None or change.parent is UNSET else change.parent
        container_id = state.id("container", container) if container is not None else None
        parent_id = state.id(entity, parent) if parent is not None and entity != "group" else None
        named = {state.id("group", g.id): g.id for g in work.grants() if g.type == "group"}
        refs = await self._read(state, [i for i in (container_id, parent_id, *named) if i])

        above, cycle = 0, parent_id == row.id
        if parent_id is not None and not cycle:
            chain = await self._ancestors(state, parent_id)
            above, cycle = 1 + len(chain), any(a.id == row.id for a in chain)

        has_children = has_items = False
        below = height = 0
        if row.id not in state.fresh:
            after = None
            while True:
                page = await self._rows.children(txn, org, source_id, [row.id], after, _PAGE)
                has_children = has_children or bool(page.rows)
                has_items = any(c.entity == "item" for c in page.rows)
                after = page.next
                if has_items or after is None:
                    break
        if has_children:
            below = await self._rows.count_below(
                txn, org, source_id, [row.id], rules.MAX_MOVE_IN_ONE_TRANSACTION + 1
            )
            if below <= rules.MAX_MOVE_IN_ONE_TRANSACTION:
                height = await self._rows.depth_below(txn, org, source_id, [row.id], _CHAIN)

        stored, follows = await self._stored_access(state, row, work)
        parent_row, container_row = refs.get(parent_id), refs.get(container_id)
        session, session_round = state.session, None
        if change is not None and session is not None and session.session_id == change.session:
            session_round = session.round
        source, capabilities, deletes = state.source, ctx.capabilities, state.deletes
        items = source.totals.get("items", 0) + state.deltas["items"]
        over: set[str] = set()
        if deletes.roots:
            for place in (parent_row, container_row):
                if place is not None:
                    over |= {place.id, *await self._over(state, place)}
        return Facts(
            removing_lists=source.removing_lists,
            removals_left=source.removals_left,
            has_children=has_children,
            has_items=has_items,
            below=below,
            parent_cycle=cycle,
            depth=above + height,
            paused=source.paused,
            source_uses_all=bool(source.removing_lists)
            and await self._rows.source_uses_all(txn, org, source_id),
            deleting_below=deletes.too_many
            or (deletes.any_open if entity == "group" else row.id in deletes.above),
            deleting_above=deletes.too_many or not deletes.roots.isdisjoint(over),
            container_state=container_row.state if container_row else None,
            parent_state=parent_row.state if parent_row else None,
            parent_container=_place(parent_row)[0] if parent_row and entity == "item" else None,
            stored_grants=stored,
            stored_inherit_from=follows,
            groups_supported="groups" in capabilities,
            org_grants_supported="orgGrants" in capabilities,
            org_grants_allowed=source.org_grants,
            combine_all_supported="combineAll" in capabilities,
            undefined_groups=frozenset(
                external for key, external in named.items()
                if key not in refs or refs[key].state in ("undefined", "deleted", "swept")
            ),
            item_limit_reached=source.item_limit is not None and items >= source.item_limit,
            round=source.round,
            session_round=session_round,
            restore_id=source.restore_id,
        )

    async def _stored_access(self, state: _Group, row: LedgerRow, work: _Work) -> tuple[frozenset[Grant], str]:
        """The grants and the inherit link that exist now, as the source would name them, with the addresses that wait:
        for the rules only, so that a list sent again is no conflict. Nobody reads through one, and the answer says so.
        One that this entry names and that may come in now is missing: it is added, and the rules may have to let that
        wait for a removal. A ready one is missing for a list, which then writes it; a change call may take it away."""
        if row.state not in ("live", "deleting"):
            return frozenset(), "none"
        node = state.node(row.entity, row.id)
        edges = await graph_writes.stored_grants(state.tx, node)
        groups = await self._read(state, [key for (collection, key) in edges if collection == _GROUPS])
        grants = set()
        named = {lower_address(g.email) for g in work.grants() if g.type == "user"}
        change = isinstance(work.entry, AccessChange)
        # Paused, a list that keeps an address whose account changed would grant the new one: it is not "stored".
        same_account = state.source.paused and not change
        for (collection, key), address in edges.items():
            if collection == _GROUPS:
                if key in groups:
                    grants.add(Grant("group", id=groups[key].external_id))
            elif collection == CollectionNames.ORGS.value:
                grants.add(Grant("org"))
            else:
                if same_account and (lowered := lower_address(address)) in named \
                        and state.holders[lowered].node_id != key:
                    continue
                grants.add(Grant("user", email=address))
        waiting = await state.tx.push_rows().read_waiting(state.tx.txn, row.org_id, row.connector_id, [row.id])
        grants |= {
            Grant("user", email=w.address) for w in waiting
            if (state.holders[w.address].waits and not w.ready if w.address in named else change or not w.ready)
        }
        follows = "none"
        if row.entity != "group":
            inherits = await state.tx.get_edges_from_node(
                f"{node.collection}/{row.id}", CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True
            )
            for edge in inherits:
                above = edge.get("to_collection") or edge["_to"].partition("/")[0]
                follows = "container" if row.entity == "item" and above == _RECORD_GROUPS else "parent"
        return frozenset(grants), follows

    async def _decide(self, state: _Group, work: _Work, row: LedgerRow) -> tuple[Decision, Facts]:
        facts, entry, now = await self._facts(state, work, row), work.entry, self._now()
        if isinstance(entry, AccessChange):
            return rules.decide_access_change(row, entry, facts.stored_grants, now, facts), facts
        if isinstance(entry, DeleteTarget):
            return rules.decide_delete(row, entry, now, facts), facts
        return rules.decide(row, entry, facts, now), facts

    # -- carrying out --------------------------------------------------------------------------------------------

    async def _entry(self, state: _Group, work: _Work, row: LedgerRow) -> Outcome:
        decision, facts = await self._decide(state, work, row)
        if decision.writes is not None and decision.writes.remove == "cascade":
            if refusal := await self._cascade(state, work, row, facts):
                return refusal
            row = state.rows[row.id]
            decision, facts = await self._decide(state, work, row)  # nothing is under it now
        writes, warnings, replaced = decision.writes, list(decision.warnings), ()
        if writes is not None and (writes.needs_job or (
            # More children to cut than one transaction takes: that is a job too.
            writes.cut_children and writes.row.container != row.container
            and facts.below > graph_writes.MAX_CUT_CHILDREN
        )):
            # Jobs do not exist yet: nothing of the entry is saved.
            long = row.entity != "item" and max(row.grant_count, len(facts.stored_grants)) > rules.MAX_INLINE_GRANTS
            return work.refused("not_supported_yet", message=rules.LONG_LIST if long else None)
        upload = state.uploads.get(row.id)
        if writes is not None and writes.body and isinstance(upload, Problem):
            return WrittenOutcome(work.index, work.entity, work.external_id, error=upload)
        whole = work.entry.access if isinstance(work.entry, Change) and decision.error is None else None
        if isinstance(whole, Access) and decision.access not in ("stale", "conflict") and whole.list_ref is None \
                and row.state == "live":
            # An accepted whole list ends the waiting of the addresses it does not name, also where it writes nothing.
            await self._stop_waiting(state, row, keep={lower_address(g.email) for g in whole.grants if g.type == "user"})
        if writes is not None:
            new = writes.row
            if writes.content:
                await self._write_node(state, work, new, writes)
            elif writes.access is not None and work.entity == "item" and row.access_state == "unresolved":
                # The place under the parent went with the parent's node, and access is read along it too.
                parent = None if new.parent is None else state.id("item", new.parent)
                await self._write_item(state, new, Content(), parent, body=UNSET)
            if writes.access is not None:
                replaced = await self._write_access(state, work, new, writes.access)
            if writes.cut_children:
                await self._cut_children(state, new)
            if writes.remove:
                await self._remove(state, new, has_children=facts.has_children, close=writes.remove == "close")
            opens = row.id not in state.fresh and (
                writes.access is not None or (row.container, row.parent) != (new.container, new.parent)
            )
            state.tell.opened |= opens and not writes.remove
            if work.entity == "item":
                new = await self._old_text_of(state, row, new, writes, opens=opens)
            await state.tx.save_ingest_rows(state.ctx.org_id, [new])
            state.rows[new.id] = new
            if opens and not state.widened and (work.entity != "item" or facts.has_children):
                await old_text.hide(state.tx, state.ctx.org_id, state.ctx.connector_id)
                state.widened = True
            before = None if row.id in state.fresh else _counted(row)
            after = _counted(new)
            if before != after or row.id in state.fresh:
                if before:
                    state.deltas[before] -= 1
                if after:
                    state.deltas[after] += 1
        if decision.access in ("applied", "unchanged"):
            # Also where nothing was written: "unchanged" alone would read as if these people had access.
            for address in (g.email for g in work.grants() if g.type == "user"):
                holder = state.holders[lower_address(address)]
                if holder.node_id is None or holder.kind == "pen" or not holder.is_open:
                    warnings.append(Warn("email_pending", address))
        # A delete, and a group, answer with one result; a change call answers for the access.
        single = isinstance(work.entry, DeleteTarget) or (work.entity == "group" and isinstance(work.entry, Change))
        return WrittenOutcome(
            work.index, work.entity, work.external_id,
            content=None if single else decision.content,
            access=None if single else decision.access,
            result=decision.result if single else None,
            error=decision.error,
            warnings=tuple(dict.fromkeys(warnings)),
            replaced=replaced,
        )

    async def _old_text_of(
        self, state: _Group, row: LedgerRow, new: LedgerRow, writes: Writes, *, opens: bool,
    ) -> LedgerRow:
        """The item's row with its mark: hidden here if its access or place changes with this write, or has changed for
        more than this item earlier in the request."""
        if writes.remove:
            return replace(new, old_text=False)
        waits = row.id in state.replaced or (row.old_text and not writes.body)
        if waits and (opens or state.widened):
            await old_text.hide_items(state.tx, state.ctx.org_id, state.ctx.connector_id, [row.id])
            waits = False
        return replace(new, old_text=waits)

    async def _cascade(self, state: _Group, work: _Work, row: LedgerRow, facts: Facts) -> Outcome | None:
        """Delete what is under the entry, deepest first, each as a delete of its own; the refusal, with nothing
        written, when that is more than one transaction takes."""
        ctx = state.ctx
        found = await self._under(state.tx, ctx.org_id, ctx.connector_id, row.id)
        if found is None:
            return work.refused("not_supported_yet")
        if any(i not in state.rows for i in found):
            raise _TreeChanged
        # A list too long to drop at once is a job of its own, also when the entry carrying it is below.
        grants = len(facts.stored_grants)
        if any(r.entity != "item" and r.grant_count > rules.MAX_INLINE_GRANTS for r in found.values()) \
                or (row.entity != "item" and max(row.grant_count, grants) > rules.MAX_INLINE_GRANTS):
            return work.refused("not_supported_yet", message=rules.LONG_LIST)
        under = {i: state.rows[i] for i in found}

        def above(entry: LedgerRow) -> str | None:
            container, parent = _place(entry)
            if parent is not None:
                return state.id(entry.entity, parent)
            return None if container is None else state.id("container", container)

        def depth(node_id: str) -> int:
            seen: set[str] = set()
            while node_id in under and node_id not in seen:
                seen.add(node_id)
                node_id = above(under[node_id])
            return len(seen)

        for node_id in sorted(under, key=depth, reverse=True):
            child = state.rows[node_id]
            # Past what this entry itself has seen: its rows may carry later versions than its folder.
            version = max(work.entry.version, child.version or 0, (child.delete_version or 0) + 1)
            target = DeleteTarget(child.entity, child.external_id, version)
            outcome = await self._entry(state, _Work(-1, target), child)
            if outcome.error:
                raise RuntimeError(f"an entry under a deleted one was refused: {outcome.error.code}")
        return None

    async def _write_node(self, state: _Group, work: _Work, row: LedgerRow, writes: Writes) -> None:
        content = work.change.content
        named = content if content not in (UNSET, None) else Content()
        if work.entity == "group":
            await graph_writes.put_group_node(state.tx, self._group_node(state, row, named.title))
            return
        details = None
        parent = None if row.parent is None else state.id(work.entity, row.parent)
        if work.entity == "container":
            stored = await self._stored(state, _RECORD_GROUPS, row.id)
            state.narrowed |= await graph_writes.put_container(
                state.tx, self._container(row, named, stored), parent_id=parent
            )
        else:
            details = await self._write_item(state, row, named, parent, body=named.body if writes.body else UNSET)
        if any(getattr(named, name) is not UNSET for name in ("attributes", *_DETAIL_FIELDS)):
            await state.tx.save_ingest_details(
                state.ctx.org_id, [details or await self._details(state, row, named)]
            )

    async def _write_item(
        self, state: _Group, row: LedgerRow, content: Content, parent: str | None, *, body: object,
    ) -> DetailsRow:
        tx, org = state.tx, state.ctx.org_id
        container = None if row.container is None else state.id("container", row.container)
        if parent is not None and not await self._parent_node(state, row, parent, container):
            parent = None
        if body is not UNSET and row.id not in state.fresh:
            # Locked first: a run that ends now has written its result, or finds the new text.
            await tx.lock_nodes(CollectionNames.RECORDS.value, [row.id])
        stored = await tx.get_record_by_key(row.id, raise_on_error=True)
        upload = None
        written = body if isinstance(body, Body) else None
        if written is not None and written.kind != "none":
            upload = state.uploads.get(row.id)
            if upload is None:
                raise _TextReplaced
            await self._content.keep(tx, org, row.connector_id, upload.upload_id, upload.document_id)
        record = self._record(row, content, stored, written, upload)
        if written is None and stored:
            # Kept by the file node, which this write replaces.
            record.extension = (await self._stored(state, CollectionNames.FILES.value, row.id) or {}).get("extension")
        # The whole record is written, so what is stored beside the ledger goes with every write of it.
        details = await self._details(state, row, content)
        facts: Mapping = details.facts or {}
        record = graph_writes.typed_record(record, facts)
        record.source_attributes = schema_values.source_attributes(
            state.ctx.connector_id, row.kind, details.attributes, facts.get("fields")
        )
        state.narrowed |= await graph_writes.put_item(tx, record, container_id=container, parent_id=parent)
        await graph_writes.put_facts(tx, record, facts, node_id=lambda other: state.id("item", other))
        before = stored or {}
        moved = stored is not None and before.get("recordGroupId") != record.record_group_id
        if moved or before.get("recordName") != record.record_name or before.get("isPlaceholder"):
            state.tell.titled[record.id] = record
        if moved and before.get("virtualRecordId"):
            state.tell.moved[record.id] = before["virtualRecordId"]
        if written is not None and written.kind == "none" and any(
            before.get(key) for key in ("storageDocumentId", "virtualRecordId", "hasIndexedCopy")
        ):
            # An upsert keeps these, and with them the old text answers searches.
            await tx.batch_update_nodes(
                [{"_key": row.id, "id": row.id, **without_derived(before), **without_a_copy(), "externalRevisionId": None}],
                CollectionNames.RECORDS.value,
            )
            state.reread.add(row.id)
            # Without an id too: an index run may be under way, and it writes one at its end.
            state.tell.deindex.add(record, before.get("virtualRecordId"))
        if upload is not None and stored:
            old_copy = {**without_derived(before), **replaced_revision(before, record.external_revision_id)}
            await tx.batch_update_nodes([{"_key": row.id, "id": row.id, **old_copy}], CollectionNames.RECORDS.value)
            state.reread.add(row.id)
            if before.get(HAS_INDEXED_COPY):
                state.replaced.add(row.id)
        if written is not None and not stored and row.id not in state.fresh:
            # Back after a delete: what was kept beside the earlier text under this id is not of this one.
            state.reread.add(row.id)
        if written is not None:
            if stored and stored.get("storageDocumentId"):
                await self._content.release(tx, org, row.connector_id, stored["storageDocumentId"])
            if upload is not None:
                state.tell.events.append((record, "updateRecord" if stored else "newRecord"))
        return details

    async def _stored(self, state: _Group, collection: str, node_id: str) -> dict | None:
        found = await state.tx.get_nodes_by_field_in(collection, "_key", [node_id], None, raise_on_error=True)
        return found[0] if found else None

    async def _details(self, state: _Group, row: LedgerRow, content: Content) -> DetailsRow:
        """The attributes and facts the entry holds with this write: what it does not name stays as stored."""
        org = state.ctx.org_id
        old = (await self._rows.read_details(state.tx.txn, org, state.ctx.connector_id, [row.id])).get(row.id)
        attributes = old.attributes if old else None
        if content.attributes is not UNSET:
            attributes = content.attributes
        facts = dict(old.facts or {}) if old else {}
        for name in _DETAIL_FIELDS:
            if (value := getattr(content, name)) is not UNSET:
                facts[name] = value
        return DetailsRow(org, state.ctx.connector_id, row.id, attributes, facts or None)

    def _record(
        self, row: LedgerRow, content: Content, stored: dict | None, body: Body | None, upload: Stored | None,
    ) -> FileRecord:
        """The whole record: what the entry does not name stays as stored."""
        old = stored or {}

        def kept(value: object, key: str) -> object:
            return old.get(key) if value is UNSET else value

        created = content.created_at if content.created_at is UNSET else _epoch_ms(content.created_at)
        updated = content.updated_at if content.updated_at is UNSET else _epoch_ms(content.updated_at)
        file = upload if body is not None and body.kind == "ref" else None
        record = FileRecord(
            id=row.id,
            org_id=row.org_id,
            record_name=kept(content.title, "recordName") or row.external_id,
            record_type=RecordType.FILE,
            external_record_id=row.external_id,
            external_record_group_id=row.container,
            parent_external_record_id=row.parent,
            version=(old.get("version") or 0) + (1 if body is not None and stored else 0),
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.CUSTOM_SOURCE,
            connector_id=row.connector_id,
            is_file=True,
            weburl=kept(content.url, "webUrl"),
            source_created_at=kept(created, "sourceCreatedAtTimestamp"),
            source_updated_at=kept(updated, "sourceLastModifiedTimestamp"),
            inherit_permissions=False,
            push_origin=True,
        )
        if stored:
            record.created_at = old.get("createdAtTimestamp") or record.created_at
        if body is None:
            record.mime_type = old.get("mimeType") or record.mime_type
            record.size_in_bytes = old.get("sizeInBytes")
            record.storage_document_id = old.get("storageDocumentId")
            record.external_revision_id = old.get("externalRevisionId")
            record.indexing_status = old.get("indexingStatus") or ProgressStatus.NOT_STARTED.value
            record.parsing_status = old.get("parsingStatus") or record.parsing_status
            record.extraction_status = old.get("extractionStatus") or record.extraction_status
        else:
            # What was stored says what it is; with nothing stored, the entry does.
            record.mime_type = upload.mime_type if upload else body.mime_type or "text/plain"
            if file and "." in file.name:
                record.extension = file.name.rsplit(".", 1)[-1].lower()
            record.size_in_bytes = upload.size if upload else 0
            record.storage_document_id = upload.document_id if upload else None
            record.external_revision_id = upload.sha256 if upload else None
            # "none": there is nothing to index.
            record.indexing_status = (
                ProgressStatus.NOT_STARTED if upload else ProgressStatus.AUTO_INDEX_OFF
            ).value
        return record

    async def _parent_node(self, state: _Group, child: LedgerRow, parent_id: str, container: str | None) -> bool:
        """Whether there is a parent to hang the item on. One not sent yet gets a placeholder nobody can read."""
        if await state.tx.get_record_by_key(parent_id, raise_on_error=True) is not None:
            return True
        row = state.rows.get(parent_id)
        if row is None or row.state != "undefined":
            return False
        record = FileRecord(
            id=parent_id, org_id=row.org_id, record_name=row.external_id, record_type=RecordType.FILE,
            external_record_id=row.external_id, external_record_group_id=child.container, version=0,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.CUSTOM_SOURCE, connector_id=row.connector_id,
            is_file=False, is_placeholder=True, inherit_permissions=False, push_origin=True,
            indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
        )
        await graph_writes.put_item(state.tx, record, container_id=container, parent_id=None)
        await self._save_stand_in(state, row)
        return True

    async def _save_stand_in(self, state: _Group, row: LedgerRow) -> None:
        new = replace(row, expires_at=self._now() + rules.UNDEFINED_MS, updated_at=self._now())
        await state.tx.save_ingest_rows(state.ctx.org_id, [new])
        state.rows[new.id] = new
        if row.id in state.fresh:
            state.deltas["undefined"] += 1
            state.fresh.discard(row.id)

    def _group_node(self, state: _Group, row: LedgerRow, title: object) -> AppUserGroup:
        return AppUserGroup(
            id=row.id, org_id=row.org_id, name=title if isinstance(title, str) and title else row.external_id,
            app_name=Connectors.CUSTOM_SOURCE, connector_id=row.connector_id, source_user_group_id=row.external_id,
        )

    def _container(self, row: LedgerRow, content: Content, stored: dict | None) -> RecordGroup:
        old = stored or {}
        return RecordGroup(
            id=row.id, org_id=row.org_id,
            name=(old.get("groupName") if content.title is UNSET else content.title) or row.external_id,
            external_group_id=row.external_id,
            parent_external_group_id=row.parent,
            connector_name=Connectors.CUSTOM_SOURCE, connector_id=row.connector_id,
            group_type=RecordGroupType.CONTAINER,
            web_url=old.get("webUrl") if content.url is UNSET else content.url,
            inherit_permissions=False,
        )

    def _holders(self, state: _Group, grants: Sequence[Grant]) -> list[graph_writes.Holder]:
        holders = []
        for grant in grants:
            if grant.type == "group":
                holders.append(graph_writes.Holder(grant, state.id("group", grant.id), _GROUPS))
            elif grant.type == "org":
                holders.append(graph_writes.Holder(grant, state.ctx.org_id, CollectionNames.ORGS.value))
            else:
                # No answer for an address is a fault (KeyError), never "not held".
                holder = state.holders[lower_address(grant.email)]
                if holder.node_id is not None:
                    holders.append(graph_writes.Holder(grant, holder.node_id, holder.collection))
        return holders

    async def _write_access(
        self, state: _Group, work: _Work, row: LedgerRow, write: AccessWrite,
    ) -> tuple[str, ...]:
        tx, node = state.tx, state.node(work.entity, row.id)
        granted = (*(write.grants or ()), *write.add)
        for external_id in sorted({g.id for g in granted if g.type == "group"}):
            group_id = state.id("group", external_id)
            group_row = state.rows.get(group_id)
            if group_row is not None and await self._stored(state, _GROUPS, group_id) is None:
                # A group deleted before it was ever sent has no node either. Its row stays deleted.
                await graph_writes.put_group_node(tx, self._group_node(state, group_row, None))
                if group_row.state == "undefined":
                    await self._save_stand_in(state, group_row)
        above = None
        if write.inherit_from == "container":
            above = state.id("container", row.container)
        elif write.inherit_from == "parent":
            above = state.id(work.entity, row.parent)
        waits = self._waits(state, granted)
        named = None if write.grants is not None else {
            lower_address(g.email) for g in (*write.add, *write.remove) if g.type == "user"
        }
        push_rows = tx.push_rows()
        if named is None or named:
            await push_rows.delete_waiting(
                tx.txn, row.org_id, row.connector_id, [row.id], None if named is None else sorted(named)
            )
        holders = None if write.grants is None else self._holders(state, write.grants)
        change = await graph_writes.replace_access(tx, node, write, holders=holders, above_id=above)
        state.narrowed |= change.narrowed
        replaced = change.replaced
        if write.grants is None and (write.add or write.remove):
            remove = [replace(g, id=state.id("group", g.id)) if g.type == "group" else g for g in write.remove]
            if any(g.type == "user" for g in remove):
                # One person has one grant, under one of their addresses: removing any of them removes it.
                stored = await graph_writes.stored_grants(tx, node)
                # By account, not by holder: an account on hold is nobody's holder, and its grant may still stand.
                accounts = {
                    state.holders[lower_address(g.email)].answer.account_id for g in write.remove if g.type == "user"
                } - {None}
                persons = await push_rows.persons(row.org_id, sorted(accounts), tx.txn) if accounts else []
                remove.extend(
                    Grant("user", email=address) for person in persons
                    if (address := stored.get((CollectionNames.USERS.value, person.id)))
                )
            change = await graph_writes.change_access(
                tx, node, add=self._holders(state, write.add), remove=remove
            )
            state.narrowed |= change.narrowed
            replaced += change.replaced
        if waits or replaced:
            await push_rows.save_waiting(tx.txn, row.org_id, [
                WaitingRow(row.org_id, row.connector_id, row.id, row.entity, a) for a in sorted({*waits, *replaced})
            ])
        return replaced

    def _waits(self, state: _Group, grants: Sequence[Grant]) -> set[str]:
        named = {lower_address(g.email) for g in grants if g.type == "user"}
        return {a for a in named if state.holders[a].waits}

    async def _stop_waiting(self, state: _Group, row: LedgerRow, *, keep: set[str]) -> None:
        tx = state.tx
        waiting = await tx.push_rows().read_waiting(tx.txn, row.org_id, row.connector_id, [row.id])
        if gone := sorted({w.address for w in waiting} - keep):
            await tx.push_rows().delete_waiting(tx.txn, row.org_id, row.connector_id, [row.id], gone)

    async def _mark_unresolved(self, state: _Group, ids: Sequence[str], reason: str) -> None:
        # Only these two fields: a row nobody claimed, saved whole, would take back what a push has just written.
        await state.tx.mark_ingest_rows_unresolved(state.ctx.org_id, state.ctx.connector_id, ids, reason)
        for row in (state.rows.get(i) for i in ids):
            if row is not None:
                state.rows[row.id] = replace(row, access_state="unresolved", last_error=reason)

    async def _cut_children(self, state: _Group, row: LedgerRow) -> None:
        container = None if row.container is None else state.id("container", row.container)
        cut = await graph_writes.cut_children(state.tx, state.node("item", row.id), container)
        if cut:
            state.narrowed = True
            await self._mark_unresolved(state, cut, "parent_in_other_container")

    async def _remove(self, state: _Group, row: LedgerRow, *, has_children: bool, close: bool = False) -> None:
        state.narrowed = True
        node = state.node(row.entity, row.id)
        await self._stop_waiting(state, row, keep=set())
        if row.entity == "group" or close:
            # The empty node stays, so grants that name it mean it again when it returns. A closed container is the
            # same: it holds what is still there, and gives nobody access.
            if close or await self._stored(state, _GROUPS, row.id) is not None:
                await graph_writes.replace_access(
                    state.tx, node, AccessWrite("none", "any"), holders=[], above_id=None
                )
            return
        if row.entity == "item":
            stored = await state.tx.get_record_by_key(row.id, raise_on_error=True)
            if stored is not None:
                if has_children:
                    after = None
                    while True:
                        heirs = await self._rows.children(
                            state.tx.txn, row.org_id, row.connector_id, [row.id], after, _PAGE
                        )
                        await self._mark_unresolved(state, [c.id for c in heirs.rows], "parent_missing")
                        if (after := heirs.next) is None:
                            break
                if stored.get("storageDocumentId"):
                    await self._content.release(
                        state.tx, row.org_id, row.connector_id, stored["storageDocumentId"]
                    )
                await self._delete_record(state, row, stored)
                return
        await graph_writes.remove_nodes(state.tx, [node])
        if row.entity == "container":
            state.tell.gone_groups.append(row.id)

    async def _delete_record(self, state: _Group, row: LedgerRow, stored: dict) -> None:
        """A record goes the way any connector's does, which answers with its ``deleteRecord``."""
        if (stored.get("orgId"), stored.get("connectorId")) != (row.org_id, row.connector_id):
            raise graph_writes.GraphWriteRefused(f"records/{row.id} belongs to another source")
        result = await state.tx.delete_single_record(row.id)
        if not (result or {}).get("success"):
            raise RuntimeError(f"record {row.id} was not deleted")
        state.tell.deleted += (result.get("eventData") or {}).get("payloads", [])
        state.tell.gone.append(row.id)


def _parents_first(work: list[_Work]) -> list[_Work]:
    """Groups, then containers, then items, each after what the request says is above it."""
    by_id = {(w.entity, w.external_id): w for w in work}

    def depth(entry: _Work) -> int:
        seen: set[str] = set()
        while (change := entry.change) is not None and change.parent not in (UNSET, None) \
                and change.parent not in seen and (entry.entity, change.parent) in by_id:
            seen.add(change.parent)
            entry = by_id[(entry.entity, change.parent)]
        return len(seen)

    order = {"group": 0, "container": 1, "item": 2}
    return sorted(work, key=lambda w: (order[w.entity], depth(w), w.index))


def _groups(work: list[_Work]) -> list[list[_Work]]:
    groups: list[list[_Work]] = []
    grants = 0
    for entry in work:
        # A delete that takes others along has a transaction to itself.
        if not groups or len(groups[-1]) >= GROUP_ENTRIES or grants + entry.size() > GROUP_GRANTS \
                or _cascades(entry) or _cascades(groups[-1][-1]):
            groups.append([])
            grants = 0
        groups[-1].append(entry)
        grants += entry.size()
    return groups
