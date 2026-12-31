"""Neo4j -> PostgreSQL copy against real stores: a generated world copied, checked equal, and granting the same access on both sides.

Needs NEO4J_IT_URI (+ NEO4J_IT_PASSWORD), NEO4J_IT_CONTAINER (the Docker container serving it) and a migrated PostgreSQL: PG_CORE_URL,
PG_POOLER=none, PG_TEST_MIGRATE_URL, PG_TEST_JOBS_URL and PG_ADMIN_URL (the identity store's org is written with it), as
``scripts/prepare_pg_test_db.sh`` prints them. Neo4j Community Edition makes a database read-only only through
``server.databases.read_only`` and a restart, so the tests restart that container; they clear its database first. Run them one at a time
against servers no other suite uses (``graph-migrate-neo4j.yml``).
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import sys
import uuid
from typing import TYPE_CHECKING, Any

import msgspec
import pytest

from app.config.constants.neo4j import (
    collection_to_label,
    edge_collection_to_relationship,
)
from app.core.db import DbConfig, KernelDB
from app.core.org_context import for_org
from app.migrations.graph_to_pg import stage
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.ports import Stream
from app.migrations.graph_to_pg.readers.neo4j import NOT_GRAPH, Neo4jReader
from app.services.graph_db.postgres.kg import bootstrap
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.integration.graph_db.code_path_scope_support import write_world
from tests.integration.graph_to_pg.support import (
    LOG,
    TEST_JOB,
    Rig,
    accept_file,
    add_chat_node,
    add_external_org,
    assert_links_live_on,
    assert_sync_goes_on,
    assert_worked_connector_is_copied,
    end_jobs,
    identity,
    need,
    pg_env,
    save_link_world,
    save_synced_connector,
    save_worked_connector,
    sync_rows,
)
from tests.integration.real_graph import NEO4J_PASSWORD, connect_neo4j
from tests.worldgen import Stores as WorldStores
from tests.worldgen import WorldSpec, build, passed
from tests.worldgen import verify as world_verify

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]
_CONF = "/var/lib/neo4j/conf/neo4j.conf"
_RO = "server.databases.read_only"
REL, LINK, GRANT = (edge_collection_to_relationship(c) for c in ("nodeRelations", "recordLinks", "permission"))


async def _docker(*args: str) -> str:
    p = await asyncio.create_subprocess_exec("docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    assert p.returncode == 0, err.decode()
    return out.decode()


class Neo4jRig(Rig):
    def __init__(self, neo4j: Any, org: str, container: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        super().__init__(neo4j, org)
        self.container, self.mp = container, monkeypatch
        self.read_only = False

    def reader(self) -> Neo4jReader:
        return Neo4jReader(self.source)

    async def cypher(self, query: str, **params: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return await self.source.client.execute_query(query, params)

    async def mode(self, read_only: bool) -> None:
        """Community Edition has no ALTER DATABASE ... SET ACCESS: the setting, then a restart, then a fresh connection."""
        await self.source.disconnect()
        line = f"echo '{_RO}=neo4j' >> {_CONF}" if read_only else f"sed -i '/^{_RO}=/d' {_CONF}"
        await _docker("exec", self.container, "sh", "-c", f"sed -i '/^{_RO}=/d' {_CONF} && {line}")
        await _docker("restart", self.container)
        for _ in range(120):
            await asyncio.sleep(1)
            try:
                self.source = await connect_neo4j(LOG, self.mp)
            except (ConnectionError, TimeoutError):      # still starting
                continue
            if await Neo4jReader(self.source).read_only() == read_only:
                self.read_only = read_only
                return
            await self.source.disconnect()
        raise AssertionError("the Neo4j container did not come back in the asked mode")


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Neo4jRig]:
    pg_env(monkeypatch)
    need("NEO4J_IT_URI")
    container = need("NEO4J_IT_CONTAINER")
    neo4j = await connect_neo4j(LOG, monkeypatch)
    marker = uuid.uuid4().hex                  # the container the tests restart is the server they read: a marker written in one is read in the other
    await _docker("exec", container, "cypher-shell", "-u", "neo4j", "-p", NEO4J_PASSWORD,
                  f"CREATE (:SchemaMigration {{id: '{marker}'}})")
    assert await neo4j.client.execute_query("MATCH (m:SchemaMigration {id: $m}) DETACH DELETE m RETURN 1 AS ok", {"m": marker})
    r = Neo4jRig(neo4j, uuid.uuid4().hex[:24], container, monkeypatch)
    if await Neo4jReader(neo4j).read_only():          # left so by a stopped run
        await r.mode(False)
    await r.cypher("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS")
    await end_jobs()
    await identity(r.org)
    r.manifest = await build(WorldSpec(records=400, seed=11, org_id=r.org), WorldStores(r.source, None))
    r.external = await add_external_org(r.source, r.org)
    await r.backfill()
    try:
        yield r
    finally:
        if r.read_only:
            await r.mode(False)
        await end_jobs()
        await identity()
        await r.wipe_pg()
        await r.source.disconnect()


async def _copy(rig: Neo4jRig, capsys: pytest.CaptureFixture, *flags: str) -> None:
    await rig.mode(True)
    assert (await rig.run(capsys, "preflight", *flags))[0] == 0
    code, report = await rig.run(capsys, "bulk", "--offline", "--workers", "3", *flags)
    assert code == 0, report


def _half(cursor: str | None) -> bool:
    """A cursor inside a start node's relationships (a hub read across pages)."""
    return cursor is not None and cursor.startswith("[") and msgspec.json.decode(cursor)[2] > 0


