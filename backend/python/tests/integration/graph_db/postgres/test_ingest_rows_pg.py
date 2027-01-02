"""``IngestRows`` on PostgreSQL: the shared suite, and what only PostgreSQL has: row-level security, one connection per
transaction, updates in place, plans that stay inside one source, and the org erase.

Runs as the connectors service's own login (PG_CORE_URL); PG_ADMIN_URL seeds and reads the catalog.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

import app.core.db.uow as uow
from app.connectors.sources.custom_source.model import LedgerRow
from app.core.db import DbConfig, KernelDB
from app.core.org_context import MissingOrgContext, for_org
from app.services.graph_db.ingest_rows import (
    DetailsRow,
    IngestRows,
    RowKey,
    SessionRow,
)
from app.services.graph_db.postgres.ingest_rows import (
    PostgresIngestRows,
    erase_org_page,
)
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.graph_db.push_rows import WaitingRow, push_rows_for
from app.services.vector_db.pgvector.record_index import PgRecordIndexWriter
from tests.integration.graph_db import ingest_rows_contract as contract
from tests.integration.graph_db.ingest_rows_contract import NOW, key, put, upload
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

TABLES = ("ingest_ledger", "ingest_details", "ingest_sessions", "ingest_uploads", "ingest_waiting")
TABLES_IN_EMPTYING_ORDER = ("ingest_waiting", "ingest_uploads", "ingest_sessions", "ingest_details", "ingest_ledger")
REPO = Path(__file__).resolve().parents[6]


class PgHarness(contract.Harness):
    async def rows_examined(self, org: str, call: Callable[[], Awaitable[object]]) -> int:
        """The rows the statements of ``call`` read from the custom source tables. Each is first run under EXPLAIN ANALYZE where
        it is about to run, in a savepoint that is rolled back, so that a write or a lock is measured too."""
        total, sent = 0, 0
        real = uow.Tx._run

        async def spy(tx: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
            nonlocal total, sent
            if "pipeshub:ingest." in sql:
                await tx._con.execute("SAVEPOINT examined")  # the unit began its transaction itself: asyncpg cannot nest in it
                try:
                    # A table this small may be read whole once it has statistics, whatever its indexes. Ask which index serves.
                    await tx._con.execute("SET LOCAL enable_seqscan = off")
                    plan = await tx._con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args)
                finally:
                    await tx._con.execute("ROLLBACK TO SAVEPOINT examined")
                    await tx._con.execute("RELEASE SAVEPOINT examined")
                total += _scanned(json.loads(plan)[0]["Plan"])
                sent += 1
            return await real(tx, op, sql, *args, internal=internal)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(uow.Tx, "_run", spy)
            await call()
        assert sent, "the call sent no statement of the store"
        return total


def _scanned(node: dict) -> int:
    own = 0
    if node.get("Relation Name", "").startswith("ingest_") and node["Node Type"] != "ModifyTable":
        removed = node.get("Rows Removed by Filter", 0) + node.get("Rows Removed by Index Recheck", 0)
        own = round((node["Actual Rows"] + removed) * node["Actual Loops"])
    return own + sum(_scanned(child) for child in node.get("Plans", []))


def _harness(provider: PostgresGraphProvider) -> PgHarness:
    return PgHarness(provider, PostgresIngestRows(provider), [])


@pytest.fixture
async def harness(pg_provider: PostgresGraphProvider) -> AsyncIterator[PgHarness]:
    h = _harness(pg_provider)
    yield h
    await h.clean_up()


@pytest.fixture
async def admin(pg_required: None) -> AsyncIterator[asyncpg.Connection]:
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    yield con
    await con.close()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_ingest_rows(harness: PgHarness, case: Callable[[contract.Harness], Awaitable[None]]) -> None:
    await case(harness)


async def _one_of_each(h: PgHarness, org: str | None = None) -> str:
    """A source with a row in each of the five tables."""
    org = org or h.org
    source = await h.source(org)
    k = key()
    await put(h, source, k, org=org)

    async def seed(tx: str) -> None:
        await h.store.save_details(tx, org, [DetailsRow(org, source, k.id, facts={})])
        await h.store.add_uploads(tx, org, [dataclasses.replace(upload(h, source, k.id), org_id=org)])
        await h.store.save_session(tx, org, SessionRow(org, source, str(uuid.uuid4()), "s", "open", 1, NOW))
        await push_rows_for(h.provider).save_waiting(tx, org, [WaitingRow(org, source, k.id, "item", "someone@example.com")])

    await contract.in_tx(h, org, seed)
    return source


async def _left(admin: asyncpg.Connection, org: str) -> dict[str, int]:
    return {t: await admin.fetchval(f"SELECT count(*) FROM ingest.{t} WHERE org_id = $1", org) for t in TABLES}


# --- row-level security ----------------------------------------------------------------------------------------------


async def test_row_security_holds_a_statement_with_no_org_filter(harness: PgHarness, pg_db: KernelDB) -> None:
    await _one_of_each(harness)

    async def run(org: str, sql: str, *args: object) -> list:
        with for_org(org, job="t"):
            return await pg_db.run(lambda tx: tx.fetch(sql, *args), write=True)

    for t in TABLES:
        assert len(await run(harness.org, f"SELECT 1 FROM ingest.{t} WHERE org_id = $1", harness.org)) == 1
        assert await run(harness.other_org, f"SELECT 1 FROM ingest.{t} WHERE org_id = $1", harness.org) == []
        assert await run(harness.other_org, f"UPDATE ingest.{t} SET connector_id = 'x' WHERE org_id = $1 RETURNING 1", harness.org) == []
        assert await run(harness.other_org, f"DELETE FROM ingest.{t} WHERE org_id = $1 RETURNING 1", harness.org) == []
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await run(harness.other_org, "INSERT INTO ingest.ingest_details (org_id, id, connector_id) VALUES ($1, 'x', 'c')", harness.org)


async def test_every_table_is_forced_row_security_and_only_the_connectors_role_writes(admin: asyncpg.Connection) -> None:
    found = await admin.fetch("""SELECT c.relname, c.relrowsecurity AND c.relforcerowsecurity AS forced,
        (SELECT array_agg(p.polname::text ORDER BY 1) FROM pg_policy p WHERE p.polrelid = c.oid) AS policies
        FROM pg_class c WHERE c.relnamespace = 'ingest'::regnamespace AND c.relkind IN ('r', 'p')""")
    assert sorted(r["relname"] for r in found) == sorted(TABLES)
    for r in found:
        assert r["forced"], r["relname"]
        assert {"org_scope", "org_erase", "backup_read"} <= set(r["policies"]), r["relname"]
        for role, may in (("pipeshub_connectors", True), ("pipeshub_indexing", False), ("pipeshub_query", False),
                          ("pipeshub_node", False), ("pipeshub_kv", False)):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert await admin.fetchval("SELECT has_table_privilege($1, $2, $3)", role, f"ingest.{r['relname']}", privilege) is may, (
                    role, r["relname"], privilege)


def _calls(s: IngestRows, org: str) -> dict[str, Callable[[str], Awaitable[object]]]:
    row = LedgerRow(org, "c", "i", "item", "e")
    return {
        "read_rows": lambda tx: s.read_rows(tx, org, "c", ["i"]),
        "delete_rows": lambda tx: s.delete_rows(tx, org, "c", ["i"]),
        "delete_uploads": lambda tx: s.delete_uploads(tx, org, "c", ["u"]),
        "page_expired_sessions": lambda _tx: s.page_expired_sessions(org, NOW, None, 1),
        "delete_sessions": lambda tx: s.delete_sessions(tx, org, ["s"], NOW),
        "source_uses_all": lambda tx: s.source_uses_all(tx, org, "c"),
        "depth_below": lambda tx: s.depth_below(tx, org, "c", ["i"], 1),
        "lock_rows": lambda tx: s.lock_rows(tx, org, "c", [RowKey("i", "item", "e")]),
        "save_rows": lambda tx: s.save_rows(tx, org, [row]),
        "touch_source": lambda tx: s.touch_source(tx, org, "c", {}),
        "read_details": lambda tx: s.read_details(tx, org, "c", ["i"]),
        "save_details": lambda tx: s.save_details(tx, org, [DetailsRow(org, "c", "i")]),
        "page": lambda _tx: s.page(org, "c", "item", None, 1),
        "page_problems": lambda _tx: s.page_problems(org, "c", None, 1),
        "source_uploads": lambda tx: s.source_uploads(tx, org, "c", None, 1),
        "page_due": lambda _tx: s.page_due(org, "retry", NOW, None, 1),
        "open_deletes": lambda tx: s.open_deletes(tx, org, "c", 1),
        "old_texts": lambda tx: s.old_texts(tx, org, "c", 1),
        "page_expired": lambda _tx: s.page_expired(org, NOW, None, 1),
        "add_uploads": lambda tx: s.add_uploads(tx, org, []),
        "read_uploads": lambda tx: s.read_uploads(tx, org, "c", ["u"]),
        "upload_totals": lambda _tx: s.upload_totals(org, None),
        "page_unfinished_uploads": lambda _tx: s.page_unfinished_uploads(org, NOW, 1),
        "move_upload": lambda tx: s.move_upload(tx, org, "c", "u", "waiting", "ready"),
        "list_sessions": lambda tx: s.list_sessions(tx, org, "c"),
        "lock_session": lambda tx: s.lock_session(tx, org, "c"),
        "save_session": lambda tx: s.save_session(tx, org, SessionRow(org, "c", "i", "s", "open", 1, NOW)),
        "children": lambda tx: s.children(tx, org, "c", ["i"], None, 1),
        "count_below": lambda tx: s.count_below(tx, org, "c", ["i"], 1),
        "ancestors": lambda tx: s.ancestors(tx, org, "c", "i", 1),
        "delete_source_page": lambda _tx: s.delete_source_page(org, "c", 1),
        "mark_unresolved": lambda tx: s.mark_unresolved(tx, org, "c", ["i"], "parent_missing"),
    }


async def test_no_org_in_the_session_raises_and_another_org_than_the_bound_one_is_refused(harness: PgHarness) -> None:
    calls = _calls(harness.store, harness.org)
    assert set(calls) == {n for n in vars(IngestRows) if not n.startswith("_")}, "a method of IngestRows has no case here"
    with harness.scope(harness.org):
        tx = await harness.begin()
    try:
        for name, call in calls.items():
            with pytest.raises(MissingOrgContext):
                await asyncio.wait_for(call(tx), 30)
            with harness.scope(harness.other_org), pytest.raises(ValueError, match="bound"):
                await asyncio.wait_for(call(tx), 30)
            assert name
    finally:
        with harness.scope(harness.org):
            await harness.rollback(tx)
    with pytest.raises(MissingOrgContext):
        await harness.provider.delete_org_data_page(harness.org, 10)
    with pytest.raises(MissingOrgContext):
        await harness.provider.count_org_nodes(harness.org)


# --- one connection, updates in place, plans -------------------------------------------------------------------------


async def test_no_second_connection_in_a_transaction(pg_required: None) -> None:
    db = KernelDB(dataclasses.replace(DbConfig.from_env("connectors"), pool_max=2))
    await db.start()
    h = _harness(PostgresGraphProvider(logging.getLogger("pg-graph"), db))
    try:
        sources = [await h.source() for _ in range(6)]

        async def push(source: str) -> None:
            k, parent, s = key(), key("container"), h.store

            async def work(tx: str) -> None:
                rows = await s.lock_rows(tx, h.org, source, [k, parent])
                await s.save_rows(tx, h.org, [dataclasses.replace(r, state="live") for r in rows.values()])
                await s.save_details(tx, h.org, [DetailsRow(h.org, source, k.id, facts={})])
                await s.read_details(tx, h.org, source, [k.id])
                up = upload(h, source, k.id)
                await s.add_uploads(tx, h.org, [up])
                await s.read_uploads(tx, h.org, source, [up.upload_id])
                assert await s.move_upload(tx, h.org, source, up.upload_id, "waiting", "ready")
                await s.save_session(tx, h.org, SessionRow(h.org, source, str(uuid.uuid4()), "s", "open", 1, NOW))
                assert await s.lock_session(tx, h.org, source)
                await s.children(tx, h.org, source, [parent.id], None, 10)
                await s.count_below(tx, h.org, source, [parent.id], 10)
                await s.ancestors(tx, h.org, source, k.id, 10)
                assert await s.touch_source(tx, h.org, source, {"items": 1})

            await contract.in_tx(h, h.org, work)

        await asyncio.wait_for(asyncio.gather(*[push(s) for s in sources]), 90)
        await h.clean_up()
    finally:
        await db.close()


async def test_concurrent_pushes_lose_no_count(harness: PgHarness) -> None:
    source = await harness.source()

    async def push() -> None:
        await contract.in_tx(harness, harness.org, lambda tx: harness.store.touch_source(
            tx, harness.org, source, {"items": 1, "removals_left": 2}))

    await asyncio.gather(*[push() for _ in range(12)])
    app = await harness.app(harness.org, source)
    assert (app["ingestSeq"], app["ingestTotals"]["items"], app["removalsLeft"]) == (12, 12, 24)


async def test_a_row_deleted_while_a_push_waits_for_it_is_claimed_again(harness: PgHarness, admin: asyncpg.Connection) -> None:
    """Clean-up removes an expired row just as the same item arrives: the push gets a new row, not a missing key,
    which would say that another source holds the id."""
    source, k, other = await harness.source(), key(), await harness.source()
    held = key()
    await put(harness, source, k)
    await put(harness, other, held)
    store, org = harness.store, harness.org
    with harness.scope(org):
        cleanup, push, waiting = await harness.begin(), None, None
        try:
            await store.lock_rows(cleanup, org, source, [k])
            push = await harness.begin()
            waiting = asyncio.ensure_future(store.lock_rows(push, org, source, [k, held]))
            assert await until(lambda: admin.fetchval("""SELECT count(*) > 0 FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock' AND query LIKE '%ingest.lock_rows%'""")), \
                "the push never waited for the row"
            await store.delete_rows(cleanup, org, source, [k.id])
            await harness.commit(cleanup)
            got = await asyncio.wait_for(waiting, 20)
            await harness.commit(push)
        finally:  # a row still locked would hold up the source's clean-up
            if waiting:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            for tx in (push, cleanup):
                if tx:
                    await harness.rollback(tx)
    assert set(got) == {k.id}, "the id another source holds stays left out"
    assert got[k.id].state == "undefined"


