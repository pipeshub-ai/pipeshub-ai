"""The walk's reads for one access check, prefetched in one statement (``access.Prefetch``): the same answers as reading level by level, on hierarchies built to find a
difference (deep chains, seeds far from the target, a seed's own group, one id in two collections, cycles), in far fewer statements."""
from __future__ import annotations

import pytest

import app.services.graph_db.postgres.access as access_module
from app.core.org_context import for_org
from tests.integration.graph_db import record_rows_hidden_volume_support as volume
from tests.permissions.scenario import load_all
from tests.support import plan_gate

from .pg_support import statements
from .test_access import (
    APP,
    World,
    rec,
    w,  # noqa: F401  (the fixture)
)
from .test_connector_stats_counts import NO_GRAPH_STATS, RESTORE_GRAPH, _admin

pytestmark = pytest.mark.integration


async def _both(w: World, monkeypatch: pytest.MonkeyPatch, user: str, ids: list[str]) -> tuple[set[str], dict]:  # noqa: F811
    """The answer with the prefetch and without it (a cap below any read), and the statements each sent; the two answers must be equal."""
    with statements(monkeypatch) as on:
        with_prefetch = await w.allowed(user, *ids)
    with monkeypatch.context() as m:
        m.setattr(access_module, "PREFETCH_MAX", -1)
        with statements(m) as off:
            level_by_level = await w.allowed(user, *ids)
    assert with_prefetch == level_by_level, (sorted(with_prefetch), sorted(level_by_level))
    return with_prefetch, {"on": dict(on), "off": dict(off)}


async def _chain(w: World, n: int, prefix: str = "c", *, top: tuple[str, str] = ("apps", APP), **kw: object) -> list[str]:  # noqa: F811
    ids = [f"{prefix}{i:02d}" for i in range(n)]
    await w.nodes("records", *(rec(i, **kw) for i in ids))
    parent = top
    for i in ids:
        await w.child(parent, ("records", i))
        parent = ("records", i)
    return ids


async def test_a_deep_chain_is_read_up_in_one_statement_not_four_a_level(w: World, monkeypatch) -> None:  # noqa: F811
    ids = await _chain(w, 12, accessRule="OPEN")
    await w.edge("permission", ("users", "u"), ("records", ids[0]), type="USER", role="READER")
    got, seen = await _both(w, monkeypatch, "u", [ids[-1]])
    assert got == {ids[-1]}
    assert seen["on"].get("graph.access_prefetch") == 1, seen
    assert seen["on"].get("graph.access_parents", 0) == 0 and seen["on"].get("graph.access_inherit_pairs", 0) == 0, seen
    assert seen["off"].get("graph.access_parents", 0) >= 10, seen


async def test_a_seed_far_above_a_deep_target_and_far_below_its_app_decides_the_same(w: World, monkeypatch) -> None:  # noqa: F811
    """A chain of 60 below the connector; a granted OPEN seed at depth 20 and targets down to 40 below it: the seed's own walk up to the app leaves the target's closure
    of 50 levels, so the walks read past it (a miss of the cache reads the database)."""
    ids = await _chain(w, 60, accessRule="RESTRICTED")
    await w.p.batch_upsert_nodes([{"orgId": w.org, **rec(ids[20], accessRule="OPEN")}], "records")
    await w.edge("permission", ("users", "u"), ("records", ids[20]), type="USER", role="READER")
    for t in (ids[59], ids[45], ids[21], ids[20], ids[5]):
        await _both(w, monkeypatch, "u", [t])
    await _both(w, monkeypatch, "u", ids)


