"""What the connector gate costs every caller, before and after it chose where to read a grantee's App grants from.

One viewer, a member of a few groups, holds 0, 500 or 75,000 grants on records, in an org with 1 or 1,000 Apps; each caller of the gate
is timed both ways on Neo4j and ArangoDB (p50 and p95 of ``CONNECTOR_GATE_COST_REPS`` calls, the two ways taking turns so that a busy
host slows both alike). A caller may not get slower beyond noise, and on Neo4j, with 75,000 grants, the gate must at least halve. On
ArangoDB, where only the membership hop changed and the index read of the viewer's edges stays, the gain is reported, not asserted.
Needs the throwaway stores of ``tests/integration/graph_permissions/docker-compose.yml``. Runs nightly (permission-conformance.yml,
``connector-gate-cost``): timings on shared pull-request runners are too noisy to gate on.
"""

from __future__ import annotations

import dataclasses
import os
import statistics
import time
from typing import Any

import pytest
from neo4j import AsyncGraphDatabase

from tests.integration.graph_permissions.loaders import NEO4J_LABELS, load_into_neo4j
from tests.permissions.graph import Namespace
from tests.permissions.layers import world_org
from tests.permissions.test_connector_gate_by_org import use_gate

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]
TS = 1_700_000_000_000
REPS = int(os.environ.get("CONNECTOR_GATE_COST_REPS", "15"))
GROUPS = 20
NOISE_MS, NOISE_RATIO = 10.0, 1.5


def _world(ns: Namespace, grants: int, apps: int) -> dict:
    org = ns.org
    nodes = [{"kind": "Organization", "id": org, "props": {"id": org, "name": "Org", "accountType": "individual", "isActive": True}}]
    edges: list[dict] = []

    def edge(kind: str, src: str, dst: str, **props: Any) -> None:  # noqa: ANN401
        edges.append({"type": kind, "from": src, "to": dst, "props": {"createdAtTimestamp": TS, **props}})

    app_ids = [ns.id(f"app{i}") for i in range(apps)]
    for i, app in enumerate(app_ids):
        nodes.append({"kind": "App", "id": app, "props": {
            "id": app, "name": f"app{i}", "type": "DRIVE" if i == 0 else "KB", "appGroup": "Group", "scope": "team", "orgId": org,
            "isActive": True, "createdAtTimestamp": TS}})
    viewer = ns.id("viewer")
    nodes.append({"kind": "User", "id": viewer, "props": {
        "id": viewer, "orgId": org, "userId": viewer, "email": "viewer@x.example", "fullName": "viewer"}})
    edge("BELONGS_TO", viewer, org, entityType="ORGANIZATION")
    edge("USER_APP_RELATION", viewer, app_ids[0], syncState="COMPLETED", lastSyncUpdate=TS)
    for g in range(GROUPS):
        gid = ns.id(f"g{g}")
        nodes.append({"kind": "Group", "id": gid, "props": {"id": gid, "orgId": org, "name": f"g{g}"}})
        edge("PERMISSION", viewer, gid, type="USER", role="READER")
        edge("PERMISSION", gid, app_ids[g % apps], type="GROUP", role="READER")
    for k in range(min(apps, 3)):
        edge("PERMISSION", viewer, app_ids[-1 - k], type="USER", role="READER")
    for r in range(max(grants, 50)):  # the 50 records the check asks about exist at every size; only the first `grants` are held
        rid = ns.id(f"r{r}")
        nodes.append({"kind": "Record", "id": rid, "props": {
            "id": rid, "orgId": org, "recordName": f"r{r}", "externalRecordId": f"ext-r{r}", "recordType": "FILE", "origin": "CONNECTOR",
            "connectorId": app_ids[0], "createdAtTimestamp": TS, "virtualRecordId": ns.id(f"v{r}"), "isDeleted": False,
            "isPlaceholder": False, "isInternal": False, "indexingStatus": "COMPLETED"}})
        if r < grants:
            edge("PERMISSION", viewer, rid, type="USER", role="READER")
    return {"nodes": nodes, "edges": edges, "viewer": viewer, "connector": app_ids[0], "records": [ns.id(f"r{r}") for r in range(50)]}


