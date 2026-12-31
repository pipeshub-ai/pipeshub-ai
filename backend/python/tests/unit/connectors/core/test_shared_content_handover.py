"""Deleting a connector hands its copies of shared content over to a survivor.

Records with identical content share one virtualRecordId, whose stored documents
are filed once, under whichever connector indexed it first. Deleting that
connector used to delete them and re-index one survivor; a lost re-index left
the survivors reading a document that was gone. Now the copy moves under a
surviving holder before the connector's storage is deleted, and the delete is
skipped (and retried later) unless every copy moved.

Node is a small in-memory double served over HTTP, so the Python side runs its
real requests, auth and paging against it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import jwt
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor import storage_cleanup
from app.connectors.core.base.data_processor.storage_cleanup import (
    StorageCleanupHelper,
    StorageHandoverError,
)
from app.connectors.core.sync.task_manager import connector_delete_task_manager
from app.connectors.services.event_service import EventService
from app.services.graph_db.conditions import holds
from tests.support.config_double import bridge_cas_class
from tests.unit.connectors.services.coordinator_stub import installed_stub


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))

ORG = "org1"
CREDENTIALS = "/services/connectors/conn-a/config"
PREFIX = "/api/v1/document/internal"


class FakeNode:
    """The storage routes the connector delete uses, over in-memory documents."""

    def __init__(self, *, handover_routes: bool = True) -> None:
        self.docs: dict[str, dict] = {}
        self.handover_routes = handover_routes
        self.fail_relocate: set[str] = set()
        self.page_size = 2
        self.calls: list[str] = []
        self._next_id = 0

    def add(self, name: str, path: str, connector_id: str | None, org: str = ORG) -> str:
        self._next_id += 1
        doc_id = f"{self._next_id:024x}"
        tags = [{"key": "connectorId", "value": connector_id}] if connector_id else []
        self.docs[doc_id] = {
            "_id": doc_id, "orgId": org, "documentName": name,
            "documentPath": f"{org}/PipesHub/{path}", "customMetadata": tags,
        }
        return doc_id

    @staticmethod
    def tag(doc: dict) -> str | None:
        return next((m["value"] for m in doc["customMetadata"] if m["key"] == "connectorId"), None)

    def path(self, doc_id: str) -> str:
        return self.docs[doc_id]["documentPath"].split("/PipesHub/", 1)[1]

    @staticmethod
    def _org(request: web.Request) -> str:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        return jwt.decode(token, options={"verify_signature": False})["orgId"]

    def _in_scope(self, doc: dict, org: str, connector_id: str) -> bool:
        if doc["orgId"] != org:
            return False
        prefix = f"{org}/PipesHub/records/{connector_id}"
        path = doc["documentPath"]
        return self.tag(doc) == connector_id or path == prefix or path.startswith(prefix + "/")

    async def get_document(self, request: web.Request) -> web.Response:
        doc = self.docs.get(request.match_info["doc_id"])
        if not doc or doc["orgId"] != self._org(request):
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(doc)

    async def delete_connector(self, request: web.Request) -> web.Response:
        org, cid = self._org(request), request.match_info["cid"]
        gone = [i for i, d in self.docs.items() if self._in_scope(d, org, cid)]
        for doc_id in gone:
            del self.docs[doc_id]
        return web.json_response({"deleted": len(gone)})

    async def list_vrids(self, request: web.Request) -> web.Response:
        if not self.handover_routes:
            return web.json_response({"error": "Not found"}, status=404)
        org, cid = self._org(request), request.match_info["cid"]
        self.calls.append(f"list {cid}")
        after = request.query.get("after") or ""
        rows = sorted(
            (d for d in self.docs.values() if self._in_scope(d, org, cid) and d["_id"] > after),
            key=lambda d: d["_id"],
        )[: self.page_size]
        vrids = list(dict.fromkeys(d["documentName"].split("_", 1)[1] for d in rows))
        nxt = rows[-1]["_id"] if len(rows) == self.page_size else None
        return web.json_response({"virtualRecordIds": vrids, "next": nxt})

    async def relocate(self, request: web.Request) -> web.Response:
        if not self.handover_routes:
            return web.json_response({"error": "Not found"}, status=404)
        answer = await self.move(await request.json(), self._org(request))
        if answer is None:  # the connection breaks
            request.transport.abort()
        return answer if isinstance(answer, web.Response) else web.json_response(answer)

    async def move(self, body: dict, org: str) -> dict | web.Response | None:
        moved, failed, missing = [], [], []
        for move in body["moves"]:
            vrid = move["virtualRecordId"]
            if vrid in self.fail_relocate:
                failed.append(vrid)
                continue
            docs = [
                d for d in self.docs.values()
                if d["documentName"] in (f"record_{vrid}", f"metadata_{vrid}")
                and self._in_scope(d, org, body["fromConnectorId"])
            ]
            for d in docs:
                d["documentPath"] = f"{org}/PipesHub/{move['newPath']}"
                d["customMetadata"] = [{"key": "connectorId", "value": move["connectorId"]}]
            (moved if docs else missing).append(vrid)
        return {"moved": moved, "failed": failed, "missing": missing}

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get(f"{PREFIX}/connector/{{cid}}/virtual-records", self.list_vrids)
        app.router.add_delete(f"{PREFIX}/connector/{{cid}}", self.delete_connector)
        app.router.add_post(f"{PREFIX}/records/relocate", self.relocate)
        app.router.add_get(f"{PREFIX}/{{doc_id}}", self.get_document)
        return app


class FakeGraph:
    """Records, record groups and the delete cascade, enough for a connector delete."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.groups: dict[str, list[str]] = {}
        self.apps: dict[str, dict] = {}
        self.mappings: dict[str, dict] = {}

    def add(self, key: str, connector_id: str, vrid: str, *, group: str | None = None,
            name: str | None = None, deleted: bool = False) -> None:
        self.records[key] = {
            "_key": key, "id": key, "orgId": ORG, "connectorId": connector_id,
            "connectorName": "DRIVE", "recordGroupId": group, "recordName": name or key,
            "virtualRecordId": vrid, "isDeleted": deleted, "recordType": "FILE",
        }
        self.apps.setdefault(connector_id, {"_key": connector_id, "orgId": ORG})

    # -- the new handover lookup ---------------------------------------------
    async def get_virtual_record_holders(self, virtual_record_ids, org_id, transaction=None):
        wanted = set(virtual_record_ids)
        out: dict[str, list[dict]] = {}
        for r in self.records.values():
            if r["virtualRecordId"] in wanted and r["orgId"] == org_id:
                out.setdefault(r["virtualRecordId"], []).append(dict(r))
        return out

    # -- what the code on main asks -------------------------------------------
    async def get_virtual_record_ids_shared_outside_connector(self, connector_id, transaction=None):
        mine = {r["virtualRecordId"] for r in self.records.values() if r["connectorId"] == connector_id}
        return sorted({
            r["virtualRecordId"] for r in self.records.values()
            if r["virtualRecordId"] in mine and r["connectorId"] != connector_id and not r["isDeleted"]
        })

    async def get_records_by_virtual_record_id(self, virtual_record_id, *_a, **_kw):
        return [k for k, r in self.records.items() if r["virtualRecordId"] == virtual_record_id and not r["isDeleted"]]

    async def get_documents_paginated(self, collection, *, filters, after_key="", **_kw) -> list[dict]:
        assert (collection, after_key) == ("recordGroups", "")
        return [{"_key": g} for g in sorted({r["recordGroupId"] for r in self.records.values() if r["connectorId"] == filters["connectorId"] and r["recordGroupId"]})]

    async def get_edges_to_node(self, _node_id, _edge_collection, *, raise_on_error=False) -> list[dict]:
        return []  # no org links an app here

    async def _create_reindex_event_payload(self, record, file_record):
        return {"recordId": record["_key"]}

    async def update_knowledge_base(self, kb_id, updates, transaction=None) -> bool:
        app = self.apps.get(kb_id)
        if app is None:
            return False
        app.update(updates)
        return True

    # -- shared --------------------------------------------------------------
    async def get_document(self, key, collection, **_kw):
        if collection == CollectionNames.APPS.value:
            return self.apps.get(key)
        if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value:
            return self.mappings.get(key)
        return self.records.get(key)

    async def get_nodes_by_field_in(self, collection, field, values, **_kw) -> list[dict]:
        assert (collection, field) == (CollectionNames.APPS.value, "id")
        return [dict(app) for key, app in self.apps.items() if key in values]

    async def get_record_group_path(self, record_group_id, **_kw):
        return self.groups.get(record_group_id, [])

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, **_kw) -> list[dict]:
        """A connector's record groups, as the late-write intent reads them before the delete."""
        assert collection == CollectionNames.RECORD_GROUPS.value and set(filters) == {"connectorId"}
        groups = {r["recordGroupId"] for r in self.records.values()
                  if r["connectorId"] == filters["connectorId"] and r["recordGroupId"]}
        return [{"_key": g} for g in sorted(groups)]

    async def get_record_group_by_id(self, record_group_id, **_kw):
        return None

    async def get_records_by_status(self, org_id, connector_id, status, *, limit, after_key=None, visibility=None) -> list:
        """The connector's records by key, as the delete lists them before its cascade (their conversation text goes)."""
        keys = sorted(k for k, r in self.records.items() if r["connectorId"] == connector_id and r["orgId"] == org_id)
        return [SimpleNamespace(id=k) for k in keys if after_key is None or k > after_key][:limit]

    async def get_existing_keys(self, collection, keys, transaction=None) -> set:
        return {k for k in keys if k in self.records}

    async def get_record_path_segments(self, record_id, **_kw):
        return [self.records[record_id]["recordName"]]

    async def delete_connector_instance(self, connector_id, org_id):
        if connector_id not in self.apps:
            return {"success": False, "error": f"Connector instance {connector_id} not found"}
        gone = [k for k, r in self.records.items() if r["connectorId"] == connector_id]
        vrids = sorted({self.records[k]["virtualRecordId"] for k in gone})
        for k in gone:
            del self.records[k]
        self.apps.pop(connector_id, None)
        return {"success": True, "virtual_record_ids": vrids, "record_group_ids": [], "deleted_records_count": len(gone)}

    async def update_node(self, *_a, **_kw):
        return True

    async def update_nodes_if(self, collection, updates_by_key, conditions) -> list[str]:
        assert collection == CollectionNames.APPS.value
        keys = [k for k in updates_by_key if k in self.apps and all(holds(c, self.apps[k]) for c in conditions)]
        for key in keys:
            self.apps[key].update(updates_by_key[key])
        return keys

    async def batch_upsert_nodes(self, nodes, collection, **_kw):
        # MERGE, as on Neo4j: upserting a missing app creates it.
        if collection == CollectionNames.APPS.value:
            for n in nodes:
                self.apps.setdefault(n["id"], {"_key": n["id"]}).update(n)
        return True

    async def delete_nodes(self, keys, collection):
        for key in keys:
            self.mappings.pop(key, None)

    async def stage_states_delete_for_virtual_records(self, virtual_record_ids: list[str]) -> int:
        self.released_stage_states = list(virtual_record_ids)
        return len(self.released_stage_states)


