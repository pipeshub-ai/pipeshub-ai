"""A same-collection copy is found by its own reader through real search while its twin's enrichment is blocked.

The world of ``test_duplicate_searchable_while_classifying_e2e.py``: U1 owns 30 twins on connector K1, U2 owns their
copies on K2 (the same connector type), U3 reads nothing. 10 copies attach to a finished twin
(``EventProcessor._check_duplicate_by_md5``), 10 wait QUEUED and are promoted (``QueuedCopies.release``), 10 twins have
no copy. Every twin is COMPLETED with extraction QUEUED, so classify and entities never run.

Unlike that test, nothing on the search path is a stand-in:
- each twin's points are in a real Qdrant, with the payload indexing writes (``vector_point_payload`` under the
  membership the graph resolves for the twin), before any copy attaches;
- the attach and the promotion call the real ``IndexingPipeline.sync_vector_membership`` over the real Qdrant service;
- each user searches through ``RetrievalService.search_with_filters`` with the real graph provider and Qdrant (only the
  embedder is fake), and through the grep surface (``execute_pattern_match_pipeline`` and
  ``merge_pattern_match_results``) over a temp records directory holding the twins' stored files;
- the knowledge-graph lookup is the entity filter of the same search (``EntityFilterResolver`` over the real graph).

Each copy is checked at the record level: U2's hit is the copy's record id, U1's is the twin's, U3 gets neither.

  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \
    QDRANT_IT_HOST=localhost QDRANT_IT_PORT=6343 \
    pytest tests/integration/test_duplicate_copies_found_by_real_search_e2e.py -m integration

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD, QDRANT_IT_HOST, QDRANT_IT_PORT (REST).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as retrieval
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.service import config_node_constants
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core import org_context
from app.events.events import EventProcessor
from app.models.entities import FileRecord, RecordType
from app.modules.indexing.run import IndexingPipeline
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import Mention, NamedEntity
from app.modules.named_entities.graph_writer import NamedEntityGraphWriter
from app.modules.named_entities.keys import named_entity_key
from app.modules.named_entities.resolution import ResolvedEntity
from app.modules.pipeline.duplicates import QueuedCopies
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.vector_db.collection_locator import StaticCollectionLocator
from app.services.vector_db.membership import (
    reset_membership_context,
    resolve_virtual_record_state,
    set_membership_context,
    vector_point_payload,
)
from app.services.vector_db.models import CollectionConfig, SparseVector, VectorPoint
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.utils.pattern_match import (
    execute_pattern_match_pipeline,
    merge_pattern_match_results,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import connect_arango, connect_neo4j
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# The world writes the membership arrays to reach the container path, which needs SEARCH_CONTAINER_FILTER=on.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.usefixtures("container_filter_on")]

qdrant_client = pytest.importorskip("qdrant_client")
from app.services.vector_db.qdrant.config import QdrantConfig  # noqa: E402
from app.services.vector_db.qdrant.qdrant import QdrantService  # noqa: E402

ARANGO_DB = "duplicate_copies_found_by_real_search_e2e"
logger = logging.getLogger("duplicate-copies-real-search-it")

ATTACHED, PROMOTED, ALONE = 10, 10, 10
COMPLETED = ProgressStatus.COMPLETED.value
DIM = 4
QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0]
SPARSE = SparseVector([3, 7], [1.0, 1.0])
GREP_TOKEN = "zebracornquartz"


@dataclass
class _File:
    kind: str
    twin_id: str
    vrid: str
    content: bytes
    entity: str
    copy_id: str | None = None


@dataclass
class _World:
    graph: IGraphDBProvider
    vectors: QdrantService
    collection: str
    pipeline: IndexingPipeline
    org_id: str
    owner1: str
    owner2: str
    nobody: str
    k1: str
    k2: str
    home: str
    with_entities: bool
    files: dict[str, _File] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    ids: list[str] = field(default_factory=list)

    def copies(self) -> list[_File]:
        return [f for f in self.files.values() if f.copy_id]


def _qdrant() -> QdrantService:
    host = it_backends.endpoint("QDRANT_IT_HOST")
    port = int(os.environ.get("QDRANT_IT_PORT", "6343"))
    return QdrantService(QdrantConfig.from_dict({"host": host, "port": port, "prefer_grpc": False}))


def _record(w: _World, record_id: str, name: str, connector_id: str, status: str) -> FileRecord:
    return FileRecord(
        id=record_id, org_id=w.org_id, record_name=f"{name}.txt", record_type=RecordType.FILE,
        external_record_id=f"ext-{record_id}", version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GOOGLE_DRIVE, connector_id=connector_id, mime_type="text/plain",
        weburl=f"https://source.example/{record_id}", indexing_status=status, is_file=True, extension="txt",
        size_in_bytes=64,
    )


@pytest.fixture(autouse=True)
def named_entities_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def enabled(_config_service: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", enabled)


# The PostgreSQL leg is graph_db/postgres/test_duplicate_copies_found_by_real_search_pg.py (it reuses this module's world and tests
# with the backend fixed to postgres, and runs in pg-runtime, which has the database and a Qdrant service).
_BACKENDS = ["neo4j", "arango"]


@pytest.fixture(params=_BACKENDS)
async def backend(request: pytest.FixtureRequest) -> str:
    return request.param


async def _connect_postgres(monkeypatch: pytest.MonkeyPatch) -> IGraphDBProvider:
    """The PostgreSQL graph provider over a migrated database (``PG_CORE_URL``), as the graph_db/postgres tests build it."""
    from app.core.db import DbConfig, KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    os.environ["PG_CORE_URL"]  # KeyError when unset: the caller reports the store unavailable
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    monkeypatch.setenv("PG_KG_SHADOW_SAMPLE", "0")
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    provider = PostgresGraphProvider(logging.getLogger("pg-graph"), db)

    async def disconnect() -> None:
        await db.close()

    provider.disconnect = disconnect  # type: ignore[method-assign]
    provider._it_db = db  # type: ignore[attr-defined]
    return provider


async def _make_world(backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path, *, with_entities: bool) -> AsyncIterator[_World]:
    async with contextlib.AsyncExitStack() as cleanup:
        variable = {"neo4j": "NEO4J_IT_URI", "arango": "ARANGO_IT_URL", "postgres": "PG_CORE_URL"}[backend]
        vectors = _qdrant()
        try:
            await vectors.connect()
            await vectors.get_collections()
        except Exception as exc:
            it_backends.unavailable("QDRANT_IT_HOST", exc)
        cleanup.push_async_callback(vectors.disconnect)
        try:
            if backend == "postgres":
                graph = await _connect_postgres(monkeypatch)
            else:
                graph = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            it_backends.unavailable(variable, exc)
        cleanup.push_async_callback(graph.disconnect)

        suffix = uuid.uuid4().hex[:10]
        collection = f"dupsearch_{suffix}"
        await vectors.create_collection(collection, CollectionConfig(embedding_size=DIM, enable_sparse=True))

        async def drop_collection() -> None:
            with contextlib.suppress(Exception):
                await vectors.delete_collection(collection)

        cleanup.push_async_callback(drop_collection)

        registry = MagicMock()
        registry.strategy = SingleCollectionStrategy()
        registry.list_managed_collections = AsyncMock(return_value=[])
        pipeline = IndexingPipeline(logger, MagicMock(), graph, registry, vectors)
        # The collection is this run's own; the single strategy would name the shared "records".
        pipeline.collection_locator = StaticCollectionLocator([collection])

        home = str(tmp_path / "home")
        os.makedirs(home)
        monkeypatch.setenv("HOME", home)

        w = _World(
            graph=graph, vectors=vectors, collection=collection, pipeline=pipeline, org_id=uuid.uuid4().hex[:24] if backend == "postgres" else f"org-dupsearch-{suffix}",  # PostgreSQL checks the org id format

            owner1=f"u1-{suffix}", owner2=f"u2-{suffix}", nobody=f"u3-{suffix}", k1=f"drive1-{suffix}",
            k2=f"drive2-{suffix}", home=home, with_entities=with_entities,
        )
        cleanup.push_async_callback(_remove, w)
        with org_context.for_org(w.org_id, job="duplicate-copies-real-search-it"):
            await _seed(w)
            yield w


@pytest.fixture
async def world(backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path) -> AsyncIterator[_World]:
    async for w in _make_world(backend, monkeypatch, tmp_path, with_entities=False):
        yield w


@pytest.fixture
async def world_with_twin_entities(backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path) -> AsyncIterator[_World]:
    async for w in _make_world(backend, monkeypatch, tmp_path, with_entities=True):
        yield w


async def _seed(w: _World) -> None:
    g = w.graph
    now = get_epoch_timestamp_in_ms()
    for user in (w.owner1, w.owner2, w.nobody):
        w.keys[user] = f"key-{user}"
        w.ids.append(w.keys[user])
    await g.batch_upsert_nodes(
        [{"id": w.keys[u], "userId": u, "orgId": w.org_id, "email": f"{u}@example.com", "fullName": u,
          "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now}
         for u in (w.owner1, w.owner2, w.nobody)],
        collection=CollectionNames.USERS.value,
    )
    await g.batch_upsert_nodes(
        [{"id": k, "orgId": w.org_id, "name": "Drive", "type": "Drive", "appGroup": "Google Workspace",
          "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now,
          "vectorMembershipBackfilled": True} for k in (w.k1, w.k2)],
        collection=CollectionNames.APPS.value,
    )
    w.ids += [w.k1, w.k2]
    # The org->app edge is how the grep surface lists the connectors it searches.
    await g.batch_upsert_nodes([{"id": w.org_id, "name": "Dup search IT", "accountType": "individual", "isActive": True,
                                 "createdAtTimestamp": now, "updatedAtTimestamp": now}], CollectionNames.ORGS.value)
    await g.batch_create_edges(
        [{"from_id": w.org_id, "from_collection": CollectionNames.ORGS.value, "to_id": k,
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": now} for k in (w.k1, w.k2)],
        CollectionNames.ORG_APP_RELATION.value,
    )
    w.ids.append(w.org_id)
    kinds = ["attached"] * ATTACHED + ["promoted"] * PROMOTED + ["alone"] * ALONE
    twins, copies = [], []
    for index, kind in enumerate(kinds):
        name = f"{kind}-{index}"
        # A uuid, as indexing mints: the grep surface reads the vrid back from ``record_<vrid>.json``.
        f = _File(kind=kind, twin_id=f"twin-{index}-{uuid.uuid4().hex[:8]}", vrid=str(uuid.uuid4()),
                  content=f"file {index} {w.org_id} {GREP_TOKEN}{kind}".encode(), entity=f"Acmeco{index}x{w.org_id[-6:]}")
        w.files[name] = f
        status = ProgressStatus.IN_PROGRESS.value if kind == "promoted" else COMPLETED
        twins.append(_record(w, f.twin_id, name, w.k1, status))
        w.ids.append(f.twin_id)
        if kind != "alone":
            f.copy_id = f"copy-{index}-{uuid.uuid4().hex[:8]}"
            copies.append(_record(w, f.copy_id, f"{name}-copy", w.k2, ProgressStatus.QUEUED.value))
            w.ids.append(f.copy_id)
    await g.batch_upsert_records(twins + copies)

    def edge(user: str, to_id: str, to_collection: str, **extra: object) -> dict:
        return {"from_id": w.keys[user], "from_collection": CollectionNames.USERS.value, "to_id": to_id,
                "to_collection": to_collection, "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}

    await g.batch_create_edges(
        [edge(w.owner1, f.twin_id, CollectionNames.RECORDS.value, role="OWNER", type="USER") for f in w.files.values()]
        + [edge(w.owner2, f.copy_id, CollectionNames.RECORDS.value, role="OWNER", type="USER") for f in w.copies()],
        collection=CollectionNames.PERMISSION.value,
    )
    await g.batch_create_edges(
        [edge(w.owner1, w.k1, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now),
         edge(w.owner2, w.k2, CollectionNames.APPS.value, syncState="COMPLETED", lastSyncUpdate=now)],
        collection=CollectionNames.USER_APP_RELATION.value,
    )
    processor = _processor(w)
    for f in w.files.values():
        md5 = processor._hash_for_dedup(f.content, "FILE", None)
        for record_id in (f.twin_id, f.copy_id):
            if record_id:
                assert await g.update_node(record_id, CollectionNames.RECORDS.value, {"md5Checksum": md5})
        assert await g.update_node(f.twin_id, CollectionNames.RECORDS.value, {
            "virtualRecordId": f.vrid, "hasIndexedCopy": True, "contentRev": f"rev-{f.vrid}",
            "extractionStatus": ProgressStatus.QUEUED.value,
        })
    await _index_twins(w)
    _store_twin_files(w)
    if w.with_entities:
        writer = NamedEntityGraphWriter(g, GraphDataStore(logger, g), logger)
        for f in w.files.values():
            entity = NamedEntity(kind=EntityKind.ORGANIZATION, display_name=f.entity, norm_key=f.entity.casefold(),
                                 mentions=[Mention(block_index=0, char_start=0, char_end=len(f.entity),
                                                   surface=f.entity, extractor="value")])
            key = named_entity_key(w.org_id, entity.kind.value, entity.norm_key)
            await writer.write(w.org_id, f.twin_id, [ResolvedEntity(entity=entity, graph_key=key)])


async def _index_twins(w: _World) -> None:
    """Each twin's points as the vector sink writes them: the membership the graph resolves now, then the payload."""
    points = []
    for index, f in enumerate(w.files.values()):
        state = await resolve_virtual_record_state(w.graph, f.vrid, org_id=w.org_id)
        assert state.connector_ids == [w.k1], (f.vrid, state.connector_ids)
        tokens = set_membership_context(state.connector_ids, state.record_group_ids, state.root_record_group_ids)
        try:
            for block in range(2):
                metadata = {"virtualRecordId": f.vrid, "blockId": f"b{block}", "blockIndex": block, "orgId": w.org_id,
                            "isBlockGroup": False, "blockType": "text", "isBlock": True}
                points.append(VectorPoint(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{f.vrid}/{block}")),
                    dense_vector=[1.0, 0.001 * index + 0.0001 * block, 0.0, 0.0],
                    sparse_vector=SPARSE,
                    payload=vector_point_payload(metadata, f"{f.content.decode()} block {block}"),
                ))
        finally:
            reset_membership_context(tokens)
    await w.vectors.upsert_points(w.collection, points)


