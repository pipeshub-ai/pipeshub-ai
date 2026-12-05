"""The code path scope backfill costs the work, not the number of organisations.

A fake store counts the reads of the code files: with many orgs and nothing pending, the first start reads them once (not once per org), marks
every real org, and a second start reads none. External organisations (accounts and entities of an org) are not walked or marked.
"""
from __future__ import annotations

import logging
from pathlib import Path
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
        self.global_calls = 0          # calls with no org: a walk of the whole store
        self.walk_calls = 0

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        if is_external:
            self.listed_external += 1
        return [{"_key": o} for o in (self.external if is_external else self.real)]

    async def get_sync_point(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        return self.points.get(key)

    async def upsert_sync_point(self, key: str, data: dict, collection: str) -> None:
        self.points[key] = data

    async def remove_sync_point(self, key: str, collection: str, transaction: str | None = None) -> None:
        self.points.pop(key, None)

    def _orgs(self, org_id: str | None) -> list[str]:
        return list(self.pending) if org_id is None else [org_id]

    async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        self.file_reads += 1
        self.global_calls += org_id is None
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
        self.global_calls += org_id is None
        return any(self.pending.get(o, 0) for o in self._orgs(org_id))


def marked(store: FakeStore) -> set[str]:
    return {k for k, v in store.points.items() if v.get("done") is True and k != migration.settled_key()}


@pytest.mark.parametrize("orgs", [5, 200])
async def test_nothing_pending_reads_the_code_files_once_whatever_the_org_count(orgs: int) -> None:
    store = FakeStore(orgs, external=orgs)
    assert await migration.run_code_path_scope_backfill(store, LOG) == 0
    assert store.file_reads <= 2, store.file_reads                      # one global pass, never one per org
    assert marked(store) == {migration.marker_key(o) for o in store.real}      # every real org marked; no external org
    assert migration.settled_key() in store.points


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
    assert len(marked(store)) == 10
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
    assert marked(store) == {migration.marker_key(o) for o in ("org0", "org1", "org3")}
    assert migration.skipped_key("org2") in store.points and migration.settled_key() not in store.points
    store.file_reads = 0
    await migration.run_code_path_scope_backfill(store, LOG)
    assert store.file_reads == 0          # the org with a row nothing can fill is not walked again at every start


async def test_many_pending_rows_are_walked_by_key_pages_each_row_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """10k pending rows over a few orgs: every batch carries the cursor and the rows examined are the rows there are (not rows x batches)."""
    monkeypatch.setattr(migration, "_BATCH", 500)
    store = FakeStore(8, external=0, pending={f"org{i}": 1250 for i in range(8)})
    assert await migration.run_code_path_scope_backfill(store, LOG) == 10_000
    assert store.examined == 10_000, store.examined
    assert store.calls_with_cursor == 10_000 // 500 + 1          # the pages, and the call that finds the walk done
    assert store.file_reads <= 10_000 // 500 + 3


async def test_a_new_org_is_marked_on_the_settled_marker_without_reading_the_code_files() -> None:
    store = FakeStore(3, external=0)
    await migration.run_code_path_scope_backfill(store, LOG)
    store.real.append("fresh")
    store.file_reads = 0
    await migration.run_code_path_scope_backfill(store, LOG)
    assert store.file_reads == 0
    assert migration.marker_key("fresh") in store.points


def test_the_store_wide_calls_are_org_optional_on_every_provider() -> None:
    """The global pass calls these with no org under a system context: in enforce mode only an ``org_optional`` method accepts that."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    for cls in (Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider):
        for name in ("backfill_code_path_scope", "code_path_scope_pending"):
            fn = getattr(cls, name)
            assert getattr(getattr(fn, "__wrapped__", fn), "_org_optional", False), f"{cls.__name__}.{name}"


async def test_the_global_pass_runs_in_enforce_mode_under_a_system_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """An instrumented store (as every provider is) refuses an org-less call in enforce mode unless the method is org_optional."""
    from app.core.org_context import instrument_org_methods, org_optional

    class Instrumented(FakeStore):
        @org_optional
        async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: object = None) -> int:
            return await super().backfill_code_path_scope(limit, org_id=org_id, cursor=cursor)

        @org_optional
        async def code_path_scope_pending(self, *, org_id: str | None = None) -> bool:
            return await super().code_path_scope_pending(org_id=org_id)
    instrument_org_methods(Instrumented)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    store = Instrumented(4, external=0, pending={"org1": 3})
    assert await migration.run_code_path_scope_backfill(store, LOG) == 3
    assert len(marked(store)) == 4


async def test_a_skipped_org_is_marked_when_a_later_pass_settles(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    store = FakeStore(3, external=0)
    real = store.code_path_scope_pending
    stuck = {"on": True}

    async def pending(*, org_id: str | None = None) -> bool:
        return True if stuck["on"] and org_id in (None, "org1") else await real(org_id=org_id)
    monkeypatch.setattr(store, "code_path_scope_pending", pending)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.skipped_key("org1") in store.points and migration.marker_key("org1") not in store.points
    # Still stuck: the next start reads nothing and says once how many are skipped.
    store.file_reads = 0
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        await migration.run_code_path_scope_backfill(store, LOG)
    assert store.file_reads == 0 and any("1 org(s) skipped" in r.getMessage() for r in caplog.records)
    # A new org arrives and the rows are repaired, after the skipped org's wait: the store is not walked again, the new org and the skipped org are
    # each filled and marked.
    stuck["on"] = False
    monkeypatch.setattr(migration, "_now_ms", lambda: 10**15)
    store.real.append("org9")
    store.global_calls = 0
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.marker_key("org1") in store.points and migration.marker_key("org9") in store.points
    assert store.global_calls == 0, store.global_calls


def test_every_provider_method_that_writes_a_record_is_a_driven_stamp_path_or_says_why_not() -> None:
    """A method of the provider interface that writes Record nodes must be in the stamp test's list or have a reason, so a new record write path
    without the repoKey stamp fails here before it can lose a repo's name lookup."""
    import re

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.integration.graph_db.code_path_scope_support import (
        RECORD_WRITE_PATHS,
        RECORD_WRITER_NAME,
        RECORD_WRITERS_THAT_WRITE_NO_CODE_RECORD_GROUP,
    )
    writers = {name for name in dir(IGraphDBProvider) if re.fullmatch(RECORD_WRITER_NAME, name)}
    from app.services.graph_db.common.record_group_stamp import GENERIC_RECORD_WRITERS
    assert writers <= set(RECORD_WRITE_PATHS) | set(RECORD_WRITERS_THAT_WRITE_NO_CODE_RECORD_GROUP) | set(GENERIC_RECORD_WRITERS), sorted(writers)
    assert set(RECORD_WRITE_PATHS) | set(RECORD_WRITERS_THAT_WRITE_NO_CODE_RECORD_GROUP) | set(GENERIC_RECORD_WRITERS) <= set(dir(IGraphDBProvider))


_GENERIC_WRITERS = {
    "ensure_nodes", "create_node_if_absent", "update_node_if_match", "update_node_if_unchanged", "update_node_fields_if", "update_node_fields_if_match",
    "update_nodes_fields_if_match", "compare_and_set_record_fields",
}


def test_no_caller_writes_a_records_group_through_a_generic_writer() -> None:
    """The generic writers are exempt from the stamp because nobody hands them a record's group (or has them create a record): pinned over app/."""
    import ast

    from tests.support.app_tree import may_contain_name
    from tests.support.app_tree import sources as app_sources
    offenders = []
    for path, source in app_sources(Path(__file__).resolve().parents[3] / "app"):
        if not may_contain_name(source, *_GENERIC_WRITERS) or "/services/graph_db/" in path.as_posix():
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in _GENERIC_WRITERS:
                args = [*node.args, *(k.value for k in node.keywords)]
                literals = {c.value for arg in args for c in ast.walk(arg) if isinstance(c, ast.Constant)}
                names = {n.attr for arg in args for n in ast.walk(arg) if isinstance(n, ast.Attribute)} | {n.id for arg in args for n in ast.walk(arg) if isinstance(n, ast.Name)}
                creates_records = getattr(node.func, "attr", "") in {"ensure_nodes", "create_node_if_absent"} and ("records" in literals or {"RECORDS", "_RECORDS"} & names)
                if "recordGroupId" in literals or creates_records:
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, offenders


async def test_a_new_org_next_to_a_skipped_org_costs_no_store_wide_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    """While an org is skipped the store cannot settle; a new org must not meet three full walks at every start."""
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    store = FakeStore(3, external=0)
    real = store.code_path_scope_pending

    async def pending(*, org_id: str | None = None) -> bool:
        return True if org_id in (None, "org1") else await real(org_id=org_id)
    monkeypatch.setattr(store, "code_path_scope_pending", pending)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.skipped_key("org1") in store.points
    for i in range(3):
        store.real.append(f"new{i}")
        store.global_calls = 0
        await migration.run_code_path_scope_backfill(store, LOG)
        assert migration.marker_key(f"new{i}") in store.points
        assert store.global_calls == 0, (i, store.global_calls)


async def test_a_stall_is_found_when_every_walk_starts_with_a_page_that_updates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows that stay pending in a store of several pages: a page that updates nothing must not reset the stall count, or the walk repeats forever."""
    monkeypatch.setattr(migration, "_BATCH", 10)
    monkeypatch.setattr(migration, "_IDLE_PASSES", 3)
    store = FakeStore(2, external=0, pending={"org0": 35})

    async def stuck_pages(limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        store.walk_calls += 1
        assert store.walk_calls < 200, "the walk never ends"
        if cursor is not None and not cursor.exhausted:
            cursor.walked = getattr(cursor, "walked", 0) + limit
            if cursor.walked >= 35:
                cursor.exhausted = True
        return 0
    monkeypatch.setattr(store, "backfill_code_path_scope", stuck_pages)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.skipped_key("org0") in store.points


async def test_a_skipped_org_is_marked_again_when_the_store_had_settled_but_its_marker_write_failed() -> None:
    store = FakeStore(3, external=0)
    await migration.run_code_path_scope_backfill(store, LOG)          # settles, marks all
    del store.points[migration.marker_key("org2")]                    # its readiness write had failed
    store.points[migration.skipped_key("org2")] = {"done": False}
    store.file_reads = 0
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.marker_key("org2") in store.points
    assert store.file_reads == 0


class CostingStore(FakeStore):
    """Counts the code files a call reads: a batch with no cursor starts from the first row (reads the filled ones in front of it), a keyed page reads only itself."""

    def __init__(self, rows: int) -> None:
        super().__init__(2, external=0, pending={"org0": rows})
        self.rows, self.filled, self.reads = rows, 0, 0

    async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        if org_id != "org0":
            if cursor is not None:
                cursor.exhausted = True
            return 0
        if cursor is not None:
            if cursor.exhausted or self.filled >= self.rows:
                cursor.exhausted = True
                return 0
            take = min(limit, self.rows - self.filled)
            self.reads += take
        else:
            take = min(limit, self.rows - self.filled)
            self.reads += self.filled + take          # from the start: the filled rows again, then the batch
        self.filled += take
        self.pending["org0"] -= take
        return take


@pytest.mark.parametrize("rows", [2_000, 4_000])
async def test_the_fill_of_one_org_reads_each_code_file_once(rows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """With an org skipped the new org is filled on its own: the code files read stay linear in the org's code files (a batch that restarts from the
    first row reads about rows squared over the batch size)."""
    monkeypatch.setattr(migration, "_BATCH", 100)
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    store = CostingStore(rows)
    store.points[migration.skipped_key("org1")] = {"done": False}          # an org is skipped: no store-wide walk
    await migration.run_code_path_scope_backfill(store, LOG)
    assert store.filled == rows
    assert store.reads <= rows * 1.05, (rows, store.reads)


def test_every_generic_record_writer_of_every_provider_stamps_the_group_it_names() -> None:
    """The runtime guard: each generic writer a provider class carries is wrapped, so a write of a record's recordGroupId cannot skip the stamp."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.common.record_group_stamp import GENERIC_RECORD_WRITERS
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    for cls in (Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider):
        for name in GENERIC_RECORD_WRITERS:
            owner = next(k for k in cls.__mro__ if name in k.__dict__)
            if owner.__name__ == "IGraphDBProvider":
                continue          # the interface's default delegates to update_node_fields_if_match, which is wrapped
            fn = owner.__dict__[name]
            chain = [fn, getattr(fn, "__wrapped__", None), getattr(getattr(fn, "__wrapped__", None), "__wrapped__", None)]
            assert any(getattr(f, "_stamps_record_groups", False) for f in chain), f"{cls.__name__}.{name}"


