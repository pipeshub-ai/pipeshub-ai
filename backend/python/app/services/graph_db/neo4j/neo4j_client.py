"""
Neo4j Async Client Wrapper

This module provides an async wrapper around the official Neo4j Python driver,
handling connection pooling, transaction management, and query execution.
"""

import asyncio
import contextlib
import logging
import math
import os
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from logging import Logger
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from neo4j import (
    AsyncGraphDatabase,
    AsyncSession,
    NotificationClassification,
    NotificationDisabledClassification,
    Query,
)
from neo4j.exceptions import (
    ClientError,
    ConnectionAcquisitionTimeoutError,
    DatabaseUnavailable,
    ForbiddenOnReadOnlyDatabase,
    Neo4jError,
    NotALeader,
    ServiceUnavailable,
    SessionExpired,
    TransientError,
)

from app.exceptions.graph_db_exceptions import (
    MEMORY_LIMIT_CODES,
    GraphMemoryLimitError,
    Neo4jUnavailableError,
)
from app.services.graph_db.common.transaction_timeout import limited_transaction_timeout
from app.services.graph_db.neo4j.pool_wait import time_pool_acquires
from app.services.resource_governor.feedback import get_default_downstream_feedback
from app.utils import error_class, graph_call_metrics
from app.utils.db_query_log import note_server_ms, query_logged
from app.utils.error_class import error_text
from app.utils.logging_fields import log_event
from app.utils.store_deadline import store_timeout
from app.utils.store_tls import env_flag, store_ssl_context
from harness_core.deadline import CONNECT_TIMEOUT_S, bounded_read

if TYPE_CHECKING:
    from neo4j import AsyncResult, AsyncSession


DEFAULT_MAX_CONNECTION_POOL_SIZE = 100
# Pool wait, not query time. Was 60: a stalled pool then held every query
# for a minute before failing, which is how one leaked session per record
# turned into 1800s record timeouts instead of retryable errors.
DEFAULT_CONNECTION_ACQUISITION_TIMEOUT = 30.0
# Under the idle timeouts between us and a hosted or clustered server (a cloud
# NAT gateway drops idle flows at 350s). Those answer the next packet on a
# dropped connection with a reset, so the pool has to retire it first.
DEFAULT_MAX_CONNECTION_LIFETIME = 5 * 60.0
DEFAULT_LIVENESS_CHECK_TIMEOUT = 30.0
# Longer than any record is allowed to process (RECORD_PROCESSING_TIMEOUT,
# 1800s by default) plus a margin: a session older than this belongs to a
# caller that will never commit or abort it.
DEFAULT_STALE_SESSION_MAX_AGE = 1800.0 + 300.0
DEFAULT_REBUILD_COOLDOWN = 30.0
# After the second failed connect in a row: a server that refuses at once would otherwise be dialled, and logged, by
# every query. Not after the first, so work in flight can still move to a server that only dropped its connections.
# Short, because a server that is back stays unused for as long.
DEFAULT_CONNECT_COOLDOWN = 2.0
# Server-side bound on one explicit transaction. Shorter than the record
# budget on purpose: a transaction is one graph write at the end of a record,
# not the whole record.
DEFAULT_TRANSACTION_TIMEOUT = 120.0
# Inside the process monitor's 120 s start limit; covers the status queries too.
# A database that misses it is left to fail on its first query, as it did
# before this wait existed.
DATABASE_ONLINE_TIMEOUT = 60.0
DATABASE_ONLINE_POLL_INTERVAL = 0.5
# The driver's message when connection_acquisition_timeout elapses with every
# pooled connection checked out. Not ServiceUnavailable: the server is fine,
# this process has too many queries in flight for its pool.
_POOL_EXHAUSTED_MARKER = "failed to obtain a connection from the pool"
# A statement that lost one of these to a concurrent writer was rolled back whole.
WRITE_CONFLICT_CODES = frozenset({
    "Neo.TransientError.Transaction.DeadlockDetected",
    "Neo.TransientError.Transaction.LockAcquisitionTimeout",
})
WRITE_CONFLICT_ATTEMPTS = 6
# The server ended the transaction at its timeout and rolled it back (TransactionTimedOut,
# TransactionTimedOutClientConfiguration).
TRANSACTION_TIMED_OUT = "Neo.ClientError.Transaction.TransactionTimedOut"
# What a statement waiting on another transaction's lock gets when its own transaction times out
# meanwhile. It also follows an operator's TERMINATE or a shutdown, which a bounded retry survives.
LOCK_CLIENT_STOPPED = "Neo.ClientError.Transaction.LockClientStopped"
# A statement that can change data (a procedure CALL may; INSERT is CREATE's synonym since Neo4j 5.18); a failed one of these may still
# have written.
_MAY_WRITE = re.compile(r"\b(?:CREATE|INSERT|MERGE|SET|DELETE|REMOVE|DROP|CALL|FOREACH|LOAD\s+CSV)\b", re.IGNORECASE)
# CALL { ... } IN TRANSACTIONS commits batch by batch, so a later batch's
# conflict leaves the earlier ones written: such a statement is not sent again.
COMMITS_IN_BATCHES = re.compile(r"\}\s*IN\s+(?:\S+\s+)?(?:CONCURRENT\s+)?TRANSACTIONS\b", re.IGNORECASE)

_T = TypeVar("_T")


class LinkedPersonGone(TransientError):
    """Ours: a person to link was removed after the caller looked them up. The transaction is run again from the look-up on."""


def is_write_conflict(error: BaseException) -> bool:
    """A deadlock or lock timeout against a concurrent writer, or a person it removed (``LinkedPersonGone``)."""
    return isinstance(error, LinkedPersonGone) or (isinstance(error, TransientError) and error.code in WRITE_CONFLICT_CODES)


def lost_to_a_delete(error: BaseException) -> bool:
    """A node or relationship the statement matched was deleted by a transaction that
    committed while this one waited for its lock: a MATCH then MERGE of an edge whose
    endpoint is being deleted. Run again, the MATCH no longer finds it."""
    return (isinstance(error, ClientError) and error.code == "Neo.ClientError.Statement.EntityNotFound"
            # Not "... has been deleted in this transaction": that one is the statement's own doing.
            and (error.message or "").startswith("Unable to load "))


def is_leader_switch(error: BaseException) -> bool:
    """The cluster is electing a new leader: the member refused the statement before running it."""
    return isinstance(error, (NotALeader, ForbiddenOnReadOnlyDatabase))