class FakeConfig:
    """Secrets and endpoints for the storage calls, and a KV for intents."""

    def __init__(self, endpoint: str) -> None:
        self.kv: dict[str, object] = {}
        self.endpoint = endpoint
        self.refuse_delete: set[str] = set()

    async def get_config(self, key, default=None, use_cache=True, **_kw):
        if key == "/services/secretKeys":
            return {"scopedJwtSecret": "s3cret-for-tests-only-0123456789abcdef"}
        if key == "/services/endpoints":
            return {"cm": {"endpoint": self.endpoint}}
        return self.kv.get(key, default)

    async def set_config(self, key, value, **_kw):
        self.kv[key] = value
        return True

    async def create_config_if_absent(self, key, value, *, ttl_seconds: int | None = None) -> bool:
        return self.kv.setdefault(key, value) is value

    async def delete_config(self, key):
        # As on Redis: False for a refused delete and for a key already gone.
        if key in self.refuse_delete:
            return False
        return self.kv.pop(key, None) is not None

    async def list_keys_in_directory(self, directory):
        return [k for k in self.kv if k.startswith(directory)]

bridge_cas_class(FakeConfig)

bridge_cas_class(FakeConfig)


@pytest.fixture
async def node():
    fake = FakeNode()
    server = TestServer(fake.app())
    await server.start_server()
    fake.endpoint = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


