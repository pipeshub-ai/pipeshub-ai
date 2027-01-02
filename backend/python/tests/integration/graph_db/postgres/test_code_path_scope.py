"""A code path is looked up within its connector and repo on PostgreSQL: the neighbour tool answers exactly as the org-wide lookup did, under every
way a repo is named and with none (the ambiguity report), and reads the same few documents whether 10 or 200 repos hold the path. Rows written
before the scope existed are filled by the start-up backfill, which a crash leaves unmarked and a second run finishes.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_ADMIN_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import logging
import os

import pytest

from app.agents.actions.code_graph import ops
from app.migrations import code_path_scope_migration as migration
from tests.integration.graph_db import code_path_scope_support as world_of

from .pg_support import new_org
from .test_kg_derivation import ctx
from .test_kg_read import _admin

# The backfill reads and marks every organisation of the database: these run alone.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.pg_table_lock]
LOG = logging.getLogger("code-path-scope")


@pytest.fixture(autouse=True)
def _enforce_org_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """The product's default mode: the backfill calls the store with no org under a system context, which only an org_optional method allows."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")


async def _one_call(p, org: str, connector: str, world: dict, counter: world_of.RowCounter) -> int:
    before = counter.rows
    with ctx(org):
        await world_of.get_neighbour_impl(graph_provider=p, connector_id=connector, org_id=org, user_id=world["user_id"], repo="acme/repo3",
                                          file_path=world_of.PATH, qualified_name="function:main", direction="any", depth=1)
    return counter.rows - before


async def test_the_scoped_lookup_answers_as_the_org_wide_one_and_reads_the_same_rows_at_10_and_200_repos(pg_provider, monkeypatch) -> None:
    counter = world_of.RowCounter(pg_provider)
    counter.install(monkeypatch)
    reads: dict[str, dict[int, int]] = {"org-wide": {}, "scoped": {}}
    for repos in (10, 200):
        org, connector = new_org(), "conn-code"
        with ctx(org):
            world = await world_of.write_world(pg_provider, org, connector, repos)
        ops._SCOPED_ORGS.clear()
        with ctx(org):
            assert not await migration.scope_ready(pg_provider, org)
            before = await world_of.answers(pg_provider, org, connector, world)
        reads["org-wide"][repos] = await _one_call(pg_provider, org, connector, world, counter)
        await world_of.backfill(pg_provider, LOG)
        with ctx(org):
            assert await migration.scope_ready(pg_provider, org)
            after = await world_of.answers(pg_provider, org, connector, world)
        reads["scoped"][repos] = await _one_call(pg_provider, org, connector, world, counter)
        assert after == before
        assert before["acme/repo3"].get("neighbors") is not None and "error" not in before["acme/repo3"], before["acme/repo3"]
        assert before["None"].get("raised") == "AmbiguousRepoError", before["None"]       # 10 or 200 repos hold the path: the ambiguity is reported
    assert reads["scoped"][200] == reads["scoped"][10], reads
    assert reads["org-wide"][200] > reads["org-wide"][10], reads              # the old lookup read every repo's file at the path