def _records_dir(w: _World) -> str:
    return os.path.join(w.home, ".local", "PipesHub", w.org_id, "PipesHub", "records")


def _store_twin_files(w: _World) -> None:
    """The twins' stored content, as the Node storage lays it out (orgId/PipesHub/records/<connector>/.../record_<vrid>.json)."""
    for name, f in w.files.items():
        folder = os.path.join(_records_dir(w), w.k1, name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"record_{f.vrid}.json"), "w") as out:
            json.dump({"virtualRecordId": f.vrid, "blocks": [{"index": 0, "data": f.content.decode()}]}, out)


async def _remove(w: _World) -> None:
    ids = list(w.ids)
    g = w.graph
    if isinstance(g, Neo4jProvider):
        await g.client.execute_query("MATCH (n) WHERE n.id IN $ids OR n.orgId = $o DETACH DELETE n",
                                     parameters={"ids": ids, "o": w.org_id})
        return
    if not isinstance(g, ArangoHTTPProvider):
        db = g._it_db  # type: ignore[attr-defined]
        with org_context.for_org(w.org_id, job="duplicate-copies-real-search-it"):
            await db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", w.org_id), write=True)
            await db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", w.org_id), write=True)
        return
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.IS_OF_TYPE.value,
                  CollectionNames.USER_APP_RELATION.value, CollectionNames.BELONGS_TO.value,
                  CollectionNames.ORG_APP_RELATION.value):
        await g.http_client.execute_aql(
            f"FOR e IN {edges} FILTER PARSE_IDENTIFIER(e._from).key IN @ids OR PARSE_IDENTIFIER(e._to).key IN @ids "
            f"REMOVE e IN {edges}", {"ids": ids},
        )
    with contextlib.suppress(Exception):
        await g.http_client.execute_aql(
            f"FOR e IN {CollectionNames.MENTIONS_ENTITY.value} FILTER e.orgId == @o REMOVE e IN {CollectionNames.MENTIONS_ENTITY.value}",
            {"o": w.org_id},
        )
    for collection in (CollectionNames.RECORDS.value, CollectionNames.FILES.value, CollectionNames.USERS.value,
                       CollectionNames.APPS.value, CollectionNames.ORGS.value, "stageStates", CollectionNames.NAMED_ENTITIES.value,
                       CollectionNames.VALUE_MENTIONS.value):
        with contextlib.suppress(Exception):
            await g.http_client.execute_aql(
                f"FOR d IN {collection} FILTER d._key IN @ids OR d.orgId == @o REMOVE d IN {collection}",
                {"ids": ids, "o": w.org_id},
            )