@pytest.mark.timeout(900)
async def test_repeat_of_100k_unchanged_rows_updates_90_percent_in_place(harness: PgHarness, admin: asyncpg.Connection) -> None:
    source, total, batch = await harness.source(), 100_000, 1_000
    await admin.execute("""INSERT INTO ingest.ingest_ledger (org_id, connector_id, id, entity, external_id, state, version,
            content_digest, body_digest, access_digest, round, session, updated_at, last_request_id)
        SELECT $1, $2, 'r' || lpad(i::text, 8, '0'), 'item', 'ticket:' || i, 'live', 1, md5('c' || i) || md5('c'),
            md5('b' || i) || md5('b'), md5('a' || i) || md5('a'), 1, gen_random_uuid()::text, $4, gen_random_uuid()::text
        FROM generate_series(1, $3::int) i""", harness.org, source, total, NOW)
    for repeat in (2, 3):
        updated = in_place = 0
        for start in range(1, total + 1, batch):
            keys = [RowKey(f"r{i:08d}", "item", f"ticket:{i}") for i in range(start, start + batch)]

            async def work(tx: str, keys: list[RowKey] = keys, repeat: int = repeat) -> tuple[int, int]:
                async def counters() -> Any:  # noqa: ANN401
                    # the backend's counts not yet reported, so only the difference within the transaction is its own
                    return await harness.provider.run_in_transaction(tx, lambda t: t.fetchrow(
                        "SELECT pg_stat_get_xact_tuples_updated('ingest.ingest_ledger'::regclass) AS n, "
                        "pg_stat_get_xact_tuples_hot_updated('ingest.ingest_ledger'::regclass) AS hot"))

                before = await counters()
                rows = await harness.store.lock_rows(tx, harness.org, source, keys)
                await harness.store.save_rows(tx, harness.org, [dataclasses.replace(
                    r, round=repeat, session=str(uuid.uuid4()), updated_at=NOW + repeat, last_request_id=str(uuid.uuid4()),
                ) for r in rows.values()])
                after = await counters()
                return after["n"] - before["n"], after["hot"] - before["hot"]

            seen = await contract.in_tx(harness, harness.org, work)
            updated, in_place = updated + seen[0], in_place + seen[1]
        logging.getLogger("ingest-rows-contract").warning("repeat %d: %d updates, %d in place", repeat, updated, in_place)
        assert updated == total
        assert in_place >= total * 0.9, f"repeat {repeat}: {in_place} of {total} updates in place"