async def test_a_generic_write_that_names_a_group_stamps_it_or_raises() -> None:
    from app.services.graph_db.common.record_group_stamp import (
        stamp_generic_record_group_writes,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    class Stamping:
        stamped: list = []

        async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict, transaction: str | None = None) -> bool:
            return True

        async def _stamp_record_group_keys(self, keys: list[str], group_ids: list[str], transaction: str | None) -> None:
            self.stamped.append((keys, group_ids, transaction))
    stamp_generic_record_group_writes(Stamping)
    store = Stamping()
    await store.update_node_fields_if_match("r1", "records", {"recordGroupId": "g1"}, {}, "t")
    await store.update_node_fields_if_match("r2", "records", {"indexingStatus": "X"}, {})          # no group named: nothing to stamp
    await store.update_node_fields_if_match("r3", "recordGroups", {"recordGroupId": "g"}, {})       # not the records collection
    assert Stamping.stamped == [(["r1"], ["g1"], "t")]

    class Unstamping(Stamping):
        _stamp_record_group_keys = IGraphDBProvider._stamp_record_group_keys
    with pytest.raises(NotImplementedError):
        await Unstamping().update_node_fields_if_match("r1", "records", {"recordGroupId": "g1"}, {})


async def test_a_skipped_org_is_tried_again_only_after_its_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starts that find a new org must not walk the skipped org every time: it waits an hour, then two, and so on."""
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    clock = {"now": 1_000_000}
    monkeypatch.setattr(migration, "_now_ms", lambda: clock["now"])
    store = FakeStore(3, external=0)
    real, asked = store.code_path_scope_pending, []

    async def pending(*, org_id: str | None = None) -> bool:
        asked.append(org_id)
        return True if org_id in (None, "org1") else await real(org_id=org_id)
    monkeypatch.setattr(store, "code_path_scope_pending", pending)
    await migration.run_code_path_scope_backfill(store, LOG)          # org1 is skipped: attempt 1, wait an hour
    first = store.points[migration.skipped_key("org1")]
    assert first["attempts"] == 1 and first["retryAt"] == 1_000_000 + migration._RETRY_AFTER_MS
    store.real.append("new0")
    asked.clear()
    await migration.run_code_path_scope_backfill(store, LOG)
    assert "org1" not in asked, asked          # not asked about within the wait
    clock["now"] += migration._RETRY_AFTER_MS + 1
    store.real.append("new1")
    await migration.run_code_path_scope_backfill(store, LOG)
    assert "org1" in asked
    second = store.points[migration.skipped_key("org1")]
    assert second["attempts"] == 2 and second["retryAt"] - clock["now"] == 2 * migration._RETRY_AFTER_MS


async def test_a_walk_that_older_writers_keep_feeding_is_bounded_by_its_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pass finds a new row to fill (an older build still writing): the idle count never grows, so the passes themselves are bounded."""
    monkeypatch.setattr(migration, "_MAX_PASSES", 4)
    store = FakeStore(2, external=0, pending={"org0": 1})
    calls = {"n": 0}

    async def feeding(limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        calls["n"] += 1
        assert calls["n"] < 100, "the walk never ends"
        if cursor is not None and not cursor.exhausted:
            cursor.exhausted = True
            return 1          # a new unscoped row every pass
        return 0

    async def pending(*, org_id: str | None = None) -> bool:
        return True
    monkeypatch.setattr(store, "backfill_code_path_scope", feeding)
    monkeypatch.setattr(store, "code_path_scope_pending", pending)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.skipped_key("org0") in store.points


# A node payload: a method that takes a collection and one of these writes documents.
_NODE_PAYLOADS = {"node", "nodes", "updates", "node_updates", "fields", "rows", "documents", "docs", "data", "properties", "values", "doc", "document", "items"}
_WRITES_NO_RECORD = {
    "create_taxonomy_node_if_absent": "taxonomy terms, never records",
}


def test_every_interface_writer_that_takes_a_collection_and_a_payload_is_guarded_or_allowlisted() -> None:
    """Inverted: not a list of names but every public async method of the interface that takes a collection and a document payload. A writer added later
    under any name fails this until it is wrapped (``GENERIC_RECORD_WRITERS``), driven by the stamp test (``RECORD_WRITE_PATHS``) or listed with its reason."""
    import inspect

    from app.services.graph_db.common.record_group_stamp import GENERIC_RECORD_WRITERS
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.integration.graph_db.code_path_scope_support import RECORD_WRITE_PATHS
    found = set()
    for name, fn in inspect.getmembers(IGraphDBProvider, inspect.iscoroutinefunction):
        params = set(inspect.signature(fn).parameters)
        if not name.startswith("_") and ({"collection", "collection_name"} & params) and (_NODE_PAYLOADS & params):
            found.add(name)
    assert found - set(GENERIC_RECORD_WRITERS) - set(RECORD_WRITE_PATHS) - set(_WRITES_NO_RECORD) == set(), sorted(found)
    implicit = {"compare_and_set_record_fields"}          # writes the records collection without naming it
    assert set(GENERIC_RECORD_WRITERS) - implicit <= found, sorted(set(GENERIC_RECORD_WRITERS) - implicit - found)          # a wrapped name that no longer exists is stale


async def test_a_due_skipped_org_is_retried_at_a_start_with_nothing_else_to_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single-org install never gets a new org: the skipped org must still be tried again once its wait is over, and marked when it was repaired."""
    monkeypatch.setattr(migration, "_IDLE_PASSES", 2)
    clock = {"now": 1_000_000}
    monkeypatch.setattr(migration, "_now_ms", lambda: clock["now"])
    store = FakeStore(1, external=0)
    real, repaired = store.code_path_scope_pending, {"on": False}

    async def pending(*, org_id: str | None = None) -> bool:
        return not repaired["on"] if org_id in (None, "org0") else await real(org_id=org_id)
    monkeypatch.setattr(store, "code_path_scope_pending", pending)
    await migration.run_code_path_scope_backfill(store, LOG)
    assert migration.skipped_key("org0") in store.points
    await migration.run_code_path_scope_backfill(store, LOG)          # within the wait: nothing is read
    assert migration.marker_key("org0") not in store.points
    repaired["on"] = True
    clock["now"] += migration._RETRY_AFTER_MS + 1
    await migration.run_code_path_scope_backfill(store, LOG)          # the same start, nothing new: the due org is tried and marked
    assert migration.marker_key("org0") in store.points
    assert migration.skipped_key("org0") not in store.points          # its wait record is gone


def test_the_wait_on_a_skipped_org_is_capped_at_a_day() -> None:
    assert migration._RETRY_CAP_MS == 24 * 3_600_000
    assert min(migration._RETRY_AFTER_MS * 2 ** 10, migration._RETRY_CAP_MS) == migration._RETRY_CAP_MS


# The interface methods that can set a record's group. A method that sets recordGroupId must be wrapped (GENERIC_RECORD_WRITERS), driven by the stamp
# test (RECORD_WRITE_PATHS) or listed here with why it does not.
_GROUP_PARAMS = {"group_id", "record_group_id", "recordGroupId", "new_group_id", "target_group_id", "destination_group_id", "to_group_id", "from_group_id",
                 "parent_group_id", "group_ids", "record_group_ids"}
_READER_PREFIXES = ("get_", "count_", "find_", "check_", "list_", "is_", "has_", "search_", "fetch_", "read_", "resolve_", "load_", "stream_")
_GROUP_METHODS_THAT_SET_NO_RECORD_GROUP = {
    "create_inherit_permissions_relation_record_group": "an edge between a record group and its permission source",
    "delete_inherit_permissions_relation_record_group": "removes that edge",
    "create_record_group_relation": "an edge from a record to a group; the record's recordGroupId is not written",
    "create_record_groups_relation": "edges between groups",
    "link_record_to_group": "an edge between a record and a group; the record's recordGroupId is not written",
    "batch_upsert_record_groups": "writes the group nodes, never a record",
    "ensure_record_group_walk_index": "an index",
    "drop_record_group_walk_index": "an index",
    "purge_trash_kept_record_groups": "removes groups",
    "take_back_kept_record_group": "restores a group from the trash",
    "reindex_record_group_records": "queues records for indexing: status fields only",
    "replace_record_permissions": "permission edges of a record",
    "sweep_deleted_connector_writes": "deletes the writes of a removed connector",
    "sample_record_ids_in_group": "reads a sample of a group's record ids",
}


def test_no_interface_method_that_can_set_a_records_group_goes_unguarded() -> None:
    """Inverted over the interface by what a method takes or is called, not by its payload: a dedicated writer such as ``set_record_group(record_id, group_id)``
    has no collection and no field map, and still moves a record into a group."""
    import inspect
    import re

    from app.services.graph_db.common.record_group_stamp import GENERIC_RECORD_WRITERS
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.integration.graph_db.code_path_scope_support import RECORD_WRITE_PATHS
    found = set()
    for name, fn in inspect.getmembers(IGraphDBProvider, inspect.iscoroutinefunction):
        if name.startswith(("_", *_READER_PREFIXES)):
            continue
        if (_GROUP_PARAMS & set(inspect.signature(fn).parameters)) or re.search(r"(set|move|assign|change|reparent|transfer)_.*group|record.*_group|group.*record", name):
            found.add(name)
    covered = set(GENERIC_RECORD_WRITERS) | set(RECORD_WRITE_PATHS) | set(_GROUP_METHODS_THAT_SET_NO_RECORD_GROUP)
    assert found - covered == set(), sorted(found - covered)
    assert set(_GROUP_METHODS_THAT_SET_NO_RECORD_GROUP) <= set(dir(IGraphDBProvider))


def test_the_neo4j_per_org_pending_check_names_the_code_file_index() -> None:
    """With stale statistics the planner may start from the records and read the org's code files for each (it did not finish); the hint is what keeps the
    code files of the org as the start, whatever the statistics say. The store-wide form has no org to seek by and takes no hint."""
    from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_pending
    by_org = cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=True)
    assert "USING INDEX SEEK c:Codefiles(orgId, id)" in by_org and "c.orgId = $org AND c.id > ''" in by_org
    assert "USING INDEX" not in cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=False)
    assert "USING INDEX" not in cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=True, hinted=False)
