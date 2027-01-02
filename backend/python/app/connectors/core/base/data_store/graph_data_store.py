import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
import random
import re
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from logging import Logger
from typing import Any, AsyncContextManager, Optional, TypeVar, override

# Import Neo4j exceptions with fallback for compatibility
try:
    from neo4j.exceptions import DriverError, Neo4jError, TransientError
    NEO4J_AVAILABLE = True
except ImportError:
    DriverError = Neo4jError = TransientError = None
    NEO4J_AVAILABLE = False

from app.config.constants.arangodb import (
    AccessLimit,
    CollectionNames,
)
from app.connectors.core.base.data_store.data_store import (
    DataStoreProvider,
    TransactionStore,
)
from app.connectors.core.sync.run_context import (
    GraphTimeoutBudget,
    bind_timeout_budget,
    current_timeout_budget,
    reset_timeout_budget,
)
from app.connectors.services.connector_intents import names_another_org
from app.connectors.sources.custom_source.model import (
    LedgerRow,
    SourceState,
    is_custom_source,
)
from app.core.org_context import bound_org_id, current_org_id, for_org
from app.exceptions.graph_db_exceptions import GraphMemoryLimitError, GraphWriteError
from app.models.entities import (
    STORED_CONTENT_FIELDS,
    AppMetadata,
    AppRole,
    AppUser,
    AppUserGroup,
    FileRecord,
    Org,
    Person,
    Record,
    RecordGroup,
    User,
)
from app.models.page_labels import PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY
from app.models.permission import EntityType, Permission, PermissionType
from app.modules.attributes.claims import ClaimWriteOutcome
from app.modules.attributes.values_pass import ChunkRead, write_chunk
from app.modules.indexing import derived_data
from app.services.graph_db import edge_effects
from app.services.graph_db.common.app_visibility import is_app_deleting
from app.services.graph_db.common.grant_locks import retried_work
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.common.transaction_timeout import transaction_timeout_limit
from app.services.graph_db.conditions import EQ, Cond
from app.services.graph_db.errors import UniqueConstraintViolation, error_text_matches
from app.services.graph_db.ingest_rows import (
    DetailsRow,
    IngestRows,
    RowKey,
    SessionRow,
    UploadRow,
    UploadState,
    ingest_rows_for,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.push_rows import PushRows, push_rows_for
from app.services.graph_db.taxonomy import MAX_TAXONOMY_ALIASES
from app.services.permissions.mode import (
    graph_serves_scope_fields,
    scope_fields_enabled,
)
from app.services.permissions.structure_generation import (
    UNSAFE_KEY,
    ScopeGenerationConflict,
    new_unsafe_mark,
)
from app.utils.error_class import classify_error, level_for
from app.utils.time_conversion import get_epoch_timestamp_in_ms

_T = TypeVar("_T")

#: Tries of one unsafe mark written after a write that could not be undone.
_MARK_ATTEMPTS = 3

# An ArangoDB write-write conflict (1200) clears only once the other transaction
# commits, and an indexing stream transaction can hold a record for seconds. So
# the waits are 0.5, 1, 2, 4, 4s, each +/-20% so colliding writers drift apart:
# 9.2s to 13.8s across six attempts. Neo4j deadlocks share the schedule.
_RETRY_ATTEMPTS = 6
_RETRY_BASE_DELAY = 0.5
_RETRY_MAX_DELAY = 4.0
_RETRY_JITTER = 0.2


# A transaction that ran out of time cost a whole transaction timeout (120 s by default on Neo4j). A decorated
# write gets one more attempt, if the run's budget (run_context.GraphTimeoutBudget) has one left, after a wait
# long enough for a competing writer (indexing on the same nodes) to commit; the retried attempt's transactions
# run under a 30 s limit, so a store that is still busy fails it in seconds, not minutes.
_TIMEOUT_ATTEMPTS = 2
_TIMEOUT_RETRY_DELAY = 5.0
_RETRY_TRANSACTION_TIMEOUT = 30.0


def _retry_delay(failed_attempt: int) -> float:
    """Seconds to wait after the failed attempt with this 0-based number."""
    nominal = min(_RETRY_MAX_DELAY, _RETRY_BASE_DELAY * (2 ** failed_attempt))
    return nominal * random.uniform(1 - _RETRY_JITTER, 1 + _RETRY_JITTER)


def _timeout_delay() -> float:
    """Seconds to wait before running a timed-out transaction again."""
    return _TIMEOUT_RETRY_DELAY * random.uniform(1 - _RETRY_JITTER, 1 + _RETRY_JITTER)


async def wait_out_timeout() -> None:
    """The wait before a timed-out transaction runs again."""
    await asyncio.sleep(_timeout_delay())


# How often a caller that retries a write conflict itself writes one record again: as often as the decorator would.
CONFLICT_RETRIES = _RETRY_ATTEMPTS - 1


async def wait_out_conflict(failed_attempt: int = 0) -> None:
    """The wait before a write that lost a write conflict runs again. Records written again in a smaller transaction wait
    the first step of the retry schedule: the smaller transaction is what gets through, not a longer wait."""
    await asyncio.sleep(_retry_delay(failed_attempt))


def mark_conflict_retries_spent(exception: Exception) -> None:
    """Notes on a conflict that it was already retried in place ``CONFLICT_RETRIES`` times, so that ``retry_on_deadlock``
    raises it instead of running the whole call, with what it committed, again."""
    exception.conflict_retries_spent = True  # type: ignore[attr-defined]


def _runs_again(instance: object, exception: Exception) -> bool:
    return _is_retryable(instance, exception) and not getattr(exception, "conflict_retries_spent", False)


def take_timeout_retry() -> bool:
    """Claim one retry of a timed-out write from the run's budget (or the outermost write's, outside a run)."""
    budget = current_timeout_budget()
    return budget is not None and budget.take()


def retried_transaction_timeout() -> contextlib.AbstractContextManager[None]:
    """The shorter server-side limit a retried write's transactions run under."""
    return transaction_timeout_limit(_RETRY_TRANSACTION_TIMEOUT)


@contextlib.contextmanager
def retries_timeouts(*, explicit: bool | None = None) -> Iterator[None]:
    """Marks a block whose timed-out writes the caller writes again, so a handler inside it logs one as a warning.
    *explicit* is what the block's transaction asked for, so the handler classifies its timeout as the caller does."""
    token = _RETRIES_TIMEOUTS.set(True)
    explicit_token = _RETRIED_EXPLICIT.set(explicit)
    try:
        yield
    finally:
        _RETRIED_EXPLICIT.reset(explicit_token)
        _RETRIES_TIMEOUTS.reset(token)


def ensure_written(result: bool | None, what: str) -> None:
    """Raise GraphWriteError when a write answered False instead of raising
    (ArangoDB's batch_upsert_nodes does, on a document it refused), so the
    transaction around it rolls back rather than committing the rest."""
    if not result:
        raise GraphWriteError(f"The graph database did not save {what}")


# "[1200]" is how a batch reports one, e.g. "[1200] timeout waiting to lock key".
_WRITE_CONFLICT = re.compile(r'write-write conflict|"errorNum"\s*:\s*1200\b|\[1200\]')


def is_write_conflict(exception: Exception) -> bool:
    """An ArangoDB write-write conflict (errorNum 1200): another transaction wrote
    the same document; running the whole transaction again is the remedy."""
    return error_text_matches(exception, _WRITE_CONFLICT)


# The Neo4j conflicts with a concurrent writer that a re-run resolves.
_NEO4J_CONFLICTS = ("DeadlockDetected", "LockAcquisitionTimeout")


def _names_deadlock(exception: BaseException) -> bool:
    exception_str = str(exception)
    if NEO4J_AVAILABLE and TransientError and isinstance(exception, TransientError):
        return any(conflict in exception_str for conflict in _NEO4J_CONFLICTS)

    return "TransientError" in type(exception).__name__ and any(
        conflict in exception_str for conflict in _NEO4J_CONFLICTS
    )


def _is_deadlock_error(exception: Exception) -> bool:
    """
    Check if exception is a Neo4j deadlock error, or was raised because of one:
    the driver answers each statement after the deadlock with "Transaction
    failed", raised from it.
    Module-level function used by both the decorator and GraphDataStore.
    """
    seen: set[int] = set()
    error: BaseException | None = exception
    while error is not None and id(error) not in seen:
        if _names_deadlock(error):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


is_transient_conflict = _is_deadlock_error


def ends_explicit_transaction(exception: BaseException) -> bool:
    """A failure the Neo4j server or driver reported. The explicit transaction
    it was raised in runs no further statement, so going on after it only moves
    the failure to the next one."""
    return (NEO4J_AVAILABLE and isinstance(exception, (Neo4jError, DriverError))) or isinstance(
        exception, GraphMemoryLimitError
    )


def _is_retryable(instance: object, exception: Exception) -> bool:
    """A Neo4j deadlock, or a failure the instance's data store calls transient
    (an ArangoDB write-write conflict, which never says "deadlock")."""
    if _is_deadlock_error(exception):
        return True
    store = getattr(instance, "data_store_provider", None)
    # `is True`: a mocked provider answers with a truthy mock, which is not a yes.
    return isinstance(store, DataStoreProvider) and store.is_transient_error(exception) is True


# True inside a ``GraphDataStore.transaction`` block of this task (``in_store_transaction``).
_OPEN_TRANSACTION: contextvars.ContextVar[bool] = contextvars.ContextVar("graph_store_open_transaction", default=False)


def in_store_transaction() -> bool:
    """Whether this task is inside a store transaction: a write that opens another one now holds two connections."""
    return _OPEN_TRANSACTION.get()


def is_timeout(instance: object, exception: BaseException, *, explicit: bool | None = None) -> bool:
    """Whether the instance's data store says this failure is a transaction that ran out of
    time and rolled back whole (``is_transaction_timeout``), and not a conflict, which keeps
    its own budget. *explicit* is what the failed block passed to ``transaction``: a block that
    asked for a real transaction rolled back whole even where transactions are off by default."""
    store = getattr(instance, "data_store_provider", None)
    return (
        isinstance(store, DataStoreProvider) and isinstance(exception, Exception)
        and not _is_retryable(instance, exception)
        and store.is_transaction_timeout(exception, explicit=explicit) is True
    )


def _error_kind(error: BaseException) -> str:
    """The error's type and the store's code, never its text: a driver's message carries the query's keys and values."""
    code = getattr(error, "code", None)
    return f"{type(error).__name__} {code}" if isinstance(code, str | int) else type(error).__name__


def is_retryable(instance: object, exception: Exception) -> bool:
    """Whether retry_on_deadlock retries this failure of a method of ``instance`` (attempts left or not)."""
    return _is_retryable(instance, exception)


# False while retry_on_deadlock still has an attempt left after the current one.
_ON_LAST_ATTEMPT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "retry_on_deadlock_on_last_attempt", default=True
)
# True inside a block whose caller writes a timed-out write again (the decorator with a timeout attempt left,
# or on_new_records' slice loop); whether it does also depends on the run's budget.
_RETRIES_TIMEOUTS: contextvars.ContextVar[bool] = contextvars.ContextVar("retries_graph_timeouts", default=False)
# What the transaction of the innermost retries_timeouts block asked for; the decorator does not know its own.
_RETRIED_EXPLICIT: contextvars.ContextVar[bool | None] = contextvars.ContextVar("retried_graph_explicit", default=None)


def will_retry(instance: object, exception: Exception) -> bool:
    """Whether the retry_on_deadlock call this runs in will run again after this
    failure. A handler inside one logs such a failure as a warning: the decorator
    reports each retry, and an error there alerted on syncs that then succeeded."""
    if _is_retryable(instance, exception):
        return _runs_again(instance, exception) and not _ON_LAST_ATTEMPT.get()
    budget = current_timeout_budget()
    return _RETRIES_TIMEOUTS.get() and budget is not None and budget.retries > 0 and is_timeout(
        instance, exception, explicit=_RETRIED_EXPLICIT.get()
    )


def _timeout_will_retry(store: DataStoreProvider, exception: Exception) -> bool:
    """``will_retry`` for a timeout, asked by the store whose transaction failed rather than by the object
    whose method is retried: that caller warns for the retry, and logs an error when none is left."""
    budget = current_timeout_budget()
    return (
        _RETRIES_TIMEOUTS.get() and budget is not None and budget.retries > 0
        and not _is_deadlock_error(exception)
        and store.is_transient_error(exception) is not True
        and store.is_transaction_timeout(exception, explicit=_RETRIED_EXPLICIT.get()) is True
    )


def _retry_reports_conflict(exception: Exception) -> bool:
    """Whether the retry_on_deadlock call this runs in reports this conflict itself. Only a Neo4j
    deadlock or lock timeout with an attempt left: the decorator retries that one whatever it
    decorates, and warns for each retry, so the transaction's own "hit a write conflict" line is
    INFO. Every other conflict (no retried call around it, its last attempt, or one the decorator
    retries only for some stores) keeps that line at WARNING."""
    return not _ON_LAST_ATTEMPT.get() and _is_deadlock_error(exception)


