"""Pure tests of the database runtime: error mapping, retry table, config, capabilities, SQL lint, plan counting."""

from __future__ import annotations

import asyncio
import hashlib
import socket
import struct
import threading
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, ClassVar
from unittest.mock import MagicMock

import asyncpg
import pytest
import yaml

from app.core import org_context
from app.core.db import (
    CachedPlanInvalidated,
    CommitOutcomeUnknown,
    ConnectionLost,
    DbConfig,
    DbConfigError,
    DbTimeout,
    DeadlockDetected,
    KernelDB,
    LockTimeout,
    PoolTimeout,
    ProfileEpochMismatch,
    PrologueFailed,
    SerializationConflict,
    TooManyConnections,
    UowUsageError,
    catalog,
    safe_request_id,
    sql_lint,
)
from app.core.db import capabilities as caps
from app.core.db.pool import PooledConnection, create_pool
from app.core.db.uow import OrgLimits, Tx, database_key, pin_profile_epoch

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

BACKEND = Path(__file__).resolve().parents[5]


def _db() -> KernelDB:
    return KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))


def _tx(**kw) -> Tx:
    t = Tx(None, _db(), klass="query", idempotent=kw.get("idempotent", False), request_id="r")  # type: ignore[arg-type]
    t.completed = kw.get("completed", 0)
    t.commit_sent = kw.get("commit_sent", False)
    t.begun = kw.get("begun", False)
    return t


def _pg(cls: type, state: str) -> Exception:
    e = cls("boom")
    e.sqlstate = state
    return e


# ---- config -------------------------------------------------------------------------------------------------
def test_config_validates_and_derives_from_the_pooler() -> None:
    c = DbConfig(service="indexing", dsn="postgresql://x@h/db")
    assert (c.role, c.timeout_class, c.statement_cache_size) == ("pipeshub_indexing", "indexing", 0)  # default: a pooler
    for pooler in ("pgbouncer_txn", "azure_pgbouncer", "pgbouncer_session"):
        assert DbConfig(service="query", dsn="x", pooler=pooler).statement_cache_size == 0
    assert DbConfig(service="query", dsn="x", pooler="none").statement_cache_size == 100  # only a direct connection


def test_a_pooler_that_tracks_prepared_statements_keeps_the_cache_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for value, size in (("1", 100), ("true", 100), ("0", 0), ("", 0)):
        monkeypatch.setenv("PG_POOLER_PREPARED", value)
        assert DbConfig(service="query", dsn="x").statement_cache_size == size
    assert DbConfig(service="whatever", dsn="x").timeout_class == "api"
    assert "x@h" not in repr(DbConfig(service="query", dsn="postgresql://x:secret@h/db"))
    for bad in ({"service": "Bad Name; drop"}, {"dsn": ""}, {"pooler": "pgpool"}):
        with pytest.raises(DbConfigError):
            DbConfig(**{"service": "query", "dsn": "x", **bad})


async def test_a_kernel_db_gets_the_editions_org_limits_hook_unless_the_caller_names_one(monkeypatch) -> None:
    from app import edition

    async def edition_hook(org: str) -> OrgLimits:
        return OrgLimits(statement_timeout_ms=100)

    async def own(org: str) -> None:
        return None

    monkeypatch.setattr(edition, "db_org_limits", lambda: edition_hook)
    assert await _db()._limits("o") == OrgLimits(statement_timeout_ms=100)
    named = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"), org_limits=own)
    assert await named._limits("o") is None


def test_pooled_connection_sends_no_client_reset() -> None:
    assert PooledConnection.get_reset_query(object()) == ""  # type: ignore[arg-type]


async def test_a_connection_going_back_to_the_pool_restarts_its_idle_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """asyncpg calls ``reset`` on every release: the ping's idle time counts from there, not from when the connection was opened."""
    async def no_reset(self: object, *, timeout: float | None = None) -> None:
        return None

    monkeypatch.setattr(asyncpg.Connection, "reset", no_reset)
    monkeypatch.setattr(asyncpg.Connection, "__del__", lambda self: None)  # built without a socket: nothing to close
    con = PooledConnection.__new__(PooledConnection)
    con.idle_since = before = time.monotonic() - 300
    await con.reset(timeout=1)
    assert con.idle_since >= before + 300
    del con


def test_uow_has_no_org_parameter() -> None:
    import inspect

    for fn in (KernelDB.uow, KernelDB.jobs_uow, KernelDB.run):
        assert not [p for p in inspect.signature(fn).parameters if "org" in p]


# ---- request id ---------------------------------------------------------------------------------------------
def test_write_prologue_references_the_fence_output_in_the_outer_select() -> None:
    from app.core.db import uow

    outer = uow.PROLOGUE_WRITE.split("FROM pre")[0]
    assert "s.fence" in outer and "kernel.assert_profile_epoch($9) AS fence" in uow.PROLOGUE_WRITE
    # the org is set in the materialized pre, which the fence's subquery reads, so it is set before the fence runs
    pre = uow.PROLOGUE_WRITE.split("SELECT pre.r")[0]
    assert "MATERIALIZED" in pre and "set_config('app.org_id', $2, true) AS org" in pre
    assert uow.PROLOGUE_WRITE.count("app.org_id") == 1 and "pre.org IS NOT NULL) s" in uow.PROLOGUE_WRITE
    assert "fence" not in uow.PROLOGUE_READ


def test_every_prologue_turns_jit_off_for_its_unit() -> None:
    from app.core.db import uow

    assert all("set_config('jit', 'off', true)" in p for p in (uow.PROLOGUE_READ, uow.PROLOGUE_WRITE))


def test_every_prologue_sets_the_attr_rev_switch_for_its_unit() -> None:
    from app.core.db import uow

    assert all("set_config('pipeshub.attr_rev_write', $8, true)" in p for p in (uow.PROLOGUE_READ, uow.PROLOGUE_WRITE))


@pytest.mark.parametrize(("switch", "value"), [(False, "off"), (True, "on")])
async def test_the_prologue_gives_the_unit_the_code_switch(monkeypatch: pytest.MonkeyPatch, switch: bool, value: str) -> None:
    from app.core.db import uow
    from app.services.graph_db import attr_rev

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", switch)
    sent: list[tuple] = []

    class Con:
        async def fetchrow(self, sql: str, *args: object) -> dict:
            sent.append((sql, args))
            return {"r": "none", "started": None}

    db = _db()
    db.profile_epoch = 7
    await db._prologue(Con(), _tx(), "pipeshub_query", "org", "r", 1000, 100, None, write=True, custom_plan=False)  # type: ignore[arg-type]
    sql, args = sent[0]
    assert sql == uow.PROLOGUE_WRITE and args[7] == value and args[8] == 7


class _ReleaseTx:
    def __init__(self, here: str | None, defaults: list[str] | None) -> None:
        self.row = {"here": here, "defaults": defaults}

    async def fetchrow(self, sql: str, *args: object) -> dict:
        assert "pipeshub:kernel.release_settings" in sql
        return self.row


@pytest.mark.parametrize(("switch", "here", "defaults", "refused"), [
    (False, "off", None, False),
    (True, "on", None, False),
    (True, "on", ["pipeshub.attr_rev_write=on"], False),
    (False, "on", None, False),                                 # off: nothing is checked, every unit sets 'off' itself
    (False, "off", ["pipeshub.attr_rev_write=on"], False),
    (True, "on", ["pipeshub.attr_rev_write=off"], True),        # the database's or the login's default says otherwise
    (True, "off", None, True),                                  # the unit did not get the switch
    (True, None, None, True),
])
async def test_start_refuses_a_database_whose_attr_rev_setting_disagrees_with_the_code(
        monkeypatch: pytest.MonkeyPatch, switch: bool, here: str | None, defaults: list[str] | None, refused: bool) -> None:
    from app.core.db import uow
    from app.services.graph_db import attr_rev

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", switch)
    check = uow._check_release_settings(_ReleaseTx(here, defaults))  # type: ignore[arg-type]
    if refused:
        with pytest.raises(DbConfigError, match="attr_rev_write"):
            await check
    else:
        await check


def test_the_startup_check_reads_only_the_database_and_login_defaults() -> None:
    from app.core.db import uow

    assert "s.setrole IN (0, (SELECT oid FROM pg_roles WHERE rolname = session_user))" in uow.RELEASE_SETTINGS_SQL


def test_request_id_is_sanitised() -> None:
    assert safe_request_id("req-123:abc") == "req-123:abc"
    evil = "x'); DROP TABLE t; --" + "A" * 5000
    got = safe_request_id(evil)
    assert got == "invalid-" + hashlib.sha256(evil.encode()).hexdigest()[:16] and len(got) <= 64
    assert safe_request_id(None).startswith("invalid-") and safe_request_id("a" * 65).startswith("invalid-")


# ---- error mapping ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "exc, kind",
    [
        (_pg(asyncpg.SerializationError, "40001"), SerializationConflict),
        (_pg(asyncpg.DeadlockDetectedError, "40P01"), DeadlockDetected),
        (_pg(asyncpg.InvalidCachedStatementError, "0A000"), CachedPlanInvalidated),
        (_pg(asyncpg.QueryCanceledError, "57014"), DbTimeout),
        (_pg(asyncpg.LockNotAvailableError, "55P03"), LockTimeout),
        (_pg(asyncpg.ConnectionDoesNotExistError, "08003"), ConnectionLost),
        (_pg(asyncpg.AdminShutdownError, "57P01"), ConnectionLost),
        (asyncpg.InterfaceError("connection is closed"), ConnectionLost),
        (ConnectionResetError("reset"), ConnectionLost),
        # the driver's protocol state after the server or the pooler dropped the connection mid-operation
        (asyncpg.InternalClientError('cannot switch to state 3; protocol is in the "failed" state'), ConnectionLost),
    ],
)
def test_driver_errors_are_typed(exc, kind) -> None:
    assert isinstance(_db().map_error(exc, _tx()), kind)


def test_a_broken_protocol_in_the_prologue_is_a_lost_connection_not_a_misconfiguration() -> None:
    broken = asyncpg.InternalClientError("cannot switch to state 3; another operation (2) is in progress")
    mapped = _db().map_error(broken, _tx(), prologue=True)
    assert isinstance(mapped, ConnectionLost) and mapped.retry_safe
    assert isinstance(_db().map_error(asyncpg.InternalClientError("not connected"), _tx()), ConnectionLost)


def test_a_missing_codec_is_not_a_lost_connection() -> None:
    """The driver raises the same type for a codec it lacks: a bug, which must not be retried as an outage."""
    codec = asyncpg.InternalClientError("missing codec information for OID 1234")
    assert _db().map_error(codec, _tx()) is codec
    assert isinstance(_db().map_error(codec, _tx(), prologue=True), PrologueFailed)


def test_unclassified_errors_pass_through() -> None:
    db, tx = _db(), _tx()
    unique = _pg(asyncpg.UniqueViolationError, "23505")
    assert db.map_error(unique, tx) is unique
    assert isinstance(db.map_error(_pg(asyncpg.InsufficientPrivilegeError, "42501"), tx, prologue=True), PrologueFailed)
    assert isinstance(db.map_error(_pg(asyncpg.ObjectNotInPrerequisiteStateError, "55000"), tx, prologue=True), ProfileEpochMismatch)
    assert db.map_error(_pg(asyncpg.ObjectNotInPrerequisiteStateError, "55000"), tx).__class__ is asyncpg.ObjectNotInPrerequisiteStateError


def test_no_reply_within_the_reply_bound_is_a_lost_connection() -> None:
    """asyncpg raises TimeoutError only when the pool's reply bound passed: the connection is dropped, and a COMMIT with no reply
    has an unknown outcome (``isinstance(mapped, ConnectionLost)`` turns it into CommitOutcomeUnknown)."""
    assert isinstance(_db().map_error(TimeoutError(), _tx()), ConnectionLost)


@pytest.mark.parametrize(
    ("tx_kw", "safe"),
    [({}, False), ({"idempotent": True}, False),
     ({"begun": True}, True), ({"begun": True, "idempotent": True}, True), ({"begun": True, "completed": 2}, False),
     ({"begun": True, "completed": 2, "idempotent": True}, True),
     ({"begun": True, "completed": 2, "idempotent": True, "commit_sent": True}, False)],
)
def test_no_reply_before_the_transaction_began_is_never_retried(tx_kw: dict, safe: bool) -> None:
    """Before BEGIN and the prologue answered, the wait may be the pooler's queue for a server connection, which a re-run only
    lengthens. Once they answered, the unit holds a server connection, so the path itself went silent: the usual rule applies."""
    assert _db().map_error(TimeoutError(), _tx(**tx_kw)).retry_safe is safe