async def test_a_copied_world_is_equal_and_grants_the_same_access_before_and_after_the_typed_graph_takes_over(rig: Neo4jRig, capsys) -> None:
    assert passed(await world_verify(rig.manifest, rig.source))            # the world is right on its own store first
    chat = await add_chat_node(rig.source, rig.org)                           # memory's own nodes are copied too
    await _copy(rig, capsys)
    assert await rig.pg(lambda tx: tx.fetchval("SELECT n.doc->>'isExternal' FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'organizations' "
                                               "AND n.id = $2", rig.org, rig.external)) == "true"
    assert await rig.pg(lambda tx: tx.fetchval("SELECT n.doc->>'kind' FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'memoryItems' "
                                               "AND n.id = $2", rig.org, chat)) == "chat"
    code, report = await rig.run(capsys, "verify", "--sample", "6", "--seed", "7")
    assert code == 0, report
    access = report["access"]
    assert (access["over"], access["under"], access["seed"]) == (0, 0, 7) and access["admitted"] > 0, access
    assert report["unexplained"] == 0 and all(c["source"] == c["target"] for c in report["collections"].values()), report["collections"]
    assert report["collections"]["edge:permission"]["source"] > 0 and report["unread_rows"] == {}
    memory = report["collections"].get("node:memoryItems")
    assert memory is not None and memory["source"] == memory["target"] >= 1, report["collections"]   # the chat node is counted, not just copied
    target = (await rig.build()).target
    assert passed(await world_verify(rig.manifest, target))                # the manifest's access facts hold on PostgreSQL (the walk)
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    try:
        for _ in range(50):                                                  # the services do this on start: every connector to the typed graph
            if not await bootstrap.bring_to_enforce(db, rig.org, {}):
                break
        assert await bootstrap.candidates(db, rig.org) == []
        assert passed(await world_verify(rig.manifest, PostgresGraphProvider(LOG, db)))
    finally:
        await db.close()
    await rig.mode(False)                                                   # the source takes writes again: the copy proves nothing any more
    code, report = await rig.run(capsys, "verify")
    assert code == 3 and report["source_writable"] is True


async def test_link_references_are_copied_as_the_postgresql_link_writer_keeps_them(rig: Neo4jRig, capsys) -> None:
    await save_link_world(rig.source, rig.org)
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    refs = report["collections"]["edge:linkRefs"]
    assert refs["source"] == refs["target"] > 0
    await assert_links_live_on(rig)


