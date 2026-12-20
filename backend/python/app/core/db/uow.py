"""KernelDB: pools, the unit of work, the prologue and the retry table.

Every statement runs inside a unit of work (UoW): one transaction whose first statement (the prologue) switches to the
service role and writes the org, request id, timeouts and plan mode with ``set_config(..., true)``. Nothing is ever set
at session level, so a pooled server connection carries no state from one client to the next.

The org comes only from the ambient :mod:`app.core.org_context`; there is no parameter to pass one.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import logging
import random
import re
import threading
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, TypeVar, cast

import asyncpg

from app import edition
from app.core import org_context
from app.core.db import capabilities as caps_mod
from app.core.db import catalog
from app.core.db.config import TIMEOUT_CLASSES, DbConfig
from app.core.db.errors import (
    CommitOutcomeUnknown,
    ConnectionLost,
    DbConfigError,
    DbError,
    DbTimeout,
    DeadlockDetected,
    FailedTransaction,
    LockTimeout,
    PoolTimeout,
    ProfileEpochMismatch,
    PrologueFailed,
    RetryableConflict,
    SerializationConflict,
    SessionRoleLeak,
    UnsupportedIsolation,
    UowUsageError,
    WritesRefused,
)
from app.core.db.pool import connect_failure, create_pool, lost_state
from app.services.graph_db import attr_rev
from app.telemetry.backend import METRICS_BACKEND
from app.utils import db_query_log, error_class, graph_call_metrics

logger = logging.getLogger(__name__)
T = TypeVar("T")
Isolation = Literal["read_committed", "repeatable_read", "serializable"]

_BUCKETS = (0.001, 0.005, 0.02, 0.1, 0.5, 2, 10, 60)
QUERY_SECONDS = METRICS_BACKEND.histogram("pipeshub_pg_query_seconds", "Statement duration", ["service", "site", "class"], _BUCKETS)
UOW_SECONDS = METRICS_BACKEND.histogram("pipeshub_pg_uow_seconds", "Unit of work duration", ["service", "outcome"], _BUCKETS)
POOL_WAIT = METRICS_BACKEND.histogram("pipeshub_pg_pool_wait_seconds", "Wait for a pooled connection", ["service"], _BUCKETS)
RETRIES = METRICS_BACKEND.counter("pipeshub_pg_retries_total", "Unit-of-work retries", ["code"])
ROLE_LEAKS = METRICS_BACKEND.counter("pipeshub_pg_session_role_leak_total", "Session-level SET ROLE found on a pooled connection", ["service"])
ORG_MISSING = METRICS_BACKEND.counter("pipeshub_org_context_missing_total", "Unit of work started without a usable org context", ["service"])

# Frames the db.query records skip to find the caller: this runtime and the graph provider's plumbing.
QUERY_LOG_SKIP = ("app.core.db", "app.services.graph_db.postgres.base")
_SITE = re.compile(r"/\*\s*pipeshub:([A-Za-z0-9_.]{1,80})\s*\*/")
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_IDENT = re.compile(r"[a-z_][a-z0-9_]{0,62}")
# A statement may not change the unit's identity (org, role) or its request id once the prologue has set them.
# The session form of SET counts only where a statement can start (text start, after ';', a quote or '$' so that EXECUTE 'SET ROLE ..' and
# dollar-quoted bodies are covered, or a PL/pgSQL BEGIN/THEN/ELSE/LOOP): `UPDATE t SET role = $1` sets a column and is allowed.
_REBIND = re.compile(
    r"set_config\s*\(\s*'(app\.|role|session_authorization)"
    r"|(?:^|;|'|\$|\b(?:begin|then|else|loop)\b)\s*set\s+(local\s+|session\s+)?(app\.|role\b|session\s+authorization)",
    re.I,
)
_COMMENTS = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
# Transaction control belongs to the runtime (and to tx.savepoint); a statement that ends or splits the unit is refused.
# A statement that writes the graph's documents or edges: the guard of the projection into kg (app.services.graph_db.postgres.kg) looks at these before they run. What the unit
# wrote is not decided by this text but by the capture trigger, which marks the transaction (kg.wrote), so a form this misses is still projected.
# A unit that queued a NOTIFY takes the database-wide notification-queue lock at COMMIT, held by every other notifying unit until its commit is
# durable. The unit's lock_timeout would then cancel the COMMIT itself (55P03) whenever another commit is slow: for its COMMIT it waits as long
# as its statement_timeout instead. Never unbounded: the server turns statement_timeout off before it commits (finish_xact_command), so the
# lock_timeout is the COMMIT's only bound.
COMMIT_LOCK_WAIT = "/* pipeshub:kernel.commit_lock_wait */ SELECT set_config('lock_timeout', $1, true)"
NOTIFY = "/* pipeshub:kernel.notify */ SELECT pg_notify($1, $2)"
_GRAPH_DML = re.compile(r'\b(?:insert\s+into|update(?:\s+only)?|delete\s+from(?:\s+only)?|merge\s+into(?:\s+only)?)\s+"?graph"?\s*\.\s*"?(?:nodes|edges)"?\b', re.I)
_TXN_CONTROL = re.compile(r"(begin|commit|rollback|end|abort|savepoint|release|start\s+transaction|prepare\s+transaction)\b")
# Comments, dollar-quoted bodies (DO blocks, function bodies) and string literals are blanked before looking at statements.
_SQL_NOISE = re.compile(r"/\*.*?\*/|--[^\n]*|(\$[A-Za-z_]*\$).*?\1|'(?:[^']|'')*'", re.S)

_LOCKING_CLAUSE = re.compile(r"\bfor\s+(?:no\s+key\s+)?update\b", re.I)      # a locking read (SELECT ... FOR UPDATE) writes nothing
_WRITE_SQL = re.compile(r"\b(?:insert\s+into|update\s+(?:only\s+)?[\"\w]|delete\s+from|merge\s+into)", re.I)


_GRAPH_SQL = re.compile(r'\bgraph"?\s*\.\s*"?[a-z_]', re.I)


def _on_graph(sql: str) -> bool:
    """Whether a statement names the ``graph`` schema (its tables and functions), the only ones the graph call metrics count."""
    return bool(_GRAPH_SQL.search(_SQL_NOISE.sub(" ", sql)))


def _writes(op: str, sql: str) -> bool | None:
    """Whether a statement changes data, for the graph call metrics (a write that names a record is not a read of it): ``execute`` and
    ``executemany`` do by their kind, a ``fetch*`` does when it is a DML with ``RETURNING``. A plain read is left unclassified."""
    if op in ("execute", "executemany"):
        return True
    return True if _WRITE_SQL.search(_LOCKING_CLAUSE.sub(" ", _SQL_NOISE.sub(" ", sql))) else None


COMMIT_PROBE = True  # ask the server before COMMIT whether the transaction is still alive (write units)
_current_tx: contextvars.ContextVar[Tx | None] = contextvars.ContextVar("pg_current_tx", default=None)
_COLTYPE = re.compile(r"[a-z][a-z0-9_ ]{0,40}(\(\d{1,4}(,\d{1,4})?\))?(\[\])?")
_ISOLATION = ("read_committed", "repeatable_read", "serializable")
RETRIES_MAX = 3
BACKOFF_BASE_S = 0.01
JOBS_ROLE = "pipeshub_jobs"
ABORT_TIMEOUT_S = 5.0

# One round trip. ``pre`` is read before the role switch; the LATERAL subquery is correlated so it runs after it.
# A role other than 'none' here is a session-level SET ROLE left behind by an earlier client.
# The statement is parsed as the LOGIN, which holds no privileges until the switch, so only write UoWs (which call the
# fence function) reference ``kernel``; the login needs USAGE on that schema and EXECUTE on the fence for them.
# pipeshub.attr_rev_write is the release switch attr_rev.ATTR_REV_WRITE, set in every unit so the graph triggers that write attrRev,
# changedAt and the deletion log (graph_0042, graph_0043) follow the code that reads them, never a database default (see ``_check_release_settings``).
# JIT is off in every unit: its statements read rows by key, and the planner's estimate for a list of keys (or a plan with nodes disabled) passes
# jit_above_cost at a few thousand keys, where compiling costs 100-400 ms for a read of a few ms. Set here, it holds on any server (a managed one's configuration and roles are not ours to change).
_PROLOGUE = """
WITH pre AS MATERIALIZED (SELECT current_setting('role') AS r, set_config('app.org_id', $2, true) AS org)
SELECT pre.r, now() AS started{fence_out} FROM pre, LATERAL (
  SELECT set_config('role', $1, true), set_config('app.request_id', $3, true),
         set_config('statement_timeout', $4, true), set_config('lock_timeout', $5, true),
         set_config('plan_cache_mode', $6, true), set_config('jit', 'off', true),
         CASE WHEN $7 <> '' THEN set_config('work_mem', $7, true) END, set_config('pipeshub.attr_rev_write', $8, true){fence}
  WHERE pre.r IS NOT NULL AND pre.org IS NOT NULL) s