class _GoesSilent:
    """A pooled connection whose first unit gets BEGIN and the prologue answered and no reply to its first statement; every later
    unit's BEGIN gets no reply (the path stays dead)."""

    def __init__(self) -> None:
        self.units = 0

    def transaction(self, **_: object) -> _GoesSilent:
        return self

    def _begin(self) -> None:
        self.units += 1
        if self.units > 1:
            raise TimeoutError

    async def start(self) -> None:
        self._begin()

    async def rollback(self) -> None:
        return None

    async def fetchrow(self, sql: str, *args: object) -> dict:  # the write prologue
        return {"r": "none", "started": 1}

    async def execute(self, sql: str, *args: object) -> str:  # a read unit's BEGIN + prologue, settings, lineage
        if sql.lstrip().upper().startswith("BEGIN"):
            self._begin()
        return "OK"

    async def fetchval(self, sql: str, *args: object) -> object:
        raise TimeoutError  # the unit's first statement

    def is_in_transaction(self) -> bool:
        return True

    def is_closed(self) -> bool:
        return False

    def terminate(self) -> None:
        return None


@pytest.mark.parametrize(("write", "idempotent", "opts"), [
    (False, True, {}),
    (True, True, {}),
    (True, False, {"settings": {"jit": "off"}, "lineage": True}),  # its own set_config statements answered: not statements of the unit
])
async def test_a_unit_whose_first_statement_gets_no_reply_after_begin_runs_once_more(write: bool, idempotent: bool, opts: dict) -> None:
    """BEGIN answered, so the silence is the path, not the pooler's queue: one re-run on a new connection. Its BEGIN gets no reply
    either, so that attempt is not retried and the unit stops after two."""
    db = KernelDB(DbConfig(service="connectors", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    con = _GoesSilent()
    db._pool = SimpleNamespace(acquire=lambda timeout: asyncio.sleep(0, con), release=lambda c: asyncio.sleep(0))
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(ConnectionLost) as lost:
        await db.run(lambda tx: tx.fetchval("SELECT 1"), write=write, idempotent=idempotent, **opts)
    assert (con.units, lost.value.retry_safe) == (2, False)


async def test_a_unit_whose_first_reply_never_comes_is_run_once(monkeypatch: pytest.MonkeyPatch) -> None:
    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    opened = 0

    @asynccontextmanager
    async def silent(*_a: object, **_k: object):  # noqa: ANN202
        nonlocal opened
        opened += 1
        raise db.map_error(TimeoutError(), _tx())
        yield

    monkeypatch.setattr(db, "_open_org", silent)
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(ConnectionLost):
        await db.run(lambda tx: tx.fetchval("SELECT 1"))
    assert opened == 1


@pytest.mark.parametrize(
    "tx_kw, safe",
    [({}, True), ({"completed": 2}, False), ({"completed": 2, "idempotent": True}, True),
     ({"commit_sent": True, "idempotent": True}, False)],
)
def test_connection_loss_retry_safety(tx_kw, safe) -> None:
    lost = _db().map_error(asyncpg.InterfaceError("closed"), _tx(**tx_kw))
    assert lost.retry_safe is safe


# ---- retry table -------------------------------------------------------------------------------
class _FakeDb(KernelDB):
    """``run`` against a scripted ``uow``: each attempt raises the next item or returns."""

    def __init__(self, script) -> None:
        super().__init__(DbConfig(service="query", dsn="x"))
        self.script, self.attempts = list(script), 0

    def uow(self, **_) -> object:
        @asynccontextmanager
        async def cm() -> AsyncIterator[object]:
            self.attempts += 1
            item = self.script.pop(0)
            if item is not None:
                raise item
            yield object()

        return cm()


@pytest.fixture
def no_sleep(monkeypatch) -> list[float]:
    slept: list[float] = []

    async def fake(s) -> None:
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake)
    return slept


async def _body(_tx) -> str:
    return "ok"


async def test_serialization_and_deadlock_retry_then_succeed(no_sleep) -> None:
    db = _FakeDb([SerializationConflict("a"), DeadlockDetected("b"), None])
    assert await db.run(_body) == "ok" and db.attempts == 3
    assert len(no_sleep) == 2 and 0.01 <= no_sleep[0] < 0.02 and 0.02 <= no_sleep[1] < 0.04  # jittered exponential, 10 ms base


async def test_a_cached_statement_a_schema_change_outdated_is_retried_like_a_conflict(no_sleep) -> None:
    db = _FakeDb([CachedPlanInvalidated("p"), CachedPlanInvalidated("p"), None])
    assert await db.run(_body) == "ok" and db.attempts == 3
    db = _FakeDb([CachedPlanInvalidated("p")] * 4 + [None])
    with pytest.raises(CachedPlanInvalidated):
        await db.run(_body)
    assert db.attempts == 4


@pytest.mark.parametrize("error", [CachedPlanInvalidated("p"), SerializationConflict("s")])
async def test_a_unit_that_met_an_outdated_statement_drops_its_connection(error: Exception) -> None:
    """Its server connection behind a pooler still holds the outdated statement: the client leaves inside the transaction, so the pooler closes it."""
    class Con:
        terminated = False

        def is_closed(self) -> bool:
            return False

        def terminate(self) -> None:
            self.terminated = True

    class Txn:
        rolled_back = False

        async def rollback(self) -> None:
            self.rolled_back = True

    con, txn = Con(), Txn()
    try:
        raise error
    except Exception:
        await KernelDB._abort(KernelDB.__new__(KernelDB), con, txn, SimpleNamespace(discard=False))  # type: ignore[arg-type]
    dropped = isinstance(error, CachedPlanInvalidated)
    assert (con.terminated, txn.rolled_back) == (dropped, not dropped)


async def test_retries_stop_after_three(no_sleep) -> None:
    db = _FakeDb([SerializationConflict("x")] * 4 + [None])
    with pytest.raises(SerializationConflict):
        await db.run(_body)
    assert db.attempts == 4


@pytest.mark.parametrize("err", [DbTimeout("t"), PrologueFailed("p"), CommitOutcomeUnknown("c"),
                                 ConnectionLost("gone", retry_safe=False), asyncpg.UniqueViolationError("u"), ValueError("v")])
async def test_everything_else_is_not_retried(err, no_sleep) -> None:
    db = _FakeDb([err, None])
    with pytest.raises(type(err)):
        await db.run(_body)
    assert db.attempts == 1 and not no_sleep


async def test_safe_connection_loss_is_retried(no_sleep) -> None:
    db = _FakeDb([ConnectionLost("gone", retry_safe=True), None])
    assert await db.run(_body) == "ok" and db.attempts == 2


# ---- fail closed without an org ----------------------------------------------------------------------------
async def test_no_org_context_raises_before_any_connection() -> None:
    db = _db()
    db._pool = object()  # type: ignore[assignment]  # would fail with AttributeError if a connection were acquired
    before = org_context.MissingOrgContext
    with pytest.raises(before):
        async with db.uow():
            pytest.fail("body must not run")
    with org_context.system("test"), pytest.raises(org_context.SystemContextNotAllowed):
        async with db.uow():
            pytest.fail("body must not run")


async def test_jobs_uow_needs_a_job_context_and_a_jobs_dsn() -> None:
    db = _db()
    with org_context.bind(org_context.OrgContext("o", "u", "user", "jwt", "r")), pytest.raises(org_context.SystemContextNotAllowed):
        async with db.jobs_uow():
            pytest.fail("a request cannot run jobs")
    db._pool = object()  # type: ignore[assignment]
    with org_context.for_org("o", job="t"), pytest.raises(DbConfigError):
        async with db.jobs_uow():
            pytest.fail("no jobs DSN")


# ---- capabilities -------------------------------------------------------------------------------------------
def _row(pg: int = 180006, ext: dict | None = None, preload: str | None = "", allow: str | None = None) -> dict:
    return {"pg_num": pg, "ext": ext or {}, "preload": preload, "azure_allowlist": allow}


_TRGM = {"pg_trgm": {"installed": "1.6", "available": "1.6"}}


def test_builtin_table_matches_the_shared_yaml() -> None:
    assert yaml.safe_load((BACKEND / "db" / "capabilities.yaml").read_text()) == caps.DEFAULT_TABLE


def test_capabilities_ok_and_flags() -> None:
    t = caps.DEFAULT_TABLE
    c = caps.evaluate(_row(ext={**_TRGM, "vector": {"installed": "0.8.2"}}), t, strict=True, want=("vector",))
    assert c.pg_major == 18 and c.flags == {"hnsw_vacuum_safe": False, "bm25": False, "fused_vector": True}
    c = caps.evaluate(_row(170011, {**_TRGM, "vector": {"installed": "0.8.7"}}), t, strict=True, want=("vector",))
    assert c.flags["hnsw_vacuum_safe"] is True and "pg=17" in c.summary()


@pytest.mark.parametrize(
    "row, want, text",
    [(_row(160009, _TRGM), (), "below the supported floor"),
     (_row(190000, _TRGM), (), "newer than the tested"),
     (_row(), (), "pg_trgm is absent"),
     (_row(ext={"pg_trgm": {"installed": None, "available": "1.6"}}), (), "pg_trgm is available"),
     (_row(ext={"pg_trgm": {"installed": None, "available": "1.6"}}, allow="vector"), (), "not_allow_listed"),
     (_row(ext=_TRGM), ("vector",), "vector is absent"),
     (_row(ext={**_TRGM, "vector": {"installed": "0.7.4"}}), ("vector",), "below the floor 0.8.0")],
)
def test_strict_capability_refusals_name_the_remedy(row, want, text) -> None:
    with pytest.raises(caps.CapabilityError, match=text):
        caps.evaluate(row, caps.DEFAULT_TABLE, strict=True, want=want)


def test_non_strict_downgrades_instead_of_refusing() -> None:
    c = caps.evaluate(_row(ext=_TRGM), caps.DEFAULT_TABLE, strict=False, want=("vector",))
    assert c.flags["fused_vector"] is False and any("vector" in w for w in c.warnings)


# ---- SQL lint -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql, rule",
    [("SET statement_timeout = 5", "session SET"), ("reset all", "session SET"), ("SET ROLE x", "session SET"),
     ("SELECT set_config('app.org_id', $1, false)", "set_config"), ("DECLARE c CURSOR FOR SELECT 1", "DECLARE"),
     ("DECLARE c CURSOR WITH HOLD FOR SELECT 1", "WITH HOLD"), ("LISTEN x", "LISTEN"), ("PREPARE p AS SELECT 1", "PREPARE"),
     ("DISCARD ALL", "DISCARD"), ("SAVEPOINT s1", "savepoint"), ("ROLLBACK TO SAVEPOINT s1", "savepoint"), ("COMMIT", "savepoint"),
     ("SELECT set_config('app.org_id', 'x', true)", "re-binding"), ("SELECT set_config('role', 'x', true)", "re-binding"),
     ("SET LOCAL app.org_id = 'x'", "session SET"), ("SET LOCAL ROLE x", "session SET"), ("SELECT pg_advisory_lock(1)", "advisory"), ("SELECT pg_advisory_unlock_all()", "advisory"),
     ("SELECT pg_advisory_xact_lock(7341, 1)", "reserved to the kernel"), ("SELECT pg_try_advisory_xact_lock_shared(7350, 5)", "reserved to the kernel"),
     ("SELECT pg_advisory_xact_lock(7340,1)", "reserved to the kernel"),
     ("CREATE TEMP TABLE t (a int)", "ON COMMIT DROP"), ("SELECT 1; SET ROLE x", "session SET")],
)
def test_session_sql_is_flagged(sql, rule) -> None:
    assert any(rule in r for r in sql_lint.sql_rules(sql)), sql_lint.sql_rules(sql)


@pytest.mark.parametrize(
    "sql",
    ["SELECT set_config('statement_timeout', $1, true)", "UPDATE t SET a = 1 WHERE b = 2", "INSERT INTO t VALUES (1) ON CONFLICT (a) DO UPDATE SET b = 2",
     "CREATE TEMP TABLE t (a int) ON COMMIT DROP", "SELECT pg_try_advisory_xact_lock(1)", "SELECT pg_advisory_xact_lock(7342, 1)", "SELECT 'set role' AS x /* SET ROLE */"],
)
def test_transaction_scoped_sql_is_clean(sql) -> None:
    assert sql_lint.sql_rules(sql) == []


def test_scan_source_finds_calls_not_prose() -> None:
    src = '''
async def f(con, redis, name):
    await con.fetch("/* pipeshub:m.ok */ SELECT 1")
    await con.fetch("SELECT 1")
    await con.execute(f"/* pipeshub:m.f */ SELECT * FROM t WHERE a = '{name}'")
    await con.execute("/* pipeshub:m.s */ SET ROLE x")
    await con.execute("SELECT %s" % name)
    await redis.execute("flush the cache")
    await con.fetchrow(query)
'''
    rules = sorted(f.rule for f in sql_lint.scan_source(src))
    assert rules == ["session SET / RESET", "statement without a /* pipeshub:<module>.<fn> */ tag",
                     "string-built SQL (use bound parameters)", "string-built SQL (use bound parameters)"]