@pytest.fixture(autouse=True)
def coordinator():
    with installed_stub() as stub:
        yield stub


def _event_service(graph: FakeGraph, config: FakeConfig) -> tuple[EventService, AsyncMock]:
    container = MagicMock()
    container.config_service.return_value = config
    container.messaging_producer = AsyncMock()
    container.messaging_producer.send_message = AsyncMock(return_value=True)
    return EventService(MagicMock(), container, graph), container.messaging_producer.send_message


async def _delete_connector(service: EventService, connector_id: str) -> None:
    """The delete of a connector its request marked, to the end of its run."""
    service.graph_provider.apps[connector_id]["status"] = "DELETING"
    with patch("app.connectors.services.event_service.reindex_task_manager") as rtm, \
         patch("app.connectors.services.event_service.free_lane_of_deleted_connector", new=AsyncMock()), \
         patch("app.connectors.services.event_service._DELETE_TRY_WAITS_S", (0.0, 0.0)):
        rtm.cancel_by_prefix = AsyncMock()
        assert await service._handle_delete("drive", {"orgId": ORG, "connectorId": connector_id, "previousIsActive": True}) is True
        while tasks := connector_delete_task_manager.tasks_with_prefix(""):
            await asyncio.wait(tasks)


def _reindexed(send_message: AsyncMock) -> list[dict]:
    return [
        c.kwargs.get("message") or c.args[1]
        for c in send_message.await_args_list
        if (c.kwargs.get("message") or c.args[1]).get("eventType") == "newRecord"
    ]


def _world(node: FakeNode) -> tuple[FakeGraph, dict[str, str]]:
    """Connector A indexed v-shared first; B's record has the same content."""
    graph = FakeGraph()
    graph.groups["rg-b"] = ["Drive"]
    graph.add("a1", "conn-a", "v-shared", name="Report")
    graph.add("a2", "conn-a", "v-own", name="Notes")
    graph.add("b1", "conn-b", "v-shared", group="rg-b", name="Report")
    docs = {
        "shared_record": node.add("record_v-shared", "records/conn-a/Report", "conn-a"),
        "shared_meta": node.add("metadata_v-shared", "records/conn-a/Report", "conn-a"),
        "own": node.add("record_v-own", "records/conn-a/Notes", "conn-a"),
        "b_unrelated": node.add("record_v-b", "records/conn-b/Drive/Other", "conn-b"),
    }
    return graph, docs


class TestConnectorDelete:
    async def test_the_survivor_keeps_its_content_and_nothing_is_reindexed(self, node):
        graph, docs = _world(node)
        config = FakeConfig(node.endpoint)
        service, send = _event_service(graph, config)

        await _delete_connector(service, "conn-a")

        for key in ("shared_record", "shared_meta"):
            doc = node.docs.get(docs[key])
            assert doc is not None, f"{key} was deleted with conn-a"
            assert node.path(docs[key]) == "records/conn-b/Drive/Report"
            assert node.tag(doc) == "conn-b"
        assert docs["own"] not in node.docs
        assert docs["b_unrelated"] in node.docs
        assert _reindexed(send) == []
        assert not [k for k in config.kv if "storageRelease" in k]

    async def test_the_connector_credentials_go_with_its_storage(self, node):
        graph, _ = _world(node)
        config = FakeConfig(node.endpoint)
        config.kv[CREDENTIALS] = {"auth": {"token": "t"}}
        service, _ = _event_service(graph, config)

        await _delete_connector(service, "conn-a")

        assert CREDENTIALS not in config.kv
        assert not [k for k in config.kv if "storageRelease" in k]

    async def test_credentials_that_could_not_be_deleted_keep_the_release_pending(self, node):
        from app.connectors.services.storage_release import (
            list_pending_storage_releases,
        )

        graph, docs = _world(node)
        config = FakeConfig(node.endpoint)
        config.kv[CREDENTIALS] = {"auth": {"token": "t"}}
        config.refuse_delete.add(CREDENTIALS)
        service, _ = _event_service(graph, config)

        await _delete_connector(service, "conn-a")

        assert docs["own"] not in node.docs, "the storage waits for nothing"
        (intent,) = await list_pending_storage_releases(config)
        assert intent["attempts"] == 1 and CREDENTIALS in config.kv

        config.refuse_delete.clear()
        assert await self._reconcile(graph, config, int(intent["nextAttemptAt"]) + 1) == "released"
        assert CREDENTIALS not in config.kv
        assert await list_pending_storage_releases(config) == []

    async def test_a_failed_handover_skips_the_delete_and_a_retry_completes_it(self, node):
        from app.connectors.services.storage_release import (
            StorageReleaseReconciler,
            list_pending_storage_releases,
        )

        graph, docs = _world(node)
        config = FakeConfig(node.endpoint)
        service, send = _event_service(graph, config)
        node.fail_relocate.add("v-shared")

        await _delete_connector(service, "conn-a")

        assert docs["own"] in node.docs, "storage was deleted although a handover failed"
        assert node.tag(node.docs[docs["shared_record"]]) == "conn-a"
        (intent,) = await list_pending_storage_releases(config)
        assert intent["connectorId"] == "conn-a" and intent["attempts"] == 1

        node.fail_relocate.clear()
        lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
        reconciler = StorageReleaseReconciler(
            logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock,
            now_ms=lambda: int(intent["nextAttemptAt"]) + 1,
        )
        assert await reconciler.tick() == "released"

        assert node.path(docs["shared_record"]) == "records/conn-b/Drive/Report"
        assert docs["own"] not in node.docs
        assert await list_pending_storage_releases(config) == []
        assert _reindexed(send) == []

    async def test_an_older_node_without_the_handover_routes_keeps_everything(self, node):
        graph, docs = _world(node)
        node.handover_routes = False
        config = FakeConfig(node.endpoint)
        service, _ = _event_service(graph, config)

        await _delete_connector(service, "conn-a")

        assert set(docs.values()) <= set(node.docs)
        assert [k for k in config.kv if "storageRelease" in k]

    async def test_a_connector_whose_graph_delete_failed_is_put_back_with_its_files_and_credentials(self, node):
        graph, docs = _world(node)
        graph.delete_connector_instance = AsyncMock(return_value={"success": False, "error": "boom"})
        config = FakeConfig(node.endpoint)
        config.kv[CREDENTIALS] = {"auth": {"token": "t"}}
        service, _ = _event_service(graph, config)

        await _delete_connector(service, "conn-a")

        assert (graph.apps["conn-a"]["status"], graph.apps["conn-a"]["isActive"]) == (None, True)
        assert set(docs.values()) <= set(node.docs)
        assert CREDENTIALS in config.kv, "a live connector lost its credentials"
        assert not [k for k in config.kv if "storageRelease" in k], "nothing may delete it later"

    async def test_an_error_after_the_graph_delete_does_not_keep_the_storage(self, node):
        graph, docs = _world(node)
        config = FakeConfig(node.endpoint)
        config.kv[CREDENTIALS] = {"auth": {"token": "t"}}
        service, _ = _event_service(graph, config)
        with patch(
            "app.connectors.services.event_service.build_connector_cleanup_events",
            side_effect=RuntimeError("after the graph delete"),
        ):
            await _delete_connector(service, "conn-a")

        assert "conn-a" not in graph.apps, "the deleted connector was recreated"
        assert node.path(docs["shared_record"]) == "records/conn-b/Drive/Report"
        assert docs["own"] not in node.docs
        assert CREDENTIALS not in config.kv
        assert not [k for k in config.kv if "storageRelease" in k]

    @staticmethod
    async def _reconcile(graph: FakeGraph, config: FakeConfig, now: int) -> str:
        from app.connectors.services.storage_release import StorageReleaseReconciler

        lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
        return await StorageReleaseReconciler(
            logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock, now_ms=lambda: now,
        ).tick()


