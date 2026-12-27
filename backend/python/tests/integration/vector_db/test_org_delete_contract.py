"""An org's vectors on a real Qdrant and a real pgvector: ``delete_org_vectors`` leaves ``count_org_vectors`` at 0 and
the other org untouched.

Two orgs, each with record points and entity points. In a shared collection only the org's points go; a collection
named for the org is dropped whole. The registry is the real one (manifest in memory); the entity store is the real
one with a stub embedder (no model download).

Qdrant: QDRANT_HOST, QDRANT_PORT (QDRANT_PREFER_GRPC=false talks REST to that port). pgvector: the throwaway cluster of
tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), as the other pgvector suites use. ``CLEANUP_CONTRACT_SCALE=big`` writes ``CLEANUP_CONTRACT_BIG_POINTS`` record points (default 300000) across the two orgs.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.transformers.entity_vectorstore import EntityVectorStore
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.models import CollectionConfig, DistanceMetric, VectorPoint
from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.cleanup_contract.world import scale_from_env
from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.support.embedding_config import config_service as embedding_config_service
from tests.support.vector_db import make_config_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

SCALE = scale_from_env()
pytestmark = [pytest.mark.integration, pytest.mark.timeout(7200 if SCALE.big else 600)]
logger = logging.getLogger("org-delete-contract")
DIM = 8
MODEL = "stub:hash:8"


def _orgs() -> tuple[str, str]:
    """Two fresh org ids: an org's embedding space outlives a run on a kept database."""
    return uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]


class _Shared(SingleCollectionStrategy):
    """Every org in one collection of this test's own name."""

    def __init__(self, name: str) -> None:
        self._name = name

    def resolve_write_collection(self, ctx: RecordContext) -> str:
        return self._name


class _PerOrg(_Shared):
    """A collection per org, named after it."""

    def resolve_write_collection(self, ctx: RecordContext) -> str:
        return f"{self._name}_{ctx.org_id}"


class _StubEmbeddings:
    def embed_query(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.casefold().encode()).digest()
        raw = [b / 255.0 - 0.5 for b in digest[:DIM]]
        norm = sum(x * x for x in raw) ** 0.5 or 1.0
        return [x / norm for x in raw]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]


def _registry(svc: IVectorDBService, strategy: SingleCollectionStrategy) -> CollectionRegistry:
    return CollectionRegistry(
        vector_db_service=svc, strategy=strategy,
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size, distance_metric=DistanceMetric.COSINE),
        manifest_store=CollectionManifestStore(make_config_service(), MagicMock()), logger=logger,
    )


def _points(org: str, n: int, tag: str, model: str = MODEL) -> list[VectorPoint]:
    return [VectorPoint(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}/{org}/{i}")),
                        dense_vector=[1.0 if j == i % DIM else 0.0 for j in range(DIM)],
                        payload={"page_content": f"p{i}", "metadata": {"orgId": org, "virtualRecordId": f"vr-{org}-{i}",
                                                                      "blockId": str(i), "embeddingModel": model}})
            for i in range(n)]


async def _outside_org(coro: Any) -> Any:  # noqa: ANN401
    """Catalog writes (a collection made or dropped) run outside every org, as the jobs role does them."""
    return await asyncio.create_task(coro, context=contextvars.Context())


async def _entities(svc: IVectorDBService, name: str) -> EntityVectorStore:
    store = EntityVectorStore(logger=logger, config_service=embedding_config_service(), vector_db_service=svc,
                              collection_name=name)

    async def stub(embedding_configs: list | None = None) -> None:
        store._dense_embeddings = _StubEmbeddings()
        store._embedding_size = DIM
        store._model_id = MODEL

    store._init_embeddings = stub  # type: ignore[method-assign]
    await _outside_org(store._ensure_initialized())
    return store


def _entity(org: str, i: int) -> EntityRecord:
    return EntityRecord(entity_id=f"t{i}", entity_type=EntityType.TOPIC, name=f"Topic {i} {org[:4]}", org_id=org,
                        type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE, connector_ids=["c1"])