class _WorldCollection(SingleCollectionStrategy):
    """The write collection is this run's own, as the world's pipeline resolves it: the attach counts the twin's points there."""

    def __init__(self, collection: str) -> None:
        super().__init__()
        self._collection = collection

    def resolve_write_collection(self, ctx: object) -> str:
        return self._collection


async def _stored_head(w: _World, vrid: str, _org_id: str, *, head_only: bool) -> dict[str, str]:
    """Each stored copy of this world is of the content its holders have."""
    assert head_only
    holders = await w.graph.get_records_by_virtual_record_id(vrid, raise_on_error=True)
    return {"md5_hash": (await w.graph.get_document(holders[0], CollectionNames.RECORDS.value))["md5Checksum"]}


def _processor(w: _World) -> EventProcessor:
    host = MagicMock()
    host.indexing_pipeline = w.pipeline
    host.sink_orchestrator.blob_storage.get_actual_content_path = AsyncMock(return_value="stored/path")
    host.sink_orchestrator.blob_storage.get_record_from_storage = partial(_stored_head, w)
    processor = EventProcessor(MagicMock(), host, w.graph, MagicMock(), collection_strategy=_WorldCollection(w.collection))
    # The entity-vector side of an attach (the taxonomy points), not the record search under test.
    processor._sync_entities_for_attached_copy = AsyncMock()  # type: ignore[method-assign]
    return processor


