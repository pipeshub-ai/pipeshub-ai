"""Records in the trash, against a real Neo4j and a real ArangoDB.

Seeds one org with live records and records marked deleted (``isDeleted`` plus
the soft-delete fields), side by side in the same connector, parent, knowledge
base, md5 group and virtual record id, with the same permission edges. Then
calls the provider methods listed in ``tests/support/record_visibility_registry.py``
and checks each answer against its class there:

- ``PARAM`` methods return live records by default, only trashed ones with
  ``DELETED`` and both with ``ALL``;
- ``LIVE`` methods never return a trashed record, and still return the live one
  next to it (so a query that returns nothing cannot pass);
- ``ALL`` methods still find the trashed record.

Arango enforces the records schema strictly, so the Arango run also proves the
new fields are declared: an undeclared one would reject the seed.

Needs Docker services. A backend whose env var is set but cannot be reached
fails, naming it; one that is not configured skips, so the bare unit job can
collect this file:

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \
    pytest tests/integration/test_record_visibility_e2e.py -m integration

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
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
from app.connectors.core.registry.folder_scope import (
    FolderScope,
    remove_records_outside_scope,
)
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    ConfluenceDataCenterConnector,
)
from app.connectors.sources.github_teams.models import blob_external_id
from app.connectors.sources.github_teams.repos import ReposSync
from app.connectors.sources.nextcloud.connector import NextcloudConnector
from app.models.entities import FileRecord, RecordType
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import Mention, NamedEntity
from app.modules.named_entities.graph_writer import NamedEntityGraphWriter
from app.modules.named_entities.keys import named_entity_key
from app.modules.named_entities.resolution import ResolvedEntity
from app.modules.pipeline.models import Priority, StageJob, StageState
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.folded import RowFields
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    reference_still_stands,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.resource_governor.models import ParseTier
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support import it_backends
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "record_visibility_it"

logger = logging.getLogger("record-visibility-it")


@dataclass
class _World:
    graph: IGraphDBProvider
    org_id: str
    user_id: str
    user_key: str
    connector_id: str
    kb_id: str
    parent_ext: str
    md5_dup: str
    md5_queued_trash: str
    md5_queued_live: str
    shared_vrid: str
    record_group_id: str
    # name -> record id
    ids: dict[str, str] = field(default_factory=dict)
    vrids: dict[str, str] = field(default_factory=dict)

    def ext(self, name: str) -> str:
        return f"ext-{name}-{self.connector_id}"

    def url(self, name: str) -> str:
        return f"https://source.example/{self.connector_id}/{name}"


LIVE_CONNECTOR = ("live", "live_shared", "live_failed", "ref_trash_q", "ref_live_q", "queued_live")
TRASHED_CONNECTOR = ("trashed", "trashed_shared", "trashed_failed", "queued_trash")
KB_RECORDS = ("kb_live", "kb_trashed", "kb_folder", "kb_child_live", "kb_child_trashed")


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


async def _connect_neo4j(monkeypatch: pytest.MonkeyPatch) -> IGraphDBProvider:
    neo4j_uri = it_backends.endpoint("NEO4J_IT_URI")
    monkeypatch.setenv("NEO4J_URI", neo4j_uri)
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(logger, InMemoryConfigService())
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
    # Applies the strict collection schemas and the indexes, to existing collections too.
    await provider.ensure_schema()
    return provider


async def _remove(graph: IGraphDBProvider, world: _World) -> None:
    ids = [*world.ids.values(), world.user_key, world.connector_id, world.kb_id, world.record_group_id]
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id IN $ids DETACH DELETE n", parameters={"ids": ids}
        )
        return
    for collection in (
        CollectionNames.RECORDS.value,
        CollectionNames.RECORD_GROUPS.value,
        CollectionNames.FILES.value,
        CollectionNames.USERS.value,
        CollectionNames.APPS.value,
    ):
        await graph.http_client.execute_aql(
            f"FOR d IN {collection} FILTER d._key IN @ids REMOVE d IN {collection}", {"ids": ids}
        )
    for edges in (
        CollectionNames.PERMISSION.value,
        CollectionNames.BELONGS_TO.value,
        CollectionNames.IS_OF_TYPE.value,
        CollectionNames.INHERIT_PERMISSIONS.value,
        CollectionNames.USER_APP_RELATION.value,
        CollectionNames.NODE_RELATIONS.value,
        CollectionNames.RECORD_LINKS.value,
    ):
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
        w = _World(
            graph=graph,
            org_id=f"org-vis-{suffix}",
            user_id=f"user-vis-{suffix}",
            user_key=f"ukey-vis-{suffix}",
            connector_id=f"drive-vis-{suffix}",
            kb_id=f"kb-vis-{suffix}",
            parent_ext=f"folder-{suffix}",
            md5_dup=f"md5-dup-{suffix}",
            md5_queued_trash=f"md5-qt-{suffix}",
            md5_queued_live=f"md5-ql-{suffix}",
            shared_vrid=f"vrid-shared-{suffix}",
            record_group_id=f"rg-vis-{suffix}",
        )
        cleanup.push_async_callback(_remove, graph, w)
        await _seed(w)
        yield w


# ---------------------------------------------------------------------------
# Seeding, through the provider API so both backends get the same shapes
# ---------------------------------------------------------------------------


def _file(w: _World, name: str, *, trashed: bool, kb: bool = False, **overrides: object) -> FileRecord:
    now = get_epoch_timestamp_in_ms()
    fields: dict = {
        "id": w.ids[name],
        "org_id": w.org_id,
        "record_name": f"{name}.pdf",
        "record_type": RecordType.FILE,
        "external_record_id": w.ext(name),
        "version": 1,
        "origin": OriginTypes.UPLOAD if kb else OriginTypes.CONNECTOR,
        "connector_name": Connectors.KNOWLEDGE_BASE if kb else Connectors.GOOGLE_DRIVE,
        "connector_id": w.kb_id if kb else w.connector_id,
        "mime_type": "application/pdf",
        "weburl": w.url(name),
        "indexing_status": ProgressStatus.COMPLETED.value,
        "is_file": True,
        "extension": "pdf",
        "parent_external_record_id": None if kb else w.parent_ext,
        "md5_hash": w.md5_dup,
        "size_in_bytes": 1024,
    }
    if trashed:
        fields.update(
            is_deleted=True,
            deleted_at=now - 1000,
            deleted_by_user_id=w.user_key,
            delete_source=DeleteSource.USER,
            delete_batch_id=f"batch-{w.org_id}",
        )
    fields.update(overrides)
    return FileRecord(**fields)


async def _seed(w: _World) -> None:
    g = w.graph
    now = get_epoch_timestamp_in_ms()
    for name in (*LIVE_CONNECTOR, *TRASHED_CONNECTOR, *KB_RECORDS):
        w.ids[name] = f"{name}-{uuid.uuid4().hex[:12]}"
        w.vrids[name] = f"vrid-{w.ids[name]}"
    w.vrids["live_shared"] = w.vrids["trashed_shared"] = w.shared_vrid

    await g.batch_upsert_nodes(
        [{"id": w.user_key, "userId": w.user_id, "orgId": w.org_id, "email": f"{w.user_id}@example.com",
          "fullName": "Visibility Tester", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.USERS.value,
    )
    await g.batch_upsert_nodes(
        [
            {"id": w.connector_id, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace",
             "scope": "team", "isActive": True, "orgId": w.org_id,
             "createdAtTimestamp": now, "updatedAtTimestamp": now},
            {"id": w.kb_id, "name": "Collection", "type": "KB", "appGroup": "Local Storage",
             "scope": "personal", "isActive": True, "orgId": w.org_id,
             "createdAtTimestamp": now, "updatedAtTimestamp": now},
        ],
        collection=CollectionNames.APPS.value,
    )

    status = ProgressStatus
    records = [
        _file(w, "live", trashed=False),
        _file(w, "trashed", trashed=True),
        _file(w, "live_shared", trashed=False, md5_hash=None),
        _file(w, "trashed_shared", trashed=True, md5_hash=None),
        _file(w, "live_failed", trashed=False, indexing_status=status.FAILED.value, md5_hash=None),
        _file(w, "trashed_failed", trashed=True, indexing_status=status.FAILED.value, md5_hash=None),
        _file(w, "ref_trash_q", trashed=False, md5_hash=w.md5_queued_trash, parent_external_record_id=None),
        _file(w, "queued_trash", trashed=True, md5_hash=w.md5_queued_trash,
              indexing_status=status.QUEUED.value, parent_external_record_id=None),
        _file(w, "ref_live_q", trashed=False, md5_hash=w.md5_queued_live, parent_external_record_id=None),
        _file(w, "queued_live", trashed=False, md5_hash=w.md5_queued_live,
              indexing_status=status.QUEUED.value, parent_external_record_id=None),
        _file(w, "kb_live", trashed=False, kb=True, md5_hash=None),
        _file(w, "kb_trashed", trashed=True, kb=True, md5_hash=None),
        _file(w, "kb_folder", trashed=False, kb=True, md5_hash=None, is_file=False,
              mime_type="application/vnd.folder", extension=None),
        _file(w, "kb_child_live", trashed=False, kb=True, md5_hash=None),
        _file(w, "kb_child_trashed", trashed=True, kb=True, md5_hash=None),
    ]
    await g.batch_upsert_records(records)
    for name, vrid in w.vrids.items():
        await g.update_node(w.ids[name], CollectionNames.RECORDS.value, {"virtualRecordId": vrid})

    def edge(to_id: str, to_collection: str, **extra: object) -> dict:
        return {"from_id": w.user_key, "from_collection": CollectionNames.USERS.value,
                "to_id": to_id, "to_collection": to_collection,
                "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}

    await g.batch_create_edges(
        [edge(rid, CollectionNames.RECORDS.value, role="OWNER", type="USER") for rid in w.ids.values()]
        + [edge(w.kb_id, CollectionNames.APPS.value, role="OWNER", type="USER")],
        collection=CollectionNames.PERMISSION.value,
    )
    await g.batch_create_edges(
        [{"from_id": w.ids[n], "from_collection": CollectionNames.RECORDS.value,
          "to_id": w.kb_id, "to_collection": CollectionNames.APPS.value, "entityType": "KB",
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for n in KB_RECORDS],
        collection=CollectionNames.BELONGS_TO.value,
    )
    await g.batch_upsert_nodes(
        [{"id": w.record_group_id, "orgId": w.org_id, "groupName": "Shared drive", "externalGroupId": f"ext-{w.record_group_id}",
          "groupType": "DRIVE", "connectorName": Connectors.GOOGLE_DRIVE.value, "connectorId": w.connector_id,
          "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.RECORD_GROUPS.value,
    )
    await g.batch_create_edges(
        [{"from_id": w.ids[n], "from_collection": CollectionNames.RECORDS.value,
          "to_id": w.record_group_id, "to_collection": CollectionNames.RECORD_GROUPS.value,
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for n in ("live_shared", "trashed_shared")],
        collection=CollectionNames.BELONGS_TO.value,
    )

    def relation(parent: str, child: str, kind: str) -> dict:
        return {"from_id": w.ids[parent], "from_collection": CollectionNames.RECORDS.value,
                "to_id": w.ids[child], "to_collection": CollectionNames.RECORDS.value,
                "relationshipType": kind, "createdAtTimestamp": now, "updatedAtTimestamp": now}

    # Hierarchy and links are written through the one collection; the provider
    # stores a link apart from the hierarchy.
    await g.batch_create_edges(
        [relation("kb_folder", "kb_child_live", "PARENT_CHILD"),
         relation("kb_folder", "kb_child_trashed", "PARENT_CHILD"),
         relation("ref_trash_q", "live", "PARENT_CHILD"),
         relation("ref_trash_q", "trashed", "PARENT_CHILD"),
         relation("live_failed", "live_shared", "LINKED_TO"),
         relation("live_failed", "trashed_shared", "LINKED_TO")]
        # The root items of the collection hang off its App.
        + [{"from_id": w.kb_id, "from_collection": CollectionNames.APPS.value,
            "to_id": w.ids[n], "to_collection": CollectionNames.RECORDS.value,
            "relationshipType": "PARENT_CHILD", "createdAtTimestamp": now, "updatedAtTimestamp": now}
           for n in ("kb_live", "kb_trashed", "kb_folder")],
        collection=CollectionNames.NODE_RELATIONS.value,
    )

    await g.batch_create_edges(
        [{"from_id": w.ids[n], "from_collection": CollectionNames.RECORDS.value,
          "to_id": w.kb_id, "to_collection": CollectionNames.APPS.value,
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for n in KB_RECORDS],
        collection=CollectionNames.INHERIT_PERMISSIONS.value,
    )
    await g.batch_create_edges(
        [edge(app, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now)
         for app in (w.connector_id, w.kb_id)],
        collection=CollectionNames.USER_APP_RELATION.value,
    )

    stored = await g.get_document(w.ids["trashed"], CollectionNames.RECORDS.value)
    assert stored is not None and stored.get("isDeleted") is True, "the trashed seed did not store"
    assert stored.get("deleteSource") == "USER" and stored.get("deletedAtTimestamp"), stored


def _ids_anywhere(payload: object) -> set[str]:
    """Every "id"/"_key"/"recordId" value in a nested response, whatever its shape."""
    found: set[str] = set()
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key in ("id", "_key", "recordId"):
                if isinstance(item.get(key), str):
                    found.add(item[key])
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set)):
            stack.extend(item)
        elif hasattr(item, "id") and isinstance(item.id, str):
            found.add(item.id)
    return found


def _ids(records: list) -> set[str]:
    out = set()
    for r in records:
        out.add(r.id if hasattr(r, "id") else (r.get("_key") or r.get("id")))
    return out


# ---------------------------------------------------------------------------
# PARAM methods: the caller picks
# ---------------------------------------------------------------------------


async def _by_external_id(w: _World, visibility: RecordVisibility) -> set[str]:
    found = set()
    for name in ("live", "trashed"):
        record = await w.graph.get_record_by_external_id(w.connector_id, w.ext(name), visibility=visibility)
        if record is not None:
            found.add(record.id)
    return found


async def _by_connector_external_ids(w: _World, visibility: RecordVisibility) -> set[str]:
    found = await w.graph.get_records_by_connector_external_ids(
        w.connector_id, [w.ext("live"), w.ext("trashed"), w.ext("live")], visibility=visibility,
    )
    return {record.id for record in found.values()}


async def _by_status(w: _World, visibility: RecordVisibility) -> set[str]:
    return _ids(await w.graph.get_records_by_status(
        w.org_id, w.connector_id, [ProgressStatus.FAILED.value], visibility=visibility,
    ))


async def _by_parent(w: _World, visibility: RecordVisibility) -> set[str]:
    return _ids(await w.graph.get_records_by_parent(w.connector_id, w.parent_ext, visibility=visibility))


async def _by_record_ids(w: _World, visibility: RecordVisibility) -> set[str]:
    return _ids(await w.graph.get_records_by_record_ids(
        [w.ids["live"], w.ids["trashed"]], w.org_id, visibility=visibility,
    ))


async def _by_virtual_record_id(w: _World, visibility: RecordVisibility) -> set[str]:
    return set(await w.graph.get_records_by_virtual_record_id(
        w.shared_vrid, raise_on_error=True, visibility=visibility,
    ))


async def _vrids_in_use(w: _World, visibility: RecordVisibility) -> set[str]:
    names = ("live", "trashed", "live_failed", "trashed_failed")
    by_vrid = {w.vrids[n]: w.ids[n] for n in names}
    got = await w.graph.get_virtual_record_ids_in_use([*by_vrid, "no-such-vrid"], visibility=visibility)
    return {by_vrid[vrid] for vrid in got}


# method -> (probe, live names, trashed names) for the same seed
async def _by_revision(w: _World, visibility: RecordVisibility) -> set[str]:
    found = set()
    for name in ("live", "trashed"):
        await w.graph.update_node(w.ids[name], CollectionNames.RECORDS.value, {"externalRevisionId": f"rev-{name}"})
        record = await w.graph.get_record_by_external_revision_id(
            w.connector_id, f"rev-{name}", visibility=visibility
        )
        if record is not None:
            found.add(record.id)
    return found


PARAM_PROBES = {
    "get_record_by_external_id": (_by_external_id, {"live"}, {"trashed"}),
    "get_records_by_connector_external_ids": (_by_connector_external_ids, {"live"}, {"trashed"}),
    "get_records_by_status": (_by_status, {"live_failed"}, {"trashed_failed"}),
    "get_records_by_parent": (
        _by_parent,
        {"live", "live_shared", "live_failed"},
        {"trashed", "trashed_shared", "trashed_failed"},
    ),
    "get_records_by_record_ids": (_by_record_ids, {"live"}, {"trashed"}),
    "get_records_by_virtual_record_id": (_by_virtual_record_id, {"live_shared"}, {"trashed_shared"}),
    "get_virtual_record_ids_in_use": (
        _vrids_in_use, {"live", "live_failed"}, {"trashed", "trashed_failed"},
    ),
    "get_record_by_external_revision_id": (_by_revision, {"live"}, {"trashed"}),
}


# LIVE registry methods this file calls against the real graphs, by the test that does.
# tests/unit/services/graph_db/test_record_visibility_registry.py requires every one.
EXERCISED_HERE: dict[str, str] = {
    "get_stage_states_with_records": "test_records_selected_by_their_stage_state",
    "get_record_content_revs": "test_record_content_revisions",
    "check_access": "test_access_check",
    "check_record_access_with_details": "test_access_check",
    "get_accessible_virtual_record_ids": "test_public_search_permission_map",
    "get_accessible_virtual_record_copies": "test_public_search_permission_map",
    "record_filter_readable": "test_public_search_permission_map",
    "filter_accessible_virtual_record_ids": "test_search_permission_checks",
    "filter_accessible_record_ids": "test_search_permission_checks",
    "get_records_by_record_group": "test_reindex_walks",
    "get_records_by_parent_record": "test_reindex_walks",
    "sample_record_ids_in_group": "test_reindex_walks",
    "get_records_owned_by": "test_an_owners_records",
    "get_linked_records": "test_linked_records",
    "get_kb_children": "test_kb_listings",
    "get_folder_children": "test_kb_listings",
    "get_connector_stats": "test_connector_stats",
    "find_duplicate_records": "test_duplicates",
    "find_next_queued_duplicate": "test_next_queued_duplicate",
    "update_queued_duplicates_status": "test_queued_duplicate_status_is_not_copied_onto_the_trash",
    "get_failed_records_by_org": "test_failed_records",
    "count_connector_records_by_status": "test_failed_records",
    "get_records_with_refresh_intent": "test_records_with_a_refresh_request",
    "get_record_by_weburl": "test_weburl_lookup",
    "get_records_by_weburls": "test_weburl_lookup",
    "get_records_linking_to_weburls": "test_records_linking_to_an_address",
    "get_issue_sites": "test_issue_sites",
    "get_address_links_batch": "test_address_links",
    "get_entity_candidate_records": "test_entity_candidate_records",
    "get_records_pending_duplicate_reconcile": "test_duplicate_reconcile_sweep",
    "get_permitted_entity_records": "test_permitted_entity_records",
    "get_record_ids_matching": "test_record_ids_matching",
    "record_filter_page": "test_record_filter_page",
    "get_record_query_candidates": "test_record_query_candidates",
    "get_record_query_rows": "test_record_query_rows",
    "count_record_query_rows": "test_record_query_rows",
    "get_recent_record_keys": "test_recent_record_keys",
    "page_record_ids_by_type": "test_record_ids_by_type",
    "get_records_for_named_entities": "test_named_entity_records",
    "get_knowledge_hub_connector_page_v3": "test_knowledge_hub_listing",
    "get_record_by_id": "test_point_reads_return_the_trash_with_its_state",
    "get_file_record_by_id": "test_point_reads_return_the_trash_with_its_state",
    "filter_nodes_with_permission_role": "test_location_trail_stops_at_a_trashed_folder",
    "get_organization_record_reach": "test_organization_record_reach",
    "get_records_updated_since": "test_records_selected_for_property_projection",
    "get_records_needing_projection": "test_records_selected_for_property_projection",
    "get_slack_message_records_in_span": "test_slack_message_records_in_span",
}


@pytest.mark.parametrize("method", sorted(PARAM_PROBES))
async def test_param_methods(world: _World, method: str) -> None:
    probe, live, trashed = PARAM_PROBES[method]
    live_ids = {world.ids[n] for n in live}
    trashed_ids = {world.ids[n] for n in trashed}

    assert await probe(world, RecordVisibility.LIVE) == live_ids
    assert await probe(world, RecordVisibility.DELETED) == trashed_ids
    assert await probe(world, RecordVisibility.ALL) == live_ids | trashed_ids


async def test_default_visibility_is_live(world: _World) -> None:
    g = world.graph
    assert await g.get_record_by_external_id(world.connector_id, world.ext("trashed")) is None
    assert (await g.get_record_by_external_id(world.connector_id, world.ext("live"))).id == world.ids["live"]
    assert _ids(await g.get_records_by_parent(world.connector_id, world.parent_ext)) == {
        world.ids[n] for n in ("live", "live_shared", "live_failed")
    }


# ---------------------------------------------------------------------------
# LIVE methods: the gates
# ---------------------------------------------------------------------------


async def test_search_permission_map_for_a_connector(world: _World) -> None:
    got = await world.graph._get_virtual_ids_for_connector(
        world.user_id, world.org_id, world.connector_id, raise_on_error=True
    )
    trashed_only = {world.vrids[n] for n in ("trashed", "trashed_failed", "queued_trash")}
    assert got.get(world.vrids["live"]) == world.ids["live"]
    assert not trashed_only & got.keys()
    # A VRID shared with a trashed record must resolve to the live one.
    assert got.get(world.shared_vrid) == world.ids["live_shared"]


async def test_search_permission_map_for_a_kb(world: _World) -> None:
    got = await world.graph._get_kb_virtual_ids(
        world.user_id, world.org_id, [world.kb_id], raise_on_error=True
    )
    assert got == {world.vrids[n]: world.ids[n] for n in ("kb_live", "kb_folder", "kb_child_live")}


async def test_access_check(world: _World) -> None:
    g = world.graph
    assert await g.check_record_access_with_details(world.user_id, world.org_id, world.ids["kb_live"]) is not None
    assert await g.check_record_access_with_details(world.user_id, world.org_id, world.ids["kb_trashed"]) is None
    asked = [world.ids[n] for n in ("kb_live", "kb_trashed", "kb_child_live", "kb_child_trashed")]
    assert (await g.check_access(world.user_key, world.org_id, node_ids=asked)).node_ids == {
        world.ids["kb_live"], world.ids["kb_child_live"],
    }


async def test_location_trail_stops_at_a_trashed_folder(world: _World) -> None:
    """A live file can sit under a trashed folder: deleting a folder alone leaves its children live.

    The parent walk returns the folder with its name, so the ancestor check is
    what keeps the name out of the hit's Location.
    """
    from app.agents.actions.knowledge_graph.location import resolve_ancestor_locations

    g = world.graph
    now = get_epoch_timestamp_in_ms()
    await g.batch_create_edges(
        [{"from_id": world.ids["trashed_failed"], "from_collection": CollectionNames.RECORDS.value,
          "to_id": world.ids["live_failed"], "to_collection": CollectionNames.RECORDS.value,
          "relationshipType": "PARENT_CHILD", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.NODE_RELATIONS.value,
    )
    adjacency = await g.get_record_parent_adjacency([world.ids["live_failed"]], world.org_id)
    assert adjacency["nodes"][world.ids["trashed_failed"]]["name"] == "trashed_failed.pdf"

    accessible = await g.filter_nodes_with_permission_role(
        [{"id": world.ids[n], "type": "record"} for n in ("ref_trash_q", "trashed_failed")],
        world.user_key, world.org_id,
    )
    assert accessible == {world.ids["ref_trash_q"]}

    locations = await resolve_ancestor_locations(
        [world.ids["live"], world.ids["live_failed"]],
        graph_provider=g, org_id=world.org_id, user_key=world.user_key,
    )
    assert f"ref_trash_q.pdf (Record ID: {world.ids['ref_trash_q']})" in locations[world.ids["live"]]
    said = repr(locations)
    assert "trashed_failed" not in said
    assert world.ids["trashed_failed"] not in said


async def test_duplicates(world: _World) -> None:
    got = await world.graph.find_duplicate_records("probe-key", world.md5_dup, world.org_id)
    assert _ids(got) == {world.ids["live"]}


async def test_next_queued_duplicate(world: _World) -> None:
    g = world.graph
    assert await g.find_next_queued_duplicate(world.ids["ref_trash_q"], raise_on_error=True) is None
    live = await g.find_next_queued_duplicate(world.ids["ref_live_q"], raise_on_error=True)
    assert live is not None and (live.get("_key") or live.get("id")) == world.ids["queued_live"]


async def test_queued_duplicate_status_is_not_copied_onto_the_trash(world: _World) -> None:
    g = world.graph
    ref = await g.get_document(world.ids["ref_trash_q"], CollectionNames.RECORDS.value)
    vrid = ref.get("virtualRecordId")
    # The reference passes its own checks, so only the trash keeps the copy waiting.
    assert reference_still_stands(ref, "COMPLETED", vrid, world.md5_queued_trash)
    assert await g.update_queued_duplicates_status(world.ids["ref_trash_q"], "COMPLETED", vrid, run_md5=world.md5_queued_trash) == 0
    stored = await g.get_document(world.ids["queued_trash"], CollectionNames.RECORDS.value)
    assert stored["indexingStatus"] == ProgressStatus.QUEUED.value



async def test_records_selected_by_their_stage_state(world: _World) -> None:
    """A stage retry by stage state takes the live record on its current revision only, never
    a trashed one or one the indexer is working on; states page by key."""
    g = world.graph
    states = {"live_failed": "rev-1", "trashed_failed": "rev-1", "live": "rev-old", "live_shared": "rev-1"}
    for name in states:
        await g.update_node(world.ids[name], CollectionNames.RECORDS.value, {"contentRev": "rev-1"})
    await g.update_node(
        world.ids["live_shared"], CollectionNames.RECORDS.value, {"indexingStatus": ProgressStatus.IN_PROGRESS.value}
    )
    vrids = sorted({world.vrids[name] for name in states})
    try:
        for name, rev in states.items():
            job = StageJob(
                stage="entities", stage_version=1, org_id=world.org_id, virtual_record_id=world.vrids[name],
                rev=rev, record_ids=(world.ids[name],), connector_id=world.connector_id, tier=ParseTier.LIGHT,
                priority=Priority.BULK, trigger="embed", text_digest="t", blocks_digest="b", text_chars=1,
                has_tables=False, has_images=False,
            )
            document = StageState.from_job(job, ProgressStatus.FAILED, 1).model_dump(mode="json", by_alias=True)
            document["id"] = document.pop("key")
            assert await g.stage_state_create(document)

        def page(**kwargs: object) -> object:
            return g.get_stage_states_with_records(
                world.org_id, world.connector_id, "entities", ProgressStatus.FAILED.value,
                exclude_indexing_statuses=[ProgressStatus.IN_PROGRESS.value], **kwargs,
            )

        got = await page(limit=50)
        # Keys come back in the engine's own string order (ArangoDB collates), which is what
        # the cursor is compared in, so paging is checked against the engine, not Python's sort.
        selected = {record for _, records in got for record in records}
        assert selected == {world.ids["live_failed"]}

        assert len(got) == 4
        first, rest = await page(limit=1), await page(limit=50, after_key=got[0][0])
        assert first == got[:1] and rest == got[1:]
        second = await page(limit=2, after_key=got[0][0])
        assert second == got[1:3]
        assert await g.get_stage_states_with_records(
            world.org_id, world.connector_id, "classify", ProgressStatus.FAILED.value, limit=50
        ) == []
    finally:
        await g.stage_states_delete_for_virtual_records(vrids)

async def test_record_content_revisions(world: _World) -> None:
    """A classify retry re-checks its selection while it reads each record's revision: a record
    trashed, being indexed or no longer failed since is left out; one with no revision has None."""
    g = world.graph
    fields = {
        "live": {"extractionStatus": "FAILED", "contentRev": "rev-7"},
        "live_failed": {"extractionStatus": "FAILED", "contentRev": None},
        "trashed_failed": {"extractionStatus": "FAILED", "contentRev": "rev-1"},
        "live_shared": {"extractionStatus": "FAILED", "contentRev": "rev-1", "indexingStatus": "IN_PROGRESS"},
        "queued_live": {"extractionStatus": "COMPLETED", "contentRev": "rev-1"},
    }
    for name, values in fields.items():
        await g.update_node(world.ids[name], CollectionNames.RECORDS.value, values)

    got = await g.get_record_content_revs(
        [*(world.ids[name] for name in fields), world.ids["live"], "no-such-id"],
        status_field="extractionStatus", statuses=["FAILED"], exclude_indexing_statuses=["IN_PROGRESS"],
    )

    assert got == {world.ids["live"]: "rev-7", world.ids["live_failed"]: None}
    assert await g.get_record_content_revs([], status_field="extractionStatus", statuses=["FAILED"]) == {}


async def test_failed_records(world: _World) -> None:
    g = world.graph
    assert _ids(await g.get_failed_records_by_org(world.org_id, world.connector_id)) == {world.ids["live_failed"]}
    # The progress count leaves the trashed failure out, as the listing does.
    counts = await g.count_connector_records_by_status(world.connector_id, [ProgressStatus.FAILED.value])
    assert counts == {ProgressStatus.FAILED.value: 1}


async def test_records_with_a_refresh_request(world: _World) -> None:
    """The intent sweep's read: a live record that holds a Force reindex request is listed, a trashed one is not."""
    g = world.graph
    fields = {"refreshIntentId": "i-visibility", "refreshIntentAtMs": 1}
    assert await g.update_record_fields_for_ids([world.ids["live"], world.ids["trashed"]], fields) == 2
    listed = await g.get_records_with_refresh_intent(world.org_id, limit=500)
    assert {d.get("_key") or d.get("id") for d in listed} >= {world.ids["live"]}
    assert world.ids["trashed"] not in {d.get("_key") or d.get("id") for d in listed}


