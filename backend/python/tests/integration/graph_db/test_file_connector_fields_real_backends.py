"""Against real servers: what the Box, Dropbox and Google Drive connectors write for a file reads back through the record
query on Neo4j, ArangoDB and PostgreSQL. Each record is made by the connector's own record builder from a source
listing entry, stored with ``batch_upsert_records`` and its people linked with ``link_record_people``, as a sync does.

Covered: ``extension``, ``size_bytes`` and ``mime_type``; a stored size of 0 on a file is unknown, and a folder has
no size; the author, owner and editor roles each connector names.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_file_connector_fields_real_backends.py -m integration
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import FileMetadata, FileSharingInfo, FolderMetadata

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.team_directory import TeamMembers
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.sources.client.dropbox.dropbox_ import DropboxResponse
from tests.integration.graph_db import test_record_query_real_backends as rq
from tests.unit.connectors.sources.microsoft.source_accounts_stub import (
    stub_source_accounts,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.models.entities import FileRecord

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("file-connector-fields-it")

WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
ANN_ACCOUNT = "dbid:AAH4f99T0taONIb-OurWxbNQ6ywGRopQngc"
OUTSIDER_ACCOUNT = "dbid:AAB00000000000000000000000000000000"


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[rq.Graph]:
    async with rq.seeded_graph(request.param, monkeypatch) as g:
        yield g


async def _store(g: rq.Graph, built: dict[str, FileRecord]) -> None:
    """Each built record under the test's own id, in the seeded world's group and app (as the mail tests store theirs),
    readable by ann, with its people linked as a sync links them. The connector's name stays the builder's."""
    for name, record in built.items():
        record.id = g.rid(name)
        record.org_id = g.org
        record.record_group_id = g.gid("jira")
        record.connector_id = g.app(Connectors.JIRA)
    await rq._add_to_jira(g, list(built.values()), set(built))
    store = GraphDataStore(logger, g.graph)
    for record in built.values():
        async with store.transaction() as tx:
            await link_record_people(record, tx, logger)


async def _roles_of_ann(g: rq.Graph, name: str) -> list[str]:
    """The roles the record names ann in, by any of her nodes: the seeded world gives her address two spellings."""
    row = await rq._row_of(g, name)
    ann = {g.nid(n) for n in ("ann", "ann2", "annx", "annz")}
    return sorted(p["role"] for p in row["people"] if p["id"] in ann)


async def _ids(g: rq.Graph, *where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
    # As an install with the people fields on asks: a role condition reads the people part of each row.
    told = await run_record_query(g.graph, rq._context(g), RecordQuery.model_validate({"where": list(where), "limit": 20}),
                                  window=2, deadline_seconds=120, people_and_companies=True)
    return rq._names(g, told), dict(told.unknown)


def _of(connector: Connectors) -> dict[str, Any]:
    return {"field": "source", "in": [connector.value]}


def _role(role: str) -> dict[str, Any]:
    return {"person": {"role": role, "ids": ["me"]}}


# ---------------------------------------------------------------- Dropbox


def _dropbox(g: rq.Graph) -> DropboxConnector:
    with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
        conn = DropboxConnector(logger, MagicMock(), MagicMock(), AsyncMock(), "dbx-it", "team", "admin")
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.data_source = AsyncMock()
    conn.data_source.files_get_metadata = AsyncMock(
        return_value=DropboxResponse(success=True, data=SimpleNamespace(id="id:team")))
    p = conn.data_entities_processor
    p.org_id = g.org
    p.skips_permission_writes = AsyncMock(return_value=False)
    p.get_record_by_external_id = AsyncMock(return_value=None)
    p.get_records_by_file_path = AsyncMock(return_value=[])
    p.get_file_record_by_id = AsyncMock(return_value=None)
    p.get_records_in_record_group = AsyncMock(return_value=[])
    p.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    ann = SimpleNamespace(profile=SimpleNamespace(team_member_id="dbmid:ann", account_id=ANN_ACCOUNT,
                                                  email=g.email("ann"), name=SimpleNamespace(display_name="Ann")))
    conn._people_by_account = TeamMembers(raw=[ann], complete=True).people_by_account()
    links = MagicMock()
    links.link_for = AsyncMock(return_value="https://www.dropbox.com/home/Team/x")
    conn._links = MagicMock(return_value=links)
    return conn


def _dropbox_file(modified_by: str | None, *, size: int = 3) -> FileMetadata:
    entry = FileMetadata(name="Plan.PDF", id="id:plan", path_lower="/team/plan.pdf", path_display="/Team/Plan.PDF",
                         rev="0123456789", client_modified=WHEN, server_modified=WHEN, size=size)
    entry.has_explicit_shared_members = False
    entry.sharing_info = FileSharingInfo(read_only=False, parent_shared_folder_id="84528192421", modified_by=modified_by)
    return entry


async def _dropbox_record(conn: DropboxConnector, entry: object) -> FileRecord:
    update = await conn._process_dropbox_entry(entry, "dbmid:ann", "ann@example.com", "rg-1", is_person_folder=False)
    return update.record


async def test_dropbox_file_fields_and_editor_read_back_on_every_store(world: rq.Graph) -> None:
    g = world
    conn = _dropbox(g)
    folder = FolderMetadata(name="Plans.v2", id="id:folder", path_lower="/team/plans.v2", path_display="/Team/Plans.v2")
    await _store(g, {
        "dbx-plan": await _dropbox_record(conn, _dropbox_file(ANN_ACCOUNT)),
        "dbx-folder": await _dropbox_record(conn, folder),
    })
    dropbox = _of(Connectors.DROPBOX)

    assert await _ids(g, dropbox, {"field": "extension", "in": ["pdf"]}) == (["dbx-plan"], {})
    assert await _ids(g, dropbox, {"field": "mime_type", "in": ["application/pdf"]}) == (["dbx-plan"], {})
    assert await _ids(g, dropbox, {"field": "size_bytes", "from": 1, "to": 3}) == (["dbx-plan"], {})
    # A folder has no size, as a fact; a file has one.
    assert await _ids(g, dropbox, {"field": "size_bytes", "missing": True}) == (["dbx-folder"], {})
    assert await _ids(g, dropbox, {"field": "extension", "missing": True}) == (["dbx-folder"], {})
    assert await _roles_of_ann(g, "dbx-plan") == ["LAST_MODIFIED_BY"]
    assert (await _ids(g, dropbox, _role("editor")))[0] == ["dbx-plan"]


async def test_dropbox_times_the_source_does_not_give_read_as_not_known_on_every_store(world: rq.Graph) -> None:
    g = world
    conn = _dropbox(g)
    folder = FolderMetadata(name="Plans", id="id:folder", path_lower="/team/plans", path_display="/Team/Plans")
    plan = await _dropbox_record(conn, _dropbox_file(ANN_ACCOUNT))
    assert plan.source_created_at is None and plan.source_updated_at is not None
    await _store(g, {"dbx-plan": plan, "dbx-folder": await _dropbox_record(conn, folder)})
    dropbox = _of(Connectors.DROPBOX)
    # No creation time for either, no change time for the folder: each store keeps them, and they are not known.
    found, unknown = await _ids(g, dropbox, {"field": "created", "from": "2020-01-01", "to": "2030-12-31"})
    assert found == [] and unknown.get("created") == 2
    found, unknown = await _ids(g, dropbox, {"field": "updated", "from": "2020-01-01", "to": "2030-12-31"})
    assert found == ["dbx-plan"] and unknown.get("updated") == 1


async def _dropbox_changed_by_an_outsider(g: rq.Graph) -> None:
    """ann's file, then the same file changed since by an account the team list does not name."""
    conn = _dropbox(g)
    await _store(g, {"dbx-plan": await _dropbox_record(conn, _dropbox_file(ANN_ACCOUNT))})
    await _store(g, {"dbx-plan": await _dropbox_record(conn, _dropbox_file(OUTSIDER_ACCOUNT, size=4))})