async def test_rows_written_before_the_scope_are_filled_and_a_backfill_cut_short_leaves_no_marker(pg_provider, monkeypatch) -> None:
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 5)
    await _admin("UPDATE graph.nodes SET doc = doc - 'connectorId' - 'recordGroupId' WHERE org_id = $1 AND coll = 'codeFiles'", org)
    await _admin("UPDATE graph.nodes SET doc = doc - 'repoKey' WHERE org_id = $1 AND coll = 'recordGroups'", org)
    ops._SCOPED_ORGS.clear()
    with ctx(org):
        before = await world_of.answers(pg_provider, org, connector, world)

    real = pg_provider.backfill_code_path_scope
    calls = {"n": 0}

    async def cut_short(limit: int = 5000, *, org_id: str | None = None, cursor: object = None) -> int:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("stopped mid-backfill")
        return await real(limit=3, org_id=org_id, cursor=cursor)
    monkeypatch.setattr(pg_provider, "backfill_code_path_scope", cut_short)
    await world_of.backfill(pg_provider, LOG)      # the org's failure is logged; it stays unmarked
    with ctx(org):
        assert not await migration.scope_ready(pg_provider, org)
        assert await world_of.answers(pg_provider, org, connector, world) == before      # half-filled rows: still the org-wide lookup
    monkeypatch.setattr(pg_provider, "backfill_code_path_scope", real)

    assert await world_of.backfill(pg_provider, LOG) > 0
    with ctx(org):
        assert await migration.scope_ready(pg_provider, org)
        files = {d["_key"]: d for d in await pg_provider.get_nodes_by_field_in("codeFiles", "_key", world["records"], raise_on_error=True)}
        groups = {d["_key"]: d for d in await pg_provider.get_nodes_by_field_in("recordGroups", "_key", [g for pair in world["groups"] for g in pair],
                                                                                  raise_on_error=True)}
        assert {(d["connectorId"], d["recordGroupId"]) for d in files.values()} == {(connector, code) for _, code in world["groups"]}
        assert {groups[top]["repoKey"] for top, _ in world["groups"]} == {f"repo{i}" for i in range(5)}
        assert {groups[code]["repoKey"] for _, code in world["groups"]} == {"code repository"}
        assert await world_of.answers(pg_provider, org, connector, world) == before


async def test_a_repo_key_is_the_casefolded_last_segment() -> None:
    from app.models.entities import repo_key
    assert repo_key("Acme/Straße") == "strasse" and repo_key("solo") == "solo" and repo_key("a/") == "" and repo_key(None) is None


@pytest.mark.parametrize("how", ["batch_update_nodes", "update_node", "batch_upsert_nodes", "batch_upsert_records"])
async def test_a_code_record_moved_to_another_repo_is_found_in_the_new_repo_only(pg_provider, how) -> None:
    """The scoped lookup reads the code file's copy of its record's group: every write that moves the record moves the copy with it."""
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 5)
    await world_of.backfill(pg_provider, LOG)
    moved, new_group = world["records"][3], world["groups"][4][1]
    with ctx(org):
        if how == "batch_update_nodes":
            await pg_provider.batch_update_nodes([{"id": moved, "recordGroupId": new_group}], "records")
        elif how == "update_node":
            await pg_provider.update_node(moved, "records", {"recordGroupId": new_group})
        elif how == "batch_upsert_records":
            await pg_provider.batch_upsert_records([world["record_objects"][3].model_copy(update={"record_group_id": new_group})])
        else:
            doc = await pg_provider.get_document(moved, "records")
            await pg_provider.batch_upsert_nodes([{**doc, "recordGroupId": new_group}], "records")
        scoped = {repo: await world_of.records_at(pg_provider, org, connector, world, repo) for repo in ("acme/repo3", "acme/repo4")}
    assert scoped == {"acme/repo3": [], "acme/repo4": sorted([moved, world["records"][4]])}, scoped
    ops._SCOPED_ORGS.clear()
    await _admin("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'syncPoints'", org)          # the org-wide lookup, as the oracle
    with ctx(org):
        assert {repo: await world_of.records_at(pg_provider, org, connector, world, repo) for repo in ("acme/repo3", "acme/repo4")} == scoped