async def test_weburl_lookup(world: _World) -> None:
    g = world.graph
    assert (await g.get_record_by_weburl(world.url("live"), world.org_id)).id == world.ids["live"]
    assert await g.get_record_by_weburl(world.url("trashed"), world.org_id) is None
    rows = await g.get_records_by_weburls([world.url("live"), world.url("trashed")], world.org_id)
    assert {row["id"] for row in rows} == {world.ids["live"]}


async def test_records_linking_to_an_address(world: _World) -> None:
    """A link record under a live record finds it; a trashed holder or a trashed
    link record does not."""
    g = world.graph
    address = world.url("linked")
    links = {}
    for holder, link_trashed in (("live", False), ("trashed", False), ("live_failed", True)):
        link_id = f"link-{holder}-{uuid.uuid4().hex[:8]}"
        world.ids[f"link_{holder}"] = link_id
        node = _file(world, "live", trashed=False).to_arango_base_record()
        node.update(
            id=link_id, _key=link_id, recordType=RecordType.LINK.value, webUrl=address,
            externalRecordId=f"ext-{link_id}", isDeleted=link_trashed,
        )
        links[holder] = link_id
        await g.batch_upsert_nodes([node], CollectionNames.RECORDS.value)
    await g.batch_upsert_node_relations([
        {"_from": f"{CollectionNames.RECORDS.value}/{world.ids[holder]}",
         "_to": f"{CollectionNames.RECORDS.value}/{link_id}",
         "relationshipType": "PARENT_CHILD", "constraintName": ""}
        for holder, link_id in links.items()
    ])

    holders = await g.get_records_linking_to_weburls(
        [address], world.org_id, [Connectors.GOOGLE_DRIVE.value]
    )

    assert holders == [world.ids["live"]]