@pytest.mark.pg_table_lock           # analyses the shared ledger table
async def test_a_page_and_a_lookup_by_external_id_read_only_what_they_answer(
    harness: PgHarness, admin: asyncpg.Connection,
) -> None:
    source = await harness.source()
    await admin.execute("""INSERT INTO ingest.ingest_ledger (org_id, connector_id, id, entity, external_id, state, expires_at)
        SELECT $1, $2, 'r' || lpad(i::text, 8, '0'), 'item', 'x' || i, 'live', i FROM generate_series(1, 5000) i""",
                        harness.org, source)
    await admin.execute("ANALYZE ingest.ingest_ledger")
    child = key()
    await put(harness, source, child, pending_parent="x4000")

    async def walk() -> None:
        page = await harness.store.page(harness.org, source, "item", "r00002500", 10)
        assert page.rows[0].id == "r00002501"

    async def expired() -> None:
        first = await harness.store.page_expired(harness.org, 5000, "2500:r00002500", 10)
        assert first.rows[0].expires_at == 2501

    async def above() -> None:
        rows = await contract.in_tx(harness, harness.org, lambda tx: harness.store.ancestors(tx, harness.org, source, child.id, 3))
        assert [r.external_id for r in rows] == ["x4000"]

    with harness.scope(harness.org):
        for call in (walk, expired, above):
            assert await harness.rows_examined(harness.org, call) < 50, call.__name__


