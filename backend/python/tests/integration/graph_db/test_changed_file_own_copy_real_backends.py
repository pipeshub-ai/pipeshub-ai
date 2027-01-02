# ruff: noqa: ANN201, ANN202
"""A changed file gets its own stored copy when others share it, whatever event carries the change.

Files with equal content share one virtual record: one stored copy, one set of points. When one of them changes, the run that
indexes it must write under an id of its own. Each case saves through ``DataSourceEntitiesProcessor``, delivers the events to
``RecordEventHandler``/``EventProcessor`` with the real ``Processor``, ``SinkOrchestrator``, ``VectorStore`` and graph store
(blob storage, embeddings and the vector store are in memory), and then reads each file back: search, the stored
blocks of its virtual record (which grep and MCP read) and the chat fetch.

Runs on Neo4j and ArangoDB (PostgreSQL: ``postgres/test_changed_file_own_copy_pg.py``). Environment: NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import inspect
import json
import logging
import traceback
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import httpx
import pytest

from app import indexing_main
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    ExtensionTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.events import events as events_module
from app.events.events import EventProcessor
from app.events.processor import Processor
from app.models.entities import FileRecord, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from app.modules.indexing import keep_old_copy
from app.modules.indexing import run as run_module
from app.modules.indexing.record_republish import forced_reindex_event
from app.modules.indexing.run import IndexingPipeline
from app.modules.indexing.stored_content_cleanup import StoredContentCleanup
from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
from app.modules.pipeline.duplicates import QueuedCopies
from app.modules.pipeline.fingerprint import content_revision
from app.modules.retrieval import retrieval_service as retrieval
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.modules.transformers.vectorstore import VectorStore
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.kafka.handlers import record as record_module
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.services.paid_cache.cache import NullPaidResultCache
from app.services.vector_db import membership as membership_module
from app.services.vector_db.models import SparseVector, VectorDBCapabilities
from app.utils import fetch_full_record
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_pending_vrid_holders_real_backends import (
    _seed,
    _unseed,
)
from tests.integration.real_graph import (
    ARANGO_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.vector_db import make_collection_registry

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("changed-file-own-copy-it")
RECORDS, FILES = CollectionNames.RECORDS.value, CollectionNames.FILES.value
APPS, MAPPING = CollectionNames.APPS.value, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
OLD = b"shared words of the file\n\nfirstversion text"
NEW = b"shared words of the file\n\nsecondversion text"
MARKS = ("firstversion", "secondversion")


def _md5(content: bytes) -> str:
    return hashlib.md5(content).hexdigest()


def _marks(value: object) -> set[str]:
    text = json.dumps(value, default=str)
    return {m for m in MARKS if m in text}


class _Blob:
    """Stored content by (org, virtual record), with the mapping row the real service keeps."""

    def __init__(self, graph) -> None:
        self.graph, self.content, self.meta = graph, {}, {}

    async def apply(self, ctx):
        r = ctx.record
        self.content[(r.org_id, r.virtual_record_id)] = r.model_dump(mode="json", exclude_none=True)
        v = r.virtual_record_id
        if await self.graph.get_document(v, MAPPING) is None:
            await self.graph.create_node_if_absent(v, MAPPING, {
                "id": v, "orgId": r.org_id, "virtualRecordId": v, "documentId": f"d-{v}", "updatedAt": 1})
        ctx.settings["storage_path"] = "p"
        return ctx

    async def get_reconciliation_metadata(self, v, org, **_):
        return json.loads(json.dumps(self.meta.get((org, v))))

    async def save_reconciliation_metadata(self, org, _record_id, v, metadata, **_):
        self.meta[(org, v)] = json.loads(json.dumps(metadata))
        return "m"

    async def get_record_from_storage(self, virtual_record_id=None, org_id=None, *_a, **_k):
        return json.loads(json.dumps(self.content.get((org_id, virtual_record_id))))

    async def get_actual_content_path(self, org, v):
        return "p" if (org, v) in self.content else None

    async def get_document_id_by_virtual_record_id(self, v):
        return {"document_id": f"d-{v}"} if any(k[1] == v for k in self.content) else {}

    async def purge_virtual_record_documents(self, org, v):
        self.content.pop((org, v), None)
        self.meta.pop((org, v), None)
        return 1

    async def purge_document(self, _org, _document_id):
        return 0


class _Producer:
    def __init__(self, world) -> None:
        self.world = world

    async def initialize(self) -> None: ...

    async def send_messages(self, topic, messages, **_):
        for _key, m in messages:
            self.world.publish(m["eventType"], m["payload"])
        return [True] * len(messages)

    async def send_message(self, topic, message, key=None, **_):
        self.world.publish(message["eventType"], message["payload"])
        return True

    async def send_event(self, topic, event_type, payload, key=None, **_):
        self.world.publish(event_type, payload)
        return True


class World:
    def __init__(self, graph, *, mime: str = "text/plain") -> None:
        self.graph, self.mime = graph, mime
        self.org = uuid.uuid4().hex[:24]
        self.queue: list[dict[str, Any]] = []
        self.broker_down = False
        self.errors: list[str] = []
        self.ids, self.ext, self.rev, self.src, self.conn, self.user = {}, {}, {}, {}, {}, {}
        self.orgs = {}
        self.blob = _Blob(graph)
        self.vdb = InMemoryVectorDBService()
        self.vdb.collections["records"] = {}
        self.vdb.get_capabilities = MagicMock(return_value=VectorDBCapabilities())
        config = InMemoryConfigService()
        config.values["/services/endpoints"] = {"connectors": {"endpoint": "http://x"}, "cm": {"endpoint": "http://x"}}
        config.values["/services/secretKeys"] = {"scopedJwtSecret": "made-up-secret-for-the-forced-runs-of-this-test"}  # read by a forced run
        self.config = config
        registry = make_collection_registry("records")
        vectors = VectorStore(logger=logger, config_service=config, graph_provider=graph, collection_registry=registry,
                              vector_db_service=self.vdb)
        vectors.get_embedding_model_instance = AsyncMock(return_value=False)
        vectors._ensure_collection = AsyncMock(return_value="records")
        self.before_write = None

        async def embed(texts, record_id, witness_out=None, **_):
            if self.before_write is not None:
                hook, self.before_write = self.before_write, None
                await hook()
            return [[1.0, 1.0] for _ in texts]

        async def sparse(texts):
            return [None for _ in texts]

        vectors._embed_documents_with_retry = embed
        vectors._compute_sparse_embeddings = sparse
        vectors.dense_embeddings = MagicMock()
        vectors.embedding_size, vectors.model_name = 2, "probe"
        sink = SinkOrchestrator(graphdb=AsyncMock(), blob_storage=self.blob, vector_store=vectors, graph_provider=graph,
                                logger=logger, config_service=config)
        sink._write_artifacts = AsyncMock(return_value=None)
        sink._describe_images = AsyncMock()
        self.pipeline = IndexingPipeline(logger=logger, config_service=config, graph_provider=graph, collection_registry=registry,
                                         vector_db_service=self.vdb, stored_content=StoredContentCleanup(logger, graph, self.blob))
        ingress = AsyncMock()
        ingress.handoff_lost.return_value = False
        ingress.redrive.return_value = None
        ingress.on_indexed.return_value = []
        for name in ("mark_forced", "clear_forced", "mark_record_events", "clear_record_events"):
            setattr(ingress, name, MagicMock())
        processor = Processor(logger, config, self.pipeline, graph, {ExtensionTypes.MD.value: MarkdownItParser()}, AsyncMock(),
                              sink, stage_ingress=ingress)
        self.events = EventProcessor(logger, processor, graph, config, sink_orchestrator=sink, stage_ingress=ingress)
        self.handler = RecordEventHandler(logger, config, self.events, _Producer(self))

    # -- the world

    async def org_of(self, org: str) -> DataSourceEntitiesProcessor:
        if org not in self.orgs:
            saver = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, self.graph), InMemoryConfigService())
            saver.org_id, saver.messaging_producer = org, _Producer(self)
            self.orgs[org] = saver
            with for_org(org, job="setup"):
                await self.graph.batch_upsert_nodes([{"id": org, "name": "o", "accountType": "enterprise", "isActive": True,
                                                      "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], CollectionNames.ORGS.value)
        return self.orgs[org]

    async def add(self, who: str, content: bytes = OLD, *, org: str | None = None) -> None:
        """A file of its own connector, saved as a connector saves it and indexed."""
        org = org or self.org
        saver = await self.org_of(org)
        self.ids[who], self.ext[who] = str(uuid.uuid4()), f"e-{uuid.uuid4().hex}"
        self.rev[who], self.conn[who], self.user[who] = "r1", f"c-{uuid.uuid4().hex[:12]}", f"u-{uuid.uuid4().hex[:12]}"
        self.src[self.ids[who]] = content
        now = get_epoch_timestamp_in_ms()
        key = f"key-{self.user[who]}"
        with for_org(org, job="setup"):
            await self.graph.batch_upsert_nodes([{"id": self.conn[who], "name": "Drive", "type": "DRIVE", "appGroup": "Google Workspace",
                                                  "scope": "team", "orgId": org, "isActive": True, "createdAtTimestamp": now,
                                                  "updatedAtTimestamp": now}], APPS)
            await self.graph.batch_upsert_nodes([{"id": key, "userId": self.user[who], "orgId": org, "email": f"{self.user[who]}@example.com",
                                                  "fullName": who, "isActive": True, "createdAtTimestamp": now,
                                                  "updatedAtTimestamp": now}], CollectionNames.USERS.value)
            await saver.on_new_records([(self.record(who), [])])
            users = CollectionNames.USERS.value
            await self.graph.batch_create_edges([{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": self.conn[who],
                                                  "to_collection": APPS, "createdAtTimestamp": now}], CollectionNames.ORG_APP_RELATION.value)
            await self.graph.batch_create_edges([{"from_id": key, "from_collection": users, "to_id": self.conn[who], "to_collection": APPS,
                                                  "createdAtTimestamp": now, "updatedAtTimestamp": now, "syncState": "COMPLETED",
                                                  "lastSyncUpdate": now}], CollectionNames.USER_APP_RELATION.value)
            await self.graph.batch_create_edges([{"from_id": key, "from_collection": users, "to_id": self.ids[who], "to_collection": RECORDS,
                                                  "createdAtTimestamp": now, "updatedAtTimestamp": now, "role": "OWNER",
                                                  "type": "USER"}], CollectionNames.PERMISSION.value)
        self.owner_org = {**getattr(self, "owner_org", {}), who: org}
        await self.drain()

    def record(self, who: str, content: bytes | None = None) -> FileRecord:
        content = self.src[self.ids[who]] if content is None else content
        return FileRecord(
            id=self.ids[who], org_id=getattr(self, "owner_org", {}).get(who, self.org), record_name=f"{who}.txt",
            record_type=RecordType.FILE, external_record_id=self.ext[who], external_revision_id=self.rev[who], version=0,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=self.conn[who], mime_type=self.mime,
            md5_hash=_md5(content), is_file=True, extension="md" if self.mime == "text/markdown" else "txt", created_at=1,
            updated_at=1, source_created_at=1, source_updated_at=1, size_in_bytes=10,
        )

    async def node(self, who: str) -> dict[str, Any]:
        with for_org(self.owner_org[who], job="read"):
            return await self.graph.get_document(self.ids[who], RECORDS, raise_on_error=True)

    async def vrid(self, who: str) -> str:
        node = await self.node(who)
        assert node.get("virtualRecordId"), (node.get("indexingStatus"), node.get("reason"), self.errors[-1:])
        return node["virtualRecordId"]

    def change(self, who: str, content: bytes = NEW) -> None:
        """The file changes at its source."""
        self.src[self.ids[who]] = content
        self.rev[who] = f"r-{uuid.uuid4().hex[:8]}"

    async def save(self, who: str, how: str = "on_new_records", *, readers: Sequence[str] = ()) -> None:
        """``readers``: the files whose user the source lists as a reader of ``who``."""
        saver = self.orgs[self.owner_org[who]]
        grants = [Permission(email=f"{self.user[r]}@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER) for r in readers]
        with for_org(self.owner_org[who], job="save"):
            if how == "on_new_records":
                await saver.on_new_records([(self.record(who), grants)])
            else:
                await saver.on_record_content_update(self.record(who))

    # -- the broker

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.broker_down:
            raise ConnectionError("broker down")
        self.queue.append({"type": event_type, "payload": json.loads(json.dumps(payload, default=str)), "id": uuid.uuid4().hex,
                           "attempts": 0})

    async def deliver(self, event: dict[str, Any]) -> None:
        payload = {k: v for k, v in event["payload"].items() if k != "buffer"}
        payload.setdefault("deliveryId", event["id"])
        payload.setdefault("eventId", event["id"])
        event["attempts"] += 1
        payload["is_final_failure"] = event["attempts"] >= 3
        try:
            with for_org(payload.get("orgId") or self.org, job="indexing"):
                async for _ in self.handler.process_event(event["type"], payload):
                    pass
        except RequeueWithoutAttempt:
            event["attempts"] -= 1
            event["handbacks"] = event.get("handbacks", 0) + 1
            assert event["handbacks"] < 20, "handed back for ever"
            self.queue.append(event)
        except Exception as e:
            self.errors.append("".join(traceback.format_exception(e))[-2000:])
            if event["attempts"] < 3:
                self.queue.append(event)

    async def drain(self) -> None:
        for _ in range(60):
            if not self.queue:
                return
            await self.deliver(self.queue.pop(0))
        pytest.fail("the queue never empties")

    # -- what each file reads back

    async def reads(self, who: str) -> dict[str, set[str]]:
        org, user, record_id = self.owner_org[who], self.user[who], self.ids[who]
        retrieval._user_cache.clear()
        retrieval.narrow_access_memo.clear()
        registry = MagicMock(strategy_name="single")
        registry.resolve_for_query = AsyncMock(return_value=["records"])
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={})
        with patch.object(retrieval, "SparseEmbedder"):
            service = retrieval.RetrievalService(logger=logger, config_service=config, collection_registry=registry,
                                                 vector_db_service=self.vdb, graph_provider=self.graph, blob_store=self.blob)
        embedder = MagicMock()
        embedder.aembed_query = AsyncMock(return_value=[1.0, 1.0])
        service.get_embedding_model_instance = AsyncMock(return_value=embedder)
        sparse = MagicMock()
        sparse.embed_query = AsyncMock(return_value=SparseVector([1], [1.0]))
        service._sparse_embedder = sparse
        with for_org(org, job="read"):
            found = await service.search_with_filters(queries=["shared words"], user_id=user, org_id=org, limit=50)
            hits = found.get("searchResults") or []
            tool = fetch_full_record.create_fetch_full_record_tool({}, org_id=org, graph_provider=self.graph,
                                                                   blob_store=self.blob, user_id=user)
            fetched = await tool.ainvoke({"record_ids": [record_id]})
            stored = self.blob.content.get((org, await self.vrid(who)))
        assert {h["metadata"].get("recordId") for h in hits} == {record_id}, f"{who} searches: {found}"
        assert fetched.get("ok"), fetched
        return {"search": _marks(hits), "stored blocks": _marks(stored), "chat fetch": _marks(fetched)}

    async def let_read(self, reader: str, who: str) -> None:
        """The user of the file ``reader`` may read the file ``who`` too."""
        now, key = get_epoch_timestamp_in_ms(), f"key-{self.user[reader]}"
        edge = {"from_id": key, "from_collection": CollectionNames.USERS.value, "createdAtTimestamp": now, "updatedAtTimestamp": now}
        with for_org(self.owner_org[who], job="setup"):
            await self.graph.batch_create_edges([{**edge, "to_id": self.conn[who], "to_collection": APPS, "syncState": "COMPLETED",
                                                  "lastSyncUpdate": now}], CollectionNames.USER_APP_RELATION.value)
            await self.graph.batch_create_edges([{**edge, "to_id": self.ids[who], "to_collection": RECORDS, "role": "READER",
                                                  "type": "USER"}], CollectionNames.PERMISSION.value)

    async def opens(self, reader: str, who: str) -> bool:
        """Whether the user of the file ``reader`` gets the file ``who`` in a chat."""
        org = self.owner_org[who]
        retrieval._user_cache.clear()
        retrieval.narrow_access_memo.clear()
        with for_org(org, job="read"):
            tool = fetch_full_record.create_fetch_full_record_tool({}, org_id=org, graph_provider=self.graph, blob_store=self.blob,
                                                                   user_id=self.user[reader])
            return bool((await tool.ainvoke({"record_ids": [self.ids[who]]})).get("ok"))

    async def assert_serves(self, who: str, mark: str, *, status: ProgressStatus = ProgressStatus.COMPLETED) -> None:
        # the status first: a text comparison says nothing about a run that did not end as the case expects
        node = await self.node(who)
        assert node["indexingStatus"] == status.value, (who, node["indexingStatus"], node.get("reason"), self.errors[-1:])
        got = await self.reads(who)
        assert got == dict.fromkeys(got, {mark}), f"{who} must get {mark}: {got}"

    async def write_over(self, shared: str, *whose: str) -> None:
        """Leave the shared copy as releases before the holder checks left it: the finished text of ``whose`` is stored over it, and
        their rows name it. Written into the stores, so that no check of the product has to be switched off."""
        [own] = {await self.vrid(who) for who in whose}
        assert own != shared
        org = self.owner_org[whose[0]]

        def renamed(value: Any) -> Any:  # noqa: ANN401
            return json.loads(json.dumps(value).replace(own, shared))

        for held in (self.blob.content, self.blob.meta):
            held[(org, shared)] = renamed(held.pop((org, own)))
        points = self.vdb.collections["records"]
        named = {v: [k for k, p in points.items() if p.payload["metadata"]["virtualRecordId"] == v] for v in (own, shared)}
        assert all(named.values()), "both copies have points"
        # whose points they are is read from the rows after a write, so it is what the shared copy's points say already
        holders = {k: v for k, v in points[named[shared][0]].payload.items() if k not in ("metadata", "page_content")}
        for key in named[shared]:
            del points[key]
        for key in named[own]:
            points[key].payload = {**renamed(points[key].payload), **holders}
        with for_org(org, job="rows"):
            for who in whose:
                assert await self.graph.update_node(self.ids[who], RECORDS, {"virtualRecordId": shared})

    async def clean(self) -> None:
        records = list(self.ids.values())
        vrids = list({k[1] for k in self.blob.content})
        for org in self.orgs:
            mine = [w for w, o in self.owner_org.items() if o == org]
            with contextlib.suppress(Exception), for_org(org, job="clean"):
                await self.graph.delete_nodes(records, RECORDS)
                await self.graph.delete_nodes(records, FILES)
                await self.graph.delete_nodes(vrids, MAPPING)
                await self.graph.delete_nodes([self.conn[w] for w in mine], APPS)
                await self.graph.delete_nodes([f"key-{self.user[w]}" for w in mine], CollectionNames.USERS.value)
                await self.graph.delete_nodes([org], CollectionNames.ORGS.value)


@pytest.fixture(scope="module")
def arango_database():
    """A database of this run's own: two checkouts can have different schemas, so two runs must not share one."""
    database = SimpleNamespace(name=f"changed_file_own_copy_{uuid.uuid4().hex[:8]}", created=False)
    yield database
    if database.created:
        httpx.delete(
            f"{it_backends.configured('ARANGO_IT_URL')}/_db/_system/_api/database/{database.name}",
            auth=("root", ARANGO_PASSWORD), timeout=60,
        ).raise_for_status()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
        else:
            database = request.getfixturevalue("arango_database")
            # before the connect, which creates it: a failure after that must still drop it. Without an address it skips.
            database.created = it_backends.configured("ARANGO_IT_URL") is not None
            provider = await connect_arango(logger, database.name)
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    await provider.disconnect()