async def test_a_write_of_other_records_or_without_the_scope_fields_does_no_code_file_work(pg_provider, monkeypatch) -> None:
    """The scope copy costs nothing where it cannot change anything: an upsert of other record types runs the writer's own statement alone,
    a patch that sets neither field runs exactly the original statement (code records too), after the lock when it has several records, and a code record written with the scope it had
    rewrites no code file."""
    from app.core.db import uow
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 3)
    ran: list[str] = []
    real = uow.Tx._run

    async def run(self, op, sql, *args, internal=False) -> object:
        if "pipeshub:graph." in sql.split("*/", 1)[0]:     # the writer's statements, not the kg flush beside them
            ran.append(sql.split("*/", 1)[0])
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", run)
    files = [{"_key": f"file-{i}", "orgId": org, "recordName": f"f{i}.txt", "recordType": "FILE", "connectorId": connector, "recordGroupId": world["groups"][0][1],
              "externalRecordId": f"ext-file-{i}", "origin": "CONNECTOR", "connectorName": "GITHUB", "version": 1} for i in range(20)]
    with ctx(org):
        await pg_provider.batch_upsert_nodes(files, "records")
        assert not [s for s in ran if "scope" in s], ran            # a record type the upsert knows: its own statement alone
        ran.clear()
        await pg_provider.batch_update_nodes([{"id": r, "updatedAtTimestamp": 1} for r in world["records"]], "records")
        await pg_provider.update_node(world["records"][0], "records", {"updatedAtTimestamp": 2})
        assert ran == ["/* pipeshub:graph.batch_update_nodes_lock ", "/* pipeshub:graph.batch_update_nodes ", "/* pipeshub:graph.update_node "], ran
    before = await _code_file_versions(org)
    with ctx(org):
        doc = await pg_provider.get_document(world["records"][0], "records")
        await pg_provider.batch_upsert_nodes([doc], "records")                                     # a code record, its scope unchanged
        await pg_provider.batch_update_nodes([{"id": world["records"][0], "recordGroupId": doc["recordGroupId"]}], "records")
    assert await _code_file_versions(org) == before


async def _code_file_versions(org: str) -> dict[str, str]:
    """Each code file's row version (xmin): a rewrite changes it."""
    import asyncpg
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return {r["id"]: r["v"] for r in await con.fetch("SELECT id, xmin::text AS v FROM graph.nodes WHERE org_id = $1 AND coll = 'codeFiles'", org)}
    finally:
        await con.close()


async def test_two_writers_moving_one_code_record_leave_its_code_file_where_the_record_ends(pg_provider) -> None:
    """Writer 1 moves the record to B and holds its transaction; writer 2 moves it back to A and waits for the row. The code file ends with
    the record's final group, A: each writer copies the record as its own transaction left it."""
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 2)
    rid, a, b = world["records"][0], world["groups"][0][1], world["groups"][1][1]
    with ctx(org):
        tid = await pg_provider.begin_transaction(read=[], write=["records", "codeFiles"])
        await pg_provider.update_node(rid, "records", {"recordGroupId": b}, transaction=tid)
        second = asyncio.ensure_future(_move(pg_provider, org, rid, a))
        await asyncio.sleep(0.5)
        assert not second.done()                                     # waiting for writer 1's row
        await pg_provider.commit_transaction(tid)
        await second
        record = await pg_provider.get_document(rid, "records")
        code_file = await pg_provider.get_document(rid, "codeFiles")
    assert record["recordGroupId"] == a and code_file["recordGroupId"] == a, (record["recordGroupId"], code_file["recordGroupId"])


async def _move(p, org: str, rid: str, group: str) -> None:
    with ctx(org):
        await p.batch_update_nodes([{"id": rid, "recordGroupId": group}], "records")


async def test_a_code_record_whose_group_is_cleared_clears_its_code_files_group(pg_provider) -> None:
    """An upsert that sets the group to null (the clear runs before the merge) takes the null to the code file."""
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 2)
        rid = world["records"][0]
        doc = await pg_provider.get_document(rid, "records")
        await pg_provider.batch_upsert_nodes([{**doc, "recordGroupId": None}], "records")
        assert (await pg_provider.get_document(rid, "codeFiles")).get("recordGroupId") is None


async def test_a_batch_that_updates_nothing_while_rows_remain_does_not_end_the_backfill(pg_provider, monkeypatch) -> None:
    await world_of.early_zero_backfill(pg_provider, LOG, monkeypatch, _strip)


async def _strip(org: str) -> None:
    await _admin("UPDATE graph.nodes SET doc = doc - 'connectorId' - 'recordGroupId' WHERE org_id = $1 AND coll = 'codeFiles'", org)
    await _admin("UPDATE graph.nodes SET doc = doc - 'repoKey' WHERE org_id = $1 AND coll = 'recordGroups'", org)


