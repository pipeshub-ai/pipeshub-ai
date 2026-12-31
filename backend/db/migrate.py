"""Migration runner: ``python -m db.migrate [upgrade|current|downgrade <rev>]`` (default: upgrade).

Connects with ``PG_MIGRATE_URL`` straight to PostgreSQL (a session advisory lock and CREATE INDEX
CONCURRENTLY need one session; never through a pooler). Concurrent runners serialise on the lock.

Exit codes: 0 done | 1 a migration failed | 2 bad configuration | 3 lock wait timed out |
4 post-run catalog check found violations.
"""
import contextlib
import functools
import itertools
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.pool import NullPool

from db import surface, tls
from db.lib import ddl, vetted
from db.locations import DB_DIR, version_locations
from db.schema_requirements import heads

EXIT_FAILED, EXIT_CONFIG, EXIT_LOCK, EXIT_CHECK = 1, 2, 3, 4
EXIT_DDL_LOCK = 7      # a lock or a deadlock still stopped the upgrade at PG_MIGRATE_DDL_WAIT_S (5 and 6 are db.maintain's)
LOCK_KEY = "pipeshub:migrate"
# A dead peer is noticed within about a minute, so a killed runner does not keep its lock session.
KEEPALIVES = {"keepalives": 1, "keepalives_idle": 20, "keepalives_interval": 10, "keepalives_count": 3}
OWNER_ROLE = "pipeshub_owner"


class RunnerError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def log(msg: str) -> None:
    print(f"migrate: {msg}", flush=True)


def migrate_url() -> str:
    raw = os.environ.get("PG_MIGRATE_URL", "").strip()
    if not raw:
        raise RunnerError(EXIT_CONFIG, "PG_MIGRATE_URL is not set")
    tls.note_plaintext("PG_MIGRATE_URL", raw)
    url = make_url(raw)
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    return url.render_as_string(hide_password=False)


@contextlib.contextmanager
def locked(url: str, wait_s: float | None = None) -> Iterator[psycopg.Connection]:
    """Hold the migrate advisory lock on a dedicated session; yield that (autocommit) connection."""
    if wait_s is None:
        raw = os.environ.get("PG_MIGRATE_LOCK_TIMEOUT_S", "600")
        try:
            wait_s = float(raw)
        except ValueError:
            raise RunnerError(EXIT_CONFIG, f"PG_MIGRATE_LOCK_TIMEOUT_S must be a number of seconds, got {raw!r}") from None
    # lock_timeout = 0 means wait forever, and a negative value is a server error: refuse both before connecting.
    if not wait_s >= 0.001:
        raise RunnerError(EXIT_CONFIG, f"PG_MIGRATE_LOCK_TIMEOUT_S must be at least 0.001 seconds, got {wait_s:g}")
    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10, **KEEPALIVES)
    except psycopg.Error as exc:
        raise RunnerError(EXIT_CONFIG, f"cannot connect: {str(exc).strip().splitlines()[0]}") from exc
    try:
        pids = {conn.execute("SELECT pg_backend_pid()").fetchone()[0] for _ in range(3)}
        if len(pids) > 1:
            raise RunnerError(EXIT_CONFIG, "PG_MIGRATE_URL points at a connection pooler; use the direct address")
        # Polled, not waited for in pg_advisory_lock: a waiting statement holds a snapshot, and the holder's CREATE INDEX CONCURRENTLY waits for
        # every older snapshot, so the two runs would stall each other until this one gave up.
        deadline = time.monotonic() + wait_s
        while not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (LOCK_KEY,)).fetchone()[0]:
            if time.monotonic() >= deadline:
                raise RunnerError(EXIT_LOCK, f"another migration run held the lock for {wait_s:g}s")
            time.sleep(min(1.0, wait_s / 10))
        # A pooler can hand back the same backend and still drop a session lock at transaction end, so
        # prove the lock is held by looking at it from a separate statement. Fail closed.
        held = conn.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                            "AND pid = pg_backend_pid()").fetchone()[0]
        if not held:
            raise RunnerError(EXIT_CONFIG, "the session advisory lock is not held after it was taken: "
                              "PG_MIGRATE_URL points at a connection pooler; use the direct address")
        yield conn
    finally:
        conn.close()


def _ensure_kernel_schema(conn: psycopg.Connection) -> None:
    """The version table lives in schema kernel, so the schema must exist before the first revision."""
    has_owner = conn.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (OWNER_ROLE,)).fetchone()[0]
    try:
        if has_owner:
            conn.execute(f"SET ROLE {OWNER_ROLE}")
        conn.execute("CREATE SCHEMA IF NOT EXISTS kernel")
    except psycopg.Error as exc:
        raise RunnerError(EXIT_CONFIG, f"cannot prepare schema kernel: {str(exc).strip().splitlines()[0]}") from exc
    finally:
        conn.execute("RESET ROLE")


def kv_access_mode() -> str | None:
    """``PG_KV_ACCESS``: ``enforce`` (the default since platform_0014) refuses key-value access outside a service role's prefixes, ``shadow`` only logs it; unset keeps the stored mode."""
    raw = os.environ.get("PG_KV_ACCESS", "").strip()
    if raw not in ("", "shadow", "enforce"):
        raise RunnerError(EXIT_CONFIG, f"PG_KV_ACCESS must be shadow or enforce (or unset to keep the stored mode), got {raw!r}")
    return raw or None


def _set_kv_access(conn: psycopg.Connection, mode: str) -> None:
    conn.execute(f"SET ROLE {OWNER_ROLE}")
    try:
        conn.execute("UPDATE platform.kv_access SET enforce = %s, updated_at = now() WHERE enforce IS DISTINCT FROM %s",
                     (mode == "enforce", mode == "enforce"))
    finally:
        conn.execute("RESET ROLE")
    log(f"key-value access by prefix: {mode}")


def _warn_kv_shadow(conn: psycopg.Connection) -> None:
    conn.execute(f"SET ROLE {OWNER_ROLE}")
    try:
        enforce = conn.execute("SELECT enforce FROM platform.kv_access").fetchone()[0]
    finally:
        conn.execute("RESET ROLE")
    if enforce is False:
        log("WARNING key-value access by prefix is in shadow mode: each service role may read and write every key, and access outside "
            "its prefixes is only logged; set PG_KV_ACCESS=enforce and run this job again to refuse it")


def alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(DB_DIR))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("version_locations", os.pathsep.join(version_locations()))
    cfg.attributes["url"] = url
    return cfg


def ddl_wait_s() -> float:
    """``PG_MIGRATE_DDL_WAIT_S`` (default 360): how long an upgrade keeps retrying a lock it waited ``ddl.LOCK_WAIT`` for and did not get.
    The default outlasts the 5 min an indexing unit may stay open, so only a job or an operator's session can use it up."""
    raw = os.environ.get("PG_MIGRATE_DDL_WAIT_S", "360")
    try:
        wait_s = float(raw)
    except ValueError:
        raise RunnerError(EXIT_CONFIG, f"PG_MIGRATE_DDL_WAIT_S must be a number of seconds, got {raw!r}") from None
    if not 1 <= wait_s < float("inf"):
        raise RunnerError(EXIT_CONFIG, f"PG_MIGRATE_DDL_WAIT_S must be at least 1 second, got {raw!r}")
    return wait_s


# Who keeps the session ``%s`` from a lock: read only while it waits for one (pg_blocking_pids takes the lock manager), never the query text.
# Each blocker comes with its transaction's virtualxid (pg_locks, readable by any login, unlike backend_start), which tells a pid that
# was reused, or a later transaction of the same session, from the one seen before; and with the target and mode of the lock the session
# waits for, read in the same statement (a backend waits for one lock at a time), so neither belongs to another of its statements.
BLOCKERS_SQL = ("SELECT b.pid, a.usename, a.application_name, (SELECT l.virtualxid FROM pg_locks l WHERE l.pid = b.pid "
                "AND l.locktype = 'virtualxid' AND l.granted LIMIT 1), q.locktype, q.database, q.relation, q.page, q.tuple, "
                "q.virtualxid, q.transactionid, q.classid, q.objid, q.objsubid, q.mode FROM pg_stat_activity w "
                "JOIN pg_locks q ON q.pid = w.pid AND NOT q.granted "
                "CROSS JOIN LATERAL unnest(CASE WHEN w.wait_event_type = 'Lock' THEN pg_blocking_pids(w.pid) END) AS b(pid) "
                "LEFT JOIN pg_stat_activity a ON a.pid = b.pid WHERE w.pid = %s")
# pg_blocking_pids gives 0 for a prepared transaction: which ones hold a lock that the session ``%s`` waits for. A prepared transaction's
# locks have no pid; its transactionid lock, under the same virtualtransaction, names it in pg_prepared_xacts (checked on 17 and 18).
PREPARED_SQL = ("SELECT DISTINCT p.gid, p.transaction::text, h.mode, w.locktype, w.database, w.relation, w.page, w.tuple, w.virtualxid, "
                "w.transactionid, w.classid, w.objid, w.objsubid, w.mode FROM pg_locks w JOIN pg_locks h ON h.granted AND h.pid IS NULL "
                "AND h.locktype = w.locktype AND h.database IS NOT DISTINCT FROM w.database AND h.relation IS NOT DISTINCT FROM w.relation "
                "AND h.page IS NOT DISTINCT FROM w.page AND h.tuple IS NOT DISTINCT FROM w.tuple "
                "AND h.virtualxid IS NOT DISTINCT FROM w.virtualxid AND h.transactionid IS NOT DISTINCT FROM w.transactionid "
                "AND h.classid IS NOT DISTINCT FROM w.classid AND h.objid IS NOT DISTINCT FROM w.objid "
                "AND h.objsubid IS NOT DISTINCT FROM w.objsubid "
                "JOIN pg_locks x ON x.pid IS NULL AND x.granted AND x.locktype = 'transactionid' "
                "AND x.virtualtransaction = h.virtualtransaction "
                "JOIN pg_prepared_xacts p ON p.transaction = x.transactionid WHERE w.pid = %s AND NOT w.granted")
# At the deadline: the locks the sessions ``%s`` still hold (their virtualxid among them), and which prepared transactions (``%s``: xids)
# are still prepared.
HELD_SQL = ("SELECT pid, locktype, database, relation, page, tuple, virtualxid, transactionid, classid, objid, objsubid, mode "
            "FROM pg_locks WHERE granted AND pid = ANY(%s)")
PREPARED_OPEN_SQL = "SELECT transaction::text FROM pg_prepared_xacts WHERE transaction::text = ANY(%s)"

# Which held modes keep a requested mode waiting: Table 13.2, Conflicting Lock Modes, as pg_locks names the modes
# (https://www.postgresql.org/docs/17/explicit-locking.html#TABLE-LOCK-COMPATIBILITY). The lock manager applies it to every lock type.
_MODES = ("AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock",
          "ExclusiveLock", "AccessExclusiveLock")
