"""ArangoDB -> PostgreSQL copy against real stores: a generated world copied, checked equal, and granting the same access on both sides.

Needs ARANGO_IT_URL (+ ARANGO_IT_PASSWORD, the root password) and a migrated PostgreSQL as ``scripts/prepare_pg_test_db.sh`` prints it:
PG_CORE_URL, PG_POOLER=none, PG_TEST_MIGRATE_URL, PG_TEST_JOBS_URL and PG_ADMIN_URL (the identity store's org is written with it). The
tests switch the ArangoDB server to read-only mode and back, and each one ends the copy's job, so they run one at a time against servers no
other suite uses (``graph-migrate.yml``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import signal
import sys
import uuid
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.core.db import DbConfig, KernelDB
from app.core.org_context import for_org
from app.migrations.graph_to_pg import oracle, stage
from app.migrations.graph_to_pg.__main__ import main
from app.migrations.graph_to_pg.checkpoints import CheckpointStore, asyncpg_url
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.ports import Stream
from app.migrations.graph_to_pg.readers.arango import ArangoReader
from app.migrations.graph_to_pg.stage import Stores
from app.models.entities import Org, RecordType, TicketRecord
from app.services.graph_db import attr_rev
from app.services.graph_db.arango.connector_delete import DELETE_NOTES
from app.services.graph_db.postgres.kg import bootstrap
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.integration.graph_db.code_path_scope_support import write_world
from tests.integration.graph_to_pg.support import (
    add_chat_node,
    assert_links_live_on,
    assert_sync_goes_on,
    assert_worked_connector_is_copied,
    link_rows,
    save_link_world,
    save_synced_connector,
    save_worked_connector,
)
from tests.integration.real_graph import ARANGO_PASSWORD, connect_arango
from tests.worldgen import Stores as WorldStores
from tests.worldgen import WorldSpec, build, passed
from tests.worldgen import verify as world_verify

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
LOG = logging.getLogger("graph-to-pg-it")
TEST_JOB = "graph-to-pg-test"


def _need(var: str) -> str:
    if not os.environ.get(var):
        pytest.skip(f"{var} is not set")
    return os.environ[var]


class _RecordProps:
    """The generated world writes record properties flat (``p_*``), as the Neo4j and PostgreSQL graphs keep them; ArangoDB keeps them in
    the ``recordProps`` sub-document, which its record schema requires."""

    def __init__(self, p: ArangoHTTPProvider) -> None:
        self._p = p

    def __getattr__(self, name: str) -> object:
        return getattr(self._p, name)

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> object:
        if collection == "records":
            nodes = [{**{k: v for k, v in d.items() if not k.startswith("p_")},
                      **({"recordProps": props} if (props := {k[2:]: v for k, v in d.items() if k.startswith("p_")}) else {})} for d in nodes]
        return await self._p.batch_upsert_nodes(nodes, collection, transaction)


async def identity(*orgs: str) -> None:
    """The identity store's live orgs, as the install's sign-up wrote them (the admin login: the services' logins may not write them)."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("DELETE FROM identity.orgs")
        for o in orgs:
            await con.execute("""INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, created_at, updated_at)
                VALUES ($1, 'example.com', 'admin@example.com', 'business', now(), now())""", o)
    finally:
        await con.close()


class Rig:
    def __init__(self, arango: ArangoHTTPProvider, org: str, url: str) -> None:
        self.arango, self.org, self.url = arango, org, url
        self.manifest: Any = None
        self.external = ""

    async def mode(self, mode: str) -> None:
        async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", ARANGO_PASSWORD)) as s, \
                s.put(f"{self.url}/_admin/server/mode", json={"mode": mode}) as r:
            assert r.status == 200, await r.text()

    async def aql(self, query: str, bind: dict | None = None) -> list:
        return await self.arango.http_client.execute_aql(query, bind or {})

    async def build(self) -> Stores:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        return Stores(ArangoReader(self.arango.http_client), self.arango, PostgresGraphProvider(LOG, db), db,
                      CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"]))

    async def run(self, capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, dict]:
        capsys.readouterr()
        code = await main(list(argv), lambda _l: self.build())
        return code, json.loads(capsys.readouterr().out)

    async def backfill(self) -> None:
        """What the app's start-up migration does to the source: the fields one collection keeps in step with another, filled."""
        with for_org(self.org, job=TEST_JOB):
            while await self.arango.backfill_code_path_scope(5000, org_id=self.org):
                pass

    async def pg(self, fn: Callable[..., Awaitable[object]], *, write: bool = False) -> Any:  # noqa: ANN401
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        try:
            with for_org(self.org, job=TEST_JOB):
                return await db.run(fn, write=write)
        finally:
            await db.close()

    async def rows(self) -> int:
        return await self.pg(lambda tx: tx.fetchval("SELECT (SELECT count(*) FROM graph.nodes n WHERE n.org_id = $1) "
                                                    "+ (SELECT count(*) FROM graph.edges e WHERE e.org_id = $1)", self.org))


async def _end_jobs() -> None:
    con = await asyncpg.connect(asyncpg_url(os.environ["PG_TEST_MIGRATE_URL"]))
    try:
        await con.execute("SELECT platform.job_finish(j.id, 'cancelled') FROM platform.jobs j WHERE j.kind = 'graph_migration' AND j.status = 'running'")
    finally:
        await con.close()


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    for var in ("PG_CORE_URL", "PG_TEST_MIGRATE_URL", "PG_ADMIN_URL"):
        _need(var)
    monkeypatch.setenv("PG_JOBS_URL", _need("PG_TEST_JOBS_URL"))
    url = _need("ARANGO_IT_URL")
    arango = await connect_arango(LOG, f"graph_to_pg_{uuid.uuid4().hex[:12]}")
    r = Rig(arango, uuid.uuid4().hex[:24], url)
    await _end_jobs()
    await identity(r.org)
    r.manifest = await build(WorldSpec(records=400, seed=11, org_id=r.org), WorldStores(_RecordProps(arango), None))
    # An account a connector keeps as an organization (Salesforce): copied as a node, never taken for the install's org or another org.
    external = Org(name="Acme Corp", is_external=True, parent_org_id=r.org)
    with for_org(r.org, job=TEST_JOB):
        await arango.batch_upsert_nodes([external.to_arango_org()], "organizations")
    r.external = external.id
    await r.backfill()
    try:
        yield r
    finally:
        await r.mode("default")
        await _end_jobs()
        await identity()
        for table in ("graph.edges", "graph.nodes"):
            await r.pg(lambda tx, t=table: tx.execute(f"DELETE FROM {t} WHERE org_id = $1", r.org), write=True)
        session = await arango.http_client._get_session()
        async with session.delete(f"{url}/_db/_system/_api/database/{arango.http_client.database}") as resp:
            assert resp.status in (200, 404)
        await arango.http_client.disconnect()


async def _copy(rig: Rig, capsys: pytest.CaptureFixture) -> None:
    await rig.mode("readonly")
    assert (await rig.run(capsys, "preflight"))[0] == 0
    code, report = await rig.run(capsys, "bulk", "--offline", "--workers", "3")
    assert code == 0, report


def _accept(path: Path, entries: list[dict]) -> str:
    path.write_text(json.dumps(entries))
    return str(path)


def _diffs(report: dict) -> set[tuple[str, str]]:
    return {(json.loads(d["row"])[1], d["diff"]) for d in report["diffs"]}


async def test_a_copied_world_is_equal_and_grants_the_same_access_before_and_after_the_typed_graph_takes_over(rig: Rig, capsys) -> None:
    assert passed(await world_verify(rig.manifest, rig.arango))           # the world is right on its own store first
    chat = await add_chat_node(rig.arango, rig.org)                           # memory's own nodes are copied too
    await _copy(rig, capsys)
    assert await rig.pg(lambda tx: tx.fetchval("SELECT n.doc->>'isExternal' FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'organizations' "
                                               "AND n.id = $2", rig.org, rig.external)) == "true"
    assert await rig.pg(lambda tx: tx.fetchval("SELECT n.doc->>'kind' FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'memoryItems' "
                                               "AND n.id = $2", rig.org, chat)) == "chat"
    code, report = await rig.run(capsys, "verify", "--sample", "6", "--seed", "7")
    assert code == 0, report
    access = report["access"]
    assert (access["over"], access["under"], access["seed"], access["users"]) == (0, 0, 7, 6) and access["admitted"] > 0
    assert report["unexplained"] == 0 and all(c["source"] == c["target"] for c in report["collections"].values()), report["collections"]
    assert report["unread_rows"] == {}               # paging read every row each collection's own count holds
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
    await rig.mode("default")                                               # the source left read-only mode: the copy proves nothing any more
    code, report = await rig.run(capsys, "verify")
    assert code == 3 and report["source_writable"] is True


async def test_a_copy_right_after_a_record_was_deleted_goes_through(rig: Rig, capsys) -> None:
    """With the store clock on, every delete leaves a ``recordValues`` tombstone that the TTL index removes minutes later. It
    holds no values, so it is not a row the copy would lose: a copy started in those minutes goes through."""
    assert attr_rev.ATTR_REV_WRITE
    doomed = str(uuid.uuid4())
    with for_org(rig.org, job=TEST_JOB):
        await rig.arango.batch_upsert_records([TicketRecord(
            id=doomed, org_id=rig.org, record_name="gone", record_type=RecordType.TICKET, external_record_id=f"gone-{doomed}",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id=f"{rig.org}-app-gone")])
        await rig.arango.delete_nodes_and_edges([doomed], CollectionNames.RECORDS.value)
    held = await rig.aql("FOR v IN @@c RETURN v", {"@c": attr_rev.RECORD_VALUES})
    assert [v["_key"] for v in held if "goneAt" in v] == [doomed]
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report


async def test_link_references_are_copied_as_the_postgresql_link_writer_keeps_them(rig: Rig, capsys) -> None:
    await save_link_world(rig.arango, rig.org)
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    await assert_links_live_on(rig)


async def test_a_synced_connector_goes_on_from_its_sync_points(rig: Rig, capsys) -> None:
    await save_synced_connector(rig.arango, rig.org)
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    await assert_sync_goes_on(rig)


async def test_a_connector_whose_records_name_people_and_an_old_knowledge_base_are_copied(rig: Rig, capsys) -> None:
    await save_worked_connector(rig.arango, rig.org)
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    await assert_worked_connector_is_copied(rig)


async def test_a_link_reference_without_a_key_is_refused_before_anything_is_copied(rig: Rig, capsys) -> None:
    await save_link_world(rig.arango, rig.org)
    await rig.aql("FOR e IN linkRefs FILTER e.kind == 'LIVES_AT' LIMIT 1 UPDATE e WITH {kind: null} IN linkRefs")
    await rig.aql("FOR e IN linkRefs FILTER e.kind == 'REFERS_TO' LIMIT 1 UPDATE e WITH {part: null} IN linkRefs")
    await rig.mode("readonly")
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and [p["code"] for p in report["preflight"]["problems"]] == ["link_reference"] * 2, report
    assert await rig.rows() == 0


async def test_a_copy_that_kept_link_references_under_another_key_is_found_and_copied_again(rig: Rig, capsys) -> None:
    """As an earlier version's copy: every reference under the empty key. ``verify`` finds the rows, ``bulk`` alone copies nothing, a wipe and a copy mend them."""
    await save_link_world(rig.arango, rig.org)
    await _copy(rig, capsys)
    right = await link_rows(rig)
    await rig.pg(lambda tx: tx.execute("UPDATE graph.edges SET ekey = '' WHERE org_id = $1 AND coll = 'linkRefs'", rig.org), write=True)
    for _ in range(2):
        code, report = await rig.run(capsys, "verify")
        assert code == 3 and {c for c, _ in _diffs(report)} | {c.split(":")[1] for c in report["wide"]} == {"linkRefs"}, report
        assert (await rig.run(capsys, "bulk", "--offline"))[0] == 0      # the job is done: nothing is read again
    assert (await rig.run(capsys, "reset", "--wipe-target", "--confirm", rig.org))[0] == 0
    assert (await rig.run(capsys, "bulk", "--offline"))[0] == 0
    assert (await rig.run(capsys, "verify"))[0] == 0 and await link_rows(rig) == right


async def _row_pages(rig: Rig) -> int:
    """How many pages of rows a whole copy writes, at the current page sizes."""
    total = 0
    for s in await ArangoReader(rig.arango.http_client).streams():
        n = (await rig.aql("RETURN LENGTH(@@c)", {"@c": s.coll}))[0]
        total += -(-n // stage.PAGE[s.kind])
    return total


@pytest.mark.parametrize("stop_after", [1, 7, -1], ids=["first", "seventh", "last-but-one"])
async def test_a_copy_stopped_after_a_batch_goes_on_from_its_checkpoints_to_the_same_rows(rig: Rig, capsys, monkeypatch, stop_after: int) -> None:
    monkeypatch.setattr(stage, "PAGE", {NODE: 50, EDGE: 200})              # several pages per collection, so a stop falls inside one
    stop = stop_after if stop_after > 0 else await _row_pages(rig) - 1
    await rig.mode("readonly")
    code, report = await rig.run(capsys, "bulk", "--offline", "--workers", "2", "--stop-after-batches", str(stop))
    assert (code, report["stopped_after"]) == (1, stop)
    _, status = await rig.run(capsys, "status")
    saved = sum(s["rows"] for s in status["progress"]["streams"].values())
    assert status["running"] and saved > 0
    code, report = await rig.run(capsys, "bulk", "--offline")              # preflight again: the copied external org is not another org
    assert code == 0, report
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report
    assert saved < sum(c["source"] for c in report["collections"].values()) or stop_after < 0      # the stop fell before the end


async def test_a_copy_killed_mid_page_goes_on_from_its_checkpoints_to_the_same_rows(rig: Rig, capsys) -> None:
    await rig.mode("readonly")
    after = random.Random(13).randrange(3, 15)       # kill after this many pages of rows were saved, while more are being written
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.integration.graph_to_pg.child", rig.arango.http_client.database, "bulk", "--offline", "--workers", "3",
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
    code, report = await rig.run(capsys, "bulk", "--offline")              # the killed process's lock went with it
    assert code == 0, report
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and report["unexplained"] == 0, report


async def test_a_second_copy_process_is_refused_while_one_runs(rig: Rig, capsys) -> None:
    await rig.mode("readonly")
    holder = CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"])
    await holder.lock()
    try:
        for argv in (("bulk", "--offline"), ("verify",), ("reset", "--yes")):
            code, report = await rig.run(capsys, *argv)
            assert (code, report["error"]) == (1, "CopyRunning") and "another graph copy process is running" in report["detail"], report
    finally:
        await holder.close()
    assert await rig.rows() == 0
    assert (await rig.run(capsys, "bulk", "--offline"))[0] == 0


async def test_a_restart_of_the_source_during_the_copy_fails_the_verify(rig: Rig, capsys) -> None:
    await _copy(rig, capsys)
    jobs = CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"])
    try:
        progress = await jobs.running()
        assert progress is not None
        progress["source_clock"]["uptime"] += 10**6       # as if the server had run that much longer when the copy started: it restarted since
        await jobs.save(progress)
    finally:
        await jobs.close()
    code, report = await rig.run(capsys, "verify")
    assert (code, report["error"]) == (3, "source_restarted"), report
    assert (await rig.run(capsys, "bulk", "--offline"))[1]["error"] == "source_restarted"


async def test_a_planted_difference_is_named_and_fails_the_verify_unless_accepted(rig: Rig, capsys, monkeypatch, tmp_path) -> None:
    await _copy(rig, capsys)
    rec, deleted = await rig.aql("FOR r IN records SORT r._key LIMIT 2 RETURN r._key")
    grant = (await rig.aql("FOR e IN permission SORT e._key LIMIT 1 RETURN e"))[0]
    gf, gt = grant["_from"].split("/", 1), grant["_to"].split("/", 1)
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
    assert _diffs(report) == {("records", "changed"), ("permission", "missing"), ("permission", "extra"), ("pgOnlyProbe", "extra")}, report["diffs"]
    assert sum(d["diff"] == "changed" for d in report["diffs"]) == 2
    entries = [e for d in report["diffs"] for e in d["entries"]]
    code, report = await rig.run(capsys, "verify", "--accept", _accept(tmp_path / "a.json", entries))
    assert code == 3 and [(json.loads(d["row"])[1], d["diff"]) for d in report["diffs"] if not d["accepted"]] == [("permission", "missing")], report
    for r in lost:      # a missing grant is never accepted: it has to be there
        await rig.pg(lambda tx, r=r: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            VALUES ($1, 'permission', $2, $3, $4, $5, $6, $7::jsonb)""", rig.org, *gf, *gt, r["ekey"], r["doc"]), write=True)
    code, report = await rig.run(capsys, "verify", "--accept", str(tmp_path / "a.json"))
    assert code == 0 and report["accepted_rows"] == 5, report
    await rig.pg(lambda tx: tx.execute("""UPDATE graph.nodes n SET doc = n.doc || '{"recordName": "planted again"}'::jsonb
        WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2""", rig.org, rec), write=True)
    code, report = await rig.run(capsys, "verify", "--accept", str(tmp_path / "a.json"))
    assert code == 3 and [d["row"] for d in report["diffs"] if not d["accepted"]] == [json.dumps(["node", "records", rec], separators=(",", ":"))]
    monkeypatch.setattr(oracle, "BAD_BUCKETS", 0)            # every differing collection reported by its bucket count, no row read twice
    code, report = await rig.run(capsys, "verify", "--accept", str(tmp_path / "a.json"))
    assert code == 3 and report["diffs"] == [] and set(report["wide"]) == {"node:records", "edge:permission", "node:pgOnlyProbe"}, report


async def test_a_source_with_derived_fields_left_unfilled_is_refused_until_fill_source(rig: Rig, capsys) -> None:
    with for_org(rig.org, job=TEST_JOB):
        world = await write_world(rig.arango, rig.org, uuid.uuid4().hex, 2)
    await rig.backfill()
    rec = world["records"][0]
    await rig.aql("UPDATE @k WITH {connectorId: null, recordGroupId: null} IN codeFiles OPTIONS {keepNull: false}", {"k": rec})   # an install that has not run its backfill
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [(p["code"], p["accepted"]) for p in report["problems"]] == [("derived_fields_pending", False)], report
    code, report = await rig.run(capsys, "fill-source")                       # while the source still takes writes
    assert code == 0 and report["updated"] >= 1, report
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0, report
    assert await rig.pg(lambda tx: tx.fetchval("""SELECT n.doc->>'connectorId' FROM graph.nodes n
        WHERE n.org_id = $1 AND n.coll = 'codeFiles' AND n.id = $2""", rig.org, rec)) is not None


async def test_preflight_refuses_what_it_cannot_copy_exactly(rig: Rig, capsys, tmp_path) -> None:
    grant = (await rig.aql("FOR e IN permission FILTER e.type == 'USER' SORT e._key LIMIT 1 RETURN e"))[0]
    await rig.aql("INSERT {_from: @f, _to: @t, type: 'GROUP', role: 'WRITER'} INTO permission", {"f": grant["_from"], "t": grant["_to"]})
    code, report = await rig.run(capsys, "preflight")
    assert code == 3
    [collapsed] = [p for p in report["problems"] if p["code"] == "collapsed"]           # PostgreSQL keeps one grant per pair
    assert len(collapsed["keys"]) == 2 and not collapsed["accepted"]
    accept = _accept(tmp_path / "accept.json", collapsed["keys"])
    code, report = await rig.run(capsys, "preflight", "--accept", accept)               # the kept one would give another access
    assert code == 3 and "cannot be accepted" in report["problems"][0]["detail"], report
    await rig.aql("FOR e IN permission FILTER e._from == @f AND e._to == @t AND e.type == 'GROUP' REMOVE e IN permission", {"f": grant["_from"], "t": grant["_to"]})
    # the pair's own grant once more, written later
    await rig.aql("INSERT MERGE(UNSET(@g, '_key', '_id', '_rev'), {updatedAtTimestamp: 9999999999999}) INTO permission", {"g": grant})
    [collapsed] = [p for p in (await rig.run(capsys, "preflight"))[1]["problems"] if p["code"] == "collapsed"]
    accept = _accept(tmp_path / "accept.json", collapsed["keys"])
    assert (await rig.run(capsys, "preflight", "--accept", accept))[0] == 0

    await rig.aql("FOR u IN users SORT u._key LIMIT 1 UPDATE u WITH {orgId: 'some-other-org'} IN users")
    code, report = await rig.run(capsys, "preflight", "--accept", accept)
    assert code == 3 and [p["code"] for p in report["problems"] if not p["accepted"]] == ["foreign_org"]
    await rig.aql("FOR u IN users FILTER u.orgId == 'some-other-org' UPDATE u WITH {orgId: @o} IN users", {"o": rig.org})

    await rig.aql("FOR o IN organizations FILTER o._key == @o INSERT MERGE(UNSET(o, '_key', '_id', '_rev'), {_key: 'second-org'}) INTO organizations",
                  {"o": rig.org})
    code, report = await rig.run(capsys, "preflight", "--accept", accept)
    assert code == 3 and "install_org" in [p["code"] for p in report["problems"]]
    await rig.aql("REMOVE 'second-org' IN organizations")

    # A connector delete's notes: their collection stays once a delete ran, and stops the copy only while it holds any.
    assert await rig.arango.http_client.create_collection(DELETE_NOTES)
    assert (await rig.run(capsys, "preflight", "--accept", accept))[0] == 0
    await rig.aql("INSERT {_key: 'n1', orgId: @o, connectorId: 'c1', kind: 'started', ids: []} INTO @@c", {"o": rig.org, "@c": DELETE_NOTES})
    code, report = await rig.run(capsys, "preflight", "--accept", accept)
    assert code == 3 and [p["code"] for p in report["problems"] if not p["accepted"]] == ["connector_delete_running"]
    await rig.aql("REMOVE 'n1' IN @@c", {"@c": DELETE_NOTES})

    code, report = await rig.run(capsys, "bulk", "--offline", "--accept", accept)      # the source still takes writes
    assert (code, report["error"]) == (3, "source_writable")
    await rig.mode("readonly")
    code, report = await rig.run(capsys, "bulk", "--offline", "--accept", accept)
    assert code == 0, report
    pair = (rig.org, *grant["_from"].split("/", 1), *grant["_to"].split("/", 1))
    where = "e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = $2 AND e.from_id = $3 AND e.to_coll = $4 AND e.to_id = $5"

    async def pg_pair(sql: str = "") -> list[str]:
        if sql:
            await rig.pg(lambda tx: tx.execute(sql.replace("{where}", where), *pair), write=True)
        return sorted(r["ekey"] for r in await rig.pg(lambda tx: tx.fetch(f"SELECT e.ekey FROM graph.edges e WHERE {where}", *pair)))

    async def verify() -> tuple[int, list[tuple[str, bool]]]:
        code, report = await rig.run(capsys, "verify", "--accept", accept)
        return code, [(d["diff"], d["accepted"]) for d in report["diffs"]]

    # PostgreSQL keeps one of the source's own grants: the loss preflight named, and accepted.
    assert await pg_pair() == ["USER"] and await verify() == (0, [("collapsed", True)])
    # PostgreSQL holds a grant the source does not (another role on the pair, as an over-share would): the accepted collapse does not cover it.
    role = "OWNER" if grant.get("role") != "OWNER" else "READER"
    await pg_pair(f"""UPDATE graph.edges e SET doc = e.doc || '{{"role": "{role}"}}'::jsonb WHERE {{where}}""")
    assert await verify() == (3, [("changed", False)])
    # No grant at all: not covered either.
    assert await pg_pair("DELETE FROM graph.edges e WHERE {where}") == []
    assert await verify() == (3, [("missing", False)])


async def test_a_link_kept_in_both_link_collections_is_one_row_when_equal_and_refused_when_not(rig: Rig, capsys) -> None:
    link = (await rig.aql("FOR e IN recordLinks SORT e._key LIMIT 1 RETURN UNSET(e, '_key', '_id', '_rev')"))[0]
    await rig.aql("INSERT @d INTO nodeRelations", {"d": link})                       # a link written before links had their own collection
    await _copy(rig, capsys)
    code, report = await rig.run(capsys, "verify")
    assert code == 0 and [d["diff"] for d in report["diffs"]] == ["collapsed_equal"], report
    await rig.mode("default")
    await rig.aql("FOR e IN nodeRelations FILTER e._from == @f AND e._to == @t AND e.relationshipType == @r UPDATE e WITH {weight: 0.5} IN nodeRelations",
                  {"f": link["_from"], "t": link["_to"], "r": link["relationshipType"]})
    code, report = await rig.run(capsys, "preflight")
    assert code == 3 and [p["code"] for p in report["problems"]] == ["collapsed"], report


async def test_pages_read_every_key_once_where_byte_and_language_order_differ(rig: Rig, capsys) -> None:
    """The primary index orders keys by bytes, AQL compares them by the server language: the pages hold only while both run on the index."""
    coll = "graph_to_pg_collation_probe"
    client = rig.arango.http_client
    assert await client.create_collection(coll)
    rng = random.Random(5)
    keys = sorted({"".join(rng.choice("aAbBzZ09-_:.@()+,=;$!*'%") for _ in range(rng.randint(1, 6))) for _ in range(700)})
    await rig.aql("FOR k IN @keys INSERT {_key: k} INTO @@c", {"keys": keys, "@c": coll})
    assert (await rig.aql("RETURN ['a' < 'B', 'a' > 'B']"))[0] == [True, False]       # the language order; bytes say 'B' < 'a'
    reader = ArangoReader(client)
    for limit in (7, 100):
        got, after = [], None
        while True:
            page = await reader.page(Stream(NODE, coll), after, limit)
            got += [r.key[0] for r in page.rows]
            if page.after is None:
                break
            after = page.after
        assert got == sorted(keys), limit                    # every key once, in byte order
    code, report = await rig.run(capsys, "preflight")       # a collection the copy has no mapping for stops it
    assert code == 1 and report["error"] == "UnknownShape" and coll in report["detail"]
    assert await client.delete_collection(coll)


async def test_links_to_categories_are_copied_after_them_and_one_to_a_lost_category_is_refused_alone(rig: Rig, capsys) -> None:
    records = await rig.aql("FOR r IN records SORT r._key LIMIT 5 RETURN r._id")
    now = 1_700_000_000_000
    for coll, edges in (("topics", "belongsToTopic"), ("languages", "belongsToLanguage")):      # both links sort before their nodes
        await rig.aql("INSERT {_key: 'kept', name: 'Kept'} INTO @@c", {"@c": coll})
        await rig.aql("FOR r IN @r INSERT {_from: r, _to: @t, createdAtTimestamp: @n} INTO @@e",
                      {"r": records, "t": f"{coll}/kept", "n": now, "@e": edges})
    await rig.aql("INSERT {_from: @r, _to: 'topics/lost', createdAtTimestamp: @n} INTO belongsToTopic", {"r": records[0], "n": now})
    await rig.mode("readonly")
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and report["refused"] == report["unaccepted"] == 1, report
    [row] = report["refused_rows"]
    assert "topics" in row["row"] and "lost" in row["row"] and "not in PostgreSQL" in row["refused_because"]
    code, report = await rig.run(capsys, "verify")
    assert code == 3 and [(json.loads(d["row"])[1], d["diff"]) for d in report["diffs"]] == [("belongsToTopic", "missing")], report
    assert report["collections"]["edge:belongsToLanguage"] == {"source": 5, "target": 5}
    assert report["collections"]["edge:belongsToTopic"] == {"source": 6, "target": 5}


async def test_a_row_postgres_refuses_stops_the_copy_unless_accepted(rig: Rig, capsys, tmp_path) -> None:
    user = (await rig.aql("FOR u IN users SORT u._key LIMIT 1 RETURN u._id"))[0]
    app = (await rig.aql("FOR a IN apps SORT a._key LIMIT 1 RETURN a._id"))[0]
    await rig.aql("INSERT {_from: @f, _to: @t} INTO isOfType", {"f": user, "t": app})        # an isOfType edge starts at a record
    await rig.mode("readonly")
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 3 and report["refused"] == 1 and report["unaccepted"] == 1
    [row] = report["refused_rows"]
    assert json.loads(row["row"])[:2] == ["edge", "isOfType"] and row["diff"] == "missing"
    accept = _accept(tmp_path / "accept.json", [row])
    code, report = await rig.run(capsys, "bulk", "--offline", "--accept", accept)     # the copy is done: the refusal is judged again
    assert (code, report["unaccepted"]) == (0, 0), report
    code, report = await rig.run(capsys, "verify")
    assert code == 3 and [d["diff"] for d in report["diffs"]] == ["missing"]
    assert (await rig.run(capsys, "verify", "--accept", accept))[0] == 0


async def test_the_copy_goes_only_into_the_org_the_install_runs_as(rig: Rig, capsys) -> None:
    """The identity store's one live org, the source's own organization, and the PostgreSQL graph's org must be one; any other is refused."""
    other = uuid.uuid4().hex[:24]
    for live in ((other,), (), (rig.org, other)):
        await identity(*live)
        code, report = await rig.run(capsys, "preflight")
        assert code == 3 and [p["code"] for p in report["problems"]] == ["identity_org"], (live, report)
    await identity(rig.org)
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    try:
        with for_org(other, job=TEST_JOB):
            org_doc = (await rig.aql("FOR o IN organizations FILTER o._key == @o RETURN UNSET(o, '_id', '_rev')", {"o": rig.org}))[0]
            assert await PostgresGraphProvider(LOG, db).import_nodes([{**org_doc, "_key": other}], "organizations") == []
        code, report = await rig.run(capsys, "preflight")
        assert code == 3 and [p["code"] for p in report["problems"]] == ["target_org"]
    finally:
        with for_org(other, job=TEST_JOB):
            await db.run(lambda tx: tx.execute("DELETE FROM graph.nodes n WHERE n.org_id = $1", other), write=True)
        await db.close()


async def test_reset_wipe_target_deletes_what_the_copy_wrote_so_it_can_start_again(rig: Rig, capsys) -> None:
    await _copy(rig, capsys)
    copied = await rig.rows()
    assert (await rig.run(capsys, "reset", "--wipe-target", "--confirm", "not-the-copys-org"))[0] == 2
    assert await rig.rows() == copied
    code, report = await rig.run(capsys, "reset", "--wipe-target", "--confirm", rig.org)
    assert code == 0 and sum(report["wiped"].values()) == copied, report
    assert await rig.rows() == 0 and not (await rig.run(capsys, "status"))[1]["running"]
    code, report = await rig.run(capsys, "bulk", "--offline")
    assert code == 0 and report["rows"] == copied, report