"""
PROLOGUE_READ = _PROLOGUE.format(fence="", fence_out="")
# The fence is VOLATILE (a STABLE one with an unused result would be dropped by the planner) and asserts READ COMMITTED; its
# output column is also referenced by the outer SELECT, so the call stays whatever the planner does with an unused column. It reads
# the unit's org from app.org_id, which ``pre`` sets: ``s`` reads pre.org, so it runs after the materialized ``pre`` (an order given
# by that dependency, not by the order of the expressions in one select list, which PostgreSQL does not define).
PROLOGUE_WRITE = _PROLOGUE.format(fence=",\n         kernel.assert_profile_epoch($9) AS fence", fence_out=", s.fence")


ATTR_REV_WRITE_SETTING = "pipeshub.attr_rev_write"
# The defaults a session of this app starts with: the database's, and those of the login it connects as (in this database or all).
RELEASE_SETTINGS_SQL = """/* pipeshub:kernel.release_settings */ SELECT current_setting('pipeshub.attr_rev_write', true) AS here,
  (SELECT array_agg(c) FROM pg_db_role_setting s, unnest(s.setconfig) AS c
   WHERE s.setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
     AND s.setrole IN (0, (SELECT oid FROM pg_roles WHERE rolname = session_user))
     AND c LIKE 'pipeshub.attr\\_rev\\_write=%') AS defaults"""


def attr_rev_write_setting() -> str:
    """The value every unit gives ``pipeshub.attr_rev_write``: the release switch, read at call time."""
    return "on" if attr_rev.ATTR_REV_WRITE else "off"


async def _check_release_settings(tx: Tx) -> None:
    """With the release switch on, refuse to start when the unit's prologue did not carry it, or when the database's default or
    the app login's disagrees: a session of that login outside a unit would then write records without bumping them. Off, every
    unit sets 'off' itself and a stale default changes nothing the app writes, so nothing is checked; another role's default is
    that role's business (an operator may pin a restore role off)."""
    if not attr_rev.ATTR_REV_WRITE:
        return
    want = attr_rev_write_setting()
    row = await tx.fetchrow(RELEASE_SETTINGS_SQL)
    here = row["here"] if row else None
    stale = sorted({c.partition("=")[2] for c in (row["defaults"] or [])} - {want}) if row else []
    if here != want or stale:
        raise DbConfigError(f"{ATTR_REV_WRITE_SETTING} is {here!r} in a unit and {stale or 'unset'} as a database or login default; "
                            f"the code's release switch says {want!r}")