def _one_work(fn: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
    """Runs ``fn`` (a retrying runner) as one unit of work (``grant_locks.retried_work``): a grant lock an attempt lost is taken first by
    the next attempt only."""
    @functools.wraps(fn)
    async def run(*args: Any, **kwargs: Any) -> _T:  # noqa: ANN401
        with retried_work():
            return await fn(*args, **kwargs)
    run.__wrapped__ = getattr(fn, "__wrapped__", fn)  # type: ignore[attr-defined]      # the undecorated function, as before
    return run


def retry_on_deadlock(max_retries: int = _RETRY_ATTEMPTS, *, timeout_attempts: int = _TIMEOUT_ATTEMPTS):
    """
    Decorator that retries an async function on deadlocks and write conflicts,
    and on a transaction that ran out of time.

    When one is detected, the entire function is re-executed from scratch,
    which naturally creates a fresh transaction on retry. Besides Neo4j's
    deadlock error, it retries whatever the decorated object's
    ``data_store_provider`` reports as transient, and, on a budget of its own,
    what it reports as a transaction timeout.

    Waits between attempts follow ``_retry_delay``: about 11.5s in all by default.
    A timeout is retried only while the run's ``GraphTimeoutBudget`` has a retry
    left (two per run, shared by every write and attempt): it waits
    ``_timeout_delay`` first, and the retried attempt's transactions run under
    ``_RETRY_TRANSACTION_TIMEOUT``. The outermost decorated call outside a run
    binds a budget of its own, so a conflict rerun never resets it.

    Args:
        max_retries: Maximum number of attempts on conflicts (default: 6)
        timeout_attempts: Maximum number of attempts on timeouts (default: 2);
            1 for a method that retries its timeouts itself

    Usage:
        @retry_on_deadlock()
        async def on_new_records(self, records):
            async with self.data_store_provider.transaction() as tx_store:
                # transaction code here
                pass
    """
    if max_retries < 1:
        raise ValueError("max_retries must be at least 1")
    if timeout_attempts < 1:
        raise ValueError("timeout_attempts must be at least 1")
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            logger = logging.getLogger(func.__module__)
            instance = args[0] if args else None
            own_budget = bind_timeout_budget(GraphTimeoutBudget()) if current_timeout_budget() is None else None
            # Called inside a block that writes its timed-out writes again: that block retries, from outside the
            # transaction the timeout ended, so a retry here would only fail in it.
            outer_retries = _RETRIES_TIMEOUTS.get()
            timeout_tries = 1 if outer_retries else timeout_attempts
            attempt = timeouts = 0
            try:
                while True:
                    last_attempt = _ON_LAST_ATTEMPT.set(attempt == max_retries - 1)
                    retrying = _RETRIES_TIMEOUTS.set(outer_retries or timeouts < timeout_tries - 1)
                    try:
                        with retried_transaction_timeout() if timeouts else contextlib.nullcontext():
                            return await func(*args, **kwargs)
                    except Exception as e:
                        if _is_retryable(instance, e):
                            if not _runs_again(instance, e):
                                raise
                            if attempt < max_retries - 1:
                                backoff = _retry_delay(attempt)
                                logger.warning(
                                    f"Deadlock or write conflict in {func.__name__} "
                                    f"(attempt {attempt + 1}/{max_retries}), "
                                    f"retrying in {backoff:.1f}s: {_error_kind(e)}"
                                )
                                attempt += 1
                                await asyncio.sleep(backoff)
                                continue
                            logger.error(
                                f"Deadlock or write conflict persists in {func.__name__} "
                                f"after {max_retries} attempts: {_error_kind(e)}"
                            )
                        elif timeout_tries > 1 and is_timeout(instance, e):
                            if timeouts < timeout_tries - 1 and take_timeout_retry():
                                timeouts += 1
                                logger.warning(
                                    f"Graph transaction timed out in {func.__name__} "
                                    f"(attempt {timeouts}/{timeout_tries}), retrying: {_error_kind(e)}"
                                )
                                await wait_out_timeout()
                                continue
                            logger.error(
                                f"Graph transaction timed out in {func.__name__}, no retry left: {_error_kind(e)}"
                            )
                        raise
                    finally:
                        _RETRIES_TIMEOUTS.reset(retrying)
                        _ON_LAST_ATTEMPT.reset(last_attempt)
            finally:
                if own_budget is not None:
                    reset_timeout_budget(own_budget)
        return _one_work(wrapper)
    return decorator

read_collections = [
    collection.value for collection in CollectionNames
]

write_collections = [
    collection.value for collection in CollectionNames
]

# a grant from one of these to one of those is what keeps an external collaborator's app membership (reap_stale_external_app_relations): a user's
# or person's own, or a group's, role's or team's for its members
_GRANT_HOLDERS = frozenset({CollectionNames.USERS.value, CollectionNames.PEOPLE.value})
_GRANT_VIAS = frozenset({CollectionNames.GROUPS.value, CollectionNames.ROLES.value, CollectionNames.TEAMS.value})
_GRANTED = frozenset({CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value})
_REAPER_GRANT_TARGETS = _GRANTED | _GRANT_VIAS

_REGRANT_ATTEMPTS = 3


def _ends(e: dict) -> tuple[str | None, str | None, str | None, str | None]:
    if "_from" in e:
        fc, fi = e["_from"].split("/", 1)
        tc, _, ti = e.get("_to", "").partition("/")
        return fc, fi, tc, ti
    return e.get("from_collection"), e.get("from_id"), e.get("to_collection"), e.get("to_id")


def _counted_grants(edges: list[dict]) -> list[tuple[str, str, str, str]]:
    """The grants of a write the reaper counts, ``(holder collection, holder, target collection, target)``, sorted (the order locks are taken in)."""
    return sorted({(fc, fi, tc, ti) for fc, fi, tc, ti in map(_ends, edges) if fi and ti and (
        (fc in _GRANT_HOLDERS and tc in _REAPER_GRANT_TARGETS) or (fc in _GRANT_VIAS and tc in _GRANTED))})


def _person_of(doc: dict | None) -> Person | None:
    if not doc:
        return None
    # the person is the bound org's: the grant writing it and the reaper both run for that org
    return Person(email=doc.get("email"), source_key=doc.get("sourceKey"), org_id=bound_org_id(), full_name=doc.get("fullName"))


def _from_moved(e: dict, moved: dict[str, str]) -> dict:
    fc, fi, _, _ = _ends(e)
    if fc != CollectionNames.PEOPLE.value or fi not in moved:
        return e
    return {**e, "_from": f"{fc}/{moved[fi]}"} if "_from" in e else {**e, "from_id": moved[fi]}


# ---- the only handle the store has on the provider --------------------------------------------------------------------------
# `GraphTransactionStore.graph_provider` is this proxy. A read goes through. Anything else must happen inside a store method that
# is classified (structural, with how to find its connector, or harmless): those are wrapped at the bottom of this module and set
# `_CLASSIFIED_SCOPE`. A provider write reached from anywhere else (an unlisted method, a helper given the provider, an alias, a
# bound method, `getattr`, the raw client) finds no scope and raises `UnclassifiedProviderWrite`, in production too: which connector it
# touches is not known, so nothing could fence it or say what it changed. The scope is read when the attribute is fetched:
# a bound method fetched inside a classified method and called after it returned is not seen (a limit; the guard test over the store's source
# and review keep that shape out).
_CLASSIFIED_SCOPE: contextvars.ContextVar[str | None] = contextvars.ContextVar("graph_store_classified_scope", default=None)
_READ_PREFIXES = ("get_", "find_", "read_", "is_", "opens_", "has_", "count_", "list_", "filter_")
_WRITE_WORDS = ("or_create", "or_insert", "or_update", "and_create", "and_delete", "and_update", "and_set", "upsert", "ensure",
                "create", "delete", "remove", "insert", "replace")
_RAW_CLIENTS = frozenset({"client", "http_client"})
_RAW_ACCESS = _RAW_CLIENTS | {"execute_query", "execute_aql", "execute"}


# Why a source waits for everything to be sent again. While any of them is set, no start-up check opens it.
RESYNC_FIELDS = ("closedForResync", "resyncRequired", "resyncReason")

class UnclassifiedProviderWrite(RuntimeError):
    """A graph write reached the provider from a store method nobody classified as structural or harmless."""


def _is_read(name: str) -> bool:
    return name.startswith(_READ_PREFIXES) and not any(w in name for w in _WRITE_WORDS)


class _GuardedProvider:
    __slots__ = ("_provider",)

    def __init__(self, provider: IGraphDBProvider) -> None:
        object.__setattr__(self, "_provider", provider)

    def __getattr__(self, name: str):  # noqa: ANN204
        attr = getattr(self._provider, name)
        if name in ("logger",) or (not callable(attr) and name not in _RAW_ACCESS) or (_is_read(name) and name not in _RAW_ACCESS):
            return attr
        if name not in _RAW_ACCESS and _CLASSIFIED_SCOPE.get() is not None:
            return attr
        raise UnclassifiedProviderWrite(f"graph_provider.{name} is a write reached outside a classified store method: call it through a "
                                        "GraphTransactionStore method classified as structural or harmless")

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self._provider, name, value)


class StructuralMarks(set):
    """The connectors a transaction changed structurally. ``add(connector, root)`` says the change reaches only the subtree of one record
    (its own place, inheritance, group, rule or first/last grant); ``add(connector)`` says it reaches the connector as a whole (a delete, a
    group, a writer that names no node). One whole-connector change makes the connector's change a whole one, whatever else was added.
    ``removes`` says the change only removed records or groups for good; ``kept`` holds the connectors anything else was written under, moved
    structure or not."""

    def __init__(self) -> None:
        super().__init__()
        self.roots: dict[str, set[str]] = {}
        self.whole: set[str] = set()
        self.kept: set[str] = set()

    def add(self, connector: str, root: str | None = None, *, removes: bool = False) -> None:  # type: ignore[override]
        super().add(connector)
        if not removes:
            self.kept.add(connector)
        if root is None:
            self.whole.add(connector)
        else:
            self.roots.setdefault(connector, set()).add(root)

    def update(self, *others) -> None:  # noqa: ANN002
        for connectors in others:
            for connector in connectors:
                self.add(connector)

    def clear(self) -> None:
        super().clear()
        self.roots.clear()
        self.whole.clear()
        self.kept.clear()

    def only_removed(self, connector: str) -> bool:
        """Whether this transaction removed something under the connector and wrote nothing else there."""
        return connector in self and connector not in self.kept

    def subtree_roots(self, connector: str) -> set[str] | None:
        """The roots whose subtrees were changed; None when the change reaches more than subtrees."""
        return None if connector in self.whole or not self.roots.get(connector) else set(self.roots[connector])