BUILT = "string-built SQL (use bound parameters)"
NOT_RESOLVABLE = "statement not resolvable (use a literal with bound parameters)"
UNTAGGED = "statement without a /* pipeshub:<module>.<fn> */ tag"


@pytest.mark.parametrize("body", [
    'q = f"SELECT * FROM t WHERE a = {x}"\n    await tx.fetch(q)',
    'q = "SELECT * FROM t WHERE a = " + x\n    await tx.fetchrow(q)',
    'q = "SELECT * FROM t WHERE a = %s" % x\n    await tx.fetchval(q)',
    'q = "SELECT * FROM t WHERE a = {}".format(x)\n    await tx.execute(q)',
    'q = "SELECT * FROM t"\n    q += f" WHERE a = {x}"\n    await tx.fetch(q)',
    'q: str = f"SELECT * FROM t WHERE a = {x}"\n    await tx.fetch(q)',
    'q = "SELECT 1"\n    if x:\n        q = f"SELECT * FROM t WHERE a = {x}"\n    await tx.fetch(q)',
    'q = f"SELECT * FROM t WHERE a = {x}"\n    async def inner():\n        await tx.fetch(q)',
    'P = "/* pipeshub:m.f */ SELECT * FROM t WHERE "\nasync def f(tx, x):\n    await tx.fetch(P + f"a = {x}")',
    'q = "/* pipeshub:m.f */ SELECT * FROM t"\n    q += f" WHERE a = {x}"\n    await tx.fetch(q)',
    'q = ""\n    q += f"SELECT * FROM t WHERE a = {x}"\n    await tx.fetch(q)',
    'q = "SELECT * FROM t"\n    q += x\n    await tx.fetch(q)',
    'await tx.fetch(f"SELECT 1 WHERE a = {x}" if x else "SELECT 2")',
    'await tx.fetch(query=f"SELECT * FROM t WHERE a = {x}")',
], ids=["f-string", "plus", "percent", "format", "augmented", "annotated", "one of two assignments", "read by a nested function",
        "constant prefix plus f-string", "tagged then += f-string", "empty then += f-string", "+= a variable", "conditional expression", "query keyword"])
def test_a_statement_built_into_a_variable_is_as_built_as_one_built_in_the_call(body) -> None:
    src = body if body.startswith("P =") else f"async def f(tx, x):\n    {body}\n"
    assert BUILT in [f.rule for f in sql_lint.scan_source(src)]


def test_a_variable_that_holds_a_literal_statement_is_checked_like_the_literal() -> None:
    tagged = 'async def f(tx):\n    q = "/* pipeshub:m.f */ SELECT 1"\n    await tx.fetch(q)\n'
    assert sql_lint.scan_source(tagged) == []
    untagged = 'async def f(tx):\n    q = "SELECT 1"\n    await tx.fetch(q)\n'
    assert [f.rule for f in sql_lint.scan_source(untagged)] == [UNTAGGED]
    session = 'async def f(tx):\n    q = "/* pipeshub:m.f */ SET ROLE x"\n    await tx.execute(q)\n'
    assert any("session SET" in f.rule for f in sql_lint.scan_source(session))


@pytest.mark.parametrize("body", [
    'q = "/* pipeshub:m.f */ SELECT * FROM t WHERE a = $1"\n    q += " AND b = $2"\n    await tx.fetch(q, 1, 2)',
    'await tx.fetch("/* pipeshub:m.f */ SELECT * FROM t " + "WHERE a = $1", 1)',
    'await tx.fetch(("/* pipeshub:m.f */ SELECT * FROM t " "WHERE a = $1"), 1)',
    'q = "/* pipeshub:m.f */ SELECT * FROM t "\n    q += "WHERE a = $1"\n    await tx.fetch(q, 1)',
    'await tx.fetch("/* pipeshub:m.f */ SELECT 1" if x else "/* pipeshub:m.g */ SELECT 2")',
    'await tx.fetch(query="/* pipeshub:m.f */ SELECT 1")',
], ids=["+= a constant", "constant plus constant", "implicit concatenation", "= then += constants", "conditional of constants", "query keyword"])
def test_joining_pure_constants_is_not_building(body) -> None:
    assert sql_lint.scan_source(f"async def f(tx, x):\n    {body}\n") == []


def test_every_branch_and_every_assignment_that_reaches_the_call_is_checked() -> None:
    def rules(body: str) -> list[str]:
        return [f.rule for f in sql_lint.scan_source(f"async def f(tx, x):\n    {body}\n")]

    both = 'await tx.execute("/* pipeshub:m.a */ SELECT 1" if x else "/* pipeshub:m.b */ SET ROLE r")'
    assert any("session SET" in r for r in rules(both))
    reassigned = 'q = "not SQL"\n    q = f"SELECT * FROM t WHERE a = {x}"\n    await tx.fetch(q)'
    assert BUILT in rules(reassigned)
    swapped = 'q = "/* pipeshub:m.a */ SELECT 1"\n    q = "/* pipeshub:m.b */ SET ROLE r"\n    await tx.execute(q)'
    assert any("session SET" in r for r in rules(swapped))


def test_each_branch_and_assignment_needs_its_own_tag() -> None:
    for body in ('await tx.fetch("/* pipeshub:m.a */ SELECT 1" if x else "SELECT 2")',
                 'q = "/* pipeshub:m.a */ SELECT 1"\n    q = "SELECT 2"\n    await tx.fetch(q)'):
        assert [f.rule for f in sql_lint.scan_source(f"async def f(tx, x):\n    {body}\n")] == [UNTAGGED]


def test_a_parameter_shadows_an_outer_assignment_and_a_plain_assignment_starts_a_new_candidate() -> None:
    shadow = ('async def f(tx, x):\n    q = f"SELECT {x}"\n    async def inner(q):\n        await tx.fetch(q)\n')
    assert sql_lint.scan_source(shadow) == []
    for ps in ("*q", "**q"):
        assert sql_lint.scan_source(shadow.replace("inner(q)", f"inner({ps})")) == []
    chained = 'q = "SELECT "\n    q += "TING "\n    q = "SET"\n    q += " ROLE r"\n    await tx.execute(q)'
    assert any("session SET" in f.rule for f in sql_lint.scan_source(f"async def f(tx, x):\n    {chained}\n"))


def test_the_guard_fails_closed_on_what_it_cannot_resolve() -> None:
    def rules(body: str) -> list[str]:
        return [f.rule for f in sql_lint.scan_source(f"async def f(tx, x):\n    {body}\n")]

    cross = ('q = "/* pipeshub:m.a */ SELECT pg_" if x else "/* pipeshub:m.b */ SELECT 1 -- "\n    q += "advisory_lock(5)"\n    await tx.fetch(q)')
    assert any("session advisory lock" in r for r in rules(cross))
    assert any("session SET" in r for r in rules('await tx.execute("-- maintenance\\nSET statement_timeout = 0")'))
    assert any("session SET" in r for r in rules('await tx.execute("/* c */ -- d\\n/* pipeshub:m.f */ SET ROLE r")'))
    steps = "".join(f'\n    q += " /*{i}a*/" if x else " /*{i}b*/"' for i in range(5))
    bound = 'q = "/* pipeshub:m.f */ SELECT 1"' + steps + "\n    await tx.fetch(q)"
    assert NOT_RESOLVABLE in rules(bound)
    assert NOT_RESOLVABLE not in rules(cross)
    for unmodelled in ('q = helper(x)\n    await tx.fetch(q)',
                       'q = "/* pipeshub:m.f */ SELECT 1"\n    if x:\n        q += " AND 1 = 1"\n    await tx.fetch(q)',
                       'q = "/* pipeshub:m.f */ SELECT 1"\n    for y in x:\n        q += y\n    await tx.fetch(q)',
                       'for q in x:\n        await tx.fetch(q)',
                       'q, r = x\n    await tx.fetch(q)'):
        assert NOT_RESOLVABLE in rules(unmodelled), unmodelled


class _CountingText(str):
    """Text that counts the characters the scan touches: each one indexed, each one a slice copies, and each one a
    ``find`` passes over. Counted, not timed, so a busy runner cannot change the answer."""

    touched = 0

    def __getitem__(self, key: object) -> str:
        part = _CountingText(str.__getitem__(self, key))  # type: ignore[index]  # a copy keeps counting
        _CountingText.touched += len(part)
        return part

    def find(self, sub: str, start: int | None = None, end: int | None = None) -> int:  # type: ignore[override]
        found = str.find(self, sub, start, end)
        begin = 0 if start is None else start
        _CountingText.touched += (found if found >= 0 else len(self)) - begin + len(sub)
        return found


def test_the_sql_start_check_is_linear_on_hostile_comments() -> None:
    def touched(unit: str, n: int) -> int:
        _CountingText.touched = 0
        assert not sql_lint._starts_sql(_CountingText(unit * n + "x"))
        return _CountingText.touched

    for unit in ("-- ", "/* ", "--", "/**/ ", "/**/\n"):
        small, big = touched(unit, 50_000), touched(unit, 200_000)
        # 4x the input touches about 4x the characters; copying the rest of the text, or scanning it again, at each
        # comment would touch about 16x (quadratic copying took minutes on the timed version of this test).
        assert big <= 5 * small, (unit, small, big)
    assert sql_lint._starts_sql("-- a\n/* b */ -- c\n  SET x = 1") and not sql_lint._starts_sql("/* open SET x")


@pytest.mark.parametrize(("body", "rule"), [
    ('q = "SELECT * FROM t"\n    q += " WHERE a = $1"\n    await tx.fetch(q + f" AND b = {x}")', BUILT),
    ('q = "SELECT * FROM t"\n    if x:\n        q = "SELECT * FROM u"\n    await tx.fetch(q + f" WHERE a = {x}")', BUILT),
    ('q = "SELECT * FROM t"\n    await tx.fetch(f"{q} WHERE a = {x}")', BUILT),
    ('q = "SELECT * FROM t WHERE a = {}"\n    q += " "\n    await tx.fetch(q.format(x))', BUILT),
    ('q = "SELECT * FROM t"\n    q = q + f" WHERE a = {x}"\n    await tx.fetch(q)', BUILT),
    ('a = "/* pipeshub:m.a */ SET ROLE r"\n    a += " "\n    await tx.execute(a if x else "/* pipeshub:m.b */ SELECT 2")', "session SET / RESET"),
    ('q = "/* pipeshub:m.a */ SELECT 1"\n    for q in x:\n        pass\n    await tx.fetch(q + f" WHERE a = {x}")', NOT_RESOLVABLE),
    ('q = helper()\n    await tx.fetch(q + f" WHERE a = {x}")', NOT_RESOLVABLE),
], ids=["+= base plus f-string", "branch base plus f-string", "base inside an f-string", ".format on a += base", "q = q + f-string",
        "+= name in a conditional", "loop-bound base plus f-string", "call base plus f-string"])
def test_a_local_name_inside_the_expression_is_resolved_like_one_passed_on_its_own(body, rule) -> None:
    assert rule in [f.rule for f in sql_lint.scan_source(f"async def f(tx, x):\n    {body}\n")]


def test_a_name_inside_the_expression_does_not_flag_clean_code() -> None:
    for body in ('q = "/* pipeshub:m.f */ SELECT * FROM t WHERE a = $1"\n    q = q + " AND b = $2"\n    await tx.fetch(q, 1, 2)',
                 'q = "/* pipeshub:m.f */ SELECT * FROM t WHERE a = $1"\n    q += " AND b = $2"\n    await tx.fetch(q + " LIMIT 5", 1, 2)',
                 'msg = fmt(x)\n    await client.execute(f"hello {msg}")'):
        assert sql_lint.scan_source(f"async def f(tx, client, x):\n    {body}\n") == [], body


def test_a_local_name_set_from_module_constants_is_not_a_guess() -> None:
    src = ('A = f"/* pipeshub:m.a */ SELECT {X}"\nB = f"/* pipeshub:m.b */ SELECT {Y}"\n'
           'async def f(tx, safe):\n    sql = A if safe else B\n    await tx.fetchval(sql, 1)\n')
    assert sql_lint.scan_source(src) == []
    alias = 'async def f(tx, x):\n    q = f"SELECT {x}"\n    r = q\n    await tx.fetch(r)\n'
    assert BUILT in [f.rule for f in sql_lint.scan_source(alias)]      # a local alias is followed