async def test_a_seed_whose_own_group_declares_the_group_level_decides_the_same(w: World, monkeypatch) -> None:  # noqa: F811
    await w.nodes("recordGroups", {"_key": "g", "groupName": "G", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL", "accessRule": "OPEN"})
    await w.child(("apps", APP), ("recordGroups", "g"))
    ids = await _chain(w, 6, top=("recordGroups", "g"), accessRule="OPEN")
    await w.edge("belongsTo", ("records", ids[2]), ("recordGroups", "g"))
    await w.edge("permission", ("users", "u"), ("records", ids[2]), type="USER", role="READER")
    for t in ids:
        await _both(w, monkeypatch, "u", [t])
    await w.edge("permission", ("users", "u"), ("recordGroups", "g"), type="USER", role="READER")
    await _both(w, monkeypatch, "u", ids)


async def test_an_id_held_as_a_record_and_a_group_with_the_grant_on_the_other_decides_the_same(w: World, monkeypatch) -> None:  # noqa: F811
    ids = await _chain(w, 4, accessRule="OPEN")
    await w.nodes("recordGroups", {"_key": ids[1], "groupName": "twin", "connectorId": APP, "accessRule": "OPEN"})
    await w.child(("apps", APP), ("recordGroups", ids[1]))
    await w.edge("permission", ("users", "u"), ("recordGroups", ids[1]), type="USER", role="READER")
    await _both(w, monkeypatch, "u", ids)
    for t in ids:
        await _both(w, monkeypatch, "u", [t])


async def test_a_cycle_with_fan_in_decides_the_same_and_ends(w: World, monkeypatch) -> None:  # noqa: F811
    await w.nodes("records", *(rec(k, accessRule="OPEN") for k in "abcde"))
    await w.child(("apps", APP), ("records", "a"))
    for p, c in (("a", "b"), ("b", "c"), ("c", "a"), ("d", "b"), ("e", "b"), ("c", "d")):
        await w.child(("records", p), ("records", c))
    await w.edge("permission", ("users", "u"), ("records", "d"), type="USER", role="READER")
    got, seen = await _both(w, monkeypatch, "u", list("abcde"))
    assert seen["on"].get("graph.access_prefetch") == 1, seen


async def test_a_prefetch_past_its_cap_walks_level_by_level(w: World, monkeypatch) -> None:  # noqa: F811
    ids = await _chain(w, 12, accessRule="OPEN")
    await w.edge("permission", ("users", "u"), ("records", ids[0]), type="USER", role="READER")
    monkeypatch.setattr(access_module, "PREFETCH_MAX", 5)
    with statements(monkeypatch) as seen:
        assert await w.allowed("u", ids[-1]) == {ids[-1]}
    assert seen["graph.access_prefetch"] == 1 and seen["graph.access_parents"] >= 10, seen


@pytest.mark.timeout(600)
@pytest.mark.parametrize("prefetch", ["on", "off"])
async def test_every_scenario_world_after_its_mutations_answers_the_oracle_with_and_without_the_prefetch(pg_provider, pg_db, monkeypatch, prefetch) -> None:
    """The golden and rule scenarios, each world as its mutations (``tests/permissions/mutations.py``) leave it: every viewer x node pair against the oracle, with the
    prefetch (``on``, and it must have been read) and level by level (``off``). Both equal to the oracle is both equal to each other."""
    from tests.permissions.runner import ConformanceRunner, Report

    from .test_conformance import PgLayer, _describe
    if prefetch == "off":
        monkeypatch.setattr(access_module, "PREFETCH_MAX", 0)
    layer = PgLayer(pg_provider, pg_db, all_grants=False)
    scenarios = load_all()
    try:
        await layer.preload(s.final_world() for s in scenarios)
        runner = ConformanceRunner(layer)
        total = Report()
        with statements(monkeypatch) as seen:
            for s in scenarios:
                total.merge(await runner.run(s))
    finally:
        await layer.release(list(layer._prefix))
    assert total.pairs > 100 and not total.over_admits and not total.findings, _describe(total)
    assert (seen["graph.access_prefetch"] > 0) == (prefetch == "on"), seen


async def test_a_unit_that_reads_at_each_statement_never_prefetches(w: World, pg_db, org_ctx, monkeypatch) -> None:  # noqa: F811
    """A read-committed unit reads each level at its own commit, as the walk always did: no prefetch. A snapshot unit prefetches, and a node the prefetch did not cover
    (the other collection's node of an id held twice, whose grant ``Grants.see`` finds) is still read from the database."""
    ids = await _chain(w, 4, accessRule="OPEN")
    await w.nodes("recordGroups", {"_key": ids[1], "groupName": "twin", "connectorId": APP, "accessRule": "OPEN"})
    await w.child(("apps", APP), ("recordGroups", ids[1]))
    await w.edge("permission", ("users", "u"), ("recordGroups", ids[1]), type="USER", role="READER")
    found: dict[str, set[str]] = {}
    with org_ctx(w.org):
        access = await pg_db.run(lambda tx: w.p._check_gate(tx, w.org, "u"), isolation="repeatable_read")
        for iso in ("read_committed", "repeatable_read"):
            with statements(monkeypatch) as seen:
                rows = await pg_db.run(lambda tx: access_module.accessible_rows(tx, w.org, ids, [], access), isolation=iso)
            found[iso] = {r["id"] for r in rows}
            if iso == "read_committed":
                assert seen["graph.access_prefetch"] == 0 and seen["graph.access_parents"] > 0, seen
            else:
                assert seen["graph.access_prefetch"] == 1, seen
                assert seen["graph.access_node_info"] >= 1, seen          # the cache's miss (the twin group's own node), read from the database
    assert found["read_committed"] == found["repeatable_read"], found


async def test_past_the_prefetch_a_snapshot_check_reads_each_nodes_info_once_not_once_a_level(w: World, pg_db, org_ctx, monkeypatch) -> None:  # noqa: F811
    """A check whose prefetch is over its cap reads level by level. In a snapshot unit each node's info is read once for all the check's walks (a parent's with the edge that
    leads to it, the starts' once), not once per level and walk and again for its grants; a read-committed unit still reads each level at its own commit. Same answer."""
    ids = await _chain(w, 12, accessRule="OPEN")
    await w.edge("permission", ("users", "u"), ("records", ids[0]), type="USER", role="READER")
    monkeypatch.setattr(access_module, "PREFETCH_MAX", -1)
    found: dict[str, set[str]] = {}
    seen: dict[str, dict] = {}
    with org_ctx(w.org):
        access = await pg_db.run(lambda tx: w.p._check_gate(tx, w.org, "u"), isolation="repeatable_read")
        for iso in ("read_committed", "repeatable_read"):
            with statements(monkeypatch) as counted:
                rows = await pg_db.run(lambda tx: access_module.accessible_rows(tx, w.org, [ids[-1], ids[6]], [], access), isolation=iso)
            found[iso], seen[iso] = {r["id"] for r in rows}, dict(counted)
    assert found["read_committed"] == found["repeatable_read"] == {ids[-1], ids[6]}, found
    assert seen["repeatable_read"].get("graph.access_parents", 0) >= 10, seen
    assert seen["repeatable_read"].get("graph.access_node_info", 0) <= 1, seen
    assert seen["read_committed"].get("graph.access_node_info", 0) >= 10, seen


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
@pytest.mark.parametrize("state", ["no statistics", "org not known to the statistics", "analysed"])
async def test_the_prefetch_reads_each_edge_by_its_node_whatever_the_statistics_say(pg_service_provider, pg_db, monkeypatch, state: str) -> None:
    """Plan gate: the prefetch costs the nodes it goes up from, not the org's edges for each of them, on an org just loaded too (a check of 1,000 records in a group of 100,000
    ran past its statement's limit there). The rows examined are those of a store of any size: the group's other records are many enough to show."""
    p, starts = pg_service_provider, 100
    monkeypatch.setattr(volume, "READABLE", starts)
    monkeypatch.setattr(volume, "HIDDEN", 3000)
    worlds = [volume._identity() for _ in range(2)]
    try:
        if state == "org not known to the statistics":
            await volume.world(p, worlds[1], "inherit_restricted")
            await _admin(RESTORE_GRAPH)
        await volume.world(p, worlds[0], "inherit_restricted")
        if state != "org not known to the statistics":
            await _admin(NO_GRAPH_STATS if state == "no statistics" else RESTORE_GRAPH)
        org, pre = worlds[0]["org"], worlds[0]["pre"]
        plans: list[object] = []

        async def go(tx) -> object:
            real = tx.fetch

            async def fetch(sql: str, *args: object) -> list:
                if "graph.access_prefetch" in sql:      # as the check sends it: under the settings of that moment
                    plans.append(plan_gate.root(await tx._con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args)))
                return await real(sql, *args)
            monkeypatch.setattr(tx, "fetch", fetch)
            return await access_module._prefetch(tx, org, [("records", f"{pre}r{i:07d}") for i in range(starts)], [pre + "u"])
        with for_org(org, job="prefetch_plan"):
            pf = await pg_db.run(go, isolation="repeatable_read", custom_plan=True)
        assert len(pf.info) == starts + 1 and pf.parents[f"{pre}r0000000"] == [("recordGroups", pre + "g", "records")]      # the records and their group
        (plan,) = plans
        reads = [n for n in plan_gate.scans(plan, "edges") if n.get("Actual Loops")]
        examined = sum(n["Actual Loops"] * (n["Actual Rows"] + n.get("Rows Removed by Filter", 0)) for n in reads)
        assert reads and all(plan_gate.keyed(n, r"\b(from_id|to_id)\b") for n in reads), [(n.get("Index Name"), plan_gate.bounds(n)) for n in reads]
        assert examined <= 10 * starts, f"{examined} edge rows examined for {starts} nodes"
    finally:
        for world in worlds:
            await volume._drop(p, world)
        await _admin(RESTORE_GRAPH)
