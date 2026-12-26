"""The memory index scenarios (MEM-V2 V1.3, T-5 and T-5b) on each real vector store.

The real ``CollectionRegistry``, epochs, ``MemoryIndex`` and projector over the store; the authority is the in-memory
one and embeddings are a stub. Each store runs every scenario of ``MemoryIndexContract`` with its negative controls.

Qdrant, OpenSearch, Redis: the variables of ``conftest.py`` (QDRANT_HOST, OPENSEARCH_HOST, REDIS_VECTOR_HOST, ports).
pgvector: the throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), created through
the jobs DSN, as the other pgvector suites do.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.support.memory_index_contract import (
    PERSON,
    MemoryIndexContract,
    MemorySearchContract,
    World,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.interface.vector_db import IVectorDBService

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


_SHARED: dict[str, World] = {}


async def _world(service: IVectorDBService, backend: str, *, shared: bool = True) -> AsyncIterator[World]:
    """A world on the backend's shared collection: creating one (with its payload indexes) takes tens of seconds on a
    loaded Qdrant. The scenarios that drop it (a model change) make the next one create it again."""
    if not shared:
        w = World(service, backend)
        yield w
        await w.drop()
        return
    first = _SHARED.setdefault(backend, World(service, backend))
    yield World(service, backend, first.prefix, first.config)


@pytest_asyncio.fixture(scope="class", loop_scope="module", autouse=True)
async def _drop_shared_collections() -> AsyncIterator[None]:
    yield
    for world in _SHARED.values():
        await world.drop()
    _SHARED.clear()


@pytest.mark.asyncio(loop_scope="module")        # the store fixtures are module-scoped
class TestQdrant(MemoryIndexContract, MemorySearchContract):
    backend = "qdrant"

    @pytest_asyncio.fixture(loop_scope="module")
    async def world(self, qdrant_service: IVectorDBService) -> AsyncIterator[World]:
        async for w in _world(qdrant_service, self.backend):
            yield w


@pytest.mark.asyncio(loop_scope="module")
class TestOpenSearch(MemoryIndexContract, MemorySearchContract):
    backend = "opensearch"

    @pytest_asyncio.fixture(loop_scope="module")
    async def world(self, opensearch_service: IVectorDBService) -> AsyncIterator[World]:
        async for w in _world(opensearch_service, self.backend):
            yield w


@pytest.mark.asyncio(loop_scope="module")
class TestRedis(MemoryIndexContract, MemorySearchContract):
    backend = "redis"

    @pytest_asyncio.fixture(loop_scope="module")
    async def world(self, redis_service: IVectorDBService) -> AsyncIterator[World]:
        async for w in _world(redis_service, self.backend):
            yield w

    async def test_the_owner_and_item_id_are_in_the_search_index(self, world: World) -> None:
        """Redis refuses a filter on a field its index lacks: the registry adds the memory fields to the memory index only."""
        from app.services.vector_db.memory_fields import MEMORY_PAYLOAD_INDEXES

        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        present = await world.service.existing_payload_indexes(world.index.collection, dict(MEMORY_PAYLOAD_INDEXES))
        assert {"metadata.ownerId", "metadata.itemId", "metadata.partitionKey", "metadata.saidAt"} <= set(present or ())


class TestPgVector(MemoryIndexContract, MemorySearchContract):
    backend = "pgvector"

    @pytest.fixture
    async def world(self, env) -> AsyncIterator[World]:  # noqa: F811
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        port = env.start_bouncer()
        svc = await PgVectorService.create(
            PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"),
        )
        try:
            async for w in _world(svc, self.backend, shared=False):  # a database of its own per test
                yield w
        finally:
            await svc.disconnect()

    async def test_r2_a_model_change_in_the_admins_org_resets_only_that_orgs_memory(self, world: World) -> None:
        """QA-V13-10: on pgvector the model-change route runs inside the admin's org (its guard needs one), where a collection
        drop (a jobs path) cannot run. The org's own memory is reset by filter; another org's stays."""
        import logging
        from types import SimpleNamespace

        from app.api.routes.health import handle_model_change
        from app.core.org_context import for_org
        from app.modules.memory_index.index import Outcome
        from tests.support.memory_index_contract import DIM

        a, b = world.org, "b" * 24
        for org in (a, b):
            world.org = org
            world.authority.put(org, world.item(PERSON, 1))
            await world.run(world.projector().catch_up(org, PERSON))
        svc = SimpleNamespace(collection_registry=world.registry, vector_db_service=world.service, config_service=world.config)
        with for_org(a, job="test"):
            await handle_model_change(svc, "stub:hash", "stub:other", 0, 0, DIM, logging.getLogger("t"),
                                      current_identity="stub:stub:hash", new_identity="stub:stub:other")
            cov = await world.index.coverage(a, PERSON, world.authority.head(a, PERSON))
        assert cov.outcome is Outcome.INCOMPLETE
        world.org = a
        assert await world.held(PERSON) == {}
        world.org = b
        assert await world.held(PERSON) == {"item-1": "v1"}

    async def test_r4_one_orgs_new_model_never_relabels_the_other_orgs_memory(self, world: World) -> None:
        """pgvector ties the model to each org's space: one org's change must leave another org writing with its own model."""
        from app.core.org_context import for_org
        from app.modules.memory_index.index import Outcome
        from app.modules.memory_index.model_change import reset_for_model_change
        from tests.support.memory_index_contract import StubEmbedder

        class _OtherModel(StubEmbedder):
            model = "stub:other"

        a, b = world.org, "b" * 24
        for org in (a, b):
            world.org = org
            world.authority.put(org, world.item(PERSON, 1))
            await world.run(world.projector().catch_up(org, PERSON))
        with for_org(a, job="test"):
            await reset_for_model_change(world.index, world.registry, a, org_scoped=True)
        old = world.embedder
        world.embedder = _OtherModel()
        world.org = a
        world.authority.put(a, world.item(PERSON, 2))
        assert (await world.run(world.projector().catch_up(a, PERSON))).complete
        world.embedder = old
        world.org = b
        world.authority.put(b, world.item(PERSON, 2))
        assert (await world.run(world.projector().catch_up(b, PERSON))).complete
        for org in (a, b):
            with for_org(org, job="test"):
                assert (await world.index.coverage(org, PERSON, world.authority.head(org, PERSON))).outcome is Outcome.COMPLETE
            world.org = org
            assert await world.held(PERSON) == world.live(PERSON)