class TestOwnerChoice:
    async def _release(self, node, graph):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            StorageCleanupHelper,
        )

        helper = StorageCleanupHelper(MagicMock(), graph, FakeConfig(node.endpoint))
        try:
            return await helper.release_connector_storage(ORG, "conn-a")
        finally:
            await helper.close()

    async def test_a_trashed_holder_gets_the_copy_when_no_live_one_is_left(self, node):
        graph = FakeGraph()
        graph.add("b1", "conn-b", "v1", name="Kept", deleted=True)
        doc = node.add("record_v1", "records/conn-a/x", "conn-a")

        result = await self._release(node, graph)

        assert result.completed and result.handed_over == 1
        assert node.path(doc) == "records/conn-b/Kept"
        assert node.tag(node.docs[doc]) == "conn-b"

    async def test_a_live_holder_is_preferred_then_the_smallest_key(self, node):
        graph = FakeGraph()
        graph.add("a-trashed", "conn-t", "v1", name="T", deleted=True)
        graph.add("z-live", "conn-z", "v1", name="Z")
        graph.add("c-live", "conn-c", "v1", name="C")
        doc = node.add("record_v1", "records/conn-a/x", "conn-a")

        await self._release(node, graph)

        assert node.path(doc) == "records/conn-c/C"
        assert node.tag(node.docs[doc]) == "conn-c"

    async def test_unshared_content_is_deleted_without_any_move(self, node):
        graph = FakeGraph()
        own = node.add("record_v1", "records/conn-a/x", "conn-a")

        result = await self._release(node, graph)

        assert result.completed and result.handed_over == 0
        assert own not in node.docs

    async def test_a_release_run_twice_is_a_no_op_the_second_time(self, node):
        graph = FakeGraph()
        graph.add("b1", "conn-b", "v1", name="B")
        doc = node.add("record_v1", "records/conn-a/x", "conn-a")

        first = await self._release(node, graph)
        second = await self._release(node, graph)

        assert first.completed and second.completed
        assert second.handed_over == 0
        assert node.path(doc) == "records/conn-b/B"

    async def test_a_handed_over_copy_is_purged_once_its_last_holder_goes(self, node):
        from app.modules.indexing.stored_content_cleanup import StoredContentCleanup

        graph = FakeGraph()
        graph.add("b1", "conn-b", "v1", name="B")
        doc = node.add("record_v1", "records/conn-a/x", "conn-a")
        await self._release(node, graph)
        graph.mappings["v1"] = {"_key": "v1", "orgId": ORG, "documentId": doc}

        del graph.records["b1"]

        async def purge(org_id, vrid):
            # Node purges by name wherever the document is filed.
            for doc_id in [i for i, d in node.docs.items() if d["documentName"] in (f"record_{vrid}", f"metadata_{vrid}")]:
                del node.docs[doc_id]

        blob = SimpleNamespace(purge_virtual_record_documents=AsyncMock(side_effect=purge))
        graph.get_records_by_virtual_record_id = AsyncMock(return_value=[])
        failed = await StoredContentCleanup(MagicMock(), graph, blob).release_virtual_records(["v1"], org_id=ORG)

        assert failed == []
        assert doc not in node.docs
        assert "v1" not in graph.mappings
        assert graph.released_stage_states == ["v1"]


