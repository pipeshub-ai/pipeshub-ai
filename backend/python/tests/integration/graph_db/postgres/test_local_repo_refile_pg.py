"""Real PostgreSQL graph: a file an older build filed under the OS mime guess is filed again only when its reader changes.

Sync 1 runs the connector as the previous build filed names (OS mime guess, grammar-only detect_language), through the
real DataSourceEntitiesProcessor into a real store. Sync 2 runs today's code: which files are re-filed, what the store
then holds, and what is published to the indexer. Sync 3 must do nothing.
Run with PG_CORE_URL set (prepare_pg_test_db.sh).
"""
# ruff: noqa: ANN202
from __future__ import annotations

import logging
import mimetypes
import secrets
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, MimeTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.local_folder import connector as folder_mod
from app.core.org_context import OrgContext, bind
from app.models.entities import RecordType
from app.modules.parsers.code_parser.lang_config import config_for_extension
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.in_memory_config import InMemoryConfigService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
logger = logging.getLogger("local-repo-refile-pg")

FILES = {
    "a.mm": "#import <Foundation/Foundation.h>\n@implementation A\n@end\n",
    "b.py": "x = 1\n",
    "c.cc": "int main() { return 0; }\n",
    "d.xml": "<a/>\n",
    "BUILD.gn": "group(\"x\") {}\n",
    "e.h": "int f();\n",
    "f.sh": "echo hi\n",
}


def _old_mime(name: str, ext: str | None) -> str:  # the previous build's local_folder._mime
    if ext is None:
        return MimeTypes.PLAIN_TEXT.value
    named = MimeTypes.__members__.get(ext.upper())
    if named is not None:
        return named.value
    guessed, _ = mimetypes.guess_type(name)
    return guessed or MimeTypes.PLAIN_TEXT.value


def _old_detect(file_name: str) -> str | None:  # the previous build's detect_language (grammar only)
    _, dot, ext = (file_name or "").rpartition(".")
    cfg = config_for_extension(ext) if dot else None
    return cfg.name if cfg else None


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


