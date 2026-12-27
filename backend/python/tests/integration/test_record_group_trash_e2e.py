"""A record group whose records are in the trash, against a real Neo4j and a real ArangoDB.

When a source removes a whole group, the connector deletes the group's records
and then the group, which takes the group's edges with it, the records'
BELONGS_TO links included. With ``ENABLE_SOFT_DELETE`` on, those records are
only in the trash, so ``on_record_group_deleted`` keeps the group and its
edges while any of them still belongs to it; a restore then puts them back in
it, and the purge removes the group later. With the flag off, the group is
deleted with every record still in it.

- PostgreSQL: a schema dropped at the source, on full and incremental sync.
- Dropbox: a team folder permanently deleted, before the drive sync reaches its
  files (the order ``run_sync`` uses) and after.
- With the trash on, a group's live records go to the trash with it.

Writes records through ``DataSourceEntitiesProcessor.on_new_records`` over a
real ``GraphDataStore``, so the group and BELONGS_TO edge are the ones a sync
creates, and calls the connectors' own removal methods.

Needs Docker services. A backend whose env var is set but cannot be reached
fails, naming it; one that is not configured skips:

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \
    pytest tests/integration/test_record_group_trash_e2e.py -m integration

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.registry.filters import MultiselectOperator
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.postgres.connector import PostgreSQLConnector
from app.models.entities import FileRecord, RecordGroupType, RecordType, SQLTableRecord
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support import it_backends
from tests.support.edition_defaults import postgres_sync_state
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.models.entities import Record
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "record_group_trash_it"

logger = logging.getLogger("record-group-trash-it")

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value


@dataclass
class _World:
    graph: IGraphDBProvider
    processor: DataSourceEntitiesProcessor
    org_id: str
    connector_id: str

    async def group(self, external_id: str) -> dict | None:
        group = await self.processor.get_record_group_by_external_id(self.connector_id, external_id)
        return None if group is None else await self.graph.get_document(group.id, GROUPS)

    async def belongs_to(self, record_id: str, group_id: str) -> dict | None:
        return await self.graph.get_edge(record_id, RECORDS, group_id, GROUPS, CollectionNames.BELONGS_TO.value)


async def _connect_neo4j(monkeypatch: pytest.MonkeyPatch) -> IGraphDBProvider:
    neo4j_uri = it_backends.endpoint("NEO4J_IT_URI")
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(logger, MagicMock())
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("Neo4jProvider.connect returned False")
    return provider


async def _connect_arango() -> IGraphDBProvider:
    arango_url = it_backends.endpoint("ARANGO_IT_URL")
    config_service = MagicMock()
    config_service.get_config = AsyncMock(
        return_value={"url": arango_url, "username": "root", "password": ARANGO_PASSWORD, "db": ARANGO_DB}
    )
    provider = ArangoHTTPProvider(logger, config_service)
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("ArangoHTTPProvider.connect returned False")
    await provider.ensure_schema()
    return provider


async def _remove(graph: IGraphDBProvider, w: _World) -> None:
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.connectorId = $cid OPTIONAL MATCH (n)-[:IS_OF_TYPE]->(t) DETACH DELETE n, t",
            parameters={"cid": w.connector_id},
        )
        return
    keys = await graph.http_client.execute_aql(
        f"FOR d IN {RECORDS} FILTER d.connectorId == @cid RETURN d._key", {"cid": w.connector_id}
    )
    groups = await graph.http_client.execute_aql(
        f"FOR d IN {GROUPS} FILTER d.connectorId == @cid RETURN d._key", {"cid": w.connector_id}
    )
    ids = [*keys, *groups]
    for collection in (RECORDS, GROUPS, CollectionNames.FILES.value, CollectionNames.SQL_TABLES.value):
        await graph.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d._key IN @ids REMOVE d IN {collection}", {"ids": ids}
        )
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.BELONGS_TO.value,
                  CollectionNames.IS_OF_TYPE.value, CollectionNames.INHERIT_PERMISSIONS.value,
                  CollectionNames.NODE_RELATIONS.value):
        await graph.http_client.execute_aql(
            f"FOR e IN {edges} FILTER PARSE_IDENTIFIER(e._from).key IN @ids "
            f"OR PARSE_IDENTIFIER(e._to).key IN @ids REMOVE e IN {edges}",
            {"ids": ids},
        )


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (_connect_neo4j(monkeypatch) if request.param == "neo4j" else _connect_arango())
        except Exception as exc:
            it_backends.unavailable("NEO4J_IT_URI" if request.param == "neo4j" else "ARANGO_IT_URL", exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        suffix = uuid.uuid4().hex[:10]
        processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
        processor.messaging_producer = AsyncMock()
        w = _World(graph=graph, processor=processor, org_id=f"org-rgt-{suffix}", connector_id=f"conn-rgt-{suffix}")
        processor.org_id = w.org_id
        cleanup.push_async_callback(_remove, graph, w)
        now = get_epoch_timestamp_in_ms()
        assert await graph.batch_upsert_nodes([{"id": w.connector_id, "name": "Shop", "type": "PostgreSQL", "appGroup": "Databases", "scope": "team",
                                                "isActive": True, "orgId": w.org_id, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                              collection=CollectionNames.APPS.value)
        cleanup.push_async_callback(graph.delete_nodes_and_edges, [w.connector_id], CollectionNames.APPS.value)
        yield w


def _trash(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=on))


async def _synced(w: _World, record: Record) -> dict:
    """Write ``record`` as a sync does; returns its group, which that write creates."""
    await w.processor.on_new_records([(record, [])])
    group = await w.group(record.external_record_group_id)
    assert group is not None
    assert await w.belongs_to(record.id, group.get("_key") or group["id"]) is not None
    return group


async def _assert_kept_or_gone(w: _World, record_id: str, group: dict, external_group_id: str, trash_on: bool) -> None:
    group_id = group.get("_key") or group["id"]
    doc = await w.graph.get_document(record_id, RECORDS)
    if trash_on:
        assert doc is not None and doc["isDeleted"] is True and doc["deleteSource"] == "CONNECTOR", doc
        assert await w.group(external_group_id) is not None, "the trash keeps the group"
        assert await w.belongs_to(record_id, group_id) is not None, "the trash keeps the BELONGS_TO edge"
    else:
        assert doc is None
        assert await w.group(external_group_id) is None
        assert await w.belongs_to(record_id, group_id) is None


def _table(w: _World, schema: str, name: str) -> SQLTableRecord:
    return SQLTableRecord(
        id=str(uuid.uuid4()), org_id=w.org_id, record_name=name, record_type=RecordType.SQL_TABLE,
        record_group_type=RecordGroupType.SQL_NAMESPACE.value, external_record_group_id=schema,
        external_record_id=f"{schema}.{name}", external_revision_id="rev-1", version=1,
        origin=OriginTypes.CONNECTOR.value, connector_name=Connectors.POSTGRESQL, connector_id=w.connector_id,
        mime_type=MimeTypes.SQL_TABLE.value, indexing_status=ProgressStatus.COMPLETED.value,
        inherit_permissions=True,
    )


def _postgres(w: _World) -> PostgreSQLConnector:
    """The connector without its __init__: the removals run the connector's own helpers,
    whichever they call, and only the schema listing is stubbed."""
    connector = PostgreSQLConnector.__new__(PostgreSQLConnector)
    connector.data_entities_processor = w.processor
    connector.data_store_provider = w.processor.data_store_provider
    connector.connector_id = w.connector_id
    connector.logger = logger
    for name, value in postgres_sync_state().items():
        setattr(connector, name, value)
    connector.database_name = "shop"
    connector._fetch_schemas = AsyncMock(return_value=[])
    return connector


@pytest.mark.parametrize("sync", ["full", "incremental"])
@pytest.mark.parametrize("trash_on", [True, False])
async def test_a_dropped_postgres_schema_keeps_its_group_while_its_table_is_in_the_trash(
    world: _World, monkeypatch: pytest.MonkeyPatch, sync: str, trash_on: bool,
) -> None:
    _trash(monkeypatch, trash_on)
    table = _table(world, "sales", "orders")
    group = await _synced(world, table)
    connector = _postgres(world)

    if sync == "full":
        assert await PostgreSQLConnector._remove_stale_tables(connector, set()) == {}
        await PostgreSQLConnector._remove_stale_schema_groups(connector, synced_schemas=[])
    else:
        assert await PostgreSQLConnector._handle_deleted_tables(connector, [table.external_record_id]) == {
            table.external_record_id
        }
        op = MultiselectOperator.IN.value
        await PostgreSQLConnector._remove_stale_schema_groups(connector, filters=(None, op, None, op))

    assert connector.sync_stats.errors == 0
    await _assert_kept_or_gone(world, table.id, group, "sales", trash_on)


def _dropbox_file(w: _World, team_folder_id: str) -> FileRecord:
    return FileRecord(
        id=str(uuid.uuid4()), org_id=w.org_id, record_name="budget.xlsx", record_type=RecordType.FILE,
        record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=team_folder_id,
        external_record_id=f"id:{uuid.uuid4().hex[:12]}", external_revision_id="rev-1", version=1,
        origin=OriginTypes.CONNECTOR.value, connector_name=Connectors.DROPBOX, connector_id=w.connector_id,
        mime_type="application/vnd.ms-excel", indexing_status=ProgressStatus.COMPLETED.value,
        is_file=True, extension="xlsx", inherit_permissions=True,
    )


def _team_folder_deleted(team_folder_id: str) -> SimpleNamespace:
    folder = SimpleNamespace(
        display_name="Finance", path=SimpleNamespace(namespace_relative=SimpleNamespace(ns_id=team_folder_id))
    )
    return SimpleNamespace(assets=[SimpleNamespace(is_folder=lambda: True, get_folder=lambda: folder)])


@pytest.mark.parametrize("file_deleted_first", [False, True], ids=["sync-order", "file-first"])
@pytest.mark.parametrize("trash_on", [True, False])
async def test_a_deleted_dropbox_team_folder_keeps_its_group_with_its_file_in_the_trash(
    world: _World, monkeypatch: pytest.MonkeyPatch, trash_on: bool, file_deleted_first: bool,
) -> None:
    """run_sync handles team folder events before the drive sync reaches the folder's files ("sync-order")."""
    _trash(monkeypatch, trash_on)
    team_folder_id = f"ns-{uuid.uuid4().hex[:8]}"
    file = _dropbox_file(world, team_folder_id)
    group = await _synced(world, file)
    connector = SimpleNamespace(data_entities_processor=world.processor, connector_id=world.connector_id, logger=logger)
    connector._extract_folder_info_from_event = lambda event: DropboxConnector._extract_folder_info_from_event(
        connector, event
    )

    if file_deleted_first:
        await DropboxConnector._handle_record_updates(
            connector, SimpleNamespace(is_deleted=True, external_record_id=file.external_record_id)
        )
    await DropboxConnector._handle_record_group_deleted_event(connector, _team_folder_deleted(team_folder_id))

    # A group takes its records with it, whichever is deleted first: a file left
    # behind would point at a group that no longer exists.
    await _assert_kept_or_gone(world, file.id, group, team_folder_id, trash_on)