async def test_issue_sites(world: _World) -> None:
    """A live ticket's site is read; a trashed ticket's is not."""
    g = world.graph
    for name, trashed, site in (("live", False, "https://live.example"), ("trashed", True, "https://gone.example")):
        ticket_id = f"ticket-{name}-{uuid.uuid4().hex[:8]}"
        world.ids[f"ticket_{name}"] = ticket_id
        node = _file(world, "live", trashed=False).to_arango_base_record()
        node.update(
            id=ticket_id, _key=ticket_id, recordType=RecordType.TICKET.value,
            connectorName=Connectors.JIRA.value, webUrl=f"{site}/browse/PA-1",
            externalRecordId=f"ext-{ticket_id}", isDeleted=trashed,
        )
        await g.batch_upsert_nodes([node], CollectionNames.RECORDS.value)

    assert await g.get_issue_sites(world.org_id, [Connectors.JIRA.value]) == ["https://live.example"]


async def test_slack_message_records_in_span(world: _World) -> None:
    """The Slack reconcile deletes what this lists, so a trashed message is never listed."""
    g = world.graph
    group = f"C-{world.connector_id}"
    for name, trashed in (("live", False), ("trashed", True)):
        message_id = f"message-{name}-{uuid.uuid4().hex[:8]}"
        world.ids[f"message_{name}"] = message_id
        node = _file(world, "live", trashed=False).to_arango_base_record()
        node.update(
            id=message_id, _key=message_id, recordType=RecordType.MESSAGE.value,
            connectorName=Connectors.SLACK_WORKSPACE.value, externalGroupId=group,
            externalRecordId=f"ext-{message_id}", sourceCreatedAtTimestamp=1_000,
            sourceLastModifiedTimestamp=2_000, isDeleted=trashed,
        )
        await g.batch_upsert_nodes([node], CollectionNames.RECORDS.value)

    got = await g.get_slack_message_records_in_span(world.connector_id, group, 0, 3_000)

    assert [r.id for r in got] == [world.ids["message_live"]]


