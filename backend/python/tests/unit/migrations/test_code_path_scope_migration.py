"""The code path scope backfill costs the work, not the number of organisations.

A fake store counts the reads of the code files: with many orgs and nothing pending, the first start reads them once (not once per org), marks
every real org, and a second start reads none. External organisations (accounts and entities of an org) are not walked or marked.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.migrations import code_path_scope_migration as migration

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import ScopeCursor

LOG = logging.getLogger("test-code-path-scope")


class FakeStore:
    """Code files per org (``pending[org]`` rows lack their scope), orgs (real and external) and the sync points."""

    def __init__(self, orgs: int, external: int, pending: dict[str, int] | None = None) -> None:
        self.real = [f"org{i}" for i in range(orgs)]
        self.external = [f"ext{i}" for i in range(external)]
        self.pending = dict(pending or {})
        self.points: dict[str, dict] = {}
        self.file_reads = 0          # every query that reads the code files
        self.listed_external = 0
        self.total = sum(self.pending.values())
        self.examined = 0
        self.calls_with_cursor = 0

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        if is_external:
            self.listed_external += 1
        return [{"_key": o} for o in (self.external if is_external else self.real)]

    async def get_sync_point(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        return self.points.get(key)

    async def upsert_sync_point(self, key: str, data: dict, collection: str) -> None:
        self.points[key] = data

    def _orgs(self, org_id: str | None) -> list[str]:
        return list(self.pending) if org_id is None else [org_id]

    async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        self.file_reads += 1
        self.calls_with_cursor += cursor is not None
        if cursor is not None and not cursor.exhausted:
            # A keyed page: it examines only rows past the cursor (``walked``), once each.
            page = min(limit, self.total - getattr(cursor, "walked", 0))
            if page <= 0:
                cursor.exhausted = True
                return 0
            self.examined += page
            cursor.walked = getattr(cursor, "walked", 0) + page
            return self._fill(limit)
        return self._fill(limit)

    def _fill(self, limit: int) -> int:
        done = 0
        for org in list(self.pending):
            take = min(self.pending.get(org, 0), limit - done)
            if take:
                self.pending[org] -= take
                done += take
        return done

    async def code_path_scope_pending(self, *, org_id: str | None = None) -> bool:
        self.file_reads += 1
        return any(self.pending.get(o, 0) for o in self._orgs(org_id))


@pytest.mark.parametrize("orgs", [5, 200])
async def test_nothing_pending_reads_the_code_files_once_whatever_the_org_count(orgs: int) -> None:
    store = FakeStore(orgs, external=orgs)
    assert await migration.run_code_path_scope_backfill(store, LOG) == 0
    assert store.file_reads <= 2, store.file_reads                      # one global pass, never one per org
    assert set(store.points) == {migration.marker_key(o) for o in store.real}      # every real org marked; no external org


async def test_a_second_start_reads_nothing() -> None:
    store = FakeStore(50, external=3)
    await migration.run_code_path_scope_backfill(store, LOG)
    store.file_reads = 0
    assert await migration.run_code_path_scope_backfill(store, LOG) == 0
    assert store.file_reads == 0


async def test_rows_pending_in_several_orgs_are_all_filled_and_the_orgs_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "_BATCH", 4)
    store = FakeStore(10, external=2, pending={"org1": 7, "org4": 3, "org9": 10})
    assert await migration.run_code_path_scope_backfill(store, LOG) == 20
    assert not any(store.pending.values())
    assert len(store.points) == 10
    store.file_reads = 0
    await migration.run_code_path_scope_backfill(store, LOG)
    assert store.file_reads == 0


async def test_an_org_the_global_pass_cannot_finish_stays_unmarked_and_the_others_are_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration, "_IDLE_PASSES", 3)
    store = FakeStore(4, external=0)
    real = store.code_path_scope_pending

    async def stuck(*, org_id: str | None = None) -> bool:
        return True if org_id in (None, "org2") else await real(org_id=org_id)
    monkeypatch.setattr(store, "code_path_scope_pending", stuck)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert set(store.points) == {migration.marker_key(o) for o in ("org0", "org1", "org3")}


async def test_many_pending_rows_are_walked_by_key_pages_each_row_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """10k pending rows over a few orgs: every batch carries the cursor and the rows examined are the rows there are (not rows x batches)."""
    monkeypatch.setattr(migration, "_BATCH", 500)
    store = FakeStore(8, external=0, pending={f"org{i}": 1250 for i in range(8)})
    assert await migration.run_code_path_scope_backfill(store, LOG) == 10_000
    assert store.examined == 10_000, store.examined
    assert store.calls_with_cursor == 10_000 // 500 + 1          # the pages, and the call that finds the walk done
    assert store.file_reads <= 10_000 // 500 + 3
