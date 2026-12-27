"""PgQueue.sweep_durable: durable groups nobody reads are dropped with their deliveries; the touch refreshes every group."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest

from app.services.messaging.postgres import queue as q
from app.services.messaging.postgres.queue import PgQueue

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Tx:
    def __init__(self, db: _Db) -> None:
        self.db = db

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.db.calls.append((sql, args))
        return self.db.stale

    async def execute(self, sql: str, *args: Any) -> str:  # noqa: ANN401
        self.db.calls.append((sql, args))
        return next(self.db.results)


class _Db:
    def __init__(self, stale: list[dict[str, Any]], results: list[str]) -> None:
        self.stale = stale
        self.results: Iterator[str] = iter(results)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.writes: list[bool] = []

    @asynccontextmanager
    async def _uow(self, write: bool = False):  # noqa: ANN202
        self.writes.append(write)
        yield _Tx(self)

    def runtime_uow(self, write: bool = False):  # noqa: ANN202
        return self._uow(write)


class _Rt:
    def __init__(self, db: _Db) -> None:
        self._db = db

    async def db(self) -> _Db:
        return self._db


def _queue(stale: list[tuple[str, str]], results: list[str]) -> tuple[PgQueue, _Db]:
    db = _Db([{"topic": t, "group_id": g} for t, g in stale], results)
    return PgQueue(_Rt(db)), db  # type: ignore[arg-type]


def test_stale_query_takes_durable_groups_with_nothing_claimed() -> None:
    sql = q._STALE_DURABLE
    assert "NOT g.ephemeral" in sql and "seen_at < now()" in sql
    assert "status = 'claimed'" in sql and "locked_until >" in sql


def test_touch_refreshes_durable_groups_too() -> None:
    assert "ephemeral" not in q._TOUCH


@pytest.mark.asyncio
async def test_dry_run_returns_candidates_and_writes_nothing() -> None:
    queue, db = _queue([("record-events", "old-pool")], [])
    assert await queue.sweep_durable(1209600.0, dry_run=True) == [("record-events", "old-pool")]
    assert db.writes == [False]
    assert [c[0] for c in db.calls] == [q._STALE_DURABLE]
    assert db.calls[0][1] == (1209600.0, 100)


@pytest.mark.asyncio
async def test_drops_deliveries_in_batches_then_the_group() -> None:
    queue, db = _queue([("record-events", "old-pool")], [f"DELETE {PgQueue.SWEEP_BATCH}", "DELETE 3", "DELETE 1", "DELETE 0"])
    assert await queue.sweep_durable(60.0, dry_run=False) == [("record-events", "old-pool")]
    statements = [c[0] for c in db.calls]
    assert statements == [q._STALE_DURABLE, q._DROP_STALE_DELIVERIES, q._DROP_STALE_DELIVERIES, q._DROP_STALE_GROUP,
                          q._DROP_GROUP_DELIVERIES]
    assert db.calls[1][1] == ("old-pool", "record-events", 60.0, PgQueue.SWEEP_BATCH)
    assert db.calls[3][1] == ("old-pool", "record-events", 60.0)


@pytest.mark.asyncio
async def test_a_group_read_again_meanwhile_is_kept() -> None:
    queue, db = _queue([("record-events", "back-again")], ["DELETE 0", "DELETE 0"])
    assert await queue.sweep_durable(60.0, dry_run=False) == []
    assert [c[0] for c in db.calls][-1] == q._DROP_STALE_GROUP


@pytest.mark.asyncio
async def test_a_group_with_more_deliveries_than_one_call_waits_for_the_next(monkeypatch) -> None:
    monkeypatch.setattr(PgQueue, "SWEEP_MAX_BATCHES", 2)
    full = f"DELETE {PgQueue.SWEEP_BATCH}"
    queue, db = _queue([("record-events", "big")], [full, full])
    assert await queue.sweep_durable(60.0, dry_run=False) == []
    assert q._DROP_STALE_GROUP not in [c[0] for c in db.calls]