async def _attach_and_promote(w: _World) -> None:
    processor = _processor(w)
    for name, f in w.files.items():
        if f.kind == "attached":
            doc = await w.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
            decision = await processor._check_duplicate_by_md5(f.content, dict(doc))
            assert decision.skip_indexing is True, name
    queued = QueuedCopies(w.graph, None, logger)
    queued.bind(processor.sync_vector_membership)
    queued.bind_named_entities_enabled(AsyncMock(return_value=True))
    for f in w.files.values():
        if f.kind == "promoted":
            assert await w.graph.update_node(
                f.twin_id, CollectionNames.RECORDS.value,
                {"indexingStatus": COMPLETED, "extractionStatus": ProgressStatus.QUEUED.value},
            )
            await queued.release([f.twin_id])


def _retrieval(w: _World) -> retrieval.RetrievalService:
    registry = MagicMock(strategy_name="single")
    registry.resolve_for_query = AsyncMock(return_value=[w.collection])
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={})
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        svc = retrieval.RetrievalService(logger=logger, config_service=config, collection_registry=registry,
                                         vector_db_service=w.vectors, graph_provider=w.graph, blob_store=MagicMock())
    embedder = MagicMock()
    embedder.aembed_query = AsyncMock(return_value=QUERY_VECTOR)
    svc.get_embedding_model_instance = AsyncMock(return_value=embedder)  # type: ignore[method-assign]
    sparse = MagicMock()
    sparse.embed_query = AsyncMock(return_value=SPARSE)
    svc._sparse_embedder = sparse
    return svc