async def test_entity_candidate_records(world: _World) -> None:
    refs = [
        {"id": world.ids[name], "type": "record", "connectorIds": [world.connector_id]}
        for name in ("live", "trashed")
    ]
    got = await world.graph.get_entity_candidate_records(refs, world.org_id)
    assert [row["_key"] for row in got[("record", world.ids["live"])]] == [world.ids["live"]]
    assert got[("record", world.ids["trashed"])] == []


async def test_record_ids_matching(world: _World) -> None:
    got = await world.graph.get_record_ids_matching([world.ids["live"], world.ids["trashed"]], world.org_id)
    assert got == frozenset({world.ids["live"]})


async def test_record_filter_page(world: _World) -> None:
    """The record-filter engine's driver pages: a trashed record the person authored is never a candidate."""
    from app.services.graph_db.common.record_filter_spec import PeopleSpec

    now = get_epoch_timestamp_in_ms()
    authored = ("live", "trashed", "kb_live", "kb_trashed")
    await world.graph.batch_create_edges(
        [{"from_id": world.ids[n], "from_collection": CollectionNames.RECORDS.value,
          "to_id": world.user_key, "to_collection": CollectionNames.USERS.value, "edgeType": "AUTHORED_BY",
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for n in authored],
        collection=CollectionNames.ENTITY_RELATIONS.value,
    )
    spec = PeopleSpec(user_ids=(world.user_key,), person_ids=(), out_types=("AUTHORED_BY",), in_types=())
    got: set[str] = set()
    after: object = None
    for _ in range(10):
        rows, after = await world.graph.record_filter_page(
            world.org_id, spec, connector_ids=[world.connector_id, world.kb_id], after=after, limit=1,
        )
        got |= {rid for rid, _vrid in rows}
        if after is None:
            break
    assert after is None
    assert got & {world.ids[n] for n in authored} == {world.ids["live"], world.ids["kb_live"]}


async def test_record_ids_by_type(world: _World) -> None:
    got = await world.graph.page_record_ids_by_type(world.org_id, [RecordType.FILE.value], limit=1000)
    assert set(got) & {world.ids["live"], world.ids["trashed"]} == {world.ids["live"]}


async def test_permitted_entity_records(world: _World) -> None:
    refs = [
        {"id": world.ids[name], "type": "record", "connectorIds": [world.connector_id]}
        for name in ("live", "trashed")
    ]
    got = await world.graph.get_permitted_entity_records(
        refs, world.org_id, world.user_key, app_level_connector_ids=[world.connector_id],
    )
    assert [row["_key"] for row in got[("record", world.ids["live"])]] == [world.ids["live"]]
    assert list(got[("record", world.ids["trashed"])]) == []


async def test_record_query_candidates(world: _World) -> None:
    got = await world.graph.get_record_query_candidates(
        world.org_id, connector_ids=[world.connector_id], pushdown={},
    )
    assert {key.id for key in got.keys} & {world.ids["live"], world.ids["trashed"]} == {world.ids["live"]}


async def test_record_query_rows(world: _World) -> None:
    rows = await world.graph.get_record_query_rows(
        world.org_id, admitted=AdmittedIds.for_system_job(world.org_id, [world.ids["live"], world.ids["trashed"]]), pushdown=Pushdown(),
    )
    assert [row["_key"] for row in rows] == [world.ids["live"]]
    found = await world.graph.count_record_query_rows(
        world.org_id, admitted=AdmittedIds.for_system_job(world.org_id, [world.ids["live"], world.ids["trashed"]]), pushdown=Pushdown(),
        fields=RowFields((("recordType", "recordType"),)),
    )
    assert [n for _, n in found] == [1]


async def test_named_entity_records(world: _World) -> None:
    g = world.graph
    entity = NamedEntity(
        kind=EntityKind.ORGANIZATION, display_name="Globex", norm_key="globex",
        mentions=[Mention(block_index=0, char_start=0, char_end=6, surface="Globex", extractor="agent")],
    )
    key = named_entity_key(world.org_id, entity.kind.value, entity.norm_key)
    writer = NamedEntityGraphWriter(g, GraphDataStore(logger, g), logger)
    try:
        for name in ("live", "trashed"):
            await writer.write(
                world.org_id, world.ids[name], [ResolvedEntity(entity=entity, graph_key=key)],
            )
        got = await g.get_records_for_named_entities(world.org_id, entity_ids=[key])
        assert {hit["recordId"] for hit in got["hits"]} == {world.ids["live"]}
        # The trash stays reachable from the record itself: it is graph structure, not a listing.
        assert [row["name"] for row in await g.get_named_entities_for_record(world.ids["trashed"])] == ["Globex"]
    finally:
        for name in ("live", "trashed"):
            await writer.clear_for_record(world.ids[name])
        await g.delete_orphan_named_entities(world.org_id)


@pytest.mark.parametrize("grant", ["app", "role"])
async def test_permitted_entity_records_of_a_group(world: _World, grant: str) -> None:
    """The group-entity walk, on app access and on a permission role, lists only the live member."""
    refs = [{"id": world.record_group_id, "type": "record_group", "connectorIds": [world.connector_id]}]
    got = await world.graph.get_permitted_entity_records(
        refs, world.org_id, world.user_key,
        app_level_connector_ids=[world.connector_id] if grant == "app" else [],
    )
    rows = got[("record_group", world.record_group_id)]
    assert [row["_key"] for row in rows] == [world.ids["live_shared"]]


async def test_duplicate_reconcile_sweep(world: _World) -> None:
    for name in ("live", "trashed"):
        await world.graph.update_node(world.ids[name], CollectionNames.RECORDS.value, {
            "duplicateReconcilePending": True, "duplicateReconcileDueAt": 0,
        })
    got = await world.graph.get_records_pending_duplicate_reconcile(due_before_ms=1, limit=1000)
    mine = {row["_key"] for row in got} & {world.ids["live"], world.ids["trashed"]}
    assert mine == {world.ids["live"]}


async def test_vector_delete_authority(world: _World) -> None:
    got = await world.graph.get_records_by_virtual_record_id(world.shared_vrid, raise_on_error=True)
    assert set(got) == {world.ids["live_shared"]}


async def test_holders_of_shared_content_include_the_trash(world: _World) -> None:
    """A deleted connector's shared copy goes to a holder; a trashed one still needs it."""
    g = world.graph
    got = await g.get_virtual_record_holders([world.shared_vrid, "no-such-vrid"], world.org_id)
    assert set(got) == {world.shared_vrid}, got
    holders = {h["id"]: h["isDeleted"] for h in got[world.shared_vrid]}
    assert holders == {world.ids["live_shared"]: False, world.ids["trashed_shared"]: True}, holders
    assert await g.get_virtual_record_holders([world.shared_vrid], "another-org") == {}


async def test_knowledge_hub_listing(world: _World) -> None:
    """Browsing the collection, and its flatten: the search of the hub and the All Records list."""
    g = world.graph
    access = await g.get_knowledge_hub_access_v3(world.user_key, world.org_id)

    async def page(app_id: str, *, flatten: bool) -> dict:
        return await g.get_knowledge_hub_connector_page_v3(
            app_id, world.org_id, access["grantee_ids"], access["gated_app_ids"],
            grants_by_connector=access["by_connector"], limit=100, flatten=flatten,
        )

    browse = await page(world.kb_id, flatten=False)
    assert {row["id"] for row in browse["rows"]} == {world.ids["kb_live"], world.ids["kb_folder"]}, browse
    assert browse["total"] == 2, browse

    flat = await page(world.kb_id, flatten=True)
    ids = {row["id"] for row in flat["rows"]}
    assert {world.ids[n] for n in ("kb_live", "kb_folder", "kb_child_live")} <= ids, flat
    assert not {world.ids["kb_trashed"], world.ids["kb_child_trashed"]} & ids

    connector = {row["id"] for row in (await page(world.connector_id, flatten=True))["rows"]}
    assert world.ids["live"] in connector, connector
    assert not {world.ids[n] for n in TRASHED_CONNECTOR} & connector


async def test_public_search_permission_map(world: _World) -> None:
    got = await world.graph.get_accessible_virtual_record_ids(world.user_id, world.org_id, raise_on_error=True)
    assert got.get(world.vrids["live"]) == world.ids["live"]
    assert got.get(world.vrids["kb_live"]) == world.ids["kb_live"]
    assert got.get(world.shared_vrid) == world.ids["live_shared"]
    trashed_only = {world.vrids[n] for n in ("trashed", "trashed_failed", "kb_trashed", "kb_child_trashed")}
    assert not trashed_only & got.keys()
    copies = await world.graph.get_accessible_virtual_record_copies(world.user_id, world.org_id)
    assert copies.keys() == got.keys()
    assert world.ids["live_shared"] in copies[world.shared_vrid]
    trashed_ids = {world.ids[n] for n in (*TRASHED_CONNECTOR, "kb_trashed", "kb_child_trashed")}
    assert not trashed_ids & {r for ids in copies.values() for r in ids}, copies
    # The record-filter engine's bounded readable walk: the same vrids, so no trashed-only one.
    readable, complete = await world.graph.record_filter_readable(
        world.user_id, world.org_id, connector_ids=[world.connector_id, world.kb_id], filters={}, time_range=None,
        ceiling=1000,
    )
    assert complete and set(readable) == set(got), readable


async def test_search_permission_checks(world: _World) -> None:
    g = world.graph
    vrids = [world.vrids[n] for n in ("live", "trashed", "kb_live", "kb_trashed")]
    got = await g.filter_accessible_virtual_record_ids(vrids, world.user_id, world.org_id)
    assert set(got) == {world.vrids["live"], world.vrids["kb_live"]}, got
    ids = [world.ids[n] for n in ("live", "trashed", "kb_live", "kb_trashed")]
    assert await g.filter_accessible_record_ids(ids, world.user_id, world.org_id) == {
        world.ids["live"], world.ids["kb_live"],
    }


async def test_reindex_walks(world: _World) -> None:
    g = world.graph
    in_group = await g.get_records_by_record_group(world.record_group_id, world.connector_id, world.org_id, 0)
    assert _ids(in_group) == {world.ids["live_shared"]}
    kind = in_group[0].record_type.value
    assert await g.sample_record_ids_in_group(world.record_group_id, world.connector_id, world.org_id, kind, 5) == [world.ids["live_shared"]]
    under = _ids(await g.get_records_by_parent_record(world.ids["ref_trash_q"], world.connector_id, world.org_id, 1))
    assert world.ids["live"] in under and world.ids["trashed"] not in under


async def test_an_owners_records(world: _World) -> None:
    """Found by the stored owner and by the record group, as the restore after an owner returns reads them."""
    g = world.graph
    await g.batch_create_entity_relations([
        {"_from": f"{CollectionNames.RECORDS.value}/{world.ids[name]}", "_to": f"{CollectionNames.USERS.value}/{world.user_key}",
         "edgeType": "OWNED_BY", "origin": "INFERRED", "source": world.connector_id, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
        for name in ("live", "trashed")
    ])
    by_owner = await g.get_records_owned_by(world.connector_id, [world.user_key])
    assert [row["externalRecordId"] for row in by_owner] == [world.ext("live")]
    by_group = await g.get_records_owned_by(world.connector_id, [], [f"ext-{world.record_group_id}"])
    assert [row["externalRecordId"] for row in by_group] == [world.ext("live_shared")]


async def test_linked_records(world: _World) -> None:
    got = _ids_anywhere(await world.graph.get_linked_records(
        world.ids["live_failed"], world.org_id, world.user_key, ["LINKED_TO"],
    ))
    assert world.ids["live_shared"] in got and world.ids["trashed_shared"] not in got


async def test_organization_record_reach(world: _World) -> None:
    orgs = CollectionNames.ORGS.value
    key = f"named-{world.connector_id}"
    await world.graph.create_organization_if_absent(world.org_id, {"id": key, "name": "Named", "normalizedName": "named"})
    try:
        await world.graph.batch_create_entity_relations([
            {"_from": f"{CollectionNames.RECORDS.value}/{world.ids[name]}", "_to": f"{orgs}/{key}",
             "edgeType": "MENTIONS", "origin": "EXTRACTED", "createdAtTimestamp": 1}
            for name in ("live", "trashed")
        ])
        reach = await world.graph.get_organization_record_reach(world.org_id, [key])
        assert reach[key]["records"] == 1
    finally:
        await world.graph.delete_nodes_and_edges([key], orgs)


async def test_records_selected_for_property_projection(world: _World) -> None:
    g, records = world.graph, CollectionNames.RECORDS.value
    for name in ("live", "trashed"):
        await g.update_node(world.ids[name], records, {"updatedAtTimestamp": 5_000, "sourceLastModifiedTimestamp": None})
    seek = await g.get_records_updated_since(
        world.connector_id, world.org_id, since=0, after_id="", props_hash="h", props_gen=1, limit=100,
    )
    walk = await g.get_records_needing_projection(
        world.connector_id, world.org_id, after_key=None, props_hash="h", props_gen=1, limit=100,
    )
    for got in (seek, walk):
        keys = {row.get("_key") or row.get("id") for row in got}
        assert world.ids["live"] in keys and world.ids["trashed"] not in keys


async def test_kb_listings(world: _World) -> None:
    g = world.graph
    root = _ids_anywhere(await g.get_kb_children(world.kb_id, 0, 100))
    assert world.ids["kb_live"] in root and world.ids["kb_trashed"] not in root

    folder = _ids_anywhere(await g.get_folder_children(world.kb_id, world.ids["kb_folder"], 0, 100))
    assert world.ids["kb_child_live"] in folder and world.ids["kb_child_trashed"] not in folder


async def test_connector_stats(world: _World) -> None:
    """KB stats count the collection's files; the folder is left out by design."""
    stats = await world.graph.get_connector_stats(world.org_id, world.kb_id)
    assert stats["success"] is True, stats
    assert stats["data"]["stats"]["total"] == 2, stats



async def test_connector_stats_count_the_entities_stage_on_the_current_revision(world: _World) -> None:
    """Named entities have no record field; the stats read their stage state on the record's revision."""
    g = world.graph
    states = {"kb_live": ("rev-1", ProgressStatus.FAILED), "kb_child_live": ("rev-old", ProgressStatus.COMPLETED)}
    for name in states:
        await g.update_node(world.ids[name], CollectionNames.RECORDS.value, {"contentRev": "rev-1"})
    try:
        for name, (rev, status) in states.items():
            job = StageJob(
                stage="entities", stage_version=1, org_id=world.org_id, virtual_record_id=world.vrids[name],
                rev=rev, record_ids=(world.ids[name],), connector_id=world.kb_id, tier=ParseTier.LIGHT,
                priority=Priority.BULK, trigger="embed", text_digest="t", blocks_digest="b", text_chars=1,
                has_tables=False, has_images=False,
            )
            document = StageState.from_job(job, status, 1).model_dump(mode="json", by_alias=True)
            document["id"] = document.pop("key")
            assert await g.stage_state_create(document)

        stats = await g.get_connector_stats(world.org_id, world.kb_id)
        assert stats["success"] is True, stats
        entities = stats["data"]["stats"]["entitiesStatus"]
        assert entities[ProgressStatus.FAILED.value] == 1, entities
        assert sum(entities.values()) == 1, entities
        assert stats["data"]["stats"]["total"] == 2, stats

        without = await g.get_connector_stats(world.org_id, world.kb_id, include_entities=False)
        assert without["success"] is True, without
        for kept in ("total", "indexingStatus", "extractionStatus"):
            assert without["data"]["stats"][kept] == stats["data"]["stats"][kept], (kept, without)
    finally:
        await g.stage_states_delete_for_virtual_records([world.vrids[name] for name in states])

# ---------------------------------------------------------------------------
# ALL methods: still find the trashed record
# ---------------------------------------------------------------------------


async def test_point_reads_return_the_trash_with_its_state(world: _World) -> None:
    g = world.graph
    record = await g.get_record_by_id(world.ids["trashed"])
    assert record is not None and record.is_deleted is True
    assert record.delete_source is DeleteSource.USER
    file_record = await g.get_file_record_by_id(world.ids["trashed"])
    assert file_record is not None and file_record.is_deleted is True


async def test_connector_delete_collects_the_trash(world: _World) -> None:
    got = await world.graph.collect_connector_entities(world.connector_id)
    keys = set(got["record_keys"])
    assert world.ids["trashed"] in keys and world.ids["live"] in keys


def _processor(world: _World) -> DataSourceEntitiesProcessor:
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, world.graph), InMemoryConfigService())
    processor.org_id = world.org_id
    processor.messaging_producer = AsyncMock()
    return processor