async def test_a_synced_connector_goes_on_from_its_sync_points(rig: Neo4jRig, capsys) -> None:
    """Neo4j keeps a sync point under its key and no id; the copy gives it the id PostgreSQL's own writer gives a new one."""
    await save_synced_connector(rig.source, rig.org)
    unnamed = {r["label"] for r in await rig.cypher("MATCH (n) WHERE n.id IS NULL RETURN DISTINCT labels(n)[0] AS label")}
    assert unnamed - NOT_GRAPH.keys() == {"SyncPoint"}      # of everything the application wrote here
    reader, stream, read, after = rig.reader(), Stream(NODE, "syncPoints"), [], None
    while True:
        page = await reader.page(stream, after, 2)
        read += [r.key[0] for r in page.rows]
        if (after := page.after) is None:
            break
    assert read == sorted(set(read)) and len(read) == await reader.count(stream) == 6      # pages end between points and lose none
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    assert all(report["collections"][s]["target"] for s in ("node:syncPoints", "node:stageStates", "node:blocks", "edge:permission")), report
    copied = await sync_rows(rig)
    await assert_sync_goes_on(rig)
    await rig.wipe_pg()
    stores = await rig.build()
    try:
        await save_synced_connector(stores.target, rig.org)
    finally:
        await stores.db.close()
    assert copied == await sync_rows(rig)      # as if PostgreSQL's own provider had written them


async def test_a_connector_whose_records_name_people_and_an_old_knowledge_base_are_copied(rig: Neo4jRig, capsys) -> None:
    await save_worked_connector(rig.source, rig.org)
    held = {r["id"]: set(r["k"]) for r in await rig.cypher("MATCH (a:App) WHERE a.id IN ['conn-roles', 'kb-old'] RETURN a.id AS id, keys(a) AS k")}
    assert "roleCarrier:FILE:AUTHORED_BY" in held["conn-roles"] and {"isInternal", "repoKey"} <= held["kb-old"]      # what the copy meets
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    await assert_worked_connector_is_copied(rig)


async def test_an_app_that_kept_a_closed_setting_of_its_record_group_is_refused_by_the_fields_name(rig: Neo4jRig, capsys) -> None:
    await save_worked_connector(rig.source, rig.org)
    for n, setting in enumerate(("accessRule: 'RESTRICTED'", "accessOnly: true", "isDeletedAtSource: true")):
        await rig.cypher(f"MATCH (a:App {{id: 'kb-old'}}) CREATE (b:App) SET b = a {{.*, id: 'kb-{n}', {setting}}}")
    code, report = await rig.run(capsys, "preflight")
    said = " ".join(p["detail"] for p in report["problems"])
    assert code == 3 and all(f"'{f}'" in said for f in ("accessRule", "accessOnly", "isDeletedAtSource")) and "RESTRICTED" not in json.dumps(report), report
    await rig.mode(True)
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and {json.loads(r["row"])[2] for r in report["refused_rows"]} == {"kb-0", "kb-1", "kb-2"}, report
    assert await rig.pg(lambda tx: tx.fetchval("SELECT count(*) FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id IN ('kb-0', 'kb-1', 'kb-2')",
                                               rig.org)) == 0


async def test_a_node_postgresql_refuses_is_named_with_its_reason_by_preflight_and_by_bulk_and_its_value_by_neither(rig: Neo4jRig, capsys) -> None:
    await rig.cypher("CREATE (:App {id: 'bad', orgId: $org, name: 'Drive', type: 'Drive', appGroup: 'x', scope: 'team', isActive: true, "
                     "createdAtTimestamp: 'sk-live-0123456789'})", org=rig.org)
    code, report = await rig.run(capsys, "preflight")
    [problem] = report["problems"]
    assert (code, problem["code"]) == (3, "refused_node") and "1 nodes" in problem["detail"], report
    assert "'apps'" in problem["detail"] and "createdAtTimestamp" in problem["detail"] and "sk-live" not in json.dumps(report)
    await rig.mode(True)
    code, report = await rig.run(capsys, "bulk", "--offline")
    [row] = report["refused_rows"]
    assert code == 3 and row["refused_because"] in problem["detail"] and "sk-live" not in json.dumps(report), report
    assert {k: row[k] for k in ("row", "diff", "digest")} == problem["keys"][0]      # one accept file covers it in both