async def _vector_search(w: _World, user: str, filter_groups: dict | None = None) -> tuple[dict[str, set[str]], dict]:
    """vrid -> the record ids this user's search attributed hits to, and the raw response."""
    retrieval._user_cache.clear()
    retrieval.narrow_access_memo.clear()
    out = await _retrieval(w).search_with_filters(queries=["q"], user_id=user, org_id=w.org_id, limit=200,
                                                  filter_groups=filter_groups)
    found: dict[str, set[str]] = {}
    for hit in out.get("searchResults") or []:
        meta = hit.get("metadata") or {}
        found.setdefault(meta.get("virtualRecordId"), set()).add(meta.get("recordId"))
    for vrid, record in (out.get("virtual_to_record_map") or {}).items():
        if record:
            found.setdefault(vrid, set()).add(record.get("_key") or record.get("id"))
    return found, out


async def _grep(w: _World, user: str) -> dict[str, str]:
    """vrid -> the record id the grep surface admits for this user, one grep per kind of file (find_records lists at
    most 20 records of a connector, and K1 holds all 30 stored files)."""
    found: dict[str, str] = {}
    for kind in ("attached", "promoted", "alone"):
        found.update(await _grep_term(w, user, f"{GREP_TOKEN}{kind}"))
    return found


async def _grep_term(w: _World, user: str, term: str) -> dict[str, str]:
    config = AsyncMock()

    async def get_config(key: str, *args: object, **kwargs: object) -> dict:
        if key == config_node_constants.STORAGE.value:
            return {"storageType": "local", "mountName": "PipesHub"}
        return {}

    config.get_config = AsyncMock(side_effect=get_config)
    raw = await execute_pattern_match_pipeline(
        query=term, config_service=config, org_id=w.org_id, user_id=user, graph_provider=w.graph,
        filters=None, logger_instance=logger, max_records_per_connector=200,
    )
    # find_records already keeps only the files whose vrid this user reads; the merge resolves each to a record.
    logger.warning("grep raw for %s %s: %d files", user[:2], term[len(GREP_TOKEN):], len({r["virtual_record_id"] for r in raw}))
    by_vrid: dict[str, dict] = {}
    await merge_pattern_match_results(
        raw_records=raw, virtual_record_id_to_result=by_vrid, user_id=user, org_id=w.org_id, blob_store=MagicMock(),
        graph_provider=w.graph, is_multimodal_llm=False, logger_instance=logger, max_records=200, config_service=config,
    )
    return {vrid: rec.get("_key") or rec.get("id") for vrid, rec in by_vrid.items()}