class TestKnowledgeBaseDelete:
    async def test_kb_delete_hands_shared_content_over_the_same_way(self, node):
        from app.connectors.sources.localKB.handlers import kb_service as kb_module
        from app.connectors.sources.localKB.handlers.kb_service import (
            KnowledgeBaseService,
        )

        graph, docs = _world(node)
        graph.get_user_by_user_id = AsyncMock(return_value={"id": "u", "_key": "u"})
        graph.get_user_kb_permission = AsyncMock(return_value="OWNER")
        graph.get_uploaded_document_ids = AsyncMock(return_value=[])
        config = FakeConfig(node.endpoint)
        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(return_value=True)
        service = KnowledgeBaseService(
            MagicMock(), graph, kafka, processor_for_kb=AsyncMock(), config_service=config,
        )

        with patch.object(kb_module, "free_lane_of_deleted_connector", new=AsyncMock()):
            result = await service.delete_knowledge_base("conn-a", "user", ORG)
            await asyncio.gather(*list(kb_module._BACKGROUND_TASKS))

        assert result["success"] is True
        assert node.path(docs["shared_record"]) == "records/conn-b/Drive/Report"
        assert node.tag(node.docs[docs["shared_record"]]) == "conn-b"
        assert docs["own"] not in node.docs
        reindexed = [
            c.args[1] for c in kafka.publish_event.await_args_list
            if c.args[1].get("eventType") == "newRecord"
        ]
        assert reindexed == []
        assert not [k for k in config.kv if "storageRelease" in k]


class TestReleaseFailsClosed:
    async def _release(self, node, graph):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            StorageCleanupHelper,
        )

        helper = StorageCleanupHelper(MagicMock(), graph, FakeConfig(node.endpoint))
        try:
            return await helper.release_connector_storage(ORG, "conn-a")
        finally:
            await helper.close()

    def _shared(self, node):
        graph = FakeGraph()
        graph.add("b1", "conn-b", "v1", name="B")
        return graph, node.add("record_v1", "records/conn-a/x", "conn-a"), node.add("record_v2", "records/conn-a/y", "conn-a")

    async def test_a_graph_that_cannot_answer_deletes_nothing(self, node):
        graph, shared, own = self._shared(node)
        graph.get_virtual_record_holders = AsyncMock(side_effect=RuntimeError("graph down"))

        result = await self._release(node, graph)

        assert not result.completed and "graph down" in result.reason
        assert {shared, own} <= set(node.docs)

    async def test_an_owner_whose_path_cannot_be_read_deletes_nothing(self, node):
        graph, shared, own = self._shared(node)
        graph.get_record_path_segments = AsyncMock(side_effect=RuntimeError("timeout"))

        result = await self._release(node, graph)

        assert not result.completed and result.failed == 1
        assert node.path(shared) == "records/conn-a/x"
        assert own in node.docs

    async def test_a_refused_relocate_deletes_nothing(self, node):
        graph, shared, own = self._shared(node)

        async def refuse(_request):
            return web.json_response({"error": "boom"}, status=500)

        node.relocate = refuse
        server = TestServer(node.app())
        await server.start_server()
        try:
            node.endpoint = str(server.make_url("")).rstrip("/")
            result = await self._release(node, graph)
        finally:
            await server.close()

        assert not result.completed and result.failed == 1
        assert {shared, own} <= set(node.docs)

    async def test_a_failed_storage_delete_is_not_completed(self, node):
        graph, shared, own = self._shared(node)

        async def refuse(_request):
            return web.json_response({"error": "boom"}, status=503)

        node.delete_connector = refuse
        server = TestServer(node.app())
        await server.start_server()
        try:
            node.endpoint = str(server.make_url("")).rstrip("/")
            result = await self._release(node, graph)
        finally:
            await server.close()

        assert not result.completed and result.handed_over == 1
        assert "storage delete failed" in result.reason

    async def _release_with(self, node, delete_connector, *, timeout=None) -> tuple[storage_cleanup.StorageReleaseResult, MagicMock]:
        """The release against a storage whose delete route is ``delete_connector``, and the logger it wrote to."""
        graph, _shared, _own = self._shared(node)
        node.delete_connector = delete_connector
        logger = MagicMock()
        helper = StorageCleanupHelper(logger, graph, FakeConfig(node.endpoint))
        server = TestServer(node.app())
        await server.start_server()
        try:
            helper.config_service = FakeConfig(str(server.make_url("")).rstrip("/"))
            if timeout is not None:
                helper._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
            return await helper.release_connector_storage(ORG, "conn-a"), logger
        finally:
            await helper.close()
            await server.close()

    async def test_storage_that_is_still_deleting_has_not_failed(self, node) -> None:
        async def running(_request) -> web.Response:
            return web.json_response({"running": True}, status=202)

        result, logger = await self._release_with(node, running)

        assert not result.completed and result.running and result.handed_over == 1
        assert result.reason == "storage is still deleting the connector's files"
        logger.error.assert_not_called()

    async def test_a_delete_that_timed_out_says_so(self, node) -> None:
        async def hang(_request) -> None:
            await asyncio.sleep(30)

        result, logger = await self._release_with(node, hang, timeout=0.5)

        assert not result.completed and not result.running
        assert result.reason == "storage delete failed: TimeoutError"
        assert logger.error.call_args.args[-1] == "TimeoutError"