@pytest.mark.usefixtures("hard_delete_by_default")
async def test_with_the_trash_off_a_full_listing_deletes_live_records_and_leaves_the_trash(world: _World) -> None:
    """Nextcloud's full-sync removal scan on the real store: turning the trash off makes new deletes hard deletes,
    and what is already in the trash stays for the purge."""
    processor = _processor(world)
    connector = SimpleNamespace(
        data_entities_processor=processor, connector_id=world.connector_id, logger=logger
    )
    gone = ("trashed", "live_shared")
    listed = {world.ext(name) for name in (*LIVE_CONNECTOR, *TRASHED_CONNECTOR) if name not in gone}

    assert await NextcloudConnector._remove_records_not_listed(connector, listed) is True

    records = CollectionNames.RECORDS.value
    assert await world.graph.get_document(world.ids["live_shared"], records) is None
    for name in ("live", "trashed", "trashed_shared"):
        assert await world.graph.get_document(world.ids[name], records) is not None, name


async def test_with_the_trash_on_a_full_listing_leaves_a_trashed_record_for_the_purge(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing an already-trashed record on must not count as a failed removal,
    or the full sync would report failure and retry it every run."""
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=True))
    processor = _processor(world)
    connector = SimpleNamespace(
        data_entities_processor=processor, connector_id=world.connector_id, logger=logger
    )
    listed = {world.ext(name) for name in (*LIVE_CONNECTOR, *TRASHED_CONNECTOR) if name != "trashed"}
    before = await world.graph.get_document(world.ids["trashed"], CollectionNames.RECORDS.value)

    assert await NextcloudConnector._remove_records_not_listed(connector, listed) is True

    after = await world.graph.get_document(world.ids["trashed"], CollectionNames.RECORDS.value)
    assert after is not None and after["isDeleted"] is True
    assert (after["deleteSource"], after["deleteBatchId"]) == (before["deleteSource"], before["deleteBatchId"])


async def test_a_record_group_listing_finds_the_trash_only_when_asked(world: _World) -> None:
    """The listing the folder-scope cleanup and GitHub's prune walk, on the real store."""
    processor = _processor(world)
    group = f"ext-{world.record_group_id}"
    for name in ("live_shared", "trashed_shared"):
        await world.graph.update_node(
            world.ids[name], CollectionNames.RECORDS.value, {"recordGroupId": world.record_group_id}
        )

    live = await processor.get_records_in_record_group(world.connector_id, group, 100)
    every = await processor.get_records_in_record_group(
        world.connector_id, group, 100, visibility=RecordVisibility.ALL
    )

    assert _ids(live) == {world.ids["live_shared"]}
    assert _ids(every) == {world.ids["live_shared"], world.ids["trashed_shared"]}


async def _put_shared_records_in_group(world: _World, group_external_id: str, external_ids: dict[str, str]) -> None:
    """Point the seeded record group, and the two records in it, at a connector's own ids."""
    await world.graph.update_node(
        world.record_group_id, CollectionNames.RECORD_GROUPS.value, {"externalGroupId": group_external_id}
    )
    for name, external_id in external_ids.items():
        await world.graph.update_node(
            world.ids[name], CollectionNames.RECORDS.value,
            {"recordGroupId": world.record_group_id, "externalRecordId": external_id},
        )


@pytest.mark.usefixtures("hard_delete_by_default")
async def test_with_the_trash_off_the_folder_scope_cleanup_leaves_the_trash(world: _World) -> None:
    """The cleanup S3, Azure Blob, GCS and network shares run when the synced folders narrow."""
    await _put_shared_records_in_group(world, "bucket-vis", {
        "live_shared": "bucket-vis/legal/a.pdf",
        "trashed_shared": "bucket-vis/legal/old.pdf",
    })

    result = await remove_records_outside_scope(
        _processor(world), world.connector_id, "bucket-vis", FolderScope(("reports/",)), logger
    )

    records = CollectionNames.RECORDS.value
    assert result.failed == 0
    assert await world.graph.get_document(world.ids["live_shared"], records) is None
    assert await world.graph.get_document(world.ids["trashed_shared"], records) is not None


@pytest.mark.usefixtures("hard_delete_by_default")
async def test_with_the_trash_off_the_github_prune_deletes_live_records_and_leaves_the_trash(world: _World) -> None:
    repo = SimpleNamespace(id=4242, full_name="org/repo")
    await _put_shared_records_in_group(world, f"{repo.id}-code-repository", {
        "live_shared": blob_external_id(repo.id, "old.py"),
        "trashed_shared": blob_external_id(repo.id, "gone.py"),
    })
    connector = SimpleNamespace(
        data_entities_processor=_processor(world), connector_id=world.connector_id, logger=logger
    )

    await ReposSync(connector)._prune_deleted_paths(repo, {"kept.py"})

    records = CollectionNames.RECORDS.value
    assert await world.graph.get_document(world.ids["live_shared"], records) is None
    assert await world.graph.get_document(world.ids["trashed_shared"], records) is not None


async def test_the_cascade_delete_takes_a_trashed_root_only_when_asked(world: _World) -> None:
    g, rid = world.graph, world.ids["trashed"]

    refused = await g.delete_records_recursive([rid], world.connector_id)

    assert [f["record_id"] for f in refused["failed_records"]] == [rid]
    assert await g.get_document(rid, CollectionNames.RECORDS.value) is not None

    taken = await g.delete_records_recursive([rid], world.connector_id, include_trashed_roots=True)

    assert taken["failed_records"] == [] and taken["successfully_deleted"] == 1, taken
    assert await g.get_document(rid, CollectionNames.RECORDS.value) is None
    assert await g.get_document(rid, CollectionNames.FILES.value) is None


async def test_with_the_trash_on_the_github_prune_leaves_a_trashed_record_for_the_purge(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=True))
    repo = SimpleNamespace(id=4243, full_name="org/repo")
    await _put_shared_records_in_group(world, f"{repo.id}-code-repository", {
        "live_shared": blob_external_id(repo.id, "kept.py"),
        "trashed_shared": blob_external_id(repo.id, "gone.py"),
    })
    connector = SimpleNamespace(
        data_entities_processor=_processor(world), connector_id=world.connector_id, logger=MagicMock()
    )

    await ReposSync(connector)._prune_deleted_paths(repo, {"kept.py"})

    doc = await world.graph.get_document(world.ids["trashed_shared"], CollectionNames.RECORDS.value)
    assert doc is not None and doc["isDeleted"] is True
    assert not connector.logger.error.called, connector.logger.error.call_args_list


