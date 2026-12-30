"""What the graph copy's real-store tests share, whatever the source store: the PostgreSQL side, the install's org and the command line.

A store's test adds its own rig (``reader()``, and how it makes the source read-only) and its world.
"""
from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.core.db import DbConfig, KernelDB
from app.core.org_context import for_org
from app.harness.memory_graph import ChatNode, MemoryGraph, chat_node_key
from app.migrations.graph_to_pg.__main__ import main
from app.migrations.graph_to_pg.checkpoints import CheckpointStore, asyncpg_url
from app.migrations.graph_to_pg.stage import Stores
from app.models.entities import Org, RecordGroupType
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.vector_db import membership_seq
from tests.integration.graph_db import link_order_support as links
from tests.integration.graph_db.stage_forward_compat_support import stage_document

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from app.migrations.graph_to_pg.ports import SourceGraphReader

LOG = logging.getLogger("graph-to-pg-it")
TEST_JOB = "graph-to-pg-test"


def need(var: str) -> str:
    if not os.environ.get(var):
        pytest.skip(f"{var} is not set")
    return os.environ[var]


def pg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PostgreSQL logins the copy uses; a missing one skips (CI fails a skip)."""
    for var in ("PG_CORE_URL", "PG_TEST_MIGRATE_URL", "PG_ADMIN_URL"):
        need(var)
    monkeypatch.setenv("PG_JOBS_URL", need("PG_TEST_JOBS_URL"))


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


async def end_jobs() -> None:
    con = await asyncpg.connect(asyncpg_url(os.environ["PG_TEST_MIGRATE_URL"]))
    try:
        await con.execute("SELECT platform.job_finish(j.id, 'cancelled') FROM platform.jobs j WHERE j.kind = 'graph_migration' AND j.status = 'running'")
    finally:
        await con.close()


def accept_file(path: Path, entries: list[dict]) -> str:
    path.write_text(json.dumps(entries))
    return str(path)


async def add_external_org(source: Any, org: str) -> str:  # noqa: ANN401
    """An account a connector keeps as an organization (Salesforce): copied as a node, never taken for the install's org or another org."""
    external = Org(name="Acme Corp", is_external=True, parent_org_id=org)
    with for_org(org, job=TEST_JOB):
        await source.batch_upsert_nodes([external.to_arango_org()], "organizations")
    return external.id


async def add_chat_node(source: Any, org: str) -> str:  # noqa: ANN401
    """A chat record's node in memory's own collection, written as the application writes it: graph data the copy carries."""
    with for_org(org, job=TEST_JOB):
        await MemoryGraph(source).put_chat_nodes(org, [ChatNode("chat-1", created_at=1, last_activity_at=2)])
    return chat_node_key(org, "chat-1")


async def _unused(*_a: object) -> list:
    return []


def link_world(graph: Any, org: str) -> links.LinkStore:  # noqa: ANN401
    """The same records whatever store they are saved to: fixed names and connector."""
    return links.LinkStore(graph, org, _unused, _unused, run="lw", connector_id="conn-links")


async def save_link_world(graph: Any, org: str) -> None:  # noqa: ANN401
    """Saved by the application's own link writer: a holder that refers to a live page, a page in the trash and a bare issue key, and a save whose
    link work is still owed."""
    world, site = link_world(graph, org), links.SITE
    with for_org(org, job=TEST_JOB):
        await world.connector_app()
        await world.save("live", links.WIKI)
        await world.save("gone", f"{site}/wiki/spaces/ENG/pages/77/Gone")
        await world.save("issue", f"{site}/browse/ENG-7")
        await world.save("holder", f"{site}/browse/ENG-1", [links.WIKI_PASTED, f"{site}/wiki/spaces/ENG/pages/77/Gone", "ENG-7"])
        await world.save("owed", f"{site}/browse/ENG-2", [links.WIKI], phase2=False)
        with links.collecting_link_work() as work:
            await world.trash(["gone"])
        await world.runner.run(work, trigger="delete")


async def change_link_world(graph: Any, org: str) -> None:  # noqa: ANN401
    """What an install does after the copy: a live page to the trash and back, a page in the trash restored, a holder and a page saved again."""
    world = link_world(graph, org)
    with for_org(org, job=TEST_JOB):
        for name in ("live", "gone"):
            with links.collecting_link_work() as work:
                doc = await world.stored(name)
                batch = doc["deleteBatchId"] if doc.get("isDeleted") else await world.trash([name])
                assert await graph.restore_records([{"id": world.rid(name)}], batch, connector_id=world.connector_id) == [world.rid(name)]
            await world.runner.run(work, trigger="restore")
        await world.save("holder", f"{links.SITE}/browse/ENG-1", [links.WIKI])
        await world.save("live", f"{links.SITE}/wiki/spaces/ENG/pages/4243/Moved")


