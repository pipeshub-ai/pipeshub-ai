"""The GitLab system-notes re-index on a real graph store: selection, move to QUEUED and paging.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD) and,
where PG_CORE_URL names a migrated database (PG_POOLER=none), on the PostgreSQL graph store. The migration walks every
org, so the test lists only its own connectors to it (``_OwnOrg``) and checks that a second org it seeds is untouched.
"""
from __future__ import annotations

import contextlib
import logging
import os
import random
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import for_org
from app.migrations.gitlab_system_notes_requeue import (
    FLAG_KEY,
    PAGE_SIZE,
    run_gitlab_system_notes_requeue,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.unit.migrations.test_gitlab_system_notes_requeue import (
    FakeConfig,
    FakeKafka,
    FakeLock,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

ARANGO_DB = "gitlab_system_notes_requeue_it"
logger = logging.getLogger("gitlab-notes-requeue-real")
SEED = int(uuid.uuid4().int % 10_000)
_COLLECTIONS = {"TICKET": "tickets", "PULL_REQUEST": "prs", "FILE": "files"}


def _rec(org: str, cid: str, key: str, rtype: str, status: str, conn_name: str, **extra: object) -> tuple[dict, str, dict]:
    node = {"_key": key, "orgId": org, "recordName": key, "externalRecordId": f"x-{key}", "connectorId": cid,
            "recordType": rtype, "version": 1, "origin": "CONNECTOR", "connectorName": conn_name,
            "mimeType": "text/plain", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "indexingStatus": status, **extra}
    typed = {"_key": key, "orgId": org, "name": key}
    if rtype == "FILE":
        typed.update({"isFile": True, "extension": "txt", "mimeType": "text/plain"})
    return node, _COLLECTIONS[rtype], typed


def _app(key: str, org: str, app_type: str, group: str, scope: str = "team", **fields: object) -> dict[str, object]:
    return {"_key": key, "orgId": org, "type": app_type, "isActive": True, "name": key, "appGroup": group,
            "createdAtTimestamp": 1, "scope": scope, **fields}


class _World:
    def __init__(self, graph: IGraphDBProvider, run: str) -> None:
        self.graph = graph
        self.run = run
        self.org = run.rjust(24, "0")  # an org id is 24 hex digits
        self.other_org = f"f{run}".rjust(24, "0")
        self.ids = {k: f"{k}-{run}" for k in ("gl", "glp", "jira", "gldel", "other")}
        self.expected: set[str] = set()
        self.kind: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        self.other_keys: list[str] = []
        self.keys: list[str] = []
        self.typed: dict[str, list[dict[str, object]]] = {}

    def org_of(self, key: str) -> str:
        return self.other_org if key in self.other_keys else self.org

    @property
    def app_keys(self) -> list[str]:
        return list(self.ids.values())


async def _postgres() -> tuple[IGraphDBProvider, Any]:
    from app.core.db import DbConfig, KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    return PostgresGraphProvider(logger, db), db


async def _seed(w: _World) -> None:
    """Writes each org's rows under that org: PostgreSQL keys a row by the bound org, not the document's ``orgId``."""
    run, org = w.run, w.org
    ids = w.ids
    apps = [
        _app(ids["gl"], org, "GitLab", "GitLab"),
        _app(ids["glp"], org, "GitLab Personal", "GitLab", "personal"),
        _app(ids["jira"], org, "Jira", "Atlassian"),
        _app(ids["gldel"], org, "GitLab", "GitLab", isActive=False, status="DELETING"),
        _app(ids["other"], w.other_org, "GitLab", "GitLab"),
    ]
    rng = random.Random(SEED)
    gl, glp = ids["gl"], ids["glp"]
    plan: list[tuple[str, str, str, dict[str, object], bool]] = []  # (connector, type, status, extra, expected)
    plan += [(gl, "TICKET", "COMPLETED", {}, True)] * 260  # past the 200-record page edge
    plan += [(gl, "PULL_REQUEST", "COMPLETED", {}, True)] * 70
    plan += [(gl, "FILE", "COMPLETED", {}, False)] * 150
    plan += [(gl, "TICKET", s, {}, False) for s in ("QUEUED", "NOT_STARTED", "IN_PROGRESS", "AUTO_INDEX_OFF") for _ in range(6)]
    plan += [(gl, "TICKET", "FAILED", {}, True)] * 6  # failed earlier, and a sync skips an unchanged item
    plan += [(gl, "PULL_REQUEST", "FAILED", {}, True)] * 2
    plan += [(gl, "FILE", "FAILED", {}, False)] * 3
    plan += [(ids["jira"], "TICKET", "FAILED", {}, False)] * 3
    plan += [(gl, "TICKET", "COMPLETED", {"isPlaceholder": True}, False)] * 4
    plan += [(gl, "TICKET", "COMPLETED", {"isDeleted": True}, False)] * 4
    plan += [(glp, "TICKET", "COMPLETED", {}, True)] * 7
    plan += [(glp, "PULL_REQUEST", "COMPLETED", {}, True)] * 3
    plan += [(ids["jira"], "TICKET", "COMPLETED", {}, False)] * 20
    plan += [(ids["gldel"], "TICKET", "COMPLETED", {}, False)] * 10
    plan += [(ids["other"], "TICKET", "COMPLETED", {}, False)] * 12  # another org's: never touched
    rng.shuffle(plan)
    nodes, edges = [], []
    for i, (cid, rtype, status, extra, expected) in enumerate(plan):
        key = f"gn{rng.randrange(16**6):06x}{i:05d}-{run}"
        record_org = w.other_org if cid == ids["other"] else org
        node, coll, typed = _rec(record_org, cid, key, rtype, status, "JIRA" if cid == ids["jira"] else "GITLAB", **extra)
        nodes.append(node)
        w.typed.setdefault(coll, []).append(typed)
        edges.append({"from_id": key, "from_collection": "records", "to_id": key, "to_collection": coll})
        w.keys.append(key)
        w.kind[key] = (rtype, status, tuple(sorted(extra)))
        if expected:
            w.expected.add(key)
        if cid == ids["other"]:
            w.other_keys.append(key)
    for tenant in (org, w.other_org):
        mine = {k for k in w.keys if w.org_of(k) == tenant}
        with for_org(tenant, job="test"):
            assert await w.graph.batch_upsert_nodes([a for a in apps if a["orgId"] == tenant], "apps")
            rows = [n for n in nodes if n["_key"] in mine]
            for start in range(0, len(rows), 500):
                assert await w.graph.batch_upsert_nodes(rows[start:start + 500], "records")
            for coll, typed in w.typed.items():
                if part := [t for t in typed if t["_key"] in mine]:
                    assert await w.graph.batch_upsert_nodes(part, coll)
            links = [e for e in edges if e["from_id"] in mine]
            for start in range(0, len(links), 500):
                assert await w.graph.batch_create_edges(links[start:start + 500], "isOfType")


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    monkeypatch.delenv("GITLAB_SYSTEM_NOTES_REQUEUE", raising=False)
    # A shell value of 0 would resend the acknowledged page at once and fail the no-repeat check.
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    async with contextlib.AsyncExitStack() as cleanup:
        if request.param == "postgres":
            if not os.environ.get("PG_CORE_URL"):
                pytest.skip("PG_CORE_URL is not set")
            monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
            graph, db = await _postgres()
            cleanup.push_async_callback(db.close)
        else:
            try:
                graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(graph, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)

        w = _World(graph, uuid.uuid4().hex[:10])

        async def remove() -> None:
            # Only what this run wrote: every key and app id ends with the run id. Each org's rows under that org.
            for tenant in (w.org, w.other_org):
                with contextlib.suppress(Exception), for_org(tenant, job="test"):
                    if isinstance(graph, Neo4jProvider):
                        await graph.client.execute_query("MATCH (n) WHERE n.id ENDS WITH $run DETACH DELETE n", parameters={"run": w.run})
                        continue
                    keys = {k for k in w.keys if w.org_of(k) == tenant}
                    await graph.delete_nodes_and_edges(sorted(keys), "records")
                    for coll, rows in w.typed.items():
                        await graph.delete_nodes_and_edges([r["_key"] for r in rows if r["_key"] in keys], coll)
                    await graph.delete_nodes([w.ids["other"]] if tenant == w.other_org else
                                             [k for k in w.app_keys if k != w.ids["other"]], "apps")

        cleanup.push_async_callback(remove)
        await _seed(w)
        yield w


class _OwnOrg:
    """The store as the migration sees it, listing only the test's own connectors (the second org's is left out).

    The migration walks every connector of every org; test workers sharing one store would otherwise move each other's
    records. Every other call goes to the real provider."""

    def __init__(self, w: _World) -> None:
        self._w = w

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._w.graph, name)

    async def get_documents_paginated(self, collection: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if collection != "apps":
            return await self._w.graph.get_documents_paginated(collection, *args, **kwargs)
        if kwargs.get("after_key"):
            return []  # the first page held every connector of the org
        return [a for a in await self._w.graph.get_documents_paginated(
            "apps", limit=1000, sort_field="_key", raise_on_error=True,
        ) or [] if a.get("orgId") == self._w.org]


def _mine(kafka: FakeKafka, w: _World) -> list[str]:
    return [i for e in kafka.events if e["payload"]["orgId"] == w.org for i in e["payload"]["recordIds"]]


async def _statuses(w: _World, org: str, keys: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    with for_org(org, job="test"):
        for start in range(0, len(keys), 500):
            for d in await w.graph.get_records_by_record_ids(keys[start:start + 500], org, raise_on_error=True):
                out[str(d.get("_key") or d.get("id"))] = d.get("indexingStatus")
    return out


async def test_selects_exactly_the_indexed_live_gitlab_tickets_and_mrs_each_once(world: _World) -> None:
    kafka = FakeKafka()
    result = await run_gitlab_system_notes_requeue(
        FakeConfig(), _OwnOrg(world), kafka, logger, lock=FakeLock(), pause_seconds=0,
    )
    sent = _mine(kafka, world)
    assert len(sent) == len(set(sent)), "a record was sent twice"
    assert set(sent) == world.expected, (
        {world.kind[k] for k in set(sent) - world.expected}, {world.kind[k] for k in world.expected - set(sent)},
    )
    assert len(world.expected) > PAGE_SIZE
    assert result.complete
    assert {e["eventType"] for e in kafka.events} == {"gitlab.reindex", "gitlabpersonal.reindex"}
    assert all(len(e["payload"]["recordIds"]) <= PAGE_SIZE for e in kafka.events)
    assert not [e for e in kafka.events if e["payload"]["connectorId"] in (world.ids["jira"], world.ids["gldel"])]


async def test_the_selected_records_are_queued_and_every_other_record_keeps_its_status(world: _World) -> None:
    await run_gitlab_system_notes_requeue(FakeConfig(), _OwnOrg(world), FakeKafka(), logger, lock=FakeLock(), pause_seconds=0)

    own = [k for k in world.keys if k not in world.other_keys]
    now = await _statuses(world, world.org, own)
    assert {k for k, s in now.items() if s == "QUEUED" and world.kind[k][1] in ("COMPLETED", "FAILED")} == world.expected
    controls = [k for k in own if k not in world.expected]
    # The live read leaves out only the records seeded as trashed; every other control must be there.
    missing = [k for k in controls if k not in now and "isDeleted" not in world.kind[k][2]]
    assert not missing, ("a record that was not selected is gone", {world.kind[k] for k in missing})
    assert all(now[k] == world.kind[k][1] for k in controls if k in now), "a record that was not selected changed status"
    other = await _statuses(world, world.other_org, world.other_keys)
    assert set(other) == set(world.other_keys), "every record of the other org reads back under that org"
    assert set(other.values()) == {"COMPLETED"}, "another org's records were moved"


async def test_a_broker_refusal_mid_walk_resumes_without_a_gap_or_a_repeat(world: _World) -> None:
    config = FakeConfig()
    first, second = FakeKafka(ack_events=1), FakeKafka()
    r1 = await run_gitlab_system_notes_requeue(config, _OwnOrg(world), first, logger, lock=FakeLock(), pause_seconds=0)
    assert not r1.complete
    assert FLAG_KEY not in config.values
    r2 = await run_gitlab_system_notes_requeue(config, _OwnOrg(world), second, logger, lock=FakeLock(), pause_seconds=0)
    assert r2.complete
    assert config.values[FLAG_KEY]["done"] is True
    sent = _mine(first, world) + _mine(second, world)
    assert len(sent) == len(set(sent))
    assert set(sent) == world.expected