def test_a_nested_function_does_not_change_what_the_outer_name_holds() -> None:
    src = ('async def f(tx):\n    q = "/* pipeshub:m.f */ SELECT 1"\n    def inner(x):\n        q = f"SELECT {x}"\n        return q\n'
           '    await tx.fetch(q)\n')
    assert sql_lint.scan_source(src) == []
    outer = 'async def f(tx, x):\n    q = f"SELECT {x}"\n    async def inner():\n        await tx.fetch(q)\n'
    assert BUILT in [f.rule for f in sql_lint.scan_source(outer)]


def test_only_simple_local_assignments_are_followed() -> None:
    clean = [
        'Q = f"SELECT {A} FROM t"\nasync def f(tx):\n    await tx.fetch(Q)\n',            # a module constant, composed when the module loads
        'async def f(tx, q):\n    await tx.fetch(q)\n',                                   # a name that arrives as an argument
        'async def g():\n    q = f"SELECT {x}"\nasync def f(tx):\n    await tx.fetch(q)\n',   # assigned in another function
        'async def f(client, x):\n    q = f"hello {x}"\n    await client.execute(q)\n',     # not SQL (a Redis or HTTP client)
        'async def f(tx):\n    q = "/* pipeshub:m.f */ SELECT 1"\n    await tx.fetch(q)\n',
    ]
    for src in clean:
        assert sql_lint.scan_source(src) == [], src


def test_no_caller_of_the_runtime_breaks_the_rules() -> None:
    """Every module that imports the runtime (outside the runtime itself) is scanned; none exist yet."""
    app = BACKEND / "python" / "app"
    users = [p for p in app.rglob("*.py") if "app.core.db" in p.read_text(encoding="utf-8", errors="ignore") and "core/db" not in str(p)]
    # The PostgreSQL graph provider runs its SQL through ``PgBase._q`` and never imports the runtime by name: it is scanned by path.
    users += [p for p in (app / "services" / "graph_db" / "postgres").glob("*.py") if p not in users]
    # pgvector/writes.py and reads.py splice a compiled filter (structure only, every value a bound parameter) into four statements; the
    # rest of the package is scanned here, and those four sites are pinned in tests/unit/services/vector_db/test_pgvector_writes.py
    pgvector = app / "services" / "vector_db" / "pgvector"
    assert sql_lint.scan_paths(users, exempt=[pgvector / "writes.py", pgvector / "reads.py"]) == []


def test_org_predicate_lint_matches_the_documented_rule() -> None:
    pytest.importorskip("sqlglot")
    part = {"kx.big"}
    ok = ["SELECT * FROM kx.big n WHERE n.org_id = $1 AND n.id = $2",
          "SELECT c.id FROM kx.big p JOIN kx.big c ON c.org_id = $1 AND c.parent_id = p.id WHERE p.org_id = $1 AND p.id = $2"]
    bad = {"SELECT * FROM kx.big n WHERE n.id = $1": ["n"],
           "SELECT c.id FROM kx.big p JOIN kx.big c ON c.org_id = p.org_id AND c.parent_id = p.id WHERE p.org_id = $1": ["c"],
           "SELECT p.id FROM kx.big p WHERE p.org_id = $1 AND EXISTS (SELECT 1 FROM kx.big c WHERE c.parent_id = p.id AND c.org_id = p.org_id)": ["c"]}
    for sql in ok:
        assert sql_lint.org_predicate_violations(sql, part) == [], sql
    for sql, aliases in bad.items():
        assert sql_lint.org_predicate_violations(sql, part) == aliases, sql
    assert sql_lint.org_predicate_violations("SELECT * FROM other WHERE id = $1", part) == []


# ---- catalog and plan counting ------------------------------------------------------------------------------
def test_recording_exports_and_flags_untagged(tmp_path) -> None:
    with catalog.recording() as got:
        catalog.record("/* pipeshub:a.b */ SELECT $1", ("x",))
        catalog.record("SELECT 2", ())
        catalog.record("/* pipeshub:a.b */ SELECT $1", ("y",))  # same text: first sample kept
    entries = list(got.values())
    assert [e.tag for e in entries] == ["a.b", None] and entries[0].args == ("x",)
    assert [e.sql for e in catalog.untagged(entries)] == ["SELECT 2"]
    catalog.export(entries, str(tmp_path / "c.json"))
    assert catalog.load(str(tmp_path / "c.json")) == entries
    catalog.record("SELECT 3", ())  # not recording: no effect
    assert len(got) == 2


def test_plan_leaves_counts_surviving_and_removed_leaves() -> None:
    roots = {f"big_{i}": "kx.big" for i in range(65)}
    pruned = {"Node Type": "Append", "Subplans Removed": 64, "Plans": [{"Node Type": "Index Scan", "Relation Name": "big_3"}]}
    rls_only = {"Node Type": "Append", "Plans": [{"Node Type": "Seq Scan", "Relation Name": f"big_{i}"} for i in range(65)]}
    assert catalog.plan_leaves(pruned, roots, []) == [("kx.big", 65)] or catalog.plan_leaves(pruned, roots, []) == [("kx.big", 1 + 64)]
    assert catalog.plan_leaves(rls_only, roots, []) == [("kx.big", 65)]
    assert catalog.plan_leaves({"Node Type": "Index Scan", "Relation Name": "big_3"}, roots, []) == [("kx.big", 1)]