async def test_dropbox_file_changed_by_an_outsider_reads_its_new_fields(world: rq.Graph) -> None:
    g = world
    await _dropbox_changed_by_an_outsider(g)
    assert await _ids(g, _of(Connectors.DROPBOX), {"field": "size_bytes", "from": 4, "to": 4}) == (["dbx-plan"], {})


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "Dropbox stale editor (#9605): a file last changed by an account the team list does not name (an outsider or a "
    "deleted account) keeps the editor edge an earlier sync wrote, so the earlier editor still matches as exact. The "
    "fix waits for a ruling."))
async def test_dropbox_editor_who_is_no_longer_named_does_not_match_as_exact(world: rq.Graph) -> None:
    g = world
    await _dropbox_changed_by_an_outsider(g)
    # Not ann's as a fact: Dropbox now names someone else.
    assert (await _ids(g, _of(Connectors.DROPBOX), _role("editor")))[0] == []


# ---------------------------------------------------------------- Box


def _box(g: rq.Graph) -> BoxConnector:
    processor = MagicMock()
    processor.org_id = g.org
    processor.get_record_by_external_id = AsyncMock(return_value=None)
    processor.skips_permission_writes = AsyncMock(return_value=False)
    with patch("app.connectors.sources.box.connector.BoxApp"):
        conn = BoxConnector(logger=logger, data_entities_processor=processor, data_store_provider=MagicMock(),
                            config_service=AsyncMock(), connector_id="box-it", scope="team", created_by="admin")
    conn.sync_filters = FilterCollection()
    conn._cached_date_filters = (None, None, None, None)
    conn._get_permissions = AsyncMock(return_value=[])
    return conn