async def test_an_external_org_is_not_walked(pg_provider) -> None:
    await world_of.external_org_is_not_walked(pg_provider, LOG, _strip)


async def test_many_orgs_with_nothing_pending_cost_one_pass(pg_provider, monkeypatch) -> None:
    await world_of.many_orgs_with_nothing_pending_cost_one_pass(pg_provider, LOG, monkeypatch)


async def test_several_orgs_are_filled_and_a_second_start_does_nothing(pg_provider, monkeypatch) -> None:
    await world_of.several_orgs_are_filled_and_a_second_start_does_nothing(pg_provider, LOG, monkeypatch, _strip)


async def test_an_org_with_leftovers_does_not_keep_another_org_unmarked(pg_provider, monkeypatch) -> None:
    await world_of.org_with_leftovers_does_not_block_another(pg_provider, LOG, monkeypatch, _strip)


async def test_the_walk_resumes_after_the_last_key(pg_provider, monkeypatch) -> None:
    await world_of.keyed_walk_reads_each_code_file_once(pg_provider, LOG, monkeypatch, _strip)


async def test_the_keyset_page_seeks_past_the_cursor_instead_of_reading_the_org(pg_provider) -> None:
    """A page past the cursor reads about its own rows: 30,000 unscoped code files, the page after the 29,900th, a few dozen buffers (a scan sorted by a
    collation the primary key does not have read every page of the org)."""
    import asyncpg

    from app.services.graph_db.postgres.codegraph import CODE_FILE_SCOPE_PAGE_SQL
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.fail("PG_ADMIN_URL is not set")
    org = new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'codeFiles', 'f' || lpad(i::text, 6, '0'),
            jsonb_build_object('filePath', 'src/' || i || '/main.py', 'pad', repeat('x', 200)) FROM generate_series(1, 30000) i""", org)
        await con.execute("ANALYZE graph.nodes")
        plan = "\n".join(r[0] for r in await con.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + CODE_FILE_SCOPE_PAGE_SQL.replace("/* pipeshub:graph.code_file_scope_page */", ""),
                                                         org, "f029900", 100))
    finally:
        await con.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
        await con.close()
    assert "Seq Scan" not in plan and "Sort" not in plan, plan
    buffers = [int(x) for x in __import__("re").findall(r"shared hit=(\d+)", plan.split("Planning")[0])]
    assert buffers and max(buffers) < 300, plan


async def test_unscoped_rows_written_after_the_settle_are_still_found(pg_provider) -> None:
    await world_of.unscoped_rows_after_the_settle_are_still_found(pg_provider, LOG, _strip)


async def test_both_scoped_lookups_read_the_code_files_by_the_path_index(pg_provider) -> None:
    """The scoped lookup and the one for rows without the scope both go through ``graph.code_files_by_path`` (the path's hash index, the key filters applied to what
    it finds): the plan of its page statement, on 30,000 code files at 3,000 paths, is an index scan, not a scan of the org."""
    import asyncpg
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.fail("PG_ADMIN_URL is not set")
    org = new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'codeFiles', 'f' || lpad(i::text, 6, '0'),
            jsonb_build_object('filePath', 'src/' || (i % 3000) || '/main.py', 'connectorId', 'c', 'pad', repeat('x', 100)) FROM generate_series(1, 30000) i""", org)
        await con.execute("ANALYZE graph.nodes")
        for keys, vals in ((["connectorId"], ['"c"']), (["connectorId"], ["null"])):
            plan = "\n".join(r[0] for r in await con.fetch("""EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) SELECT n.id FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'codeFiles' AND hashtext(n.doc->>'filePath') = hashtext($2) AND n.doc->>'filePath' IS NOT DISTINCT FROM $2
                AND NOT EXISTS (SELECT 1 FROM unnest($3::text[], $4::jsonb[]) f(k, v) WHERE coalesce(n.doc->f.k, 'null'::jsonb) IS DISTINCT FROM f.v)
                AND n.id > '' ORDER BY hashtext(n.doc->>'filePath'), n.id LIMIT 1000""", org, "src/7/main.py", keys, vals))
            assert "Index" in plan and "Seq Scan" not in plan, (vals, plan)
    finally:
        await con.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
        await con.close()


