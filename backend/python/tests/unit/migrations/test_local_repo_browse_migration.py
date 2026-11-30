"""The local repository browse migration's one-time wrapper: the flag, an org that failed, and the structure change. What it writes
is checked on every graph store in tests/integration/graph_db/test_local_repo_browse_real_backends.py and graph_db/postgres/."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.migrations.local_repo_browse_migration as migration
from app.migrations.local_repo_browse_migration import (
    MIGRATION_FLAG_KEY,
    _root_external_id,
    run_local_repo_browse_migration,
)

pytestmark = pytest.mark.asyncio
LOGGER = logging.getLogger("t")


@pytest.fixture
def world(monkeypatch) -> tuple:
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    config.set_config = AsyncMock()
    ran: list[str] = []

    async def migrate_org(_provider, org_id, _logger, **_kw) -> dict:
        ran.append(org_id)
        return {"groups": 1, "listed": 2}

    monkeypatch.setattr(migration, "migrate_org", migrate_org)
    monkeypatch.setattr(migration, "note_org_structure_change", AsyncMock(return_value=True))
    provider = MagicMock()
    provider.ensure_record_group_walk_index = AsyncMock()
    provider.drop_record_group_walk_index = AsyncMock()
    # the entity organisations (named entities extracted from content) are listed apart, as external, and are not tenants
    provider.get_all_orgs = AsyncMock(side_effect=lambda **kw: [{"_key": "entity-org"}] if kw.get("is_external") else [{"_key": "o1"}, {"_key": "o2"}])
    return provider, config, ran


@pytest.mark.parametrize(("external", "root"), [
    ("folder:c1:.-code-repository", "folder:c1"),
    ("folder:c1:sub/x-code-repository", "folder:c1"),
    ("folder:c1", None),
    ("gh:7-code-repository", None),
    ("folder::x-code-repository", None),
])
def test_only_the_ids_the_local_connector_writes_name_a_root_group(external, root) -> None:
    assert _root_external_id(external) == root


async def test_it_runs_each_org_once_and_sets_the_flag(world) -> None:
    provider, config, ran = world
    out = await run_local_repo_browse_migration(provider, config, LOGGER)
    assert out == {"success": True, "groups": 2, "listed": 4}
    assert sorted(ran) == ["o1", "o2"], "the entity organisations are not walked"
    assert not any(call.kwargs.get("is_external") for call in provider.get_all_orgs.await_args_list)
    assert config.set_config.await_args.args[0] == MIGRATION_FLAG_KEY
    assert config.set_config.await_args.args[1]["done"] is True


async def test_a_done_flag_skips_it(world) -> None:
    provider, config, ran = world
    config.get_config.return_value = {"done": True}
    assert await run_local_repo_browse_migration(provider, config, LOGGER) == {"success": True, "skipped": True}
    assert ran == []


async def test_an_org_that_failed_leaves_the_flag_unset_so_the_next_start_runs_it_again(world, monkeypatch) -> None:
    provider, config, _ran = world

    async def fails_for_o2(_provider, org_id, _logger, **_kw) -> dict:
        if org_id == "o2":
            raise RuntimeError("deadlock")
        return {"groups": 0, "listed": 0}

    monkeypatch.setattr(migration, "migrate_org", fails_for_o2)
    out = await run_local_repo_browse_migration(provider, config, LOGGER)
    assert out["success"] is False
    config.set_config.assert_not_awaited()


async def test_a_structure_change_that_was_not_recorded_leaves_the_flag_unset(world, monkeypatch) -> None:
    provider, config, _ran = world
    monkeypatch.setattr(migration, "note_org_structure_change", AsyncMock(return_value=False))
    assert (await run_local_repo_browse_migration(provider, config, LOGGER))["success"] is False
    config.set_config.assert_not_awaited()


class _Tx:
    async def __aenter__(self) -> "_Tx":
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False

    async def create_edges_if_absent(self, *_a: object) -> None:
        return None


def _store() -> MagicMock:
    store = MagicMock()
    store.transaction = lambda: _Tx()
    return store


def _provider(rows: list[dict], asked: list[int], cap: int) -> MagicMock:
    provider = MagicMock()
    provider.transaction_memory_cap = AsyncMock(return_value=cap)
    provider.transaction_timeout_seconds = AsyncMock(return_value=0.0)
    provider.deterministic_edge_key = lambda *_a: None

    async def page(*, limit: int, after_key: str | None = None, **_kw: object) -> list[dict]:
        asked.append(limit)
        start = 0 if after_key is None else int(after_key[1:]) + 1
        return rows[start:start + limit]

    provider.get_documents_paginated = page
    return provider


async def test_the_page_after_the_first_is_the_budget_over_the_measured_row(monkeypatch) -> None:
    """A page is never fixed: the first fetch measures a row, the budget decides the rest."""
    monkeypatch.setattr(migration, "DEFAULT_PAGE", 12)  # a first page smaller than the graph
    rows = [{"_key": f"r{i:04d}", "virtualRecordId": f"v{i}", "connectorId": "c"} for i in range(40)]
    ten_rows = 10 * migration.measured_row_bytes(rows[:12], copies=3)
    published: list = []

    async def publish(events: list) -> None:
        published.extend(events)

    # the store's cap is the tighter budget
    monkeypatch.setattr(migration, "process_memory_budget", lambda: 100 * ten_rows)
    asked: list[int] = []
    assert await migration._list_in_root_group(_store(), _provider(rows, asked, ten_rows), "org", {"_key": "repo"}, "root", None, publish) == 40
    assert len(published) == 40
    assert asked == [12, 10, 10, 10]
    # the process's share is the tighter one when the store's cap is larger, and the only one when the store reports none
    for cap in (100 * ten_rows, 0):
        monkeypatch.setattr(migration, "process_memory_budget", lambda: ten_rows)
        asked = []
        await migration._list_in_root_group(_store(), _provider(rows, asked, cap), "org", {"_key": "repo"}, "root", None, publish)
        assert asked == [12, 10, 10, 10], cap


async def test_with_no_readable_budget_the_fallback_page_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(migration, "process_memory_budget", lambda: 0)
    asked: list[int] = []
    await migration._list_in_root_group(_store(), _provider([], asked, 0), "org", {"_key": "repo"}, "root", None, None)
    assert asked == [migration.DEFAULT_PAGE]


class _TimedStore:
    """A store whose transactions take ``seconds_per_row`` of a fake clock per edge row written, and that cancels one that outlives
    ``timeout``; it records what each transaction wrote."""

    def __init__(self, seconds_per_row: float, timeout: float, *, reports_timeout: bool = True) -> None:
        self.clock_now, self.rate, self.timeout, self.reports_timeout = 0.0, seconds_per_row, timeout, reports_timeout
        self.transactions: list[int] = []  # rows of each committed transaction
        self.cancelled: list[int] = []     # rows of each one the store cancelled
        self.written: set[str] = set()
        self._open_rows = 0

    def clock(self) -> float:
        return self.clock_now

    def transaction(self) -> "_TimedStore":
        self._open_rows = 0
        self._elapsed = 0.0
        return self

    async def __aenter__(self) -> "_TimedStore":
        return self

    async def create_edges_if_absent(self, edges: list[dict], collection: str) -> None:
        self._elapsed += len(edges) * self.rate
        if collection == "belongsTo":
            self._open_rows = len(edges)
            self._pending = {e["from_id"] for e in edges}

    async def __aexit__(self, exc_type: object, *_a: object) -> bool:
        if exc_type is not None:
            return False
        self.clock_now += min(self._elapsed, self.timeout)
        if self._elapsed > self.timeout:
            self.cancelled.append(self._open_rows)
            raise RuntimeError("TransactionTimedOutClientConfiguration: the transaction has been terminated")
        self.transactions.append(self._open_rows)
        self.written |= self._pending
        return False


def _timed_provider(timeout: float) -> MagicMock:
    provider = MagicMock()
    provider.transaction_timeout_seconds = AsyncMock(return_value=timeout)
    provider.deterministic_edge_key = lambda *_a: None
    return provider


async def test_a_flat_repository_is_written_in_transactions_that_each_fit_the_stores_timeout() -> None:
    """150,000 top-level files, as written by a repository that is one flat directory: one transaction used to outlive Neo4j's
    120 s and roll back for ever. Each transaction is now sized from the time per row of the one before it."""
    rows = [{"_key": f"r{i:06d}", "virtualRecordId": f"v{i}", "connectorId": "c"} for i in range(150_000)]
    store = _TimedStore(seconds_per_row=0.002, timeout=120.0)  # 0.004 s a row once both edges are written: 600 s of work in all
    published: list = []

    async def publish(events: list) -> None:
        published.extend(events)

    await migration._write_chunked(store, _timed_provider(120.0), "org", rows, "root", publish, clock=store.clock)

    assert not store.cancelled, "no transaction may reach the store's timeout"
    assert store.written == {r["_key"] for r in rows} and sum(store.transactions) == 150_000
    assert len(published) == 150_000
    assert store.transactions[0] == migration.PROBE_ROWS  # the probe measures; the rest are derived from it
    # chunks grow past the probe: 4x the one before, up to the timeout's share (30 s at 0.004 s a row is 7500 rows)
    assert store.transactions[1:4] == [400, 1600, 6400] and max(store.transactions) == 7500
    assert len(store.transactions) < 40  # not a hundred-row crawl: 150,000 rows in 25 transactions or so
    assert max(store.transactions) * 0.004 <= 120.0 * 0.25 + 1e-6  # each stays within its share of the timeout


async def test_a_store_that_does_not_report_its_timeout_still_progresses_by_halving_on_a_timeout() -> None:
    rows = [{"_key": f"r{i:05d}", "virtualRecordId": f"v{i}", "connectorId": "c"} for i in range(20_000)]
    store = _TimedStore(seconds_per_row=0.01, timeout=30.0)  # 1500 rows fit (two edges a row)
    await migration._write_chunked(store, _timed_provider(0.0), "org", rows, "root", lambda events: _noop(), clock=store.clock)
    assert store.written == {r["_key"] for r in rows}
    assert store.cancelled and all(n > 1500 for n in store.cancelled) and max(store.transactions) <= 1500
    assert store.cancelled == sorted(store.cancelled, reverse=True)  # halved each time it was cancelled


async def test_a_row_the_store_will_not_write_in_time_fails_the_step_instead_of_looping() -> None:
    rows = [{"_key": "r0", "virtualRecordId": "v0", "connectorId": "c"}]
    store = _TimedStore(seconds_per_row=10.0, timeout=1.0)
    with pytest.raises(RuntimeError, match="TimedOut"):
        await migration._write_chunked(store, _timed_provider(0.0), "org", rows, "root", None, clock=store.clock)


async def test_an_error_that_is_not_a_timeout_is_not_retried_smaller() -> None:
    class Broken(_TimedStore):
        async def __aexit__(self, exc_type: object, *_a: object) -> bool:
            raise ValueError("deadlock")

    store = Broken(0.0, 1.0)
    with pytest.raises(ValueError, match="deadlock"):
        await migration._write_chunked(store, _timed_provider(0.0), "org", [{"_key": "a"}], "root", None, clock=store.clock)


def test_a_store_that_needs_a_key_gets_the_same_one_on_every_edge_it_writes() -> None:
    provider = MagicMock()
    provider.deterministic_edge_key = lambda f, t, kind: f"k:{kind}:{f}>{t}"
    row = {"_key": "r1"}
    member = migration._edges_of(provider, [row], "g1", member=True)[0]
    child = migration._edges_of(provider, [row], "g1", member=False)[0]
    assert member["_key"] == "k:belongsTo:records/r1>recordGroups/g1"
    assert child["_key"] == "k:PARENT_CHILD:recordGroups/g1>records/r1"
    again = migration._edges_of(provider, [row], "g1", member=True)[0]
    assert again["_key"] == member["_key"]  # two writers derive the same key, so the second insert collides on it
    plain = MagicMock()
    plain.deterministic_edge_key = lambda *_a: None
    assert "_key" not in migration._edges_of(plain, [row], "g1", member=True)[0]


async def _noop() -> None:
    return None


async def test_a_refresh_the_broker_rejects_fails_the_step_so_that_the_chunk_is_sent_again() -> None:
    """``publish_events`` answers a rejected message with False and raises nothing; the group is flagged and the migration marked done only when
    every refresh was accepted."""
    rows = [{"_key": f"r{i}", "virtualRecordId": f"v{i}", "connectorId": "c"} for i in range(3)]

    async def rejects_one(events: list) -> list[bool]:
        return [True, False, True][: len(events)]

    async def accepts(events: list) -> list[bool]:
        return [True] * len(events)

    with pytest.raises(RuntimeError, match="rejected 1 of 3"):
        await migration._write_chunked(_store(), _provider(rows, [], 0), "org", rows, "root", rejects_one)
    await migration._write_chunked(_store(), _provider(rows, [], 0), "org", rows, "root", accepts)


def test_the_refresh_is_the_event_a_sync_publishes_for_a_moved_record() -> None:
    [event] = migration._membership_events("org", [{"_key": "r1", "virtualRecordId": "v1", "connectorId": "c"}])
    assert event["payload"] == {"virtualRecordId": "v1", "orgId": "org", "connectorId": "c"}


async def test_the_walk_index_is_built_at_the_start_and_dropped_when_the_migration_is_done(world) -> None:
    provider, config, _ran = world
    calls: list[str] = []
    provider.ensure_record_group_walk_index = AsyncMock(side_effect=lambda: calls.append("ensure"))
    provider.drop_record_group_walk_index = AsyncMock(side_effect=lambda: calls.append("drop"))
    config.set_config.side_effect = lambda *a, **k: calls.append("flag")
    assert (await run_local_repo_browse_migration(provider, config, LOGGER))["success"] is True
    assert calls == ["ensure", "flag", "drop"]


async def test_a_run_that_stops_midway_keeps_the_index_and_the_next_run_builds_nothing_twice_and_drops_it(world, monkeypatch) -> None:
    provider, config, ran = world
    ensured: list[int] = []
    provider.ensure_record_group_walk_index = AsyncMock(side_effect=lambda: ensured.append(1))
    real = migration.migrate_org

    async def crash(_p, org_id, _l, **_kw) -> dict:
        raise RuntimeError("crash")

    monkeypatch.setattr(migration, "migrate_org", crash)
    assert (await run_local_repo_browse_migration(provider, config, LOGGER))["success"] is False
    provider.drop_record_group_walk_index.assert_not_awaited()      # the walk's own index stays for the restart
    config.set_config.assert_not_awaited()
    monkeypatch.setattr(migration, "migrate_org", real)
    assert (await run_local_repo_browse_migration(provider, config, LOGGER))["success"] is True
    assert len(ensured) == 2                                       # the store builds it only where absent
    provider.drop_record_group_walk_index.assert_awaited_once()


async def test_a_crash_between_the_flag_and_the_drop_is_cleaned_up_by_the_next_start(world) -> None:
    provider, config, _ran = world
    config.get_config = AsyncMock(return_value={"done": True})
    assert await run_local_repo_browse_migration(provider, config, LOGGER) == {"success": True, "skipped": True}
    provider.drop_record_group_walk_index.assert_awaited_once()
    provider.ensure_record_group_walk_index.assert_not_awaited()


async def test_a_failure_is_logged_without_the_drivers_text(world) -> None:
    provider, config, _ran = world
    provider.ensure_record_group_walk_index = AsyncMock(side_effect=RuntimeError("password=hunter2 at bolt://db"))
    logger = MagicMock()
    out = await run_local_repo_browse_migration(provider, config, logger)
    assert out["success"] is False and "hunter2" not in str(out)
    assert "hunter2" not in str(logger.method_calls)
