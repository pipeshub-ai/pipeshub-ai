"""PostgreSQL: how ``get_records_by_external_ids`` reads. What it answers is in ``../test_indexed_copies_real_backends.py``, on all three stores."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.services.graph_db.interface.graph_db_provider import (
    MAX_INDEXED_COPIES_PER_ITEM,
)
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.lookups import COPIES_OF_ITEMS

from .pg_support import new_org

if TYPE_CHECKING:
    from app.core.db import Tx
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = pytest.mark.integration

DRIVE = Connectors.GOOGLE_DRIVE.value


def _records(org: str, n: int, external_id: str) -> list[dict[str, Any]]:
    return [{"_key": f"r{i:03}", "orgId": org, "connectorId": f"app{i}", "connectorName": DRIVE, "externalRecordId": external_id.format(i=i), "origin": "CONNECTOR"} for i in range(n)]


async def test_each_copy_is_read_by_its_key(pg_provider: PostgresGraphProvider, org_ctx) -> None:
    """A shared chat asks this on every view, and an organisation can hold a million records. The planner's statistics do not know this org, as after a large
    sync: a plain lookup by id then reads every record of the org for each copy."""
    p, org = pg_provider, new_org()

    async def explain(tx: Tx) -> str:
        async with seeks(tx):
            return await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + COPIES_OF_ITEMS, org, org, ["item-7", "item-300", "nowhere"], OriginTypes.UPLOAD.value,
                                     Connectors.KNOWLEDGE_BASE.value, 100)

    def reads(plan: dict[str, Any]) -> list[dict[str, Any]]:
        return ([plan] if "Relation Name" in plan else []) + [r for part in plan.get("Plans", ()) for r in reads(part)]
    with org_ctx(org):
        await p.batch_upsert_nodes(_records(org, 400, "item-{i}"), "records")
        got = [(r["Index Name"], r["Index Cond"], r["Actual Rows"] * r["Actual Loops"]) for r in reads(json.loads(await p._q(explain, None))[0]["Plan"])]
    assert got and all(name.endswith("_pkey") and "(id >= " in cond and read <= 2 for name, cond, read in got), got


async def test_an_item_in_very_many_connectors_leaves_no_other_item_out(pg_provider: PostgresGraphProvider, org_ctx) -> None:
    """One file shared with everybody, indexed by each person's own connector, beside a file with one copy. The interface bounds the copies of a call: the
    many take the room that is left, never the place of the one."""
    p, org = pg_provider, new_org()
    with org_ctx(org):
        await p.batch_upsert_nodes([*_records(org, 130, "shared"), {**_records(org, 1, "alone")[0], "_key": "z"}], "records")
        rows = await p.get_records_by_external_ids(org, ["shared", "alone"], [DRIVE])
        assert len(await p.get_records_by_external_ids(org, ["shared"], [DRIVE])) == MAX_INDEXED_COPIES_PER_ITEM
    assert len({r["id"] for r in rows}) == len(rows) == 2 * MAX_INDEXED_COPIES_PER_ITEM
    assert [r["id"] for r in rows if r["externalRecordId"] == "alone"] == ["z"]


@pytest.mark.parametrize("does_not_count", [{"isDeleted": True}, {"connectorName": Connectors.BOX.value}], ids=["in the trash", "of another connector"])
async def test_very_many_copies_that_do_not_count_hide_none_that_does(pg_provider: PostgresGraphProvider, org_ctx, does_not_count: dict[str, Any]) -> None:
    """One file was indexed by 130 people's connectors, and only the last copy counts: the others are in the trash, or belong to another kind of connector."""
    p, org = pg_provider, new_org()
    records = _records(org, 131, "shared")
    apps = [{"_key": r["connectorId"], "orgId": org, "type": r["connectorName"]} for r in records]
    with org_ctx(org):
        await p.batch_upsert_nodes(apps, "apps")
        await p.batch_upsert_nodes([*({**r, **does_not_count} for r in records[:-1]), records[-1], {**records[0], "_key": "z", "externalRecordId": "alone"}], "records")
        rows = await p.get_records_by_external_ids(org, ["shared", "alone", "nowhere"], [DRIVE])
    assert sorted((r["id"], r["externalRecordId"], r["connectorName"]) for r in rows) == [("r130", "shared", DRIVE), ("z", "alone", DRIVE)]


async def test_an_id_longer_than_any_item_has_is_found_nowhere_and_fails_no_other(pg_provider: PostgresGraphProvider, org_ctx) -> None:
    p, org = pg_provider, new_org()
    long = "l" * 2000
    with org_ctx(org):
        await p.batch_upsert_nodes([{"_key": "app0", "orgId": org, "type": DRIVE}], "apps")
        await p.batch_upsert_nodes([{**_records(org, 1, item)[0], "_key": key} for key, item in (("a", "alone"), ("b", long))], "records")
        rows = await p.get_records_by_external_ids(org, ["alone", long, "x" * 2001], [DRIVE])
    assert sorted((r["id"], r["externalRecordId"]) for r in rows) == [("a", "alone"), ("b", long)]