async def _entity_points(svc: IVectorDBService, store: EntityVectorStore, org: str) -> int:
    name = await store.existing_collection(org)
    if name is None:
        return 0
    flt = await svc.filter_collection(must={"metadata.orgId": org})
    return len((await svc.scroll(name, flt, 100, with_payload=["metadata.orgId"])).points)


def _timing(store: str, case: str, seconds: dict[str, float], points: int) -> None:
    path = os.environ.get("CLEANUP_CONTRACT_TIMINGS")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"backend": store, "scenario": case, "scale": SCALE.name, "points": points,
                                "seconds": {k: round(v, 3) for k, v in seconds.items()}}) + "\n")


class _OrgDeleteContract:
    store: str

    async def _upsert(self, svc: IVectorDBService, name: str, org: str, n: int, tag: str, model: str = MODEL) -> None:
        points = _points(org, n, tag, model)
        for i in range(0, len(points), 1000):
            await svc.upsert_points(name, points[i:i + 1000])

    async def test_a_shared_collection_loses_only_the_orgs_points(self, vector_service: IVectorDBService) -> None:
        A, B = _orgs()
        tag = f"oc_{uuid.uuid4().hex[:8]}"
        registry = _registry(vector_service, _Shared(tag))
        entities = await _entities(vector_service, f"{tag}_ent")
        n = SCALE.points // 2 if SCALE.big else 5
        t: dict[str, float] = {}
        try:
            name = await _outside_org(registry.ensure_collection(RecordContext(org_id=A, embedding_model=MODEL), DIM))
            start = time.perf_counter()
            # An org holds one embedding space: its record points carry the model the entity store writes with.
            model = await entities.embedding_fingerprint()
            for org in (A, B):
                await self._upsert(vector_service, name, org, n, tag, model)
                await entities.upsert_entities_batch([_entity(org, i) for i in range(3)])
            t["build"] = time.perf_counter() - start
            assert [await _entity_points(vector_service, entities, org) for org in (A, B)] == [3, 3], "entities not written"
            assert await count_org_vectors(A, registry, vector_service, entities) > 0, "nothing of A was written"
            before_b = await count_org_vectors(B, registry, vector_service, entities)
            start = time.perf_counter()
            await delete_org_vectors(logger, A, registry, vector_service, entities)
            t["delete"] = time.perf_counter() - start
            start = time.perf_counter()
            assert await count_org_vectors(A, registry, vector_service, entities) == 0
            t["count"] = time.perf_counter() - start
            assert await count_org_vectors(B, registry, vector_service, entities) == before_b, "B lost points"
            assert [await _entity_points(vector_service, entities, org) for org in (A, B)] == [0, 3]
            assert await vector_service.collection_exists(name), "the shared collection was dropped"
        finally:
            _timing(self.store, "shared_collection", t, 2 * n)
            for c in (tag, f"{tag}_ent"):
                await _outside_org(vector_service.delete_collection(c))

    async def test_an_orgs_own_collection_is_dropped_whole(self, vector_service: IVectorDBService) -> None:
        A, B = _orgs()
        tag = f"oc_{uuid.uuid4().hex[:8]}"
        registry = _registry(vector_service, _PerOrg(tag))
        names: dict[str, str] = {}
        try:
            for org in (A, B):
                names[org] = await _outside_org(
                    registry.ensure_collection(RecordContext(org_id=org, embedding_model=MODEL), DIM))
                await self._upsert(vector_service, names[org], org, 5, tag)
            await _outside_org(delete_org_vectors(logger, A, registry, vector_service, None))
            assert not await vector_service.collection_exists(names[A]), "A's own collection is still there"
            assert await count_org_vectors(A, registry, vector_service, None) == 0
            assert await vector_service.collection_exists(names[B])
            assert await count_org_vectors(B, registry, vector_service, None) == 5, "B lost points"
        finally:
            for name in names.values():
                await _outside_org(vector_service.delete_collection(name))