@pytest.mark.pg_table_lock           # analyses the shared ledger table
@pytest.mark.parametrize("place", ["container", "parent", "pending_container", "pending_parent"])
async def test_a_page_of_children_reads_no_more_of_a_full_container_than_it_answers(
    harness: PgHarness, admin: asyncpg.Connection, place: str,
) -> None:
    source = await harness.source()
    top = key("item" if "parent" in place else "container", "top")
    await put(harness, source, top)
    await admin.execute(f"""INSERT INTO ingest.ingest_ledger (org_id, connector_id, id, entity, external_id, state, {place})
        SELECT $1, $2, 'r' || lpad(i::text, 8, '0'), 'item', 'x' || i, 'live', CASE WHEN i % 20 = 0 THEN 'top' ELSE 'elsewhere' END
        FROM generate_series(1, 40000) i""",
                        harness.org, source)
    await admin.execute("ANALYZE ingest.ingest_ledger")
    seen: list[str] = []

    async def ask(tx: str) -> None:
        seen.extend(r.id for r in (await harness.store.children(tx, harness.org, source, [top.id], "r00002500", 10)).rows)

    with harness.scope(harness.org):
        tx = await harness.begin()
        examined = await harness.rows_examined(harness.org, lambda: ask(tx))
        await harness.rollback(tx)
    assert seen[:10] == [f"r{i:08d}" for i in range(2520, 2720, 20)]
    assert examined < 100, f"{examined} rows read for a page of 10 of 2,000, among 40,000"