@pytest.mark.parametrize("state", ["unkeyed", "keyed_child", "stale_key"])
@pytest.mark.parametrize("how", world_of.RECORD_WRITE_PATHS)
async def test_a_code_record_write_stamps_the_repo_key_of_an_old_build_group(pg_provider, how, state) -> None:
    await world_of.new_build_write_stamps_the_repo_key_of_an_old_build_group(pg_provider, LOG, _strip, how, state)

async def test_a_marked_org_is_skipped_and_an_unmarked_one_is_filled(pg_provider, monkeypatch) -> None:
    await world_of.marked_org_is_skipped(pg_provider, LOG, monkeypatch, _strip)


async def test_the_stamp_leaves_another_orgs_group_alone(pg_provider) -> None:
    await world_of.stamp_leaves_another_orgs_group_alone(pg_provider, LOG, _strip)


async def test_the_code_scope_sweep_walks_internal_organisations_only(pg_provider) -> None:
    """An external organisation (an account or entity of an org) holds no code files: the store-wide backfill does not enumerate it. On PostgreSQL its node
    lives in its parent's partition, so the sweep lists the parent once (a set of org ids) and never a partition of its own."""
    from app.config.constants.arangodb import CollectionNames
    from app.core.org_context import system
    org, external = new_org(), new_org()
    with ctx(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "isActive": True, "name": "internal"}], CollectionNames.ORGS.value)
        await pg_provider.batch_upsert_nodes([{"_key": external, "accountType": "enterprise", "isActive": True, "name": "Acme Ltd", "isExternal": True,
                                               "parentOrgId": org}], CollectionNames.ORGS.value)
    with system("code-path-scope-test"):
        swept = await pg_provider._code_scope_orgs(None)
    assert org in swept and external not in swept, (org in swept, external in swept)


async def test_a_new_orgs_fill_beside_a_skipped_org_resumes_by_key(pg_provider, monkeypatch) -> None:
    await world_of.per_org_fill_resumes_by_key(pg_provider, LOG, monkeypatch, _strip)


@pytest.mark.parametrize("how", world_of.GENERIC_RECORD_WRITERS)
async def test_a_generic_write_that_sets_a_records_group_stamps_its_repo_key(pg_provider, how) -> None:
    await world_of.new_build_write_stamps_the_repo_key_of_an_old_build_group(pg_provider, LOG, _strip, how)


async def test_the_stamp_costs_one_read_and_no_write_when_every_key_is_current(pg_provider, monkeypatch) -> None:
    """The connectors' write path pays one statement for the groups and their parents when every key is current, and a write only when one differs:
    this is the cost budget (the stamp's share of a batch is one planned statement, 10 % of a 1,000-record batch at 300,000 code files)."""
    from app.core.db import Tx
    org, connector = new_org(), "conn-code"
    with ctx(org):
        world = await world_of.write_world(pg_provider, org, connector, 3)
    statements: list[str] = []
    real_fetch, real_execute = Tx.fetch, Tx.execute

    async def fetch(self, sql, *args, **kwargs):  # noqa: ANN202
        statements.append(sql)
        return await real_fetch(self, sql, *args, **kwargs)

    async def execute(self, sql, *args, **kwargs):  # noqa: ANN202
        statements.append(sql)
        return await real_execute(self, sql, *args, **kwargs)
    monkeypatch.setattr(Tx, "fetch", fetch)
    monkeypatch.setattr(Tx, "execute", execute)
    with ctx(org):
        await pg_provider.batch_upsert_records(world["record_objects"])
    stamp = [s for s in statements if "graph.code_record_groups" in s or "graph.stamp_repo_keys" in s]
    assert [("code_record_groups" in s) for s in stamp] == [True], stamp          # one read, no write