def _box_entry(g: rq.Graph, kind: str, entry_id: str, name: str, size: int) -> dict[str, Any]:
    ann = {"type": "user", "id": "111", "name": "Ann", "login": g.email("ann")}
    return {
        "type": kind, "id": entry_id, "name": name, "size": size, "etag": "3",
        "created_at": "2026-01-01T10:00:00-08:00", "modified_at": "2026-02-01T10:00:00-08:00",
        "path_collection": {"total_count": 1, "entries": [{"type": "folder", "id": "0", "name": "All Files"}]},
        "created_by": ann, "owned_by": ann,
        "modified_by": {"type": "user", "id": "222", "name": "Ed", "login": "ed@outside.test"},
    }


async def _box_record(conn: BoxConnector, entry: dict[str, Any]) -> FileRecord:
    update = await conn._process_box_entry(entry, "111", "ann@example.com", "rg-1", ds=conn.data_source)
    return update.record


async def test_box_file_fields_and_roles_read_back_on_every_store(world: rq.Graph) -> None:
    g = world
    conn = _box(g)
    await _store(g, {
        "box-plan": await _box_record(conn, _box_entry(g, "file", "1234567", "plan.docx", 2048)),
        "box-folder": await _box_record(conn, _box_entry(g, "folder", "7654321", "Plans", 4096)),
    })
    box = _of(Connectors.BOX)
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    assert await _ids(g, box, {"field": "extension", "in": ["docx"]}) == (["box-plan"], {})
    assert await _ids(g, box, {"field": "mime_type", "in": [docx]}) == (["box-plan"], {})
    assert await _ids(g, box, {"field": "size_bytes", "from": 2048, "to": 2048}) == (["box-plan"], {})
    # Box gives a folder the size of what it holds; a folder still has no size of its own.
    assert await _ids(g, box, {"field": "size_bytes", "missing": True}) == (["box-folder"], {})
    assert await _roles_of_ann(g, "box-plan") == ["AUTHORED_BY", "OWNED_BY"]
    assert (await _ids(g, box, _role("author")))[0] == ["box-folder", "box-plan"]
    assert (await _ids(g, box, _role("owner")))[0] == ["box-folder", "box-plan"]
    # Ed, an outsider, last changed both: neither is ann's.
    assert (await _ids(g, box, _role("editor")))[0] == []


# ---------------------------------------------------------------- Google Drive