# --- the org erase ---------------------------------------------------------------------------------------------------


async def test_the_org_erase_removes_the_rows_of_that_org_only(harness: PgHarness, admin: asyncpg.Connection) -> None:
    await _one_of_each(harness)
    await _one_of_each(harness)
    await _one_of_each(harness, harness.other_org)
    with harness.scope(harness.org):
        before = await harness.provider.count_org_nodes(harness.org)
        assert before == 10 + 2, "the ten rows and the two app nodes"
        pages = []
        while removed := await harness.provider.delete_org_data_page(harness.org, 3):
            pages.append(removed)
            assert len(pages) < 20
        assert max(pages) <= 3
        assert await harness.provider.count_org_nodes(harness.org) == 0
    assert await _left(admin, harness.org) == dict.fromkeys(TABLES, 0)
    assert await _left(admin, harness.other_org) == dict.fromkeys(TABLES, 1)


# Outside the schemas the document store erases (DOC_SCHEMAS), and not the custom source's: what the connectors service
# already answers for. A new table with an org_id belongs in one erase path before it is added here.
_CONNECTORS_OWN = {
    "graph": "deletion_log edges nodes record_status record_status_sweeps stats_apps stats_changes stats_counts stats_records stats_sweeps",
    "kg": "analyze_requests class_literals counts graph_changes links node_keys principal_closure projection_state records "
          "restamp_queue scope_classes scope_members scopes",
    "migration": "graph_capture graph_rollback_log",
    "retrieval": "collection_stats group_members lexical_bound_pending lexical_df lexical_df_delta lexical_df_pending "
                 "lexical_term_delta member_stats org_spaces placement_requests point_groups point_text point_tombstones points "
                 "postings space_checks "
                 "record_index_v2",  # vector_db/org_delete.py: delete_org_vectors purges it with the writer below
}


async def test_the_purge_of_the_record_index_removes_the_rows_of_that_org_only(harness: PgHarness, admin: asyncpg.Connection) -> None:
    """Its caller, the org erase, is held by ``test_org_delete.py``; this is the statement, as the service's own login."""
    db = harness.provider._db
    orgs = (harness.org, harness.other_org)
    await admin.executemany("INSERT INTO retrieval.record_index_v2 (org_id, record_id, connector_id, fence) VALUES ($1, $2, $3, 1)",
                            [(org, record, connector) for org in orgs for record, connector in (("r1", "a"), ("r2", "b"))])

    async def left() -> list[int]:
        return [await admin.fetchval("SELECT count(*) FROM retrieval.record_index_v2 WHERE org_id = $1", org) for org in orgs]
    try:
        assert await left() == [2, 2]
        assert await PgRecordIndexWriter(db).purge(harness.org, None) == 2
        assert await left() == [0, 2]
    finally:
        await admin.execute("DELETE FROM retrieval.record_index_v2 WHERE org_id = ANY($1)", list(orgs))


