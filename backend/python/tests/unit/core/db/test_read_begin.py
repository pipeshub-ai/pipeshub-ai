"""The read unit's one-round-trip BEGIN + prologue (uow.read_begin_sql)."""

import asyncio

import pytest

from app.core.db import ConnectionLost, DbConfig, KernelDB
from app.core.db.uow import _prologue_args, read_begin_sql
from app.core.org_context import for_org
from app.services.graph_db import attr_rev


def _args(**over: object) -> list[str]:
    kw = {"role": "pipeshub_query", "org_id": "a" * 24, "request_id": "req-1:x.y", "statement_ms": 5000, "lock_ms": 1000, "work_kb": None,
          "custom_plan": False, "generic_plan": False} | over
    return _prologue_args(kw.pop("role"), kw.pop("org_id"), kw.pop("request_id"), kw.pop("statement_ms"), kw.pop("lock_ms"),
                          kw.pop("work_kb"), **kw)


def test_inlines_every_prologue_setting_read_only() -> None:
    sql = read_begin_sql("read_committed", _args(custom_plan=True, work_kb=8192))
    assert sql is not None
    assert sql.startswith("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY; ")
    assert "1 / (current_setting('role') = 'none')::int" in sql          # the leak check comes before the role switch
    assert sql.index("current_setting('role') = 'none'") < sql.index("set_config('role'")
    for part in ("set_config('app.org_id', 'aaaaaaaaaaaaaaaaaaaaaaaa', true)", "set_config('role', 'pipeshub_query', true)",
                 "set_config('app.request_id', 'req-1:x.y', true)", "set_config('statement_timeout', '5000ms', true)",
                 "set_config('lock_timeout', '1000ms', true)", "set_config('plan_cache_mode', 'force_custom_plan', true)",
                 "set_config('jit', 'off', true)", "set_config('work_mem', '8192kB', true)"):
        assert part in sql


@pytest.mark.parametrize(("switch", "value"), [(False, "off"), (True, "on")])
def test_the_inlined_read_prologue_carries_the_attr_rev_release_switch(monkeypatch: pytest.MonkeyPatch, switch: bool, value: str) -> None:
    # Start-up checks the switch inside a read unit; a read prologue without it reads as a stale setting once the switch is on.
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", switch)
    for work_kb in (None, 8192):
        sql = read_begin_sql("read_committed", _args(work_kb=work_kb))
        assert sql is not None and f"set_config('pipeshub.attr_rev_write', '{value}', true)" in sql


def test_no_work_mem_and_other_isolations() -> None:
    sql = read_begin_sql("repeatable_read", _args())
    assert sql is not None and "work_mem" not in sql and "REPEATABLE READ READ ONLY" in sql
    assert "SERIALIZABLE READ ONLY" in (read_begin_sql("serializable", _args()) or "")
    assert "set_config('app.org_id', '', true)" in (read_begin_sql("read_committed", _args(org_id="")) or "")   # runtime units


def test_a_value_that_cannot_be_inlined_takes_the_parameterised_path() -> None:
    for bad in ("x'; SELECT 1; --", "a b", "a\\b", "x" * 129, "ü"):
        assert read_begin_sql("read_committed", _args(request_id=bad)) is None
        assert read_begin_sql("read_committed", _args(org_id=bad)) is None


def test_planner_settings_are_inlined_last_and_checked_like_the_rest() -> None:
    sql = read_begin_sql("read_committed", _args(), {"enable_sort": "off", "plan_cache_mode": "force_generic_plan"})
    assert sql is not None and sql.endswith("set_config('enable_sort', 'off', true), set_config('plan_cache_mode', 'force_generic_plan', true)")
    assert read_begin_sql("read_committed", _args(), {"enable_sort": "off'"}) is None


class _Con:
    """A connection whose COMMIT waits for ``answer``; ``log`` is what reached the server and the pool, in order."""

    def __init__(self, commit_error: Exception | None = None) -> None:
        self.log, self.answer, self.commit_error, self.closed = [], asyncio.Event(), commit_error, False

    def transaction(self, **_: object) -> object:
        return object()

    def is_closed(self) -> bool:
        return self.closed

    def terminate(self) -> None:
        self.closed = True
        self.log.append("terminate")

    async def execute(self, sql: str) -> None:
        self.log.append(sql.split()[0].rstrip(";"))
        if sql == "COMMIT":
            await self.answer.wait()
            if self.commit_error:
                raise self.commit_error


class _Pool:
    def __init__(self, con: _Con) -> None:
        self.con = con

    async def acquire(self, **_: object) -> _Con:
        return self.con

    async def release(self, con: _Con) -> None:
        con.log.append("release")


def _db(con: _Con) -> KernelDB:
    db = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db"))
    db._pool, db._home_loop = _Pool(con), asyncio.get_running_loop()  # type: ignore[assignment]
    return db


@pytest.mark.asyncio
async def test_a_finished_read_does_not_wait_for_its_commit_and_keeps_its_connection_until_then() -> None:
    con = _Con()
    db = _db(con)
    with for_org("a" * 24, job="t"):
        async with asyncio.timeout(5), db.uow():
            pass
    await asyncio.sleep(0)
    assert con.log == ["BEGIN", "COMMIT"]                # not given to another unit inside this one's transaction
    con.answer.set()
    await asyncio.gather(*db._ending)
    assert con.log == ["BEGIN", "COMMIT", "release"]


@pytest.mark.asyncio
async def test_a_read_whose_commit_fails_drops_its_connection() -> None:
    con = _Con(OSError("gone"))
    db = _db(con)
    with for_org("a" * 24, job="t"):
        async with db.uow():
            pass
    con.answer.set()
    await asyncio.gather(*db._ending)
    assert con.log == ["BEGIN", "COMMIT", "terminate", "release"]


@pytest.mark.asyncio
async def test_a_serializable_read_waits_for_its_commit_and_reports_its_failure() -> None:
    con = _Con(OSError("gone"))
    con.answer.set()
    with for_org("a" * 24, job="t"), pytest.raises(Exception) as err:
        async with _db(con).uow(isolation="serializable"):
            pass
    assert "COMMIT was sent" in str(err.value) or isinstance(err.value, ConnectionLost)
