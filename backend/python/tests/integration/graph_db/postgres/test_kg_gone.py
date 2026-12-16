"""What kg and the connector stats keep of a deleted connector (kg.gone, kg_0033; connector_stats): after the worker's passes nothing is keyed by it any more, the other
connector's rows and keys are as they were, and kg still equals a whole projection of the graph. A gone node's key goes only once no kg row names it."""
from __future__ import annotations

import pytest

from app.services.graph_db.postgres import connector_stats
from app.services.graph_db.postgres.kg import gone
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.kg.model import CODE_COLL, COLL_CODE
from app.services.graph_db.postgres.kg.worker import KgWorker

from .kg_fresh import differences
from .pg_support import new_org
from .test_kg_derivation import ctx, edge, held, prov
from .test_kg_projection_races import drop_only, world2

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

APP1_NODES = (("apps", "app1"), ("recordGroups", "g1"), ("recordGroups", "g2"), ("records", "fold"), ("records", "f1"), ("records", "f2"), ("records", "f3"))
X1 = ("records", "x1")


@pytest.fixture(autouse=True)
def projection_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_KG_PROJECT", "1")
    monkeypatch.delenv("PG_KG_FLUSH", raising=False)
    monkeypatch.setenv("PG_KG_STRICT", "1")
    monkeypatch.setattr(gone, "IDLE_S", 0.0)          # every pass may sweep a page: the test does not wait out the pace


async def settle(pg_db, org: str) -> None:
    async def orgs() -> list[str]:
        return [org]
    worker = KgWorker(pg_db, orgs, poll_s=3600)
    for _ in range(30):
        if not await worker.run_once():
            return
    raise AssertionError("the worker kept finding work")


async def count(p, org: str, sql: str, *args) -> int:
    with ctx(org):
        return await p._q(lambda tx: tx.fetchval(sql, org, *args), None)


async def keys(p, org: str) -> dict[tuple[str, str], int]:
    """Every node key of the org, by (collection, id): users/grp and groups/grp are two keys."""
    with ctx(org):
        rows = await p._q(lambda tx: tx.fetch("SELECT coll, id, sk FROM kg.node_keys WHERE org_id = $1", org), None)
    return {(CODE_COLL[r["coll"]], r["id"]): r["sk"] for r in rows}


async def kept_of(p, org: str, app: str, sk: int) -> dict[str, int]:
    """Every row a store still keys by the connector (its id or its key)."""
    return {
        "node_keys": await count(p, org, "SELECT count(*) FROM kg.node_keys WHERE org_id = $1 AND (coll, id) IN (SELECT * FROM unnest($2::smallint[], $3::text[]))",
                                   [COLL_CODE[c] for c, _ in APP1_NODES], [i for _, i in APP1_NODES]),
        "projection_state": await count(p, org, "SELECT count(*) FROM kg.projection_state WHERE org_id = $1 AND app_sk = $2", sk),
        "scope_classes": await count(p, org, "SELECT count(*) FROM kg.scope_classes WHERE org_id = $1 AND app_sk = $2", sk),
        "class_literals": await count(p, org, "SELECT count(*) FROM kg.class_literals WHERE org_id = $1 AND anchor_sk = $2", sk),
        "counts": await count(p, org, "SELECT count(*) FROM kg.counts WHERE org_id = $1 AND app_sk = $2", sk),
        "stats_apps": await count(p, org, "SELECT count(*) FROM graph.stats_apps WHERE org_id = $1 AND app_id = $2", app),
        "stats_counts": await count(p, org, "SELECT count(*) FROM graph.stats_counts WHERE org_id = $1 AND app_id = $2", app),
    }


async def test_a_deleted_connector_leaves_no_row_keyed_by_it_and_the_other_connector_keeps_its_keys(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    with ctx(org):                                     # a record the connector stats count (the world's are a folder, a deleted file and a placeholder)
        await p.batch_upsert_nodes([{"_key": "f3", "recordName": "Three", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("f3", "records", "g1", "recordGroups"), edge("g1", "recordGroups", "app1", "apps")], "belongsTo")
    await settle(pg_db, org)
    before = await keys(p, org)
    sk = before[("apps", "app1")]
    kept = await kept_of(p, org, "app1", sk)
    assert kept["node_keys"] == len(APP1_NODES) and kept["projection_state"] and kept["counts"] and kept["stats_apps"] and kept["stats_counts"], kept    # the world made them
    with ctx(org):
        assert (await p.delete_connector_instance("app1", org))["success"] is True
    await settle(pg_db, org)
    left = await kept_of(p, org, "app1", sk)
    assert {k: n for k, n in left.items() if n} == {}
    after = await keys(p, org)
    assert {k: v for k, v in before.items() if k not in APP1_NODES} == after                 # every other key is the one it was
    assert not await differences(p, org)
    snapshot = await held(p, org)
    await settle(pg_db, org)                                                                   # nothing more to do, and doing it again changes nothing
    assert await held(p, org) == snapshot and await keys(p, org) == after


async def test_a_gone_node_keeps_its_key_while_a_row_names_it_and_comes_back_with_a_new_one(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await settle(pg_db, org)
    sk = (await keys(p, org))[X1]
    await drop_only("records", "x1")(p, org)                       # gone from the graph; kg.records still holds it until the change is projected
    gone._due.pop(org, None)
    assert await gone.run(pg_db, org) == 0 and (await keys(p, org))[X1] == sk
    await drain_org(pg_db, org)
    gone._due.pop(org, None)
    await gone.run(pg_db, org)
    assert X1 not in await keys(p, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "x1", "recordName": "X", "connectorId": "app2", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
    await settle(pg_db, org)
    assert (await keys(p, org))[X1] > sk and not await differences(p, org)


async def test_stats_rows_an_earlier_delete_left_are_removed_once_and_a_live_apps_are_kept(pg_db) -> None:
    """Marks and zero rows of an app deleted before the drain removed them (an earlier release) are met by no drain: the first pass over the org removes them."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    await settle(pg_db, org)
    with ctx(org):
        await pg_db.run(lambda tx: tx.execute("INSERT INTO graph.stats_apps (org_id, app_id) VALUES ($1, 'ghost')", org), write=True)
        await pg_db.run(lambda tx: tx.execute("INSERT INTO graph.stats_counts (org_id, app_id, record_type, indexing, extraction, entities, n) "
                                              "VALUES ($1, 'ghost', 'FILE', '', '', '', 0)", org), write=True)
    live = await count(p, org, "SELECT count(*) FROM graph.stats_apps WHERE org_id = $1 AND app_id = ANY($2::text[])", ["app1", "app2"])
    assert live == 2
    connector_stats._tidied.discard(org)      # the settle above tidied the org already, in this test
    await connector_stats.run(pg_db, org)
    assert await count(p, org, "SELECT count(*) FROM graph.stats_apps WHERE org_id = $1 AND app_id = 'ghost'") == 0
    assert await count(p, org, "SELECT count(*) FROM graph.stats_counts WHERE org_id = $1 AND app_id = 'ghost'") == 0
    assert await count(p, org, "SELECT count(*) FROM graph.stats_apps WHERE org_id = $1 AND app_id = ANY($2::text[])", ["app1", "app2"]) == live
