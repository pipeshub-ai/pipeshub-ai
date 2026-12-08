"""One repository browses as one tree on PostgreSQL: the real Folder connector sync through the real processor, the Knowledge Hub served from the typed copy (kg),
as on an existing install. Old shape synced and copied into kg first, then the backfill; the browse through KnowledgeHubService must show
ONE group under the App, the top-level code file under the root group, and nothing to a second org member with no grant.
Needs PG_CORE_URL (prepare_pg_test_db.sh)."""
from __future__ import annotations

import logging
import secrets
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.local_folder import connector as folder_mod
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.core.org_context import OrgContext, bind
from app.migrations.local_repo_browse_migration import migrate_org
from app.services.graph_db.postgres.kg.drainer import drain_org
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("local-repo-one-tree-pg")


class _Point:
    def __init__(self) -> None:
        self.doc: dict = {}

    async def read_sync_point(self, key) -> dict:
        return dict(self.doc)

    async def update_sync_point(self, key, data, encrypt_fields=None) -> None:
        self.doc.update(data)


class _Rooted(folder_mod.FolderConnector):
    def _resolve_root(self, sync_cfg) -> Path:
        return Path(sync_cfg["root"]).resolve()


async def _world(graph, org, tmp_path: Path, *, old: bool, resync: bool = False) -> dict:
    now = get_epoch_timestamp_in_ms()
    cid = f"lr-{uuid.uuid4().hex[:8]}"
    await graph.batch_upsert_nodes([{"id": org, "name": "Acme", "accountType": "enterprise", "isActive": True,
                                     "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
    await graph.batch_upsert_nodes([{"id": cid, "orgId": org, "name": "repo", "type": Connectors.LOCAL_REPO.value, "appGroup": "Local Storage",
                                     "scope": "personal", "isActive": True, "isConfigured": True, "isAuthenticated": True, "authType": "NONE",
                                     "createdBy": f"uid-owner-{org}", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                   collection=CollectionNames.APPS.value)
    users = {}
    for name in ("owner", "other"):
        key = f"{org}-{name}"
        await graph.batch_upsert_nodes([{"id": key, "userId": f"uid-{name}-{org}", "orgId": org, "email": f"{name}-{org}@example.com",
                                         "fullName": name, "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                       collection=CollectionNames.USERS.value)
        await graph.batch_create_edges([{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org,
                                         "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
        users[name] = f"uid-{name}-{org}"
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = org
    processor.messaging_producer = AsyncMock()
    processor.messaging_producer.send_messages.side_effect = lambda _t, messages, **_: [True] * len(messages)
    root = tmp_path / f"r-{uuid.uuid4().hex[:6]}"
    for rel, text in {".git/HEAD": "ref\n", "setup.py": "print(1)\n", "README.md": "# hi\n", "pkg/a.py": "x=1\n", "pkg/notes.md": "n\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
    c = _Rooted(logger, processor, MagicMock(), cfg, cid, "personal", users["owner"])
    c.record_sync_point = _Point()
    real_groups, real_file = processor.on_new_record_groups, c._file_record
    if old:

        async def groups(batch) -> object:
            for g, _ in batch:
                g.access_only = False
            return await real_groups(batch)

        def file_record(*a, **k) -> object:
            rec = real_file(*a, **k)
            if rec is not None:
                rec.shared_with_me_record_group_ids, rec.shared_groups_complete = [], False
            return rec
        processor.on_new_record_groups = groups
        c._file_record = file_record
    await c.run_sync()
    if resync:
        # the first scheduled sync after the upgrade, before the backfill: it flags the repository group and skips unchanged files
        processor.on_new_record_groups = real_groups
        c._file_record = real_file
        await c.run_sync()
    return {"cid": cid, "users": users, "root": root.name}


async def _browse(graph, org, cid, user) -> list[tuple[str, str, str]]:
    hub, rows, frontier, seen = KnowledgeHubService(logger, graph), [], [(cid, "app")], set()
    while frontier:
        parent, kind = frontier.pop()
        page = await hub.get_nodes(user_id=user, org_id=org, parent_id=parent, parent_type=kind, limit=200)
        if not page.success and page.errorCode == 404 and parent == cid:
            return []          # the App itself is refused to a user with no grant: the deny shape, nothing listed
        assert page.success, page.error
        for item in page.items:
            t = str(getattr(item.nodeType, "value", item.nodeType))
            rows.append((parent, item.name, t))
            if item.hasChildren and item.id not in seen:
                seen.add(item.id)
                frontier.append((item.id, t))
    return rows


@pytest.mark.parametrize("shape", ["new", "migrated", "sync-first"])
async def test_one_tree_on_postgres_served_from_kg(pg_provider, pg_db, tmp_path, shape) -> None:
    org = secrets.token_hex(12)
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        w = await _world(pg_provider, org, tmp_path, old=shape != "new", resync=shape == "sync-first")
        assert (await flip(pg_db, org))[0] == 1, "the connector was not copied into kg"
        if shape != "new":
            before = await _browse(pg_provider, org, w["cid"], w["users"]["owner"])
            # premise: the old shape lists two same-named groups; after a sync of today's connector the repository group is no row yet
            # the backfill has not listed its top-level file, so the file is listed nowhere (what the backfill must put right)
            top_before = [r for r in before if r[0] == w["cid"]]
            assert len(top_before) == (1 if shape == "sync-first" else 2), before
            if shape == "sync-first":
                assert "setup.py" not in [r[1] for r in before], before
            async def publish(events) -> None:
                return None
            await migrate_org(pg_provider, org, logger, publish=publish)
            await drain_org(pg_db, org)
        rows = await _browse(pg_provider, org, w["cid"], w["users"]["owner"])
        top = [r for r in rows if r[0] == w["cid"]]
        assert len(top) == 1 and top[0][2] == "recordGroup", rows
        names = [r[1] for r in rows]
        assert sorted(names) == sorted([w["root"], "setup.py", "README.md", "pkg", "a.py", "notes.md"]), rows
        assert await _browse(pg_provider, org, w["cid"], w["users"]["other"]) == []
        try:
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
        except Exception:
            pass