async def test_shared_db_is_one_per_config_and_closed_by_the_last_release(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.db import shared

    events: list[str] = []

    async def start(self: KernelDB) -> None:
        events.append("start")

    async def close(self: KernelDB) -> None:
        events.append("close")

    monkeypatch.setattr(KernelDB, "start", start)
    monkeypatch.setattr(KernelDB, "close", close)
    cfg = DbConfig(service="query", dsn="postgresql://x@h/db")
    dbs = [await shared.acquire_db(cfg) for _ in range(100)]
    assert len({id(d) for d in dbs}) == 1 and events == ["start"]
    for _ in range(99):
        await shared.release_db(cfg)
    assert events == ["start"]
    await shared.release_db(cfg)
    assert events == ["start", "close"] and not shared._entries


def test_metric_names_do_not_collide_with_the_other_telemetry_modules() -> None:
    """All metrics share one registry: importing every module must not raise 'Duplicated timeseries'."""
    import importlib
    import pkgutil

    import app.core.db.uow  # noqa: F401
    import app.plugins.telemetry.modules as modules

    for m in pkgutil.iter_modules(modules.__path__):
        importlib.import_module(f"app.plugins.telemetry.modules.{m.name}")


def test_statements_that_change_the_units_identity_are_refused_at_runtime() -> None:
    from app.core.db.uow import _COMMENTS, _REBIND

    def refused(sql: str) -> bool:
        return bool(_REBIND.search(_COMMENTS.sub(" ", sql)))

    for sql in ("SELECT set_config('app.org_id','org_b',true)", "select set_config( 'role', 'x', true)", "SET LOCAL app.org_id = 'x'",
                "SET ROLE x", "set local role x", "SELECT 1; SET ROLE x", "/* c */ SET ROLE x", "-- c\nSET ROLE x", "SET SESSION AUTHORIZATION x",
                "DO $$ BEGIN SET ROLE x; END $$", "DO $$ BEGIN EXECUTE 'SET ROLE x'; END $$", "DO $$ BEGIN IF true THEN SET LOCAL app.org_id = 'x'; END IF; END $$"):
        assert refused(sql), sql
    for sql in ("SELECT set_config('statement_timeout', '1s', true)", "UPDATE t SET a = 1", "SELECT 'x'",
                "UPDATE users SET role = $1 WHERE id = $2", "UPDATE t SET a = 1, role = 'x'",
                "INSERT INTO u (id, role) VALUES ($1, $2) ON CONFLICT (id) DO UPDATE SET role = excluded.role"):
        assert not refused(sql), sql


@pytest.mark.parametrize("sql", [
    # the name is not written in plain letters
    "SELECT set_config($1, $2, true)", "SELECT set_config('app' || '.org_id', 'x', true)", "SELECT set_config('app' '.org_id', 'x', true)",
    "SELECT set_config('jit'::text, 'off', true)", "SELECT set_config(E'jit', 'off', true)", "SELECT set_config(U&'j\\0069t', 'off', true)",
    "SELECT set_config/**/('jit', 'off', true)", "SELECT set_config(/**/'jit', 'off', true)", "SELECT \"set_config\"('jit', 'off', true)",
    "SELECT U&\"set\\005fconfig\"('jit', 'off', true)", "SELECT set_config(k, 'x', true) FROM unnest($1::text[]) k",
    "SELECT set_config(setting_name => 'jit', new_value => 'off', is_local => true)", "SELECT set_config('jit', 'off', true), set_config($1, $2, true)",
    "SET LOCAL \"app\".\"org_id\" = 'x'", "SET LOCAL \"app.org_id\" = 'x'", "SET/**/LOCAL/**/U&\"app\\002eorg_id\" = 'x'", "SET \"jit\" TO off", "SET LOCAL app .org_id = 'x'",
    "SET\"app.org_id\"='x'", "SET\"app\".\"org_id\"='x'", "SET\"role\"='x'", "SET LOCAL\"jit\"=off", "SET LOCAL app.\"org_id\"='x'",
    # the unit's own
    "SELECT set_config('app.org_id', 'x', true)", "SELECT set_config('APP.Org_Lineage', 'x', true)", "SELECT set_config('Role', 'x', true)",
    "SELECT set_config('session_authorization', 'x', true)", "SELECT set_config('app.anything', 'x', false)", "SET LOCAL app.org_id TO DEFAULT", "SET ROLE NONE",
    "SET SESSION AUTHORIZATION DEFAULT", "SET LOCAL role = 'x'", "SET LOCAL standard_conforming_strings = off", "SET TIME ZONE 'UTC'",
    # it would outlast the unit
    "SELECT set_config('jit', 'off', false)", "SELECT set_config('jit', $1, $2)", "SELECT set_config('jit', 'off', 'f')", "SELECT set_config('jit', 'off', not true)",
    "SELECT set_config('jit', 'off', /* true) */ false)", "SELECT set_config('jit', ', true)', false)", "SELECT set_config('jit', least($1, true), false), set_config('jit', 'off', true)",
    "SELECT set_config('jit', 'off', true), set_config('jit', coalesce($1, 'off'), 1 = 1)", "SET jit = off", "SET SESSION jit = off", "SET\njit TO DEFAULT",
    # stricter than needed, on purpose: a name that contains one of the words is renamed, a text passed as a parameter
    "SELECT 1 AS data$set_config", "SELECT 1 AS pg_settings$metadata", "SELECT 'pg_settings'",
    # statements that change a setting without naming it, or run a text
    "RESET ALL", "RESET/**/app.org_id", "reset -- x\n role", "RESET ROLE", "RESET SESSION AUTHORIZATION", "DISCARD ALL", "DISCARD PLANS",
    "DO $$BEGIN END$$", "DO/**/$x$BEGIN END$x$", "DO LANGUAGE plpgsql 'BEGIN END'", "do $$BEGIN EXECUTE 'SET LOCAL app' || '.org_id = 1'; END$$",
    "UPDATE pg_settings SET setting = 'x' WHERE name = 'jit'", "UPDATE ONLY pg_catalog.\"pg_settings\" SET setting = 'x'",
    "WITH u AS (UPDATE/**/pg_settings SET setting = 'x' RETURNING 1) SELECT 1", "CREATE TEMP VIEW v AS SELECT 1",
    "CREATE FUNCTION f() RETURNS int LANGUAGE sql SET jit = off AS 'SELECT 1'", "CREATE OR REPLACE PROCEDURE p() LANGUAGE sql AS ''",
    "ALTER ROLE x SET jit = off", "ALTER DATABASE d SET jit = off", "ALTER SYSTEM SET jit = off", "CALL p()", "LOAD 'x'", "COPY t FROM PROGRAM 'x'",
    "DECLARE c CURSOR FOR SELECT 1", "SELECT query_to_xml('SELECT ' || $1, true, true, '')", "SELECT * FROM ts_stat($1)", "SELECT * FROM pg_catalog.ts_stat($1)",
    "SELECT * FROM \"ts_stat\"($1)", "SELECT query_to_xml_and_xmlschema($1, true, true, '')", "SELECT 1 FROM t WHERE toolset_config = 1 AND set_config($1, $2, true) = ''",
    "SELECT ts_rewrite('a'::tsquery, $1)",
    # behind something that looks like a string, a comment or a name to one reader and not to the other
    "SELECT 1; RESET ALL", "SELECT '/*'; RESET ALL; SELECT '*/'", "SELECT \"a'b\"; RESET ALL; SELECT 'x'", "SELECT E'\\''; RESET ALL; SELECT 'x'",
    "SELECT 1 -- x\r; RESET ALL", "SELECT 1 AS a$$; RESET ALL; SELECT 2 AS b$$", "/* /* */ ' */ RESET ALL -- '", "SELECT '--'; RESET ALL",
    "SELECT '/*', set_config/**/('app.org_id', 'x', true), '*/'", "SELECT $a1$ ' $a1$; RESET ALL; SELECT ' '", "SELECT $é$ ' $é$; RESET ALL; SELECT ' '",
    "SELECT E'x'\n'\\'';RESET ALL;SELECT 'x'", "SELECT E'x' \t-- it's\r\n -- '\n '\\'';RESET ALL;SELECT 'x'", "SELECT e'x'\n'y'\r'\\'';RESET ALL;SELECT 'x'",
    "SELECT E'x' '\\'; RESET ALL; SELECT ''", "SELECT E'x' /* \n */ '\\'; RESET ALL; SELECT ''", "SELECT 'x'\n'\\'; RESET ALL; SELECT ''",
])
async def test_a_unit_refuses_to_change_a_setting_except_by_its_plain_name(sql: str) -> None:
    con = MagicMock()
    tx = Tx(con, _db(), klass="query", idempotent=False, request_id="r")
    for op in (tx.execute, tx.fetch, tx.fetchrow, tx.fetchval, tx.fetch_custom_plan):
        with pytest.raises(UowUsageError):
            await op(sql)
    with pytest.raises(UowUsageError):
        await tx.executemany(sql, [])
    with pytest.raises(UowUsageError):
        async with tx.savepoint("s", prelude=sql):
            pass
    assert not con.mock_calls and not tx.failed


@pytest.mark.parametrize("sql", [
    "/* pipeshub:a.b */ SELECT set_config('jit', 'off', true), set_config ( 'work_mem' , $1, true)", "SET LOCAL jit = off", "set local work_mem to '8MB'",
    "SELECT set_config('statement_timeout', least($1::bigint, coalesce(nullif((extract(epoch FROM current_setting('statement_timeout')::interval) * 1000)::bigint, 0), $1))::text, true)",
    "SELECT set_config('jit', 'off', TRUE )", "SELECT set_config('application_name', 'worker''s job', true)", "SELECT set_config('pipeshub.deletion_scope', $1, true)", "SET LOCAL auto_explain.log_format = json",
    "SELECT 'RESET ALL; DO x' AS s, \"reset\" FROM t -- RESET ALL", "SELECT $q$; RESET ALL; $q$", "SELECT E'it\\'s; RESET ALL'", "SELECT E'it'\n'\\'s; RESET ALL'", "SELECT a.reset, a.do FROM a",
    "INSERT INTO t (id) VALUES ($1) ON CONFLICT (id) DO UPDATE SET \"role\" = $2", "INSERT INTO t (id) VALUES ($1) ON CONFLICT DO NOTHING",
    "WITH x AS (DELETE FROM t RETURNING 1) SELECT count(*) FROM x", "(SELECT 1) UNION (SELECT 2)", "(SELECT 1)", "EXPLAIN (FORMAT JSON) SELECT 1", "ANALYZE graph.nodes",
    # names that only contain one of the words
    "SELECT documents_status, my_pg_settings, \"slots_status\", ts_statistics, toolset_config, toolset_config_missing FROM x", "SELECT menu&\"flags\" FROM x",
    "INSERT INTO t (id) VALUES ($1) ON CONFLICT ON CONSTRAINT webhook_endpoints_state_check DO NOTHING", "SELECT compare_and_set_config($1), reset_config, do_x FROM t",
    "LOCK TABLE t IN SHARE MODE", "CREATE TEMP TABLE t (a int) ON COMMIT DROP", "MERGE INTO t USING s ON true WHEN MATCHED THEN DO NOTHING", "VALUES (1)", "SELECT 1;", "",
])
def test_a_unit_runs_every_other_statement(sql: str) -> None:
    Tx._check_usage(sql)


def test_a_refused_name_is_named_in_the_message() -> None:
    with pytest.raises(UowUsageError, match="pg_settings, .* may not stand in a statement"):
        Tx._check_usage("SELECT 'pg_settings'")


@pytest.mark.parametrize("name", ["app.org_id", "app.org_lineage", "APP.x", "role", "Session_Authorization", "jit'", "a b", "", "standard_conforming_strings"])
@pytest.mark.parametrize("write", [False, True])
async def test_a_unit_does_not_start_under_its_own_settings(name: str, write: bool) -> None:
    db = _db()
    db._pool = SimpleNamespace(acquire=MagicMock(side_effect=AssertionError("no connection is taken for it")))
    db._home_loop = asyncio.get_running_loop()
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(UowUsageError, match="may not start"):
        await db.run(lambda tx: tx.fetchval("SELECT 1"), write=write, settings={name: "x"})


@pytest.mark.parametrize("sql", ["BEGIN", "commit", "ROLLBACK", "END", "abort", "SAVEPOINT s", "RELEASE s", "ROLLBACK TO SAVEPOINT s",
                                 "START TRANSACTION", "PREPARE TRANSACTION 'x'", "COMMIT PREPARED 'x'", "/* c */ rollback",
                                 "-- c\nCOMMIT", "SELECT 1; COMMIT", "  \n begin ; select 1"])
async def test_transaction_control_is_refused_at_runtime(sql: str) -> None:
    tx = Tx(object(), _db(), klass="query", idempotent=False, request_id="r")  # type: ignore[arg-type]
    with pytest.raises(UowUsageError):
        await tx.execute(sql)
    assert not tx.failed


@pytest.mark.parametrize("sql", ["COMMIT", "SELECT 1; ROLLBACK", "SELECT set_config('role', 'x', false)"])
async def test_a_refused_custom_plan_statement_leaves_the_plan_mode_alone(sql: str) -> None:
    class Con:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def fetchval(self, q: str, *a: object) -> str:
            self.sent.append(q)
            return "auto"

        async def execute(self, q: str, *a: object) -> str:
            self.sent.append(q)
            return "SELECT 1"

        def is_in_transaction(self) -> bool:
            return True
    con = Con()
    tx = Tx(con, _db(), klass="query", idempotent=False, request_id="r")  # type: ignore[arg-type]
    with pytest.raises(UowUsageError):
        await tx.fetch_custom_plan(sql)
    assert con.sent == [] and not tx.failed      # refused before the mode was read or set, so there is nothing to put back


def test_transaction_control_check_ignores_bodies_and_literals() -> None:
    from app.core.db.uow import _SQL_NOISE, _TXN_CONTROL

    def hit(sql: str) -> bool:
        return any(_TXN_CONTROL.match(" ".join(st.lower().split())) for st in _SQL_NOISE.sub(" ", sql).split(";"))

    assert not hit("DO $$ BEGIN RAISE EXCEPTION 'x'; END $$")
    assert not hit("SELECT 'commit; rollback' AS a")
    assert not hit("DO $f$ BEGIN PERFORM 1; EXCEPTION WHEN others THEN NULL; END $f$")
    assert hit("SELECT 1; ROLLBACK")


class _FakePool:
    terminated = 0
    threads: ClassVar[list[int]] = []

    async def close(self) -> None:
        return None

    def terminate(self) -> None:
        import threading

        _FakePool.terminated += 1
        _FakePool.threads.append(threading.get_ident())


def _side_db(monkeypatch: pytest.MonkeyPatch) -> tuple[KernelDB, list[_FakePool]]:
    made: list[_FakePool] = []

    async def fake_create_pool(*_a: object, **_k: object) -> _FakePool:
        made.append(_FakePool())
        return made[-1]

    monkeypatch.setattr("app.core.db.uow.create_pool", fake_create_pool)
    db = KernelDB(DbConfig(service="indexing", dsn="postgresql://x@h/db"))
    db._pool = _FakePool()  # type: ignore[assignment]
    return db, made


class _StopAtFirstUnit(_FakePool):
    def acquire(self, **_k: object) -> object:
        raise _Stop


class _Stop(Exception):
    pass


@pytest.mark.parametrize(("service", "klass"), [("query", "query"), ("indexing", "indexing"), ("node", "api")])
def test_every_pool_bounds_a_reply_by_its_class_statement_budget_and_slack(monkeypatch: pytest.MonkeyPatch, service: str, klass: str) -> None:
    """Every pool: the home, reserved and jobs pools ``start`` opens, and the ones another event loop gets."""
    from app.core.db import config as db_config
    got: list[tuple[str, float]] = []

    async def fake_create_pool(*_a: object, application_name: str, reply_s: float, **_k: object) -> _FakePool:
        got.append((application_name, reply_s))
        return _StopAtFirstUnit()

    monkeypatch.setattr("app.core.db.uow.create_pool", fake_create_pool)
    db = KernelDB(DbConfig(service=service, dsn="postgresql://x@h/db", jobs_dsn="postgresql://j@h/db"))

    async def start() -> None:
        with pytest.raises(_Stop):          # the pools are made; the capability probe is not this test's
            await db.start()
        db._pool = db._jobs_pool = _FakePool()  # type: ignore[assignment]
    asyncio.run(start())

    async def side() -> None:               # not the home loop: pools of its own
        await db._pool_here(jobs=False)
        await db._pool_here(jobs=True)
    asyncio.run(side())

    def bound(k: str) -> float:
        return (db_config.TIMEOUT_CLASSES[k].statement_ms + db_config.REPLY_SLACK_MS) / 1000
    name = f"pipeshub-{service}/{db.cfg.app_version}"
    assert got == [(name, bound(klass)), (f"{name}/reserved", bound(klass)), (f"{name}/jobs", bound("jobs")),
                   (name, bound(klass)), (f"{name}/jobs", bound("jobs"))]
    assert all(c.reply_ms > c.statement_ms for c in db_config.TIMEOUT_CLASSES.values())


def test_a_unit_started_on_another_loop_gets_a_pool_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    db, made = _side_db(monkeypatch)
    home = db._pool

    async def here() -> object:
        db._home_loop = asyncio.get_running_loop()
        return await db._pool_here(jobs=False)

    async def there() -> list[object]:
        return await asyncio.gather(db._pool_here(jobs=False), db._pool_here(jobs=False))

    assert asyncio.run(here()) is home
    a, b = asyncio.run(there())  # a different loop than the home one
    assert a is b and a is not home and len(made) == 1


def test_pools_of_ended_loops_are_terminated_and_do_not_pile_up(monkeypatch: pytest.MonkeyPatch) -> None:
    db, made = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()  # never the loop the lookups run on
    _FakePool.terminated = 0
    for _ in range(20):
        loop = asyncio.new_event_loop()
        loop.run_until_complete(db._pool_here(jobs=False))
        loop.close()
        assert len(db._side_pools) <= 1
    assert len(made) == 20 and _FakePool.terminated == 19  # the last loop's pool goes at the next lookup or at close()
    asyncio.run(db.close())
    assert _FakePool.terminated == 20 and len(db._side_pools) == 0


class _PgListener:
    """Just enough of a PostgreSQL server for asyncpg to connect. ``open`` counts the connections the client has not ended."""

    def __init__(self) -> None:
        self.open = 0
        self._lock = threading.Lock()
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.dsn = f"postgresql://u@127.0.0.1:{self._srv.getsockname()[1]}/d?sslmode=disable"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with suppress(OSError):
            while True:
                threading.Thread(target=self._serve, args=(self._srv.accept()[0],), daemon=True).start()

    def _serve(self, con: socket.socket) -> None:
        with con, con.makefile("rb") as sent:
            sent.read(struct.unpack("!i", sent.read(4))[0] - 4)  # the start-up message
            version = b"server_version\x0017.0\x00"
            with self._lock:
                self.open += 1
            con.sendall(b"R" + struct.pack("!ii", 8, 0) + b"S" + struct.pack("!i", 4 + len(version)) + version + b"Z" + struct.pack("!i", 5) + b"I")
            with suppress(OSError):
                while (kind := sent.read(1)) not in (b"", b"X"):  # any query goes unanswered; X or the end of the stream is a goodbye
                    assert kind
                    sent.read(struct.unpack("!i", sent.read(4))[0] - 4)
            with self._lock:
                self.open -= 1

    def settles_at(self, count: int) -> bool:
        end = time.monotonic() + 5
        while self.open != count and time.monotonic() < end:
            time.sleep(0.01)
        return self.open == count

    def close(self) -> None:
        self._srv.close()


@pytest.fixture
def pg_listener() -> Iterator[_PgListener]:
    listener = _PgListener()
    yield listener
    listener.close()


@pytest.mark.parametrize("side", [False, True], ids=["own pools", "side pool"])
@pytest.mark.parametrize("busy", [False, True], ids=["idle", "a statement running"])
def test_every_connection_of_a_closed_loop_is_given_back(pg_listener: _PgListener, side: bool, busy: bool) -> None:
    """The first connection that cannot be ended on a closed loop must not keep the others open."""
    db = KernelDB(DbConfig(service="indexing", dsn=pg_listener.dsn))
    ended, running = asyncio.new_event_loop(), asyncio.new_event_loop()

    def five(loop: asyncio.AbstractEventLoop) -> asyncpg.Pool:
        return loop.run_until_complete(create_pool(pg_listener.dsn, max_size=5, min_size=5, statement_cache_size=0, application_name="t", reply_s=15))

    async def leave_a_statement_running(pool: asyncpg.Pool) -> None:
        con = await pool.acquire()
        unanswered.append(asyncio.ensure_future(con.execute("SELECT 1")))
        await asyncio.sleep(0.05)

    unanswered: list[asyncio.Future[str]] = []
    gone, kept = five(ended), five(running)
    if busy:
        ended.run_until_complete(leave_a_statement_running(gone))
    ended.close()
    assert pg_listener.settles_at(10)
    if side:
        done: asyncio.Future[asyncpg.Pool] = running.create_future()
        done.set_result(gone)
        db._side_pools[ended] = {False: done}
        with db._side_lock:
            db._drop_side(ended)
    else:
        db._pool = gone
        db.terminate()
    assert pg_listener.settles_at(5), f"{pg_listener.open - 5} connections of the closed loop are still open"

    async def still_works() -> bool:
        async with kept.acquire() as con:
            return not con.is_closed()

    assert running.run_until_complete(still_works())  # the pool of a loop that runs is untouched
    running.run_until_complete(kept.close())
    running.close()
    assert pg_listener.settles_at(0)


def test_the_number_of_live_side_loops_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.db.uow import MAX_SIDE_LOOPS

    db, _ = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()
    loops = [asyncio.new_event_loop() for _ in range(MAX_SIDE_LOOPS + 1)]
    for lp in loops[:MAX_SIDE_LOOPS]:
        lp.run_until_complete(db._pool_here(jobs=False))
    with pytest.raises(DbConfigError):
        loops[-1].run_until_complete(db._pool_here(jobs=False))
    for lp in loops:
        lp.close()


def test_a_failed_side_pool_creation_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    db, made = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()
    calls = {"n": 0}

    async def flaky(*_a: object, **_k: object) -> _FakePool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("pgbouncer briefly unreachable")
        return _FakePool()

    monkeypatch.setattr("app.core.db.uow.create_pool", flaky)
    loop = asyncio.new_event_loop()
    with pytest.raises(OSError, match="briefly"):
        loop.run_until_complete(db._pool_here(jobs=False))
    pool = loop.run_until_complete(db._pool_here(jobs=False))          # the next lookup tries again
    assert isinstance(pool, _FakePool) and calls["n"] == 2
    assert loop.run_until_complete(db._pool_here(jobs=False)) is pool and calls["n"] == 2
    loop.close()


def test_a_cancelled_first_caller_does_not_cancel_or_poison_the_shared_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    db, _ = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()
    calls = {"n": 0}

    async def slow(*_a: object, **_k: object) -> _FakePool:
        calls["n"] += 1
        await asyncio.sleep(0.2)
        return _FakePool()

    monkeypatch.setattr("app.core.db.uow.create_pool", slow)
    loop = asyncio.new_event_loop()

    async def scenario() -> tuple[object, object]:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(db._pool_here(jobs=False), timeout=0.05)
        return await db._pool_here(jobs=False), await db._pool_here(jobs=False)

    a, b = loop.run_until_complete(scenario())
    assert a is b and calls["n"] == 1            # the creation the first caller started was kept, not restarted
    loop.close()


def test_side_pool_lookups_from_several_threads_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    db, _ = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()
    errors: list[BaseException] = []
    loops = [asyncio.new_event_loop() for _ in range(4)]

    def work(lp: asyncio.AbstractEventLoop) -> None:
        try:
            for _ in range(50):
                lp.run_until_complete(db._pool_here(jobs=False))
                lp.run_until_complete(db._pool_here(jobs=True))
        except BaseException as e:
            errors.append(e)

    db.cfg = DbConfig(service="indexing", dsn="postgresql://x@h/db", jobs_dsn="postgresql://x@h/db")
    db._jobs_pool = _FakePool()  # type: ignore[assignment]
    threads = [threading.Thread(target=work, args=(lp,)) for lp in loops]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(db._side_pools) == 4
    for lp in loops:
        lp.close()


def test_close_terminates_closed_loop_pools_and_leaves_a_running_loops_to_that_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    db, made = _side_db(monkeypatch)
    db._home_loop = asyncio.new_event_loop()
    _FakePool.terminated = 0
    closed = asyncio.new_event_loop()
    closed.run_until_complete(db._pool_here(jobs=False))
    closed.close()
    live = asyncio.new_event_loop()
    live.run_until_complete(db._pool_here(jobs=False))
    ready, stop = threading.Event(), threading.Event()

    def run_live() -> None:
        async def idle() -> None:
            ready.set()
            await asyncio.get_running_loop().run_in_executor(None, stop.wait)
        live.run_until_complete(idle())

    t = threading.Thread(target=run_live)
    t.start()
    ready.wait()
    _FakePool.threads.clear()
    asyncio.run(db.close())                       # does not touch the running loop's pool from this thread
    stop.set()
    t.join()
    assert _FakePool.terminated == 2
    assert threading.get_ident() not in _FakePool.threads and t.ident in _FakePool.threads   # the live loop ran it (call_soon_threadsafe)
    assert db._side_pools == {}
    live.close()


class _Idle:
    """A pooled connection idle for ``idle_s`` whose ping (``SELECT 1`` with its own timeout) gets a reply or not."""

    def __init__(self, idle_s: float, *, answers: bool) -> None:
        self.idle_since, self.answers = time.monotonic() - idle_s, answers
        self.pinged = self.terminated = self.released = 0
        self.ran: list[str] = []

    def transaction(self, **_: object) -> _Idle:
        return self

    async def rollback(self) -> None:
        return None

    async def execute(self, sql: str, *args: object) -> str:  # a read unit's BEGIN + prologue, then its COMMIT
        self.ran.append(sql.split()[0].upper())
        return "OK"

    async def fetchval(self, sql: str, *args: object, timeout: float | None = None) -> object:
        if timeout is not None:  # the pool's ping: the unit's own statements carry no timeout of their own
            self.pinged += 1
            if not self.answers:
                raise TimeoutError
            return 1
        self.ran.append(sql)
        return 2

    def is_in_transaction(self) -> bool:
        return True

    def is_closed(self) -> bool:
        return bool(self.terminated)

    def terminate(self) -> None:
        self.terminated += 1


class _TwoConnections:
    def __init__(self, *cons: _Idle) -> None:
        self.free = list(cons)

    async def acquire(self, timeout: float) -> _Idle:
        return self.free.pop(0)

    async def release(self, con: _Idle) -> None:
        con.released += 1


@pytest.mark.parametrize(("idle_s", "answers", "replaced"), [
    (181, False, True),     # idle past the limit, the path dropped it: replaced before the unit
    (181, True, False),     # idle past the limit, still answers: used
    (10, False, False),     # idle under the limit: no ping
])
async def test_a_long_idle_connection_that_does_not_answer_a_ping_is_replaced_before_the_unit(
        idle_s: float, answers: bool, replaced: bool) -> None:
    from app.core.db.pool import PING_S

    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    old, fresh = _Idle(idle_s, answers=answers), _Idle(0, answers=True)
    db._pool = _TwoConnections(old, fresh)
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")):
        assert await db.run(lambda tx: tx.fetchval("SELECT 2")) == 2
    used = fresh if replaced else old
    assert used.ran == ["BEGIN", "SELECT 2", "COMMIT"] and used.released == 1
    assert (fresh if used is old else old).ran == []
    assert (old.pinged, old.terminated, old.released) == ((1, 1, 1) if replaced else (int(idle_s > 180), 0, 1))
    assert fresh.pinged == 0 and PING_S <= 2


async def test_every_long_idle_connection_that_does_not_answer_is_replaced_until_one_does() -> None:
    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    dead, also_dead, fresh = _Idle(181, answers=False), _Idle(500, answers=False), _Idle(0, answers=False)
    db._pool = _TwoConnections(dead, also_dead, fresh)
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")):
        assert await db.run(lambda tx: tx.fetchval("SELECT 2")) == 2
    assert [(c.pinged, c.terminated) for c in (dead, also_dead, fresh)] == [(1, 1), (1, 1), (0, 0)]  # a new connection is not pinged
    assert fresh.ran == ["BEGIN", "SELECT 2", "COMMIT"]


async def test_a_unit_cancelled_during_the_ping_drops_that_connection() -> None:
    """Its reply may still come, so the connection is not handed out again (terminating it frees its pool slot)."""
    class _CancelledPing(_Idle):
        async def fetchval(self, sql: str, *args: object, timeout: float | None = None) -> object:
            raise asyncio.CancelledError

    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    con = _CancelledPing(181, answers=True)
    db._pool = _TwoConnections(con)
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(asyncio.CancelledError):
        await db.run(lambda tx: tx.fetchval("SELECT 2"))
    assert (con.terminated, con.ran) == (1, [])


async def test_the_idle_ping_and_its_replacement_stay_within_the_wait_for_a_connection() -> None:
    """``pool_wait_ms`` bounds getting a connection, ping and replacement included: past it the held one is dropped (PoolTimeout)."""
    waits: list[float] = []

    class _SlowPing(_Idle):
        async def fetchval(self, sql: str, *args: object, timeout: float | None = None) -> object:
            if timeout is not None:
                self.pinged += 1
                waits.append(timeout)
                await asyncio.sleep(timeout)  # no reply: asyncpg gives up after the timeout it was given
                raise TimeoutError
            return await super().fetchval(sql, *args)

    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    old, fresh = _SlowPing(181, answers=False), _Idle(0, answers=True)
    db._pool = _TwoConnections(old, fresh)
    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(PoolTimeout):
        async with db.uow(pool_wait_ms=100) as tx:
            await tx.fetchval("SELECT 2")
    assert len(waits) == 1 and waits[0] <= 0.1               # the ping got no more than what was left of pool_wait_ms
    assert (old.pinged, old.terminated) == (1, 1) and fresh.ran == []


class _LateReply(_Idle):
    """Its first unit statement gets no reply within the bound (asyncpg's TimeoutError); the connection still answers the rest."""

    async def fetchval(self, sql: str, *args: object, timeout: float | None = None) -> object:
        if sql == "SELECT 'slow'":
            self.ran.append(sql)
            raise TimeoutError
        return await super().fetchval(sql, *args, timeout=timeout)


@pytest.mark.parametrize("in_savepoint", [False, True])
async def test_a_unit_that_catches_its_lost_connection_still_fails_and_drops_the_connection(in_savepoint: bool) -> None:
    """A reply that never came may still come: the transaction may have gone on without the unit, so the unit never commits on it,
    sends nothing more on it, and the connection is dropped, whatever the body did with the error."""
    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._home_loop = asyncio.get_running_loop()
    con = _LateReply(0, answers=True)
    db._pool = _TwoConnections(con)

    async def body(tx: Tx) -> str:
        try:
            if in_savepoint:
                async with tx.savepoint("s"):
                    await tx.fetchval("SELECT 'slow'")
            else:
                await tx.fetchval("SELECT 'slow'")
        except ConnectionLost:
            pass  # a body that swallows the error
        return "done"

    with org_context.bind(org_context.OrgContext("a" * 24, None, "job", "job:t", "r")), pytest.raises(ConnectionLost):
        async with db.uow() as tx:
            await body(tx)
    assert "COMMIT" not in con.ran and not any("ROLLBACK" in s for s in con.ran) and con.terminated == 1, con.ran


def test_an_idle_pooled_connection_is_closed_before_a_load_balancer_drops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A load balancer or NAT on the path drops an idle flow without a word after 4 minutes by default (Azure's), and the next
    BEGIN on that connection then waits for the reply bound and fails. The pool closes an idle connection above its floor before that."""
    monkeypatch.setenv("PG_CORE_URL", "postgresql://x@h/db")
    monkeypatch.delenv("PG_POOL_IDLE_SECONDS", raising=False)
    for c in (DbConfig(service="query", dsn="postgresql://x@h/db"), DbConfig.from_env("query")):
        assert 0 < c.pool_idle_seconds < 240


def test_pool_sizes_idle_time_and_minimum_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("PG_CORE_URL", "postgresql://x@h/db")
    for key in ("PG_POOL_MAX", "PG_JOBS_POOL_MAX", "PG_POOL_IDLE_SECONDS", "PG_POOL_MIN"):
        monkeypatch.delenv(key, raising=False)
    c = DbConfig.from_env("indexing")
    assert (c.pool_max, c.jobs_pool_max, c.pool_idle_seconds, c.pool_min) == (10, 3, 180.0, 1)  # unchanged for every other deployment
    monkeypatch.setenv("PG_POOL_MAX", "4")
    monkeypatch.setenv("PG_JOBS_POOL_MAX", "2")
    monkeypatch.setenv("PG_POOL_IDLE_SECONDS", "30")
    monkeypatch.setenv("PG_POOL_MIN", "0")
    c = DbConfig.from_env("indexing")
    assert (c.pool_max, c.jobs_pool_max, c.pool_idle_seconds, c.pool_min) == (4, 2, 30.0, 0)
    monkeypatch.setenv("PG_POOL_MAX", "0")
    with pytest.raises(DbConfigError):
        DbConfig.from_env("indexing")


def test_an_empty_pooler_setting_means_the_default(monkeypatch) -> None:
    # Compose passes unset variables as "${VAR:-}", so an empty value must behave like an absent one.
    monkeypatch.setenv("PG_CORE_URL", "postgresql://x@h/db")
    monkeypatch.setenv("PG_POOLER", "")
    assert DbConfig.from_env("indexing").pooler == "pgbouncer_txn"
    monkeypatch.setenv("PG_POOLER", " none ")
    assert DbConfig.from_env("indexing").pooler == "none"


def test_sql_start_pattern_is_linear_on_unterminated_comment_runs() -> None:
    from app.core.db import sql_lint
    from tests.support.cpu_budget import thread_cpu

    assert sql_lint._starts_sql("/* tag */ /* more */\n  select 1")
    assert not sql_lint._starts_sql("not sql at all")
    with thread_cpu() as cpu:
        sql_lint._starts_sql("/*" + "*//*" * 20000 + "x")
    assert cpu.seconds < 5.0  # milliseconds when linear; the bound only has to catch a quadratic scan


# ---- Opening a connection fails: no statement exists to record it, so _open stamps it text-hidden itself ------------

def _refusing_pool(error: BaseException) -> object:
    from unittest.mock import AsyncMock, MagicMock

    pool = MagicMock()
    pool.acquire = AsyncMock(side_effect=error)
    return pool


async def _open_with(pool: object) -> BaseException:
    from app.core.db.config import TIMEOUT_CLASSES

    with pytest.raises(BaseException) as raised:
        async with _db()._open(pool, role="r", org_id="", request_id="q", klass=next(iter(TIMEOUT_CLASSES)), write=False):
            pass
    return raised.value


def _logged(exc: BaseException) -> list:
    import logging

    from app.utils.error_class import log_failure

    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    probe = logging.getLogger("test.runtime_unit.connect")
    probe.addHandler(handler)
    probe.setLevel(logging.DEBUG)
    try:
        log_failure(probe, "search.access_unreadable", exc)  # any handler's default line, text included unless hidden
    finally:
        probe.removeHandler(handler)
    return records


async def test_a_refused_connection_is_connection_lost_with_no_host_in_any_line() -> None:
    from app.utils.error_class import classify_error
    from app.utils.logger import log_record_fields
    from tests.support.log_capture import assert_text_free

    refused = OSError(111, "Connect call failed ('10.0.0.7', 5432)")
    lost = await _open_with(_refusing_pool(refused))
    assert isinstance(lost, ConnectionLost) and lost.retry_safe
    assert str(lost) == "cannot connect" and lost.__cause__ is refused
    assert classify_error(lost) == "unavailable"
    records = _logged(lost)
    assert "error_message" not in log_record_fields(records[0])
    assert_text_free(records, "10.0.0.7", "5432")


_E = asyncpg.exceptions
# What the server (or a pooler) sends while a new connection opens, by SQLSTATE. Messages as PostgreSQL words them, with a user and host.
_OUTAGES = {
    "57P03": _E.CannotConnectNowError("the database system is starting up (pipeshub_app@10.0.0.7)"),
    "57P03-shutdown": _E.CannotConnectNowError("the database system is shutting down (pipeshub_app@10.0.0.7)"),
    "57P01": _E.AdminShutdownError("terminating connection due to administrator command (pipeshub_app@10.0.0.7)"),
    "57P02": _E.CrashShutdownError("terminating connection because of crash of another server process (10.0.0.7)"),
    "08000": _E.PostgresConnectionError("connection exception (10.0.0.7)"),
    "08001": _E.ClientCannotConnectError("could not connect to 10.0.0.7"),
    "08003": _E.ConnectionDoesNotExistError("connection was closed in the middle of operation (10.0.0.7)"),
    "08004": _E.ConnectionRejectionError("server rejected pipeshub_app"),
    "08006": _E.ConnectionFailureError("connection failure (10.0.0.7)"),
    "08P01": _E.ProtocolViolationError("pgbouncer cannot connect to server 10.0.0.7"),
}
_FULL = _E.TooManyConnectionsError('sorry, too many clients already for "pipeshub_app" on 10.0.0.7')
_CONFIGURATION = {
    "28P01": _E.InvalidPasswordError('password authentication failed for user "pipeshub_app" at 10.0.0.7'),
    "28000": _E.InvalidAuthorizationSpecificationError('no pg_hba.conf entry for host "10.0.0.7", user "pipeshub_app"'),
    "3D000": _E.InvalidCatalogNameError('database "pipeshub" does not exist (pipeshub_app@10.0.0.7)'),
}


@pytest.mark.parametrize("refusal", [*_OUTAGES.values(), _FULL], ids=[*_OUTAGES, "53300"])
async def test_a_server_outage_on_connect_is_connection_lost_and_unavailable(refusal: asyncpg.PostgresError) -> None:
    from app.utils.error_class import classify_error, is_stamped
    from tests.support.log_capture import assert_text_free

    lost = await _open_with(_refusing_pool(refusal))
    assert isinstance(lost, ConnectionLost) and str(lost) == "cannot connect" and lost.__cause__ is refusal
    assert classify_error(lost) == "unavailable"
    assert lost.retry_safe is (refusal is not _FULL)
    assert isinstance(lost, TooManyConnections) is (refusal is _FULL)
    assert not is_stamped(lost), "hidden only: no client recorded it, so check_access still writes its line"
    assert_text_free(_logged(lost), "pipeshub_app", "10.0.0.7")


@pytest.mark.parametrize("refusal", list(_CONFIGURATION.values()), ids=list(_CONFIGURATION))
async def test_a_configuration_refusal_on_connect_is_reraised_text_hidden(refusal: asyncpg.PostgresError) -> None:
    from app.utils.error_class import is_stamped
    from tests.support.log_capture import assert_text_free

    raised = await _open_with(_refusing_pool(refusal))
    assert raised is refusal
    assert not is_stamped(raised)
    assert_text_free(_logged(raised), "pipeshub_app", "10.0.0.7")


def _refusing_run_db(pool: object, monkeypatch: pytest.MonkeyPatch, *, write: bool) -> tuple[KernelDB, object]:
    from unittest.mock import AsyncMock

    from app.core.db import uow as uow_mod
    from app.core.db.config import TIMEOUT_CLASSES

    sleep = AsyncMock()
    monkeypatch.setattr(uow_mod.asyncio, "sleep", sleep)
    db = _db()
    db.uow = lambda **_: db._open(pool, role="r", org_id="", request_id="q", klass=next(iter(TIMEOUT_CLASSES)), write=write)
    return db, sleep


async def _no_connection(_tx: object) -> None:
    raise AssertionError("no connection was opened")


@pytest.mark.parametrize("write", [False, True], ids=["read", "write"])
@pytest.mark.parametrize("refusal", [OSError(111, "Connect call failed"), *_OUTAGES.values()], ids=["os", *_OUTAGES])
async def test_an_outage_on_connect_is_retried_even_for_a_write(refusal, write, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.db import uow as uow_mod

    pool = _refusing_pool(refusal)
    db, sleep = _refusing_run_db(pool, monkeypatch, write=write)
    with pytest.raises(ConnectionLost):
        await db.run(_no_connection, write=write)   # no statement ran: a retry cannot repeat an effect
    assert pool.acquire.await_count == uow_mod.RETRIES_MAX + 1 and sleep.await_count == uow_mod.RETRIES_MAX


async def test_a_full_server_is_not_retried_and_stays_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils.error_class import classify_error

    pool = _refusing_pool(_FULL)
    db, sleep = _refusing_run_db(pool, monkeypatch, write=True)
    with pytest.raises(ConnectionLost) as raised:
        await db.run(_no_connection, write=True)
    assert pool.acquire.await_count == 1 and not sleep.await_count  # every attempt would fork a backend on a full server
    assert classify_error(raised.value) == "unavailable"


async def test_a_configuration_refusal_on_connect_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _refusing_pool(_CONFIGURATION["28P01"])
    db, _ = _refusing_run_db(pool, monkeypatch, write=False)
    with pytest.raises(asyncpg.InvalidPasswordError):
        await db.run(_no_connection)
    assert pool.acquire.await_count == 1


async def test_a_unit_refused_while_the_server_starts_runs_once_it_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _refusing_pool(_OUTAGES["57P03"])
    db, _ = _refusing_run_db(pool, monkeypatch, write=True)
    refused = db.uow

    @asynccontextmanager
    async def up(**_: object) -> AsyncIterator[str]:
        yield "tx"

    attempts = iter([refused, up])
    db.uow = lambda **kw: next(attempts)(**kw)

    async def unit(tx: str) -> str:
        return tx

    assert await db.run(unit, write=True) == "tx"
    assert pool.acquire.await_count == 1


@pytest.mark.parametrize("refusal", [*_OUTAGES.values(), _FULL, OSError(111, "Connect call failed (10.0.0.7)")],
                         ids=[*_OUTAGES, "53300", "os"])
async def test_a_pool_that_cannot_open_its_first_connection_raises_connection_lost(refusal, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from app.core.db import pool as pool_mod
    from app.utils.error_class import classify_error

    monkeypatch.setattr(pool_mod.asyncpg, "create_pool", AsyncMock(side_effect=refusal))
    with pytest.raises(ConnectionLost) as raised:
        await pool_mod.create_pool("postgresql://x@h/db", max_size=2, statement_cache_size=0, application_name="t", reply_s=15)
    assert raised.value.__cause__ is refusal and classify_error(raised.value) == "unavailable"
    assert raised.value.retry_safe is (refusal is not _FULL)
    assert isinstance(raised.value, TooManyConnections) is (refusal is _FULL)


@pytest.mark.parametrize("refusal", [*_CONFIGURATION.values(), TimeoutError()], ids=[*_CONFIGURATION, "timeout"])
async def test_a_pool_refused_for_its_configuration_or_timing_out_raises_the_error_itself(refusal, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from app.core.db import pool as pool_mod

    monkeypatch.setattr(pool_mod.asyncpg, "create_pool", AsyncMock(side_effect=refusal))
    with pytest.raises(type(refusal)) as raised:
        await pool_mod.create_pool("postgresql://x@h/db", max_size=2, statement_cache_size=0, application_name="t", reply_s=15)
    assert raised.value is refusal


async def test_a_cached_statement_does_not_expire_on_a_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    """asyncpg would time each one with ``call_later``, which keeps the context, and so the memory, of the request that prepared it."""
    from unittest.mock import AsyncMock

    from app.core.db import pool as pool_mod

    driver = AsyncMock()
    monkeypatch.setattr(pool_mod.asyncpg, "create_pool", driver)
    await pool_mod.create_pool("postgresql://x@h/db", max_size=2, statement_cache_size=100, application_name="t", reply_s=1)
    assert driver.await_args.kwargs["max_cached_statement_lifetime"] == 0


def test_a_side_pool_refused_while_the_server_starts_is_retried_by_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from app.core.db import pool as pool_mod
    from app.core.db import uow as uow_mod

    side = _FakePool()
    driver = AsyncMock(side_effect=[_OUTAGES["57P03"], side])   # asyncpg is faked; the runtime's own create_pool maps the refusal
    monkeypatch.setattr(pool_mod.asyncpg, "create_pool", driver)
    monkeypatch.setattr(uow_mod.asyncio, "sleep", AsyncMock())
    db = KernelDB(DbConfig(service="indexing", dsn="postgresql://x@h/db"))
    db._pool = _FakePool()  # type: ignore[assignment]
    db._home_loop = asyncio.new_event_loop()

    @asynccontextmanager
    async def uow(**_: object) -> AsyncIterator[object]:
        yield await db._pool_here(jobs=False)      # where _open_org gets its pool, before _open

    db.uow = uow

    async def unit(pool: object) -> object:
        return pool

    loop = asyncio.new_event_loop()
    try:
        assert loop.run_until_complete(db.run(unit)) is side    # the first unit on this loop retried the pool's creation
        assert driver.await_count == 2
    finally:
        loop.close()
        db._home_loop.close()


# ---- statement time: the write-safety rules stay as they are -----------------------------------------------------------
@pytest.mark.parametrize("err", [_OUTAGES["57P01"], _OUTAGES["57P03"], _OUTAGES["08006"]], ids=["57P01", "57P03", "08006"])
def test_a_loss_after_a_statement_of_a_non_idempotent_unit_is_not_retry_safe(err) -> None:
    lost = _db().map_error(err, _tx(completed=1))
    assert isinstance(lost, ConnectionLost) and lost.retry_safe is False
    assert _db().map_error(err, _tx(commit_sent=True, idempotent=True)).retry_safe is False


@pytest.mark.parametrize("err", [_E.DiskFullError("x"), _E.OutOfMemoryError("x"), _E.ConfigurationLimitExceededError("x"), _FULL],
                         ids=["53100", "53200", "53400", "53300"])
def test_insufficient_resources_at_statement_time_is_not_connection_loss(err) -> None:
    assert _db().map_error(err, _tx()) is err


@pytest.mark.parametrize(("state", "lost"), [("25P03", True), (None, False), ("57P04", False), ("57P05", False), ("57014", False)])
def test_lost_states_the_connect_tests_do_not_reach(state, lost) -> None:
    from app.core.db.pool import lost_state

    assert lost_state(state) is lost


async def test_a_pool_timeout_is_unchanged() -> None:
    from app.core.db.errors import PoolTimeout

    assert isinstance(await _open_with(_refusing_pool(TimeoutError())), PoolTimeout)


def _on(closed: bool) -> Tx:
    tx = _tx()
    tx._con = SimpleNamespace(is_closed=lambda: closed)  # type: ignore[assignment]
    return tx


def test_a_driver_state_clash_is_a_lost_connection_by_its_message_alone_even_on_a_connection_not_yet_closed() -> None:
    """The protocol-state prefix alone: the pooler cut the connection mid-operation and asyncpg has not closed it yet."""
    for msg in ("cannot switch to state 11; another operation (2) is in progress", "not connected"):
        assert isinstance(_db().map_error(asyncpg.InternalClientError(msg), _on(closed=False)), ConnectionLost), msg


def test_any_driver_error_of_that_type_on_a_closed_connection_is_a_lost_connection() -> None:
    """The closed connection alone: a backend the server ended as a statement started, whatever the driver's message."""
    err = asyncpg.InternalClientError("unexpected message while the backend was ended")
    assert isinstance(_db().map_error(err, _on(closed=True)), ConnectionLost)


def test_a_codec_error_on_a_live_connection_still_passes_through() -> None:
    codec = asyncpg.InternalClientError("missing codec information for OID 1234")
    assert _db().map_error(codec, _on(closed=False)) is codec


def test_a_driver_error_on_a_connection_the_pool_already_took_back_is_a_lost_connection() -> None:
    """asyncpg's pool proxy of a dead connection it already released raises InterfaceError from is_closed(): that is a closed
    connection too, and the check must not replace the original error."""
    def released() -> bool:
        raise asyncpg.InterfaceError("cannot call Connection.is_closed(): connection has been released back to the pool")

    tx = _tx()
    tx._con = SimpleNamespace(is_closed=released)  # type: ignore[assignment]
    err = asyncpg.InternalClientError("unexpected message while the backend was ended")
    assert isinstance(_db().map_error(err, tx), ConnectionLost)


# ---- a process that serves reads only ------------------------------------------------------------------------
class _CountingPool:
    def __init__(self) -> None:
        self.acquired = 0

    async def acquire(self, timeout: float) -> None:
        self.acquired += 1
        raise PoolTimeoutProbe


class PoolTimeoutProbe(Exception):
    """Raised by ``_CountingPool.acquire``: the unit got as far as taking a connection."""


@pytest.mark.parametrize("scope", ["process", "block"])
async def test_a_write_unit_is_refused_before_it_takes_a_connection_and_a_read_unit_is_not(monkeypatch, scope: str) -> None:
    from app.core.db import WritesRefused, refuse_writes, uow
    from app.core.db.uow import reads_only

    monkeypatch.setattr(uow, "_writes_refused", threading.Event())
    db, pool = _db(), _CountingPool()
    db._pool, db._home_loop = pool, asyncio.get_running_loop()  # type: ignore[assignment]
    guard = reads_only() if scope == "block" else nullcontext()
    if scope == "process":
        refuse_writes()
    with guard, org_context.bind(org_context.OrgContext("o", "u", "user", "jwt", "r")):
        for open_unit in (lambda: db.uow(write=True), lambda: db.runtime_uow(write=True), lambda: db.uow(write=True, idempotent=True)):
            with pytest.raises(WritesRefused):
                async with open_unit():
                    pytest.fail("body must not run")
        assert pool.acquired == 0
        with pytest.raises(PoolTimeoutProbe):
            async with db.uow():
                pytest.fail("the probe pool hands out no connection")
        assert pool.acquired == 1


async def test_reads_only_ends_with_its_block() -> None:
    from app.core.db.uow import _reads_only, reads_only

    with reads_only():
        assert _reads_only.get()
    assert not _reads_only.get()


@pytest.mark.parametrize("unit", ["uow", "runtime_uow"])
async def test_a_refused_write_on_a_new_event_loop_opens_no_pool(monkeypatch, unit: str) -> None:
    from app.core.db import WritesRefused, uow
    from app.core.db.uow import reads_only

    db = _db()
    db._pool, db._home_loop = _CountingPool(), object()  # type: ignore[assignment]  # this loop is a side loop

    async def no_pool(**_: object) -> None:
        pytest.fail("a refused write must not resolve a pool")

    monkeypatch.setattr(db, "_pool_here", no_pool)
    monkeypatch.setattr(uow, "_writes_refused", threading.Event())
    with reads_only(), org_context.bind(org_context.OrgContext("o", "u", "user", "jwt", "r")), pytest.raises(WritesRefused):
        async with getattr(db, unit)(write=True):
            pytest.fail("body must not run")


async def test_an_allowed_write_runs_where_writes_are_refused_and_every_other_write_stays_refused(monkeypatch) -> None:
    from app.core.db import WritesRefused, allowed_write, refuse_writes, uow

    monkeypatch.setattr(uow, "_writes_refused", threading.Event())
    db, pool = _db(), _CountingPool()
    db._pool, db._home_loop = pool, asyncio.get_running_loop()  # type: ignore[assignment]
    refuse_writes()
    with org_context.bind(org_context.OrgContext("o", "u", "user", "jwt", "r")):
        with allowed_write("kg.demote_request"), pytest.raises(PoolTimeoutProbe):
            async with db.uow(write=True):
                pytest.fail("the probe pool hands out no connection")
        assert pool.acquired == 1                                      # the named write got as far as a connection
        for open_unit in (lambda: db.uow(write=True), lambda: db.runtime_uow(write=True), lambda: db.jobs_uow(write=True)):
            with pytest.raises(WritesRefused):                         # outside its block, every write is refused again
                async with open_unit():
                    pytest.fail("body must not run")
        assert pool.acquired == 1
    with pytest.raises(ValueError, match="not an allowed write"):
        with allowed_write("kg.records"):
            pytest.fail("an unnamed write is never allowed")


# ---- db.pool.sampled: the pool's size, read when a connection is handed out -----------------------------------------

async def test_the_pool_size_is_announced_when_a_connection_is_handed_out() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.core.db.config import TIMEOUT_CLASSES
    from tests.support.platform_event_capture import captured_events, facts

    pool = MagicMock(acquire=AsyncMock(side_effect=lambda **_k: MagicMock()), release=AsyncMock())
    pool.get_size.return_value, pool.get_idle_size.return_value, pool.get_max_size.return_value = 7, 2, 20

    async def open_once() -> None:
        try:
            async with _db()._open(pool, role="r", org_id="", request_id="q", klass=next(iter(TIMEOUT_CLASSES)), write=False):
                pass
        except Exception:  # a mocked connection may not open a unit; the pool was read before it
            pass

    await open_once()
    pool.get_size.assert_not_called()  # nobody listened: the pool is not asked

    with captured_events("db.pool.sampled") as events:
        await open_once()

    assert facts(events, "db.pool.sampled") == [{"service": _db().cfg.service, "pool_size": 7, "pool_idle": 2, "pool_max": 20}]


async def test_a_reserved_lane_read_takes_the_reserved_pool_and_no_other_read_does(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from app.core.db.uow import reserved_lane
    db = _db()
    main, reserved = object(), object()
    db._pool, db._reserved_pool, db._home_loop = main, reserved, asyncio.get_running_loop()  # type: ignore[assignment]
    used: list[object] = []

    @asynccontextmanager
    async def fake_open(pool: object, **_kw: object):  # noqa: ANN202
        used.append(pool)
        yield None
    monkeypatch.setattr(db, "_open", fake_open)
    async with db.runtime_uow():
        pass
    with reserved_lane():
        async with db.runtime_uow():
            pass
    async with db.runtime_uow():
        pass
    assert used == [main, reserved, main]


@pytest.mark.parametrize(("dsn", "database", "want"), [
    ("postgresql://u:p@bouncer:6432/pipeshub?sslmode=require", "pipeshub_signin", "postgresql://u:p@bouncer:6432/pipeshub_signin?sslmode=require"),
    ("postgresql://u:p@bouncer:6432/pipeshub", "", ""),
    ("host=bouncer dbname=pipeshub", "pipeshub_signin", ""),
])
def test_the_reserved_lane_reaches_the_named_database_as_the_same_login(monkeypatch: pytest.MonkeyPatch, dsn: str, database: str, want: str) -> None:
    monkeypatch.setenv("PG_CORE_URL", dsn)
    monkeypatch.setenv("PG_RESERVED_DATABASE", database)
    assert DbConfig.from_env("query").reserved_dsn == want


def test_a_process_pins_each_databases_profile_epoch_and_refuses_another() -> None:
    """A database opened after a profile switch, on any loop or thread, must not write at the new epoch: the process restarts."""
    assert pin_profile_epoch(("core", 1), 7) == 7
    assert pin_profile_epoch(("core", 1), 7) == 7
    with pytest.raises(ProfileEpochMismatch, match="moved from epoch 7 to 8 after this process started: restart it"):
        pin_profile_epoch(("core", 1), 8)
    assert pin_profile_epoch(("vectors", 1), 3) == 3          # another database has an epoch of its own
    with pytest.raises(ProfileEpochMismatch):
        pin_profile_epoch(("vectors", 1), 4)


@pytest.mark.parametrize(("may", "key", "statements"), [(True, ("pipeshub", 7722), 2), (False, ("pipeshub", None), 1)])
async def test_the_database_key_is_the_name_and_cluster_and_the_name_alone_where_the_cluster_is_not_readable(may, key, statements) -> None:
    # pg_control_system() taken away from the login must not fail the start: the statement that runs it is not sent
    from unittest.mock import AsyncMock
    tx = SimpleNamespace(fetchrow=AsyncMock(return_value={"name": "pipeshub", "may": may}), fetchval=AsyncMock(return_value=7722))
    assert await database_key(tx) == key
    assert tx.fetchrow.await_count + tx.fetchval.await_count == statements


def _login_on(name: str, cluster: int, *, may: bool) -> SimpleNamespace:
    """A transaction on database ``name`` of cluster ``cluster`` whose role may (or may not) read the cluster's identifier."""
    from unittest.mock import AsyncMock
    return SimpleNamespace(fetchrow=AsyncMock(return_value={"name": name, "may": may}), fetchval=AsyncMock(return_value=cluster))


@pytest.mark.parametrize("first_may", [True, False])
async def test_a_grant_or_revoke_between_two_starts_does_not_give_one_database_a_second_pin(first_may) -> None:
    # EXECUTE on pg_control_system() changes between two starts: the second start must still be held to the first one's epoch
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 7722, may=first_may)), 1) == 1
    with pytest.raises(ProfileEpochMismatch, match="moved from epoch 1 to 2"):
        pin_profile_epoch(await database_key(_login_on("pipeshub", 7722, may=not first_may)), 2)
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 7722, may=not first_may)), 1) == 1   # nothing moved: it starts


async def test_databases_of_one_name_on_two_known_clusters_keep_their_own_epochs() -> None:
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 1, may=True)), 2) == 2
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 2, may=True)), 5) == 5
    with pytest.raises(ProfileEpochMismatch):
        pin_profile_epoch(await database_key(_login_on("pipeshub", 2, may=True)), 6)


async def test_a_database_whose_cluster_is_unknown_is_held_to_every_pin_of_its_name() -> None:
    # it may be either database of that name: refused unless it matches both, never admitted on a guess
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 1, may=True)), 2) == 2
    assert pin_profile_epoch(await database_key(_login_on("pipeshub", 2, may=True)), 5) == 5
    for epoch in (2, 5):
        with pytest.raises(ProfileEpochMismatch):
            pin_profile_epoch(await database_key(_login_on("pipeshub", 3, may=False)), epoch)
    assert pin_profile_epoch(await database_key(_login_on("other", 3, may=False)), 9) == 9         # another name is another database