class TestReconciler:
    NOW = 10 * 24 * 60 * 60 * 1000

    def _reconciler(self, graph, config, *, leader=True, config_service_for=None):
        from app.connectors.services.storage_release import StorageReleaseReconciler

        lock = SimpleNamespace(try_acquire=AsyncMock(return_value=leader))
        return StorageReleaseReconciler(
            logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock,
            now_ms=lambda: self.NOW, config_service_for=config_service_for,
        )

    async def _intent(self, config, age_ms, **fields):
        from app.connectors.services.storage_release import (
            record_pending_storage_release,
        )

        await record_pending_storage_release(config, org_id=ORG, connector_id="conn-a", now_ms=self.NOW - age_ms)
        key = f"/services/storageRelease/pending/{ORG}/conn-a/r"
        config.kv[key] = {**config.kv[key], **fields}
        return key

    async def test_only_the_leader_runs(self, node):
        config = FakeConfig(node.endpoint)
        await self._intent(config, 60 * 60 * 1000)

        assert await self._reconciler(FakeGraph(), config, leader=False).tick() == "not_leader"

    async def test_a_fresh_intent_is_left_to_the_delete_that_recorded_it(self, node):
        config = FakeConfig(node.endpoint)
        await self._intent(config, 60 * 1000)

        assert await self._reconciler(FakeGraph(), config).tick() == "idle"

    async def test_an_intent_waits_for_its_backoff(self, node):
        config = FakeConfig(node.endpoint)
        await self._intent(config, 60 * 60 * 1000, attempts=2, nextAttemptAt=self.NOW + 1)

        assert await self._reconciler(FakeGraph(), config).tick() == "idle"

    async def test_an_intent_whose_connector_still_exists_is_dropped_once_stale(self, node):
        graph = FakeGraph()
        graph.apps["conn-a"] = {"_key": "conn-a"}
        config = FakeConfig(node.endpoint)
        key = await self._intent(config, 2 * 24 * 60 * 60 * 1000)
        own = node.add("record_v1", "records/conn-a/x", "conn-a")

        config.kv[CREDENTIALS] = {"auth": {}}

        assert await self._reconciler(graph, config).tick() == "dropped"
        assert key not in config.kv
        assert own in node.docs
        assert CREDENTIALS in config.kv

    async def test_an_intent_whose_connector_is_still_deleting_is_kept(self, node):
        graph = FakeGraph()
        graph.apps["conn-a"] = {"_key": "conn-a", "status": "DELETING"}
        config = FakeConfig(node.endpoint)
        key = await self._intent(config, 2 * 24 * 60 * 60 * 1000)

        assert await self._reconciler(graph, config).tick() == "idle"
        assert key in config.kv

    async def test_credentials_are_deleted_from_the_orgs_config_service(self, node):
        config, org_config = FakeConfig(node.endpoint), FakeConfig(node.endpoint)
        org_config.kv[CREDENTIALS] = {"auth": {}}
        key = await self._intent(config, 60 * 60 * 1000)
        resolve = AsyncMock(return_value=org_config)

        assert await self._reconciler(FakeGraph(), config, config_service_for=resolve).tick() == "released"

        resolve.assert_awaited_once_with(ORG)
        assert CREDENTIALS not in org_config.kv and key not in config.kv

    async def test_an_org_whose_config_service_cannot_be_resolved_is_retried(self, node):
        from app.connectors.services.storage_release import retry_delay_ms

        config = FakeConfig(node.endpoint)
        key = await self._intent(config, 60 * 60 * 1000)
        own = node.add("record_v1", "records/conn-a/x", "conn-a")
        resolve = AsyncMock(side_effect=RuntimeError("org store down"))

        assert await self._reconciler(FakeGraph(), config, config_service_for=resolve).tick() == "retrying"

        assert config.kv[key]["attempts"] == 1
        assert config.kv[key]["nextAttemptAt"] == self.NOW + retry_delay_ms(0)
        assert own in node.docs

    async def test_credentials_that_cannot_be_read_back_keep_the_intent(self, node):
        config = FakeConfig(node.endpoint)
        config.kv[CREDENTIALS] = {"auth": {}}
        config.refuse_delete.add(CREDENTIALS)
        key = await self._intent(config, 60 * 60 * 1000)
        real_get = config.get_config

        async def unreadable(k, *a, **kw):
            if k == CREDENTIALS:
                raise RuntimeError("store down")
            return await real_get(k, *a, **kw)

        config.get_config = unreadable

        assert await self._reconciler(FakeGraph(), config).tick() == "retrying"
        assert config.kv[key]["attempts"] == 1

    async def test_the_loop_resolves_each_orgs_config_service_through_the_resolver(self):
        from app.connectors.services import storage_release

        resolve = AsyncMock()
        built = []

        class Reconciler:
            def __init__(self, **kwargs):
                built.append(kwargs)

            async def tick(self):
                return "idle"

        sleeps = iter([None, asyncio.CancelledError()])

        async def sleep(_s):
            outcome = next(sleeps)
            if outcome is not None:
                raise outcome

        lock = SimpleNamespace(release=AsyncMock(), close=AsyncMock())
        with patch.object(storage_release, "StorageReleaseReconciler", Reconciler), \
             patch.object(storage_release, "VectorMembershipBackfillLeaderLock", return_value=lock), \
             patch.object(storage_release.MessagingUtils, "_get_redis_config", AsyncMock(return_value={})):
            with pytest.raises(asyncio.CancelledError):
                await storage_release.run_storage_release_loop(
                    MagicMock(), FakeGraph(), config_service_for=resolve, sleep=sleep,
                )

        assert built and built[0]["config_service_for"] is resolve

    async def test_a_retry_that_fails_again_backs_off_further(self, node):
        from app.connectors.services.storage_release import retry_delay_ms

        node.handover_routes = False
        config = FakeConfig(node.endpoint)
        key = await self._intent(config, 60 * 60 * 1000, attempts=1, nextAttemptAt=self.NOW - 1)

        assert await self._reconciler(FakeGraph(), config).tick() == "retrying"
        assert config.kv[key]["attempts"] == 2
        assert config.kv[key]["nextAttemptAt"] == self.NOW + retry_delay_ms(1)