@pytest.fixture(params=[False, True], ids=["in-place", "keeps-old-copy"])
def swap(request: pytest.FixtureRequest) -> bool:
    """Whether a run that replaces an indexed copy keeps the old one until the new one commits."""
    return request.param


@pytest.fixture
async def make_world(graph, monkeypatch: pytest.MonkeyPatch, swap: bool):
    worlds: list[World] = []

    async def jwt(*_a, **_k):
        return "t"

    async def download(route, token, **_):
        record_id = urlsplit(route).path.rsplit("/", 1)[1]  # the route may carry a query
        return {"data": next(w.src[record_id] for w in worlds if record_id in w.src)}

    async def allowed(*_a, **_k):
        return swap

    monkeypatch.setenv("USE_PARSING_SERVICE", "false")
    monkeypatch.setattr(record_module, "generate_jwt", jwt)
    # a forced run purges the stored paid results first; this world has none, and no storage service to ask
    monkeypatch.setattr(record_module.paid_cache_access, "paid_cache_for", lambda *_a, **_k: NullPaidResultCache())
    monkeypatch.setattr(record_module, "make_api_call", download)
    monkeypatch.setattr(keep_old_copy, "swap_allowed", allowed)
    monkeypatch.setattr(run_module, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    monkeypatch.setattr(membership_module, "EMPTY_CONFIRM_DELAY_SECONDS", 0)

    def build(**kwargs) -> World:
        worlds.append(World(graph, **kwargs))
        return worlds[-1]

    yield build
    for world in worlds:
        await world.clean()


async def _twins(world: World, *names: str) -> str:
    """Files with equal content on one virtual record."""
    for name in names:
        await world.add(name)
    vrids = {await world.vrid(n) for n in names}
    assert len(vrids) == 1, "files with equal content share one virtual record"
    for name in names:
        await world.assert_serves(name, "firstversion")
    return vrids.pop()


async def _assert_a_has_its_own_copy(world: World, shared: str, *others: str) -> None:
    node = await world.node("a")
    assert node["indexingStatus"] == ProgressStatus.COMPLETED.value, node
    await world.assert_serves("a", "secondversion")
    for other in others:
        await world.assert_serves(other, "firstversion")
        assert await world.vrid(other) == shared
    assert node["virtualRecordId"] != shared


@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
@pytest.mark.parametrize("how", ["on_new_records", "on_record_content_update"])
async def test_a_saved_change_leaves_the_other_files_copy(make_world, mime: str, how: str) -> None:
    world = make_world(mime=mime)
    shared = await _twins(world, "a", "b")
    world.change("a")
    await world.save("a", how)
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_a_new_record_run_asks_for_the_holders_itself(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed file sent as a new record leaves the shared copy before the holders are counted for every other run."""
    world = make_world()
    shared = await _twins(world, "a", "b")
    monkeypatch.setattr(world.events, "_held_by_another_record", AsyncMock(return_value=False))
    world.change("a")
    await world.save("a")
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_a_forced_run_sent_as_a_new_record(make_world) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    world.change("a")
    with for_org(world.org, job="force"):
        event = await forced_reindex_event(world.graph, await world.node("a"), refresh_paid_outputs=False)
    world.publish(event["eventType"], event["payload"])
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def _force(world: World, who: str) -> None:
    """A forced re-index of one file that asks for its own run."""
    with for_org(world.org, job="force"):
        event = await forced_reindex_event(world.graph, await world.node(who), refresh_paid_outputs=True)
    world.publish(event["eventType"], event["payload"])
    await world.drain()
    node = await world.node(who)
    assert node["indexingStatus"] == ProgressStatus.COMPLETED.value, (who, node.get("reason"), world.errors[-1:])


@pytest.mark.parametrize("order", [("a", "a2", "b", "b2"), ("b", "b2", "a", "a2"), ("a", "b", "a2", "b2"), ("b", "a", "b2", "a2")])
async def test_forced_runs_over_a_mixed_copy_give_each_file_its_own_text(make_world, order: tuple[str, ...]) -> None:
    """A copy that holds one side's new text while the other side still names it: each file is forced once."""
    world = make_world()
    shared = await _twins(world, "a", "a2", "b", "b2")
    for who in ("a", "a2"):
        world.change(who)
        await world.save(who)
        await world.drain()
    await world.write_over(shared, "a", "a2")
    assert {await world.vrid(who) for who in order} == {shared}
    await world.assert_serves("b", "secondversion")  # the state to repair

    own = {"a": "secondversion", "a2": "secondversion", "b": "firstversion", "b2": "firstversion"}
    right: set[str] = {"a", "a2"}
    for who in order:
        await _force(world, who)
        assert (await world.node(who))["indexingStatus"] == ProgressStatus.COMPLETED.value
        right.add(who)
        for other in right:
            await world.assert_serves(other, own[other])
    assert not world.queue, "one run per file is enough"
    for who, mark in own.items():
        await world.assert_serves(who, mark)


@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
async def test_forced_runs_over_a_mixed_copy_with_no_indexed_copy_mark(make_world, mime: str) -> None:
    """Two files are recorded with new bytes and one with the old, on a copy of the old bytes; none says it has an indexed copy."""
    world = make_world(mime=mime)
    await _twins(world, "a", "a2", "b")
    for who in ("a", "a2", "b"):
        fields = {"hasIndexedCopy": False}
        if who != "b":
            world.change(who)
            fields["md5Checksum"] = _md5(NEW)
        with for_org(world.org, job="rows"):
            assert await world.graph.update_node(world.ids[who], RECORDS, fields)

    for who in ("a", "a2"):
        await _force(world, who)
        await world.assert_serves(who, "secondversion")
        await world.assert_serves("b", "firstversion")
    await _force(world, "b")
    for who, mark in (("a", "secondversion"), ("a2", "secondversion"), ("b", "firstversion")):
        await world.assert_serves(who, mark)


@pytest.mark.parametrize("mime", ["text/plain", "text/markdown"])
@pytest.mark.parametrize("force", [False, True], ids=["reindex", "force"])
@pytest.mark.parametrize("lost", ["stored-blocks", "points"])
async def test_runs_after_stored_content_is_lost_give_each_file_its_own_text(make_world, lost: str, force: bool, mime: str) -> None:
    """Two files are recorded with the old bytes and one with the new, all on one copy whose content is then gone."""
    world = make_world(mime=mime)
    shared = await _twins(world, "a", "a2", "b")
    world.change("b")
    with for_org(world.org, job="rows"):
        assert await world.graph.update_node(world.ids["b"], RECORDS, {"md5Checksum": _md5(NEW)})
    if lost == "points":
        for points in world.vdb.collections.values():
            points.clear()
    else:
        world.blob.content.pop((world.org, shared))
        world.blob.meta.pop((world.org, shared), None)

    saver = world.orgs[world.org]
    for who in ("a", "b", "a2"):
        if force:
            await _force(world, who)
        else:
            with for_org(world.org, job="reindex"):
                records = await saver.get_typed_records_by_ids([world.ids[who]])
                await saver.reindex_existing_records(list(records.values()))
            await world.drain()
        if who == "a":
            await world.assert_serves("a", "firstversion")
    for who, mark in (("a", "firstversion"), ("b", "secondversion"), ("a2", "firstversion")):
        await world.assert_serves(who, mark)


async def test_a_forced_run_over_a_clean_copy_rebuilds_it_in_place(make_world, swap: bool) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    copies = set(world.blob.content)
    await _force(world, "a")
    if not swap:  # with the old copy kept a forced run always writes its own
        assert await world.vrid("a") == shared
        assert set(world.blob.content) == copies
    await world.assert_serves("a", "firstversion")
    await world.assert_serves("b", "firstversion")


async def test_a_holder_without_a_checksum_keeps_the_copy_from_being_rebuilt(make_world) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b", "c")
    with for_org(world.org, job="clear"):
        assert await world.graph.update_node(world.ids["b"], RECORDS, {"md5Checksum": None})
    await _force(world, "a")
    for who in ("a", "b", "c"):
        await world.assert_serves(who, "firstversion")
    assert await world.vrid("a") != shared
    assert await world.vrid("b") == shared


@pytest.mark.parametrize(("mixed", "compared"), [(True, True), (True, False), (False, True)],
                         ids=["a-holder-with-other-bytes", "a-holder-with-other-bytes-seen-by-the-count", "clean"])
async def test_a_duplicate_for_another_collection(make_world, mixed: bool, compared: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """It takes the twin's id only while every holder has its bytes; on clean data that costs one checksum read.

    A copy that does not name the twin's checksum is refused before the holders are counted. Without that comparison the count refuses it."""
    world = make_world()
    if not compared:
        monkeypatch.setattr(events_module, "copy_is_of", AsyncMock(return_value=True))
    shared = await _twins(world, "w", "r")
    if mixed:  # a metadata save: the new checksum over the old blocks
        with for_org(world.org, job="save"):
            assert await world.graph.update_node(world.ids["r"], RECORDS, {"md5Checksum": _md5(NEW)})
    resolve = world.events._resolve_write_collection
    monkeypatch.setattr(
        world.events, "_resolve_write_collection",
        lambda doc: "elsewhere" if doc.get("recordName") == "n.txt" else resolve(doc),
    )
    held, read = getattr(world.events, "_held_by_another_record", None), world.graph.get_nodes_by_field_in
    counted: list[str] = []
    checksum_reads: list[object] = []

    async def counting(record_id: str, *args: object, **kwargs: object) -> bool:
        counted.append(record_id)
        return await held(record_id, *args, **kwargs)

    async def reading(*args: object, **kwargs: object) -> object:
        if "md5Checksum" in ((args[3] if len(args) > 3 else kwargs.get("return_fields")) or []):
            checksum_reads.append(args)
        return await read(*args, **kwargs)

    if held is not None:
        monkeypatch.setattr(world.events, "_held_by_another_record", counting)
    monkeypatch.setattr(world.graph, "get_nodes_by_field_in", reading)
    await world.add("n", NEW if mixed else OLD)
    await world.assert_serves("w", "firstversion")
    await world.assert_serves("n", "secondversion" if mixed else "firstversion")
    assert (await world.vrid("n") == shared) is not mixed
    refused_by_its_copy = mixed and compared
    assert counted == ([] if refused_by_its_copy else [world.ids["n"]])
    assert len(checksum_reads) == (0 if refused_by_its_copy else 1)


async def test_a_stranded_record_is_sent_again(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The save commits and its event is lost; the stranded sweep sends the record again."""
    world = make_world()
    shared = await _twins(world, "a", "b")
    world.change("a")
    world.broker_down = True
    with contextlib.suppress(ConnectionError):
        await world.save("a")
    world.broker_down = False
    world.queue.clear()

    async def coordinate(c):
        return await c

    later = get_epoch_timestamp_in_ms() + 48 * 3_600_000
    monkeypatch.setattr(indexing_main, "get_epoch_timestamp_in_ms", lambda: later)
    with for_org(world.org, job="sweep"):
        await indexing_main._republish_stranded_records(graph_provider=world.graph, logger=logger, producer=_Producer(world),
                                                        run_coordination=coordinate, concurrency_manager=None, page_size=500,
                                                        org_id=world.org)
    assert len(world.queue) == 1, world.queue
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_a_file_changed_while_in_the_trash(make_world) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    saver = world.orgs[world.org]
    with for_org(world.org, job="trash"):
        batch = await saver.on_records_soft_deleted([world.ids["a"]], world.conn["a"], delete_source=DeleteSource.USER)
    await world.drain()
    world.change("a")
    with for_org(world.org, job="restore"):
        node = await world.node("a")
        restored = await saver.restore_trashed_records(
            world.conn["a"], node.get("deleteBatchId") or batch,
            [{"id": world.ids["a"], "name": "a.txt", "trashedExternalRecordId": node.get("trashedExternalRecordId")}],
        )
        records = await saver.get_typed_records_by_ids(restored)
        await saver.reindex_existing_records(list(records.values()))
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_a_resumed_run_whose_marker_names_the_shared_copy(make_world) -> None:
    """A marker written before the files were counted: the retry of that event must not write into the shared copy."""
    world = make_world()
    shared = await _twins(world, "a", "b")
    world.change("a")
    await world.save("a")
    event = world.queue[0]
    with for_org(world.org, job="marker"):
        await world.graph.update_node(world.ids["a"], RECORDS, {
            "embedVrid": shared, "embedRev": content_revision(NEW), "embedDigest": "d", "embedDeliveryId": event["id"],
        })
    with patch.object(world.events.processor, "load_checkpoint", AsyncMock(return_value=MagicMock())):
        await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_three_files_on_one_copy(make_world) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b", "c")
    world.change("a")
    await world.save("a")
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b", "c")


async def test_the_other_file_is_in_the_trash(make_world) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    with for_org(world.org, job="trash"):
        await world.orgs[world.org].on_records_soft_deleted([world.ids["b"]], world.conn["b"], delete_source=DeleteSource.USER)
    await world.drain()
    world.change("a")
    await world.save("a")
    await world.drain()
    await world.assert_serves("a", "secondversion")
    assert _marks(world.blob.content[(world.org, shared)]) == {"firstversion"}, "a restore of b reads this copy"
    assert await world.vrid("a") != shared


async def test_a_file_restored_after_the_other_moved_off_the_copy_serves_its_own_text(make_world) -> None:
    """With the old copy kept, its retirement counts live holders only, so it runs while this file is in the trash."""
    world = make_world()
    await _twins(world, "a", "b")
    await world.let_read("a", "b")
    assert await world.opens("a", "b"), "the user of the other file reads this one before it goes to the trash"
    with for_org(world.org, job="trash"):
        await world.orgs[world.org].on_records_soft_deleted([world.ids["b"]], world.conn["b"], delete_source=DeleteSource.CONNECTOR)
    await world.drain()
    world.change("a")
    await world.save("a")
    await world.drain()
    await world.save("b", readers=["b"])  # the source has it again, and says who reads it: the write that restores a file sets its grants
    await world.drain()
    assert not (await world.node("b")).get("isDeleted")
    await world.assert_serves("b", "firstversion")
    await world.assert_serves("a", "secondversion")
    assert await world.opens("b", "b")
    assert not await world.opens("a", "b"), "the source no longer names that user as a reader"


async def test_a_holder_the_run_would_not_expect_still_keeps_the_copy(make_world) -> None:
    """A record outside the run's own rows that names the same virtual record (PostgreSQL returns only the run's own rows)."""
    world = make_world()
    await world.add("a")
    shared = await world.vrid("a")
    other_org = uuid.uuid4().hex[:24]
    await world.add("z", b"a file of its own", org=other_org)
    with for_org(other_org, job="setup"):
        await world.graph.update_node(world.ids["z"], RECORDS, {"virtualRecordId": shared})
    world.change("a")
    await world.save("a")
    await world.drain()
    await world.assert_serves("a", "secondversion")
    assert await world.vrid("a") != shared


async def test_both_files_change_at_once(make_world) -> None:
    world = make_world()
    await _twins(world, "a", "b")
    third = b"shared words of the file\n\nthirdversion text"
    world.change("a")
    world.change("b", third)
    await world.save("a")
    await world.save("b")
    events, world.queue = world.queue, []
    await asyncio.gather(*(world.deliver(e) for e in events))
    await world.drain()
    await world.assert_serves("a", "secondversion")
    assert (await world.node("b"))["indexingStatus"] == ProgressStatus.COMPLETED.value
    with for_org(world.org, job="read"):
        stored = world.blob.content[(world.org, await world.vrid("b"))]
    assert "thirdversion" in json.dumps(stored) and not _marks(stored), ("b must hold thirdversion", _marks(stored))
    assert await world.vrid("a") != await world.vrid("b")


async def test_a_file_that_joins_after_the_holders_were_counted(make_world) -> None:
    """The run is alone on its copy when it counts; a file with the old bytes arrives before anything is written."""
    world = make_world()
    await world.add("a")
    alone = await world.vrid("a")
    world.change("a")
    await world.save("a")
    run, world.queue = world.queue, []

    async def join() -> None:
        queued, world.queue = world.queue, []
        await asyncio.create_task(world.add("b", OLD))
        world.queue.extend(queued)

    world.before_write = join
    for event in run:
        await world.deliver(event)
    assert world.before_write is None, "the file joined while the run was writing"
    await world.drain()
    await world.assert_serves("a", "secondversion")
    await world.assert_serves("b", "firstversion")
    assert await world.vrid("a") == alone
    assert await world.vrid("b") != alone


@pytest.mark.parametrize("how", ["on_new_records", "on_record_content_update"])
async def test_an_edit_saved_while_the_file_is_being_indexed_is_indexed_after_it(make_world, how: str) -> None:
    """The edit's event waits for the run it came into, and then finds the record marked COMPLETED by that run."""
    world = make_world()
    await world.add("a", b"shared words of the file\n\nthe text before both edits")
    world.change("a", OLD)
    await world.save("a")
    run, world.queue = world.queue, []

    async def edit() -> None:
        world.change("a")
        await asyncio.create_task(world.save("a", how))

    world.before_write = edit
    for event in run:
        await world.deliver(event)
    assert world.before_write is None, "the edit came while the run was writing"
    overtaken = await world.node("a")
    assert overtaken["indexingStatus"] == ProgressStatus.COMPLETED.value
    assert overtaken["indexedRevisionId"] != overtaken["externalRevisionId"] == world.rev["a"]

    edits = list(world.queue)
    assert len(edits) == 1
    await world.drain()
    await world.assert_serves("a", "secondversion")
    assert (await world.node("a"))["indexedRevisionId"] == world.rev["a"]

    async def again() -> None:
        pytest.fail("the same event, sent again, indexes nothing")

    world.before_write = again
    world.publish(edits[0]["type"], edits[0]["payload"])
    await world.drain()
    await world.assert_serves("a", "secondversion")


@pytest.mark.parametrize("how", ["on_new_records", "on_record_content_update"])
async def test_an_edit_that_makes_the_file_equal_to_another_names_its_revision(make_world, how: str) -> None:
    """It takes the other file's copy. Without its own revision on it, each later event of that revision would run again."""
    world = make_world()
    await world.add("a", OLD)
    await world.add("b", NEW)
    world.change("a", NEW)
    await world.save("a", how)
    await world.drain()
    assert await world.vrid("a") == await world.vrid("b")
    await world.assert_serves("a", "secondversion")
    node = await world.node("a")
    assert node["indexingStatus"] == ProgressStatus.COMPLETED.value
    assert node["indexedRevisionId"] == node["externalRevisionId"] == world.rev["a"]


async def test_an_attach_that_read_its_twin_first_is_counted(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file reads its twin under the copy's guard and writes its id later: the changed twin waits for that guard."""
    world = make_world()
    await world.add("a")
    shared = await world.vrid("a")
    read, go = asyncio.Event(), asyncio.Event()
    attach = world.events._attach_to_finished_twin

    async def held(*args: object, **kwargs: object) -> None:
        read.set()
        await go.wait()
        await attach(*args, **kwargs)

    monkeypatch.setattr(world.events, "_attach_to_finished_twin", held)
    joining = asyncio.create_task(world.add("b", OLD))
    await asyncio.wait_for(read.wait(), 30)
    world.queue.clear()
    world.change("a")
    await world.save("a")
    run = asyncio.create_task(world.drain())
    done, _ = await asyncio.wait({run}, timeout=3)
    go.set()
    await joining
    await run
    await _assert_a_has_its_own_copy(world, shared, "b")
    assert not done, "the changed file's run waits for the attach"


async def test_a_release_holds_the_copy_until_the_waiting_files_have_it(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A release has chosen the waiting files and not written them yet: the changed file's run must not rewrite the copy
    they are about to get."""
    world = make_world()
    await world.add("a")
    shared = await world.vrid("a")
    await world.add("b")
    with for_org(world.org, job="wait"):
        await world.graph.update_node(world.ids["b"], RECORDS, {
            "indexingStatus": ProgressStatus.QUEUED.value, "virtualRecordId": None,
        })
    copies = QueuedCopies(world.graph, None, logger)
    copies.bind(AsyncMock())
    chosen, go = asyncio.Event(), asyncio.Event()
    write = world.graph.batch_update_nodes

    async def release() -> None:
        with for_org(world.org, job="release"):
            await copies.release([world.ids["a"]])

    async def paused(*args: object, **kwargs: object) -> object:
        # the release's first write, between its read of the waiting files and their promotion, on every store
        if asyncio.current_task() is releasing and not go.is_set():
            chosen.set()
            await go.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(world.graph, "batch_update_nodes", paused)
    releasing = asyncio.create_task(release())
    await asyncio.wait_for(chosen.wait(), 30)
    world.change("a")
    await world.save("a")
    run = asyncio.create_task(world.drain())
    done, _ = await asyncio.wait({run}, timeout=3)
    go.set()
    await releasing
    await run
    await _assert_a_has_its_own_copy(world, shared, "b")
    assert not done, "the changed file's run waits for the release"


async def test_a_failed_holder_read_fails_the_event(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    world.change("a")
    await world.save("a")
    lookup = world.graph.get_records_by_virtual_record_id
    failed: list[dict[str, Any]] = []

    async def down(*args: object, **kwargs: object) -> list[str]:
        if kwargs.get("raise_on_error") and not failed:
            failed.append(kwargs)
            raise ConnectionError("graph down")
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(world.graph, "get_records_by_virtual_record_id", down)
    event = world.queue.pop(0)
    await world.deliver(event)
    assert failed, "the holders were read"
    assert world.queue == [event], "the event is retried"
    assert _marks(world.blob.content[(world.org, shared)]) == {"firstversion"}
    await world.drain()
    await _assert_a_has_its_own_copy(world, shared, "b")


async def test_a_holder_read_that_keeps_timing_out_ends_the_file_failed_on_its_old_text(
    make_world, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = make_world()
    shared = await _twins(world, "a", "b")
    world.change("a")
    await world.save("a")
    lookup = world.graph.get_records_by_virtual_record_id

    async def times_out(*args: object, **kwargs: object) -> list[str]:
        if kwargs.get("raise_on_error"):
            raise TimeoutError("canceling statement due to statement timeout")
        return await lookup(*args, **kwargs)

    event = world.queue[0]
    with monkeypatch.context() as patched:
        patched.setattr(world.graph, "get_records_by_virtual_record_id", times_out)
        await world.drain()
    assert event["attempts"] == 3  # MAX_DELIVERY_ATTEMPTS, as the world's broker delivers
    node = await world.node("a")
    assert (node["indexingStatus"], node["virtualRecordId"]) == (ProgressStatus.FAILED.value, shared)
    assert _marks(world.blob.content[(world.org, shared)]) == {"firstversion"}
    await world.assert_serves("b", "firstversion")
    await world.assert_serves("a", "firstversion", status=ProgressStatus.FAILED)


async def test_a_copy_released_to_waiting_files_is_read_again_under_its_guard(make_world, monkeypatch: pytest.MonkeyPatch) -> None:
    """A release reads its record, then the record changes and a file with the new bytes starts waiting for it: the release
    must not hand that file the copy of the old bytes."""
    world = make_world()
    await world.add("a")
    read, go = asyncio.Event(), asyncio.Event()

    async def after_the_first_read() -> bool:
        read.set()
        await go.wait()
        return False

    copies = QueuedCopies(world.graph, None, logger)
    copies.bind_named_entities_enabled(after_the_first_read)

    async def release() -> None:
        with for_org(world.org, job="release"):
            await copies.release([world.ids["a"]])

    releasing = asyncio.create_task(release())
    await read.wait()
    world.change("a")
    await world.save("a")
    # The release runs after the run has read what it needs to choose its copy and before it writes: at the holder count,
    # or, in code that does not count holders, after the duplicate check.
    step = "_held_by_another_record" if hasattr(world.events, "_held_by_another_record") else "_check_duplicate_by_md5"
    taken = getattr(world.events, step)

    async def release_first(*args: object, **kwargs: object) -> object:
        record = args[1].get("_key") or args[1].get("id") if step == "_check_duplicate_by_md5" else args[0]
        if record == world.ids["a"] and not go.is_set():
            run, world.queue = world.queue, []
            await asyncio.create_task(world.add("b", NEW))
            world.queue.extend(run)
            go.set()
            await releasing
        return await taken(*args, **kwargs)

    monkeypatch.setattr(world.events, step, release_first)
    await world.drain()
    assert go.is_set(), ("the release ran while the change was being indexed", world.errors[-1:])
    await world.assert_serves("a", "secondversion")
    await world.assert_serves("b", "secondversion")


@pytest.mark.parametrize("files", [("a",), ("a", "b")], ids=["alone", "shared"])
async def test_holder_reads_per_run(make_world, files: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    """A first index does not count holders; a changed file counts them once. The graph calls of each run are printed."""
    world = make_world()
    counted: list[str] = []
    calls: collections.Counter[str] = collections.Counter()
    held = getattr(world.events, "_held_by_another_record", None)  # absent: only the printed numbers mean something

    async def counting(record_id: str, *args: object, **kwargs: object) -> bool:
        counted.append(record_id)
        return await held(record_id, *args, **kwargs)

    if held is not None:
        monkeypatch.setattr(world.events, "_held_by_another_record", counting)
    for name in dir(world.graph):
        method = getattr(world.graph, name)
        if not name.startswith("_") and inspect.iscoroutinefunction(method):
            async def call(*args: object, _name: str = name, _method: object = method, **kwargs: object) -> object:
                calls[_name] += 1
                return await _method(*args, **kwargs)

            monkeypatch.setattr(world.graph, name, call)
    for name in files:
        await world.add(name)
    calls.clear()
    await world.add("x", b"a file of its own")
    print(f"first index: {sum(calls.values())} graph calls, {calls['get_records_by_virtual_record_id']} holder lookups")
    assert counted == []
    world.change("a")
    await world.save("a", "on_record_content_update")
    calls.clear()
    change = {**world.queue[0], "payload": dict(world.queue[0]["payload"])}
    with patch.object(world.events, "_release_abandoned_vrid", AsyncMock()):
        await world.drain()
    print(f"update: {sum(calls.values())} graph calls, {calls['get_records_by_virtual_record_id']} holder lookups")
    assert counted == [world.ids["a"]]

    async def pays(what: str, send: Callable[[], Awaitable[None]]) -> None:
        counted.clear()
        calls.clear()
        await send()
        events = [e["type"] for e in world.queue]
        await world.drain()
        print(f"{what}: events {events}, holders counted {len(counted)} times, {calls['get_records_by_virtual_record_id']} holder lookups")

    async def redeliver() -> None:
        world.queue.append(change)

    world.change("a", b"# Report\n\nthirdversion only.\n")
    await pays("changed file saved again as a new record", lambda: world.save("a"))
    assert counted == [world.ids["a"]]
    await pays("unchanged file saved again", lambda: world.save("a"))
    await pays("unchanged file sent as an update", lambda: world.save("a", "on_record_content_update"))
    await pays("the change delivered again", redeliver)


async def test_the_holder_lookup_seeks_an_index(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run that may rewrite an existing virtual record asks who holds it, so the lookup must not read every record."""
    run, neo = uuid.uuid4().hex[:8], isinstance(graph, Neo4jProvider)
    client = graph.client if neo else graph.http_client
    name = "execute_query" if neo else "execute_aql"
    real, sent = getattr(client, name), []

    async def spy(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        sent.append((query, args, kwargs))
        return await real(query, *args, **kwargs)

    await _seed(graph, run)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(client, name, spy)
            holders = await graph.get_records_by_virtual_record_id(f"{run}-v7", raise_on_error=True, visibility=RecordVisibility.ALL)
        assert holders == [f"{run}-bulk-7"]
        [(query, args, kwargs)] = sent
        if neo:
            async with client.driver.session(database=client.database) as session:
                plan = (await (await session.run(f"EXPLAIN {query}", kwargs["parameters"])).consume()).plan
            found, seeks = [], []
            todo = [plan]
            while todo:
                node = todo.pop()
                found.append(node["operatorType"].split("@")[0])
                seeks += [node["args"]["Details"]] if "IndexSeek" in found[-1] else []
                todo += node.get("children", [])
        else:
            session = await client._get_session()
            async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                                    json={"query": query, "bindVars": args[0]}) as resp:
                nodes = (await resp.json())["plan"]["nodes"]
            found = [n["type"] for n in nodes]
            seeks = [str(i["fields"]) for n in nodes for i in n.get("indexes", [])]
        assert not {"NodeByLabelScan", "AllNodesScan", "EnumerateCollectionNode"} & set(found), found
        for field in ("virtualRecordId", "pendingVirtualRecordId"):  # one index for each arm of the lookup
            assert field in " ".join(seeks), (field, seeks)
    finally:
        await _unseed(graph, run)