async def test_a_child_listing_finds_the_trash_only_when_asked(world: _World) -> None:
    """The walk Confluence's page delete uses to collect comments, on the real store."""
    processor = _processor(world)

    live = await processor.get_records_by_parent(world.connector_id, world.parent_ext)
    every = await processor.get_records_by_parent(
        world.connector_id, world.parent_ext, visibility=RecordVisibility.ALL
    )

    assert world.ids["trashed"] not in _ids(live) and world.ids["live"] in _ids(live)
    assert {world.ids["trashed"], world.ids["live"]} <= _ids(every)


@pytest.mark.usefixtures("hard_delete_by_default")
async def test_with_the_trash_off_confluence_dc_leaves_a_trashed_page_and_its_comment(world: _World) -> None:
    """A page the space no longer lists, already in the trash with its comment, stays there for the purge."""
    records = CollectionNames.RECORDS.value
    page_id, comment_id = world.ids["trashed_shared"], world.ids["trashed"]
    await world.graph.update_node(
        comment_id, records,
        {"externalParentId": world.ext("trashed_shared"), "recordType": RecordType.COMMENT.value},
    )
    processor = _processor(world)
    stored = await processor.get_records_by_status(world.connector_id, None, visibility=RecordVisibility.ALL)
    page = next(r for r in stored if r.id == page_id)
    connector = SimpleNamespace(
        data_entities_processor=processor, connector_id=world.connector_id, logger=logger,
        _cascade_succeeded=ConfluenceDataCenterConnector._cascade_succeeded,
    )

    assert await ConfluenceDataCenterConnector._delete_content_records(connector, [page]) is True

    for kept in (page_id, comment_id, world.ids["live_shared"]):
        assert await world.graph.get_document(kept, records) is not None


