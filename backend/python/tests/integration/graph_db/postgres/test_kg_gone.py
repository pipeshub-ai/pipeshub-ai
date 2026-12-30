"""What kg and the connector stats keep of a deleted connector (kg.gone, kg_0033; connector_stats): after the worker's passes nothing is keyed by it any more, the other
connector's rows and keys are as they were, and kg still equals a whole projection of the graph. A gone node's key goes only once no kg row names it."""
from __future__ import annotations

import asyncio

import pytest

from app.services.graph_db.postgres import connector_stats
from app.services.graph_db.postgres.kg import gone
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.services.graph_db.postgres.kg.locks import lock_apps
from app.services.graph_db.postgres.kg.model import CODE_COLL, COLL_CODE
from app.services.graph_db.postgres.kg.worker import KgWorker
from app.services.graph_db.postgres.kg.writers import KgWriter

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


async def _bare(pg_db, org: str, key: tuple[str, str]) -> int:
    """A record row with a depth and nothing else, as an earlier release's depth recompute left one of a deleted node: its key."""
    async def go(tx) -> int:
        w, code = KgWriter(tx), COLL_CODE[key[0]]
        sk = (await w.nodes_upsert({key}))[key]
        await w.depth_set([(sk, code, key[1], code, 1)])
        return sk
    with ctx(org):
        return await pg_db.run(go, write=True)


async def _sweep_twice(pg_db, org: str) -> None:
    """The row goes in one round and its key in the next."""
    for _ in range(2):
        gone._due.pop(org, None)
        await gone.run(pg_db, org)


async def _records(p, org: str, nid: str) -> int:
    return await count(p, org, "SELECT count(*) FROM kg.records WHERE org_id = $1 AND id = $2", nid)


async def test_a_left_over_row_of_no_connector_goes_once_its_node_is_gone_in_its_own_organisation_only(pg_db) -> None:
    """Two organisations hold a bare row of the same id, and a third holds the node itself: sweeping the first removes its row alone."""
    p, org, other, third = prov(pg_db), new_org(), new_org(), new_org()
    for o in (org, other, third):
        await world2(p, o)
        await settle(pg_db, o)
    for o in (org, other):
        await _bare(pg_db, o, ("recordGroups", "g9"))
    with ctx(third):
        await p.batch_upsert_nodes([{"_key": "g9", "groupName": "Nine", "connectorId": "app1", "orgId": third}], "recordGroups")
    await settle(pg_db, third)
    others = [await held(p, o) for o in (other, third)]
    assert await _records(p, org, "g9") == 1 and await differences(p, org)
    await _sweep_twice(pg_db, org)
    assert await _records(p, org, "g9") == 0 and ("recordGroups", "g9") not in await keys(p, org)
    assert not await differences(p, org)
    assert [await held(p, o) for o in (other, third)] == others
    assert (await _records(p, other, "g9"), await _records(p, third, "g9")) == (1, 1)


async def _bare_without_a_key(pg_db, org: str, key: tuple[str, str]) -> int:
    sk = await _bare(pg_db, org, key)
    with ctx(org):
        await pg_db.run(lambda tx: KgWriter(tx).node_keys_delete([(COLL_CODE[key[0]], key[1])]), write=True)
    return sk


async def test_a_left_over_row_above_every_key_goes_and_another_organisations_stays(pg_db) -> None:
    """Its own key is gone too, so it lies above the last key the sweep reads."""
    p, org, other = prov(pg_db), new_org(), new_org()
    for o in (org, other):
        await world2(p, o)
        await settle(pg_db, o)
        sk = await _bare_without_a_key(pg_db, o, ("recordGroups", "g9"))
        assert sk > max((await keys(p, o)).values())
    before = await held(p, other)
    await _sweep_twice(pg_db, org)
    assert await _records(p, org, "g9") == 0 and not await differences(p, org)
    assert await _records(p, other, "g9") == 1 and await held(p, other) == before


async def test_left_over_rows_of_an_organisation_with_no_key_go_a_page_at_a_time(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    p, org, other = prov(pg_db), new_org(), new_org()
    for o in (org, other):
        for n in range(3):
            await _bare_without_a_key(pg_db, o, ("recordGroups", f"g{n}"))
        assert await keys(p, o) == {}
    monkeypatch.setattr(gone, "PAGE", 2)
    rows = "SELECT count(*) FROM kg.records WHERE org_id = $1"
    seen = []
    for _ in range(3):
        with ctx(org):
            seen.append(await gone.sweep(pg_db, org))
        seen.append(await count(p, org, rows))
    assert seen == [(2, False), 1, (1, False), 0, (0, False), 0]
    assert await count(p, other, rows) == 3


async def test_a_left_over_row_stays_while_a_unit_that_writes_rows_is_open(pg_db) -> None:
    """A projection holds the organisation's lock until it commits: the sweep takes nothing before that."""
    p, org = prov(pg_db), new_org()
    await _bare_without_a_key(pg_db, org, ("recordGroups", "g9"))

    held_now, let_go = asyncio.Event(), asyncio.Event()

    async def unit(tx) -> None:
        await lock_apps(tx, org, {"app1"}, org_wide=False)
        held_now.set()
        await let_go.wait()
    with ctx(org):
        writer = asyncio.create_task(pg_db.run(unit, write=True))
        try:
            await asyncio.wait_for(held_now.wait(), 30)
            assert await gone.sweep(pg_db, org) is None and await _records(p, org, "g9") == 1
        finally:
            let_go.set()
            await writer
        assert await gone.sweep(pg_db, org) == (1, False) and await _records(p, org, "g9") == 0


async def test_a_row_of_no_connector_stays_while_the_graph_holds_its_node(pg_db) -> None:
    """A record of a connector that does not exist has a row without a connector, which the access check hands to the walk: the sweep leaves it."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "lone", "recordName": "Lone", "connectorId": "nowhere", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
    await settle(pg_db, org)
    alone = "SELECT count(*) FROM kg.records WHERE org_id = $1 AND id = 'lone' AND app_sk IS NULL"
    assert await count(p, org, alone) == 1
    before = await held(p, org)
    await _sweep_twice(pg_db, org)
    assert await count(p, org, alone) == 1 and await held(p, org) == before


async def test_a_row_of_no_connector_whose_change_is_not_projected_yet_stays_until_its_children_are(pg_db) -> None:
    """A folder of no connector is deleted and the change waits in the log: its row still names it for its child, so the sweep leaves it to the projection, which
    takes the parent from the child too."""
    p, org = prov(pg_db), new_org()
    await world2(p, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "nowhere", "orgId": org, "recordType": t, "origin": "CONNECTOR"}
                                    for k, t in (("top", "FOLDER"), ("below", "FILE"))], "records")
        await p.batch_create_edges([edge("top", "records", "below", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
    await settle(pg_db, org)
    await drop_only("records", "top")(p, org)                    # the node alone: its edge stays, and the change is not projected
    await _sweep_twice(pg_db, org)
    assert await _records(p, org, "top") == 1
    await drain_org(pg_db, org)
    assert await _records(p, org, "top") == 0 and not await differences(p, org)