async def test_every_table_with_an_org_id_has_an_erase_path(admin: asyncpg.Connection) -> None:
    node = (REPO / "backend/nodejs/apps/src/libs/repositories/org-erase/pg.ts").read_text()
    document_schemas = set(re.findall(r"'(\w+)'", re.search(r"DOC_SCHEMAS = \[(.*?)\]", node, re.S)[1]))
    assert "content" in document_schemas
    found = await admin.fetch("""SELECT n.nspname AS schema, c.relname AS name FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname NOT LIKE 'pg\\_%'
          AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'org_id' AND NOT a.attisdropped)""")
    known = {(s, t) for s, names in _CONNECTORS_OWN.items() for t in names.split()} | {("ingest", t) for t in TABLES}
    unknown = sorted(f"{r['schema']}.{r['name']}" for r in found
                     if r["schema"] not in document_schemas and (r["schema"], r["name"]) not in known)
    assert not unknown, f"no erase path removes an org's rows of {unknown}"
    assert set(TABLES) == {r["name"] for r in found if r["schema"] == "ingest"}


# when the statistics were last taken, against the rows the statements run on
_STATISTICS = ("of another org only", "of a little of the org", "of everything")


@pytest.mark.pg_table_lock           # changes the planner statistics and storage settings of shared tables
@pytest.mark.parametrize("statistics", _STATISTICS)
async def test_a_few_rows_are_found_without_reading_the_org_whatever_the_statistics_say(
    harness: PgHarness, pg_db: KernelDB, admin: asyncpg.Connection, statistics: str,
) -> None:
    """A planner that takes an org, or a source of it, for almost nothing finds every index that starts with the org alike, and
    "read them all and sort" cheap. What a statement reads may not depend on that."""
    h, store = harness, harness.store
    elsewhere = await h.source(h.other_org)
    await put(h, elsewhere, *[key() for _ in range(3000)], org=h.other_org)
    analyzed = [f"ingest.{table}" for table in TABLES]
    for table in analyzed:
        await admin.execute(f"ALTER TABLE {table} SET (autovacuum_enabled = false)")

    async def analyze() -> None:
        await admin.execute(f"ANALYZE {', '.join(analyzed)}")

    try:
        if statistics == "of a little of the org":
            await _seed(h, h.org, await h.source(), [key()])
        if statistics != "of everything":
            await analyze()
        source, other = await h.source(), await h.source()
        box, keys = key("container", "wide"), [key() for _ in range(300)]
        # the other source is as large, and its keys sort first in every table: what a walk in key order would have to pass
        first = [dataclasses.replace(key(), id=f"0{i:05d}") for i in range(300)]
        await _seed(h, h.org, other, first, keys_in_order=True)
        await put(h, source, box)
        # Both orgs' rows lie mixed, as in a table in use: reading every match to sort it then looks cheap, which is to rule out
        for start in range(0, len(keys), 30):
            await _seed(h, h.org, source, keys[start:start + 30], container="wide")
            await put(h, elsewhere, *[key() for _ in range(300)], org=h.other_org)
        if statistics == "of everything":
            await analyze()
        ids = [k.id for k in keys[::30]]
        examined = {}

        async def measure(name: str, run: Callable[[], Awaitable[object]]) -> None:
            examined[name] = await h.rows_examined(h.org, run)

        with h.scope(h.org):
            tx = await h.begin()
            await measure("children", lambda: store.children(tx, h.org, source, [box.id], None, 10))
            await measure("by id", lambda: store.read_rows(tx, h.org, source, ids))
            await measure("locked", lambda: store.lock_rows(tx, h.org, source, keys[::30]))
            await measure("one kind", lambda: store.page(h.org, source, "item", None, 10))
            await measure("deleted by id", lambda: store.delete_rows(tx, h.org, source, ids))
            await h.rollback(tx)
            # a source is emptied table by table, and so is an org: each table's page of each, then the rest of the table
            for table in TABLES_IN_EMPTYING_ORDER:
                await measure(f"a page of the org's {table}",
                              lambda: pg_db.run(lambda t: erase_org_page(t, h.org, 10), write=True))
                await measure(f"a page of the source's {table}", lambda: store.delete_source_page(h.org, source, 10))
                if table != TABLES_IN_EMPTYING_ORDER[-1]:
                    # the org's pages take the first keys, which are the other source's: then the whole of this table goes
                    for connector in (source, other):
                        await admin.execute(f"DELETE FROM ingest.{table} WHERE org_id = $1 AND connector_id = $2", h.org, connector)
        # what each may read: a few rows for each it returns, never the hundreds the org has
        assert {name: n for name, n in examined.items() if not 0 < n < 100} == {}, examined
    finally:
        for table in analyzed:
            await admin.execute(f"ALTER TABLE {table} RESET (autovacuum_enabled)")


_SORTING = "SELECT current_setting('enable_sort')"


