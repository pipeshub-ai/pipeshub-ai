# pyright: ignore-file

"""
MariaDB on the simulator
========================

The connectors-simulator writes a real MariaDB server's SQL and says what each account's sync must hold
(connectors/sql_sim_world.py). Cases: connectors/mariadb/MARIADB_SIM_ITS.md.
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.mariadb.sim_world import MariaDBSimWorld, run_as_root
from connectors.sql_sim_world import (
    NOT_INDEXED,
    boolean,
    multiselect,
    number,
    run_sharing_story,
    succeeded,
)
from pipeshub_client import PipeshubClientError  # type: ignore[import-not-found]

pytestmark = [pytest.mark.integration, pytest.mark.database_sim, pytest.mark.mariadb_sim,
              pytest.mark.asyncio(loop_scope="session")]

FEW = ["app_main.Orders", "app_main.empty_table", "app_main.uuid_pk"]


def only(tables: list[str]) -> dict[str, Any]:
    return {"tables": multiselect(tables)}


async def keys(w: MariaDBSimWorld) -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["type"], r["ext"]): r for r in await w.stored()}


class TestMariaDBSimAccess:

    async def test_tc_mdbsim_acc_001_who_the_connector_is_given_to(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(FEW)))
        await run_sharing_story(w, {"tables": FEW})

    async def test_tc_mdbsim_acc_002_what_each_account_may_see(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        for user in ("pipeshub_sync", "pipeshub_tables", "pipeshub_noprocess", "pipeshub_role"):
            assert succeeded(await w.start(user=user)), user
            await w.assert_matches_source(f"as {user}")
            if user == "pipeshub_tables":  # column grants only: listed, never readable
                assert w.stream((await w.by_ext())["app_main.pii_people"]["id"]).status_code == 403
        # Locked, expired, and a role that is granted but not enabled: the connector is not switched on.
        for user in ("pipeshub_locked", "pipeshub_expired", "pipeshub_role_off"):
            with pytest.raises(PipeshubClientError, match="HTTP 400"):
                await w.start(user=user)
            assert not await w.records(), f"{user} synced something"


class TestMariaDBSimSync:

    async def test_tc_mdbsim_sync_001_rows(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start())
        for kind in ("mdb_insert", "mdb_update", "mdb_delete", "mdb_truncate"):
            before = await keys(w)
            w.advance(kind)
            assert succeeded(await w.sync())
            after = await keys(w)
            revised = [k for k in after if k in before and after[k]["revision"] != before[k]["revision"]]
            assert any(t == "SQL_TABLE" for t, _ in revised), f"{kind}: no table record took a new revision"
            assert all(after[k]["id"] == before[k]["id"] for k in revised), f"{kind}: a record id changed"
            await w.assert_matches_source(kind)

    async def test_tc_mdbsim_sync_002_ddl(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start())
        for kind in ("mdb_add_column", "mdb_drop_column", "mdb_rename_column", "mdb_retype_column",
                     "mdb_rename_table", "mdb_move_out", "mdb_move_in", "mdb_swap", "mdb_drop_table",
                     "mdb_create_table", "mdb_recreate_table", "mdb_add_fk_table", "mdb_add_index"):
            before = await keys(w)
            w.advance(kind)
            assert succeeded(await w.sync()), kind
            await w.assert_matches_source(kind)
            after = await keys(w)
            for key in before.keys() & after.keys():
                if kind != "mdb_swap":  # a swap moves each record to the other name
                    assert after[key]["id"] == before[key]["id"], f"{kind}: {key} got a new record id"
            if kind in ("mdb_rename_column", "mdb_rename_table"):
                new_ids = {after[k]["id"] for k in after.keys() - before.keys()}
                assert new_ids <= {r["id"] for r in before.values()}, f"{kind}: a renamed record did not keep its id"

    async def test_tc_mdbsim_sync_003_revoke(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(user="pipeshub_tables"))
        table = next(e for e in sorted(await w.by_ext()) if "pii" not in e and "restricted" not in e)
        record = (await w.by_ext())[table]
        run_as_root(f"REVOKE SELECT ON `app_main`.`{table.split('.', 1)[1]}` FROM 'pipeshub_tables'@'%';")
        assert succeeded(await w.sync())
        assert not [r for r in await w.records()
                    if not r.get("placeholder") and (r["ext"] == table or r["ext"].startswith(f"{table}."))]
        assert w._open("admin", record["id"]) != 200, f"{table} still opens after the revoke"

    async def test_tc_mdbsim_sync_004_full_resync(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start())
        assert succeeded(await w.sync(full=True))
        before = await keys(w)
        w.advance("mdb_create_table")
        w.advance("mdb_drop_table")
        assert succeeded(await w.sync(full=True))
        after = await keys(w)
        assert after.keys() - before.keys(), "the new table was not picked up"
        assert before.keys() - after.keys(), "the dropped table is still stored"
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"
        await w.assert_matches_source("after a full resync")

    async def test_tc_mdbsim_sync_005_account_locked_later(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(FEW)))
        before = await keys(w)
        await w.disable()
        run_as_root("ALTER USER 'pipeshub_sync'@'%' ACCOUNT LOCK;")
        with pytest.raises(PipeshubClientError, match="HTTP 400"):
            await w.enable()
        assert (await keys(w)).keys() == before.keys(), "a locked account changed what is stored"


class TestMariaDBSimFilters:

    async def test_tc_mdbsim_flt_001_each_filter(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        for operator in ("in", "not_in"):
            assert succeeded(await w.start(sync_filters={"tables": multiselect(FEW, operator)})), operator
            await w.assert_matches_source(f"tables {operator}", {"tables": FEW, "tables_op": operator})
        offered = w.client.get_filter_options(w.connector_id, "tables", search="Orders")
        assert {"app_main.Orders", "app_main.orders"} <= {o["id"] for o in offered["options"]}

    async def test_tc_mdbsim_flt_002_changing_a_filter(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(FEW)))
        before = await keys(w)
        changed = [*FEW[:2], "app_main.composite_pk"]
        assert succeeded(await w.change_filters(only(changed)))
        await w.assert_matches_source("one table out, one in", {"tables": changed}, open_all=True)
        after = await keys(w)
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"


class TestMariaDBSimIndexing:

    async def test_tc_mdbsim_idx_001_manual_then_on_demand(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(FEW)))
        assert {r["indexing"] for r in await w.stored()} == {NOT_INDEXED}
        await w.reindex_one("app_main.uuid_pk")
        assert {r["indexing"] for r in await w.stored() if r["ext"] != "app_main.uuid_pk"} == {NOT_INDEXED}

    async def test_tc_mdbsim_idx_002_index_tables_off_and_on(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(FEW), manual_indexing=False,
                                       indexing={"index_stage_tables": boolean(False)}))
        assert {r["indexing"] for r in await w.stored()} == {NOT_INDEXED}
        assert succeeded(await w.start(sync_filters=only(FEW), manual_indexing=False))
        await w.wait_indexing(lambda rows: all(r["indexing"] != NOT_INDEXED for r in rows.values()),
                              "every table to be queued")


class TestMariaDBSimContent:

    async def test_tc_mdbsim_con_001_types_names_and_sizes(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        names = ["empty_table", "partitioned_events", "huge_value_1", "latin1_table", "binary_cols",
                 "ünïcödé_表_таблица", "slash/name", '"name.with.dots"', "pii_people"]
        tables = [f"app_main.{n}" for n in names]
        assert succeeded(await w.start(sync_filters=only(tables)))
        await w.assert_matches_source("odd tables", {"tables": tables}, open_all=True)
        oracle = {r["id"]: r for r in w.oracle()["records"]}
        for table in tables:
            data = await w.content(table)
            assert [c["name"] for c in data["columns"]] == [c["name"] for c in oracle[table]["columns"]], table
            if table != "app_main.huge_value_1":  # one table's document stops at 8 MiB
                assert len(data["rows"]) == min(oracle[table]["rows"], 1000), table
        huge = await w.content("app_main.huge_value_1")
        assert len(huge["rows"]) == 1, "a value over the cap keeps the first row only"
        assert (await w.content("app_main.binary_cols"))["rows"][0]["binary_1"].startswith("0x")

        assert succeeded(await w.start(sync_filters={**only(["app_main.latin1_table"]),
                                                     "max_rows_per_table": number(3)}))
        assert len((await w.content("app_main.latin1_table"))["rows"]) == 3

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "rows of a table with an INVISIBLE column and a primary key cannot be read: the byte cap names every column "
        "over a SELECT * subquery, which leaves invisible ones out "
        "(app/sources/external/mariadb/mariadb_.py:817-822)"))
    async def test_tc_mdbsim_con_002_invisible_column(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(["app_main.mariadb_type_zoo"])))
        assert (await w.content("app_main.mariadb_type_zoo"))["rows"]

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "rows of a 1000-column table cannot be read on a server with the default thread_stack: the byte cap adds one "
        "term per column and the server refuses the expression, errno 1436 "
        "(app/sources/external/mariadb/mariadb_.py:817)"))
    async def test_tc_mdbsim_con_003_very_wide_table(self, mariadb_world: MariaDBSimWorld) -> None:
        w = mariadb_world
        assert succeeded(await w.start(sync_filters=only(["app_main.wide_innodb"])))
        assert (await w.content("app_main.wide_innodb"))["rows"]
