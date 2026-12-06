# pyright: ignore-file

"""
Snowflake on the simulator
==========================

The connectors-simulator answers the SQL API of one generated account and says what a user and role's sync must hold
(connectors/sql_sim_world.py). Cases: connectors/snowflake/SNOWFLAKE_SIM_ITS.md.
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.snowflake.sim_world import SnowflakeSimWorld
from connectors.sql_sim_world import (
    NOT_INDEXED,
    boolean,
    multiselect,
    number,
    run_sharing_story,
    succeeded,
)

pytestmark = [pytest.mark.integration, pytest.mark.database_sim, pytest.mark.snowflake_sim,
              pytest.mark.asyncio(loop_scope="session")]

STAGE = "RAW.OPS_2.REPORTS"
STATEMENTS = "^/api/v2/statements"


async def keys(w: SnowflakeSimWorld) -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["type"], r["ext"]): r for r in await w.stored()}


class TestSnowflakeSimAccess:

    async def test_tc_sfsim_acc_001_who_the_connector_is_given_to(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        want = w.expected(databases=["CRM"])
        tables = sorted(want["SQL_TABLE"])[:3]
        assert succeeded(await w.start(sync_filters={"databases": multiselect(["CRM"]),
                                                     "tables": multiselect(tables)}))
        await run_sharing_story(w, {"databases": ["CRM"], "tables": tables})

    async def test_tc_sfsim_acc_002_what_each_role_may_see(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start())
        await w.assert_matches_source("as the reader role")
        reader = set(await keys(w))
        assert succeeded(await w.start(user="SVC_PIPESHUB_ADMIN", role="PIPESHUB_ADMIN"))
        await w.assert_matches_source("as the admin role")
        assert set(await keys(w)) != reader, "the two roles see the same account, so this proves nothing"

    @pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
        "no stage file can be opened, by its creator either: a file names its stage (a record group) as its parent "
        "record (app/connectors/sources/snowflake/connector.py:1373), so no inherit-permissions edge is written "
        "(app/connectors/core/base/data_processor/data_source_entities_processor.py:2494)"))
    async def test_tc_sfsim_acc_003_stage_files_open(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start(sync_filters={"stages": multiselect([STAGE])}))
        files = await w.by_ext("FILE")
        assert files
        record = files[sorted(files)[0]]
        assert w._open("admin", record["id"]) == 200


class TestSnowflakeSimSync:

    async def test_tc_sfsim_sync_001_changes(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start())
        seen: set[str] = set()
        for round_ in range(3):
            before = await keys(w)
            done = w.advance(20)
            seen |= {c["kind"] for c in done.get("changes", [])}
            assert succeeded(await w.sync())
            await w.assert_matches_source(f"changes, batch {round_ + 1}")
            after = await keys(w)
            for key in before.keys() & after.keys():
                assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"
            assert any(after[k]["revision"] != before[k]["revision"] for k in before.keys() & after.keys())
        assert {"sf_table_renamed", "sf_table_dropped", "sf_table_created"} & seen, seen

    async def test_tc_sfsim_sync_002_full_resync(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start())
        before = await keys(w)
        w.advance(40)
        assert succeeded(await w.sync(full=True))
        after = await keys(w)
        assert after.keys() - before.keys() and before.keys() - after.keys()
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"
        await w.assert_matches_source("after a full resync")

    async def test_tc_sfsim_sync_003_expired_token(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start(sync_filters={"databases": multiselect(["CRM"])}))
        before = set(await keys(w))
        w.sim.call("POST", "/_sim/snowflake/ops", [{"op": "expire_pats"}])
        try:
            assert not succeeded(await w.sync())
            assert set(await keys(w)) == before, "an expired token changed what is stored"
        finally:
            w.restore_source()
        assert succeeded(await w.sync())
        await w.assert_matches_source("token valid again", {"databases": ["CRM"]})

    async def test_tc_sfsim_sync_004_rate_limit_and_outage(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start(sync_filters={"databases": multiselect(["CRM"])}))
        before = set(await keys(w))
        try:
            w.sim.set_fault(STATEMENTS, 429, max_times=2)
            assert succeeded(await w.sync(full=True)), "two 429s were not retried"
            await w.assert_matches_source("after two 429s", {"databases": ["CRM"]})
            w.sim.set_fault(STATEMENTS, 503)
            assert not succeeded(await w.sync())
            assert set(await keys(w)) == before, "an outage changed what is stored"
        finally:
            w.sim.clear_faults()


class TestSnowflakeSimFilters:

    async def test_tc_sfsim_flt_001_each_filter(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        everything = w.expected()
        tables = sorted(everything["SQL_TABLE"])[:2]
        views = sorted(everything["SQL_VIEW"])[:1]
        files = sorted(f for f in everything["FILE"] if f.startswith(f"{STAGE}/"))[:2]
        cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("databases in", {"databases": multiselect(["CRM"])}, {"databases": ["CRM"]}),
            ("databases not_in", {"databases": multiselect(["CRM"], "not_in")}, {"without": ("CRM",)}),
            ("schemas in", {"schemas": multiselect(["RAW.PUBLIC"])}, {"schemas": ["RAW.PUBLIC"]}),
            ("schemas not_in", {"schemas": multiselect(["RAW.PUBLIC"], "not_in")}, {"without": ("RAW.PUBLIC",)}),
            ("tables, views, stages and files in",
             {"tables": multiselect(tables), "views": multiselect(views), "stages": multiselect([STAGE]),
              "files": multiselect(files)},
             {"tables": tables, "views": views, "stages": [STAGE], "files": files}),
            ("tables not_in", {"tables": multiselect(tables, "not_in")}, {"without": tuple(tables)}),
        ]
        for label, filters, scope in cases:
            assert succeeded(await w.start(sync_filters=filters)), label
            await w.assert_matches_source(label, scope)
        offered = w.client.get_filter_options(w.connector_id, "databases")
        assert {"CRM", "RAW"} <= {o["id"] for o in offered["options"]}

    async def test_tc_sfsim_flt_002_changing_a_filter(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start(sync_filters={"databases": multiselect(["CRM", "EDW"])}))
        before = await keys(w)
        assert succeeded(await w.change_filters({"databases": multiselect(["CRM", "RAW"])}))
        await w.assert_matches_source("EDW out, RAW in", {"databases": ["CRM", "RAW"]})
        after = await keys(w)
        for key in before.keys() & after.keys():
            assert after[key]["id"] == before[key]["id"], f"{key} got a new record id"


class TestSnowflakeSimIndexing:

    async def test_tc_sfsim_idx_001_manual_then_on_demand(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start(sync_filters={"databases": multiselect(["CRM"])}))
        assert {r["indexing"] for r in await w.stored()} == {NOT_INDEXED}
        table = sorted(await w.by_ext())[0]
        await w.reindex_one(table)
        assert {r["indexing"] for r in await w.stored() if r["ext"] != table} == {NOT_INDEXED}

    @pytest.mark.parametrize("off, record_type", [("index_stage_tables", "SQL_TABLE"),
                                                  ("index_stage_views", "SQL_VIEW"),
                                                  ("index_stage_files", "FILE")])
    async def test_tc_sfsim_idx_002_one_type_off(self, snowflake_world: SnowflakeSimWorld, off: str,
                                                 record_type: str) -> None:
        w = snowflake_world
        # One schema holding tables and views, and one holding the stage.
        assert succeeded(await w.start(sync_filters={"schemas": multiselect(["EDW.MARTS", "RAW.OPS_2"])},
                                       manual_indexing=False, indexing={off: boolean(False)}))
        excluded = await w.by_ext(record_type)
        assert excluded and {r["indexing"] for r in excluded.values()} == {NOT_INDEXED}, record_type
        other = "SQL_VIEW" if record_type == "SQL_TABLE" else "SQL_TABLE"
        await w.wait_indexing(lambda rows: all(r["indexing"] != NOT_INDEXED for r in rows.values()),
                              f"{other} records to be queued", other)


class TestSnowflakeSimContent:

    async def test_tc_sfsim_con_001_names_types_and_views(self, snowflake_world: SnowflakeSimWorld) -> None:
        w = snowflake_world
        assert succeeded(await w.start())
        answer = w.oracle()
        tables = [t for t in sorted(answer["tables"]) if any(c in t for c in "'📊日")][:3]
        assert tables, "the account has no oddly named table"
        for table in tables:
            data = await w.content(table)
            assert data["columns"] and "rows" in data, table
        views = await w.by_ext("SQL_VIEW")
        shown = sorted(set(views) - set(answer["secure_views_hidden"]))[0]
        assert (await w.content(shown, "SQL_VIEW"))["definition"].upper().startswith("CREATE")
        for hidden in answer["secure_views_hidden"]:  # a secure view the role does not own: no definition
            assert w.stream(views[hidden]["id"]).status_code in (403, 404), hidden

        assert succeeded(await w.start(sync_filters={"tables": multiselect(tables[:1]),
                                                     "max_rows_per_table": number(2)}))
        assert len((await w.content(tables[0]))["rows"]) == 2
