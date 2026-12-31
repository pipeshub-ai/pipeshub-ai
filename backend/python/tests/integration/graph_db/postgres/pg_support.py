"""Helpers for the graph tests: a provider bound to one org."""
from __future__ import annotations

import inspect
import os
import re
import secrets
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg

import app.core.db.uow as uow
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres import kh_listing, record_status
from app.services.graph_db.postgres.kg import backfill as bf
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

_TAG = re.compile(r"pipeshub:([\w.]+)")


@contextmanager
def statements(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter]:
    """The statements the code under test sends, by their ``pipeshub:`` tag."""
    seen: Counter = Counter()
    real = uow.Tx._run
    on = [True]

    async def run(self: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
        if on[0]:
            m = _TAG.search(sql or "")
            seen[m.group(1) if m else "?"] += 1
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", run)
    try:
        yield seen
    finally:
        on[0] = False


@contextmanager
def round_trips(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter]:
    """Every round trip the code under test makes to the server, the unit's BEGIN, COMMIT and savepoint control included: by ``pipeshub:`` tag, else by the
    statement's first word (``BEGIN``, ``COMMIT``, ``ROLLBACK``, ...)."""
    seen: Counter = Counter()
    on = [True]
    for name in ("execute", "fetch", "fetchrow", "fetchval", "executemany"):
        real = getattr(asyncpg.Connection, name)

        async def run(self: Any, sql: str, *args: Any, _real: Any = real, **kw: Any) -> Any:  # noqa: ANN401
            if on[0]:
                m = _TAG.search(sql or "")
                seen[m.group(1) if m else (sql or "?").split(None, 1)[0].upper()] += 1
            return await _real(self, sql, *args, **kw)
        monkeypatch.setattr(asyncpg.Connection, name, run)
    try:
        yield seen
    finally:
        on[0] = False


def window_classes(monkeypatch: pytest.MonkeyPatch) -> Counter:
    """How the flat listing decided its windows: ``windows`` asked of the classes (``kh_listing.WindowClasses``), and ``walked`` ids of those windows the kg check
    (``read.decide``) was asked about while a window was being decided (the rows the classes left to it)."""
    seen: Counter = Counter()
    inside: list[bool] = []
    real_admit, real_decide = kh_listing.WindowClasses.admit, kg_read.decide

    async def admit(self: Any, rows: list) -> set:  # noqa: ANN401
        seen["windows"] += 1
        inside.append(True)
        try:
            return await real_admit(self, rows)
        finally:
            inside.pop()

    async def decide(tx: Any, org: str, ids: list, access: dict) -> Any:  # noqa: ANN401
        if inside:
            seen["walked"] += len(ids)
        return await real_decide(tx, org, ids, access)
    monkeypatch.setattr(kh_listing.WindowClasses, "admit", admit)
    monkeypatch.setattr(kg_read, "decide", decide)
    return seen


def slow_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every statement of a count of every row takes a minute: only the time it is given ends it (``kh_listing.ends_in``; a second when the exact total is asked for)."""
    real = kh_listing.KhListingMixin._kh_counted

    async def slow(self: Any, _sql: str, _p: kgl.Params, transaction: str | None, **kw: Any) -> list:  # noqa: ANN401
        return await real(self, "/* pipeshub:test.slow_count */ SELECT 1 FROM pg_sleep(60)", kgl.Params([]), transaction, **kw)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_counted", slow)
    monkeypatch.setattr(kh_listing, "EXACT_S", 1)


def slow_but(monkeypatch: pytest.MonkeyPatch, spared: Counter) -> Counter:
    """From here on every read of a kg or graph table takes a minute, but for as many of each tag as ``spared`` has (:func:`statements`). The slow ones, by tag."""
    real, left, slow = uow.Tx._run, Counter(spared), Counter()

    async def run(self: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
        m = _TAG.search(sql or "")
        tag = m.group(1) if m else "?"
        left[tag] -= 1
        if left[tag] < 0 and not internal and re.search(r"\b(?:FROM|JOIN) (?:kg|graph)\.", sql):
            slow[tag] += 1
            sql, args = "/* pipeshub:test.slow_read */ SELECT 1 FROM pg_sleep(60)", ()
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", run)
    return slow


def new_org() -> str:
    return secrets.token_hex(12)


class OrgBound:
    """Every async call of the provider runs in the ambient org, as a request would (a fixture's context does not reach the test). A plain method answers plainly: a caller
    does not await it, and would read a coroutine as yes, or, of ``opens_explicit_transaction``, as no real transaction."""

    def __init__(self, provider: Any, org: str, user: str | None = None) -> None:  # noqa: ANN401
        self._p, self.org, self._user = provider, org, user

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._p, name)
        if not inspect.iscoroutinefunction(attr):
            return attr

        async def call(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            with bind(OrgContext(self.org, self._user, "job", "job:test", "t")):
                return await attr(*a, **k)
        return call


class StandInProvider(PostgresGraphProvider):
    pass


def exact_totals(monkeypatch, *, on: bool = True) -> None:
    """The Labs flag ENABLE_KH_EXACT_TOTALS as every listing page reads it. Off, as it ships, unless a test calls this."""
    async def flag(_config: object) -> bool:
        return on
    monkeypatch.setattr(kh_listing, "is_kh_exact_totals_enabled", flag)


KG_TABLES = ("kg.records", "kg.links", "kg.node_keys")


def run_kg_analyze() -> None:
    """The maintenance worker's analyze job (``python -m db.maintain analyze``) as it runs in a deployment: the migrate login as the owner role, the jobs login for the
    requests. With no interval between two ANALYZEs, so every run of the test is served (the worker waits 10 minutes)."""
    need = ("PG_TEST_MIGRATE_URL", "PG_TEST_JOBS_URL")
    assert all(os.environ.get(k) for k in need), f"set {need} (scripts/prepare_pg_test_db.sh prints them)"
    env = {**os.environ, "PG_MIGRATE_URL": os.environ["PG_TEST_MIGRATE_URL"], "PG_JOBS_URL": os.environ["PG_TEST_JOBS_URL"], "PG_KG_ANALYZE_EVERY_S": "0"}
    ran = subprocess.run([os.environ.get("PG_TEST_MAINTAIN_PYTHON") or sys.executable, "-m", "db.maintain", "analyze"], cwd=Path(__file__).parents[5],
                         env=env, capture_output=True, text=True, timeout=300, check=False)
    assert ran.returncode == 0, ran.stdout + ran.stderr


async def read_statuses(db: Any, org: str) -> None:  # noqa: ANN401
    """The indexing statuses of the records of ``org`` are all in graph.record_status, as once the worker has read those of before the table: until then the listing asks the documents."""
    while await record_status.run(db, org):
        pass


async def copy_kg_of_org(db: Any, org: str) -> None:  # noqa: ANN401
    """What the bootstrap does first for each connector of ``org``: the log drained, the principals and every connector copied into kg (its ``backfill_cursor`` is ``done``). No stamps,
    no verify, no promotion. Without it a connector that holds nodes is listed as "still being prepared" (``kh_listing.head``). A world with a value the projection refuses is left
    uncopied (the bootstrap's flip does the same)."""
    async def apps(tx: Any) -> list[str]:  # noqa: ANN401
        return [r["id"] for r in await tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' ORDER BY id", org)]
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        ids = await db.run(apps)
    try:
        await drain_org(db, org)
        await bf.backfill_scope(db, org, None)
        for a in ids:
            await bf.backfill_scope(db, org, a)
    except asyncpg.exceptions.InvalidParameterValueError:
        pass