class _RecordIndexEraseContract:
    """The record index sits outside the registry: an org's erase still deletes its documents there and its residual
    count sees them. A store with no record index has none to erase."""

    async def test_the_erase_deletes_the_orgs_record_index_documents_and_counts_them(
        self, vector_service: IVectorDBService,
    ) -> None:
        from app.services.vector_db.record_index import RecordIndexDocument

        index = vector_service.record_index()
        A, B = _orgs()
        registry = _registry(vector_service, _Shared(f"oc_{uuid.uuid4().hex[:8]}"))
        if index is None:
            assert await count_org_vectors(A, registry, vector_service, None) == 0
            await delete_org_vectors(logger, A, registry, vector_service, None)
            return
        collection = getattr(index, "_collection", "")
        made = not await vector_service.collection_exists(collection)
        try:
            await _outside_org(index.ensure_collection())
            for org, n in ((A, 4), (B, 3)):
                docs = [RecordIndexDocument(org, f"r{i}", 1, "c1", "JIRA", "TICKET", ["status=DONE"]) for i in range(n)]
                assert (await index.upsert(docs, fence=1)).completed
            assert await count_org_vectors(A, registry, vector_service, None) == 4
            await delete_org_vectors(logger, A, registry, vector_service, None)
            assert await count_org_vectors(A, registry, vector_service, None) == 0
            assert await index.count_org(A) == 0
            assert await index.count_org(B) == 3, "B lost record index documents"
            assert await count_org_vectors(B, registry, vector_service, None) == 3
        finally:
            await index.delete_org(A)
            await index.delete_org(B)
            if made:
                await _outside_org(vector_service.delete_collection(collection))


class _SweepGraph:
    """The graph reads ``OrphanVectorPoints`` makes, in memory: which vrids a live or trashed record holds, which a
    mapping row names, and which orgs have any record at all."""

    def __init__(self, orgs: list[str], live: set[str], trashed: set[str], mapping: set[str], with_records: set[str]) -> None:
        self.orgs, self.live, self.trashed, self.mapping, self.with_records = orgs, live, trashed, mapping, with_records

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": o} for o in self.orgs]

    async def get_virtual_record_ids_in_use(self, vrids: list[str], *, visibility: Any = None) -> set[str]:  # noqa: ANN401
        from app.services.graph_db.common.record_visibility import RecordVisibility

        held = self.trashed if visibility is RecordVisibility.DELETED else self.live
        return {v for v in vrids if v in held}

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False) -> dict | None:
        return {"_key": key} if key in self.mapping else None

    async def get_documents_paginated(self, collection: str, *, limit: int, filters: dict, **_: Any) -> list[dict]:  # noqa: ANN401
        return [{"_key": "r"}] if filters.get("orgId") in self.with_records else []