CONFLICTS = {
    "AccessShareLock": {"AccessExclusiveLock"},
    "RowShareLock": {"ExclusiveLock", "AccessExclusiveLock"},
    "RowExclusiveLock": {"ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "ShareUpdateExclusiveLock": {"ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "ShareLock": {"RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "ShareRowExclusiveLock": set(_MODES[2:]),
    "ExclusiveLock": set(_MODES[1:]),
    "AccessExclusiveLock": set(_MODES),
}


def _conflicts(wanted: str, held: str) -> bool:
    """Whether ``held`` keeps ``wanted`` waiting; a mode outside the table counts as in the way."""
    return held in CONFLICTS[wanted] if wanted in CONFLICTS else True


def _who(row: tuple) -> str:
    pid, user, app = row[:3]
    return "a prepared transaction" if pid == 0 else f"pid {pid} (login {user or '?'}, application {app or '-'})"


class _Blockers:
    """The transactions the upgrade's sessions waited for, sampled by a worker with a session of its own; the runner's own sessions
    (``cfg.attributes["runner_pids"]``) are never named. One per run (``run`` keeps it in ``cfg.attributes["blockers"]``): each online
    statement and each upgrade attempt in turn hands it its backend (``sampling_pid``) and raises ``attempt``, a count over the whole run.
    The worker owns its session: the caller never runs a statement on it or waits for it longer than ``FINAL_WAIT_S``. A worker that
    fails is not started again: the rest of the run goes on unnamed."""

    POLL_S = 0.2
    FINAL_WAIT_S = 2.0
    STATEMENT_TIMEOUT = "3s"           # a read of the report that hangs ends here, and with it the worker
    APPLICATION = "db.migrate lock report"

    def __init__(self, cfg: Config) -> None:
        self.cfg, self.attempt = cfg, 0
        # (pid, "s" + virtualxid | "p" + prepared xid | None) -> [who, seconds seen blocking, last attempt it blocked, the target of
        # the lock it kept waiting, the mode wanted there]
        self.seen: dict[tuple, list] = {}
        self._started = False
        self._lock = threading.Lock()                  # guards ``seen`` only, never held over a statement
        self._stop, self._final_wanted, self._final_ready = threading.Event(), threading.Event(), threading.Event()
        self._still: set | None = None               # the final view; None when the worker could not give one
        self._waited: tuple | None = None            # (attempt, target) of the last wait sampled
        self._thread = threading.Thread(target=self._work, daemon=True)

    def start(self) -> "_Blockers":
        try:
            self._thread.start()
            self._started = True
        except RuntimeError as exc:                     # no thread to be had: the upgrade goes on, unnamed
            log(f"the sessions holding a lock cannot be named ({exc})")
        return self

    def stop(self, *exc: object) -> None:
        self._stop.set()                                # the worker closes its session when it sees this; nobody waits for it

    __enter__, __exit__ = start, stop

    def _connect(self) -> psycopg.Connection:
        dsn = make_url(self.cfg.attributes["url"]).set(drivername="postgresql").render_as_string(hide_password=False)
        return psycopg.connect(dsn, autocommit=True, connect_timeout=10, options=f"-c statement_timeout={self.STATEMENT_TIMEOUT}",
                               application_name=self.APPLICATION, **KEEPALIVES)

    def _work(self) -> None:
        # The worker holds a session only while an attempt holds its own: between attempts the next one may need the connection slot.
        c: psycopg.Connection | None = None
        try:
            while not self._stop.wait(self.POLL_S):
                # the backend of the attempt running now: env.py sets it on connect, the attempt clears it when it ends
                attempt = self.attempt                  # before the pid: an observation can only go to an earlier attempt, never a later
                if pid := self.cfg.attributes.get("sampling_pid"):
                    c = c or self._connect()
                    self._sample(c, pid, {c.info.backend_pid, *self.cfg.attributes.get("runner_pids", ())}, attempt)
                elif c is not None:
                    c.close()
                    c = None
            if self._final_wanted.is_set():
                c = c or self._connect()
                self._still = self._still_in_the_way(c)
        except Exception as exc:                        # naming is a report: the deadline bounds the run without it
            log(f"the sessions holding a lock cannot be named ({type(exc).__name__})")
        finally:
            if c is not None:
                c.close()
            self._final_ready.set()                     # with no final view (None), the caller does not wait out FINAL_WAIT_S

    def _sample(self, c: psycopg.Connection, pid: int, own: set, attempt: int = 0) -> None:
        rows = c.execute(BLOCKERS_SQL, (pid,)).fetchall()
        found = {(r[0], "s" + r[3] if r[3] else None): (_who(r), tuple(r[4:14]), r[14]) for r in rows if r[0] != 0 and r[0] not in own}
        if zero := next((r for r in rows if r[0] == 0), None):     # one 0 per prepared transaction in the way: resolved once
            prepared = {(0, "p" + r[1]): (f"prepared transaction {r[0]!r} (xid {r[1]})", tuple(r[3:13]), r[13])
                        for r in c.execute(PREPARED_SQL, (pid,)).fetchall() if _conflicts(r[13], r[2])}
            # not identified: never named as holding the lock
            found |= prepared or {(0, None): ("a prepared transaction", tuple(zero[4:14]), zero[14])}
        with self._lock:
            if rows:                                    # the lock this attempt waits for now: its last wait is the one that ended it
                self._waited = (attempt, tuple(rows[0][4:14]))
            for key, (who, target, mode) in found.items():
                w = self.seen.setdefault(key, [who, 0.0, 0, None, None])
                w[1] += self.POLL_S
                w[2:] = [attempt, target, mode]

    def _still_in_the_way(self, c: psycopg.Connection) -> set:
        """The blockers that still hold a lock in the way of the one they kept waiting: a session in the same transaction (virtualxid)
        with a conflicting granted lock on that target (ROLLBACK TO SAVEPOINT lets go of one); a prepared transaction still prepared."""
        with self._lock:
            items = [(k, w[3], w[4]) for k, w in self.seen.items() if k[1]]
        held: dict[int, list] = {}
        for pid, *lock in c.execute(HELD_SQL, ([k[0] for k, _, _ in items if k[0]],)).fetchall():
            held.setdefault(pid, []).append(lock)
        prepared = {x for (x,) in c.execute(PREPARED_OPEN_SQL, ([k[1][1:] for k, _, _ in items if not k[0]],)).fetchall()}
        still = set()
        for (pid, ident), target, mode in items:
            locks = held.get(pid, [])
            if (ident[1:] in prepared if not pid else
                    any(lk[0] == "virtualxid" and lk[5] == ident[1:] for lk in locks)
                    and any(tuple(lk[:10]) == target and _conflicts(mode, lk[10]) for lk in locks)):
                still.add((pid, ident))
        return still

    def describe(self) -> str:
        """Who still holds the lock: a transaction that blocked the last attempt and is still open, read once more by the worker (the
        upgrade's session no longer waits, so pg_blocking_pids has nothing to say of it). Then the ones seen blocking before. If the
        worker has no answer within ``FINAL_WAIT_S``, nothing is claimed as still held."""
        self._final_wanted.set()
        self._stop.set()
        ready = self._started and self._final_ready.wait(self.FINAL_WAIT_S) and self._still is not None
        with self._lock:
            seen = sorted(self.seen.items(), key=lambda kv: -kv[1][1])
        still = (self._still or set()) if ready else set()
        now, before = [], []
        for key, (who, secs, last, target, _) in seen:
            # in the way of the last wait itself: a blocker of an earlier wait of the same attempt did not end the run
            (now if last == self.attempt and (last, target) == self._waited and key in still else before).append(f"{who}, seen blocking for {secs:.0f}s")
        text = "; ".join(now) if now else ("sessions that could not be named" if ready else
                                           "sessions that could not be read again at the deadline")
        return text + (f"; also seen blocking earlier, since ended or no longer in the way: {'; '.join(before)}" if before else "")


# What rolls an attempt back and is retried to PG_MIGRATE_DDL_WAIT_S: a lock wait past lock_timeout, and a deadlock the attempt lost.
_RETRIED = {"55P03": "lock timeout", "40P01": "deadlock"}
# SQLAlchemy wraps them for ``op.execute``; a ``.sql`` revision (``run_sql``, the raw cursor) raises psycopg's own.
_RETRIED_ERRORS = (OperationalError, *(psycopg.errors.lookup(s) for s in _RETRIED))


def _retried(exc: Exception) -> str | None:
    """Which of ``_RETRIED`` ``exc`` is ("lock timeout", "deadlock"), or None for any other error."""
    return _RETRIED.get(getattr(getattr(exc, "orig", exc), "sqlstate", None))


def _until_deadline[T](cfg: Config, step: Callable[[], T], held: Callable[[Exception], tuple[str, str]]) -> T:
    """Run ``step``, whose statements wait ``ddl.LOCK_WAIT`` for a lock: one that timed out, or lost a deadlock, rolled the step back, so it
    is run again until ``PG_MIGRATE_DDL_WAIT_S`` has passed (no attempt starts after it), then the run stops with ``EXIT_DDL_LOCK`` naming who held the lock.
    ``held(last error)`` says what needed the lock and what of the run stays. The step sets ``cfg.attributes["sampling_pid"]`` to its
    session while it runs, for the run's report (a report of its own outside ``run``)."""
    base = float(os.environ.get("PG_MIGRATE_RETRY_BASE_S", "1"))
    wait_s = cfg.attributes.get("ddl_wait_s") or ddl_wait_s()
    deadline = time.monotonic() + wait_s
    last: Exception | None = None
    shared = cfg.attributes.get("blockers")
    with (contextlib.nullcontext(shared) if shared else _Blockers(cfg)) as blockers:
        for attempt in itertools.count():
            if time.monotonic() >= deadline:        # before every attempt, the first too: setting up the report may take its time
                if last is None:
                    raise RunnerError(EXIT_DDL_LOCK, f"PG_MIGRATE_DDL_WAIT_S ({wait_s:g}s) had passed before the first attempt")
                needs, outcome = held(last)
                raise RunnerError(EXIT_DDL_LOCK, f"a lock or a deadlock still stopped {needs} after {wait_s:g}s (PG_MIGRATE_DDL_WAIT_S); the lock "
                                  f"it waited for was held by {blockers.describe()}. {outcome}") from last
            blockers.attempt += 1                   # before the step hands over its backend: a sample can only go to an earlier attempt
            try:
                return step()
            except _RETRIED_ERRORS as exc:
                if not (cause := _retried(exc)):
                    raise
                last = exc
                if (left := deadline - time.monotonic()) > 0:
                    log(f"{cause}, retrying ({attempt + 1}; {left:.0f}s of PG_MIGRATE_DDL_WAIT_S left)")
                    time.sleep(min(base * 2**min(attempt, 10), 30.0, left))
    raise AssertionError("unreachable")


def _upgrade_with_retries(cfg: Config, target: str) -> None:
    """The upgrade, retried to ``PG_MIGRATE_DDL_WAIT_S`` (``_until_deadline``). env.py sets ``upgrade_pid`` and ``sampling_pid`` when an
    attempt connects."""
    def attempt() -> None:
        # Alembic plans this attempt from the heads the last commit left (env.py keeps them) and records each revision it applies.
        cfg.attributes.update(planned_from=cfg.attributes.get("heads", ()), applied=[])
        try:
            try:
                return command.upgrade(cfg, target)
            finally:                                # its session is gone: its pid may be another backend's next
                cfg.attributes["sampling_pid"] = None
        except _RETRIED_ERRORS as exc:
            if _retried(exc):                       # rolled back for sure: the commit check (_committed) has no session to wait for
                cfg.attributes["upgrade_pid"] = None
            raise

    def held(last: Exception) -> tuple[str, str]:
        if _path["existing_install"] is not False:
            return "the upgrade", "The upgrade runs as one transaction and was rolled back, so none of it was applied: run it again once they end"
        # The last attempt's plan, as Alembic made it (ScriptDirectory._upgrade_revs): its first revision not applied is the one that waited.
        plan = reversed(list(ScriptDirectory.from_config(cfg).iterate_revisions(target, cfg.attributes["planned_from"], implicit_base=True)))
        rev = next((r.revision for r in plan if r.revision not in cfg.attributes["applied"]), "?")
        return (f"revision {rev}", f"On an empty database each revision commits on its own: those before {rev} stay applied and {rev} "
                f"was not; the next run continues from {rev} once they end")
    return _until_deadline(cfg, attempt, held)


def _downgrade_with_retries(cfg: Config, target: str) -> None:
    """A development downgrade, its lock timeouts and deadlocks retried to ``PG_MIGRATE_DDL_WAIT_S`` like an upgrade's (``_until_deadline``)."""
    def attempt() -> None:
        try:
            return command.downgrade(cfg, target)
        finally:                                    # its session is gone: its pid may be another backend's next
            cfg.attributes["sampling_pid"] = None

    def held(last: Exception) -> tuple[str, str]:
        return "the downgrade", "Each revision of a downgrade commits on its own: those already undone stay undone; run it again once they end"
    return _until_deadline(cfg, attempt, held)


@contextlib.contextmanager
def _online_lock_waits(cfg: Config) -> Iterator[None]:
    """While it is open, each statement of the online steps that waits for a lock (``ddl._retry``: ADD COLUMN, the ``ON ONLY`` parent, a plain
    build, ATTACH) is retried to ``PG_MIGRATE_DDL_WAIT_S`` like the upgrade, a lost deadlock too, and the same report names who held it."""
    def retry[T](conn: Connection, step: Callable[[], T]) -> T:
        pid = conn.connection.driver_connection.info.backend_pid

        def attempt() -> T:
            cfg.attributes["sampling_pid"] = pid
            try:
                return step()
            finally:
                cfg.attributes["sampling_pid"] = None

        def held(last: Exception) -> tuple[str, str]:
            statement = " ".join(str(getattr(last, "statement", None) or "a statement").split())[:200]     # no parameters: never values
            return (f"the online step `{statement}`",
                    "The upgrade had not started, so none of its revisions were applied: run it again once they end")
        return _until_deadline(cfg, attempt, held)
    token = ddl.LOCK_RETRY.set(retry)
    try:
        yield
    finally:
        ddl.LOCK_RETRY.reset(token)


def build_memory() -> str | None:
    """``PG_INDEX_BUILD_MEMORY_MB``: ``maintenance_work_mem`` of the session that builds indexes online (the whole build's budget, workers
    included); unset keeps the server's."""
    raw = os.environ.get("PG_INDEX_BUILD_MEMORY_MB", "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= 2_000_000:     # "²" is a digit to isdigit(), not to int()
        raise RunnerError(EXIT_CONFIG, f"PG_INDEX_BUILD_MEMORY_MB must be a whole number of megabytes from 1, got {raw!r}")
    return f"{int(raw)}MB"


def _online(url: str, memory: str | None) -> Engine:
    """Sessions outside the upgrade's transaction, as the owner role, for index builds and drops. No statement_timeout (a build reads a whole
    leaf) and no lock_timeout for CREATE INDEX CONCURRENTLY (its lock lets readers and writers through; it waits for older transactions, which a
    timeout would turn into an invalid index); every statement that takes a lock writers wait for runs under ddl._retry's 1 s."""
    opts = (f"-c role={OWNER_ROLE} -c statement_timeout=0 -c lock_timeout=0 -c client_connection_check_interval=5s"
            + (f" -c maintenance_work_mem={memory}" if memory else ""))
    return create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT", connect_args={"options": opts, **KEEPALIVES})


def _modules(cfg: Config, conn: psycopg.Connection, *, pending: bool) -> list:
    """The revision modules of this tree, oldest first: those the database has not applied (``pending``) or all of them. A revision
    ``<branch>_<NNNN>`` is applied when the branch's epoch is at least NNNN (env.py writes the epoch with each revision)."""
    epochs = dict(conn.execute("SELECT branch, epoch FROM kernel.schema_epoch").fetchall()) if pending else {}
    revs = reversed(list(ScriptDirectory.from_config(cfg).walk_revisions()))
    return [r.module for r in revs if int(r.revision.rsplit("_", 1)[1]) > epochs.get(r.revision.rsplit("_", 1)[0], 0)]


PROGRESS_EVERY_S = 10.0


@contextlib.contextmanager
def _progress(c: Connection, qname: str) -> Iterator[None]:
    """Log the build's ``pg_stat_progress_create_index`` row, and the sessions it waits for, every ``PROGRESS_EVERY_S`` seconds, read
    from a second session."""
    pid = c.exec_driver_sql("SELECT pg_backend_pid()").scalar()
    stop = threading.Event()

    def poll() -> None:
        try:
            with c.engine.connect() as p:
                # The view shows another session's progress only to a role with its session user's rights: the login, not the owner role.
                p.exec_driver_sql("SET ROLE NONE")
                while not stop.wait(PROGRESS_EVERY_S):
                    row = p.exec_driver_sql("SELECT phase, blocks_done, blocks_total, partitions_done, partitions_total "
                                            "FROM pg_stat_progress_create_index WHERE pid = %s", (pid,)).first()
                    if row and not stop.is_set():          # a poll that outlived the join may read the next index's build on the same pid
                        log(f"index {qname}: {row[0]}, blocks {row[1]}/{row[2]}, partitions {row[3]}/{row[4]}")
                    # A concurrent build waits for every older transaction, which may hold no lock on the table: name them.
                    for who in [_who(r) for r in p.exec_driver_sql(BLOCKERS_SQL, (pid,)).all()]:
                        if not stop.is_set():
                            log(f"index {qname}: waiting for {who}")
        except Exception as exc:                        # progress is only reported: the build goes on without it
            log(f"index {qname}: no progress report ({type(exc).__name__})")
    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(timeout=10)


# The type of an ONLINE_COLUMNS entry: a type name (with an optional array suffix or one size), nothing that could carry a default, a constraint or a
# generation expression, so that the column is nullable and added without a rewrite of the table or a check of its rows.
_ONLINE_TYPE = re.compile(r"[a-z][a-z0-9_ ]*(\(\d+\))?(\[\])?")
_ONLINE_REFUSED = re.compile(r"\b(default|not|null|generated|constraint|check|references|primary|unique|collate|identity|(small|big)?serial[248]?)\b")      # a serial type is a default and NOT NULL


def _online_column(col: dict) -> tuple[str, str, str]:
    """An ONLINE_COLUMNS entry (``table``, ``name``, ``type``) as (table, column, type), refused unless it is a nullable column with no default."""
    if set(col) != {"table", "name", "type"}:
        raise RunnerError(EXIT_CONFIG, f"ONLINE_COLUMNS entry {col!r}: takes exactly table, name and type (a nullable column with no default)")
    table, name, type_ = ddl._ident(col["table"]), ddl._ident(col["name"]), str(col["type"]).strip().lower()
    if not _ONLINE_TYPE.fullmatch(type_) or _ONLINE_REFUSED.search(type_):
        raise RunnerError(EXIT_CONFIG, f"ONLINE_COLUMNS entry {col!r}: the type must be a bare type name; a default, NOT NULL or any constraint "
                                       "cannot be added online (add such a column in the revision)")
    return table, name, type_


def _add_online(c: Connection, modules: list, started: list[tuple[str, str]]) -> None:
    """Add the ``ONLINE_COLUMNS`` of the pending revisions before their transaction: nullable, no default, so each ADD COLUMN changes the catalog only
    (no rewrite, no scan) under ddl._retry's 1 s lock_timeout, and an ONLINE_INDEXES entry of the same revisions can key on it. The revision's own
    ``ADD COLUMN IF NOT EXISTS`` then does nothing. A table a pending revision creates is skipped, as is a column that exists. ``started`` receives the
    columns added, which are dropped again if the upgrade does not commit (they are lines of the security surface, as the indexes are)."""
    for table, name, type_ in [_online_column(col) for m in modules for col in getattr(m, "ONLINE_COLUMNS", ())]:      # every entry checked before any is added
        if c.exec_driver_sql("SELECT to_regclass(%s) IS NULL", (table,)).scalar():
            continue
        if c.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = %s::regclass AND attname = %s AND NOT attisdropped)", (table, name)).scalar():
            continue
        started.append((table, name))      # before the ALTER: one that commits and then fails to answer is still dropped (DROP COLUMN IF EXISTS)
        ddl._retry(c, lambda t=table, n=name, ty=type_: c.exec_driver_sql(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {n} {ty}"))
        log(f"column {table}.{name}: added online")


def _drop_columns(engine: Engine, cols: list[tuple[str, str]], why: str, hint: str) -> None:
    """Drop the columns the online step added for an upgrade that did not commit. A failure is logged with ``hint``, never raised."""
    for table, name in cols:
        try:
            with engine.connect() as c:
                ddl._retry(c, lambda t=table, n=name: c.exec_driver_sql(f"ALTER TABLE {t} DROP COLUMN IF EXISTS {n}"))
            log(f"column {table}.{name}: dropped ({why})")
        except Exception as exc:
            log(f"WARNING column {table}.{name} was not dropped ({why}): {str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__}; {hint}")


def _build_online(c: Connection, modules: list, started: list[str]) -> None:
    """Build the ``ONLINE_INDEXES`` of the pending revisions before their transaction, without blocking writers (``ensure_partitioned_index``:
    ``ON ONLY`` the parent, CREATE INDEX CONCURRENTLY per leaf, ATTACH). The revision's own call then finds them valid and does nothing. An
    index a stopped run left invalid is rebuilt. A table a pending revision creates is skipped: that revision builds on it, empty. A table
    that got an index with an expression key is analyzed once at the end: the planner has no statistics for an expression until then."""
    analyze: list[str] = []
    for ix in (ix for m in modules for ix in getattr(m, "ONLINE_INDEXES", ())):
        schema = ix["table"].split(".")[0] if "." in ix["table"] else "public"      # where ddl puts it
        qname = f"{schema}.{ix['name']}"
        if c.exec_driver_sql("SELECT to_regclass(%s) IS NULL", (ix["table"],)).scalar():
            continue
        if not ddl._index_valid(c, qname):
            started.append(qname)
            t0 = time.monotonic()
            log(f"index {qname}: building online")
            try:
                with _progress(c, qname):
                    ddl.ensure_partitioned_index(c, **ix, blocking=False)
            except DBAPIError as exc:
                # A column, function or operator class the index names comes from an earlier pending revision (a database several releases behind).
                # The first statement failed, so nothing was built: the revision builds it in its transaction, as before this step existed.
                if getattr(exc.orig, "sqlstate", None) not in ("42703", "42883", "42704"):
                    raise
                log(f"index {qname}: built in the upgrade's transaction instead (an earlier pending revision changes {ix['table']}: "
                    f"{str(exc.orig).strip().splitlines()[0]})")
                continue
            log(f"index {qname}: built in {time.monotonic() - t0:.1f}s")
        # The catalog says which key is an expression (pg_index.indexprs), not the text of the key. Also when a stopped run built the index:
        # it may have stopped before the ANALYZE.
        if ix["table"] not in analyze and c.exec_driver_sql(
                "SELECT indexprs IS NOT NULL FROM pg_index WHERE indexrelid = to_regclass(%s)", (qname,)).scalar():
            analyze.append(ix["table"])
    for table in analyze:
        t0 = time.monotonic()
        # ANALYZE of a partitioned table also analyzes each leaf, where the expression statistics of the leaves' indexes are kept.
        c.exec_driver_sql(f"ANALYZE {ddl._ident(table)}")
        log(f"table {table}: analyzed in {time.monotonic() - t0:.1f}s (statistics of its new expression indexes)")


def drop_online(c: Connection, qname: str) -> None:
    """Drop an index and every index of its tree a stopped or failed build left unattached, valid or not (dropping the parent takes only the
    attached ones with it). ddl names a child's index after its tree path, ``<leaf>_<parent>_<name>``, so they are found by walking the table's
    partitions from the parent index's table, never by a name pattern alone. A partitioned index (the parent, or an intermediate one such as
    ``nodes_def_<name>``) cannot be dropped CONCURRENTLY: its drop is a catalog change of a moment, under ddl._retry's 1 s lock_timeout. A
    leaf's index is dropped CONCURRENTLY."""
    schema, name = ddl._ident(qname).split(".")
    tree: list[tuple[str, str | None]] = []           # (index, the partition it must be on)

    def walk(table: str, idx: str) -> None:
        for child in c.exec_driver_sql("SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = %s::regclass ORDER BY 1", (table,)).scalars().all():
            child_idx = f"{child.split('.')[-1]}_{idx}"
            tree.append((f"{schema}.{child_idx}", child))
            walk(child, child_idx)
    table = c.exec_driver_sql("SELECT indrelid::regclass::text FROM pg_index WHERE indexrelid = to_regclass(%s)", (qname,)).scalar()
    if table:
        walk(table, name)
    for q, on in [*reversed(tree), (qname, None)]:    # the leaves before their parents
        row = c.exec_driver_sql("SELECT c.relkind, EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = c.oid), "
                                "x.indrelid = to_regclass(%s) FROM pg_class c JOIN pg_index x ON x.indexrelid = c.oid "
                                "WHERE c.oid = to_regclass(%s) AND c.relkind IN ('i', 'I')", (on, q)).first()
        if row is None or (row[1] and q != qname) or row[2] is False:     # not there, attached (it goes with its parent), or another table's
            continue
        if row[0] == "I":
            ddl._retry(c, lambda q=q: c.exec_driver_sql(f"DROP INDEX IF EXISTS {q}"), attempts=5)
        else:
            c.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {q}")


def _retiring(cfg: Config, conn: psycopg.Connection) -> frozenset[str]:
    """``ONLINE_DROPS`` of every revision of this tree: indexes a revision retires. They are dropped after the upgrade commits, never
    inside it, and a run that could not drop one drops it the next time."""
    return frozenset(q for m in _modules(cfg, conn, pending=False) for q in getattr(m, "ONLINE_DROPS", ()))


def _drop_all(engine: Engine, names: list[str] | frozenset[str], why: str, hint: str) -> None:
    """Drop each of these indexes that exists. A failure is logged with ``hint``: it never fails a run that committed, nor hides the error
    of one that did not."""
    for q in sorted(set(names)):
        try:
            with engine.connect() as c:
                if c.exec_driver_sql("SELECT to_regclass(%s) IS NULL", (q,)).scalar():
                    continue
                drop_online(c, q)
            log(f"index {q}: dropped ({why})")
        except Exception as exc:
            log(f"WARNING index {q} was not dropped ({why}): {str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__}; {hint}")


def _analyze(engine: Engine, modules: list) -> None:
    """ANALYZE what the ``ANALYZE_AFTER`` of the revisions just applied names, after their commit: a revision that gives a table a trigger keeps its writers waiting
    to the end of the upgrade's transaction, and so for as long as the samples of a large table are read in it. A failure is logged: autovacuum never analyzes a partitioned table itself."""
    for what in (w for m in modules for w in getattr(m, "ANALYZE_AFTER", ())):
        t0 = time.monotonic()
        try:
            with engine.connect() as c:
                c.exec_driver_sql("SET lock_timeout = '60s'")      # a VACUUM by hand of one of its leaves can take hours
                c.exec_driver_sql(f"ANALYZE {what}")
            log(f"{what}: analyzed in {time.monotonic() - t0:.1f}s")
        except Exception as exc:
            log(f"WARNING {what} was not analyzed: {str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__}; run ANALYZE on it by hand: autovacuum does not analyze a partitioned table, and queries are planned on its old statistics until then")


OUTCOME_WAIT_S = 60.0


def _committed(engine: Engine, before: dict[str, int], pid: int | None) -> bool | None:
    """Whether the upgrade's one transaction committed, after it raised: an error can reach the client after the server committed (the
    reply to COMMIT lost with the connection). True or False once its session has ended (the epochs moved, or not); None when that is not
    known within ``OUTCOME_WAIT_S`` or the epochs cannot be read. ``pid``: the upgrade session's backend; None when it never connected."""
    if pid is None:
        return False
    try:
        with engine.connect() as c:
            deadline = time.monotonic() + OUTCOME_WAIT_S
            while c.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = %s)", (pid,)).scalar():
                if time.monotonic() > deadline:
                    return None
                time.sleep(0.5)
            return dict(c.exec_driver_sql("SELECT branch, epoch FROM kernel.schema_epoch").all()) != before
    except Exception:
        return None


def _has_revisions(conn: psycopg.Connection) -> bool:
    if not conn.execute("SELECT to_regclass('kernel.alembic_version') IS NOT NULL").fetchone()[0]:
        return False
    return conn.execute("SELECT EXISTS (SELECT 1 FROM kernel.alembic_version)").fetchone()[0]


def _report(conn: psycopg.Connection, retiring: frozenset[str] = frozenset()) -> None:
    """The epochs and the catalog and surface checks. On an installed database they run inside the upgrade's transaction (see
    env.py): a violation raises before COMMIT, so nothing the run applied stays. On an empty one they run after the revisions.
    ``retiring``: indexes a revision retires; they are dropped after the commit, so until then their lines are not unexpected. Nor is one that is
    invalid: that is how a concurrent drop that was stopped leaves it, and this run drops it."""
    for branch, epoch, min_code in conn.execute("SELECT branch, epoch, min_code_epoch FROM kernel.schema_epoch ORDER BY 1"):
        log(f"epoch {branch}={epoch} min_code={min_code}")
    rows: list[tuple[str, str]] = []
    if conn.execute("SELECT to_regclass('kernel.rls_violations') IS NOT NULL").fetchone()[0]:
        conn.execute("SET search_path = pg_catalog")      # policy texts are deparsed with the caller's search_path
        # the catalog views are big expressions run once: compiling them (JIT, on by default from PostgreSQL 12 where it is built in) costs
        # seconds to tens of seconds and saves nothing
        conn.execute("SET jit = off")
        rows = [tuple(r) for r in conn.execute("SELECT * FROM kernel.rls_violations") if not (r[0] == "23 invalid index" and r[1] in retiring)]
        for rule, obj in conn.execute("SELECT * FROM kernel.rls_warnings"):
            log(f"WARNING {rule}: {obj}")
        conn.execute("RESET search_path")
        rows += vetted.problems(conn)                                   # the vetted function manifests agree with the registry
        conn.execute("RESET jit")
        extra = os.environ.get("PG_MIGRATE_SURFACE_FILES", "").split(os.pathsep)
        if os.environ.get("PG_MIGRATE_SURFACE_CHECK") == "skip":
            log("WARNING *** the security surface check was SKIPPED (PG_MIGRATE_SURFACE_CHECK=skip): development only ***")
            if conn.execute("SELECT to_regclass('kernel.surface_skips') IS NOT NULL").fetchone()[0]:
                conn.execute("INSERT INTO kernel.surface_skips (files) VALUES (%s)", (os.pathsep.join(extra),))
        else:                                                           # deny by default: the whole security surface is compared
            rows += [r for r in surface.violations(conn, extra)
                     if not (r[0] == "50 surface: unexpected" and r[1].startswith("index ") and r[1].split(" ")[1] in retiring)]
        if conn.execute("SELECT to_regclass('kernel.surface_skips') IS NOT NULL").fetchone()[0]:
            n, last = conn.execute("SELECT count(*), max(skipped_at) FROM kernel.surface_skips").fetchone()
            if n:
                log(f"WARNING the surface check was skipped {n} time(s) on this database, last at {last}; "
                    "run db.migrate without the skip switch and review")
    if rows:
        for row in rows:
            log(f"VIOLATION {row}")
            print(f"migrate: VIOLATION {row}", file=sys.stderr, flush=True)       # a caller that keeps only stderr (the CI harness) still sees which
        if any("sysfuncs@" in str(r) for r in rows):
            log("HINT the built-in functions match no reviewed sysfuncs line for this PostgreSQL major; a new minor release can add one. "
                "Start a stock server of a reviewed minor, run  PG_ADMIN_URL=<this server> python -m db.surface --sysfuncs <stock server URL>  "
                "to print the built-ins added (+) and removed (-), and if none is SECURITY DEFINER, LEAKPROOF or has settings, add the live "
                "sysfuncs line to backend/db/surface.snapshot.txt next to the existing ones (see backend/db/README.md)")
        if any("role pipeshub_import " in str(r) for r in rows):
            log("HINT the import login (pipeshub_import) can log in and no migration job is running (a rollback leaves it open): "
                "shut it with  ALTER ROLE pipeshub_import NOLOGIN  as the administrative login, then run the migration again")
        raise RunnerError(EXIT_CHECK, f"{len(rows)} catalog violation(s) in kernel.rls_violations and the security surface")


_path: dict[str, bool | None] = {'existing_install': None}      # set by run(): which path an upgrade took (the lock-table hint differs)


def _ahead_of_this_build(conn: psycopg.Connection, cfg: Config) -> str | None:
    """A database migrated by a newer build (after a rollback of the deployment, say) names revisions this tree does not have.

    Returns the message to print when this build can run against it unchanged, ``None`` when the database holds no unknown
    revision. Raises when it cannot: the newer schema's ``min_code_epoch`` is above this build's code epoch (a contract
    revision removed something this build needs), or this build has revisions the database lacks as well (diverged)."""
    known = {r.revision for r in ScriptDirectory.from_config(cfg).walk_revisions()}
    stored = {r[0] for r in conn.execute("SELECT version_num FROM kernel.alembic_version")}
    unknown = sorted(stored - known)
    if not unknown:
        return None
    rows = {b: (e, m) for b, e, m in conn.execute("SELECT branch, epoch, min_code_epoch FROM kernel.schema_epoch")}
    wanted = heads()
    if too_new := sorted(b for b, (_, m) in rows.items() if m > wanted.get(b, 0)):
        raise RunnerError(EXIT_CONFIG, f"the database was migrated by a newer build in a way this build cannot run against "
                          f"(min_code_epoch above this build's code epoch for {', '.join(too_new)}): roll forward to the newer release "
                          "instead of back, or restore a backup taken before the upgrade")
    if behind := sorted(b for b, n in wanted.items() if rows.get(b, (0, 0))[0] < n):
        raise RunnerError(EXIT_CONFIG, f"the database holds revisions this build does not know ({', '.join(unknown)}) and lacks some it has "
                          f"({', '.join(behind)}): it was not migrated by a build that includes this one; roll forward to the newer release")
    return f"database is ahead of this build (unknown revisions: {', '.join(unknown)}), nothing to do"


def run(argv: list[str]) -> None:
    cmd = argv[0] if argv else "upgrade"
    url = migrate_url()
    kv_mode = kv_access_mode()
    memory = build_memory()
    wait_s = ddl_wait_s() if cmd in ("upgrade", "downgrade") else None      # only they wait for a DDL lock
    with locked(url) as conn:
        _ensure_kernel_schema(conn)
        cfg = alembic_config(url)
        cfg.attributes.update(ddl_wait_s=wait_s, runner_pids={conn.info.backend_pid})
        if cmd == "upgrade":
            _path["existing_install"] = _has_revisions(conn)
            if _path["existing_install"] and (ahead := _ahead_of_this_build(conn, cfg)):
                log(ahead)
                if kv_mode:            # the newer schema is compatible (checked above), and it holds the mode table this build knows
                    _set_kv_access(conn, kv_mode)
                _warn_kv_shadow(conn)
                return
            engine = _online(url, memory)
            blockers = cfg.attributes["blockers"] = _Blockers(cfg).start()      # one report for every lock wait of the run
            pending: list = []                                                   # an empty database has nothing to analyze
            try:
                if _path["existing_install"]:
                    retiring = _retiring(cfg, conn)
                    cfg.attributes["verify"] = functools.partial(_report, retiring=retiring)
                    started: list[str] = []
                    columns: list[tuple[str, str]] = []
                    before = dict(conn.execute("SELECT branch, epoch FROM kernel.schema_epoch").fetchall())
                    try:
                        with engine.connect() as c, _online_lock_waits(cfg):
                            pending = _modules(cfg, conn, pending=True)
                            _add_online(c, pending, columns)
                            _build_online(c, pending, started)
                        _upgrade_with_retries(cfg, "heads")
                    except Exception:
                        committed = _committed(engine, before, cfg.attributes.get("upgrade_pid")) if started or columns else False
                        if committed is False:
                            # Nothing of the upgrade stays, so neither do the indexes and columns added for it: the build this one replaces
                            # refuses them (unexpected surface lines) and would not start again. The indexes first: one may key on a column.
                            _drop_all(engine, started, "the upgrade did not commit",
                                      "an earlier build refuses it as unexpected: run this build again, or drop it before going back")
                            _drop_columns(engine, columns, "the upgrade did not commit",
                                          "an earlier build refuses it as unexpected: run this build again, or drop it before going back")
                        elif committed:     # its revisions own them now; the next run finds nothing pending and builds nothing
                            log(f"the upgrade committed although it raised: the {len(started)} indexes and {len(columns)} columns added for it stay; run this build again")
                        else:
                            log(f"WARNING could not tell whether the upgrade committed: the {len(started)} indexes and {len(columns)} columns added for it stay "
                                f"({', '.join(q for q in started) or 'no index'}; {', '.join(f'{t}.{n}' for t, n in columns) or 'no column'}). Run this build again "
                                "(it finds them in place); to go back instead, check kernel.schema_epoch and, if it did not commit, drop the indexes and then the columns")
                        raise
                else:           # an empty database has nothing to protect, and all revisions in one transaction hold ~6,600 locks
                    _upgrade_with_retries(cfg, "heads")
                    retiring = _retiring(cfg, conn)
                    _report(conn, retiring)
                _drop_all(engine, retiring, "retired by a revision", "the next run drops it")
                _analyze(engine, pending)
            finally:
                blockers.stop()
                engine.dispose()
            if kv_mode:
                _set_kv_access(conn, kv_mode)
            _warn_kv_shadow(conn)
        elif cmd == "current":
            command.current(cfg, verbose=True)
        elif cmd == "downgrade" and len(argv) == 2:
            if os.environ.get("PG_MIGRATE_ALLOW_DOWNGRADE") != "1":
                raise RunnerError(EXIT_CONFIG, "downgrade is for development only: set PG_MIGRATE_ALLOW_DOWNGRADE=1")
            _downgrade_with_retries(cfg, argv[1])
        else:
            raise RunnerError(EXIT_CONFIG, "usage: python -m db.migrate [upgrade|current|downgrade <revision>]")


def main(argv: list[str] | None = None) -> int:
    try:
        run(sys.argv[1:] if argv is None else argv)
    except RunnerError as exc:
        log(f"error: {exc}")
        return exc.code
    except Exception as exc:
        log(f"FAILED: {type(exc).__name__}: {str(exc).strip().splitlines()[0] if str(exc).strip() else ''}")
        if getattr(getattr(exc, "orig", exc), "sqlstate", None) == "53200":       # out_of_memory: the shared lock table
            applied = ("Nothing was applied." if _path["existing_install"] else
                       "On an empty database revisions commit one by one, so some may be applied; the next run continues after them.")
            log(f"HINT: the upgrade needs more locks than the server's lock table holds. {applied} "
                "Raise max_locks_per_transaction (the table holds that many times max_connections plus max_prepared_transactions) "
                "and run db.migrate again.")
        return EXIT_FAILED
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