class GraphTransactionStore(TransactionStore):
    """
    Graph database transaction-aware data store using IGraphDBProvider.
    """

    def __init__(self, graph_provider: IGraphDBProvider, txn: str, *, explicit: bool = False) -> None:
        # The structure bookkeeping (the guarded provider, the reads before and after a structural write, the bump) exists only while the
        # scope fields are on: with them off the store reaches the provider directly and makes no query it did not make before.
        self.tracked = scope_fields_enabled() and graph_serves_scope_fields(graph_provider)
        self.graph_provider = (
            _GuardedProvider(graph_provider) if self.tracked else graph_provider)
        self.txn = txn  # Transaction ID (string) for HTTP provider
        self._looked_for: set[tuple] = set()  # what lock_stored_records has already looked for
        self._started: set[int] = set()  # the record objects whose save has begun in this transaction
        # The org of the processor that opened this transaction, set by it; never taken from a record being saved.
        self.own_org_id: str | None = None
        self.explicit = explicit  # the block runs in one real transaction
        # each person this store upserted, by the id it got: without a transaction, what a grant to one the reaper removed is written to again
        self._people_written: dict[str, Person] = {}
        # The apps (and org) whose grant lock this transaction holds: held to its end, so a later grant statement need not write the lock again.
        # This store's transaction only: a retry opens a new store, and commit and rollback empty it.
        self._app_locks: set[str] = set()
        # The flagged memberships the users a team write adds held before it (_write_team_memberships); a runner that runs the write again
        # passes one set to every attempt, as a retry's snapshot no longer has what a reaper removed.
        self._team_carried: set[tuple[str, str, str]] = set()
        self.logger = graph_provider.logger
        # Lookups whose answer cannot change for the life of the transaction.
        # One batch is 100 records from a single connector, so the record group
        # and the permission users are a handful of objects fetched a hundred
        # times each: measured at 12 graph calls per record, ~5 of them these
        # repeats. The transaction is exactly how long the answers are stable,
        # which makes it the right scope.
        self._memo: dict[tuple, object] = {}
        # Connectors whose structure or permissions this transaction changes (see `_STRUCTURAL_WRITERS`); each gets one bump of
        # its scope generation, in this transaction, at the end of the block.
        self.structural_connectors = StructuralMarks()
        self._connector_of: dict[tuple[str, str], str | None] = {}
        # nodes this transaction created: no stamp can be stale for them, whatever edges it then gives them
        self.new_nodes: set[tuple[str, str]] = set()
        # Patched without a read, as nothing in the patch moves structure: whose they are is asked only when a connector turns out to be gone.
        self.patched_nodes: set[tuple[str, str]] = set()

    async def _connector_of_node(self, collection: str, node_id: str) -> str | None:
        return (await self._connectors_of([(collection, node_id)])).get((collection, node_id))

    async def _connectors_of(self, targets: list[tuple[str, str | None]]) -> dict[tuple[str, str], str]:
        """The connector of each node (collection, id) that has one: one query per collection for the nodes not read yet in this
        transaction. A failed read fails the block (it must not read as "no connector")."""
        want: dict[str, list[str]] = {}
        for collection, node_id in targets:
            if node_id and (collection, node_id) not in self._connector_of:
                want.setdefault(collection, []).append(node_id)
        for collection, ids in want.items():
            found = await self.graph_provider.get_nodes_by_field_in(
                collection, "_key", sorted(set(ids)), ["_key", "connectorId"], transaction=self.txn, raise_on_error=True)
            by_id = {str(d.get("_key")): d.get("connectorId") for d in found or [] if isinstance(d, dict)}
            for node_id in set(ids):
                self._connector_of[(collection, node_id)] = by_id.get(node_id)
        return {t: str(c) for t in targets if t[1] and (c := self._connector_of.get((t[0], t[1])))}

    async def _touch(self, targets: list[tuple[str, str | None]], *, subtrees: bool = False, removes: bool = False) -> None:
        """This transaction is about to change the structure under these nodes (collection, id); remember their connectors.
        Resolved now, before a delete removes the node. With ``subtrees`` a record is registered as a root, not its connector as a whole."""
        for (collection, node_id), connector in (await self._connectors_of(targets)).items():
            self.structural_connectors.add(connector, node_id if subtrees and collection == _R else None, removes=removes)

    async def _stored(self, collection: str, ids: list[str]) -> dict[str, dict]:
        """The stored documents of these nodes (the ones that exist), one query; a failed read fails the block."""
        found = await self.graph_provider.get_nodes_by_field_in(
            collection, "_key", sorted(set(ids)), None, transaction=self.txn, raise_on_error=True) if ids else []
        stored = {str(d["_key"]): d for d in found or [] if isinstance(d, dict) and d.get("_key") is not None}
        for node_id, doc in stored.items():
            self._connector_of[(collection, node_id)] = doc.get("connectorId")
        return stored

    async def _structures_of(self, targets: list[tuple[str, str]]) -> dict[tuple[str, str], frozenset]:
        """The hierarchy, group and inherit edges that decide each node's access (never its grants), one query per collection: what an
        idempotent edge writer must have changed for the write to count as structural."""
        by_collection: dict[str, list[str]] = {}
        for collection, node_id in targets:
            by_collection.setdefault(collection, []).append(node_id)
        out: dict[tuple[str, str], frozenset] = {}
        for collection, ids in by_collection.items():
            got = await self.graph_provider.get_structure_of_nodes(collection, sorted(set(ids)), transaction=self.txn, raise_on_error=True)
            out.update({(collection, i): got.get(i, frozenset()) for i in ids})
        return out

    async def flush_scope_generation(self) -> None:
        """Bump the scope generation of every connector touched, once each, inside this transaction (called before the commit,
        so the change and the bump commit together or neither does). Raises when a bump cannot be written, which rolls the
        transaction back. The bump is a classified write of its own (it is the bookkeeping itself).

        A connector that no longer exists has no stamps, so a transaction that only removed what was left under it (records a sync wrote
        late) goes through without a bump. One that also wrote anything else under it, or changed what is there, still fails."""
        from app.services.permissions.structure_generation import (
            ScopeConnectorGone,
            bump_generation_in,
        )

        token = _CLASSIFIED_SCOPE.set("flush_scope_generation")
        try:
            for connector_id in sorted(self.structural_connectors):
                try:
                    await bump_generation_in(self, connector_id, self.structural_connectors.subtree_roots(connector_id))
                except ScopeConnectorGone:
                    patched = (await self._connectors_of(sorted(self.patched_nodes))).values()
                    if not self.structural_connectors.only_removed(connector_id) or connector_id in patched or await self.graph_provider.get_document(
                            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True):
                        raise
        finally:
            _CLASSIFIED_SCOPE.reset(token)
        self.structural_connectors.clear()

    def _memo_put(self, key: tuple, value: object) -> None:
        """Cache positives only. A miss usually means "not created yet", and the
        caller creates it moments later; caching that would hide it."""
        if value is not None:
            self._memo[key] = value

    def _memo_drop(self, key: tuple) -> None:
        """Deleting inside the transaction must not leave a positive behind, or
        the next lookup reports something that is gone."""
        self._memo.pop(key, None)

    def _memo_drop_external_id(self, connector_id: str, external_id: str) -> None:
        """Record lookups are cached per visibility; a change drops every one."""
        for key in [key for key in self._memo if key[:3] == ("record", connector_id, external_id)]:
            del self._memo[key]

    def _memo_forget_record(self, record_id: str) -> None:
        """Drop every cached lookup that resolves to this vertex.

        A move re-upserts the vertex under a new external id, and a delete by key
        removes it without naming its path; either way its old path must stop
        answering with it. on_records_moved retires whatever holds a destination
        path, so a stale hit there deletes a record moved earlier in the batch.
        """
        stale = [
            key for key, value in self._memo.items()
            if key[0] == "record" and getattr(value, "id", None) == record_id
        ]
        for key in stale:
            del self._memo[key]

    def _memo_forget_all_records(self) -> None:
        """For deletes whose victims are not known here by id (whole subtrees)."""
        for key in [key for key in self._memo if key[0] == "record"]:
            del self._memo[key]

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str) -> bool | None:
        return await self.graph_provider.batch_upsert_nodes(nodes, collection, transaction=self.txn)

    async def forget_page_labels(self, org_id: str, record_ids: Collection[str]) -> None:
        """Take the stored labels, with their read time, off these pages' Webpage nodes: a read that could not be kept whole leaves them unknown,
        never the list an earlier read stored (app.models.page_labels). A page with no Webpage node is left as it is."""
        for record_id in record_ids:
            await self.graph_provider.update_node_fields_if(
                record_id, CollectionNames.WEBPAGES.value, {}, (Cond("orgId", EQ, org_id),), transaction=self.txn,
                unset=(PAGE_LABELS_PROPERTY, PAGE_LABELS_READ_AT_PROPERTY),
            )

    async def name_default_knowledge_base(self, user_key: str, kb_key: str, expected: str | None) -> bool:
        """Name ``kb_key`` the user's default knowledge base, only while the name is still ``expected`` (None: none)."""
        return await self.graph_provider.update_node_fields_if_match(
            user_key, CollectionNames.USERS.value, {"defaultKnowledgeBaseId": kb_key},
            {"defaultKnowledgeBaseId": expected}, transaction=self.txn,
        )

    async def lock_app_if_unchanged(self, connector_id: str, expected: dict, *, write_back: bool = False) -> bool:
        """Whether the connector's app document still holds ``expected``. It is write-locked until this transaction ends,
        so a sync cannot start between this check and the commit.

        ``write_back`` writes ``expected`` again. ArangoDB skips an update without attributes, so a transaction that began
        before another holder of the lock committed takes it all the same and goes on reading what was before."""
        return await self.graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, expected if write_back else {}, expected, transaction=self.txn,
        )

    async def set_app_access_limit(self, connector_id: str, access_limit: str | None, permission_model: str | None) -> bool:
        """Write the connector's ``accessLimit`` (None: no limit) and its ``permissionModel`` (None: leave the stored one) in one
        write, and raise when the app document was not written. Both decide who reads the connector's records, so its structure
        generation moves in this transaction. The write is conditional on the limit read here, so one that changes under it is not overwritten.
        A limit of ``NONE`` is left as it is, and False answered: no caller of this lifts it."""
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True)
        current = (app or {}).get("accessLimit")
        if current == AccessLimit.NONE.value and access_limit != current:
            return False
        updates = {"accessLimit": access_limit}
        if permission_model is not None:
            updates["permissionModel"] = permission_model
        if app and app.get("accessCheckPending"):
            updates["accessCheckPending"] = None  # whatever is written now is meant to stay
        await self._write_app_access(connector_id, app, updates, {"accessLimit": current})
        if access_limit is None and is_custom_source(app):
            await self._hide_old_texts(connector_id)
        return True

    async def close_app_until_checked(self, connector_id: str) -> bool:
        """``accessLimit`` NONE with ``accessCheckPending``, in one write: closed until ``reopen_checked_app``. False
        where the connector is closed for good. Nothing is written where it is closed already."""
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True)
        current, pending = (app or {}).get("accessLimit"), (app or {}).get("accessCheckPending")
        if current == AccessLimit.NONE.value:
            return bool(pending)
        await self._write_app_access(connector_id, app, {
            "accessLimit": AccessLimit.NONE.value, "accessCheckPending": True,
        }, {"accessLimit": current, "accessCheckPending": pending})
        return True

    async def close_app_for_resync(self, connector_id: str, marks: dict, expected: dict | None = None) -> bool:
        """``accessLimit`` NONE together with ``marks``, which say why, in one write, also where NONE is there already.
        False, with nothing written, where the app does not hold ``expected``."""
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True)
        if expected and any((app or {}).get(field) != value for field, value in expected.items()):
            return False
        read = {field: (app or {}).get(field) for field in ("accessLimit", "accessCheckPending")}
        await self._write_app_access(connector_id, app, {
            **marks, "accessLimit": AccessLimit.NONE.value, "accessCheckPending": None,
        }, {**read, **(expected or {})})
        return True

    async def reopen_checked_app(self, connector_id: str, permission_model: str, *, only_unshared: bool) -> bool:
        """Lift the NONE that ``close_app_until_checked`` wrote, and no other: False for one that is for good or that
        waits for a resync. With ``only_unshared``, False also where the connector holds groups or org-wide grants by
        now."""
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True)
        closed = {"accessLimit": AccessLimit.NONE.value, "accessCheckPending": True}
        if not app or any(app.get(field) != value for field, value in closed.items()) \
                or any(app.get(field) for field in RESYNC_FIELDS):
            return False
        return await self._lift_none(
            connector_id, app, permission_model, only_unshared=only_unshared, updates={})

    async def reopen_resynced_app(
        self, connector_id: str, permission_model: str, *, only_unshared: bool, restore_id: str | None,
    ) -> bool:
        """End the wait for the resync ``restore_id``, in one write: the marks go, and with them the NONE that was
        written for it. A NONE from before stays. False where the app no longer waits for that resync."""
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True)
        if not app or not app.get("resyncRequired") or app.get("restoreId") != restore_id:
            return False
        done = {"resyncRequired": False, "closedForResync": False}
        if app.get("closedForResync") and app.get("accessLimit") == AccessLimit.NONE.value:
            return await self._lift_none(
                connector_id, app, permission_model, only_unshared=only_unshared, updates={**done, "resyncReason": None})
        await self._write_app_access(
            connector_id, app, done, {"accessLimit": app.get("accessLimit"), "restoreId": restore_id})
        return True

    async def _lift_none(
        self, connector_id: str, app: dict, permission_model: str, *, only_unshared: bool, updates: dict,
    ) -> bool:
        org_id = current_org_id()
        if names_another_org(app, org_id):
            return False
        if only_unshared and (app.get("orgGrantsAllowed") or await self.graph_provider.get_documents_paginated(
            CollectionNames.GROUPS.value, limit=1, filters={"orgId": org_id, "connectorId": connector_id},
            transaction=self.txn, raise_on_error=True,
        )):
            return False
        held = ("accessCheckPending", "orgGrantsAllowed", "restoreId", *RESYNC_FIELDS)
        await self._write_app_access(
            connector_id, app,
            {**updates, "accessLimit": None, "permissionModel": permission_model, "accessCheckPending": None},
            {"accessLimit": AccessLimit.NONE.value, **{field: app.get(field) for field in held}})
        await self._hide_old_texts(connector_id)
        return True

    async def _hide_old_texts(self, connector_id: str) -> None:
        """A custom source opens, and the write of its app holds it: see ``custom_source/old_text.py``."""
        # Here, not above: that package imports this module.
        from app.connectors.sources.custom_source import old_text

        await old_text.hide(self, current_org_id(), connector_id)

    async def _write_app_access(self, connector_id: str, app: dict | None, updates: dict, expected: dict) -> None:
        if "accessLimit" in updates and updates["accessLimit"] is None:
            updates = {**updates, "accessLimitKept": None, "accessLimitHeldBy": None}  # said of the limit that ends here, not of a later one
        ensure_written(
            app is not None and await self.graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, updates, expected, transaction=self.txn,
            ),
            f"the access limit of connector {connector_id}",
        )
        self.structural_connectors.add(connector_id)

    async def set_app_model_under_limit(self, connector_id: str, access_limit: str, permission_model: str) -> bool:
        """Write the ``permissionModel`` of a connector while its ``accessLimit`` is still ``access_limit``, and whether it was
        written: a limit cleared or changed since wrote its own model. Its structure generation moves in this transaction."""
        self.structural_connectors.add(connector_id)
        return await self.graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, {"permissionModel": permission_model},
            {"accessLimit": access_limit}, transaction=self.txn,
        )

    async def lock_record_if_present(self, record_id: str, org_id: str | None) -> bool:
        """Whether the record (of ``org_id``; None: it has none) is still there. It is write-locked until this
        transaction ends, so a delete of it waits for the commit or fails, and sees what this transaction wrote."""
        return await self.graph_provider.update_node_fields_if_match(
            record_id, CollectionNames.RECORDS.value, {}, {"orgId": org_id}, transaction=self.txn,
        )

    async def lock_nodes(self, collection: str, node_ids: Collection[str]) -> None:
        """Hold the nodes until the commit; what is read afterwards is not older than the last holder's commit. May raise
        a write conflict, so it belongs into a transaction that is run again (``IGraphDBProvider.lock_nodes``)."""
        await self.graph_provider.lock_nodes(collection, node_ids, self.txn)

    async def drop_derived_data(self, record_ids: Collection[str]) -> None:
        """Remove what indexing read out of the records' text (``derived_data.drop``)."""
        await derived_data.drop(self.graph_provider, record_ids, self.txn)

    def _ingest_rows(self) -> IngestRows:
        provider = self.graph_provider
        return ingest_rows_for(provider._provider if isinstance(provider, _GuardedProvider) else provider)

    def push_rows(self) -> PushRows:
        """The waiting rows and the persons' doors; its methods take ``txn``."""
        provider = self.graph_provider
        return push_rows_for(provider._provider if isinstance(provider, _GuardedProvider) else provider)

    # A custom source's own rows, written in this transaction (``IngestRows`` says what each does).
    async def lock_ingest_rows(self, org_id: str, connector_id: str, keys: Sequence[RowKey]) -> dict[str, LedgerRow]:
        return await self._ingest_rows().lock_rows(self.txn, org_id, connector_id, keys)

    async def delete_ingest_rows(self, org_id: str, connector_id: str, ids: Sequence[str]) -> int:
        return await self._ingest_rows().delete_rows(self.txn, org_id, connector_id, ids)

    async def delete_ingest_uploads(self, org_id: str, connector_id: str, upload_ids: Sequence[str]) -> int:
        return await self._ingest_rows().delete_uploads(self.txn, org_id, connector_id, upload_ids)

    async def delete_ingest_sessions(self, org_id: str, session_ids: Sequence[str], now_ms: int) -> int:
        return await self._ingest_rows().delete_sessions(self.txn, org_id, session_ids, now_ms)

    async def mark_ingest_rows_unresolved(
        self, org_id: str, connector_id: str, ids: Sequence[str], reason: str
    ) -> int:
        return await self._ingest_rows().mark_unresolved(self.txn, org_id, connector_id, ids, reason)

    async def get_ingest_old_texts(self, org_id: str, connector_id: str, limit: int) -> list[LedgerRow]:
        return await self._ingest_rows().old_texts(self.txn, org_id, connector_id, limit)

    async def save_ingest_rows(self, org_id: str, rows: Sequence[LedgerRow]) -> None:
        await self._ingest_rows().save_rows(self.txn, org_id, rows)

    async def touch_ingest_source(self, org_id: str, connector_id: str, deltas: Mapping[str, int]) -> SourceState | None:
        return await self._ingest_rows().touch_source(self.txn, org_id, connector_id, deltas)

    async def save_ingest_details(self, org_id: str, rows: Sequence[DetailsRow]) -> None:
        await self._ingest_rows().save_details(self.txn, org_id, rows)

    async def add_ingest_uploads(self, org_id: str, rows: Sequence[UploadRow]) -> None:
        await self._ingest_rows().add_uploads(self.txn, org_id, rows)

    async def move_ingest_upload(
        self, org_id: str, connector_id: str, upload_id: str, expect: UploadState, to: UploadState, /,
        **fields: object
    ) -> bool:
        return await self._ingest_rows().move_upload(self.txn, org_id, connector_id, upload_id, expect, to, **fields)

    async def save_ingest_session(self, org_id: str, row: SessionRow) -> None:
        await self._ingest_rows().save_session(self.txn, org_id, row)

    async def set_source_account_state_if(self, account_key: str, state: str, expected: dict) -> bool:
        """Write a source account's ``state``, only while the stored account still holds ``expected``."""
        return await self.graph_provider.update_node_fields_if_match(
            account_key, CollectionNames.SOURCE_ACCOUNTS.value,
            {"state": state, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}, expected, transaction=self.txn,
        )

    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool | None:
        return await self.graph_provider.batch_update_nodes(nodes, collection, transaction=self.txn)

    async def get_record_by_path(self, connector_id: str, path: list[str], external_record_group_id: str) -> dict | None:
        return await self.graph_provider.get_record_by_path(connector_id, path, external_record_group_id, transaction=self.txn)

    async def get_records_by_file_path(self, connector_id: str, path: str) -> list[Record]:
        return await self.graph_provider.get_records_by_file_path(connector_id, path, transaction=self.txn)

    async def get_record_by_key(self, key: str, *, raise_on_error: bool = False) -> Optional[dict]:
        return await self.graph_provider.get_document(
            key, CollectionNames.RECORDS.value, transaction=self.txn, raise_on_error=raise_on_error
        )

    @override
    async def get_code_file_role(self, record_id: str) -> str | None:
        """The stored ``codeFiles.fileRole`` of a code file record; a failed read raises (an outage is not an absence)."""
        doc = await self.graph_provider.get_document(
            record_id, CollectionNames.CODE_FILES.value, transaction=self.txn, raise_on_error=True,
        )
        return (doc or {}).get("fileRole")

    async def get_app_by_id(self, connector_id: str, *, raise_on_error: bool = False) -> Optional[AppMetadata]:
        """Get app metadata by connector ID."""
        doc = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=raise_on_error,
        )
        return AppMetadata.from_db_document(doc) if doc else None

    async def get_record_by_external_id(
        self, connector_id: str, external_id: str, visibility: RecordVisibility = RecordVisibility.ALL,
        *, raise_on_error: bool = False,
    ) -> Optional[Record]:
        # Sync decides create-or-update on this answer; hiding a trashed record
        # would mint a second record for the same source item.
        #
        # Every record in a folder asks for the same parent. The first one
        # creates it, and without this the other ninety-nine each pay a round
        # trip to rediscover it.
        key = ("record", connector_id, external_id, visibility)
        if key in self._memo:
            return self._memo[key]  # type: ignore[return-value]
        value = await self.graph_provider.get_record_by_external_id(
            connector_id, external_id, transaction=self.txn, visibility=visibility,
            **({"raise_on_error": True} if raise_on_error else {}),
        )
        self._memo_put(key, value)
        return value

    async def get_records_by_external_ids(
        self, connector_id: str, external_ids: list[str], visibility: RecordVisibility = RecordVisibility.ALL,
    ) -> dict[str, Record]:
        found = await self.graph_provider.get_records_by_connector_external_ids(
            connector_id, list(external_ids), transaction=self.txn, visibility=visibility,
        )
        for external_id in dict.fromkeys(external_ids):
            self._memo_put(("record", connector_id, external_id, visibility), found.get(external_id))
        return found

    async def get_record_by_external_revision_id(self, connector_id: str, external_revision_id: str) -> Optional[Record]:
        return await self.graph_provider.get_record_by_external_revision_id(connector_id, external_revision_id, transaction=self.txn)

    async def get_records_by_status(
        self,
        org_id: str,
        connector_id: str,
        status_filters: list[str],
        limit: Optional[int] = None,
        record_group_id: Optional[str] = None,
        is_placeholder: Optional[bool] = None,
        after_key: Optional[str] = None,
        exclude_statuses: Optional[list[str]] = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Get records by status. Returns properly typed Record instances.

        An empty list means no record matched. A listing that could not be read
        raises GraphQueryError - callers must not read that as "nothing found".
        """
        return await self.graph_provider.get_records_by_status(
            org_id,
            connector_id,
            status_filters,
            limit,
            transaction=self.txn,
            record_group_id=record_group_id,
            is_placeholder=is_placeholder,
            after_key=after_key,
            exclude_statuses=exclude_statuses,
            visibility=visibility,
        )

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> Optional[RecordGroup]:
        key = ("record_group", connector_id, external_id)
        if key in self._memo:
            return self._memo[key]  # type: ignore[return-value]
        value = await self.graph_provider.get_record_group_by_external_id(connector_id, external_id, transaction=self.txn)
        self._memo_put(key, value)
        return value

    async def take_back_kept_record_group(self, group_id: str) -> bool:
        return await self.graph_provider.take_back_kept_record_group(group_id, transaction=self.txn)

    async def find_slack_burst_record_by_ts(
        self,
        connector_id: str,
        channel_id: str,
        ts: str,
    ) -> Optional[Record]:
        """Find the Slack burst MessageRecord whose startTs <= ts <= endTs."""
        return await self.graph_provider.find_slack_burst_record_by_ts(
            connector_id, channel_id, ts, transaction=self.txn
        )

    async def get_slack_message_records_in_span(
        self,
        connector_id: str,
        external_group_id: str,
        start_ms: int,
        end_ms: int,
    ) -> list[Record]:
        return await self.graph_provider.get_slack_message_records_in_span(
            connector_id, external_group_id, start_ms, end_ms, transaction=self.txn
        )

    async def get_file_record_by_id(self, id: str) -> Optional[FileRecord]:
        return await self.graph_provider.get_file_record_by_id(id, transaction=self.txn)

    async def get_record_group_by_id(self, id: str) -> Optional[RecordGroup]:
        # Both providers return the raw document.
        doc = await self.graph_provider.get_record_group_by_id(id, transaction=self.txn)
        return RecordGroup.from_arango_base_record_group(doc) if doc else None

    async def create_record_groups_relation(self, child_id: str, parent_id: str) -> None:
        """
        Create BELONGS_TO edge from child record group to parent record group.

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.create_record_groups_relation(child_id, parent_id, transaction=self.txn)

    async def get_user_by_email(
        self, email: str, *, raise_on_error: bool = False, org_id: str,
    ) -> Optional[User]:
        # Every record in a batch carries the same owner, so this is the same
        # lookup a hundred times over. Users are not created inside a record
        # transaction, so the answer cannot go stale within it.
        key = ("user_email", email, org_id)
        if key in self._memo:
            return self._memo[key]  # type: ignore[return-value]
        value = await self.graph_provider.get_user_by_email(
            email, transaction=self.txn, raise_on_error=raise_on_error, org_id=org_id
        )
        self._memo_put(key, value)
        return value

    async def get_users_by_emails(
        self, emails: list[str], *, raise_on_error: bool = False, org_id: str,
    ) -> dict[str, User]:
        """The members for ``emails`` (lowercased keys), one provider call for the addresses the memo lacks."""
        wanted = list(dict.fromkeys(e.lower() for e in emails if e))
        keys = {e: ("user_email", e, org_id) for e in wanted}
        found = {e: self._memo[k] for e, k in keys.items() if k in self._memo}
        missing = [e for e in wanted if e not in found]
        if missing:
            got = await self.graph_provider.get_users_by_emails(
                missing, transaction=self.txn, raise_on_error=raise_on_error, org_id=org_id
            )
            for e in missing:
                self._memo_put(keys[e], got.get(e))
                if got.get(e) is not None:
                    found[e] = got[e]
        return found

    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, *, raise_on_error: bool = False
    ) -> Optional[User]:
        return await self.graph_provider.get_user_by_source_id(
            source_user_id, connector_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_app_user_by_email(self, email: str, connector_id: str) -> Optional[AppUser]:
        return await self.graph_provider.get_app_user_by_email(email, connector_id, transaction=self.txn)

    async def get_record_owner_source_user_email(
        self, record_id: str, *, raise_on_error: bool = False
    ) -> str | None:
        return await self.graph_provider.get_record_owner_source_user_email(
            record_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None
    ) -> Optional[User]:
        scope = {} if org_id is None else {"org_id": org_id}
        return await self.graph_provider.get_user_by_user_id(user_id, raise_on_error=raise_on_error, transaction=self.txn, **scope)

    async def delete_record_by_key(self, key: str) -> None:
        self._memo_forget_record(key)
        # The node with its edges: on Neo4j that is the same single DETACH DELETE,
        # and on ArangoDB the edges no longer dangle after the record is gone.
        result = await self.graph_provider.delete_nodes_and_edges(
            [key],
            CollectionNames.RECORDS.value,
            graph_name="knowledgeGraph",
            transaction=self.txn,
        )
        # A code file's blocks hang off it by recordId, not by an edge, so removing
        # the record vertex alone strands the whole file's symbol projection. After
        # the record, so a write that fails here cannot leave the record live.
        await self.graph_provider.delete_blocks_for_records([key], transaction=self.txn)
        return result

    async def delete_record_by_external_id(
        self, connector_id: str, external_id: str, user_id: str | None = None, *, soft_delete: bool = False,
    ) -> dict | None:
        self._memo_drop_external_id(connector_id, external_id)
        return await self.graph_provider.delete_record_by_external_id(
            connector_id, external_id, user_id, transaction=self.txn, soft_delete=soft_delete
        )

    async def remove_user_access_to_record(self, connector_id: str, external_id: str, user_id: str) -> None:
        return await self.graph_provider.remove_user_access_to_record(connector_id, external_id, user_id, transaction=self.txn)

    async def remove_user_access_to_connector(self, connector_id: str, user_id: str) -> int:
        return await self.graph_provider.remove_user_access_to_connector(connector_id, user_id, transaction=self.txn)

    async def remove_grants_on_records_owned_by(
        self, connector_id: str, owner_ids: list[str], owned_group_ids: list[str] | None = None,
    ) -> int:
        return await self.graph_provider.remove_grants_on_records_owned_by(
            connector_id, owner_ids, owned_group_ids, transaction=self.txn,
        )

    async def get_records_owned_by(
        self, connector_id: str, owner_ids: list[str], owned_group_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return await self.graph_provider.get_records_owned_by(connector_id, owner_ids, owned_group_ids, transaction=self.txn)

    async def get_people_by_emails(self, emails: list[str], org_id: str) -> dict[str, list[str]]:
        return await self.graph_provider.get_people_by_emails(emails, org_id, transaction=self.txn)

    async def get_record_group_grantees(self, connector_id: str, external_group_ids: list[str]) -> dict[str, list[str]]:
        return await self.graph_provider.get_record_group_grantees(connector_id, external_group_ids, transaction=self.txn)

    async def get_user_granted_records(self, connector_id: str, user_id: str) -> list[dict[str, Any]]:
        return await self.graph_provider.get_user_granted_records(connector_id, user_id, transaction=self.txn)

    async def delete_edge(self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str) -> None:
        return await self.graph_provider.delete_edge(from_id, from_collection, to_id, to_collection, collection, transaction=self.txn)

    async def delete_nodes(self, keys: list[str], collection: str) -> None:
        if collection == CollectionNames.RECORDS.value:
            for key in keys:
                self._memo_forget_record(key)
        return await self.graph_provider.delete_nodes(keys, collection, transaction=self.txn)

    async def delete_edges_from(self, from_id: str, from_collection: str, collection: str) -> None:
        return await self.graph_provider.delete_edges_from(from_id, from_collection, collection, transaction=self.txn)

    async def delete_edges_to(self, to_id: str, to_collection: str, collection: str) -> int:
        return await self.graph_provider.delete_edges_to(to_id, to_collection, collection, transaction=self.txn)

    async def _write_grant(self, edges: list[dict], collection: str, write: Callable[..., Awaitable[_T]]) -> _T:
        """Writes ``edges`` with ``write``. In a transaction the statement that writes the grants the external-collaborator reaper counts first
        holds their apps' locks shared until the transaction ends (``lock_grants``; the reaper holds an app's lock exclusively before it
        decides, ``common.grant_locks``), so a reaper either waits for this grant to commit and sees it, or decided before the grant existed."""
        grants = _counted_grants(edges) if collection == CollectionNames.PERMISSION.value else []
        if not grants:
            return await write(edges)
        if self.explicit:
            teams = [g for g in grants if g[2] == CollectionNames.TEAMS.value and g[0] in _GRANT_HOLDERS]
            if not teams:
                return await write(edges, lock_grants=grants, lock_held=self._app_locks)
            return await self._write_team_memberships(teams, lambda: write(edges, lock_grants=grants, lock_held=self._app_locks))
        held = await self.graph_provider.lock_external_app_memberships(grants, transaction=self.txn)
        return await self._write_grant_alone(edges, grants, held, write)

    def share_team_reads(self, carried: set[tuple[str, str, str]]) -> None:
        """Use ``carried`` for what this transaction's team writes read: a runner passes one set to every attempt of a call."""
        self._team_carried = carried

    async def _write_team_memberships(self, teams: list[tuple[str, str, str, str]], write: Callable[[], Awaitable[_T]]) -> _T:
        """A team's membership is written outside a sync (create_team, update_team), so no membership step follows it. It waits for any
        reaper of the org's apps (the org's lock), and one may have removed a flagged membership of an added user meanwhile, which the
        team's grants keep once this commits. The added users' flagged memberships are read before the write and again after it, with the
        lock held; one gone that a chain keeps is made again in this transaction. Team writes are few and small; no other grant pays this."""
        self._team_carried.update(await self.graph_provider.lock_external_app_memberships(teams, transaction=self.txn, lock=False))
        result = await write()
        if self._team_carried:
            now = set(await self.graph_provider.lock_external_app_memberships(teams, transaction=self.txn, lock=False))
            gone = sorted(self._team_carried - now)
            if gone:
                await self._make_again(await self.graph_provider.external_memberships_kept(gone, transaction=self.txn))
        return result

    async def _make_again(self, memberships: list[tuple[str, str, str]], failure: Exception | None = None) -> None:
        """Makes each flagged membership (principal collection, principal, app) again, create-only, every one attempted whatever another raised;
        then raises ``failure`` when given, else the first repair that failed, the number of failed repairs noted on it."""
        failed: list[Exception] = []
        for coll, key, app in memberships:
            try:
                await self.ensure_app_membership(key, coll, app, is_external=True)
            except Exception as e:      # every membership is attempted; the failures are raised below
                failed.append(e)
        raised = failure or (failed[0] if failed else None)
        if raised is None:
            return
        if failed:
            raised.add_note(f"{len(failed)} of {len(memberships)} app memberships could not be made again")
        raise raised

    async def _write_grant_alone(self, edges: list[dict], grants: list[tuple[str, str, str, str]], held: list[tuple[str, str, str]],
                                 write: Callable[..., Awaitable[_T]]) -> _T:
        """Without a transaction each statement commits alone, so the lock orders nothing: the reaper may remove, between the lock and the grant, a
        person (the grant's edge then finds no node) or a membership the grant keeps. Both are looked for after the write and made again.
        shortcut: auto-commit gives no isolation, so a reaper that runs again in between wins again; explicit transactions (the default) do not need this."""
        people = sorted({hi for hc, hi, _, _ in grants if hc == CollectionNames.PEOPLE.value})
        known = {k: self._people_written.get(k) or _person_of(await self.graph_provider.get_document(
            k, CollectionNames.PEOPLE.value, transaction=self.txn, raise_on_error=True)) for k in people}
        for _ in range(_REGRANT_ATTEMPTS):
            result = await write(edges)
            try:
                gone = [k for k in known if not await self.graph_provider.get_document(
                    k, CollectionNames.PEOPLE.value, transaction=self.txn, raise_on_error=True)]
                kept = None if gone else set(await self.graph_provider.lock_external_app_memberships(grants, transaction=self.txn))
            except Exception as failure:      # the grant is committed: every membership it keeps is made again (create-only), then the failure raised
                await self._make_again(sorted(held), failure)
                raise
            if kept is not None:
                await self._make_again(sorted(set(held) - kept))
                return result
            moved = {k: await self._person_again(known[k]) for k in gone}
            edges = [_from_moved(e, moved) for e in edges]
            known = {moved.get(k, k): p for k, p in known.items()}
            grants = sorted({(hc, moved.get(hi, hi) if hc == CollectionNames.PEOPLE.value else hi, tc, ti) for hc, hi, tc, ti in grants})
            held = [(c, moved.get(k, k) if c == CollectionNames.PEOPLE.value else k, a) for c, k, a in held]
        raise GraphWriteError("the people of a grant were removed while it was written")

    async def _person_again(self, person: Person | None) -> str:
        """The id of a person created again from what was known of one the reaper removed."""
        key = None
        if person is not None and person.org_id:
            again = Person(email=person.email, source_key=person.source_key, org_id=person.org_id, full_name=person.full_name)
            key = (await self.upsert_person_by_email(again, raise_on_error=True) if again.email
                   else await self.upsert_person_by_source_key(again, raise_on_error=True) if again.source_key else None)
        if not key:
            raise GraphWriteError("a person of a grant was removed while it was written and cannot be created again")
        return key

    async def replace_edges_to(self, to_id: str, to_collection: str, edges: list[dict], collection: str) -> None:
        await self._write_grant(edges, collection, lambda es, **lock: self.graph_provider.replace_edges_to(to_id, to_collection, es, collection, transaction=self.txn, **lock))

    async def replace_record_permissions(
        self, record_id: str, edges: list[dict], record_group_id: str | None, *, inherit: bool
    ) -> None:
        await self._write_grant(edges, CollectionNames.PERMISSION.value, lambda es, **lock: self.graph_provider.replace_record_permissions(
            record_id, es, record_group_id, inherit=inherit, transaction=self.txn, **lock
        ))

    async def link_record_to_group(
        self,
        record_id: str,
        record_group_id: str | None,
        *,
        inherit: bool | None,
        leaving_group_id: str | None = None,
        browse_root: bool | None = None,
    ) -> int:
        return await self.graph_provider.link_record_to_group(
            record_id,
            record_group_id,
            inherit=inherit,
            leaving_group_id=leaving_group_id,
            browse_root=browse_root,
            transaction=self.txn,
        )

    async def delete_parent_child_edge_to_record(self, record_id: str) -> int:
        """Delete PARENT_CHILD edges pointing to a specific target record"""
        return await self.graph_provider.delete_parent_child_edge_to_record(record_id, transaction=self.txn)

    async def delete_edges_to_groups(self, from_id: str, from_collection: str, collection: str) -> None:
        return await self.graph_provider.delete_edges_to_groups(from_id, from_collection, collection, transaction=self.txn)

    async def get_record_group_organization(self, record_group_id: str, org_id: str) -> str | None:
        return await self.graph_provider.get_record_group_organization(record_group_id, org_id, transaction=self.txn)

    async def delete_edges_between_collections(self, from_id: str, from_collection: str, edge_collection: str, to_collection: str) -> None:
        return await self.graph_provider.delete_edges_between_collections(from_id, from_collection, edge_collection, to_collection, transaction=self.txn)

    async def delete_record_entity_relations(self, record_id: str, to_collection: str, origin: str) -> int:
        return await self.graph_provider.delete_record_entity_relations(record_id, to_collection, origin, transaction=self.txn)

    async def replace_record_entity_relations(
        self, record_id: str, to_collections: list[str], origin: str, edges: list[dict],
        *, keep_edge_types: Collection[str] = (),
    ) -> frozenset[str]:
        return await self.graph_provider.replace_record_entity_relations(
            record_id, to_collections, origin, edges, transaction=self.txn, keep_edge_types=keep_edge_types,
        )

    async def replace_records_entity_relations(
        self, edges_by_record: Mapping[str, list[dict]], to_collections: list[str], origin: str,
        *, keep_edge_types: Collection[str] = (),
    ) -> dict[str, frozenset[str]]:
        return await self.graph_provider.replace_records_entity_relations(
            edges_by_record, to_collections, origin, transaction=self.txn, keep_edge_types=keep_edge_types,
        )

    async def delete_edges_by_relationship_types(
        self,
        from_id: str,
        from_collection: str,
        collection: str,
        relationship_types: list[str],
        *,
        raise_on_error: bool = False,
        keep_address_matched: bool = False,
    ) -> int:
        """Delete edges by relationship types from a record."""
        return await self.graph_provider.delete_edges_by_relationship_types(
            from_id, from_collection, collection, relationship_types, transaction=self.txn,
            raise_on_error=raise_on_error, keep_address_matched=keep_address_matched,
        )

    async def delete_nodes_and_edges(self, keys: list[str], collection: str) -> None:
        return await self.graph_provider.delete_nodes_and_edges(keys, collection, graph_name="knowledgeGraph", transaction=self.txn)

    async def delete_records_recursive(
        self, record_ids: list[str], connector_id: str, cascade_children: bool = True,
        within_folder_id: str | None = None, *, include_trashed_roots: bool = False,
    ) -> dict:
        """Delete records within the active transaction.

        When *cascade_children* is True (default), the full PARENT_CHILD +
        ATTACHMENT subtree is deleted.  When False, only ATTACHMENT edges are
        traversed — child records linked via PARENT_CHILD survive, and each one
        that keeps a record group is listed under the result's ``reparented`` key
        for the caller to re-point.
        """
        self._memo_forget_all_records()
        return await self.graph_provider.delete_records_recursive(
            record_ids, connector_id, transaction=self.txn, cascade_children=cascade_children,
            within_folder_id=within_folder_id, include_trashed_roots=include_trashed_roots,
        )

    async def soft_delete_records(
        self,
        record_ids: list[str],
        connector_id: str,
        *,
        delete_source: str,
        batch_id: str,
        deleted_by_user_id: str | None = None,
        follow: tuple[str, ...] = ("PARENT_CHILD", "ATTACHMENT"),
        within_folder_id: str | None = None,
        include_trashed_roots: bool = False,
    ) -> dict:
        """Move records to the trash within the active transaction. A grant on a trashed record keeps no external collaborator's membership, so
        the reaper may remove one while the record is in the trash; the grants note whom they kept (``stash_external_memberships``), for a restore
        to make those memberships again."""
        # A trashed record no longer answers a LIVE lookup, and the walk can reach
        # records not named here.
        self._memo_forget_all_records()
        result = await self.graph_provider.soft_delete_records(
            record_ids,
            connector_id,
            delete_source=delete_source,
            batch_id=batch_id,
            deleted_by_user_id=deleted_by_user_id,
            follow=follow,
            transaction=self.txn,
            within_folder_id=within_folder_id,
            include_trashed_roots=include_trashed_roots,
        )
        trashed = [r["record_id"] for r in (result or {}).get("soft_deleted_records") or []]
        if trashed:
            await self.graph_provider.stash_external_memberships(trashed, transaction=self.txn)
        return result

    async def restore_records(
        self,
        restores: list[dict],
        batch_id: str | None,
        *,
        connector_id: str | None = None,
        require_live_parent: bool = False,
    ) -> list[str]:
        """Bring records back from the trash within the active transaction. A restore makes the records' grants count for the reaper again, so
        their apps' locks are held first, as a grant writer's are (``_write_grant``)."""
        # A custom source deletes for good: what it says is gone never comes back. A failed read refuses too.
        if connector_id and restores and is_custom_source(await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True,
        )):
            from app.connectors.core.base.data_processor.data_source_entities_processor import (
                RestoreRefused,
            )
            raise RestoreRefused(403, "Deleting from a custom source is permanent, so deleted items can't be restored.")
        if self.explicit and restores:
            await self.graph_provider.lock_grant_apps(
                sorted({(CollectionNames.RECORDS.value, r["id"]) for r in restores if r.get("id")}), transaction=self.txn,
                lock_held=self._app_locks)
        restored = await self.graph_provider.restore_records(
            restores, batch_id, transaction=self.txn,
            connector_id=connector_id, require_live_parent=require_live_parent,
        )
        if restored:      # the collaborators the grants kept when trashed, whose grant (and group membership) is still there
            for coll, key, app in await self.graph_provider.restore_external_memberships(restored, transaction=self.txn):
                await self.ensure_app_membership(key, coll, app, is_external=True)
        return restored

    async def claim_push_record(self, **claim: object) -> object:
        """The conditional write that arbitrates concurrent pushes, within the active transaction."""
        return await self.graph_provider.claim_push_record(transaction=self.txn, **claim)

    async def retag_push_record(self, **retag: object) -> bool:
        return await self.graph_provider.retag_push_record(transaction=self.txn, **retag)

    async def delete_single_record(self, record_id: str) -> dict:
        """Single-record delete within the active transaction — no containment walk."""
        self._memo_forget_record(record_id)
        return await self.graph_provider.delete_single_record(record_id, transaction=self.txn)

    async def get_user_group_by_external_id(self, connector_id: str, external_id: str, *, raise_on_error: bool = False) -> Optional[AppUserGroup]:
        return await self.graph_provider.get_user_group_by_external_id(
            connector_id, external_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def delete_user_group_by_id(self, group_id: str) -> None:
        return await self.graph_provider.delete_nodes_and_edges([group_id],CollectionNames.GROUPS.value,graph_name="knowledgeGraph",transaction=self.txn)

    async def get_app_role_by_external_id(self, connector_id: str, external_id: str, *, raise_on_error: bool = False) -> Optional[AppRole]:
        return await self.graph_provider.get_app_role_by_external_id(
            connector_id, external_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_users(self, org_id: str, active: bool = True, *, raise_on_error: bool = False) -> list[User]:
        users_dict = await self.graph_provider.get_users(org_id, active=active, raise_on_error=raise_on_error)
        return [User.from_arango_user(user_dict) for user_dict in users_dict if user_dict is not None]

    async def get_app_users(
        self, org_id: str, connector_id: str, *, raise_on_error: bool = False
    ) -> list[AppUser]:
        app_users_dict = await self.graph_provider.get_app_users(
            org_id, connector_id, raise_on_error=raise_on_error
        )
        # A membership the source names no user for, as an external collaborator's
        # (on_external_app_users), is no app user: AppUser cannot be built without the
        # source's id, and one such row would fail the whole list.
        return [
            AppUser.from_arango_user(user_dict) for user_dict in app_users_dict
            if user_dict is not None and user_dict.get("sourceUserId")
        ]

    async def get_app_user_links(self, org_id: str, connector_id: str) -> list[dict]:
        return await self.graph_provider.get_app_user_links(org_id, connector_id, transaction=self.txn)

    async def get_user_groups(
        self, connector_id: str, org_id: str, *, raise_on_error: bool = False
    ) -> list[AppUserGroup]:
        return await self.graph_provider.get_user_groups(
            connector_id, org_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def batch_upsert_people(self, people: list[Person]) -> None:
        return await self.graph_provider.batch_upsert_people(people, transaction=self.txn)

    async def get_person_by_email(
        self, email: str, org_id: str, *, raise_on_error: bool = False
    ) -> Optional[Person]:
        return await self.graph_provider.get_person_by_email(
            email, org_id, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def upsert_person_by_email(self, person: Person, *, raise_on_error: bool = False) -> Optional[str]:
        key = await self.graph_provider.upsert_person_by_email(
            person, transaction=self.txn, raise_on_error=raise_on_error
        )
        if key:
            self._people_written[key] = person
        return key


    async def get_person_by_source_key(self, source_key: str, org_id: str) -> Person | None:
        return await self.graph_provider.get_person_by_source_key(
            source_key, org_id, transaction=self.txn, raise_on_error=True
        )

    def is_transient_error(self, error: BaseException) -> bool:
        return self.graph_provider.is_transient_error(error)

    def is_transaction_timeout(self, error: BaseException) -> bool:
        return self.graph_provider.is_transaction_timeout(error, explicit=self.explicit)

    async def upsert_person_by_source_key(self, person: Person, *, raise_on_error: bool = False) -> str | None:
        key = await self.graph_provider.upsert_person_by_source_key(
            person, transaction=self.txn, raise_on_error=raise_on_error
        )
        if key:
            self._people_written[key] = person
        return key
    async def ensure_app_membership(
        self,
        principal_id: str,
        principal_collection: str,
        connector_id: str,
        *,
        is_external: bool,
        source_user_id: str | None = None,
    ) -> None:
        return await self.graph_provider.ensure_app_membership(
            principal_id,
            principal_collection,
            connector_id,
            is_external=is_external,
            source_user_id=source_user_id,
            transaction=self.txn,
        )

    async def reap_stale_external_app_relations(self, connector_id: str) -> int:
        return await self.graph_provider.reap_stale_external_app_relations(
            connector_id, transaction=self.txn
        )

    async def create_user_group_hierarchy(
        self,
        child_external_id: str,
        parent_external_id: str,
        connector_id: str
    ) -> bool:
        """Create BELONGS_TO edge between child and parent user groups"""
        try:
            # Lookup both groups
            child_group = await self.get_user_group_by_external_id(connector_id, child_external_id)
            if not child_group:
                self.logger.warning(
                    f"Child user group not found: {child_external_id} (connector: {connector_id})"
                )
                return False

            parent_group = await self.get_user_group_by_external_id(connector_id, parent_external_id)
            if not parent_group:
                self.logger.warning(
                    f"Parent user group not found: {parent_external_id} (connector: {connector_id})"
                )
                return False

            # Create BELONGS_TO edge
            edge = {
                "from_id": child_group.id,
                "from_collection": CollectionNames.GROUPS.value,
                "to_id": parent_group.id,
                "to_collection": CollectionNames.GROUPS.value,
                "entityType": "GROUP",
                "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            }

            await self.graph_provider.batch_create_edges(
                [edge],
                collection=CollectionNames.BELONGS_TO.value,
                transaction=self.txn
            )

            self.logger.debug(f"Created user group hierarchy: {child_group.name} -> {parent_group.name}")
            return True

        except Exception as e:
            self.logger.error(
                f"Failed to create user group hierarchy ({child_external_id} -> {parent_external_id}): {str(e)}",
                exc_info=True
            )
            return False

    async def create_user_group_membership(
        self,
        user_source_id: str,
        group_external_id: str,
        connector_id: str
    ) -> bool:
        """Create BELONGS_TO and PERMISSION edges from user to group using source IDs."""
        try:
            # Lookup user by sourceUserId
            user = await self.get_user_by_source_id(user_source_id, connector_id)
            if not user:
                self.logger.warning(
                    f"User not found: {user_source_id} (connector: {connector_id})"
                )
                return False

            # Lookup group
            group = await self.get_user_group_by_external_id(connector_id, group_external_id)
            if not group:
                self.logger.warning(
                    f"User group not found: {group_external_id} (connector: {connector_id})"
                )
                return False

            # Create PERMISSION edge (access grant) — matches on_new_user_groups
            permission = Permission(
                external_id=user_source_id,
                email=user.email,
                type=PermissionType.READ,
                entity_type=EntityType.USER,
            )
            perm_edge = permission.to_arango_permission(
                from_id=user.id,
                from_collection=CollectionNames.USERS.value,
                to_id=group.id,
                to_collection=CollectionNames.GROUPS.value,
            )

            await self._write_grant([perm_edge], CollectionNames.PERMISSION.value, lambda es, **lock: self.graph_provider.batch_create_edges(
                es, collection=CollectionNames.PERMISSION.value, transaction=self.txn, **lock
            ))

            self.logger.debug(f"Created user group membership: {user.email} -> {group.name}")
            return True

        except Exception as e:
            if self.graph_provider.is_transient_error(e) is True or self.is_transaction_timeout(e) is True:
                raise  # the transaction is aborted; its owner runs it again
            if isinstance(e, GraphMemoryLimitError):
                raise  # the transaction is aborted and sending it again fails the same way
            self.logger.error(
                f"Failed to create user group membership ({user_source_id} -> {group_external_id}): {str(e)}",
                exc_info=True
            )
            return False

    async def get_first_user_with_permission_to_node(self, node_id: str, node_collection: str) -> Optional[User]:
        return await self.graph_provider.get_first_user_with_permission_to_node(node_id, node_collection, transaction=self.txn)

    async def get_users_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[User]:
        return await self.graph_provider.get_users_with_permission_to_node(
            node_id, node_collection, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_groups_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[AppUserGroup]:
        return await self.graph_provider.get_groups_with_permission_to_node(
            node_id, node_collection, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_edge(
        self,
        from_id: str,
        from_collection: str,
        to_id: str,
        to_collection: str,
        collection: str,
        *,
        raise_on_error: bool = False,
    ) -> Optional[dict[str, Any]]:
        return await self.graph_provider.get_edge(
            from_id, from_collection, to_id, to_collection, collection,
            transaction=self.txn, raise_on_error=raise_on_error,
        )

    async def get_record_by_conversation_index(self, connector_id: str, conversation_index: str, thread_id: str, org_id: str, user_id: str) -> Optional[Record]:
        return await self.graph_provider.get_record_by_conversation_index(connector_id, conversation_index, thread_id, org_id, user_id, transaction=self.txn)

    async def get_record_by_issue_key(self, connector_id: str, issue_key: str) -> Optional[Record]:
        """Get record by Jira issue key (e.g., PROJ-123) by searching weburl pattern."""
        return await self.graph_provider.get_record_by_issue_key(connector_id, issue_key, transaction=self.txn)

    async def get_record_by_weburl(self, weburl: str, org_id: Optional[str] = None) -> Optional[Record]:
        """Get record by weburl (exact match)."""
        return await self.graph_provider.get_record_by_weburl(weburl, org_id, transaction=self.txn)

    async def get_org_apps(self, org_id: str) -> list[dict]:
        return await self.graph_provider.get_org_apps(org_id, active_only=False, transaction=self.txn)

    async def get_records_by_weburls(self, weburls: list[str], org_id: str) -> list[dict]:
        return await self.graph_provider.get_records_by_weburls(weburls, org_id, transaction=self.txn)

    async def get_issue_sites(self, org_id: str, connector_names: list[str]) -> list[str]:
        return await self.graph_provider.get_issue_sites(org_id, connector_names, transaction=self.txn)

    async def replace_record_refs(self, org_id: str, rows: list[dict], token: str, now_ms: int) -> list[str]:
        return await self.graph_provider.replace_record_refs(org_id, rows, token, now_ms, transaction=self.txn)

    async def attach_link_keys(self, org_id: str, rows: list[dict], token: str, now_ms: int) -> dict[str, list[str]]:
        return await self.graph_provider.attach_link_keys(org_id, rows, token, now_ms, transaction=self.txn)

    async def get_records_linking_to_weburls(
        self,
        weburls: list[str],
        org_id: str,
        connector_names: list[str],
        limit: int = 100,
        after: Optional[str] = None,
    ) -> list[str]:
        return await self.graph_provider.get_records_linking_to_weburls(
            weburls, org_id, connector_names, limit=limit, after=after, transaction=self.txn
        )

    async def get_records_by_parent(
        self,
        connector_id: str,
        parent_external_record_id: str,
        record_type: Optional[str] = None,
        *,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Get all child records for a parent record by parent_external_record_id. Optionally filter by record_type."""
        return await self.graph_provider.get_records_by_parent(
            connector_id, parent_external_record_id, record_type, transaction=self.txn, visibility=visibility
        )

    async def get_records_by_record_type(
        self,
        connector_id: str,
        record_type: str,
    ) -> list[Record]:
        """Return this connector's records of ``record_type``."""
        return await self.graph_provider.get_records_by_record_type(
            connector_id, record_type, transaction=self.txn
        )

    async def get_record_path(self, record_id: str) -> Optional[str]:
        """Get full hierarchical path for a record by traversing parent-child edges."""
        return await self.graph_provider.get_record_path(record_id, transaction=self.txn)

    async def get_record_path_segments(self, record_id: str) -> list[str]:
        """Get individual record names from root to this record."""
        return await self.graph_provider.get_record_path_segments(record_id, transaction=self.txn)

    async def get_app_creator_user(self, connector_id:str) ->Optional[User]:
        """Get the creator user for a connector/app by connectorId."""
        return await self.graph_provider.get_app_creator_user(connector_id,transaction=self.txn)

    async def batch_upsert_records(
        self, records: list[Record], *, release_trashed_external_ids: bool = False
    ) -> None:
        """
        Batch upsert records (base + specific type + IS_OF_TYPE edge).

        Delegates to graph_provider for the full record upsert logic.
        """
        await self._keep_content_stored_since(records)
        result = await self.graph_provider.batch_upsert_records(
            records, transaction=self.txn, release_trashed_external_ids=release_trashed_external_ids
        )
        self._memo_forget_upserted(records)
        return result

    async def _keep_content_stored_since(self, records: list[Record]) -> None:
        """Every save of a record goes through here or ``upsert_record_under_parent``.

        Records built from a stored row are read again, in a fixed number of queries. A row is used only if it is
        stored for the record's own org. Those rows are then written with the id and org they already have and read
        once more, so that the save never writes over a change somebody else makes before it commits: the other writer
        waits (Neo4j, PostgreSQL) or the commit fails with a write conflict (ArangoDB)."""
        read = {r.id: r for r in records if isinstance(r, Record) and r.read_content is not None}
        rows = await self._stored_content_of(read)
        if not rows:
            return
        await self._lock_rows({key: read[key].org_id for key in rows})
        for key, row in (await self._stored_content_of({key: read[key] for key in rows})).items():
            read[key].keep_content_stored_since(row)

    async def _lock_rows(self, orgs: dict[str, str]) -> None:
        """Write-lock rows known to be stored for the org given with each id, in id order, so that two batches cannot
        deadlock."""
        await self.graph_provider.lock_records(orgs, transaction=self.txn)

    async def lock_stored_records(
        self, records: list[Record], org_id: str, *, also: Collection[tuple[str, str]] = (),
    ) -> None:
        """Lock what is stored of *records* (found by id or external id, and by each ``(connector id, external id)``
        of *also*) before a save reads it, and bring records that were read earlier up to date.

        What is read afterwards is what the save writes over: a change somebody else makes before the commit is not
        lost, they wait (Neo4j, PostgreSQL) or the commit fails with a write conflict (ArangoDB). Only rows of ``org_id``
        are locked. A record already looked for in this transaction costs nothing; the rest of a call takes a fixed
        number of queries, however many records it names.
        """
        for record in records:
            if id(record) not in self._started:
                self._started.add(id(record))
                record.forget_what_was_taken()
        keys = {r.id for r in records if r.id and ("id", r.id) not in self._looked_for}
        externals: dict[str, set[str]] = {}
        for connector_id, external_id in [*((r.connector_id, r.external_record_id) for r in records), *also]:
            if connector_id and external_id and ("external", connector_id, external_id) not in self._looked_for:
                externals.setdefault(connector_id, set()).add(external_id)
        if not keys and not externals:
            return
        self._looked_for.update(("id", key) for key in keys)
        wanted = set(keys)
        for connector_id, external_ids in externals.items():
            self._looked_for.update(("external", connector_id, external_id) for external_id in external_ids)
            # Those in the trash too: a save reads them, and restores them.
            found = await self.graph_provider.get_records_by_connector_external_ids(
                connector_id, sorted(external_ids), transaction=self.txn, visibility=RecordVisibility.ALL,
            )
            wanted.update(record.id for record in found.values())
            self._looked_for.update(("id", record.id) for record in found.values())
            for external_id in external_ids:
                self._memo_drop_external_id(connector_id, external_id)
        rows = await self._rows_of_org(wanted, org_id)
        if not rows:
            return
        await self._lock_rows(dict.fromkeys(rows, org_id))
        for key in rows:
            self._memo_forget_record(key)
        read = {r.id: r for r in records if r.id in rows and r.read_content is not None}
        for key, row in (await self._stored_content_of(read)).items():
            read[key].keep_content_stored_since(row)

    async def _stored_content_of(self, records: dict[str, Record]) -> dict[str, dict]:
        """The content fields of the stored rows, by record id, leaving out any row that is not of its record's org."""
        ids_of_org: dict[str, list[str]] = {}
        for key, record in records.items():
            ids_of_org.setdefault(record.org_id, []).append(key)
        rows: dict[str, dict] = {}
        for org_id, ids in ids_of_org.items():
            rows.update(await self._rows_of_org(ids, org_id))
        return rows

    async def _rows_of_org(self, ids: Collection[str], org_id: str) -> dict[str, dict]:
        """The content fields of those of *ids* stored for ``org_id``, live or in the trash: the query itself filters
        the org, and with no org nothing is read."""
        if not ids or not org_id:
            return {}
        # A save that runs with no org bound reads under its processor's own org. One bound to another org is refused.
        own = (for_org(self.own_org_id, job="record_save.stored_content")
               if self.own_org_id and bound_org_id() is None else contextlib.nullcontext())
        with own:
            rows = await self.graph_provider.get_records_by_record_ids(
                sorted(ids), org_id, RecordVisibility.ALL, raise_on_error=True,
                fields=[name for name in STORED_CONTENT_FIELDS if name != "_key"], transaction=self.txn,
            )
        return {row["_key"]: row for row in rows}

    async def upsert_record_under_parent(self, record: Record, parent_record_id: str | None) -> None:
        await self._keep_content_stored_since([record])
        await self.graph_provider.upsert_record_under_parent(record, parent_record_id, transaction=self.txn)
        self._memo_forget_upserted([record])

    def _memo_forget_upserted(self, records: list[Record]) -> None:
        # Forget, never cache, what was just written: the upsert merges into the
        # stored vertex, so the caller's object is not what a read returns (it
        # lacks virtualRecordId, which the upsert never writes), and some record
        # types are skipped by the provider altogether. The next lookup rereads.
        for record in records:
            record_id = getattr(record, "id", None)
            if record_id:
                self._memo_forget_record(record_id)
            external_id = getattr(record, "external_record_id", None)
            connector_id = getattr(record, "connector_id", None)
            if external_id and connector_id:
                # Every visibility: releasing a trashed record's external id renames it.
                self._memo_drop_external_id(connector_id, external_id)

    async def batch_upsert_record_groups(self, record_groups: list[RecordGroup]) -> None:
        """
        Batch upsert record groups.

        Delegates to graph_provider for implementation.
        """
        result = await self.graph_provider.batch_upsert_record_groups(record_groups, transaction=self.txn)
        for group in record_groups:
            external_id = getattr(group, "external_group_id", None)
            connector_id = getattr(group, "connector_id", None)
            if external_id and connector_id:
                self._memo_drop(("record_group", connector_id, external_id))
        return result

    async def batch_upsert_record_permissions(self, record_id: str, permissions: list[Permission]) -> None:
        return await self.graph_provider.batch_upsert_record_permissions(record_id, permissions, transaction=self.txn)

    async def batch_create_user_app_edges(self, edges: list[dict]) -> int:
        return await self.graph_provider.batch_create_user_app_edges(edges)

    async def batch_upsert_user_groups(self, user_groups: list[AppUserGroup]) -> None:
        """
        Batch upsert user groups.

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.batch_upsert_user_groups(user_groups, transaction=self.txn)

    async def batch_upsert_app_roles(self, app_roles: list[AppRole]) -> None:
        """
        Batch upsert app roles.

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.batch_upsert_app_roles(app_roles, transaction=self.txn)

    async def batch_upsert_app_users(self, users: list[AppUser], org_id: str) -> None:
        """
        Batch upsert app users.

        Delegates to graph_provider for implementation. Skipped when the connector is gone or
        being deleted: a sync that outlives the delete must not write the app back.
        """
        if users and await self._connector_gone(users[0].connector_id):
            self.logger.warning(f"app users skipped: connector gone | connector={users[0].connector_id}")
            return None
        return await self.graph_provider.batch_upsert_app_users(users, transaction=self.txn, org_id=org_id)

    async def _connector_gone(self, connector_id: str) -> bool:
        app = await self.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, transaction=self.txn, raise_on_error=True,
        )
        return app is None or is_app_deleting(app)

    async def ensure_team_app_edge(self, connector_id: str, org_id: str) -> None:
        """
        Ensure the org's "All" team has an edge to the app in userAppRelation.
        Idempotent. Used by TEAM-scope connectors. Skipped, as the app users are, when the connector is
        gone or being deleted: Neo4j and PostgreSQL would write the app back.
        """
        if await self._connector_gone(connector_id):
            self.logger.warning(f"team link skipped: connector gone | connector={connector_id}")
            return None
        return await self.graph_provider.ensure_team_app_edge(connector_id, org_id, transaction=self.txn)

    async def upsert_authenticated_as(
        self, creator_key: str, source_user_key: str, connector_id: str, org_id: str, *, target_collection: str = "users"
    ) -> None:
        return await self.graph_provider.upsert_authenticated_as(
            creator_key, source_user_key, connector_id, org_id, transaction=self.txn, target_collection=target_collection
        )

    async def set_directory_link(self, user_key: str, connector_id: str, email: str, org_id: str) -> None:
        await self.graph_provider.set_directory_link(user_key, connector_id, email, org_id, transaction=self.txn)

    async def remove_authenticated_as(self, connector_id: str) -> bool:
        return await self.graph_provider.remove_authenticated_as(connector_id, transaction=self.txn)

    async def batch_upsert_orgs(self, orgs: list[Org]) -> None:
        return await self.graph_provider.batch_upsert_orgs(orgs, transaction=self.txn)

    async def commit(self) -> None:
        """
        Commit the transaction.

        With HTTP provider: Makes async HTTP call (PUT /_api/transaction/{txn_id})
        With SDK provider: Wrapped in executor for backward compatibility
        """
        self._app_locks.clear()
        await self.graph_provider.commit_transaction(self.txn)

    async def rollback(self) -> None:
        """
        Rollback the transaction.

        With HTTP provider: Makes async HTTP call (DELETE /_api/transaction/{txn_id})
        With SDK provider: Wrapped in executor for backward compatibility
        """
        self._app_locks.clear()
        await self.graph_provider.rollback_transaction(self.txn)

    async def publish_with_commit(
        self, producer: Any, topic: str, messages: list[tuple[str | None, dict]],  # noqa: ANN401
    ) -> bool:
        """Publish ``messages`` inside this transaction, so they are delivered exactly when it commits: never lost to a crash
        after the commit, never sent for a write that rolled back. Only where the graph and the broker are one PostgreSQL
        database (``DATA_STORE`` and ``MESSAGE_BROKER`` both ``postgres``: both log in as ``DbConfig.from_env(runtime_service())``).
        False anywhere else, and the caller publishes after the commit, as before (at least once through the stranded-record
        sweep; a second store cannot share the transaction). Raises when the publish fails: the block must not commit without it."""
        from app.services.messaging.config import (
            MessageBrokerType,
            get_message_broker_type,
        )
        from app.services.messaging.postgres.queue import joined_to

        run = getattr(self.graph_provider, "run_in_transaction", None)
        if run is None or get_message_broker_type() != MessageBrokerType.POSTGRES:
            return False
        sent = 0

        async def in_this_transaction(fn: Callable[[Any], Awaitable[None]]) -> None:
            nonlocal sent
            await run(self.txn, fn)
            sent += 1

        with joined_to(in_this_transaction):
            acked = await producer.send_messages(topic, messages)
        if sent == 0 or not all(acked):
            # A producer that published on its own (not the PostgreSQL queue) would deliver for a write that may still roll back.
            raise RuntimeError(f"the {topic} events were not written into the transaction")
        return True

    async def create_record_relation(
        self,
        from_record_id: str,
        to_record_id: str,
        relation_type: str
    ) -> None:
        """
        Create a relation edge between two records.

        Delegates to graph_provider for implementation.

        Args:
            from_record_id: Source record ID
            to_record_id: Target record ID
            relation_type: Type of relation (e.g., "BLOCKS", "CLONES", etc.)
        """
        return await self.graph_provider.create_record_relation(
            from_record_id, to_record_id, relation_type, transaction=self.txn
        )
    async def create_record_group_relation(self, record_id: str, record_group_id: str) -> None:
        """
        Create BELONGS_TO edge from record to record group.

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.create_record_group_relation(record_id, record_group_id, transaction=self.txn)

    async def create_inherit_permissions_relation_record_group(self, record_id: str, record_group_id: str) -> None:
        """
        Create INHERIT_PERMISSIONS edge from record to record group.

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.create_inherit_permissions_relation_record_group(
            record_id, record_group_id, transaction=self.txn
        )

    async def delete_inherit_permissions_relation_record_group(self, record_id: str, record_group_id: str) -> None:
        """
        Delete INHERIT_PERMISSIONS edge from record to record group.
        Called when a record's inherit_permissions is False, to remove a previously created edge (e.g. from placeholder).

        Delegates to graph_provider for implementation.
        """
        return await self.graph_provider.delete_inherit_permissions_relation_record_group(
            record_id, record_group_id, transaction=self.txn
        )

    async def create_inherit_permissions_relation_record(self, child_record_id: str, parent_record_id: str) -> None:
        """Create INHERIT_PERMISSIONS edge from a record to its parent *record*.

        A nested record inherits from the record directly above it, not from its
        group, so a restriction part way down a tree takes effect.
        """
        record_edge = {
                    "from_id": child_record_id,
                    "from_collection": CollectionNames.RECORDS.value,
                    "to_id": parent_record_id,
                    "to_collection": CollectionNames.RECORDS.value,
                    "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                    "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                }
        await self.graph_provider.batch_create_edges(
            [record_edge], collection=CollectionNames.INHERIT_PERMISSIONS.value, transaction=self.txn
        )

    async def delete_inherit_permissions_relation_record(self, child_record_id: str, parent_record_id: str) -> None:
        """Remove that edge when a record stops inheriting from its parent record."""
        await self.graph_provider.delete_edge(
            child_record_id,
            CollectionNames.RECORDS.value,
            parent_record_id,
            CollectionNames.RECORDS.value,
            CollectionNames.INHERIT_PERMISSIONS.value,
            transaction=self.txn,
        )

    async def get_sync_point(self, sync_point_key: str, *, raise_on_error: bool = False) -> Optional[dict]:
        return await self.graph_provider.get_sync_point(
            sync_point_key,
            CollectionNames.SYNC_POINTS.value,
            transaction=self.txn,
            raise_on_error=raise_on_error,
        )

    async def get_all_orgs(
        self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False,
    ) -> list[Org]:
        return await self.graph_provider.get_all_orgs(
            active=active,
            is_external=is_external,
            transaction=self.txn,
            raise_on_error=raise_on_error,
        )

    async def create_user_groups(self, user_groups: list[AppUserGroup]) -> None:
        return await self.graph_provider.batch_upsert_nodes([user_group.to_arango_base_user_group() for user_group in user_groups],
                    collection=CollectionNames.GROUPS.value, transaction=self.txn)

    async def create_users(self, users: list[AppUser]) -> None:
        return await self.graph_provider.batch_upsert_nodes([user.to_arango_base_user() for user in users],
                    collection=CollectionNames.USERS.value, transaction=self.txn)

    async def create_orgs(self, orgs: list[Org]) -> None:
        return await self.graph_provider.batch_upsert_nodes([org.to_arango_base_org() for org in orgs],
                    collection=CollectionNames.ORGS.value, transaction=self.txn)

    async def create_sync_point(self, sync_point_key: str, sync_point_data: dict) -> None:
        return await self.graph_provider.upsert_sync_point(sync_point_key, sync_point_data, collection=CollectionNames.SYNC_POINTS.value, transaction=self.txn)

    async def delete_sync_point(self, sync_point_key: str) -> None:
        return await self.graph_provider.remove_sync_point(sync_point_key,
                    collection=CollectionNames.SYNC_POINTS.value, transaction=self.txn)

    async def read_sync_point(self, sync_point_key: str, *, raise_on_error: bool = False) -> Optional[dict]:
        return await self.graph_provider.get_sync_point(
            sync_point_key,
            collection=CollectionNames.SYNC_POINTS.value,
            transaction=self.txn,
            raise_on_error=raise_on_error,
        )

    async def update_sync_point(self, sync_point_key: str, sync_point_data: dict) -> None:
        return await self.graph_provider.upsert_sync_point(sync_point_key, sync_point_data, collection=CollectionNames.SYNC_POINTS.value, transaction=self.txn)

    async def update_sync_point_if(self, sync_point_key: str, expected: dict, sync_point_data: dict) -> bool:
        return await self.graph_provider.update_sync_point_if(
            sync_point_key, expected, sync_point_data, collection=CollectionNames.SYNC_POINTS.value
        )

    async def create_sync_point_if_absent(self, sync_point_key: str, sync_point_data: dict) -> bool:
        return await self.graph_provider.create_sync_point_if_absent(
            sync_point_key, sync_point_data, collection=CollectionNames.SYNC_POINTS.value
        )

    async def batch_upsert_record_group_permissions(
        self, record_group_id: str, permissions: list[Permission], connector_id: str, org_id: str
    ) -> None:
        """
        Batch upsert permissions for a record group.

        Creates permission edges from users/groups to the record group.
        Looks up users by email and groups by external_id, then creates
        the appropriate permission edges.

        Args:
            record_group_id: Internal ID (_key) of the record group
            permissions: List of Permission objects
            connector_id: Connector ID for scoped group lookups
            org_id: The org whose users the permissions' addresses name
        """
        if not permissions:
            return

        permission_edges = []
        to_id = record_group_id
        to_collection = CollectionNames.RECORD_GROUPS.value

        for permission in permissions:
            from_id = None
            from_collection = None

            if permission.entity_type.value == "USER":
                # Lookup user by email
                user = None
                if permission.email:
                    user = await self.get_user_by_email(permission.email, org_id=org_id)

                if user:
                    from_id = user.id
                    from_collection = CollectionNames.USERS.value
                else:
                    self.logger.warning(
                        f"User not found for a permission of record group {record_group_id}"
                    )
                    continue

            elif permission.entity_type.value == "GROUP":
                # Lookup group by external_id using the provided connector_name
                user_group = None
                if permission.external_id:
                    user_group = await self.get_user_group_by_external_id(
                        connector_id, permission.external_id
                    )

                if user_group:
                    from_id = user_group.id
                    from_collection = CollectionNames.GROUPS.value
                else:
                    self.logger.warning(
                        f"Group not found for a permission of record group {record_group_id}"
                    )
                    continue

            if from_id and from_collection:
                permission_edges.append(
                    permission.to_arango_permission(from_id, from_collection, to_id, to_collection)
                )

        if permission_edges:
            await self._write_grant(permission_edges, CollectionNames.PERMISSION.value, lambda es, **lock: self.graph_provider.batch_create_edges(
                es, collection=CollectionNames.PERMISSION.value, transaction=self.txn, **lock
            ))

    async def batch_create_edges(self, edges: list[dict[str, Any]], collection: str) -> bool:
        return bool(await self._write_grant(edges, collection, lambda es, **lock: self.graph_provider.batch_create_edges(es, collection=collection, transaction=self.txn, **lock)))

    async def create_edges_if_absent(self, edges: list[dict], collection: str) -> None:
        await self._write_grant(edges, collection, lambda es, **lock: self.graph_provider.create_edges_if_absent(es, collection, transaction=self.txn, **lock))

    async def batch_delete_edges(self, edges: list[dict], collection: str) -> int:
        return await self.graph_provider.batch_delete_edges(edges, collection=collection, transaction=self.txn)

    async def batch_upsert_node_relations(self, edges: list[dict]) -> None:
        """Batch upsert record relation edges with relationshipType in UPSERT match condition."""
        return await self.graph_provider.batch_upsert_node_relations(edges, transaction=self.txn)

    async def batch_create_entity_relations(self, edges: list[dict]) -> None:
        """Batch create entity relation edges with edgeType in UPSERT match condition."""
        return await self.graph_provider.batch_create_entity_relations(edges, transaction=self.txn)

    async def get_edges_to_node(
        self, node_id: str, edge_collection: str, *, raise_on_error: bool = False
    ) -> list[dict]:
        """Get all edges pointing to a specific node"""
        return await self.graph_provider.get_edges_to_node(
            node_id, edge_collection, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_edges_from_node(
        self, from_node_id: str, edge_collection: str, *, raise_on_error: bool = False,
    ) -> list[dict]:
        """Get all edges originating from a specific node"""
        return await self.graph_provider.get_edges_from_node(
            from_node_id, edge_collection, transaction=self.txn, raise_on_error=raise_on_error,
        )

    async def get_edges_from_node_with_target_name(
        self, from_node_id: str, edge_collection: str, *, raise_on_error: bool = False
    ) -> list[dict]:
        """Get all edges originating from a specific node with a specific target name"""
        return await self.graph_provider.get_edges_from_node_with_target_name(
            from_node_id, edge_collection, transaction=self.txn, raise_on_error=raise_on_error
        )
    
    async def get_related_node_field(
        self, node_id: str, edge_collection: str, target_collection: str,
        field: str, direction: str = "outbound"
    ) -> list:
        """Get specific field values from related nodes"""
        return await self.graph_provider.get_related_node_field(
            node_id, edge_collection, target_collection, field, direction, transaction=self.txn
        )

    async def delete_blocks_for_records(self, record_ids: list[str]) -> int:
        """Delete the records' blocks inside this transaction."""
        return await self.graph_provider.delete_blocks_for_records(record_ids, transaction=self.txn)

    async def delete_records_and_relations(self, record_key: str, hard_delete: bool = False) -> None:
        """Delete a record and all its relations"""
        self._memo_forget_record(record_key)
        return await self.graph_provider.delete_records_and_relations(record_key, hard_delete=hard_delete, transaction=self.txn)

    async def filter_linked_record_ids(self, record_ids: list[str]) -> list[str]:
        """The ids among ``record_ids`` still in the hierarchy (see the graph provider)."""
        return await self.graph_provider.filter_linked_record_ids(record_ids, transaction=self.txn)

    async def get_nodes_by_field_in(
        self, collection: str, field: str, values: list, return_fields: list[str] = None,
        *, raise_on_error: bool = False,
    ) -> list[dict]:
        """Get nodes where field value is in list"""
        return await self.graph_provider.get_nodes_by_field_in(
            collection, field, values, return_fields, transaction=self.txn, raise_on_error=raise_on_error
        )

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        """The ``keys`` that exist in ``collection``, as this transaction sees them; raises when the read fails."""
        return await self.graph_provider.get_existing_keys(collection, keys, transaction=self.txn)

    async def delete_access_edges_of_missing_records(self, record_ids: list[str]) -> int:
        """See the abstract method."""
        return await self.graph_provider.delete_access_edges_of_missing_records(record_ids, transaction=self.txn)

    async def remove_nodes_by_field(self, collection: str, field: str, value) -> int:
        """Remove nodes matching field value"""
        return await self.graph_provider.remove_nodes_by_field(
            collection, field, field_value=value, transaction=self.txn
        )

    async def get_nodes_by_filters(
        self,
        collection: str,
        filters: dict,
        return_fields: Optional[list[str]] = None,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """Get nodes from a collection matching multiple field filters."""
        return await self.graph_provider.get_nodes_by_filters(
            collection=collection,
            filters=filters,
            return_fields=return_fields,
            transaction=self.txn,
            raise_on_error=raise_on_error,
        )

    async def find_taxonomy_nodes(
        self, collection: str, org_id: str, normalized_names: list[str]
    ) -> list[dict]:
        return await self.graph_provider.find_taxonomy_nodes(
            collection, org_id, normalized_names, transaction=self.txn
        )

    async def create_taxonomy_node_if_absent(self, collection: str, node: dict) -> None:
        await self.graph_provider.create_taxonomy_node_if_absent(
            collection, node, transaction=self.txn
        )

    async def add_taxonomy_aliases(
        self,
        collection: str,
        key: str,
        aliases: list[str],
        normalized_aliases: list[str],
        *,
        org_id: str,
        max_aliases: int = MAX_TAXONOMY_ALIASES,
    ) -> None:
        await self.graph_provider.add_taxonomy_aliases(
            collection, key, aliases, normalized_aliases,
            org_id=org_id, max_aliases=max_aliases, transaction=self.txn,
        )


class GraphDataStore(DataStoreProvider):
    """
    Graph database data store using IGraphDBProvider.

    """

    def __init__(self, logger: Logger, graph_provider: IGraphDBProvider) -> None:
        self.logger = logger
        self.graph_provider = graph_provider

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        if isinstance(error, ScopeGenerationConflict):
            # a conflict on the counter rolled the block back only when it ran in a real transaction; outside one, the block's statements
            # already committed and running it again would repeat them
            return self.graph_provider.opens_explicit_transaction(explicit) is True
        return self.graph_provider.is_transient_error(error, explicit=explicit)

    def is_transaction_timeout(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return self.graph_provider.is_transaction_timeout(error, explicit=explicit)

    async def compare_and_set_indexing_status(
        self, record_ids: list[str], expected: str, new_status: str
    ) -> list[str]:
        # No transaction: this races the indexing service, so it has to be a single
        # atomic statement whose effect is visible right away.
        return await self.graph_provider.compare_and_set_indexing_status(
            record_ids, expected, new_status
        )

    async def compare_and_set_record_revisions(
        self, rows: Sequence[tuple[str, str | None, str | None]],
    ) -> list[str]:
        """For each ``(record key, revision as read, new revision)``: write the record's ``externalRevisionId`` only
        while it still holds the revision read, checked in the statement that writes. Returns the keys written; a record
        a sync moved to another revision meanwhile keeps that one. Raises on a store failure.

        No transaction, as ``compare_and_set_indexing_status``: one statement that checks and writes."""
        return await self.graph_provider.compare_and_set_nodes(
            CollectionNames.RECORDS.value, "externalRevisionId",
            [(key, {"externalRevisionId": new}, expected) for key, expected, new in rows],
        )

    async def get_existing_record_keys(self, record_ids: list[str]) -> set[str]:
        return await self.graph_provider.get_existing_record_keys(record_ids)

    async def write_claim_chunk(
        self, connector_id: str, chunk: int, chunk_keys: Sequence[str], reads: Sequence[ChunkRead],
    ) -> ClaimWriteOutcome:
        # Claim maps never decide access or place: no connector moves, so nothing is fenced or bumped.
        return await write_chunk(self.graph_provider, CollectionNames.RECORDS.value, chunk, chunk_keys, reads,
                                 connector_id=connector_id)

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncContextManager["TransactionStore"]:
        """``_transaction``, with ``in_store_transaction()`` true for the block."""
        token = _OPEN_TRANSACTION.set(True)
        try:
            async with self._transaction(explicit=explicit) as tx_store:
                yield tx_store
        finally:
            _OPEN_TRANSACTION.reset(token)

    @asynccontextmanager
    async def _transaction(self, *, explicit: bool | None = None) -> AsyncContextManager["TransactionStore"]:
        """
        Create a graph database transaction store context manager.

        ``explicit`` is handed to the provider only when a caller sets it.

        With HTTP provider (ArangoHTTPProvider):
        - begin_transaction() returns transaction ID (string) - fully async
        - All operations pass txn_id in HTTP headers
        - commit/rollback are fully async HTTP calls

        Neo4j blocks are all-or-nothing unless NEO4J_EXPLICIT_TRANSACTIONS is false,
        where each statement commits on its own; explicit=True still asks for a
        real transaction then. It holds its locks until commit, so keep such a block to a few
        writes, with no slow calls inside.
        """
        options = {} if explicit is None else {"explicit": explicit}
        txn = await self.graph_provider.begin_transaction(
            read=read_collections,
            write=write_collections,
            **options,
        )
        self.logger.debug(f"✅ Transaction started with ID: {txn}")

        tx_store = GraphTransactionStore(
            self.graph_provider, txn, explicit=self.graph_provider.opens_explicit_transaction(explicit) is True,
        )

        try:
            yield tx_store
            await self._flush_scope_generation(tx_store)
        except BaseException as e:
            # BaseException, not Exception: asyncio.CancelledError is a
            # BaseException, so `except Exception` let a cancellation -- the
            # record-processing timeout, or a lost-lease guard -- pass straight
            # through with neither rollback nor commit. The session stayed in
            # the Neo4j client's `_active_sessions` holding a pooled connection,
            # and nothing sweeps that map until process shutdown. Under load
            # each such cancel leaked one of the pool's 100 connections until
            # every query waited out the 60s acquisition timeout -- which
            # produced more record timeouts, more cancels, more leaks.
            if isinstance(e, UniqueConstraintViolation):
                # Whoever opened this decides what it means: a taken handle is retried or answered.
                self.logger.info("Transaction hit a unique constraint, rolling back")
            elif isinstance(e, Exception) and self.graph_provider.is_write_conflict(e):
                # INFO when the retried call around this block warns for the retry itself; WARNING otherwise.
                log = self.logger.info if _retry_reports_conflict(e) else self.logger.warning
                log("Transaction hit a write conflict, rolling back: %s", _error_kind(e))
            elif isinstance(e, Exception):
                # The kind only: a driver's text quotes the query's values. An outage, or a timeout the call around
                # this block writes again, is a WARNING (the caller retries or reports it); anything else, our bug, is an ERROR.
                level = logging.WARNING if _timeout_will_retry(self, e) else level_for(classify_error(e))
                self.logger.log(level, "Transaction failed, rolling back: %s", _error_kind(e))
            else:
                self.logger.warning("Transaction interrupted (%s); rolling back", type(e).__name__)
            await self._mark_unsafe_after_failed_block(tx_store)
            try:
                await tx_store.rollback()
            except Exception as rb_err:
                # Never mask the original failure; the client's abort already
                # tolerates a dead session.
                self.logger.warning("Rollback after transaction failure raised: %s", rb_err)
            raise
        else:
            try:
                await tx_store.commit()
            except BaseException as e:
                # A failed ArangoDB commit leaves the stream transaction open, holding
                # its locks until the server's idle timeout, so abort it. Neo4j has
                # already closed the session and answers the abort with ValueError.
                self.logger.warning("Transaction commit failed (%s); aborting it", type(e).__name__)
                # The store may still have applied it: callers that created something outside the
                # transaction (a pushed record's storage document) must not undo it on this error.
                # Not when the store says the COMMIT was never sent (PostgreSQL: a step before it failed).
                if not getattr(e, "commit_not_sent", False):
                    with suppress(Exception):
                        e.commit_outcome_unknown = True  # type: ignore[attr-defined]
                try:
                    await tx_store.rollback()
                except ValueError:
                    pass
                except Exception as rb_err:
                    self.logger.warning("Abort after a failed commit raised: %s", rb_err)
                raise

    async def _mark_unsafe(self, tx_store: "GraphTransactionStore", connector_ids: Collection[str]) -> None:
        """Mark connectors scope-unsafe (their stamps are not current until a pass over the whole connector clears it). In an explicit
        transaction the mark is written with it (it commits only if the block does, and cannot wait on a lock the block itself holds);
        without one the statements of the block already committed one by one, so the mark is written on its own and survives the failure."""
        transaction = tx_store.txn if tx_store.explicit else None
        for connector_id in sorted(connector_ids):
            for attempt in range(_MARK_ATTEMPTS):
                try:
                    await self.graph_provider.update_node(connector_id, CollectionNames.APPS.value, {UNSAFE_KEY: new_unsafe_mark()}, transaction)
                    break
                except Exception:
                    if attempt + 1 == _MARK_ATTEMPTS:
                        raise
                    await asyncio.sleep(0.2 * (attempt + 1))

    async def _mark_unsafe_after_failed_block(self, tx_store: "GraphTransactionStore") -> None:
        """A block that failed without an explicit transaction left its earlier statements committed: the connectors a structural write
        touched changed with no bump, so their stamps are marked unsafe. In an explicit transaction the rollback undoes it all. Best
        effort: a mark that cannot be written is logged at error and never masks the failure."""
        if not tx_store.tracked or tx_store.explicit:
            return
        for connector_id in sorted(tx_store.structural_connectors):
            try:
                await self._mark_unsafe(tx_store, [connector_id])
            except BaseException:
                self.logger.error("could not mark connector %s scope-unsafe after a failed block", connector_id)

    async def _flush_scope_generation(self, tx_store: "GraphTransactionStore") -> None:
        if not tx_store.tracked:
            return
        touched = sorted(tx_store.structural_connectors)
        if not touched:
            return
        try:
            await tx_store.flush_scope_generation()
        except Exception:
            if not tx_store.explicit:
                # The statements of this block already committed one by one, so rolling back undoes nothing: mark the
                # connectors unsafe (their stamps are not current) before failing the block.
                for connector_id in touched:
                    try:
                        await self._mark_unsafe(tx_store, [connector_id])
                    except Exception:
                        self.logger.error("could not mark connector %s scope-unsafe", connector_id)
            raise

    @_one_work
    async def execute_in_transaction(self, func, *args, explicit: bool | None = None, **kwargs) -> None:
        """Execute function within graph database transaction.

        Re-run on a transient transaction failure (a deadlock between two
        writers on the same nodes, a lock timeout) -- but only when the
        provider says the failed attempt rolled back cleanly, which is what
        ``is_transient_error`` answers; the default is never to retry.
        ``explicit`` is passed to :meth:`transaction`.
        """
        attempts = 0
        carried: set[tuple[str, str, str]] = set()      # what the attempts' team writes read (_write_team_memberships)
        while True:
            attempts += 1
            try:
                async with self.transaction(explicit=explicit) as tx_store:
                    share = getattr(tx_store, "share_team_reads", None)      # the store's own hook: a stub without it is left alone
                    if callable(share):
                        share(carried)
                    return await func(tx_store, *args, **kwargs)
            except Exception as e:
                if attempts >= _RETRY_ATTEMPTS or not self.is_transient_error(e, explicit=explicit):
                    raise
                delay = _retry_delay(attempts - 1)
                self.logger.warning(
                    "Transient graph transaction failure (attempt %d/%d), retrying in %.1fs: %s",
                    attempts, _RETRY_ATTEMPTS, delay, e,
                )
                await asyncio.sleep(delay)

    @_one_work
    async def execute_idempotent_in_transaction(
        self,
        func: Callable[..., Awaitable[_T]],
        *args: object,
        explicit: bool | None = None,
        **kwargs: object,
    ) -> _T:
        """Run ``func(tx_store, ...)`` in a transaction, re-running it when it
        collides with a concurrent writer (``is_write_conflict``).

        Unlike :meth:`execute_in_transaction` this retries even where the
        failed attempt may have partly landed (Neo4j auto-commit), so
        ``func`` must be safe to run again from the start: read what is
        there, then write only the difference. ``explicit`` is passed to
        :meth:`transaction`.
        """
        attempts = 0
        carried: set[tuple[str, str, str]] = set()      # what the attempts' team writes read (_write_team_memberships)
        while True:
            attempts += 1
            try:
                async with self.transaction(explicit=explicit) as tx_store:
                    share = getattr(tx_store, "share_team_reads", None)      # the store's own hook: a stub without it is left alone
                    if callable(share):
                        share(carried)
                    return await func(tx_store, *args, **kwargs)
            except Exception as e:
                if attempts >= _RETRY_ATTEMPTS or not (self.graph_provider.is_write_conflict(e) or isinstance(e, ScopeGenerationConflict)):
                    raise
                delay = _retry_delay(attempts - 1)
                self.logger.warning(
                    "Graph write conflict (attempt %d/%d), retrying in %.1fs: %s",
                    attempts, _RETRY_ATTEMPTS, delay, str(e)[:200],
                )
                await asyncio.sleep(delay)


# ---- the one place every structural write passes through -------------------------------------------------------------
# A write that changes what a vector point's scope fields are made of (a hierarchy, group or inherit edge, a record's or group's
# access rule or its place) is listed here with the nodes it touches. The wrapper below records their connectors before the call
# (so a delete is resolved first), and `GraphDataStore.transaction` bumps each connector's scope generation once, inside the same
# transaction. A new writer on `GraphTransactionStore` that is not listed here is caught by `test_structural_writers.py`.
_R, _G = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
_STRUCTURAL_EDGES = frozenset({
    CollectionNames.NODE_RELATIONS.value, CollectionNames.BELONGS_TO.value, CollectionNames.INHERIT_PERMISSIONS.value,
})
# A grant (a PERMISSION edge into a record or group) is watched too, but only for whether the node has any: the projector reads `granted`,
# so the first grant added to or the last removed from a node changes what its descendants are stamped with. Further grants change nothing,
# and a created grant edge is not counted (`_STRUCTURAL_EDGES` is what the providers report), so a sync of grants moves nothing by itself.
_GRANTS = CollectionNames.PERMISSION.value
_WATCHED_EDGES = _STRUCTURAL_EDGES | {_GRANTS}
_CHILD_SIDE = {  # the node whose access the edge changes
    CollectionNames.NODE_RELATIONS.value: "to", CollectionNames.BELONGS_TO.value: "from",
    CollectionNames.INHERIT_PERMISSIONS.value: "from", _GRANTS: "to",
}


def _edge_targets(edges: list[dict], collection: str) -> list[tuple[str, str | None]]:
    if collection not in _WATCHED_EDGES:
        return []
    side = _CHILD_SIDE[collection]
    out: list[tuple[str, str | None]] = []
    for e in edges:
        if collection == CollectionNames.NODE_RELATIONS.value and e.get("relationshipType") not in (None, "PARENT_CHILD", "ATTACHMENT"):
            continue
        node = e.get(f"{side}_id") or (str(e.get(f"_{side}", "")).split("/", 1)[-1] or None)
        coll = e.get(f"{side}_collection") or (str(e.get(f"_{side}", "")).split("/", 1)[0] or _R)
        if not node:
            raise ValueError(f"an edge written to {collection} names no node at its {side} end: {sorted(e)}")
        if collection == _GRANTS and coll not in (_R, _G):
            continue  # a grant on anything but a record or a record group (an agent, a team, a conversation) reaches no stamp
        out.append((coll, node))
    return out


_STRUCTURAL_WRITERS: dict[str, Callable[[dict], list[tuple[str, str | None]]]] = {
    "create_record_groups_relation": lambda b: [(_G, b["child_id"])],
    "delete_record_by_key": lambda b: [(_R, b["key"])],
    "delete_edge": lambda b: _edge_targets([{"from_id": b["from_id"], "from_collection": b["from_collection"], "to_id": b["to_id"],
                                              "to_collection": b["to_collection"]}], b["collection"]),
    "delete_nodes": lambda b: [(b["collection"], k) for k in b["keys"]] if b["collection"] in (_R, _G) else [],
    "delete_edges_from": lambda b: [(b["from_collection"], b["from_id"])] if b["collection"] in _WATCHED_EDGES else [],
    "delete_edges_to": lambda b: [(b["to_collection"], b["to_id"])] if b["collection"] in _WATCHED_EDGES else [],
    "replace_edges_to": lambda b: [(b["to_collection"], b["to_id"])] if b["collection"] in _WATCHED_EDGES else [],
    "replace_record_permissions": lambda b: [(_R, b["record_id"])],
    "link_record_to_group": lambda b: [(_R, b["record_id"])],
    "delete_parent_child_edge_to_record": lambda b: [(_R, b["record_id"])],
    "delete_edges_to_groups": lambda b: [(b["from_collection"], b["from_id"])],
    "delete_edges_between_collections": lambda b: [(b["from_collection"], b["from_id"])] if b["edge_collection"] in _WATCHED_EDGES else [],
    "delete_edges_by_relationship_types": lambda b: [(b["from_collection"], b["from_id"])] if b["collection"] in _WATCHED_EDGES else [],
    "delete_nodes_and_edges": lambda b: [(b["collection"], k) for k in b["keys"]] if b["collection"] in (_R, _G) else [],
    "delete_single_record": lambda b: [(_R, b["record_id"])],
    "upsert_record_under_parent": lambda b: [(_R, getattr(b["record"], "id", None))],
    "create_record_relation": lambda b: [(_R, b["to_record_id"])] if b["relation_type"] in ("PARENT_CHILD", "ATTACHMENT") else [],
    "create_record_group_relation": lambda b: [(_R, b["record_id"])],
    "create_inherit_permissions_relation_record_group": lambda b: [(_R, b["record_id"])],
    "delete_inherit_permissions_relation_record_group": lambda b: [(_R, b["record_id"])],
    "create_inherit_permissions_relation_record": lambda b: [(_R, b["child_record_id"])],
    "delete_inherit_permissions_relation_record": lambda b: [(_R, b["child_record_id"])],
    "batch_create_edges": lambda b: _edge_targets(b["edges"], b["collection"]),
    "create_edges_if_absent": lambda b: _edge_targets(b["edges"], b["collection"]),
    "batch_delete_edges": lambda b: _edge_targets(b["edges"], b["collection"]),
    "batch_upsert_node_relations": lambda b: _edge_targets(b["edges"], CollectionNames.NODE_RELATIONS.value),
    "delete_records_and_relations": lambda b: [(_R, b["record_key"])],
    # grants: the first one added to a node, or the last removed from it, changes what its descendants are stamped with
    "batch_upsert_record_permissions": lambda b: [(_R, b["record_id"])],
    "batch_upsert_record_group_permissions": lambda b: [(_G, b["record_group_id"])],
    # removes the group with every grant it holds (PERMISSION edges), any of which may be the last on its node
    "delete_user_group_by_id": lambda b: [(CollectionNames.GROUPS.value, b["group_id"])],
}


# Writers that remove the node itself: structural whenever the node existed (the connector is resolved before the call).
_REMOVES_NODE = frozenset({"delete_record_by_key", "delete_nodes", "delete_nodes_and_edges", "delete_single_record",
                           "delete_records_and_relations", "delete_user_group_by_id"})


# Edge writers that name only one end of the edges they remove: (which end, the argument holding the edge collection). When the named end
# is not the one whose access the edge changes (`_CHILD_SIDE`) - the parent in nodeRelations, the group in belongsTo, the parent in
# inheritPermissions - the structure that changes is the other ends' (the children's), which the named node's own structure does not show.
_NAMED_END = {
    "delete_edges_from": ("from", "collection"), "delete_edges_by_relationship_types": ("from", "collection"),
    "delete_edges_between_collections": ("from", "edge_collection"),
    "delete_edges_to": ("to", "collection"), "replace_edges_to": ("to", "collection"),
}
_HIERARCHY_TYPES = ("PARENT_CHILD", "ATTACHMENT")


async def _note_removed_at_parent_end(self: GraphTransactionStore, name: str, arguments: dict, nodes: list[tuple[str, str]]) -> None:
    """Before an edge writer removes the edges at the parent end of a node: if any structural edge is there, the connectors of the named
    node and of every node at the other ends are structural. Read first, one query for the edges and one per collection for the
    other ends' connectors."""
    end, collection_arg = _NAMED_END[name]
    edge_collection = arguments[collection_arg]
    (named_collection, named_id), = nodes
    me = f"{named_collection}/{named_id}"
    read = self.graph_provider.get_edges_from_node if end == "from" else self.graph_provider.get_edges_to_node
    edges = await read(me, edge_collection, transaction=self.txn, raise_on_error=True) or []
    types = arguments.get("relationship_types")
    other_key = "_to" if end == "from" else "_from"
    other_collection = arguments.get("to_collection") if name == "delete_edges_between_collections" else None
    ends: list[tuple[str, str | None]] = []
    for e in edges:
        kind = e.get("relationshipType")
        if edge_collection == CollectionNames.NODE_RELATIONS.value and kind not in _HIERARCHY_TYPES:
            continue
        if types is not None and kind not in types:
            continue
        endpoint = "to" if end == "from" else "from"
        key, coll = e.get(f"{endpoint}_id"), e.get(f"{endpoint}_collection")  # the generic shape (Neo4j's edges-to-node)
        if not key:
            coll, _, key = str(e.get(other_key, "")).partition("/")  # the document shape
        if other_collection is not None and coll != other_collection:
            continue
        ends.append((coll or _R, key or None))
    if ends:
        await self._touch([(named_collection, named_id), *ends], subtrees=True)


def _wrap_structural(name: str, targets: Callable[[dict], list[tuple[str, str | None]]]) -> None:
    """Edge writers are idempotent (they re-create what is there), so a call counts only when the node's structure differs
    after it; a writer that removes the node counts whenever the node existed. A writer that removes the edges at the parent end of
    a node is read first (`_note_removed_at_parent_end`)."""
    original = getattr(GraphTransactionStore, name)
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not self.tracked:
            return await original(self, *args, **kwargs)
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        nodes = [(c, n) for c, n in targets(arguments) if n]
        if name in _REMOVES_NODE:
            await self._touch(nodes, removes=True)
            return await original(self, *args, **kwargs)
        if name in _NAMED_END:
            end, collection_arg = _NAMED_END[name]
            edge_collection = arguments[collection_arg]
            if edge_collection in _WATCHED_EDGES and end != _CHILD_SIDE[edge_collection]:
                if nodes:
                    await _note_removed_at_parent_end(self, name, arguments, nodes)
                # replace_edges_to also writes edges: the nodes at their child ends are compared below
                nodes = _edge_targets(arguments.get("edges") or [], edge_collection)
                nodes = [(c, n) for c, n in nodes if n]
        # a node that does not exist yet has no stamp that could go stale: only existing nodes count
        candidates = [t for t in nodes if t not in self.new_nodes]
        existing = await self._connectors_of(candidates)
        self.structural_connectors.kept.update(existing.values())
        before = await self._structures_of(list(existing))
        # The providers report the edges their statements really created. An edge another transaction removed after the read above
        # and this write put back looks unchanged to the comparison, but it was created.
        with edge_effects.track(_STRUCTURAL_EDGES) as created:
            result = await original(self, *args, **kwargs)
        after = await self._structures_of(list(existing))
        for t, connector in existing.items():
            if t[1] in created or after[t] != before[t]:
                # the target is the node whose own place or access changed, so a record's change reaches its subtree only
                self.structural_connectors.add(connector, t[1] if t[0] == _R else None)
        return result

    setattr(GraphTransactionStore, name, wrapper)


for _name, _targets in _STRUCTURAL_WRITERS.items():
    _wrap_structural(_name, _targets)


def _wrap_connector_writer(name: str, connector_of: Callable[[dict], str | None]) -> None:
    original = getattr(GraphTransactionStore, name)
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not self.tracked:
            return await original(self, *args, **kwargs)
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        connector_id = connector_of(dict(bound.arguments))
        if connector_id:
            self.structural_connectors.add(str(connector_id), removes=name == "delete_records_recursive" and bound.arguments["cascade_children"])
        return await original(self, *args, **kwargs)

    setattr(GraphTransactionStore, name, wrapper)


# writers that name their connector
_CONNECTOR_WRITERS: dict[str, Callable[[dict], str | None]] = {
    "delete_records_recursive": lambda b: b["connector_id"],
    "soft_delete_records": lambda b: b["connector_id"],
    "restore_records": lambda b: b.get("connector_id"),
    "delete_record_by_external_id": lambda b: b["connector_id"],
    # a revoked grant may be the last one on its record, and the record is named by its external id: the connector moves on every call
    "remove_user_access_to_record": lambda b: b["connector_id"],
    # the same for every grant the user holds on the connector: any of them may be the last on its record or group
    "remove_user_access_to_connector": lambda b: b["connector_id"],
}
for _name, _of in _CONNECTOR_WRITERS.items():
    _wrap_connector_writer(_name, _of)


# writers that name their connector and answer how many edges they removed: a call that removed none changed nothing, so it
# moves nothing (a connector check runs them every sync)
_CONNECTOR_WRITERS_WHEN_REMOVED: dict[str, Callable[[dict], str | None]] = {
    # every grant on the records an owner holds: any of them may be the last on its record
    "remove_grants_on_records_owned_by": lambda b: b["connector_id"],
}


def _wrap_connector_writer_when_removed(name: str, connector_of: Callable[[dict], str | None]) -> None:
    original = getattr(GraphTransactionStore, name)
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        removed = await original(self, *args, **kwargs)
        if removed and self.tracked:
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
            connector_id = connector_of(dict(bound.arguments))
            if connector_id:
                self.structural_connectors.add(str(connector_id))
        return removed

    setattr(GraphTransactionStore, name, wrapper)


for _name, _of in _CONNECTOR_WRITERS_WHEN_REMOVED.items():
    _wrap_connector_writer_when_removed(_name, _of)


# stored key -> what a document without it means
# Every node field the projector reads (`ScopeProjector` / `StampNode`): the rule, the model, deleted, placeholder; the place comes from edges and
# from the parent id a connector writes.
_RULE_FIELDS = {"accessRule": "OPEN", "permissionModel": None, "isDeleted": False, "isPlaceholder": False, "externalParentId": None}


def _norm(key: str, value: object) -> str:
    value = getattr(value, "value", value)
    return str(_RULE_FIELDS[key] if value is None else value)


def _differs(stored: dict, key: str, new: object) -> bool:
    """Old and new after defaulting both: a field missing from the stored node is its default, and a change *to* the default
    (a group that stops being record-group-level, a parent cleared) counts as much as a change away from it."""
    return _norm(key, stored.get(key)) != _norm(key, new)


def _subtree_only(collection: str, changed: set[str]) -> bool:
    """A record's own rule or parent pointer reaches the record and what hangs below it. A deletion or placeholder mark, and anything on a
    group, is left to a full pass."""
    return collection == _R and changed <= {"accessRule", "externalParentId"}


def _wrap_upsert(name: str, collection: str, fields: dict[str, str], items_arg: str) -> None:
    """An upsert that changes the access rule (or model) of an existing node: compare with what is stored, read for the whole batch with
    one query. ``fields`` maps the stored key to the model attribute."""
    original = getattr(GraphTransactionStore, name)
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not self.tracked:
            return await original(self, *args, **kwargs)
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        items = [i for i in bound.arguments[items_arg] if getattr(i, "id", None) and getattr(i, "connector_id", None)]
        stored = await self._stored(collection, [i.id for i in items])
        self.structural_connectors.kept.update(str(i.connector_id) for i in items)
        for item in items:
            doc = stored.get(item.id)
            if doc is None:
                self.new_nodes.add((collection, item.id))
            elif changed := {key for key, attr in fields.items() if hasattr(item, attr) and _differs(doc, key, getattr(item, attr))}:
                self.structural_connectors.add(str(item.connector_id), item.id if _subtree_only(collection, changed) else None)
        return await original(self, *args, **kwargs)

    setattr(GraphTransactionStore, name, wrapper)


def _wrap_patch(name: str) -> None:
    """A generic node write whose payload carries a field that decides access or place, on records or record groups: detected by
    the field, not by who calls it. The stored nodes are read with one query for the batch."""
    original = getattr(GraphTransactionStore, name)
    signature = inspect.signature(original)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not self.tracked:
            return await original(self, *args, **kwargs)
        bound = signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        collection = bound.arguments["collection"]
        if collection in (_R, _G):
            for n in bound.arguments["nodes"]:
                if n.get("connectorId"):
                    self.structural_connectors.kept.add(str(n["connectorId"]))
                elif node_id := n.get("_key") or n.get("id"):
                    self.patched_nodes.add((collection, str(node_id)))
            nodes = [(n, n.get("_key") or n.get("id")) for n in bound.arguments["nodes"] if any(k in n for k in _RULE_FIELDS)]
            stored = await self._stored(collection, [i for _, i in nodes if i])
            for node, node_id in nodes:
                if not node_id:
                    continue
                doc = stored.get(node_id)
                if doc is None:
                    self.new_nodes.add((collection, node_id))
                elif doc.get("connectorId") and (changed := {k for k in _RULE_FIELDS if k in node and _differs(doc, k, node[k])}):
                    self.structural_connectors.add(str(doc["connectorId"]), node_id if _subtree_only(collection, changed) else None)
        return await original(self, *args, **kwargs)

    setattr(GraphTransactionStore, name, wrapper)


# stored key -> the model attribute that writes it: every field of `_RULE_FIELDS`, compared when the model has the attribute
_MODEL_ATTRIBUTES = {"accessRule": "access_rule", "permissionModel": "permission_model", "isDeleted": "is_deleted",
                     "isPlaceholder": "is_placeholder", "externalParentId": "parent_external_record_id"}
assert set(_MODEL_ATTRIBUTES) == set(_RULE_FIELDS), "a field the projector reads must be compared by the upserts too"
_wrap_upsert("batch_upsert_records", _R, _MODEL_ATTRIBUTES, "records")
_wrap_upsert("batch_upsert_record_groups", _G, _MODEL_ATTRIBUTES, "record_groups")
_wrap_patch("batch_update_nodes")
_wrap_patch("batch_upsert_nodes")


# writes that move no structure: grants, memberships, people, sync points, content and indexing state, and the transaction itself
_HARMLESS_WRITERS = frozenset({
    "delete_blocks_for_records",  # blocks are content: no edge, rule or place of a node changes
    "batch_upsert_nodes", "batch_update_nodes", "batch_upsert_people",
    "forget_page_labels",  # a page's labels: no edge, rule or place of a node changes
    "upsert_person_by_email", "upsert_person_by_source_key", "ensure_app_membership", "reap_stale_external_app_relations", "create_user_group_hierarchy",
    "create_user_group_membership", "batch_create_user_app_edges", "batch_upsert_user_groups",
    "batch_upsert_app_roles", "batch_upsert_app_users", "ensure_team_app_edge", "upsert_authenticated_as", "remove_authenticated_as", "set_directory_link",
    "batch_upsert_orgs", "commit", "rollback", "publish_with_commit", "create_user_groups", "create_users", "create_orgs", "create_sync_point",
    "delete_sync_point", "update_sync_point", "update_sync_point_if", "create_sync_point_if_absent", "batch_create_entity_relations",
    "remove_nodes_by_field", "create_taxonomy_node_if_absent", "add_taxonomy_aliases", "take_back_kept_record_group",
    "batch_upsert_records", "batch_upsert_record_groups", "delete_records_recursive", "soft_delete_records", "restore_records",
    "delete_record_by_external_id", "compare_and_set_indexing_status",
    # a push claim writes the document id and version of the record, never a field that decides access or place
    "claim_push_record", "retag_push_record",
    # clears a record's entityRelations edges to one entity collection: never a hierarchy, group, inherit or grant edge
    "delete_record_entity_relations",
    # the same, replaced together with the links that follow
    "replace_record_entity_relations", "replace_records_entity_relations",
    # which knowledge base a user calls their default: a field of the user node, never an edge or an access rule
    "name_default_knowledge_base",
    # a write that only locks the app document: empty, or of the values it was just compared with
    "lock_app_if_unchanged",
    # whether a source account is still at the source: who reads through it, never a place or an access rule
    "set_source_account_state_if",
    # these write the app document, and add its connector to `structural_connectors` themselves (they are not provider
    # methods, so `_CONNECTOR_WRITERS` cannot list them)
    "set_app_access_limit", "set_app_model_under_limit", "close_app_until_checked", "reopen_checked_app", "close_app_for_resync",
    "reopen_resynced_app",
    # an empty write that only locks a record document
    "lock_record_if_present",
    # gives stored records the org they have, only to lock them before a save reads them
    "lock_stored_records",
    # writes nodes as they are, only to lock them
    "lock_nodes",
    # topics, languages, named entities and values read out of a text: never a hierarchy, group, inherit or grant edge
    "drop_derived_data",
    # edges at records that are not stored: the upsert that creates each record is noted itself. A stored record that inherited from
    # one is not: it is as after a delete of that record, which sweeps the same edge
    "delete_access_edges_of_missing_records",
    # a record's link references and the keys it can be found at: link keys, their edges and the record's digests
    "replace_record_refs", "attach_link_keys",
    # a custom source's own rows and counters (services/graph_db/ingest_rows.py): no graph node or edge
    "lock_ingest_rows", "save_ingest_rows", "touch_ingest_source", "save_ingest_details", "add_ingest_uploads", "move_ingest_upload", "save_ingest_session",
    "delete_ingest_rows", "delete_ingest_uploads", "delete_ingest_sessions",
})
CLASSIFIED_WRITERS = (
    frozenset(_STRUCTURAL_WRITERS) | frozenset(_CONNECTOR_WRITERS) | frozenset(_CONNECTOR_WRITERS_WHEN_REMOVED) | _HARMLESS_WRITERS
)


def _scoped(name: str) -> None:
    original = getattr(GraphTransactionStore, name)

    @functools.wraps(original)
    async def wrapper(self: GraphTransactionStore, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if not self.tracked:
            return await original(self, *args, **kwargs)
        token = _CLASSIFIED_SCOPE.set(name)
        try:
            return await original(self, *args, **kwargs)
        finally:
            _CLASSIFIED_SCOPE.reset(token)

    setattr(GraphTransactionStore, name, wrapper)


for _name in sorted(CLASSIFIED_WRITERS):
    if hasattr(GraphTransactionStore, _name):
        _scoped(_name)