async def _attach(world: _World, parent: str, child: str) -> None:
    now = get_epoch_timestamp_in_ms()
    records = CollectionNames.RECORDS.value
    await world.graph.batch_create_edges(
        [{"from_id": world.ids[parent], "from_collection": records, "to_id": world.ids[child],
          "to_collection": records, "relationshipType": "ATTACHMENT",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}],
        collection=CollectionNames.NODE_RELATIONS.value,
    )


async def test_the_trash_walks_from_a_trashed_root_only_when_asked(world: _World) -> None:
    """A trashed root keeps its batch; with include_trashed_roots its live attachment is trashed too."""
    g, records = world.graph, CollectionNames.RECORDS.value
    await _attach(world, "trashed_shared", "live")
    before = await g.get_document(world.ids["trashed_shared"], records)

    refused = await g.soft_delete_records(
        [world.ids["trashed_shared"]], world.connector_id, delete_source="CONNECTOR", batch_id="b-refused",
    )
    assert refused["successfully_deleted"] == 0 and refused["soft_deleted_records"] == []
    assert (await g.get_document(world.ids["live"], records)).get("isDeleted") is not True

    taken = await g.soft_delete_records(
        [world.ids["trashed_shared"]], world.connector_id, delete_source="CONNECTOR", batch_id="b-taken",
        follow=("ATTACHMENT",), include_trashed_roots=True,
    )

    assert taken["failed_records"] == [] and taken["successfully_deleted"] == 1, taken
    assert [r["record_id"] for r in taken["soft_deleted_records"]] == [world.ids["live"]]
    attachment = await g.get_document(world.ids["live"], records)
    assert attachment["isDeleted"] is True and attachment["deleteBatchId"] == "b-taken"
    root = await g.get_document(world.ids["trashed_shared"], records)
    assert root["deleteBatchId"] == before["deleteBatchId"], "the trashed root keeps its own batch"


