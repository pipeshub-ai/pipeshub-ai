# pyright: ignore-file

"""
PostgreSQL on the simulator
===========================

The connectors-simulator fills a real PostgreSQL server and says what each role's sync must hold
(connectors/sql_sim_world.py). Cases: connectors/postgres/POSTGRES_SIM_ITS.md.
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.postgres.sim_world import SYNC_ROLE, PostgresSimWorld
from connectors.sql_sim_world import (
    NOT_INDEXED,
    boolean,
    multiselect,
    number,
    run_sharing_story,
    succeeded,
)
from pipeshub_client import PipeshubClientError  # type: ignore[import-not-found]

pytestmark = [pytest.mark.integration, pytest.mark.database_sim, pytest.mark.postgres_sim,
              pytest.mark.asyncio(loop_scope="session")]

SMALL = {"schemas": multiselect(["edge_keys"])}
CONTENT_SCHEMAS = ["edge_types", "edge_size", "edge_rls", "edge_priv"]


def only(schemas: list[str]) -> dict[str, Any]:
    return {"schemas": multiselect(schemas)}


async def keys(w: PostgresSimWorld) -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["type"], r["ext"]): r for r in await w.stored()}


class TestPostgresSimAccess:

    async def test_tc_pgsim_acc_001_who_the_connector_is_given_to(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=SMALL))
        assert succeeded(await w.sync(full=True))
        await run_sharing_story(w, {"schemas": ["edge_keys"]})

    async def test_tc_pgsim_acc_002_what_the_account_may_see(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source(f"everything {SYNC_ROLE} may see")
        # A person's own login role sees far less, and its connector holds exactly that.
        assert succeeded(await w.start(role="angela.smith"))
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("a person's login role", open_all=True)
        # A role that may not log in: the connector is not switched on, and holds nothing.
        with pytest.raises(PipeshubClientError, match="HTTP 400"):
            await w.start(role="dillon.green")
        assert not await w.records()


class TestPostgresSimSync:

    async def test_tc_pgsim_sync_001_rows(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        for kind in ("rows_inserted", "rows_updated", "rows_deleted", "table_truncated"):
            before = await keys(w)
            w.advance(kind)
            assert succeeded(await w.sync())
            after = await keys(w)
            revised = [k for k in after if k in before and after[k]["revision"] != before[k]["revision"]]
            assert any(t == "SQL_TABLE" for t, _ in revised), f"{kind}: no table record took a new revision"
            assert all(after[k]["id"] == before[k]["id"] for k in revised), f"{kind}: a record id changed"
            await w.assert_matches_source(kind)
            table = next(e for t, e in revised if t == "SQL_TABLE")
            rows = {t["fqn"]: t for t in w.oracle()["tables"]}[table]
            if rows["readable"]:
                assert len((await w.content(table))["rows"]) == min(rows["visibleRows"], 1000), f"{kind}: {table}"

    async def test_tc_pgsim_sync_002_ddl(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        for kind in ("column_added", "column_dropped", "column_renamed", "table_renamed", "table_moved",
                     "table_dropped", "table_created", "schema_created"):
            before = await keys(w)
            w.advance(kind)
            assert succeeded(await w.sync())
            await w.assert_matches_source(kind)
            after = await keys(w)
            if kind == "column_renamed":
                kept = {r["id"] for r in before.values()} & {after[k]["id"] for k in after.keys() - before.keys()}
                assert kept, "the renamed column's record did not keep its id"
            for key in before.keys() & after.keys():
                assert after[key]["id"] == before[key]["id"], f"{kind}: {key} got a new record id"

    async def test_tc_pgsim_sync_003_privileges(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        before = await keys(w)
        w.advance("grant_revoked")
        assert succeeded(await w.sync())
        gone = [before[k] for k in before.keys() - (await keys(w)).keys()]
        assert gone, "revoking SELECT removed nothing"
        for record in gone[:5]:
            assert w._open("admin", record["id"]) != 200, f"{record['ext']} still opens after the revoke"
        await w.assert_matches_source("SELECT revoked")
        w.advance("grant_added")
        assert succeeded(await w.sync())
        await w.assert_matches_source("SELECT granted")

    async def test_tc_pgsim_sync_004_full_resync(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        assert succeeded(await w.sync(full=True))
        before = await keys(w)
        # Unseen by the connector until the full sync: one table made, one dropped (among those a full sync holds).
        had = w.expected()["SQL_TABLE"]
        while not w.expected()["SQL_TABLE"] - had:
            w.advance("table_created")
        while not had - w.expected()["SQL_TABLE"]:
            w.advance("table_dropped")
        assert succeeded(await w.sync(full=True))
        after = await keys(w)
        assert after.keys() - before.keys(), "the new table was not picked up"
        assert before.keys() - after.keys(), "the dropped table is still stored"
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"
        await w.assert_matches_source("after a full resync")

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "an incremental sync lists tables from pg_class without requiring USAGE on their schema "
        "(app/sources/external/postgres/postgres_.py:1598 get_table_stats), unlike a full sync, which walks "
        "information_schema.schemata: it stores tables the role cannot read, and the next full sync removes them"))
    async def test_tc_pgsim_sync_005_incremental_holds_what_full_holds(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start())
        assert succeeded(await w.sync(full=True))
        full = set(await keys(w))
        assert succeeded(await w.sync())
        assert set(await keys(w)) == full

    async def test_tc_pgsim_sync_006_sign_in_refused(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=SMALL))
        before = set(await keys(w))
        await w.disable()
        auth = {"authType": w.auth_type, **w.auth(password="not-the-password")}
        w.client.update_connector_config(w.connector_id, {"auth": auth})
        with pytest.raises(PipeshubClientError, match="HTTP 400"):
            await w.enable()
        assert set(await keys(w)) == before, "a refused sign-in changed what is stored"


class TestPostgresSimFilters:

    async def test_tc_pgsim_flt_001_each_filter(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        tables = ["edge_keys.parent", "edge_types.all_types"]
        cases = (
            ("schemas in", {"schemas": multiselect(["billing", "edge_keys"])}, {"schemas": ["billing", "edge_keys"]}),
            ("schemas not_in", {"schemas": multiselect(["billing"], "not_in")},
             {"schemas": ["billing"], "schemas_op": "not_in"}),
            ("tables in", {"tables": multiselect(tables)}, {"tables": tables}),
            ("tables not_in", {"tables": multiselect(tables, "not_in")}, {"tables": tables, "tables_op": "not_in"}),
        )
        for label, filters, scope in cases:
            assert succeeded(await w.start(sync_filters=filters)), label
            assert succeeded(await w.sync(full=True)), label
            await w.assert_matches_source(label, scope)
        offered = w.client.get_filter_options(w.connector_id, "schemas", search="edge_")
        assert {"edge_keys", "edge_types"} <= {o["id"] for o in offered["options"]}

    async def test_tc_pgsim_flt_002_changing_a_filter(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=only(["edge_keys", "billing"])))
        before = await keys(w)
        assert succeeded(await w.change_filters(only(["edge_keys", "inventory"])))
        await w.assert_matches_source("billing out, inventory in", {"schemas": ["edge_keys", "inventory"]},
                                      open_all=True)
        after = await keys(w)
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"


class TestPostgresSimIndexing:

    async def test_tc_pgsim_idx_001_manual_then_on_demand(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=SMALL))
        assert {r["indexing"] for r in await w.stored()} == {NOT_INDEXED}
        table = sorted(await w.by_ext())[0]
        await w.reindex_one(table)
        assert {r["indexing"] for r in await w.stored() if r["ext"] != table} == {NOT_INDEXED}

    async def test_tc_pgsim_idx_002_index_tables_off_and_on(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=SMALL, manual_indexing=False,
                                       indexing={"index_stage_tables": boolean(False)}))
        assert {r["indexing"] for r in await w.stored()} == {NOT_INDEXED}
        assert succeeded(await w.start(sync_filters=SMALL, manual_indexing=False))
        await w.wait_indexing(lambda rows: all(r["indexing"] != NOT_INDEXED for r in rows.values()),
                              "every table to be queued")


class TestPostgresSimContent:

    async def test_tc_pgsim_con_001_types_sizes_and_row_security(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters=only(CONTENT_SCHEMAS)))
        oracle = {t["fqn"]: t for t in w.oracle(schemas=CONTENT_SCHEMAS)["tables"]}
        stored = await w.by_ext()
        assert stored.keys() == oracle.keys()
        for fqn, table in sorted(oracle.items()):
            if not table["columns"]:
                continue  # TC-PGSIM-CON-002
            resp = w.stream(stored[fqn]["id"])
            if not table["readable"]:
                assert resp.status_code == 403, f"{fqn} is unreadable to the role: HTTP {resp.status_code}"
                continue
            assert resp.status_code == 200, f"{fqn}: HTTP {resp.status_code} {resp.text[:300]}"
            data = resp.json()
            assert [c["name"] for c in data["columns"]] == [c.rsplit(".", 1)[-1] for c in table["columnIds"]], fqn
            if fqn == "edge_size.big_rows":  # one table's document stops at 8 MiB
                assert 0 < len(data["rows"]) <= table["visibleRows"] and len(resp.content) < 10 * 1024 * 1024
            else:
                assert len(data["rows"]) == min(table["visibleRows"], 1000), fqn
        row = (await w.content("edge_types.all_types"))["rows"][0]
        assert isinstance(row["c_jsonb"], dict) and row["c_textarr"] == ["t1", "u1"], row
        assert row["c_bytea"].startswith("\\x"), row["c_bytea"]
        column = await w.content("simdb.edge_types.all_types.c_int", "SQL_COLUMN")
        assert column["column_name"] == "c_int" and column["data_type"] == "integer"

        assert succeeded(await w.start(sync_filters={**only(["edge_types"]), "max_rows_per_table": number(7)}))
        assert len((await w.content("edge_types.all_types"))["rows"]) == 7

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "a table with no columns is stored, but opening its content answers 404 'no longer exists': get_table_info "
        "reads an empty column list as a missing table (app/sources/external/postgres/postgres_.py:845-849)"))
    async def test_tc_pgsim_con_002_table_without_columns(self, postgres_world: PostgresSimWorld) -> None:
        w = postgres_world
        assert succeeded(await w.start(sync_filters={"tables": multiselect(["edge_types.no_columns"])}))
        await w.content("edge_types.no_columns")

