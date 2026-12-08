"""Helpers for the graph tests: a provider bound to one org."""
from __future__ import annotations

import re
import secrets
from collections import Counter
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import asyncpg

import app.core.db.uow as uow
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres import kh_listing
from app.services.graph_db.postgres.kg import read as kg_read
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


def new_org() -> str:
    return secrets.token_hex(12)


class OrgBound:
    """Every async call of the provider runs in the ambient org, as a request would (a fixture's context does not reach the test)."""

    def __init__(self, provider: Any, org: str, user: str | None = None) -> None:  # noqa: ANN401
        self._p, self.org, self._user = provider, org, user

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._p, name)
        if not callable(attr):
            return attr

        async def call(*a: Any, **k: Any) -> Any:  # noqa: ANN401
            with bind(OrgContext(self.org, self._user, "job", "job:test", "t")):
                return await attr(*a, **k)
        return call


class StandInProvider(PostgresGraphProvider):
    pass