@pytest.mark.parametrize("before", ["on", "off"])
async def test_the_erase_page_leaves_sorting_as_it_was_for_the_rest_of_the_transaction(
    harness: PgHarness, pg_db: KernelDB, before: str,
) -> None:
    """It switches sorting off for its own statements, in a transaction of its caller."""
    h = harness
    await put(h, await h.source(), key())

    async def erased(t: uow.Tx) -> str:
        await t.execute(f"SET LOCAL enable_sort = {before}")
        assert await erase_org_page(t, h.org, 10) == 1
        return await t.fetchval(_SORTING)

    with h.scope(h.org):
        assert await pg_db.run(erased, write=True) == before


@pytest.mark.pg_table_lock           # locks a shared table
@pytest.mark.parametrize("ending", ["the statement fails", "the call is cancelled"])
async def test_an_erase_page_that_does_not_finish_takes_its_setting_with_it(
    harness: PgHarness, pg_db: KernelDB, ending: str,
) -> None:
    """The setting is the transaction's own, and the transaction ends: no later unit of the pool sees it."""
    h = harness
    await put(h, await h.source(), key())
    holder, watcher = [await asyncpg.connect(os.environ["PG_ADMIN_URL"]) for _ in range(2)]
    try:
        with h.scope(h.org):
            async with holder.transaction():
                await holder.execute("LOCK TABLE ingest.ingest_waiting IN ACCESS EXCLUSIVE MODE")
                erase = asyncio.create_task(pg_db.run(lambda t: erase_org_page(t, h.org, 10), write=True))
                waiting = None
                for _ in range(500):
                    waiting = await watcher.fetchval("""SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock'
                        AND datname = current_database() AND query LIKE '%pipeshub:ingest.delete_ingest_waiting%'
                        AND pid <> pg_backend_pid()""")
                    if waiting:
                        break
                    await asyncio.sleep(0.01)
                assert waiting, "the erase page never came to the held table"
                if ending == "the call is cancelled":
                    erase.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await erase
                else:
                    await watcher.execute("SELECT pg_cancel_backend($1)", waiting)
                    with pytest.raises(Exception, match="cancel"):
                        await erase
            # more units at once than one connection can serve
            seen = await asyncio.gather(*[pg_db.run(lambda t: t.fetchval(_SORTING), write=True) for _ in range(12)])
        assert set(seen) == {"on"}
    finally:
        await holder.close()
        await watcher.close()