async def _until_no_conflict(run: Callable[[], Awaitable[_T]]) -> _T:
    """Run a statement that commits on its own, sending it again while it loses
    a conflict: nothing of it landed. In an explicit transaction the conflict
    ended the transaction, and only its owner can run it again."""
    for attempt in range(1, WRITE_CONFLICT_ATTEMPTS):
        try:
            return await run()
        except (TransientError, ClientError) as e:
            if not (is_write_conflict(e) or lost_to_a_delete(e)):
                raise
            await asyncio.sleep(random.uniform(0.02, 0.1) * attempt)
    return await run()


def is_memory_limit(error: BaseException) -> bool:
    """The server gave up on a statement for want of transaction memory."""
    return isinstance(error, TransientError) and error.code in MEMORY_LIMIT_CODES


def _memory_limit_error(operation: str, size: int) -> GraphMemoryLimitError:
    """The error for a bulk statement the memory pool refused. The call's ``db.query.failed`` reports it at ERROR, once,
    so a caller that logs and goes on cannot hide it."""
    message = (
        f"{operation} of {size:,} rows exceeded the graph server's transaction memory pool; "
        "it was rolled back and is not retried. Raise NEO4J_MEMORY_LIMIT (the transaction memory is derived from it) or, if you pinned them, NEO4J_HEAP_MAX, NEO4J_dbms_memory_transaction_total_max or NEO4J_db_memory_transaction_max "
        "or write fewer rows at once"
    )
    return GraphMemoryLimitError(message, operation=operation, size=size)


_SKIP = (__name__,)
_CONSTRAINT_FAILED = "Neo.ClientError.Schema.ConstraintValidationFailed"


def is_constraint_failure(error: BaseException) -> bool:
    """The statement was refused by a uniqueness (or other) constraint."""
    return isinstance(error, Neo4jError) and error.code == _CONSTRAINT_FAILED


def _is_pool_exhausted(error: BaseException) -> bool:
    """Driver 6 has a class for it, outside ``ClientError``; before it was a ``ClientError`` known by its text."""
    return isinstance(error, ConnectionAcquisitionTimeoutError) or (
        isinstance(error, ClientError) and _POOL_EXHAUSTED_MARKER in str(error)
    )


def describe_neo4j_error(error: Exception) -> tuple[str | None, str, dict[str, object], bool]:
    """(code, error_class, extra fields, hide_text) of a failed call, for its log record. Driver texts can quote parameter
    values (a constraint names the clashing property's value), so they are hidden; our own texts are not."""
    if isinstance(error, GraphMemoryLimitError):
        return None, "misconfigured", {"bulk": error.operation, "size": error.size}, False
    if isinstance(error, Neo4jUnavailableError):
        return None, "unavailable", {}, False  # our own text: "driver not connected" / "reconnection failed"
    code = error.code if isinstance(error, Neo4jError) else None
    gql_status = getattr(error, "gql_status", None) if isinstance(error, Neo4jError) else None
    if isinstance(error, (ServiceUnavailable, SessionExpired)):
        cls = "unavailable"
    elif is_write_conflict(error) or lost_to_a_delete(error) or is_constraint_failure(error):
        cls = "conflict"
    elif isinstance(code, str) and code.startswith("Neo.ClientError.Security."):
        cls = "misconfigured"
    elif isinstance(code, str) and (code.startswith(TRANSACTION_TIMED_OUT) or code == LOCK_CLIENT_STOPPED):
        cls = "timeout"
    elif isinstance(gql_status, str) and gql_status.startswith("22"):
        cls = "bad_request"  # a data exception: a value the caller passed (the code may still say Statement.SyntaxError)
    elif _is_pool_exhausted(error) or is_leader_switch(error) or (
            isinstance(code, str) and code.startswith("Neo.TransientError.")):
        cls = "unavailable"
    else:
        cls = "internal"
    return code, cls, {}, True


def _logged(op: str):  # noqa: ANN202
    logged = query_logged("neo4j", op, describe=describe_neo4j_error, skip=_SKIP)
    timed = graph_call_metrics.measured("neo4j", op, skip=_SKIP)
    return lambda method: logged(timed(method))


def _server_ms(summary: Any) -> float | None:  # noqa: ANN401
    """The server's own time for a statement (time to the first row plus time to the last), or None when the summary does not say."""
    available = getattr(summary, "result_available_after", None)
    if available is None:
        return None
    return float(available) + float(getattr(summary, "result_consumed_after", None) or 0)


def _note_summary(call: object, summary: Any, run_ms: float) -> None:  # noqa: ANN401
    """What the server said about a statement: its own time, how long ``run`` took before it started, what it changed."""
    available = getattr(summary, "result_available_after", None)
    server = _server_ms(summary)
    pool = None if available is None else max(0.0, run_ms - float(available))
    call.note_server(server, pool)
    counters = getattr(summary, "counters", None)
    # By the kind of statement the server ran, not by what it changed: an idempotent MERGE or a DELETE that matched nothing is a write too.
    writes = getattr(summary, "query_type", None) in ("w", "rw") or bool(counters is not None and counters.contains_updates)
    if writes:
        changed = {n: v for n in graph_call_metrics.COUNTER_NAMES if counters is not None and (v := getattr(counters, n, 0))}
        call.note_updates(writes=True, counters=changed or None)
    else:
        call.note_updates(writes=False)


def _report_neo4j_failure(error: BaseException) -> None:
    feedback = get_default_downstream_feedback()
    if _is_pool_exhausted(error):
        feedback.report_pool_exhausted("neo4j")
    elif isinstance(error, (ServiceUnavailable, SessionExpired)):
        feedback.report_unavailable("neo4j")