async def test_the_stamps_group_read_probes_by_id_before_the_partition_is_analysed(pg_provider) -> None:
    """Right after an org's groups are first written the partition has no statistics: the read of the groups a batch names must still be one probe per
    group by id (it read every group of the org per record: 52,000 buffers against 360)."""
    import asyncpg

    from app.services.graph_db.postgres.base import _CODE_RECORD_GROUPS
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.fail("PG_ADMIN_URL is not set")
    org = new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        async with con.transaction():          # nothing committed, nothing analysed
            await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'recordGroups', 'g' || lpad(i::text, 5, '0'),
                jsonb_build_object('groupName', 'acme/repo' || i, 'connectorId', 'c', 'externalGroupId', 'x' || i, 'parentExternalGroupId', 'p' || (i % 50),
                                   'repoKey', 'repo' || i) FROM generate_series(1, 2000) i""", org)
            await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'recordGroups', 'top' || i,
                jsonb_build_object('groupName', 'acme/top' || i, 'connectorId', 'c', 'externalGroupId', 'p' || i) FROM generate_series(0, 49) i""", org)
            await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'records', 'r' || i,
                jsonb_build_object('recordType', 'CODE_FILE', 'recordGroupId', 'g' || lpad(((i % 50) + 1)::text, 5, '0')) FROM generate_series(1, 1000) i""", org)
            plan = "\n".join(r[0] for r in await con.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + _CODE_RECORD_GROUPS.replace("/* pipeshub:graph.code_record_groups */", ""),
                                                             org, [f"r{i}" for i in range(1, 1001)]))
            top = plan.splitlines()
            buffers = [int(x) for line in top for x in __import__("re").findall(r"shared hit=(\d+)", line)][:1]
            raise _Rollback
    except _Rollback:
        pass
    finally:
        await con.close()
    assert "Join Filter" not in plan, plan
    assert buffers and buffers[0] < 8000, (buffers, plan)


class _Rollback(Exception):
    pass


async def test_a_stamp_in_a_skipped_org_clears_its_wait(pg_provider) -> None:
    await world_of.stamp_clears_the_skipped_record(pg_provider, LOG, _strip)


async def test_many_orgs_beside_a_skipped_org_cost_no_store_wide_read(pg_provider, monkeypatch) -> None:
    await world_of.many_orgs_beside_a_skipped_org_cost_no_store_wide_read(pg_provider, LOG, monkeypatch, _strip)


async def test_the_page_fill_probes_by_id_before_the_partition_is_analysed(pg_provider) -> None:
    """The fill of one page of 20 code files, in an org of 20,000 whose partition nothing has analysed yet: a probe by key for each, not a scan of the org."""
    import re

    import asyncpg

    from app.services.graph_db.postgres.codegraph import CODE_FILE_SCOPE_FILL_SQL
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.fail("PG_ADMIN_URL is not set")
    org = new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        async with con.transaction():
            await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'codeFiles', 'f' || lpad(i::text, 6, '0'), '{"filePath": "x"}'::jsonb
                FROM generate_series(1, 20000) i""", org)
            await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'records', 'f' || lpad(i::text, 6, '0'),
                '{"connectorId": "c", "recordGroupId": "g"}'::jsonb FROM generate_series(1, 20000) i""", org)
            plan = "\n".join(r[0] for r in await con.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + CODE_FILE_SCOPE_FILL_SQL.replace("/* pipeshub:graph.backfill_code_file_scope_page */", ""),
                                                             org, [f"f{i:06d}" for i in range(1, 21)]))
            raise _Rollback
    except _Rollback:
        pass
    finally:
        await con.close()
    assert "Seq Scan" not in plan, plan
    # The statement's own reads only: planning's catalog reads (``Planning: Buffers``) grow with every index and trigger the schema gains.
    hit = [int(x) for x in re.findall(r"shared hit=(\d+)", plan.split("\nPlanning:")[0])]
    assert hit and max(hit) < 2000, (hit, plan)


async def test_a_listing_pinned_to_one_repo_names_nothing_of_another(pg_provider) -> None:
    await world_of.a_pinned_listing_keeps_to_its_repo(pg_provider, LOG, ctx, new_org)