class TestAHolderThatIsDeletedToo:
    """A and B are deleted while C stays, and all three hold the content, which is filed under A. A's release handed the copy
    to B, which has the smaller key; B's release had listed B's storage already, and deleted the copy with the rest."""

    def _three(self, node: FakeNode) -> tuple[FakeGraph, dict[str, str]]:
        graph = FakeGraph()
        for key, connector in (("r-a", "conn-a"), ("r-b", "conn-b"), ("r-c", "conn-c")):
            for vrid in ("v1", "v2", "v3"):
                graph.add(f"{key}-{vrid}", connector, vrid, name=vrid)
        return graph, {vrid: node.add(f"record_{vrid}", f"records/conn-a/{vrid}", "conn-a") for vrid in ("v1", "v2", "v3")}

    @staticmethod
    async def _release(graph: FakeGraph, config: FakeConfig, connector_id: str) -> storage_cleanup.StorageReleaseResult:
        """As the delete does it: the connector's rows leave the graph first."""
        await graph.delete_connector_instance(connector_id, ORG)
        helper = StorageCleanupHelper(MagicMock(), graph, config)
        try:
            return await helper.release_connector_storage(ORG, connector_id)
        finally:
            await helper.close()

    async def test_the_copy_goes_to_a_connector_that_stays(self, node) -> None:
        graph, docs = self._three(node)
        graph.apps["conn-b"]["status"] = "DELETING"

        assert (await self._release(graph, FakeConfig(node.endpoint), "conn-a")).completed

        assert {node.path(d) for d in docs.values()} == {f"records/conn-c/{v}" for v in docs}

    async def test_a_trashed_record_of_one_that_stays_comes_before_a_live_one_of_one_that_goes(self, node) -> None:
        graph, docs = self._three(node)
        graph.apps["conn-b"]["status"] = "DELETING"
        for vrid in docs:
            graph.records[f"r-c-{vrid}"]["isDeleted"] = True

        assert (await self._release(graph, FakeConfig(node.endpoint), "conn-a")).completed

        assert {node.path(d) for d in docs.values()} == {f"records/conn-c/{v}" for v in docs}

    async def test_with_no_other_holder_one_that_goes_gets_it_as_its_delete_may_be_taken_back(self, node) -> None:
        graph, docs = self._three(node)
        await graph.delete_connector_instance("conn-c", ORG)
        graph.apps["conn-b"]["status"] = "DELETING"

        assert (await self._release(graph, FakeConfig(node.endpoint), "conn-a")).completed

        assert {node.path(d) for d in docs.values()} == {f"records/conn-b/{v}" for v in docs}

    async def test_the_wait_takes_nothing_off_the_list_the_settings_store_answered(self) -> None:
        """On a list of its own it ends whatever the store answers with: taken off an answer that keeps its entries, the wait never did."""
        listed = [f"{storage_cleanup.HANDOVER_DIRECTORY}{ORG}/ended"]
        config = MagicMock(list_keys_in_directory=AsyncMock(return_value=listed), get_config=AsyncMock(return_value=None))

        await StorageCleanupHelper(MagicMock(), MagicMock(), config)._let_handovers_end(ORG, "conn-a")

        assert len(listed) == 1

    @pytest.mark.parametrize("by", ["a release", "a record's delete"])
    async def test_a_delete_confirmed_after_the_choice_waits_for_the_copy(self, node, by: str, monkeypatch) -> None:
        """B is on nobody's list when it is chosen. Then its delete is asked for and gets as far as its storage."""
        monkeypatch.setattr(storage_cleanup, "HANDOVER_POLL_SECONDS", 0.01)
        graph, docs = self._three(node)
        config, arriving, chosen = FakeConfig(node.endpoint), asyncio.Event(), asyncio.Event()
        relocate = node.move

        async def slow(body: dict, org: str) -> dict:
            if body["fromConnectorId"] == "conn-a":
                chosen.set()
                await arriving.wait()
            return await relocate(body, org)

        node.move = slow
        if by == "a release":
            first = asyncio.create_task(self._release(graph, config, "conn-a"))
        else:
            del graph.records["r-a-v1"], docs["v2"], docs["v3"]
            helper = StorageCleanupHelper(MagicMock(), graph, config)
            helper.current_content_path = AsyncMock(return_value="records/conn-a/v1")
            first = asyncio.create_task(helper.hand_over_after_record_delete(ORG, "conn-a", "v1", "r-a-v1"))
        await asyncio.wait_for(chosen.wait(), 5)

        second = asyncio.create_task(self._release(graph, config, "conn-b"))
        await asyncio.sleep(0.1)
        assert not second.done() and "list conn-b" not in node.calls

        arriving.set()
        assert await first and (await asyncio.wait_for(second, 5)).completed
        assert {node.path(d) for d in docs.values()} == {f"records/conn-c/{v}" for v in docs}
        assert not [k for k in config.kv if "/handover/" in k]
        if by != "a release":
            await helper.close()

    @pytest.mark.parametrize("by", ["a release", "a record's delete"])
    async def test_a_connector_deleted_since_the_first_look_gets_nothing(self, node, by: str) -> None:
        """Its release does not wait for a handover announced later, so what arrives in its folder stays there for good."""
        graph, docs = self._three(node)
        await graph.delete_connector_instance("conn-c", ORG)
        config = FakeConfig(node.endpoint)
        announce = config.create_config_if_absent

        async def deleted_by_then(*args, **kw) -> bool:
            await graph.delete_connector_instance("conn-b", ORG)
            return await announce(*args, **kw)

        config.create_config_if_absent = deleted_by_then
        if by == "a release":
            assert (await self._release(graph, config, "conn-a")).completed
            assert node.docs == {}
            return
        del graph.records["r-a-v1"]
        helper = StorageCleanupHelper(MagicMock(), graph, config)
        helper.current_content_path = AsyncMock(return_value="records/conn-a/v1")
        assert await helper.hand_over_after_record_delete(ORG, "conn-a", "v1", "r-a-v1") is False
        assert node.path(docs["v1"]) == "records/conn-a/v1"
        await helper.close()

    async def test_the_release_of_a_connector_nobody_hands_anything_to_waits_for_nobody(self, node) -> None:
        graph, _docs = self._three(node)
        config = FakeConfig(node.endpoint)
        config.create_config_if_absent = AsyncMock(side_effect=AssertionError("nothing is shared"))
        for vrid in ("v1", "v2", "v3"):
            del graph.records[f"r-b-{vrid}"], graph.records[f"r-c-{vrid}"]

        assert (await self._release(graph, config, "conn-a")).completed
        assert node.docs == {}

    async def test_a_move_that_was_never_answered_keeps_the_others_waiting(self, node, monkeypatch) -> None:
        """Storage may still be at it, so its entry stays until it expires. One that never reached storage leaves none."""
        graph, _docs = self._three(node)
        config = FakeConfig(node.endpoint)
        written: dict[str, int | None] = {}
        create = config.create_config_if_absent

        async def noted(key: str, value: object, *, ttl_seconds: int | None = None) -> bool:
            written[key] = ttl_seconds
            return await create(key, value)

        config.create_config_if_absent = noted
        helper = StorageCleanupHelper(MagicMock(), graph, config)
        await graph.delete_connector_instance("conn-a", ORG)

        monkeypatch.setattr(helper, "_list_connector_virtual_records", AsyncMock(return_value=(["v1"], None)))
        timed_out = web.json_response({"error": "upstream timed out"}, status=504)
        for answer, endpoint, stays in ((None, node.endpoint, True), (timed_out, node.endpoint, True), (None, "http://127.0.0.1:1", False)):
            node.move, config.endpoint = AsyncMock(return_value=answer), endpoint
            result = await helper.release_connector_storage(ORG, "conn-a")
            left = [k for k in config.kv if "/handover/" in k]
            assert not result.completed and bool(left) is stays
            assert all(written[k] == storage_cleanup.HANDOVER_TTL_SECONDS for k in left)
            for key in left:
                del config.kv[key]      # expired
        await helper.close()

    async def test_a_handover_that_took_too_long_to_prepare_is_not_sent(self, node, monkeypatch) -> None:
        """Its entry could expire while storage moves the copies."""
        monkeypatch.setattr(storage_cleanup, "HANDOVER_PREPARE_SECONDS", -1.0)
        graph, docs = self._three(node)
        config = FakeConfig(node.endpoint)

        result = await self._release(graph, config, "conn-a")

        assert not result.completed and "took too long" in result.reason
        assert {node.path(d) for d in docs.values()} == {f"records/conn-a/{v}" for v in docs}
        assert not [k for k in config.kv if "/handover/" in k]