async def test_links_to_categories_are_copied_after_them_and_one_to_a_refused_category_is_refused_alone(rig: Neo4jRig, capsys) -> None:
    """Neo4j holds no link to nothing, so the category PostgreSQL lacks is one it refused."""
    now = 1_700_000_000_000
    for label, rel in (("Topics", "BELONGS_TO_TOPIC"), ("Languages", "BELONGS_TO_LANGUAGE")):
        await rig.cypher(f"CREATE (t:{label} {{id: 'kept', name: 'Kept'}}) WITH t MATCH (r:Record) WITH t, r ORDER BY r.id LIMIT 5 "
                         f"CREATE (r)-[:{rel} {{createdAtTimestamp: $n}}]->(t)", n=now)
    await rig.cypher("CREATE (t:Topics {id: 'refused', name: $name}) WITH t MATCH (r:Record) "
                     "WITH t, r ORDER BY r.id LIMIT 1 CREATE (r)-[:BELONGS_TO_TOPIC {createdAtTimestamp: $n}]->(t)", name="a\x00b", n=now)      # PostgreSQL holds no U+0000
    await rig.mode(True)
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and report["refused"] == 2, report
    node, link = sorted(report["refused_rows"], key=lambda r: json.loads(r["row"])[0] != "node")
    assert json.loads(node["row"])[:2] == ["node", "topics"] and node["refused_because"], report
    assert json.loads(link["row"])[:2] == ["edge", "belongsToTopic"] and "not in PostgreSQL" in link["refused_because"], report
    _, report = await rig.run(capsys, "verify")
    assert report["collections"]["edge:belongsToLanguage"] == {"source": 5, "target": 5}
    assert report["collections"]["edge:belongsToTopic"] == {"source": 6, "target": 5}


@pytest.mark.parametrize("change", ["MATCH (p:SyncPoint) WHERE p.id IS NULL WITH p LIMIT 1 CREATE (:SyncPoint {id: p.syncPointKey, mark: 'x'}) RETURN 1 AS ok",
                                    "MATCH (p:SyncPoint), (r:Record) WHERE p.id IS NULL WITH p, r LIMIT 1 CREATE (p)-[:IS_OF_TYPE]->(r) RETURN 1 AS ok"])
async def test_a_sync_point_the_copy_would_lose_is_refused(rig: Neo4jRig, capsys, change: str) -> None:
    await save_synced_connector(rig.source, rig.org)
    assert await rig.cypher(change)
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and "sync_point" in [p["code"] for p in report["problems"]], report


async def test_a_page_both_live_and_in_the_trash_at_one_key_is_refused(rig: Neo4jRig, capsys) -> None:
    """PostgreSQL keeps one row for a record's place at a key: two different ones on the source would lose one."""
    await save_link_world(rig.source, rig.org)
    assert await rig.cypher("MATCH (r:Record)-[:LIVED_AT]->(k:LinkKey) WITH r, k LIMIT 1 CREATE (r)-[:LIVES_AT {dependent: false}]->(k) RETURN 1 AS ok")
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [p["code"] for p in report["problems"]] == ["collapsed"], report


async def test_a_link_reference_without_a_key_is_refused_before_anything_is_copied(rig: Neo4jRig, capsys) -> None:
    await save_link_world(rig.source, rig.org)
    assert await rig.cypher("MATCH ()-[r:REFERS_TO]->() WITH r LIMIT 1 REMOVE r.part RETURN 1 AS ok")
    await rig.mode(True)
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and [p["code"] for p in report["preflight"]["problems"]] == ["link_reference"], report
    assert await rig.rows() == 0