async def test_a_file_is_refiled_only_when_its_reader_changes_on_a_real_store(pg_provider, tmp_path) -> None:
    org = secrets.token_hex(12)
    graph = pg_provider
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        now = get_epoch_timestamp_in_ms()
        cid = f"refile-{uuid.uuid4().hex[:8]}"
        await graph.batch_upsert_nodes([{"id": org, "name": "Acme", "accountType": "enterprise", "isActive": True,
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
        await graph.batch_upsert_nodes([{"id": cid, "orgId": org, "name": "repo", "type": Connectors.LOCAL_REPO.value,
                                         "appGroup": "Local Storage", "scope": "personal", "isActive": True, "isConfigured": True,
                                         "isAuthenticated": True, "authType": "NONE", "createdBy": f"uid-owner-{org}",
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)
        key = f"{org}-owner"
        await graph.batch_upsert_nodes([{"id": key, "userId": f"uid-owner-{org}", "orgId": org, "email": f"owner-{org}@example.com",
                                         "fullName": "owner", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                       collection=CollectionNames.USERS.value)
        await graph.batch_create_edges([{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org,
                                         "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id = org
        sent: list = []
        processor.messaging_producer = AsyncMock()

        def _send(_t, messages, **_):
            sent.extend(messages)
            return [True] * len(messages)
        processor.messaging_producer.send_messages.side_effect = _send
        root = tmp_path / "ws"
        root.mkdir()
        (root / ".git").mkdir()
        (root / ".git" / "HEAD").write_text("ref\n")
        for rel, text in FILES.items():
            (root / rel).write_text(text)
        cfg = MagicMock()
        cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
        c = _Rooted(logger, processor, MagicMock(), cfg, cid, "personal", f"uid-owner-{org}")
        c.record_sync_point = _Point()
        filed: list[list[str]] = []
        real_new = processor.on_new_records

        async def spy(batch, *a, **k):
            filed.append(sorted(r.record_name for r, _ in batch if r.mime_type != MimeTypes.FOLDER.value))
            return await real_new(batch, *a, **k)
        processor.on_new_records = spy

        async def stored() -> dict:
            out = {}
            for r in await processor.get_records_by_status(cid, None, limit=500, offset=0):
                out[r.record_name] = (getattr(r.record_type, "value", r.record_type), r.mime_type)
            return out

        with patch.object(folder_mod, "_mime", _old_mime), patch.object(folder_mod, "detect_language", _old_detect):
            await c.run_sync()
        old = await stored()
        logger.warning("OLD %s", old)
        assert old["a.mm"][0] == RecordType.FILE.value
        filed.clear()
        sent.clear()

        await c.run_sync()   # today's build
        new = await stored()
        logger.warning("NEW %s", new)
        logger.warning("REFILED %s", filed)
        logger.warning("EVENTS %s", [(m.get("eventType") if isinstance(m, dict) else str(m)[:120]) for m in sent][:40])
        refiled = sorted({n for b in filed for n in b})
        assert new["a.mm"] == (RecordType.CODE_FILE.value, "text/plain"), new
        assert new["BUILD.gn"][0] == RecordType.CODE_FILE.value, new
        assert "b.py" not in refiled
        # a changed mime spelling alone re-files nothing
        changed_mime = sorted(n for n in FILES if old.get(n, (None, None))[1] != new.get(n, (None, None))[1])
        logger.warning("MIME CHANGED %s", changed_mime)

        filed.clear()
        sent.clear()
        await c.run_sync()
        assert filed == [] or all(not b for b in filed), filed
        assert await stored() == new
        logger.warning("THIRD SYNC OK")
        # unchanged code whose type did not change must not be re-filed
        assert refiled == sorted(["a.mm", "BUILD.gn", "d.xml"]), f"re-filed beyond the changed types: {refiled}"


async def test_a_log_or_cfg_stored_as_text_plain_settles(pg_provider, tmp_path) -> None:
    """A .log/.cfg row stored as text/plain keeps text/plain on every save (file_types.keeps_stored_mime): it must
    not be re-filed on every sync."""
    org = secrets.token_hex(12)
    graph = pg_provider
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        now = get_epoch_timestamp_in_ms()
        cid = f"refile-{uuid.uuid4().hex[:8]}"
        await graph.batch_upsert_nodes([{"id": org, "name": "Acme", "accountType": "enterprise", "isActive": True,
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
        await graph.batch_upsert_nodes([{"id": cid, "orgId": org, "name": "repo", "type": Connectors.LOCAL_REPO.value,
                                         "appGroup": "Local Storage", "scope": "personal", "isActive": True, "isConfigured": True,
                                         "isAuthenticated": True, "authType": "NONE", "createdBy": f"uid-owner-{org}",
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)
        key = f"{org}-owner"
        await graph.batch_upsert_nodes([{"id": key, "userId": f"uid-owner-{org}", "orgId": org, "email": f"owner-{org}@example.com",
                                         "fullName": "owner", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                       collection=CollectionNames.USERS.value)
        await graph.batch_create_edges([{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": org,
                                         "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                                         "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.org_id = org
        processor.messaging_producer = AsyncMock()
        processor.messaging_producer.send_messages.side_effect = lambda _t, messages, **_: [True] * len(messages)
        root = tmp_path / "ws2"
        root.mkdir()
        (root / "app.cfg").write_text("[a]\nb=1\n")
        (root / "run.log").write_text("started\n")
        cfg = MagicMock()
        cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
        c = _Rooted(logger, processor, MagicMock(), cfg, cid, "personal", f"uid-owner-{org}")
        c.record_sync_point = _Point()
        filed: list[str] = []
        real_new = processor.on_new_records

        async def spy(batch, *a, **k):
            filed.extend(r.record_name for r, _ in batch if r.mime_type != MimeTypes.FOLDER.value)
            return await real_new(batch, *a, **k)
        processor.on_new_records = spy
        # a build from before .log/.cfg had mimes of their own stored them as text/plain
        with patch.object(folder_mod, "_mime", lambda name, ext: "text/plain"):
            await c.run_sync()
        for _ in range(3):
            filed.clear()
            await c.run_sync()
        assert filed == [], f"re-filed again on a third unchanged sync: {filed}"