def _tally(w: _World, seen: dict[str, Any], owner: str) -> dict[str, int]:
    counts = {"attached": 0, "promoted": 0}
    for f in w.copies():
        got = seen.get(f.vrid)
        ids = got if isinstance(got, set) else ({got} if got else set())
        if owner == "copy" and ids == {f.copy_id}:
            counts[f.kind] += 1
    return counts


async def test_copies_are_found_by_their_reader_in_real_vector_search_and_grep(world: _World) -> None:
    w = world
    with org_context.for_org(w.org_id, job="duplicate-copies-real-search-it"):
        await _attach_and_promote(w)
        for f in w.copies():
            copy = await w.graph.get_document(f.copy_id, CollectionNames.RECORDS.value)
            assert copy["indexingStatus"] == COMPLETED and copy["virtualRecordId"] == f.vrid, f.kind
            assert copy["extractionStatus"] == ProgressStatus.NOT_STARTED.value, f.kind  # enrichment has not run

        mine, mine_out = await _vector_search(w, w.owner2)
        theirs, theirs_out = await _vector_search(w, w.owner1)
        stranger, stranger_out = await _vector_search(w, w.nobody)
        logger.warning("vector search U2=%s U1=%s U3=%s", _tally(w, mine, "copy"), len(theirs), len(stranger))
        problems: list[str] = []
        for name, f in w.files.items():
            if theirs.get(f.vrid) != {f.twin_id}:
                problems.append(f"{name}: U1's vector search gave {theirs.get(f.vrid)}, expected the twin {f.twin_id}")
            if f.vrid in stranger:
                problems.append(f"{name}: U3's vector search returned {stranger[f.vrid]}")
            if f.copy_id is None:
                if f.vrid in mine:
                    problems.append(f"{name}: U2 found a file with no copy: {mine[f.vrid]}")
            elif mine.get(f.vrid) != {f.copy_id}:
                problems.append(f"{name}: U2's vector search gave {mine.get(f.vrid)}, expected the copy {f.copy_id}")
        assert not problems, (problems, mine_out.get("message"), mine_out.get("status"))
        assert stranger_out.get("searchResults") in (None, [])

        grep_mine = await _grep(w, w.owner2)
        grep_theirs = await _grep(w, w.owner1)
        grep_stranger = await _grep(w, w.nobody)
        logger.warning("grep U2=%s U1=%d U3=%d", _tally(w, grep_mine, "copy"), len(grep_theirs), len(grep_stranger))
        for name, f in w.files.items():
            assert grep_theirs.get(f.vrid) == f.twin_id, (name, "U1 grep", grep_theirs.get(f.vrid))
            assert f.vrid not in grep_stranger, (name, "U3 grep", grep_stranger.get(f.vrid))
            if f.copy_id is None:
                assert f.vrid not in grep_mine, (name, "U2 grep", grep_mine.get(f.vrid))
            else:
                assert grep_mine.get(f.vrid) == f.copy_id, (name, "U2 grep", grep_mine.get(f.vrid))

        # The KG entity lookup has nothing to find yet: the twin's entities stage has not run, so no record of this
        # world, twin or copy, mentions an entity. Owed, not missing: the copy carries the entities-owed marker.
        f = next(iter(w.copies()))
        found, out = await _vector_search(
            w, w.owner2, {"entityFilters": {"kinds": ["organization"], "name": f.entity}})
        assert not found, (found, out.get("message"))