async def _first_hub_page(rig: Neo4jRig) -> tuple[int, str, str]:
    """Where a one-worker copy first stops inside a start node: the pages with rows up to it, its stream and its cursor."""
    reader, pages = rig.reader(), 0
    for s in sorted(await reader.streams(), key=lambda s: s.kind != NODE):      # nodes first, as bulk copies them
        after = None
        while True:
            p = await reader.page(s, after, stage.PAGE[s.kind])
            pages += bool(p.rows)
            if _half(p.after):
                return pages, s.name, p.after
            if p.after is None:
                break
            after = p.after
    raise AssertionError("no start node holds more relationships than a page")


@pytest.mark.parametrize("where", ["first-page", "inside-a-hub"])
async def test_a_copy_stopped_after_a_batch_goes_on_from_its_checkpoints_to_the_same_rows(rig: Neo4jRig, capsys, monkeypatch, where: str) -> None:
    monkeypatch.setattr(stage, "PAGE", {NODE: 50, EDGE: 7})                # several pages per stream, and start nodes holding more than a page
    await rig.mode(True)
    hub = None
    if where == "first-page":
        stop, workers = 1, "2"
    else:
        stop, stream, cursor = await _first_hub_page(rig)
        workers, hub = "1", (stream, cursor)                                   # one worker reads the streams one by one, so the stop is known
    code, report = await rig.run(capsys, "bulk", "--offline", "--workers", workers, "--stop-after-batches", str(stop))
    assert (code, report["stopped_after"]) == (1, stop)
    _, status = await rig.run(capsys, "status")
    saved = sum(s["rows"] for s in status["progress"]["streams"].values())
    assert status["running"] and saved > 0
    if hub is not None:
        assert status["progress"]["streams"][hub[0]]["after"] == hub[1]       # the checkpoint is inside the start node
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 0, report
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    assert saved < sum(c["source"] for c in report["collections"].values())       # the stop fell before the end


async def test_a_copy_killed_mid_page_goes_on_from_its_checkpoints_to_the_same_rows(rig: Neo4jRig, capsys) -> None:
    await rig.mode(True)
    after = random.Random(13).randrange(3, 15)       # kill after this many pages of rows were saved, while more are being written
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.integration.graph_to_pg.neo4j_child", "bulk", "--offline", "--workers", "3",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert proc.stderr is not None
    pages = 0
    while pages < after:
        line = await asyncio.wait_for(proc.stderr.readline(), timeout=120)
        assert line, "the copy ended before it was killed"
        if line.startswith(b'{"event": "graph_to_pg.page"') and json.loads(line)["rows"]:
            pages += 1
    proc.send_signal(signal.SIGKILL)
    assert await proc.wait() == -signal.SIGKILL
    _, status = await rig.run(capsys, "status")
    assert status["running"] and sum(s["rows"] for s in status["progress"]["streams"].values()) > 0
    code, report = await rig.run(capsys, "bulk", "--offline")              # the killed process's lock and read went with it
    assert code == 0, report
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report


async def test_a_restart_of_the_source_during_the_copy_fails_the_verify(rig: Neo4jRig, capsys) -> None:
    await _copy(rig, capsys)
    await rig.mode(True)                         # still read-only after it: a setting another restart may not keep, so the copy is not trusted
    code, report = await rig.run(capsys, "verify")
    assert (code, report["error"]) == (3, "source_restarted"), report
    assert (await rig.run(capsys, "bulk", "--offline"))[1]["error"] == "source_restarted"