class _OrphanSweepContract:
    """``OrphanVectorPoints`` on a real store: a virtual record no record holds loses its points a day after it was first
    seen orphaned; held, trashed and mapped ones stay, and so does every point of an org the graph holds no record of."""

    async def _world(self, svc: IVectorDBService) -> tuple[str, str, str, CollectionRegistry, _SweepGraph]:
        A, B = _orgs()
        tag = f"ov_{uuid.uuid4().hex[:8]}"
        registry = _registry(svc, _Shared(tag))
        name = await _outside_org(registry.ensure_collection(RecordContext(org_id=A, embedding_model=MODEL), DIM))
        vr = {k: f"{tag}-{k}" for k in ("live", "trash", "mapped", "orphan", "b-orphan")}
        points = [VectorPoint(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}/{k}/{i}")),
                              dense_vector=[1.0 if j == i else 0.0 for j in range(DIM)],
                              payload={"page_content": k, "metadata": {"orgId": B if k == "b-orphan" else A,
                                                                      "virtualRecordId": v, "embeddingModel": MODEL}})
                  for k, v in vr.items() for i in range(2)]
        for org in (A, B):      # pgvector takes one org per batch
            await svc.upsert_points(name, [p for p in points if p.payload["metadata"]["orgId"] == org])
        graph = _SweepGraph([A, B], {vr["live"]}, {vr["trash"]}, {vr["mapped"]}, with_records={A})
        return A, B, name, registry, graph

    async def _walk(self, svc: IVectorDBService, registry: CollectionRegistry, graph: _SweepGraph, cursor: dict,
                    now: int, *, dry_run: bool) -> tuple[int, dict]:
        from app.services.janitor.settings import RetentionSettings, TaskSettings
        from app.services.janitor.state import AttemptLedger, TaskState
        from app.services.janitor.task import JanitorContext
        from app.services.janitor.tasks.orphan_vector_points import OrphanVectorPoints

        container = MagicMock()
        container.collection_registry.return_value = registry
        container.vector_db_service.return_value = svc
        task, deleted = OrphanVectorPoints(), 0
        for _ in range(100):
            ctx = JanitorContext(
                app_container=container, graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
                settings=RetentionSettings.from_config({}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
                cursor=dict(cursor), attempts=AttemptLedger(TaskState(), now_ms=now), now_ms=now, logger=logger,
            )
            result = await task.run_batch(ctx)
            deleted += result.deleted
            cursor = result.cursor if result.cursor is not None else cursor
            if not result.more:
                return deleted, cursor
        raise AssertionError("the walk did not end")

    async def _points(self, svc: IVectorDBService, name: str, org: str) -> list[str]:
        """The virtual record id of each of the org's points in ``name``."""
        from app.core.org_context import for_org

        with for_org(org, job="test.orphan_sweep"):
            page = await svc.scroll(name, await svc.filter_collection(must={"orgId": org}), 100,
                                    with_payload=["metadata.virtualRecordId"])
        return sorted(str(((p.payload or {}).get("metadata") or {}).get("virtualRecordId")) for p in page.points)

    async def test_only_an_aged_orphan_of_an_org_with_records_loses_its_points(
        self, vector_service: IVectorDBService, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ORPHAN_POINTS_MIN_AGE_SECONDS", raising=False)
        A, B, name, registry, graph = await self._world(vector_service)
        t0, day = 1_800_000_000_000, 24 * 3600 * 1000
        try:
            before_a, before_b = await self._points(vector_service, name, A), await self._points(vector_service, name, B)
            assert len(before_a) == 8 and len(before_b) == 2, (before_a, before_b)
            deleted, cursor = await self._walk(vector_service, registry, graph, {}, t0, dry_run=False)
            assert deleted == 0 and await self._points(vector_service, name, A) == before_a, "a first sighting deleted"
            deleted, _ = await self._walk(vector_service, registry, graph, cursor, t0 + day, dry_run=False)
            assert deleted == 1, deleted
            assert await self._points(vector_service, name, A) == [v for v in before_a if not v.endswith("-orphan")]
            assert await self._points(vector_service, name, B) == before_b, "an org with no record in the graph lost points"
        finally:
            await _outside_org(vector_service.delete_collection(name))

    async def test_a_dry_run_counts_the_orphan_and_deletes_nothing(
        self, vector_service: IVectorDBService, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("ORPHAN_POINTS_MIN_AGE_SECONDS", raising=False)
        A, B, name, registry, graph = await self._world(vector_service)
        t0, day = 1_800_000_000_000, 24 * 3600 * 1000
        try:
            before = await self._points(vector_service, name, A)
            _, cursor = await self._walk(vector_service, registry, graph, {}, t0, dry_run=True)
            deleted, _ = await self._walk(vector_service, registry, graph, cursor, t0 + day, dry_run=True)
            assert deleted == 1 and await self._points(vector_service, name, A) == before
        finally:
            await _outside_org(vector_service.delete_collection(name))


@pytest.mark.asyncio(loop_scope="module")      # qdrant_service is module-scoped
class TestQdrant(_OrgDeleteContract, _RecordIndexEraseContract, _OrphanSweepContract):
    store = "qdrant"

    @pytest.fixture
    def vector_service(self, qdrant_service: IVectorDBService) -> IVectorDBService:
        return qdrant_service


class TestPgVector(_OrgDeleteContract, _RecordIndexEraseContract, _OrphanSweepContract):
    store = "pgvector"

    @pytest.fixture
    async def vector_service(self, env) -> AsyncIterator[IVectorDBService]:  # noqa: F811
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        # The throwaway cluster the other pgvector suites use (KERNEL_TEST_PG_BINS), behind its PgBouncer.
        port = env.start_bouncer()
        svc = await PgVectorService.create(
            PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"),
        )
        yield svc
        await svc.disconnect()