def _driver_seconds(
    logger: Logger, name: str, value: float, default: float, *, allow_zero: bool,
) -> float:
    """``value`` as a finite, non-negative driver duration, else ``default``."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = math.nan
    if math.isfinite(seconds) and (seconds > 0 or (allow_zero and seconds == 0)):
        return seconds
    logger.warning("Ignoring Neo4j %s=%r; falling back to %r", name, value, default)
    return default


# What the server's notifications are reported as. The driver's own ``summary_notifications`` is deprecated, so the GQL status of each notification is
# read (the status objects carry only notifications beyond the one success or no-data status); the one the provider acts on keeps the code it had.
_NOTICE_CODES = {"01N31": "Neo.ClientNotification.Schema.HintedIndexNotFound"}
# A server before 5.23 sends notifications only; the driver gives each the status 01N42 and keeps its category. The statements here hint
# nothing but an index, so a hint notification is the hinted index's.
_HINT_NOTICE = "Neo.ClientNotification.Schema.HintedIndexNotFound"


def _notice_code(status: Any) -> str:  # noqa: ANN401
    """The code a notification is reported as: the hinted-index notice whether the server sent it with a GQL status or as a bare hint."""
    if status.gql_status in _NOTICE_CODES:
        return _NOTICE_CODES[status.gql_status]
    return _HINT_NOTICE if status.classification == NotificationClassification.HINT else status.gql_status


def neo4j_tls_options(uri: str, env: "dict[str, str] | os._Environ[str]" = os.environ) -> dict[str, Any]:
    """Driver options for NEO4J_TLS_ENABLED / NEO4J_TLS_CA_PATH / NEO4J_TLS_REJECT_UNAUTHORIZED.

    A ``+s`` or ``+ssc`` URI already turns TLS on with the system trust store, and the driver refuses an SSL context
    alongside one, so a private CA needs a plain ``bolt://`` or ``neo4j://`` URI with these variables.
    """
    if not env_flag(env, "NEO4J_TLS_ENABLED", default=False):
        return {}
    scheme = uri.split("://", 1)[0].lower()
    if "+" in scheme:
        raise ValueError(
            f"NEO4J_TLS_ENABLED=true with a {scheme}:// URI: use bolt:// or neo4j:// and let NEO4J_TLS_CA_PATH name the CA"
        )
    verify = env_flag(env, "NEO4J_TLS_REJECT_UNAUTHORIZED", default=True)
    return {"encrypted": True, "ssl_context": store_ssl_context(env.get("NEO4J_TLS_CA_PATH") or None, verify=verify)}


class Neo4jClient:
    """Async client wrapper for Neo4j driver"""

    #: Awaited as ``observer("neo4j", ["*"], ddl=False)`` after each statement that changed data, while the graph write capture is armed.
    write_observer: ClassVar[Callable[..., Awaitable[None]] | None] = None

    def __init__(
        self,
        uri: str,
        username: str,
        password: str,
        database: str,
        logger: Logger,
        *,
        max_connection_pool_size: int = DEFAULT_MAX_CONNECTION_POOL_SIZE,
        connection_acquisition_timeout: float = DEFAULT_CONNECTION_ACQUISITION_TIMEOUT,
        max_connection_lifetime: float = DEFAULT_MAX_CONNECTION_LIFETIME,
        liveness_check_timeout: float = DEFAULT_LIVENESS_CHECK_TIMEOUT,
        stale_session_max_age: float = DEFAULT_STALE_SESSION_MAX_AGE,
        rebuild_cooldown: float = DEFAULT_REBUILD_COOLDOWN,
        connect_cooldown: float = DEFAULT_CONNECT_COOLDOWN,
        explicit_transactions: bool = True,
        honour_explicit_requests: bool = True,
        transaction_timeout: float = DEFAULT_TRANSACTION_TIMEOUT,
    ) -> None:
        """
        Initialize Neo4j client.

        Args:
            uri: Neo4j connection URI (e.g., "bolt://localhost:7687" or "neo4j://localhost:7687")
            username: Database username
            password: Database password
            database: Database name (Neo4j 4.0+)
            logger: Logger instance
            max_connection_pool_size: driver pool size per event loop
            connection_acquisition_timeout: seconds a query waits for a pooled
                connection. This is pool wait, not query time: failing fast
                turns a stalled pool into one retryable error instead of a
                record that sits on its timeout budget.
            max_connection_lifetime: seconds before a pooled connection is recycled
            liveness_check_timeout: idle seconds after which a pooled connection
                is verified before reuse
            stale_session_max_age: seconds after which a transaction session
                nobody committed or aborted is closed by ``_reap_stale_sessions``
            rebuild_cooldown: minimum seconds between two rebuilds of one
                loop's driver
            connect_cooldown: seconds after the second or later failed connect in
                a row during which this loop's callers fail at once instead of
                dialling again
            explicit_transactions: open a real Neo4j transaction per
                ``begin_transaction`` so ``abort_transaction`` rolls back.
                On by default. Off, each query in a "transaction" is its own
                auto-commit and an abort only closes the session. Explicit
                transactions hold node locks until commit, so concurrent
                writers on shared nodes can deadlock (the transaction helpers
                re-run the block).
            honour_explicit_requests: let a caller ask for a real transaction
                with ``begin_transaction(explicit=True)`` while
                ``explicit_transactions`` is off. False is the kill switch:
                such a request then follows ``explicit_transactions`` too.
            transaction_timeout: server-side timeout for an explicit transaction
        """
        # Assign logger first before using it
        self.logger = logger
        self.uri = uri
        # Built here so a TLS misconfiguration fails the start, not every connect with a logged retry.
        self._tls_options = neo4j_tls_options(uri)
        self.username = username
        self.password = password
        self.database = database
        self._max_connection_pool_size = max(1, int(max_connection_pool_size))
        self._connection_acquisition_timeout = float(connection_acquisition_timeout)
        # Zero retires every connection before reuse, so each query would pay
        # a fresh connect and TLS handshake; infinity never retires one.
        self._max_connection_lifetime = _driver_seconds(
            logger, "max_connection_lifetime", max_connection_lifetime,
            DEFAULT_MAX_CONNECTION_LIFETIME, allow_zero=False,
        )
        # Zero is the driver's "check every time"; it rejects a negative value.
        self._liveness_check_timeout = _driver_seconds(
            logger, "liveness_check_timeout", liveness_check_timeout,
            DEFAULT_LIVENESS_CHECK_TIMEOUT, allow_zero=True,
        )
        self._stale_session_max_age = float(stale_session_max_age)
        self._rebuild_cooldown = float(rebuild_cooldown)
        self._connect_cooldown = float(connect_cooldown)
        self._explicit_transactions = bool(explicit_transactions)
        self._honour_explicit_requests = bool(honour_explicit_requests)
        self._transaction_timeout = float(transaction_timeout)
        # Set once a connect finds the database online. Rebuilding a driver must
        # not re-run SHOW/CREATE DATABASE against the system database: the
        # database has not gone anywhere, and a rebuild happens exactly when
        # the server is least able to answer.
        self._database_ensured = False
        self._rebuilt_at: dict[Any, float] = {}
        # Failed connects per loop: callers that waited on the connect lock while one failed share its answer, so an
        # unroutable server costs one connect timeout per wave of callers, not one per caller.
        self._connect_failures: dict[Any, int] = {}
        # Per loop: how many connects in a row have failed, and the monotonic time of the last one.
        self._connect_down: dict[Any, tuple[int, float]] = {}
        # A Neo4j driver's connection pool binds to the loop that created it,
        # so one driver cannot be shared across loops — the indexing service
        # builds this client on the main loop and runs its pipeline on a worker
        # loop. Keyed by loop, the same way QdrantService keeps its clients.
        self._drivers: dict[Any, Any] = {}
        self._driver_override: Any | None = None
        self._connect_locks: dict[Any, asyncio.Lock] = {}
        # Loops live in different threads, so the maps above are guarded by a
        # threading lock, not an asyncio one.
        self._drivers_lock = threading.Lock()
        self._active_sessions: dict[str, Any] = {}  # Track active transaction sessions
        self._session_locks: dict[str, asyncio.Lock] = {}  # Lock per transaction to prevent concurrent access
        self._session_loops: dict[str, Any] = {}  # Loop each session was opened on
        # A transaction that ran a bulk statement: (operation, rows), so a commit the memory pool refuses is named
        self._bulk_in_txn: dict[str, tuple[str, int]] = {}
        self._session_started: dict[str, float] = {}  # monotonic start, for the stale reaper
        self._active_txs: dict[str, Any] = {}  # explicit transactions, when enabled

        # Log connection details
        self.logger.info(f"Connecting to Neo4j at {uri}, database {database}")


    async def server_started_at(self) -> int | None:
        """When the server process started (epoch ms), to tell a restart: the driver reconnects an idle pool to a
        restarted server in place, so no connect shows it. ``SHOW DATABASES``' ``lastStartTime`` survives a restart."""
        rows = await self.execute_query(
            'CALL dbms.queryJmx("java.lang:type=Runtime") YIELD attributes RETURN attributes.StartTime.value AS started',
            parameters={},
        )
        return rows[0].get("started") if rows else None

    @staticmethod
    def _current_loop() -> Any:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    @property
    def driver(self) -> Any | None:
        """The driver bound to the running loop, or None if not connected here."""
        if self._driver_override is not None:
            return self._driver_override
        return self._drivers.get(self._current_loop())

    @driver.setter
    def driver(self, value: Any | None) -> None:
        """Assigning a driver serves it to every loop (tests, legacy callers);
        assigning None clears that and drops this loop's own driver."""
        if value is None:
            self._driver_override = None
            with self._drivers_lock:
                self._drivers.pop(self._current_loop(), None)
        else:
            self._driver_override = value

    async def _live_driver(self) -> Any:  # noqa: ANN401
        """This loop's driver, connected if it has none.

        Read at the moment of use, never earlier: a rebuild elsewhere that cannot reach the server leaves the loop
        with no driver. ``connect`` waits for a rebuild in progress (both hold the connect lock)."""
        driver = self.driver
        if driver is None:
            await self.connect()
            driver = self.driver
            if driver is None:
                raise Neo4jUnavailableError("Neo4j driver not connected")
        return driver

    def _connect_lock_for_current_loop(self) -> asyncio.Lock:
        """One lock per loop: an asyncio.Lock binds to the loop that first
        contends for it, so a shared one would raise on the second loop."""
        loop = self._current_loop()
        with self._drivers_lock:
            lock = self._connect_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._connect_locks[loop] = lock
            return lock

    async def connect(self) -> bool:
        """
        Create Neo4j driver and test connection.
        If the specified database doesn't exist, it will be created automatically.

        A caller that waited on the connect lock while a connect failed returns False without trying: one attempt
        answers the whole wave. In one rare sequence this also happens when the loop connected and was disconnected
        again before the caller got the lock; it then fails as ``Neo4jUnavailableError`` and the work is retried.
        A caller that comes within ``connect_cooldown`` of a second failed connect in a row gets the same answer.

        Returns:
            bool: True if connection successful
        """
        loop = self._current_loop()
        with self._drivers_lock:
            failures_before = self._connect_failures.get(loop, 0)
        async with self._connect_lock_for_current_loop():
            # Double-checked: another coroutine may have connected while we waited
            if self.driver is not None:
                return True
            with self._drivers_lock:
                if self._connect_failures.get(loop, 0) != failures_before:
                    return False  # a connect failed while this caller waited: that was its attempt too
                failed, failed_at = self._connect_down.get(loop, (0, 0.0))
            if failed > 1 and time.monotonic() - failed_at < self._connect_cooldown:
                return False
            return await self._connect_inner()

    async def _connect_inner(self) -> bool:
        """Create driver and verify connectivity.

        Must be called with this loop's connect lock already held to avoid
        deadlocks.
        """
        # Bound before the try: if the constructor itself raises, the handlers
        # below still have something to hand _close_driver_safely, which would
        # otherwise raise UnboundLocalError instead of returning False.
        driver = None
        try:
            driver = AsyncGraphDatabase.driver(
                self.uri,
                auth=(self.username, self.password),
                **self._tls_options,
                keep_alive=True,
                max_connection_lifetime=self._max_connection_lifetime,
                max_connection_pool_size=self._max_connection_pool_size,
                connection_acquisition_timeout=self._connection_acquisition_timeout,
                liveness_check_timeout=self._liveness_check_timeout,
                # The driver's default is 30 s: an unroutable server held each connect that long (ERR-UX).
                connection_timeout=CONNECT_TIMEOUT_S,
                # A query naming a property, label or relationship type no node has held yet (an optional field most
                # graphs never set) gets this notification on every run, and the driver logs it with the whole query.
                # The other classifications (deprecation, performance, hint, ...) are kept.
                notifications_disabled_classifications=[NotificationDisabledClassification.UNRECOGNIZED],
            )
            time_pool_acquires(driver, lambda seconds: get_default_downstream_feedback().report_pool_wait("neo4j", seconds))
            with self._drivers_lock:
                self._drivers[self._current_loop()] = driver

            # Test connection
            await driver.verify_connectivity()
            server_info = await driver.get_server_info()
            self.logger.info(f"Connected to {getattr(server_info, 'agent', 'Neo4j')}")  # a log line never fails the connect

            if not self._database_ensured:
                self._database_ensured = await self._ensure_database_exists()

            with self._drivers_lock:
                self._connect_down.pop(self._current_loop(), None)
            return True

        except Exception as e:
            error_class.log_failure(self.logger, "db.connect.failed", e, backend="neo4j", include_error_text=False)  # names the host
            loop = self._current_loop()
            with self._drivers_lock:
                self._connect_failures[loop] = self._connect_failures.get(loop, 0) + 1
                self._connect_down[loop] = (self._connect_down.get(loop, (0, 0.0))[0] + 1, time.monotonic())
            await self._close_driver_safely(driver)
            return False

    async def _close_driver_safely(self, failed_driver: Any = None) -> None:
        """Close the driver if it exists and reset to None.

        If failed_driver is provided, only close self.driver when it is the
        exact same instance — prevents a concurrent coroutine from closing a
        freshly created driver after reconnection.
        """
        loop = self._current_loop()
        target = failed_driver if failed_driver is not None else self._drivers.get(loop)
        if target is not None and self._drivers.get(loop) is target:
            # Dropped before the close: a reader during the close then waits for the next driver (``_live_driver``)
            # instead of opening a connection on a pool being thrown away.
            with self._drivers_lock:
                self._drivers.pop(loop, None)
            try:
                await target.close()
            except Exception:
                pass

    async def _database_rows(self, session: AsyncSession) -> list[dict[str, Any]]:
        """The database's row on each server that hosts it; empty if it does not exist."""
        # Neo4j stores database names in lowercase, and this filter is case-sensitive.
        result = await session.run(
            "SHOW DATABASES WHERE name = $dbName",
            {"dbName": self.database.lower()}
        )
        return await result.data()

    async def _ensure_database_exists(self) -> bool:
        """Create the database if it is missing, then wait until it is online.

        Returns False when it was still not online at the deadline, or when the
        check itself failed, so the next driver build checks again.
        """
        rows: list[dict[str, Any]] = []
        try:
            # Covers the queries too: one that hangs must not hold startup past the deadline.
            async with asyncio.timeout(DATABASE_ONLINE_TIMEOUT):
                async with self.driver.session(database="system") as session:
                    rows = await self._database_rows(session)
                    if not rows:
                        self.logger.info(f"Database '{self.database}' not found. Creating it...")
                        created = await session.run(f"CREATE DATABASE `{self.database}` IF NOT EXISTS")
                        await created.consume()

                    # A new database is listed before it is online, and a query in
                    # between fails with DatabaseNotFound. The same goes for one that
                    # another service created a moment ago, so an existing one waits
                    # too. Polled rather than CREATE ... WAIT: WAIT can't cover that
                    # case, and how it reports a timeout differs between Cypher versions.
                    # In a cluster a secondary can be online before a writer is elected;
                    # servers older than 5.0 have no writer column.
                    while not any(r.get("currentStatus") == "online" and r.get("writer", True) for r in rows):
                        await asyncio.sleep(DATABASE_ONLINE_POLL_INTERVAL)
                        rows = await self._database_rows(session)

            self.logger.info(f"Database '{self.database}' is online")
            return True

        except TimeoutError:
            statuses = ", ".join(str(r.get("currentStatus")) for r in rows) or "not listed"
            self.logger.warning(
                f"Database '{self.database}' is not online after {DATABASE_ONLINE_TIMEOUT:.0f}s (status: {statuses})"
            )
            return False
        except ClientError as e:
            # Community Edition hosts one database and refuses CREATE DATABASE. Any
            # other refusal (no privilege, a terminated poll) is not a verdict.
            community = e.code == "Neo.ClientError.Statement.UnsupportedAdministrationCommand"
            error_class.log_failure(self.logger, "db.schema.failed", e, level=logging.WARNING, backend="neo4j",
                                    op="ensure_database",
                                    reason="community_edition" if community else "not_checked")
            return community

    async def _close_on_owning_loop(self, resource: Any, owner: Any, what: str) -> bool:
        """Close a loop-bound resource on the loop that created it.

        Closing a driver or session from a foreign loop raises "attached to a
        different loop" and abandons the pool rather than releasing it. The
        owning loop is known here — it is the key this resource was stored
        under — so hand the close back to it while it is still running.

        Once that loop has stopped there is no thread left to run the close on
        and the pool dies with it, so the reference is dropped either way:
        keeping it would leave a dead driver in the map for `connect()` to hand
        back to the next caller.
        """
        # Resolved before the try: deciding *where* to close must not be able
        # to fail in a way that skips the close itself.
        owner_loop = owner if isinstance(owner, asyncio.AbstractEventLoop) else None
        delegate = (
            owner_loop is not None
            and owner_loop is not self._current_loop()
            and owner_loop.is_running()
        )
        try:
            if delegate:
                await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(resource.close(), owner_loop)
                )
            else:
                await resource.close()
            return True
        except Exception as e:
            self.logger.warning("Error closing %s: %s", what, error_text(e))
            return False

    def _close_could_be_retried(self, owner: Any) -> bool:
        """Whether a failed close on this resource is worth keeping around.

        Only if something could still run the close later. A loop that has
        stopped will never run another coroutine, so its driver's pool is gone
        with it and the entry is pure leak — worse, it would sit in `_drivers`
        for `connect()` to hand back on a loop that can no longer serve it.

        An owner that is not a loop at all (the explicit-assignment override,
        or a test double) closes on the caller's loop, which is running by
        definition, so a retry stays possible.
        """
        if not isinstance(owner, asyncio.AbstractEventLoop):
            return True
        return not owner.is_closed() and owner.is_running()

    async def disconnect(self) -> None:
        """Close Neo4j driver and all sessions"""
        try:
            # Forget a resource only once it is actually released. Clearing
            # first would drop the only reference to a pool that is still open,
            # leaving nothing to retry with and no way to see it again.
            # Sessions are loop-bound too, so each closes on the loop that
            # opened it (recorded at begin_transaction).
            for txn_id, session in list(self._active_sessions.items()):
                owner = self._session_loops.get(txn_id)
                closed = await self._close_on_owning_loop(
                    session, owner, f"session {txn_id}"
                )
                if not closed and self._close_could_be_retried(owner):
                    continue
                self._forget_session(txn_id)

            with self._drivers_lock:
                # A client that is connected again starts afresh. For every loop: one whose connects all failed has no driver here.
                self._connect_down.clear()
                owned = list(self._drivers.items())
            override = self._driver_override
            if override is not None:
                owned.append((None, override))

            for owner, driver in owned:
                closed = await self._close_on_owning_loop(driver, owner, "a Neo4j driver")
                if not closed:
                    if self._close_could_be_retried(owner):
                        # Still closable later: keeping it is the only way that
                        # retry can ever happen, and the lock goes with it so a
                        # later connect() on that loop still serialises.
                        continue
                    self.logger.warning(
                        "Discarding a Neo4j driver whose event loop has stopped; "
                        "its pool cannot be closed from anywhere now"
                    )
                if driver is override:
                    self._driver_override = None
                    continue
                with self._drivers_lock:
                    self._drivers.pop(owner, None)
                    self._connect_locks.pop(owner, None)
                    self._connect_failures.pop(owner, None)
                    self._rebuilt_at.pop(owner, None)
            if owned:
                self.logger.info("Disconnected from Neo4j")
        except (ClientError, ServiceUnavailable) as e:
            error_class.log_failure(self.logger, "db.disconnect.failed", e, backend="neo4j", include_error_text=False)

    @_logged("begin_transaction")
    async def begin_transaction(
        self, read: list[str], write: list[str], explicit: bool | None = None,
    ) -> str:
        """
        Begin a Neo4j transaction session.

        ``explicit`` asks for a real transaction (True) or one auto-commit per
        statement (False) for this call; None takes the setting of the client.

        Args:
            read: Collections to read from (for compatibility, not used in Neo4j)
            write: Collections to write to (for compatibility, not used in Neo4j)
            explicit: see ``opens_explicit_transaction``

        Returns:
            str: Transaction ID (session identifier)
        """
        import uuid

        # Cheap enough to run inline: it only walks the map once it is
        # holding more than half the pool, which is already a sign that
        # sessions are outliving their callers.
        if len(self._active_sessions) > self._max_connection_pool_size // 2:
            await self._reap_stale_sessions()

        # Create a new session for this transaction, on the driver as it is after the reaper's awaits
        session = (await self._live_driver()).session(database=self.database)
        txn_id = str(uuid.uuid4())
        if self.opens_explicit_transaction(explicit):
            try:
                tx = await session.begin_transaction(timeout=limited_transaction_timeout(self._transaction_timeout))
            except BaseException as e:
                _report_neo4j_failure(e)
                await session.close()
                raise
            self._active_txs[txn_id] = tx
        self._active_sessions[txn_id] = session
        self._session_locks[txn_id] = asyncio.Lock()  # Create lock for this transaction
        self._session_loops[txn_id] = self._current_loop()
        self._session_started[txn_id] = time.monotonic()

        self.logger.debug(f"Started Neo4j transaction: {txn_id}")
        return txn_id

    @property
    def explicit_transactions(self) -> bool:
        return self._explicit_transactions

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:
        """Whether ``begin_transaction(explicit=...)`` opens a real transaction.

        None follows ``explicit_transactions``. True opens one regardless,
        unless ``honour_explicit_requests`` is off. False never does: each
        query then commits on its own.
        """
        if explicit is None or (explicit and not self._honour_explicit_requests):
            return self._explicit_transactions
        return explicit

    def _forget_session(self, txn_id: str) -> None:
        self._active_sessions.pop(txn_id, None)
        self._session_locks.pop(txn_id, None)
        self._session_loops.pop(txn_id, None)
        self._session_started.pop(txn_id, None)
        self._bulk_in_txn.pop(txn_id, None)
        self._active_txs.pop(txn_id, None)

    @property
    def active_session_count(self) -> int:
        """Transaction sessions opened and not yet committed or aborted."""
        return len(self._active_sessions)

    async def _reap_stale_sessions(self) -> int:
        """Close transaction sessions older than ``stale_session_max_age``.

        Defence in depth behind the callers' own commit/abort: every such
        session holds one of the pool's connections, and a caller that was
        cancelled before it could abort (or that never used the context
        manager) would otherwise hold it until process shutdown. Under load
        that is how the pool ran dry a few hundred records in.
        """
        now = time.monotonic()
        stale = [
            txn_id
            for txn_id, started in list(self._session_started.items())
            if now - started > self._stale_session_max_age
        ]
        reaped = 0
        for txn_id in stale:
            session = self._active_sessions.get(txn_id)
            if session is None:
                self._forget_session(txn_id)
                continue
            owner = self._session_loops.get(txn_id)
            tx = self._active_txs.get(txn_id)
            if tx is not None:
                # Closing the session discards the transaction anyway; the
                # explicit rollback keeps the server from waiting out its own
                # transaction timeout first.
                await self._close_on_owning_loop(tx, owner, f"stale transaction {txn_id}")
            closed = await self._close_on_owning_loop(session, owner, f"stale session {txn_id}")
            if not closed and self._close_could_be_retried(owner):
                continue
            self._forget_session(txn_id)
            reaped += 1
        if reaped:
            self.logger.warning(
                "Neo4j: closed %d transaction session(s) older than %.0fs that were never "
                "committed or aborted (%d still open)",
                reaped, self._stale_session_max_age, len(self._active_sessions),
            )
        return reaped

    @_logged("commit_transaction")
    async def commit_transaction(self, txn_id: str) -> None:
        """
        Commit a Neo4j transaction.

        Args:
            txn_id: Transaction ID (session identifier)
        """
        if txn_id not in self._active_sessions:
            raise ValueError(f"Transaction {txn_id} not found")

        session = self._active_sessions[txn_id]
        tx = self._active_txs.get(txn_id)
        bulk = self._bulk_in_txn.get(txn_id)

        async def commit() -> None:
            if tx is not None:
                await tx.commit()

        try:
            await self._refusing_memory(commit, bulk)
            self.logger.debug(f"Committed Neo4j transaction: {txn_id}")
        finally:
            try:
                await session.close()
            finally:
                self._forget_session(txn_id)

    async def _refusing_memory(
        self, run: Callable[[], Awaitable[_T]], bulk: tuple[str, int] | None,
    ) -> _T:
        """Run a statement; a bulk one the memory pool refuses fails as ``GraphMemoryLimitError``.

        The error is raised after the handler has ended, so the driver's error is neither its
        ``__cause__`` nor its ``__context__``: a retry loop that walks the chain (the push's
        ``is_attempt_lost``) would take it for a transient failure and run it again.
        Any other statement keeps the driver's error, and the retries around it.
        """
        try:
            return await run()
        except TransientError as e:
            if not is_memory_limit(e):
                raise
            if bulk is None:
                raise  # the call's db.query.failed reports it (unavailable: possibly a concurrent large write)
        raise _memory_limit_error(bulk[0], bulk[1]) from None

    async def abort_transaction(self, txn_id: str) -> None:
        """
        Abort (rollback) a Neo4j transaction.

        Args:
            txn_id: Transaction ID (session identifier)
        """
        if txn_id not in self._active_sessions:
            raise ValueError(f"Transaction {txn_id} not found")

        session = self._active_sessions[txn_id]
        tx = self._active_txs.get(txn_id)
        try:
            if tx is not None:
                try:
                    await tx.rollback()
                except Exception as e:
                    # A transaction the server already tore down (timeout,
                    # lost connection) cannot be rolled back and needs no
                    # rollback; the session close below still releases the
                    # pooled connection either way.
                    self.logger.warning("Neo4j rollback of %s raised: %s", txn_id, error_text(e))
            await session.close()
            self.logger.debug(f"Aborted Neo4j transaction: {txn_id}")
        finally:
            self._forget_session(txn_id)

    @_logged("execute_query")
    async def execute_query(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        txn_id: str | None = None,
        *,
        plain: bool = False,
        timeout: float | None = None,
        bulk: str | None = None,
        size: int = 0,
        notices: list[str] | None = None,
        may_rebuild: bool = True,
    ) -> list[dict[str, Any]]:
        """``_execute_query``, bounded on a run's tool call by the call's remaining time (ERR-UX); the driver has
        no client-side read timeout, so a server that accepts and never answers would otherwise hold it."""
        return await bounded_read(
            "graph",
            self._execute_query(query, parameters, txn_id, plain=plain, timeout=timeout, bulk=bulk, size=size, notices=notices,
                                may_rebuild=may_rebuild),
        )

    async def _execute_query(
        self,
        query: str,
        parameters: dict[str, Any] | None = None,
        txn_id: str | None = None,
        *,
        plain: bool = False,
        timeout: float | None = None,
        bulk: str | None = None,
        size: int = 0,
        notices: list[str] | None = None,
        may_rebuild: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Execute a Cypher query with automatic reconnection on transient failures.

        Args:
            query: Cypher query string
            parameters: Query parameters
            txn_id: Optional transaction ID (if None, creates auto-commit transaction)
            plain: The statement returns only scalars, lists and maps (no node,
                relationship or path): rows are handed over as decoded,
                skipping the default conversion, which walks every element of
                every list in Python and is costly for thousands of ids.
            timeout: Server-side limit in seconds for an auto-commit query,
                including one run on a transaction's session when explicit
                transactions are off. Ignored inside an explicit transaction,
                which has its own limit.
            bulk: Names the operation of a statement that writes ``size`` rows at
                once. If the server's transaction memory pool refuses it, it fails
                as ``GraphMemoryLimitError`` and is not retried by anything above.
                Leave it out for a statement a retry can help: the pool is shared,
                and a small statement that lost it to a big one succeeds once that ends.
            notices: When a list is given, the codes of the server's notifications on this statement are appended to it
                (a hinted index that is missing or still building is a notification, not an error).
            may_rebuild: Whether a second lost connection may replace this loop's driver, which ends every other statement
                and transaction on it. False for work nobody waits for: it is retried once and then fails.

        Returns:
            List[Dict]: Query results as list of dictionaries
        """
        await self._live_driver()

        parameters = parameters or {}
        marked = (bulk, size) if bulk else None

        if txn_id:
            # Use existing transaction session with lock to prevent concurrent access
            if txn_id not in self._active_sessions:
                raise ValueError(f"Transaction {txn_id} not found")

            session = self._active_sessions[txn_id]
            lock = self._session_locks.get(txn_id)
            # With explicit transactions on, queries run inside the open
            # transaction, which carries its own limit from when it began;
            # otherwise on the session, where each is its own auto-commit and
            # takes the requested limit like any other.
            tx = self._active_txs.get(txn_id)
            runner = tx if tx is not None else session
            limit = store_timeout(timeout) if tx is None else None
            statement = Query(query, timeout=limit) if limit is not None else query

            async def run() -> list[dict[str, Any]]:
                # Serialize access to the session to prevent concurrent operations
                async with lock or nullcontext():
                    return await self._run_and_read(runner, statement, parameters, plain=plain, notices=notices)

            if marked:
                self._bulk_in_txn[txn_id] = marked
            try:
                # In an open transaction a conflict ended it: its owner runs it again.
                once = tx is not None or COMMITS_IN_BATCHES.search(query)
                return await self._refusing_memory(run if once else (lambda: _until_no_conflict(run)), marked)
            except (ClientError, ConnectionAcquisitionTimeoutError, ServiceUnavailable, SessionExpired) as e:
                _report_neo4j_failure(e)
                raise
        else:
            # Auto-commit transaction. The driver's liveness_check_timeout
            # catches most stale connections, but a race (connection dies
            # between check and use) can still occur.
            try:
                return await self._run_autocommit(
                    query, parameters, plain=plain, timeout=timeout, bulk=marked, notices=notices
                )
            except (ServiceUnavailable, SessionExpired, NotALeader, DatabaseUnavailable) as first:
                # One dead connection is not a dead driver: the pool opens a
                # fresh connection for the retry, so try that before doing
                # anything to the driver other coroutines are using. A moved
                # leader or a database briefly offline refused it before it ran.
                # An IN TRANSACTIONS statement may have committed batches first:
                # running it again would apply them twice.
                if isinstance(first, (NotALeader, DatabaseUnavailable)) and COMMITS_IN_BATCHES.search(query):
                    raise
                log_event(self.logger, "db.query.retry", level=logging.WARNING, backend="neo4j", op="execute_query",
                          outcome="retry", reason="connection_lost", error_type=type(first).__name__)
                try:
                    return await self._run_autocommit(
                        query, parameters, plain=plain, timeout=timeout, bulk=marked, notices=notices
                    )
                except (ServiceUnavailable, SessionExpired) as second:
                    if not may_rebuild:
                        raise
                    await self._rebuild_driver_if_unreachable(second)
                    return await self._run_autocommit(
                        query, parameters, plain=plain, timeout=timeout, bulk=marked, notices=notices
                    )

    async def _run_and_read(
        self, runner: Any, statement: Any, parameters: dict[str, Any], *, plain: bool,  # noqa: ANN401
        notices: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """One statement on a session or transaction, its rows read; the server's figures go to the call being measured.

        ``notices``: when a list is given, the codes of the server's notifications on this statement are appended to it (a hinted index that is
        missing or still building is a notification, not an error). A caller that asks for them gets them whether or not a call is measured."""
        may_write = Neo4jClient.write_observer is not None and bool(_MAY_WRITE.search(str(getattr(statement, "text", statement))))
        try:
            return await self._run_and_read_once(runner, statement, parameters, plain=plain, notices=notices, may_write=may_write)
        except BaseException:
            observer = Neo4jClient.write_observer
            if observer is not None and may_write:  # an auto-commit statement may commit before its result is read
                with contextlib.suppress(Exception):  # the statement's own error is the answer
                    await observer("neo4j", ["*"], ddl=False, unsure=True)
            raise

    async def _run_and_read_once(
        self, runner: Any, statement: Any, parameters: dict[str, Any], *, plain: bool,  # noqa: ANN401
        notices: list[str] | None = None, may_write: bool = False,
    ) -> list[dict[str, Any]]:
        call = graph_call_metrics.current_call()
        if call is None:
            return await self._rows(await runner.run(statement, parameters), plain=plain, notices=notices, logger=self.logger,
                                    may_write=may_write)
        started = time.perf_counter()
        result = await runner.run(statement, parameters)
        run_ms = (time.perf_counter() - started) * 1000.0
        read: list[Any] = []
        rows = await self._rows(result, plain=plain, notices=notices, summary=read, logger=self.logger, may_write=may_write)
        if read:      # the summary _rows read, not a second read of it
            try:
                _note_summary(call, read[0], run_ms)
            except Exception as e:  # the rows are in hand: a summary the driver cannot give costs a figure, not the call
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, level=logging.DEBUG, backend="neo4j",
                                        op="result_summary", include_error_text=False)
        return rows

    @staticmethod
    async def _rows(
        result: "AsyncResult", *, plain: bool, notices: list[str] | None = None, summary: list[Any] | None = None,
        logger: logging.Logger | None = None, may_write: bool = False,
    ) -> list[dict[str, Any]]:
        observer = Neo4jClient.write_observer
        if not plain:
            rows = await result.data()
        else:
            keys = result.keys()
            rows = [dict(zip(keys, values)) for values in await result.values()]
        # One read of the summary serves both: what the server spent, for the slow-query record (tells a heavy statement from one that
        # waited for a pooled connection or the event loop), and the notifications a caller asked for. A timing never fails the query;
        # a caller that asked for notifications does not go without them.
        try:
            read = await result.consume()
        except Exception as e:
            if notices is not None:
                raise
            if observer is not None and may_write:  # the call goes on as if it worked: whether it wrote is unknown, so it is held
                await observer("neo4j", ["*"], ddl=False, unsure=True)
            error_class.log_failure(logger or logging.getLogger(__name__), "graph.provider.step_failed", e, level=logging.DEBUG,
                                    backend="neo4j", op="result_summary", include_error_text=False)
            return rows
        if observer is not None and read.counters.contains_updates:
            await observer("neo4j", ["*"], ddl=False)
        if summary is not None:
            summary.append(read)      # the caller that measures the call reads the figures from this one
        try:
            server_ms = _server_ms(read)
            if server_ms is not None:       # a summary that gives no time notes nothing: an unknown time is not 0 ms
                # What else the summary says about the statement, for the slow-query record.
                from app.utils.db_query_log import note_statement_facts
                note_statement_facts(
                    int(server_ms), rows=len(rows), database=getattr(read, "database", None), query_type=getattr(read, "query_type", None),
                    available_ms=getattr(read, "result_available_after", None),
                )
                note_server_ms(int(server_ms))
        except Exception as e:
            error_class.log_failure(logger or logging.getLogger(__name__), "graph.provider.step_failed", e, level=logging.DEBUG,
                                    backend="neo4j", op="server_ms", include_error_text=False)
        if notices is not None:
            notices.extend(_notice_code(s) for s in read.gql_status_objects if s.is_notification)
        return rows

    async def _run_autocommit(
        self, query: str, parameters: dict[str, Any], *, plain: bool = False, timeout: float | None = None,
        bulk: tuple[str, int] | None = None, notices: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        async def run() -> list[dict[str, Any]]:
            async with (await self._live_driver()).session(database=self.database) as session:
                limit = store_timeout(timeout)  # read per attempt: a retry has less time left
                statement = Query(query, timeout=limit) if limit is not None else query
                return await self._run_and_read(session, statement, parameters, plain=plain, notices=notices)

        try:
            once = COMMITS_IN_BATCHES.search(query)
            return await self._refusing_memory(run if once else (lambda: _until_no_conflict(run)), bulk)
        except (ClientError, ConnectionAcquisitionTimeoutError, ServiceUnavailable, SessionExpired) as e:
            _report_neo4j_failure(e)
            raise

    async def _rebuild_driver_if_unreachable(self, cause: Exception) -> None:
        """Replace this loop's driver only once it is proven unreachable.

        Closing a driver closes every connection in its pool, including the
        ones other coroutines are mid-query on, and invalidates every open
        transaction session -- so it is the last resort, not the first
        response to a single ``ServiceUnavailable``. ``verify_connectivity``
        decides; a driver that can still reach the server keeps its pool and
        the caller simply retries on it. Rebuilds are rate-limited per loop so
        a server that is flapping cannot make every failing query tear the
        pool down again.
        """
        stale_driver = self.driver
        if stale_driver is None:
            if not await self.connect():
                raise Neo4jUnavailableError("Neo4j reconnection failed") from cause
            return
        try:
            await stale_driver.verify_connectivity()
        except Exception:
            pass
        else:
            return

        loop = self._current_loop()
        async with self._connect_lock_for_current_loop():
            if self.driver is not stale_driver:
                # Another coroutine already replaced the driver.
                return
            now = time.monotonic()
            with self._drivers_lock:
                last_rebuild = self._rebuilt_at.get(loop, 0.0)
            since = now - last_rebuild
            if since < self._rebuild_cooldown:
                raise Neo4jUnavailableError(
                    f"Neo4j driver was rebuilt {since:.0f}s ago and is unreachable again; "
                    f"not rebuilding within {self._rebuild_cooldown:.0f}s"
                ) from cause
            self.logger.warning(
                "Neo4j driver unreachable — rebuilding its connection pool: %s", type(cause).__name__  # its text names hosts
            )
            with self._drivers_lock:
                self._rebuilt_at[loop] = now
            await self._close_driver_safely(stale_driver)
            if not await self._connect_inner():
                raise Neo4jUnavailableError("Neo4j reconnection failed") from cause

    def get_session(self, txn_id: str) -> "AsyncSession":
        """
        Get the session for a transaction ID.

        Args:
            txn_id: Transaction ID

        Returns:
            Neo4j session object
        """
        if txn_id not in self._active_sessions:
            raise ValueError(f"Transaction {txn_id} not found")
        return self._active_sessions[txn_id]