def _drive(g: rq.Graph) -> Any:  # noqa: ANN401 - the team connector, imported under its patches
    with patch("app.connectors.sources.google.drive.team.connector.GoogleClient"), \
            patch("app.connectors.sources.google.drive.team.connector.SyncPoint") as sync_point:
        sync_point.return_value = AsyncMock(read_sync_point=AsyncMock(return_value=None), update_sync_point=AsyncMock())
        from app.connectors.sources.google.drive.team.connector import (
            GoogleDriveTeamConnector,
        )

        dep = AsyncMock()
        dep.org_id = g.org
        dep.skips_permission_writes = AsyncMock(return_value=False)
        dep.get_record_by_external_id = AsyncMock(return_value=None)
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"auth": {"adminEmail": "admin@example.com"}, "credentials": {}})
        conn = GoogleDriveTeamConnector(logger=logger, data_entities_processor=dep, data_store_provider=MagicMock(),
                                        config_service=config, connector_id="drive-it", scope="team",
                                        created_by="admin")
    stub_source_accounts(conn)
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.admin_client = MagicMock()
    conn.drive_client = MagicMock()
    conn.admin_data_source = AsyncMock()
    conn.drive_data_source = AsyncMock()
    conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
    conn.config = {"credentials": {}}
    conn._shared_drives_listed = True
    return conn


def _drive_item(g: rq.Graph, file_id: str, name: str, mime: str, size: int | None) -> dict[str, Any]:
    ann = {"kind": "drive#user", "displayName": "Ann", "emailAddress": g.email("ann"), "permissionId": "0457"}
    meta = {
        "id": file_id, "name": name, "mimeType": mime, "createdTime": "2025-01-01T00:00:00Z",
        "modifiedTime": "2025-01-15T00:00:00Z", "shared": False, "headRevisionId": "rev-1", "parents": ["root-1"],
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view", "owners": [ann], "lastModifyingUser": ann,
    }
    if size is not None:
        meta["size"] = str(size)
    if "." in name:
        meta["fileExtension"] = name.rsplit(".", 1)[1]
    return meta


async def _drive_record(conn: Any, meta: dict[str, Any]) -> FileRecord:  # noqa: ANN401
    update = await conn._process_drive_item(metadata=meta, user_id="u1", user_email="admin@example.com",
                                            drive_id="my-drive", raise_on_failure=True)
    return update.record


async def test_drive_file_fields_and_roles_read_back_on_every_store(world: rq.Graph) -> None:
    g = world
    conn = _drive(g)
    await _store(g, {
        "gd-report": await _drive_record(conn, _drive_item(g, "f-report", "report.pdf", "application/pdf", 1024)),
        # A Google Doc has no size at Drive, and the connector stores 0 for it.
        "gd-doc": await _drive_record(conn, _drive_item(g, "f-doc", "Notes", "application/vnd.google-apps.document",
                                                         None)),
        "gd-folder": await _drive_record(conn, _drive_item(g, "f-folder", "Plans",
                                                            "application/vnd.google-apps.folder", None)),
    })
    drive = _of(Connectors.GOOGLE_DRIVE_WORKSPACE)

    assert await _ids(g, drive, {"field": "extension", "in": ["pdf"]}) == (["gd-report"], {})
    assert (await _ids(g, drive, {"field": "mime_type", "in": ["application/pdf"]}))[0] == ["gd-report"]
    assert (await _ids(g, drive, {"field": "mime_type", "in": ["application/vnd.google-apps.document"]}))[0] == [
        "gd-doc"]
    # A stored 0 on a file is not known: neither under 1 KB nor a file with no size.
    assert await _ids(g, drive, {"field": "size_bytes", "to": 1024}) == (["gd-report"], {"size_bytes": 1})
    assert await _ids(g, drive, {"field": "size_bytes", "missing": True}) == (["gd-folder"], {"size_bytes": 1})
    assert await _ids(g, drive, {"field": "size_bytes", "missing": False}) == (["gd-report"], {"size_bytes": 1})
    assert await _roles_of_ann(g, "gd-report") == ["AUTHORED_BY", "LAST_MODIFIED_BY", "OWNED_BY"]
    for role in ("owner", "author", "editor"):
        assert (await _ids(g, drive, _role(role)))[0] == ["gd-doc", "gd-folder", "gd-report"], role