async def _load_neo4j(settings: dict, nodes: list[dict], edges: list[dict]) -> None:
    """The harness loader matches an edge's ends by id alone, a scan per edge: at 75,000 edges that takes hours. Here every end is
    matched under its label, an index seek."""
    await load_into_neo4j(settings, nodes, [])
    kind = {n["id"]: n["kind"] for n in nodes}
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for e in edges:
        groups.setdefault((e["type"], kind[e["from"]], kind[e["to"]]), []).append({"from": e["from"], "to": e["to"], "props": e["props"]})
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            for (rel, src, dst), rows in groups.items():
                for at in range(0, len(rows), 10_000):
                    await session.run(
                        f"UNWIND $rows AS row MATCH (a:{NEO4J_LABELS[src]} {{id: row.from}}) MATCH (b:{NEO4J_LABELS[dst]} {{id: row.to}}) "
                        f"CREATE (a)-[r:{rel}]->(b) SET r = row.props", rows=rows[at:at + 10_000])
    finally:
        await driver.close()


def _callers(provider: Any, viewer: str, org: str, connector: str, records: list[str]) -> dict:  # noqa: ANN401
    return {
        "get_user_apps": lambda: provider.get_user_apps(viewer),
        "get_gated_apps": lambda: provider.get_gated_apps(viewer, org),
        "access_context_v2": lambda: provider.get_knowledge_hub_access_context_v2(viewer, org),
        "hub_access_v3": lambda: provider.get_knowledge_hub_access_v3(viewer, org),
        "virtual_ids_for_connector": lambda: provider._get_virtual_ids_for_connector(viewer, org, connector, raise_on_error=True),
        "check_access_50": lambda: provider.check_access(viewer, org, node_ids=records),
    }


def _norm(value: Any) -> Any:  # noqa: ANN401
    """An answer with its lists in a fixed order: the order of a gate's rows is not part of its answer."""
    if dataclasses.is_dataclass(value):
        value = dataclasses.asdict(value)
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return sorted((_norm(v) for v in value), key=repr)
    return value


def _p50_p95(ms: list[float]) -> tuple[float, float]:
    ms = sorted(ms)
    return statistics.median(ms), ms[min(len(ms) - 1, round(0.95 * (len(ms) - 1)))]


async def _time_both(call: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[tuple[float, float], tuple[float, float]]:  # noqa: ANN401
    """p50 and p95 of the call with the gate as before and as now, the two taking turns; each warmed first (plan caches)."""
    ms: dict[bool, list[float]] = {True: [], False: []}
    for rep in range(REPS + 1):
        for before in (True, False):
            use_gate(monkeypatch, before=before)
            start = time.perf_counter()
            await call()
            if rep:
                ms[before].append((time.perf_counter() - start) * 1000)
    return _p50_p95(ms[True]), _p50_p95(ms[False])


@pytest.mark.parametrize("grants", [0, 500, 75_000])
@pytest.mark.parametrize("apps", [1, 1000])
async def test_no_caller_of_the_gate_gets_slower(graph_layers, neo4j_settings, monkeypatch, grants, apps) -> None:
    rows, slower = [], []
    for layer in graph_layers:
        ns = Namespace(f"gcost{layer.name[:2]}{grants}a{apps}")
        world = _world(ns, grants, apps)
        graph = layer.shape({"nodes": world["nodes"], "edges": world["edges"]})
        try:  # a partial load is unloaded too
            if layer.name == "neo4j":
                await _load_neo4j(neo4j_settings, graph["nodes"], graph["edges"])
            else:
                await layer._load(graph["nodes"], graph["edges"])
            with world_org(ns):
                for name, call in _callers(layer._provider, world["viewer"], ns.org, world["connector"], world["records"]).items():
                    use_gate(monkeypatch, before=True)
                    want = _norm(await call())
                    use_gate(monkeypatch, before=False)
                    assert _norm(await call()) == want, f"{layer.name} {name}: the answer changed"
                    (b50, b95), (a50, a95) = await _time_both(call, monkeypatch)
                    rows.append(f"{layer.name:6} grants={grants:>6} apps={apps:>4} {name:26} before p50={b50:8.1f} p95={b95:8.1f}"
                                f"  after p50={a50:8.1f} p95={a95:8.1f} ms")
                    if a50 > b50 * NOISE_RATIO + NOISE_MS:
                        slower.append(rows[-1])
                    if layer.name == "neo4j" and grants >= 75_000 and name == "get_gated_apps" and a50 * 2 > b50:
                        slower.append(f"not halved: {rows[-1]}")
        finally:
            await layer._unload([ns.prefix])
    print("\n".join(["connector gate cost:", *rows]))
    assert not slower, "slower than before:\n" + "\n".join(slower)