async def test_a_node_paging_cannot_read_fails_the_verify(rig: Neo4jRig, capsys) -> None:
    await _copy(rig, capsys)
    await rig.mode(False)
    await rig.cypher("CREATE (:Record {orgId: $org, recordName: 'no id'})", org=rig.org)       # after preflight: no id, so no page holds it
    await rig.mode(True)
    assert (await rig.run(capsys, "reset", "--yes"))[0] == 0               # the restarts ended what this copy can prove; compare as it stands
    code, report = await rig.run(capsys, "verify")
    assert code == 3 and report["unexplained"] == 0, report
    assert report["unread_rows"] == {"node:records": {"source": report["collections"]["node:records"]["source"] + 1,
                                                      "read": report["collections"]["node:records"]["source"]}}, report["unread_rows"]


async def test_a_planted_difference_is_named_and_fails_the_verify_unless_accepted(rig: Neo4jRig, capsys, tmp_path) -> None:
    await _copy(rig, capsys)
    rec, deleted = [r["id"] for r in await rig.cypher("MATCH (r:Record) RETURN r.id AS id ORDER BY id LIMIT 2")]
    g = (await rig.cypher(f"MATCH (a)-[:{GRANT}]->(b) RETURN a.id AS f, labels(a) AS fl, b.id AS t, labels(b) AS tl ORDER BY f, t LIMIT 1"))[0]
    reader = rig.reader()
    gf, gt = (reader._coll(g["fl"]), g["f"]), (reader._coll(g["tl"]), g["t"])
    await rig.pg(lambda tx: tx.execute("""UPDATE graph.nodes n SET doc = n.doc || '{"recordName": "planted"}'::jsonb
        WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2""", rig.org, rec), write=True)
    await rig.pg(lambda tx: tx.execute("""UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('isDeleted', NOT coalesce((n.doc->>'isDeleted')::boolean, false))
        WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2""", rig.org, deleted), write=True)                   # a record shown or hidden
    lost = await rig.pg(lambda tx: tx.fetch("""DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = $2 AND e.from_id = $3
        AND e.to_coll = $4 AND e.to_id = $5 RETURNING e.ekey, e.doc""", rig.org, *gf, *gt), write=True)                                       # an under-share
    await rig.pg(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
        VALUES ($1, 'permission', 'users', 'planted-user', 'records', $2, 'USER', '{"type": "USER", "role": "OWNER"}'::jsonb)""", rig.org, rec), write=True)   # an over-share
    await rig.pg(lambda tx: tx.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'pgOnlyProbe', 'p1', '{"id": "p1"}'::jsonb)""",
                                       rig.org), write=True)            # a collection the source does not hold at all
    code, report = await rig.run(capsys, "verify")
    assert code == 3
    got = {(json.loads(d["row"])[1], d["diff"]) for d in report["diffs"]}
    assert got == {("records", "changed"), ("permission", "missing"), ("permission", "extra"), ("pgOnlyProbe", "extra")}, report["diffs"]
    assert sum(d["diff"] == "changed" for d in report["diffs"]) == 2
    entries = [e for d in report["diffs"] for e in d["entries"]]
    code, report = await rig.run(capsys, "verify", "--accept", accept_file(tmp_path / "a.json", entries))
    assert code == 3 and [(json.loads(d["row"])[1], d["diff"]) for d in report["diffs"] if not d["accepted"]] == [("permission", "missing")], report
    for r in lost:      # a missing grant is never accepted: it has to be there
        await rig.pg(lambda tx, r=r: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            VALUES ($1, 'permission', $2, $3, $4, $5, $6, $7::jsonb)""", rig.org, *gf, *gt, r["ekey"], r["doc"]), write=True)
    code, report = await rig.run(capsys, "verify", "--accept", str(tmp_path / "a.json"))
    assert code == 0 and report["accepted_rows"] == 5, report


async def test_a_source_with_derived_fields_left_unfilled_is_refused_until_fill_source(rig: Neo4jRig, capsys) -> None:
    with for_org(rig.org, job=TEST_JOB):
        world = await write_world(rig.source, rig.org, uuid.uuid4().hex, 2)
    await rig.backfill()
    rec = world["records"][0]
    await rig.cypher(f"MATCH (c:`{collection_to_label('codeFiles')}` {{id: $k}}) REMOVE c.connectorId, c.recordGroupId", k=rec)   # not yet backfilled
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [(p["code"], p["accepted"]) for p in report["problems"]] == [("derived_fields_pending", False)], report
    code, report = await rig.run(capsys, "fill-source")                       # while the source still takes writes
    assert code == 0 and report["updated"] >= 1, report
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0, report
    assert await rig.pg(lambda tx: tx.fetchval("""SELECT n.doc->>'connectorId' FROM graph.nodes n
        WHERE n.org_id = $1 AND n.coll = 'codeFiles' AND n.id = $2""", rig.org, rec)) is not None


_PLANTED = ["two-labels", "kh-only", "alias-x", "h1", 42, "t1", "r-other", "second-org"]


# the pair's own grant once more, written later
SAME_ACCESS = (f"MATCH (a {{id: $f}})-[e:{GRANT} {{type: 'USER'}}]->(b {{id: $t}}) WITH a, b, e LIMIT 1 CREATE (a)-[n:{GRANT}]->(b) "
               "SET n = properties(e), n.updatedAtTimestamp = 9999999999999")


async def test_preflight_refuses_what_it_cannot_copy_exactly(rig: Neo4jRig, capsys, tmp_path) -> None:
    assert (await rig.run(capsys, "preflight"))[0] == 0
    g = (await rig.cypher(f"MATCH (a)-[e:{GRANT} {{type: 'USER'}}]->(b) RETURN a.id AS f, b.id AS t ORDER BY f, t LIMIT 1"))[0]
    await rig.cypher(f"MATCH (a {{id: $f}})-[:{GRANT}]->(b {{id: $t}}) WITH a, b LIMIT 1 CREATE (a)-[:{GRANT} {{type: 'GROUP', role: 'WRITER'}}]->(b)", **g)
    code, report = await rig.run(capsys, "preflight")
    assert code == 3
    [collapsed] = [p for p in report["problems"] if p["code"] == "collapsed"]           # PostgreSQL keeps one grant per pair
    assert len(collapsed["keys"]) == 2 and not collapsed["accepted"]
    accept = accept_file(tmp_path / "accept.json", collapsed["keys"])
    code, report = await rig.run(capsys, "preflight", "--accept", accept)               # the kept one would give another access
    assert code == 3 and "cannot be accepted" in report["problems"][0]["detail"], report
    await rig.cypher(f"MATCH (a {{id: $f}})-[e:{GRANT} {{type: 'GROUP', role: 'WRITER'}}]->(b {{id: $t}}) DELETE e", **g)
    await rig.cypher(SAME_ACCESS, **g)
    [collapsed] = [p for p in (await rig.run(capsys, "preflight"))[1]["problems"] if p["code"] == "collapsed"]
    accept = accept_file(tmp_path / "accept.json", collapsed["keys"])
    assert (await rig.run(capsys, "preflight", "--accept", accept))[0] == 0

    rec, user = "MATCH (r:Record) WITH r ORDER BY r.id LIMIT 1", "MATCH (u:User) WITH u ORDER BY u.id LIMIT 1"
    cases = [
        ("CREATE (:Record {orgId: $org, recordName: 'no id'})", "node_id"),                      # paging by id never reads these
        ("CREATE (:Record {id: 42, orgId: $org})", "node_id"),
        (f"CREATE (:{collection_to_label('tools')} {{id: 't1', orgId: $org}})", "no_unique_id"),
        ("CREATE (:Record {id: 'r-other', orgId: 'some-other-org'})", "foreign_org"),
        (f"{user} {rec} CREATE (u)-[:{GRANT} {{type: 'USER', role: 'READER', orgId: 'some-other-org'}}]->(r)", "foreign_org"),
        (f"CREATE (:{collection_to_label('organizations')} {{id: 'second-org'}})", "install_org"),
        ("CREATE (:Record:User {id: 'two-labels', orgId: $org})", "node_labels"),                # read once per label, or by neither
        ("CREATE (:KhFolder {id: 'kh-only'})", "node_labels"),
        (f"{rec} CREATE (:TaxonomyAlias {{id: 'alias-x'}})-[:{GRANT} {{type: 'USER'}}]->(r)", "edge_start"),   # starts at no copied node
        ("CREATE (:ConnectorDeleteHandle {id: 'h1', connectorId: 'c1'})", "connector_delete_running"),
    ]
    missed = []
    for planted, problem in cases:
        await rig.cypher(planted, org=rig.org)
        code, report = await rig.run(capsys, "preflight", "--accept", accept)
        if code != 3 or problem not in [p["code"] for p in report["problems"] if not p["accepted"]]:
            missed.append((problem, planted, report["problems"]))
        await rig.cypher("MATCH (n) WHERE n.id IS NULL OR n.id IN $ids DETACH DELETE n", ids=_PLANTED)
        await rig.cypher(f"MATCH ()-[e:{GRANT} {{orgId: 'some-other-org'}}]->() DELETE e")
    assert missed == []
    assert (await rig.run(capsys, "preflight", "--accept", accept))[0] == 0

    code, report = await rig.run(capsys, "bulk", "--offline", "--accept", accept)      # the source still takes writes
    assert (code, report["error"]) == (3, "source_writable")
    assert await rig.rows() == 0


async def test_a_parallel_grant_among_an_organizations_org_wide_grants_is_found(rig: Neo4jRig, capsys) -> None:
    """Org-wide grants are all one start node's, the organization: preflight still finds two grants of one pair among them."""
    org = f"MATCH (o:{collection_to_label('organizations')} {{id: $org}}) MATCH (r:Record)"
    await rig.cypher(f"{org} CREATE (o)-[:{GRANT} {{type: 'ORG', role: 'READER'}}]->(r)", org=rig.org)
    assert (await rig.run(capsys, "preflight"))[0] == 0
    await rig.cypher(f"{org} WITH o, r ORDER BY r.id LIMIT 1 CREATE (o)-[:{GRANT} {{type: 'ORG', role: 'WRITER'}}]->(r)", org=rig.org)
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [p["code"] for p in report["problems"]] == ["collapsed"], report
    assert len(report["problems"][0]["keys"]) == 2 and rig.org in json.dumps(report["problems"][0]["keys"])


async def test_a_link_kept_as_both_link_types_is_one_row_when_equal_and_refused_when_not(rig: Neo4jRig, capsys) -> None:
    pair = f"MATCH (a)-[l:{LINK}]->(b) WITH a, b, l ORDER BY a.id, b.id LIMIT 1"
    await rig.cypher(f"{pair} CREATE (a)-[r:{REL}]->(b) SET r = properties(l), r.weight = 0.5")     # a link written before links had their own type
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [p["code"] for p in report["problems"]] == ["collapsed"], report
    await rig.cypher(f"{pair} MATCH (a)-[r:{REL}]->(b) SET r = properties(l)")
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and [d["diff"] for d in report["diffs"]] == ["collapsed_equal"], report


async def test_a_duplicate_grant_split_across_pages_is_copied_as_one_row_when_accepted(rig: Neo4jRig, capsys, monkeypatch, tmp_path) -> None:
    g = (await rig.cypher(f"MATCH (a:User)-[e:{GRANT} {{type: 'USER'}}]->(b) RETURN a.id AS f, b.id AS t ORDER BY f, t LIMIT 1"))[0]
    await rig.cypher(SAME_ACCESS, **g)
    [collapsed] = [p for p in (await rig.run(capsys, "preflight"))[1]["problems"] if p["code"] == "collapsed"]
    accept = accept_file(tmp_path / "accept.json", collapsed["keys"])
    monkeypatch.setattr(stage, "PAGE", {NODE: 5000, EDGE: 1})            # one relationship a page: the two grants are on two pages
    await _copy(rig, capsys, "--accept", accept)
    code, report = await rig.run(capsys, "verify", "--accept", accept)
    assert code == 0 and [d["diff"] for d in report["diffs"]] == ["collapsed"], report