@pytest.mark.parametrize("trash_on", [True, False])
async def test_a_deleted_group_takes_its_live_records_with_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, trash_on: bool,
) -> None:
    """Without ``trash_live_records``: the records go to the trash, or are deleted with the trash off."""
    _trash(monkeypatch, trash_on)
    table = _table(world, "staging", "events")
    group = await _synced(world, table)

    assert await world.processor.on_record_group_deleted("staging", world.connector_id) is True

    await _assert_kept_or_gone(world, table.id, group, "staging", trash_on)


async def _viewer(w: _World) -> str:
    """A user of the org who has the connector's App and a READER grant on every group of it; returns the user's key."""
    now = get_epoch_timestamp_in_ms()
    key = f"viewer-{w.connector_id}"
    await w.graph.batch_upsert_nodes([{"id": key, "userId": f"uid-{key}", "orgId": w.org_id, "email": f"{key}@example.com", "fullName": "Viewer",
                                       "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.USERS.value)
    await w.graph.batch_upsert_nodes([{"id": w.connector_id, "name": "Shop", "type": "PostgreSQL", "appGroup": "Databases", "scope": "team",
                                       "isActive": True, "orgId": w.org_id, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                     collection=CollectionNames.APPS.value)

    def edge(frm: str, fc: str, to: str, tc: str, **extra: object) -> dict:
        return {"from_id": frm, "from_collection": fc, "to_id": to, "to_collection": tc, "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}
    users, apps = CollectionNames.USERS.value, CollectionNames.APPS.value
    await w.graph.batch_create_edges([edge(key, users, w.connector_id, apps, syncState="COMPLETED", lastSyncUpdate=now)],
                                     collection=CollectionNames.USER_APP_RELATION.value)
    groups = [g.get("_key") or g["id"] for g in await w.graph.get_documents_paginated(GROUPS, filters={"connectorId": w.connector_id}, limit=50)]
    await w.graph.batch_create_edges([edge(key, users, g, GROUPS, type="USER", role="READER") for g in groups],
                                     collection=CollectionNames.PERMISSION.value)
    return key


async def _drop_viewer(w: _World, key: str) -> None:
    if isinstance(w.graph, Neo4jProvider):
        await w.graph.client.execute_query("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", parameters={"ids": [key, w.connector_id]})
        return
    for collection, node in ((CollectionNames.USERS.value, key), (CollectionNames.APPS.value, w.connector_id)):
        await w.graph.http_client.execute_aql(f"FOR d IN {collection} FILTER d._key == @k REMOVE d IN {collection}", {"k": node})
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.USER_APP_RELATION.value):
        await w.graph.http_client.execute_aql(
            f"FOR e IN {edges} FILTER e._from == @u REMOVE e IN {edges}", {"u": f"{CollectionNames.USERS.value}/{key}"})


async def test_a_group_kept_for_the_trash_is_not_listed_and_does_not_open(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A group the source deleted, kept while its records are in the trash (``isDeletedAtSource``), is neither listed in the knowledge hub nor opened
    by the access check; a live group of the same connector is both."""
    _trash(monkeypatch, True)
    kept = await _synced(world, _table(world, "kept", "orders"))
    gone = await _synced(world, _table(world, "gone", "events"))
    kept_id, gone_id = kept.get("_key") or kept["id"], gone.get("_key") or gone["id"]
    key = await _viewer(world)
    try:
        assert await world.processor.on_record_group_deleted("gone", world.connector_id) is True
        assert (await world.group("gone") or {}).get("isDeletedAtSource") is True     # premise: kept for the trash

        g, org = world.graph, world.org_id
        checked = await g.check_access(key, org, node_ids=[kept_id, gone_id])
        assert set(checked.node_ids) == {kept_id}
        assert await g.get_knowledge_hub_node_access(gone_id, key, org, [MimeTypes.FOLDER.value]) is None
        assert await g.get_knowledge_hub_node_access(kept_id, key, org, [MimeTypes.FOLDER.value]) is not None

        acc = await g.get_knowledge_hub_access_v3(key, org)
        kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"], "user_key": key}
        for flatten in (False, True):
            page = await g.get_knowledge_hub_connector_page_v3(world.connector_id, org, limit=50, flatten=flatten, start_id=world.connector_id,
                                                               start_type="app", **kw)
            ids = {r["id"] for r in page["rows"]}
            assert kept_id in ids and gone_id not in ids, (flatten, ids)
    finally:
        await _drop_viewer(world, key)