@pytest.mark.parametrize("before", ["on", "off"])
async def test_each_children_lookup_has_sorting_off_and_the_transaction_gets_it_back(harness: PgHarness, before: str) -> None:
    """A page of children, and ``count_below`` and ``depth_below`` with one lookup for each level, in the caller's transaction."""
    h, store = harness, harness.store
    source = await h.source()
    box = key("container", "wide")
    await put(h, source, box)
    await _seed(h, h.org, source, [key("container", "sub")], container="wide")
    await _seed(h, h.org, source, [key()], container="sub")
    seen, real = [], uow.Tx._run

    async def spy(tx: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
        if "pipeshub:ingest.child_ids" in sql:
            seen.append(await tx._con.fetchval(_SORTING))
        return await real(tx, op, sql, *args, internal=internal)

    with h.scope(h.org), pytest.MonkeyPatch.context() as patch:
        patch.setattr(uow.Tx, "_run", spy)
        tx = await h.begin()
        await h.provider._q(lambda t: t.execute(f"SET LOCAL enable_sort = {before}"), tx)

        async def sorting() -> str:
            return await h.provider._q(lambda t: t.fetchval(_SORTING), tx)

        assert len((await store.children(tx, h.org, source, [box.id], None, 10)).rows) == 1
        assert await sorting() == before
        assert await store.count_below(tx, h.org, source, [box.id], 100) == 2
        assert await sorting() == before
        assert await store.depth_below(tx, h.org, source, [box.id], 100) == 2
        assert await sorting() == before
        assert len(seen) > 4 and set(seen) == {"off"}
        await h.rollback(tx)


# --- removing a source and erasing an org ------------------------------------------------------------------------------

_KEYS = {"ingest_ledger": "id", "ingest_details": "id", "ingest_sessions": "session_id", "ingest_uploads": "upload_id",
         "ingest_waiting": "entry_id || ' ' || address"}


async def _rows(admin: asyncpg.Connection, orgs: list[str]) -> set[tuple[str, str, str, str]]:
    """Every row of these orgs as (table, org, source, key)."""
    found: set[tuple[str, str, str, str]] = set()
    for table, column in _KEYS.items():
        found |= {(table, r["org_id"], r["connector_id"], r["k"]) for r in await admin.fetch(
            f"SELECT org_id, connector_id, {column} AS k FROM ingest.{table} WHERE org_id = ANY($1::text[])", orgs)}
    return found


async def _seed(h: PgHarness, org: str, source: str, keys: list[RowKey], *, keys_in_order: bool = False, **fields: object) -> None:
    """A row in every table for each of ``keys`` (two that wait). ``keys_in_order``: the upload ids are the rows' ids, so that
    they sort as those do."""
    await put(h, source, *keys, org=org, **fields)

    async def beside(tx: str) -> None:
        await h.store.save_details(tx, org, [DetailsRow(org, source, k.id, facts={}) for k in keys])
        uploads = [dataclasses.replace(upload(h, source, k.id), org_id=org) for k in keys]
        if keys_in_order:
            uploads = [dataclasses.replace(u, upload_id=u.owner_id) for u in uploads]
        await h.store.add_uploads(tx, org, uploads)
        for k in keys:
            await h.store.save_session(tx, org, SessionRow(org, source, f"{source}-{k.id}", "s", "expired", 1, NOW))
        await push_rows_for(h.provider).save_waiting(
            tx, org, [WaitingRow(org, source, k.id, "item", f"{n}@example.com") for k in keys for n in ("a", "b")])

    await contract.in_tx(h, org, beside)


async def test_removing_a_source_and_erasing_an_org_take_exactly_their_own_rows(
    harness: PgHarness, pg_db: KernelDB, admin: asyncpg.Connection,
) -> None:
    """Two orgs with the same ids and external ids, two sources each with the same external ids; rows are pushed between two
    pages, and a page fails half way and is run again."""
    h = harness
    mine = [key() for _ in range(7)]
    # the same external ids in the second source, under its own ids, as the service derives them
    theirs = [dataclasses.replace(k, id=key().id) for k in mine]
    sources = {}
    for org in (h.org, h.other_org):
        sources[org] = await h.source(org), await h.source(org)
        await _seed(h, org, sources[org][0], mine)
        await _seed(h, org, sources[org][1], theirs)
    orgs = [h.org, h.other_org]
    gone, kept = sources[h.org]
    before = await _rows(admin, orgs)
    target = {r for r in before if r[1:3] == (h.org, gone)}
    assert {r[0] for r in target} == set(TABLES)

    async def page(limit: int = 3) -> int:
        with h.scope(h.org):
            return await h.store.delete_source_page(h.org, gone, limit)

    assert await page() == 3
    late = [key(), key()]
    await _seed(h, h.org, gone, late)
    other_late = [key()]
    await _seed(h, h.org, kept, other_late)
    now = await _rows(admin, orgs)
    target |= {r for r in now - before if r[2] == gone}
    stay = now - target

    # the job dies inside a page, after its first statement: nothing of that page is gone, and the next run finishes
    real, calls = uow.Tx._run, 0

    async def dies(tx: Any, op: str, sql: str, *args: Any, internal: bool = False) -> Any:  # noqa: ANN401
        nonlocal calls
        if "pipeshub:ingest.delete_source_" in sql:
            calls += 1
            if calls == 2:
                raise RuntimeError("the job is killed")
        return await real(tx, op, sql, *args, internal=internal)

    left = await _rows(admin, orgs)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(uow.Tx, "_run", dies)
        with pytest.raises(RuntimeError, match="killed"):
            await page(1000)
    assert calls == 2
    assert await _rows(admin, orgs) == left

    pages = 0
    while removed := await page():
        assert removed <= 3
        pages += 1
        assert stay <= await _rows(admin, orgs)
    assert pages > 1
    assert await _rows(admin, orgs) == stay

    with h.scope(h.org):
        while await pg_db.run(lambda t: erase_org_page(t, h.org, 3), write=True):
            pass
    assert await _rows(admin, orgs) == {r for r in stay if r[1] == h.other_org}


async def test_the_pages_of_one_kind_are_that_kind_in_id_order_with_no_gap_or_repeat(harness: PgHarness) -> None:
    h = harness
    source, other = await h.source(), await h.source()
    kinds = ("item", "container", "group")
    # the kinds' ids are interleaved, and another source holds ids among them
    keys = [dataclasses.replace(key(kinds[i % 3]), id=f"{source}-{i:04d}") for i in range(90)]
    await put(h, source, *keys)
    await put(h, other, *[dataclasses.replace(key(kinds[i % 3]), id=f"{source}-{i:04d}x") for i in range(90)])
    with h.scope(h.org):
        for kind in kinds:
            for limit in (1, 7, 30, 31):
                seen, after = [], None
                while True:
                    found = await h.store.page(h.org, source, kind, after, limit)
                    assert len(found.rows) <= limit
                    seen += [r.id for r in found.rows]
                    if (after := found.next) is None:
                        break
                assert seen == sorted(k.id for k in keys if k.entity == kind), (kind, limit)