async def test_copies_are_found_through_the_entity_filter_once_the_twin_has_entities(world_with_twin_entities: _World) -> None:
    """The twin's entities exist (its classify is still blocked): the KG lookup finds the copy for its own reader."""
    w = world_with_twin_entities
    with org_context.for_org(w.org_id, job="duplicate-copies-real-search-it"):
        await _attach_and_promote(w)
        counts = {"attached": 0, "promoted": 0}
        problems: list[str] = []
        for name, f in w.files.items():
            flt = {"entityFilters": {"kinds": ["organization"], "name": f.entity}}
            mine, _ = await _vector_search(w, w.owner2, flt)
            theirs, _ = await _vector_search(w, w.owner1, flt)
            stranger, _ = await _vector_search(w, w.nobody, flt)
            if theirs.get(f.vrid) != {f.twin_id}:
                problems.append(f"{name}: U1 entity lookup gave {theirs}")
            if stranger:
                problems.append(f"{name}: U3 entity lookup gave {stranger}")
            if f.copy_id is None:
                if mine:
                    problems.append(f"{name}: U2 entity lookup gave {mine} for a file with no copy")
                continue
            if mine == {f.vrid: {f.copy_id}}:
                counts[f.kind] += 1
            else:
                problems.append(f"{name}: U2 entity lookup gave {mine}, expected the copy {f.copy_id}")
            mentions = await w.graph.get_named_entities_for_record(f.copy_id)
            logger.warning("copy %s (%s) own mentions: %d", f.copy_id, f.kind, len(mentions))
        logger.warning("entity lookup U2 found copies: %s", counts)
        assert not problems, problems