def safe_request_id(rid: str | None) -> str:
    """A request id comes from a client header: anything outside ``[A-Za-z0-9._:-]{1,64}`` is replaced by a hash."""
    if rid and _REQUEST_ID.fullmatch(rid):
        return rid
    return "invalid-" + hashlib.sha256((rid or "").encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class OrgLimits:
    """Guardrails a caller can supply for a unit of work. They can lower the class defaults, never raise them."""

    statement_timeout_ms: int | None = None
    work_mem_kb: int | None = None


OrgLimitsHook = Callable[[str], Awaitable[OrgLimits | None]]


class Tx:
    """The handle a UoW body uses. Valid only inside the ``async with`` / callable that received it."""

    def __init__(self, con: asyncpg.Connection, db: KernelDB, *, klass: str, idempotent: bool, request_id: str) -> None:
        self._con, self._db, self._class, self.idempotent, self.request_id = con, db, klass, idempotent, request_id
        self.completed = 0
        self.commit_sent = False
        task = None
        self.started: object = None  # transaction_timestamp() read by the prologue
        self.discard = False  # the connection left the transaction (early COMMIT or ROLLBACK): it must not be reused
        with suppress(RuntimeError):  # no running loop (unit tests build a Tx directly)
            task = asyncio.current_task()
        self.cancelling_at_start = task.cancelling() if task else 0
        self.failed = False  # a statement failed and no savepoint rollback has undone it since
        self.org_id = ""  # the org the unit is bound to
        self.role = ""  # the database role the unit runs as
        self.notified = False  # the unit queued a NOTIFY through notify() (COMMIT_LOCK_WAIT)
        self.kg_dirty = False  # a statement of this unit that the guard recognised writes graph.nodes or graph.edges (the capture trigger's mark is the authority)
        self.before_commit: list[Callable[[Tx], Awaitable[None]]] = []  # run last, right before COMMIT (after the pre-commit hook)
        self.snapshot = False  # a read-only unit whose statements all read one snapshot (repeatable read or serializable)
        self.kg_served: dict[str, bool] = {}  # kg.drainer.serving_apps' answer per connector, kept for a snapshot unit only (its answer cannot change inside it)
        self.access_prefetch: Any = None  # access.Prefetch of the check running in this unit, while it runs
        self.access_known: Any = None  # the node info the check running in this unit has read (access._known), while it runs
        self._open = True

    @staticmethod
    def _check_usage(sql: str) -> None:
        if why := _text(sql).refusal:
            raise UowUsageError(why)

    def _record(self, op: str, site: str | None, started: float, error: Exception | None = None, sqlstate: str | None = None) -> None:
        """The statement's db.query record: failed, or slow (the caller has checked the threshold)."""
        db_query_log.query_ended(logger, "postgres", op, started, error, describe=functools.partial(describe_pg_error, sqlstate=sqlstate),
                                 skip=QUERY_LOG_SKIP, site=site, db_request_id=self.request_id)

    async def _run(self, op: str, sql: str, *args: object, internal: bool = False) -> Any:  # noqa: ANN401
        if not self._open:
            raise RuntimeError("transaction handle used outside its unit of work")
        text = _text(sql)
        if not internal:
            if text.refusal:
                raise UowUsageError(text.refusal)
            # the hook may refuse (strict mode): before the statement runs. False: a writer the kg does not project, whose unit is
            # projected only when the capture trigger marked it (kg.wrote)
            if (hook := self._db.graph_write_hook) is not None and text.graph_dml and hook(self, sql) is not False:
                self.kg_dirty = True
        catalog.record(sql, args)
        site = text.site
        t0 = time.perf_counter()
        try:
            # Only the graph's own statements are graph calls: the unit of work also carries the broker, the KV store and pgvector.
            measure = (
                graph_call_metrics.graph_call("postgres", op, skip=QUERY_LOG_SKIP, name=site, values=args,
                                              writes=True if op in ("execute", "executemany") else text.writes)
                if text.on_graph else graph_call_metrics.not_measured()
            )
            with measure as call:
                result = await getattr(self._con, op)(sql, *args)
                call.set_rows(result)
        except BaseException as e:  # a cancelled statement also aborts the transaction; it is no failed query and writes nothing
            self.failed = True
            if isinstance(e, Exception):
                mapped = self._db.map_error(e, self)
                self._record(op, site, t0, mapped, getattr(e, "sqlstate", None))
                raise mapped from e
            raise
        finally:
            QUERY_SECONDS.observe(self._db.cfg.service, site, self._class, value=time.perf_counter() - t0)
        threshold = db_query_log.slow_query_ms()
        if threshold and (time.perf_counter() - t0) * 1000 >= threshold:
            self._record(op, site, t0)
        self._verify_in_transaction()
        self.completed += 1
        return result

    def _verify_in_transaction(self) -> None:
        """Protocol-level check behind the text guard: the server must still report an open transaction.

        An early COMMIT/ROLLBACK that got past the text guard cannot be undone, but it is detected at once: the unit fails
        loudly and the connection is discarded.
        """
        if not self._con.is_in_transaction():
            self.failed = True
            self.discard = True
            raise UowUsageError("the statement ended the unit's transaction; the connection was discarded")

    async def fetch(self, sql: str, *args: object) -> list[asyncpg.Record]:
        return await self._run("fetch", sql, *args)

    async def fetchrow(self, sql: str, *args: object) -> asyncpg.Record | None:
        return await self._run("fetchrow", sql, *args)

    async def fetchval(self, sql: str, *args: object) -> Any:  # noqa: ANN401
        return await self._run("fetchval", sql, *args)

    async def execute(self, sql: str, *args: object) -> str:
        return await self._run("execute", sql, *args)

    async def executemany(self, sql: str, args: Sequence[Sequence[Any]]) -> None:
        await self._run("executemany", sql, args)

    async def copy_into_temp(self, table: str, columns: Mapping[str, str], records: Sequence[Sequence[Any]]) -> None:
        """Stage rows in ``CREATE TEMP TABLE ... ON COMMIT DROP`` (COPY straight into an RLS table is refused).

        Needs the TEMP privilege, which only COPY writers hold. ``columns`` maps names to types; both are validated.
        """
        if not _IDENT.fullmatch(table) or not columns:
            raise ValueError(f"invalid staging table {table!r}")
        for name, typ in columns.items():
            if not _IDENT.fullmatch(name) or not _COLTYPE.fullmatch(typ):
                raise ValueError(f"invalid staging column {name!r} {typ!r}")
        ddl = ", ".join(f"{n} {t}" for n, t in columns.items())
        await self._run("execute", f"/* pipeshub:kernel.stage */ CREATE TEMP TABLE {table} ({ddl}) ON COMMIT DROP")
        t0 = time.perf_counter()
        try:
            await self._con.copy_records_to_table(table, records=records, columns=list(columns))
            self._verify_in_transaction()
            threshold = db_query_log.slow_query_ms()
            if threshold and (time.perf_counter() - t0) * 1000 >= threshold:
                self._record("copy", None, t0)
        except UowUsageError:
            raise
        except BaseException as e:
            self.failed = True
            if isinstance(e, Exception):
                mapped = self._db.map_error(e, self)
                self._record("copy", None, t0, mapped, getattr(e, "sqlstate", None))
                raise mapped from e
            raise

    @asynccontextmanager
    async def savepoint(self, name: str, *, prelude: str | None = None) -> AsyncIterator[None]:
        """Recover from a statement error inside the unit: the only way to continue after one.

        The body's exception is re-raised after ``ROLLBACK TO``; the unit stays usable and no longer counts as failed.
        Swallowing the error inside the block (instead of letting it leave) leaves the unit failed.
        ``prelude``: a statement with no parameters run first inside the savepoint, sent with ``SAVEPOINT`` in one round trip.
        """
        if not _IDENT.fullmatch(name):
            raise ValueError(f"invalid savepoint name {name!r}")
        if prelude is None:
            await self._run("execute", f"/* pipeshub:kernel.savepoint */ SAVEPOINT {name}", internal=True)
        else:
            self._check_usage(prelude)
        mark = len(self.before_commit)
        try:
            if prelude is not None:      # inside the block: a prelude that fails is rolled back to the savepoint, as a statement of the body is
                await self._run("execute", f"/* pipeshub:kernel.savepoint */ SAVEPOINT {name}; {prelude}", internal=True)
            yield
        except Exception:
            t0 = time.perf_counter()
            try:
                # one round trip: in a multi-statement string a failed ROLLBACK TO skips the RELEASE, as two calls would
                await self._con.execute(f"ROLLBACK TO SAVEPOINT {name}; RELEASE SAVEPOINT {name}")
            except Exception as e:
                self.failed = True
                mapped = self._db.map_error(e, self)
                self._record("rollback_to", "kernel.savepoint", t0, mapped, getattr(e, "sqlstate", None))
                raise mapped from e
            del self.before_commit[mark:]  # what the rolled-back block registered (an event of its write) is rolled back with it
            self.failed = False
            raise
        else:
            if self.failed:  # the error was swallowed inside the block: nothing can be released or recovered
                raise FailedTransaction("a statement failed inside the savepoint block and its error was swallowed")
            await self._run("execute", f"/* pipeshub:kernel.savepoint */ RELEASE SAVEPOINT {name}", internal=True)

    async def fetch_custom_plan(self, sql: str, *args: object) -> list[asyncpg.Record]:
        """``fetch`` planned for these arguments every time, whatever the unit's plan mode. For a statement whose generic plan (what a prepared statement
        gets from its sixth run on) reads far more than its custom plan; the rest of the unit keeps its mode, which is put back afterwards. A failed
        statement leaves the unit failed."""
        self._check_usage(sql)  # a refusal must come before the mode changes: nothing would put it back
        was = await self._run("fetchval", "/* pipeshub:kernel.plan_mode */ SELECT current_setting('plan_cache_mode')", internal=True)
        mode = "/* pipeshub:kernel.plan_mode */ SELECT set_config('plan_cache_mode', $1, true)"
        if was != "force_custom_plan":
            await self._run("execute", mode, "force_custom_plan", internal=True)
        rows = await self._run("fetch", sql, *args)
        if was != "force_custom_plan":
            await self._run("execute", mode, was, internal=True)
        return rows

    def _close(self) -> None:
        self._open = False


async def notify(tx: Tx, channel: str, payload: str = "") -> None:
    """Queue a NOTIFY on ``channel``, sent at the unit's COMMIT. The only way app code notifies (a source guard holds it to that): it marks the
    unit, whose COMMIT then waits for the notification-queue lock up to its statement timeout (COMMIT_LOCK_WAIT)."""
    tx.notified = True
    await tx.execute(NOTIFY, channel, payload)


def _site(sql: str) -> str:
    m = _SITE.search(sql[:200])
    return m.group(1) if m else "untagged"


class _Text(NamedTuple):
    """What ``Tx._run`` reads from a statement's text. Each field is a pure function of the text alone."""

    refusal: str | None  # why the unit refuses the statement (Tx._check_usage), or None
    graph_dml: bool  # it writes graph.nodes or graph.edges: the kg guard looks at it before it runs
    on_graph: bool  # it names the graph schema: a graph call for the metrics
    writes: bool | None  # what _writes answers for a fetch of it
    site: str


def _refusal(sql: str) -> str | None:
    if _REBIND.search(_COMMENTS.sub(" ", sql)):
        return "a statement may not change the unit's org, role or settings"
    if any(_TXN_CONTROL.match(" ".join(st.lower().split())) for st in _SQL_NOISE.sub(" ", sql).split(";")):
        return "transaction control statements are not allowed inside a unit; use tx.savepoint()"
    return None


# The regex passes above cost about a tenth of a listing's event-loop time when run per statement, and the texts repeat: they are kept per
# exact text (a str key compares by value, so two texts never share an answer). Bounded, as a few statements are built per call.
TEXT_MEMO_MAX = 1024
TEXT_MEMO_CHARS = 32_768  # a longer text is judged every time, so the memo holds at most TEXT_MEMO_MAX x this many characters


@functools.lru_cache(maxsize=TEXT_MEMO_MAX)
def _text_memo(sql: str) -> _Text:
    return _judge(sql)


def _judge(sql: str) -> _Text:
    return _Text(_refusal(sql), bool(_GRAPH_DML.search(_SQL_NOISE.sub(" ", sql))), _on_graph(sql), _writes("fetch", sql), _site(sql))


def _text(sql: str) -> _Text:
    return _text_memo(sql) if len(sql) <= TEXT_MEMO_CHARS else _judge(sql)


MAX_SIDE_LOOPS = 4  # event loops besides the one that started KernelDB (the indexing consumers each run one)


_writes_refused = threading.Event()
_reads_only: contextvars.ContextVar[bool] = contextvars.ContextVar("pipeshub_reads_only", default=False)
# The writes a process that refuses writes may still make, each by name (``allowed_write``). Every other write unit stays refused.
# kg.demote_request: the request row (and notice) that asks the worker to take a connector whose kg differs from the walk back to the walk
# (``kg.net._ask``); without it only the process that saw the difference would stop trusting kg.
ALLOWED_WRITES = frozenset({"kg.demote_request"})
_allowed_write: contextvars.ContextVar[str | None] = contextvars.ContextVar("pipeshub_allowed_write", default=None)


def refuse_writes() -> None:
    """From now on every write unit of work in this process raises ``WritesRefused`` before it takes a connection. For a process that
    serves reads only (``app.kh_read_main``): its read units already run ``READ ONLY``, and this turns a write on its path into a loud error."""
    _writes_refused.set()


def writes_refused() -> bool:
    """Whether this process (``refuse_writes``) or the work in hand (``reads_only``) may not write: the stores' own setup steps ask too."""
    return _writes_refused.is_set() or _reads_only.get()


def _refuse_a_write(*, write: bool) -> None:
    # Before a pool is resolved: on a new event loop that would open a connection first, and a failing one would hide the refusal.
    if write and writes_refused():
        if (name := _allowed_write.get()) is None:
            raise WritesRefused("this process serves reads only")
        logger.info("db.allowed_write %s in a process that refuses writes", name)


@contextmanager
def allowed_write(name: str) -> Iterator[None]:
    """Let the write units inside this block run where writes are refused, for one of ``ALLOWED_WRITES`` only. Keep the block to that write alone."""
    if name not in ALLOWED_WRITES:
        raise ValueError(f"{name!r} is not an allowed write")
    token = _allowed_write.set(name)
    try:
        yield
    finally:
        _allowed_write.reset(token)


@contextmanager
def reads_only() -> Iterator[None]:
    """``refuse_writes`` for the work done inside this block only (its task and the tasks it starts), so a test can hold a read path to it."""
    token = _reads_only.set(True)
    try:
        yield
    finally:
        _reads_only.reset(token)


class KernelDB:
    """One per process, built from the profile. Opt-in: nothing constructs it unless a feature selects PostgreSQL."""

    def __init__(self, cfg: DbConfig, *, org_limits: OrgLimitsHook | None = None) -> None:
        self.cfg = cfg
        # every construction site gets the edition's hook unless the caller names one
        self._org_limits = org_limits if org_limits is not None else cast("OrgLimitsHook | None", edition.db_org_limits())
        self._pool: asyncpg.Pool | None = None
        self._jobs_pool: asyncpg.Pool | None = None
        # asyncpg pools belong to the event loop that made them; a unit of work started from another loop (the indexing worker
        # thread runs its own) gets a pool of its own on that loop, created on first use. Keyed by the loop (a strong key, the creation
        # task holds the loop anyway) and pruned explicitly: every lookup drops, and terminates the pools of, loops that are closed; at
        # most MAX_SIDE_LOOPS live ones. The dict is shared by the threads of those loops, so every access holds `_side_lock`.
        # Per process the client connections to the pooler are therefore at most (1 + MAX_SIDE_LOOPS) * (pool_max + jobs_pool_max)
        # = 5 * 13 = 65 with the defaults; the server side stays under the pooler's max_db_connections whatever the number of loops.
        self._home_loop: asyncio.AbstractEventLoop | None = None
        self._side_lock = threading.Lock()
        self._side_pools: dict[asyncio.AbstractEventLoop, dict[bool, asyncio.Future[asyncpg.Pool]]] = {}
        self.capabilities: caps_mod.Capabilities | None = None
        self.profile_epoch: int | None = None
        # set by app.services.graph_db.postgres.kg.flush.install: asked before a statement that writes the graph, and awaited before COMMIT of every write unit
        self.graph_write_hook: Callable[[Tx, str], bool | None] | None = None
        self.pre_commit_hook: Callable[[Tx], Awaitable[None]] | None = None

    # ---- lifecycle ---------------------------------------------------------------------------------------------
    async def start(self) -> None:
        cfg = self.cfg
        name = f"pipeshub-{cfg.service}/{cfg.app_version}"
        self._home_loop = asyncio.get_running_loop()
        self._pool = await create_pool(cfg.dsn, max_size=cfg.pool_max, statement_cache_size=cfg.statement_cache_size, application_name=name,
                                       idle_seconds=cfg.pool_idle_seconds, min_size=cfg.pool_min)
        try:
            if cfg.jobs_dsn:
                self._jobs_pool = await create_pool(cfg.jobs_dsn, max_size=cfg.jobs_pool_max, statement_cache_size=cfg.statement_cache_size,
                                                    application_name=name + "/jobs", idle_seconds=cfg.pool_idle_seconds, min_size=cfg.pool_min)
            table = caps_mod.load_table()
            async with self._open(self._pool, role=cfg.role, org_id="", request_id="boot", klass=cfg.timeout_class, write=False) as tx:
                sql, names = caps_mod.probe_sql(table)
                row = await tx.fetchrow(sql, names)
                self.capabilities = caps_mod.evaluate(row, table, strict=cfg.strict, want=cfg.want_extensions)
                await _check_release_settings(tx)
                if cfg.fence:
                    self.profile_epoch = await tx.fetchval("/* pipeshub:kernel.profile_epoch */ SELECT kernel.profile_epoch()")
                    if self.profile_epoch is None:
                        raise DbConfigError("the deployment profile has no row")
            logger.info("database ready service=%s %s epoch=%s", cfg.service, self.capabilities.summary(), self.profile_epoch)
        except BaseException:
            await self.close()
            raise

    def terminate(self) -> None:
        """Release every pool without awaiting, for a database whose event loop has been closed (nothing is left to run ``close``)."""
        pools, self._pool, self._jobs_pool = [self._pool, self._jobs_pool], None, None
        for p in pools:
            if p is not None:
                with suppress(Exception):
                    p.terminate()
        with self._side_lock:
            for loop in list(self._side_pools):
                self._drop_side(loop)

    async def close(self) -> None:
        pools, self._pool, self._jobs_pool = [self._pool, self._jobs_pool], None, None
        for p in pools:
            if p is not None:
                await p.close()
        with self._side_lock:
            for loop in list(self._side_pools):
                self._drop_side(loop)

    # ---- public API --------------------------------------------------------------------------------------------
    def uow(self, *, write: bool = False, timeout_ms: int | None = None, isolation: Isolation = "read_committed",
            lineage: bool = False, custom_plan: bool = False, idempotent: bool = False) -> AbstractAsyncContextManager[Tx]:
        """One transaction for the ambient org. A single attempt: retry needs :meth:`run`, which can re-run the body.
        ``timeout_ms`` is one budget for waiting for a pooled connection and running the statements together."""
        return self._open_org(write=write, timeout_ms=timeout_ms, isolation=isolation, lineage=lineage,
                            custom_plan=custom_plan, idempotent=idempotent, jobs=False)

    def runtime_uow(self, *, write: bool = False, timeout_ms: int | None = None, org: bool = False) -> AbstractAsyncContextManager[Tx]:
        """One transaction for the platform's own tables (key-value entries, the work queue): no org is bound, so no org row is visible.
        The service role's grants on those internal tables are the only access. ``org`` binds the ambient org (``app.org_id``) instead,
        for an entry that belongs to it; with no org context it raises, as :meth:`uow` does."""
        return self._open_runtime(write=write, timeout_ms=timeout_ms, org=org)

    def jobs_uow(self, *, write: bool = False, timeout_ms: int | None = None, isolation: Isolation = "read_committed",
                 lineage: bool = False, custom_plan: bool = False, idempotent: bool = False) -> AbstractAsyncContextManager[Tx]:
        """Job processes only: the jobs pool and role, under a ``for_org`` or ``system`` context."""
        return self._open_org(write=write, timeout_ms=timeout_ms, isolation=isolation, lineage=lineage,
                            custom_plan=custom_plan, idempotent=idempotent, jobs=True)

    async def run(self, fn: Callable[[Tx], Awaitable[T]], *, jobs: bool = False, **opts: object) -> T:
        """Run ``fn`` in a UoW and re-run it on serialization failure, deadlock or a safe connection loss (3x, jittered backoff).

        ``fn`` must have no side effects outside the transaction.
        """
        make = self.jobs_uow if jobs else self.uow
        for attempt in range(RETRIES_MAX + 1):
            try:
                async with make(**opts) as tx:
                    return await fn(tx)
            except (RetryableConflict, ConnectionLost) as e:
                if attempt == RETRIES_MAX or (isinstance(e, ConnectionLost) and not e.retry_safe):
                    raise
                RETRIES.inc(type(e).__name__)
                await asyncio.sleep(BACKOFF_BASE_S * 2**attempt * (1 + random.random()))
        raise AssertionError("unreachable")

    # ---- internals ---------------------------------------------------------------------------------------------
    @asynccontextmanager
    async def _open_org(self, *, write: bool, timeout_ms: int | None, isolation: str, lineage: bool, custom_plan: bool,
                      idempotent: bool, jobs: bool) -> AsyncIterator[Tx]:
        _refuse_a_write(write=write)
        try:
            if jobs:
                ctx = org_context.current_or_system()
                if ctx.kind not in ("job", "system"):
                    raise org_context.SystemContextNotAllowed(f"jobs_uow needs a job or system context, got {ctx.kind!r}")
            else:
                ctx = org_context.current()
        except (org_context.MissingOrgContext, org_context.SystemContextNotAllowed):
            ORG_MISSING.inc(self.cfg.service)
            raise
        pool = await self._pool_here(jobs=jobs)
        if pool is None:
            raise DbConfigError("no jobs DSN configured for this process" if jobs else "KernelDB is not started")
        outer = _current_tx.get()
        if outer is not None and outer._open:
            raise UowUsageError("a unit of work cannot start inside another one; pass the open handle instead")
        async with self._open(pool, role=JOBS_ROLE if jobs else self.cfg.role, org_id=ctx.org_id or "",
                              request_id=safe_request_id(ctx.request_id), klass="jobs" if jobs else self.cfg.timeout_class,
                              write=write, timeout_ms=timeout_ms, isolation=isolation, lineage=lineage,
                              custom_plan=custom_plan, idempotent=idempotent) as tx:
            token = _current_tx.set(tx)
            try:
                yield tx
            finally:
                with suppress(ValueError):  # an async generator can be finished from another context
                    _current_tx.reset(token)

    @asynccontextmanager
    async def _open_runtime(self, *, write: bool, timeout_ms: int | None, org: bool) -> AsyncIterator[Tx]:
        # Not tracked as the current unit: a key-value read may happen while an org unit is open (config lookups), on its own connection.
        _refuse_a_write(write=write)
        org_id = (org_context.current().org_id or "") if org else ""
        pool = await self._pool_here(jobs=False)
        if pool is None:
            raise DbConfigError("KernelDB is not started")
        async with self._open(pool, role=self.cfg.role, org_id=org_id, request_id="runtime", klass=self.cfg.timeout_class,
                              write=write, timeout_ms=timeout_ms) as tx:
            yield tx

    def _drop_side(self, loop: asyncio.AbstractEventLoop) -> None:
        """Forget the pools made for ``loop`` and release them (the caller holds ``_side_lock``). A closed loop can run nothing, so
        ``terminate()`` is called here; a running loop (shutdown) is asked to do it itself, as transports are not thread-safe."""
        for fut in self._side_pools.pop(loop, {}).values():
            if not fut.done():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(fut.cancel)
            elif not fut.cancelled() and fut.exception() is None:
                pool = fut.result()
                if loop.is_closed():
                    with suppress(Exception):  # the sockets go with the objects
                        pool.terminate()
                else:
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(pool.terminate)

    def _side_future(self, loop: asyncio.AbstractEventLoop, *, jobs: bool) -> asyncio.Future[asyncpg.Pool]:
        with self._side_lock:
            for old in [lp for lp in self._side_pools if lp.is_closed()]:
                self._drop_side(old)
            mine = self._side_pools.get(loop)
            if mine is None:
                if len(self._side_pools) >= MAX_SIDE_LOOPS:
                    raise DbConfigError(f"more than {MAX_SIDE_LOOPS} event loops use this database runtime besides the one that started it")
                mine = self._side_pools[loop] = {}
            fut = mine.get(jobs)
            if fut is not None and fut.done() and (fut.cancelled() or fut.exception() is not None):
                fut = None            # a creation that failed or was cancelled is tried again, never kept
            if fut is None:
                cfg = self.cfg
                name = f"pipeshub-{cfg.service}/{cfg.app_version}"
                fut = mine[jobs] = org_context.spawn_detached(create_pool(
                    cfg.jobs_dsn if jobs else cfg.dsn, max_size=cfg.jobs_pool_max if jobs else cfg.pool_max,
                    statement_cache_size=cfg.statement_cache_size, application_name=name + ("/jobs" if jobs else ""),
                    idle_seconds=cfg.pool_idle_seconds, min_size=cfg.pool_min))
                fut.add_done_callback(lambda f: f.cancelled() or f.exception())    # mark a failure as seen: the callers get it
            return fut

    async def _pool_here(self, *, jobs: bool) -> asyncpg.Pool | None:
        home = self._jobs_pool if jobs else self._pool
        loop = asyncio.get_running_loop()
        if home is None or loop is self._home_loop:
            return home
        # shielded: a caller that is cancelled (a timeout around the first unit on this loop) must not cancel the creation the
        # next callers wait for
        return await asyncio.shield(self._side_future(loop, jobs=jobs))

    async def _limits(self, org_id: str) -> OrgLimits | None:
        if not org_id or self._org_limits is None:
            return None
        try:
            return await self._org_limits(org_id)
        except Exception:
            logger.exception("org limits lookup failed; class defaults apply")
            return None

    @asynccontextmanager
    async def _open(self, pool: asyncpg.Pool, *, role: str, org_id: str, request_id: str, klass: str, write: bool,
                    timeout_ms: int | None = None, isolation: str = "read_committed", lineage: bool = False,
                    custom_plan: bool = False, idempotent: bool = False) -> AsyncIterator[Tx]:
        if isolation not in _ISOLATION:
            raise ValueError(f"isolation must be one of {_ISOLATION}")
        _refuse_a_write(write=write)
        if write and isolation != "read_committed":
            raise UnsupportedIsolation("write units of work run at read_committed only")
        tc = TIMEOUT_CLASSES[klass]
        limits = await self._limits(org_id)
        statement_ms = min(x for x in (tc.statement_ms, timeout_ms, limits and limits.statement_timeout_ms) if x)
        work_kb = min((x for x in (tc.work_mem_kb, limits and limits.work_mem_kb) if x), default=None)
        t_start = time.perf_counter()
        try:
            con = await pool.acquire(timeout=statement_ms / 1000)
        except TimeoutError as e:
            raise PoolTimeout("no pooled connection became free in time") from e
        except (OSError, asyncpg.PostgresError) as e:  # the OS or the server refused a new connection
            lost = connect_failure(e)
            if lost is None:
                raise
            raise lost from e
        waited = time.perf_counter() - t_start
        POOL_WAIT.observe(self.cfg.service, value=waited)
        if timeout_ms and statement_ms <= timeout_ms:      # the caller's budget covers the wait for a connection and the statement together
            statement_ms = max(1, statement_ms - int(waited * 1000))
        tx = Tx(con, self, klass=klass, idempotent=idempotent, request_id=request_id)
        tx.org_id, tx.role = org_id, role
        tx.snapshot = isolation != "read_committed"
        txn = con.transaction(isolation=isolation, readonly=not write)
        outcome = "rollback"
        try:
            t_begin = time.perf_counter()
            try:
                await txn.start()
            except Exception as e:
                mapped = self.map_error(e, tx)
                tx._record("begin", None, t_begin, mapped, getattr(e, "sqlstate", None))
                raise mapped from e
            await self._prologue(con, tx, role, org_id, request_id, statement_ms, tc.lock_ms, work_kb, write=write, custom_plan=custom_plan)
            if lineage:
                await tx._run("execute", "/* pipeshub:kernel.lineage */ SELECT set_config('app.org_lineage', "
                              "array_to_string(kernel.org_lineage(current_setting('app.org_id')), ','), true)", internal=True)
            yield tx
            if write and self.pre_commit_hook is not None and not tx.failed:
                await self.pre_commit_hook(tx)
            for step in tx.before_commit:
                await step(tx)
            if tx.notified and not tx.failed:      # a failed unit's COMMIT reports the failure, as before
                await tx._run("execute", COMMIT_LOCK_WAIT, f"{max(statement_ms, tc.lock_ms)}ms", internal=True)
            await self._check_alive(con, tx, write=write)
            tx.commit_sent = True
            t_commit = time.perf_counter()
            try:
                await txn.commit()
            except Exception as e:
                mapped = self.map_error(e, tx)
                failure = CommitOutcomeUnknown("connection lost after COMMIT was sent") if isinstance(mapped, ConnectionLost) else mapped
                tx._record("commit", None, t_commit, failure, getattr(e, "sqlstate", None))
                raise failure from e
            outcome = "commit"
        except BaseException as e:
            if not tx.commit_sent:
                with suppress(Exception):
                    e.commit_not_sent = True  # type: ignore[attr-defined]  # a known rollback: nothing of the unit was applied
            await self._abort(con, txn, tx)
            raise
        finally:
            tx._close()
            await self._release(pool, con)
            UOW_SECONDS.observe(self.cfg.service, outcome, value=time.perf_counter() - t_start)

    async def _check_alive(self, con: asyncpg.Connection, tx: Tx, *, write: bool) -> None:
        """COMMIT of an aborted transaction answers ROLLBACK without an error, so ask first. The flag is the fast path;
        for write units the server is the authority (it covers every way a statement can fail, COPY and cancellation included)."""
        task = asyncio.current_task()
        if tx.failed or (task is not None and task.cancelling() > tx.cancelling_at_start):
            raise FailedTransaction("a statement failed or the task was cancelled inside the unit; the unit was rolled back")
        if write and COMMIT_PROBE:
            t0 = time.perf_counter()
            try:
                # One round trip: also proves it is still the same transaction (COMMIT; BEGIN in one string would not show
                # in the connection's status, but starts a new transaction with a new timestamp).
                now = await con.fetchval("SELECT now()")
            except asyncpg.InFailedSQLTransactionError as e:  # an earlier failure, already recorded or swallowed: no new record
                raise FailedTransaction("the transaction is aborted (a statement error was swallowed); the unit was rolled back") from e
            except Exception as e:
                mapped = self.map_error(e, tx)
                tx._record("check_alive", None, t0, mapped, getattr(e, "sqlstate", None))
                raise mapped from e
            if tx.started is not None and now != tx.started:
                tx.discard = True
                raise FailedTransaction("the unit's transaction ended and another began; the unit was rolled back")

    async def _prologue(self, con: asyncpg.Connection, tx: Tx, role: str, org_id: str, request_id: str, statement_ms: int,
                        lock_ms: int, work_kb: int | None, *, write: bool, custom_plan: bool) -> None:
        args = [role, org_id, request_id, f"{statement_ms}ms", f"{lock_ms}ms",
                "force_custom_plan" if custom_plan else "auto", f"{work_kb}kB" if work_kb else "", attr_rev_write_setting()]
        fenced = write and self.profile_epoch is not None
        t0 = time.perf_counter()
        try:
            row = await con.fetchrow(PROLOGUE_WRITE if fenced else PROLOGUE_READ, *args, *([self.profile_epoch] if fenced else []))
        except Exception as e:
            mapped = self.map_error(e, tx, prologue=True)
            tx._record("prologue", None, t0, mapped, getattr(e, "sqlstate", None))
            raise mapped from e
        pre = row["r"] if row else None
        if row:
            tx.started = row["started"]
        if pre != "none":
            ROLE_LEAKS.inc(self.cfg.service)
            logger.error("session role %r found on a pooled connection; discarding it", pre)
            raise SessionRoleLeak("a session-level role was left on the pooled connection")

    async def _abort(self, con: asyncpg.Connection, txn: asyncpg.transaction.Transaction, tx: Tx) -> None:
        """Roll back and keep the connection, unless that is unsafe: then drop it.

        Dropped without a rollback: a leaked session role (the pooler closes its server connection when the client vanishes
        inside a transaction) and a lost connection. After a cancellation asyncpg has already asked the server to cancel
        the running statement, and the rollback below waits for that.
        """
        exc = _current_exception()
        if not tx.discard and not connection_closed(con) and not isinstance(exc, (SessionRoleLeak, ConnectionLost, CommitOutcomeUnknown)):
            try:
                await asyncio.wait_for(txn.rollback(), ABORT_TIMEOUT_S)
                return
            except BaseException:
                pass
        _terminate(con)

    async def _release(self, pool: asyncpg.Pool, con: asyncpg.Connection) -> None:
        try:
            await pool.release(con)
        except asyncpg.InterfaceError:
            pass  # asyncpg already freed the holder: the connection died under us
        except Exception:
            logger.exception("releasing a pooled connection failed")
            _terminate(con)

    def map_error(self, e: Exception, tx: Tx, *, prologue: bool = False) -> Exception:
        """Translate a driver error into a typed one; unclassified errors pass through unchanged."""
        if isinstance(e, DbError):
            return e
        state = getattr(e, "sqlstate", None)
        if state == "40001":
            return SerializationConflict(str(e))
        if state == "40P01":
            return DeadlockDetected(str(e))
        if state == "57014":
            return DbTimeout(str(e))
        if state == "55P03":
            return LockTimeout(str(e))
        if prologue and state == "55000":
            return ProfileEpochMismatch(str(e))
        lost = isinstance(e, asyncpg.InterfaceError) or _broken_protocol(e, tx._con) or (
            not isinstance(e, TimeoutError) and isinstance(e, (OSError, asyncio.IncompleteReadError))
        ) or lost_state(state)
        if lost:
            safe = not tx.commit_sent and (tx.idempotent or tx.completed == 0)
            return ConnectionLost(str(e) or type(e).__name__, retry_safe=safe)
        if prologue:
            return PrologueFailed(f"{type(e).__name__}: {e}")
        return e


def _broken_protocol(e: Exception, con: asyncpg.Connection | None) -> bool:
    """An asyncpg InternalClientError that means the connection is gone: its protocol state is broken ("failed", another operation in
    progress, not connected), as a connection the server or the pooler dropped mid-operation leaves it, or the connection is already
    closed (a backend the server ended as a statement started). asyncpg raises the same type for a missing codec on a live connection,
    which is a bug and not a lost connection, so either the messages of its protocol state checks (protocol/coreproto.pyx
    ``_set_state``, ``_ensure_connected``) or a closed connection is required."""
    if not isinstance(e, asyncpg.InternalClientError):
        return False
    return str(e).startswith(("cannot switch to state", "not connected")) or (con is not None and connection_closed(con))


def _class_of_state(state: str) -> str:
    """The log class of a SQLSTATE: only our bugs and our configuration are ERROR classes. Integrity, data and limit errors are
    inputs a caller handles on purpose (a stale cache, a batch halved because the answer was too big)."""
    if state in ("23502", "23514"):
        return "bad_request"
    if state.startswith("23"):
        return "conflict"
    if state.startswith(("22", "54")):
        return "bad_request"
    if state.startswith("28") or state == "42501":
        return "misconfigured"
    if state.startswith(("08", "53")) or state in ("57P01", "57P02", "57P03"):
        return "unavailable"
    if state in ("40001", "40P01"):
        return "conflict"
    if state in ("57014", "55P03"):
        return "timeout"
    return "internal"


def describe_pg_error(error: Exception, sqlstate: str | None = None) -> tuple[str | None, str, dict[str, object], bool]:
    """(SQLSTATE, error_class, {}, hide_text) of a failed statement. Our typed errors declare their class; a driver error's text
    can quote a bound value (22P02, asyncpg's client-side encoding errors), so it is hidden."""
    state = sqlstate or getattr(error, "sqlstate", None)
    declared = getattr(error, "log_error_class", None)
    if isinstance(declared, str):
        cls = declared
    elif isinstance(state, str):
        cls = _class_of_state(state)
    else:
        cls = error_class.classify_error(error)
    return state, cls, {}, True


def connection_closed(con: asyncpg.Connection) -> bool:
    """True when the connection is closed, or asyncpg already took it back into the pool because it died."""
    try:
        return con.is_closed()
    except asyncpg.InterfaceError:
        return True


def _terminate(con: asyncpg.Connection) -> None:
    with suppress(asyncpg.InterfaceError):
        con.terminate()


def _current_exception() -> BaseException | None:
    import sys

    return sys.exc_info()[1]