def sync_points(graph: Any, org: str, kind: SyncDataPointType = SyncDataPointType.RECORDS) -> SyncPoint:  # noqa: ANN401
    return SyncPoint("conn-synced", org, kind, GraphDataStore(LOG, graph))


async def save_synced_connector(graph: Any, org: str) -> None:  # noqa: ANN401
    """What a connector that synced once leaves beside its records, written by the application: its sync points, the vector store's refused mark
    (kept among them, under an id and no key) and a stage state."""
    with for_org(org, job=TEST_JOB):
        for n in range(4):
            await sync_points(graph, org).update_sync_point(f"drive/{n}", {"pageToken": f"p-{n}", "deltaLink": f"https://x/{n}"}, encrypt_fields=["deltaLink"])
        users = sync_points(graph, org, SyncDataPointType.USERS)
        assert await users.create_sync_point_if_absent("changes", {"cursor": "c-1"})
        assert await users.update_sync_point_if("changes", {"cursor": "c-1"}, {"cursor": "c-2"})
        await graph.batch_upsert_nodes([{"id": membership_seq.REFUSED_MARK_ID, "mark": "m-1"}], "syncPoints")
        assert await graph.stage_state_create(stage_document(org, "vr-synced"))


async def sync_rows(rig: Any) -> dict[tuple[str, str], dict]:  # noqa: ANN401
    """The rows of ``save_synced_connector``; a time and the sealed link (sealed anew each time) only as set."""
    rows = await rig.pg(lambda tx: tx.fetch("SELECT n.coll, n.id, n.doc::text AS doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll IN ('syncPoints', 'stageStates')", rig.org))
    return {(r["coll"], r["id"]): {k: k in (*_STAMPS, "deltaLink") or v for k, v in json.loads(r["doc"]).items()} for r in rows}


async def assert_sync_goes_on(rig: Any) -> None:  # noqa: ANN401
    """After a copy of ``save_synced_connector``: the connector reads where it stopped and moves on from there, in the row the copy wrote."""
    held = await sync_rows(rig)
    assert len(held) == 7
    stores = await rig.build()
    try:
        with for_org(rig.org, job=TEST_JOB):
            records, users = sync_points(stores.target, rig.org), sync_points(stores.target, rig.org, SyncDataPointType.USERS)
            for n in range(4):
                point = await records.read_sync_point(f"drive/{n}")
                assert (point["pageToken"], point["deltaLink"]) == (f"p-{n}", f"https://x/{n}")
                await records.update_sync_point(f"drive/{n}", {"pageToken": "next"})
                assert (await records.read_sync_point(f"drive/{n}"))["pageToken"] == "next"
            assert not await users.create_sync_point_if_absent("changes", {"cursor": "c-9"})
            assert await users.update_sync_point_if("changes", {"cursor": "c-2"}, {"cursor": "c-3"})
            assert (await stores.target.get_document(membership_seq.REFUSED_MARK_ID, "syncPoints"))["mark"] == "m-1"
            state = stage_document(rig.org, "vr-synced")
            assert not await stores.target.stage_state_create(state)
            assert await stores.target.stage_state_compare_and_set(state["id"], state["status"], "COMPLETED", {"updatedAtMs": 2})
        assert (await sync_rows(rig)).keys() == held.keys()      # one row per key: nothing was written beside the copied ones
    finally:
        await stores.db.close()