async def test_with_the_trash_on_confluence_dc_trashes_what_hangs_under_a_trashed_page(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trashed page the space no longer lists takes its live attachment to the trash, and the removal is done."""
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=True))
    records = CollectionNames.RECORDS.value
    await _attach(world, "trashed_shared", "live")
    processor = _processor(world)
    stored = await processor.get_records_by_status(world.connector_id, None, visibility=RecordVisibility.ALL)
    pages = [r for r in stored if r.id in (world.ids["trashed_shared"], world.ids["live_shared"])]
    connector = SimpleNamespace(
        data_entities_processor=processor, connector_id=world.connector_id, logger=logger,
        _cascade_succeeded=ConfluenceDataCenterConnector._cascade_succeeded,
    )

    assert await ConfluenceDataCenterConnector._delete_content_records(connector, pages) is True

    for name in ("trashed_shared", "live_shared", "live"):
        doc = await world.graph.get_document(world.ids[name], records)
        assert doc is not None and doc["isDeleted"] is True, name


@pytest.mark.parametrize("connector_class", [ConfluenceConnector, ConfluenceDataCenterConnector])
@pytest.mark.parametrize("trash_on", [True, False])
async def test_a_removed_space_keeps_its_group_while_records_in_the_trash_belong_to_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, connector_class: type, trash_on: bool,
) -> None:
    """With the trash on, the group and its BELONGS_TO edges stay for a restore; off, the space goes as on main."""
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=trash_on))
    await _put_shared_records_in_group(world, "space-vis", {
        "live_shared": "page-kept-vis", "trashed_shared": "page-trashed-vis",
    })
    records, groups = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value
    processor = _processor(world)
    stored = await processor.get_records_by_status(world.connector_id, None, visibility=RecordVisibility.ALL)
    in_space = [r for r in stored if r.id in (world.ids["live_shared"], world.ids["trashed_shared"])]
    connector = SimpleNamespace(
        data_entities_processor=processor, connector_id=world.connector_id, logger=logger,
        pages_sync_point=AsyncMock(), _cascade_succeeded=ConfluenceDataCenterConnector._cascade_succeeded,
    )

    assert await connector_class._remove_space(connector, "space-vis", in_space) is True

    group = await world.graph.get_document(world.record_group_id, groups)
    if trash_on:
        assert group is not None, "the trash keeps the space"
        for name in ("live_shared", "trashed_shared"):
            doc = await world.graph.get_document(world.ids[name], records)
            assert doc is not None and doc["isDeleted"] is True, name
    else:
        assert group is None
        for name in ("live_shared", "trashed_shared"):
            assert await world.graph.get_document(world.ids[name], records) is None, name


async def test_address_links(world: _World) -> None:
    """A record joined by address to a live record and to a trashed one sees
    only the live one."""
    g = world.graph
    await g.batch_upsert_node_relations([
        {"_from": f"{CollectionNames.RECORDS.value}/{world.ids[source]}",
         "_to": f"{CollectionNames.RECORDS.value}/{world.ids['live_shared']}",
         "relationshipType": "LINKED_TO", "matchedBy": "url", "constraintName": ""}
        for source in ("live", "trashed")
    ])

    links = await g.get_address_links_batch([world.ids["live_shared"]], world.org_id)

    assert links[world.ids["live_shared"]]["mentioned_in"] == [world.ids["live"]]


async def test_recent_record_keys(world: _World) -> None:
    got = await world.graph.get_recent_record_keys(world.org_id, connector_ids=[world.connector_id], limit=50)
    assert {key.id for key in got} & {world.ids["live"], world.ids["trashed"]} == {world.ids["live"]}
