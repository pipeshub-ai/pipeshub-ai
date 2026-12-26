"""The embedding probe on every real vector store: the stored vectors come back as unit-norm floats (half precision on
pgvector and Redis), the draw finds the chosen points again by their records and blocks, and the verdict tells the
building model from another one of the same dimension.

It reads the store only through ``filter_collection``, ``scroll`` and ``scroll_with_vectors``, so the same case runs on
each store. Qdrant, OpenSearch and Redis: the service fixtures of ``conftest.py`` (``backend-matrix.yml`` runs each
under ``-k <store>``). pgvector: the throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS,
KERNEL_TEST_PGBOUNCER), as the other pgvector suites use.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import math
import random
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.core.org_context import for_org
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.embed_probe import Verdict, probe_collection
from app.services.vector_db.models import CollectionConfig, DistanceMetric, VectorPoint
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import RecordContext
from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.integration.vector_db.helpers import strict_service
from tests.support.vector_db import make_config_service

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

DIM = 64
BUILT_WITH, OTHER = "stub:built-with", "stub:other"
# Past two scan pages (``embed_probe._PAGE``), five points to a block as a long block's sentence points are, so the
# store's scan cursor (insertion order on pgvector) and the fetch's paging (``_FETCH_PAGE``, lowered below) both run.
POINTS = 2_500
PER_BLOCK = 5


def _unit(seed: str) -> list[float]:
    rnd = random.Random(hashlib.sha256(seed.encode()).hexdigest())
    v = [rnd.gauss(0.0, 1.0) for _ in range(DIM)]
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v]


class _Embedder:
    def __init__(self, model: str) -> None:
        self.model_name = model

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [_unit(f"{self.model_name}|{t}") for t in texts]


class _Named(SingleCollectionStrategy):
    def __init__(self, name: str) -> None:
        self._name = name

    def resolve_write_collection(self, ctx: RecordContext) -> str:
        return self._name


async def _outside_org(coro: Any) -> Any:  # noqa: ANN401
    """Catalog writes (a collection made or dropped) run outside every org, as the jobs role does them."""
    return await asyncio.create_task(coro, context=contextvars.Context())


def _point(org: str, i: int) -> VectorPoint:
    text = f"chunk {i} of the handbook"
    return VectorPoint(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"embed-probe/{org}/{i}")),
        dense_vector=_unit(f"{BUILT_WITH}|{text}"),
        payload={
            "page_content": text,
            "metadata": {
                "orgId": org, "virtualRecordId": f"vr-{i // (PER_BLOCK * 2)}", "blockId": f"b-{i // PER_BLOCK}",
                "blockType": "text",
            },
            "connectorIds": ["conn"],
            "recordGroupIds": [],
        },
    )


class _ProbeContract:
    store: str

    async def test_the_probe_tells_the_building_model_from_another(
        self, vector_service: IVectorDBService, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services.vector_db import embed_probe

        monkeypatch.setattr(embed_probe, "_FETCH_PAGE", 40)  # below one fetch batch's points: the fetch pages
        org = uuid.uuid4().hex[:24]
        tag = f"ep_{uuid.uuid4().hex[:8]}"
        registry = CollectionRegistry(
            vector_db_service=vector_service, strategy=_Named(tag),
            collection_config_factory=lambda size: CollectionConfig(embedding_size=size, distance_metric=DistanceMetric.COSINE),
            manifest_store=CollectionManifestStore(make_config_service(), MagicMock()), logger=logging.getLogger("embed.probe"),
        )
        name = await _outside_org(registry.ensure_collection(RecordContext(org_id=org, embedding_model=BUILT_WITH), DIM))
        try:
            with for_org(org, job="test.embed_probe"):
                points = [_point(org, i) for i in range(POINTS)]
                for start in range(0, POINTS, 500):
                    await vector_service.upsert_points(name, points[start:start + 500])
                await vector_service.make_searchable(name)
                same = await probe_collection(vector_service, name, _Embedder(BUILT_WITH), org_ids=[org], multimodal=False)
                other = await probe_collection(vector_service, name, _Embedder(OTHER), org_ids=[org], multimodal=False)
        finally:
            await _outside_org(vector_service.delete_collection(name))
        assert same.scanned == POINTS and same.sampled == 128
        assert same.verdict is Verdict.PASS, same
        assert other.verdict is Verdict.FAIL, other


@pytest.mark.asyncio(loop_scope="module")      # the store fixtures are module-scoped
class TestQdrant(_ProbeContract):
    store = "qdrant"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "qdrant")


@pytest.mark.asyncio(loop_scope="module")
class TestOpenSearch(_ProbeContract):
    store = "opensearch"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "opensearch")


@pytest.mark.asyncio(loop_scope="module")
class TestRedis(_ProbeContract):
    store = "redis"

    @pytest.fixture
    def vector_service(self, request: pytest.FixtureRequest) -> IVectorDBService:
        return strict_service(request, "redis")


class TestPgVector(_ProbeContract):
    store = "pgvector"

    @pytest.fixture
    async def vector_service(self, env) -> AsyncIterator[IVectorDBService]:  # noqa: F811
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        port = env.start_bouncer()
        svc = await PgVectorService.create(
            PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"),
        )
        yield svc
        await svc.disconnect()