async def save_worked_connector(graph: Any, org: str) -> None:  # noqa: ANN401
    """Written by the application: a connector whose records name people, with the note of which roles they carry worked out to its end, and an
    old knowledge base's record group turned into its app."""
    def node(key: str, **doc: object) -> dict:
        return {"id": key, "orgId": org, "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **doc}
    with for_org(org, job=TEST_JOB):
        await graph.batch_upsert_nodes([node("conn-roles", name="Drive", type="Drive", appGroup="Google Workspace", scope="team", isActive=True)], "apps")
        await graph.batch_upsert_nodes([node("u-roles", userId="uid-roles", email="roles@example.com", isActive=True)], "users")
        await graph.batch_upsert_nodes([node(f"r-{t}", recordName=t, externalRecordId=f"ext-{t}", recordType=t, origin="CONNECTOR", connectorId="conn-roles",
                                             connectorName=Connectors.GOOGLE_DRIVE.value) for t in ("FILE", "MAIL")], "records")
        await graph.batch_create_entity_relations([{"_from": f"records/r-{t}", "_to": "users/u-roles", "edgeType": role, "createdAtTimestamp": 1}
                                                   for t, role in (("FILE", "AUTHORED_BY"), ("MAIL", "OWNED_BY"))])
        while not await graph.backfill_role_carriers(org, "conn-roles"):
            pass
        assert await graph.get_role_carriers(org, ["conn-roles"]) == {"conn-roles": {"FILE:AUTHORED_BY", "MAIL:OWNED_BY"}}
        group = node("kb-old", groupName="Notes", groupType=RecordGroupType.KB.value, connectorName=Connectors.KNOWLEDGE_BASE.value,
                     isInternal=False, repoKey="notes")
        await graph.batch_upsert_nodes([group], "recordGroups")
        assert (await graph.migrate_legacy_kb_to_app(group, org, None))["success"]


async def assert_worked_connector_is_copied(rig: Any) -> None:  # noqa: ANN401
    """Both apps arrive without what the copy leaves out on purpose, and with the person edges the roles are worked out from."""
    rows = await rig.pg(lambda tx: tx.fetch("SELECT n.id, n.doc::text AS doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps' "
                                            "AND n.id IN ('conn-roles', 'kb-old')", rig.org))
    apps = {r["id"]: json.loads(r["doc"]) for r in rows}
    assert {k: d["name"] for k, d in apps.items()} == {"conn-roles": "Drive", "kb-old": "Notes"}
    assert [f for d in apps.values() for f in d if f.startswith("roleCarrier") or f in ("isInternal", "repoKey", "groupName")] == []
    assert await rig.pg(lambda tx: tx.fetchval("SELECT count(*) FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'entityRelations' "
                                               "AND e.to_id = 'u-roles'", rig.org)) == 2


async def wipe_pg(rig: Any) -> None:  # noqa: ANN401
    for table in ("graph.edges", "graph.nodes"):
        await rig.pg(lambda tx, t=table: tx.execute(f"DELETE FROM {t} WHERE org_id = $1", rig.org), write=True)


_STAMPS = ("token", "tokenAt", "work", "workAt", "createdAtTimestamp", "updatedAtTimestamp")
_LINK_ROWS = """SELECT e.coll, e.from_id, e.to_id, e.ekey, e.doc::text AS doc FROM graph.edges e
        WHERE e.org_id = $1 AND (e.coll = 'linkRefs' OR (e.coll = 'nodeRelations' AND e.doc ? 'matchedBy'))
    UNION ALL SELECT n.coll, n.id, '', '', n.doc::text FROM graph.nodes n WHERE n.org_id = $1 AND n.coll IN ('linkKeys', 'linkStates')"""


async def link_rows(rig: Any) -> dict[tuple[str, ...], dict]:  # noqa: ANN401
    """Every link row PostgreSQL holds; a random token or a time only as set, a null as absent, and no org on an edge (ArangoDB's hold one)."""
    def plain(r: Any) -> dict:  # noqa: ANN401
        doc = {k: k in _STAMPS or v for k, v in json.loads(r["doc"]).items() if v is not None}
        return doc if r["to_id"] == "" else {k: v for k, v in doc.items() if k != "orgId"}
    return {(r["coll"], r["from_id"], r["to_id"], r["ekey"]): plain(r) for r in await rig.pg(lambda tx: tx.fetch(_LINK_ROWS, rig.org))}


async def assert_links_live_on(rig: Any) -> None:  # noqa: ANN401
    """After a copy of ``save_link_world``: the link rows are those the PostgreSQL provider writes for the same saves, and stay so through later changes."""
    copied = await link_rows(rig)
    assert {(k[3].split("\x1f")[0], d["kind"]) for k, d in copied.items() if k[0] == "linkRefs"} == {
        ("REFERS_TO", "REFERS_TO"), ("at", "LIVES_AT"), ("at", "LIVED_AT")}
    stores = await rig.build()
    try:
        await change_link_world(stores.target, rig.org)
        changed = await link_rows(rig)
        await wipe_pg(rig)
        await save_link_world(stores.target, rig.org)
        assert copied == await link_rows(rig)
        await change_link_world(stores.target, rig.org)
        assert changed == await link_rows(rig)
    finally:
        await stores.db.close()


class Rig:
    """One test's source, org and PostgreSQL graph, and the copy's command line over them."""

    def __init__(self, source: Any, org: str) -> None:  # noqa: ANN401
        self.source, self.org = source, org
        self.manifest: Any = None
        self.external = ""

    def reader(self) -> SourceGraphReader:
        raise NotImplementedError

    async def build(self) -> Stores:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        return Stores(self.reader(), self.source, PostgresGraphProvider(LOG, db), db, CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"]))

    async def run(self, capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, dict]:
        capsys.readouterr()
        code = await main(list(argv), lambda _l: self.build())
        return code, json.loads(capsys.readouterr().out)

    async def backfill(self) -> None:
        """What the app's start-up migration does to the source: the fields one collection keeps in step with another, filled."""
        with for_org(self.org, job=TEST_JOB):
            while await self.source.backfill_code_path_scope(5000, org_id=self.org):
                pass
            assert not await self.source.code_path_scope_pending(org_id=self.org)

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

    async def wipe_pg(self) -> None:
        await wipe_pg(self)