class TestRecordDelete:
    """Deleting one record hands the shared copy filed under it to a survivor.

    Before this, only a whole connector's delete handed copies over, so the copy
    stayed under the deleted record's folder and connector.
    """

    @staticmethod
    def _helper(graph: FakeGraph, node: FakeNode) -> StorageCleanupHelper:
        helper = StorageCleanupHelper(MagicMock(), graph, FakeConfig(node.endpoint))

        async def current(org_id: str, vrid: str) -> str | None:
            doc = next((d for d in node.docs.values() if d["documentName"] == f"record_{vrid}"), None)
            return node.path(doc["_id"]) if doc else None

        helper.current_content_path = current
        return helper

    async def _delete(
        self, graph: FakeGraph, node: FakeNode, key: str, *, still_listed: bool = False,
        unreadable_path_for: str | None = None,
    ) -> bool:
        """``still_listed`` keeps the deleted record in the graph, the way a
        lagging read still shows it; ``unreadable_path_for`` makes that
        holder's storage path unreadable."""
        record = graph.records[key] if still_listed else graph.records.pop(key)
        helper = self._helper(graph, node)
        if unreadable_path_for:
            read_path = helper._owner_storage_path

            async def path_for(holder: dict) -> str | None:
                return None if holder.get("id") == unreadable_path_for else await read_path(holder)

            helper._owner_storage_path = path_for
        try:
            return await helper.hand_over_after_record_delete(
                ORG, record["connectorId"], "v-shared", deleted_record_id=key
            )
        finally:
            await helper.close()

    async def test_the_copy_moves_under_the_survivor_in_another_knowledge_base(self, node) -> None:
        graph, docs = _world(node)

        assert await self._delete(graph, node, "a1") is True

        for key in ("shared_record", "shared_meta"):
            assert node.path(docs[key]) == "records/conn-b/Drive/Report"
            assert node.tag(node.docs[docs[key]]) == "conn-b"
        assert node.path(docs["own"]) == "records/conn-a/Notes"

    async def test_a_survivor_in_the_same_knowledge_base_gets_the_copy(self, node) -> None:
        graph, docs = _world(node)
        graph.add("a3", "conn-a", "v-shared", name="Copy")

        assert await self._delete(graph, node, "a1") is True

        assert node.path(docs["shared_record"]) == "records/conn-a/Copy"
        assert node.tag(node.docs[docs["shared_record"]]) == "conn-a"

    async def test_deleting_a_record_the_copy_is_not_filed_under_leaves_it_alone(self, node) -> None:
        graph, docs = _world(node)

        assert await self._delete(graph, node, "b1") is False

        assert node.path(docs["shared_record"]) == "records/conn-a/Report"
        assert node.tag(node.docs[docs["shared_record"]]) == "conn-a"

    async def test_nothing_moves_once_no_record_holds_the_content(self, node) -> None:
        graph, docs = _world(node)
        graph.records.pop("b1")

        assert await self._delete(graph, node, "a1") is False

        assert node.path(docs["shared_record"]) == "records/conn-a/Report"

    async def test_a_copy_in_the_flat_layout_is_left_to_the_migration(self, node) -> None:
        graph, docs = _world(node)
        node.docs[docs["shared_record"]]["documentPath"] = f"{ORG}/PipesHub/records/v-shared"

        assert await self._delete(graph, node, "a1") is False

        assert node.path(docs["shared_record"]) == "records/v-shared"

    async def test_a_move_that_storage_refuses_raises(self, node) -> None:
        graph, docs = _world(node)
        node.fail_relocate.add("v-shared")

        with pytest.raises(StorageHandoverError):
            await self._delete(graph, node, "a1")

        assert node.path(docs["shared_record"]) == "records/conn-a/Report"

    async def test_the_deleted_record_still_listed_by_a_lagging_read_is_not_a_holder(self, node) -> None:
        graph, docs = _world(node)

        assert await self._delete(graph, node, "a1", still_listed=True) is True

        assert node.path(docs["shared_record"]) == "records/conn-b/Drive/Report"

    async def test_a_holder_whose_path_cannot_be_read_stops_the_move(self, node) -> None:
        graph, docs = _world(node)
        graph.add("a3", "conn-a", "v-shared", name="Copy")

        with pytest.raises(StorageHandoverError):
            await self._delete(graph, node, "a1", unreadable_path_for="a3")

        assert node.path(docs["shared_record"]) == "records/conn-a/Report"
