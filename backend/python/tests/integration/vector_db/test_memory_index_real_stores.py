"""The memory index scenarios (MEM-V2 V1.3, T-5 and T-5b) on each real vector store.

The real ``CollectionRegistry``, epochs, ``MemoryIndex`` and projector over the store; the authority is the in-memory
one and embeddings are a stub. Each store runs every scenario of ``MemoryIndexContract`` with its negative controls.

Qdrant, OpenSearch, Redis: the variables of ``conftest.py`` (QDRANT_HOST, OPENSEARCH_HOST, REDIS_VECTOR_HOST, ports).
pgvector: the throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), created through
the jobs DSN, as the other pgvector suites do. Its model-change cases also run as the query login, which makes the change.
"""
from __future__ import annotations

import dataclasses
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
        """On pgvector the model-change route runs inside the admin's org (its guard needs one), where a collection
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


    # An org's model change made by the query service with the login Compose gives it, which may only read the point tables:
    # the reset's delete runs with the jobs login, bound to the org, and touches that org's memory points only.

    @pytest.fixture(params=[False, True], ids=["native", "safe"])
    async def logins(self, request, env) -> AsyncIterator[_Logins]:  # noqa: F811
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        port = env.start_bouncer()
        made = []
        for login in ("indexing", "query"):      # the harness worker's memory writes; the query service, with the jobs DSN beside it
            svc = await PgVectorService.create(
                PgVectorConfig(dsn=env.dsn(login, port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
            # Forced either way: the probe turns HNSW safe mode on (a delete is a tombstone) below pgvector 0.8.4.
            svc.pg_capabilities = dataclasses.replace(svc.pg_capabilities, hnsw_safe_mode=request.param)
            made.append(svc)
        yield _Logins(*made, env=env, safe=request.param)
        for svc in made:
            await svc.disconnect()

    async def test_r2_the_query_login_resets_an_org_with_memory_points(self, logins: _Logins) -> None:
        from app.api.routes.health import _reset_memory_projection
        from app.core.org_context import bind, for_org

        world = await _filled(logins)
        try:
            assert await _live(logins, world.org, world.index.collection) == 4     # two items of two points, in two partitions
            with bind(_request(world.org)):
                await _reset_memory_projection(_as_query(logins, world))
            assert await _live(logins, world.org, world.index.collection) == 0
            with for_org(world.org, job="test"):
                assert await world.index.partitions_held(world.org) == set()
            if not logins.safe:
                # No point is left, so the org's space can be replaced by the new model's (the database refuses while one exists;
                # in safe mode a tombstone still is one until the nightly job removes it, as after any delete there).
                assert await logins.indexing._catalog.replace_empty_space(world.org, "p:new-model:16", 16) is True
        finally:
            await world.drop()

    async def test_r2_the_query_logins_reset_deletes_only_that_orgs_memory_points(self, logins: _Logins) -> None:
        import uuid

        from app.api.routes.health import _reset_memory_projection
        from app.core.org_context import bind
        from app.services.vector_db.models import SparseVector, VectorPoint
        from tests.support.memory_index_contract import DIM, OTHER

        world = await _filled(logins)
        neighbour = await _filled(logins, world)          # another org, the same memory collection
        # The org's point of another collection (a record of its knowledge base) is not memory: it stays.
        space = await logins.indexing._catalog.active_space(world.org, real_time=True)
        await logins.indexing.upsert_points("records", [VectorPoint(
            id=str(uuid.uuid4()), dense_vector=[1.0] + [0.0] * (DIM - 1), sparse_vector=SparseVector([3], [0.5]),
            payload={"page_content": "a record", "metadata": {"orgId": world.org, "virtualRecordId": "vr-1", "blockId": "b1",
                                                              "embeddingModel": space.effective_model}})])
        try:
            with bind(_request(world.org)):
                await _reset_memory_projection(_as_query(logins, world))
            assert await _live(logins, world.org, world.index.collection) == 0
            assert await _live(logins, world.org, "records") == 1
            assert await _live(logins, neighbour.org, world.index.collection) == 4
            assert set(await neighbour.held(PERSON)) == set(await neighbour.held(OTHER)) == {"item-1"}
        finally:
            await world.drop()

    async def test_r2_the_model_change_delete_refuses_an_org_other_than_the_requests(self, logins: _Logins) -> None:
        from app.core.org_context import OrgMismatch, bind
        from app.services.vector_db.models import FieldCondition, FilterExpression

        world = await _filled(logins)
        neighbour = await _filled(logins, world)
        try:
            flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=neighbour.org)])
            with bind(_request(world.org)), pytest.raises(OrgMismatch):
                await logins.query.delete_points_for_model_change(world.index.collection, flt)
            assert await _live(logins, neighbour.org, world.index.collection) == 4
        finally:
            await world.drop()

    async def test_r2_the_query_login_still_cannot_delete_points_itself(self, logins: _Logins) -> None:
        import asyncpg

        from app.core.org_context import bind
        from app.services.vector_db.models import FieldCondition, FilterExpression

        world = await _filled(logins)
        try:
            flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=world.org)])
            with bind(_request(world.org)), pytest.raises(asyncpg.InsufficientPrivilegeError):
                await logins.query.delete_points(world.index.collection, flt)
            conn = await asyncpg.connect(logins.env.dsn("query"))
            try:
                for table in ("points", "point_text", "postings", "point_tombstones"):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.execute(f"DELETE FROM retrieval.{table} WHERE org_id = $1", world.org)
            finally:
                await conn.close()
            assert await _live(logins, world.org, world.index.collection) == 4
        finally:
            await world.drop()


@dataclasses.dataclass
class _Logins:
    indexing: IVectorDBService
    query: IVectorDBService
    env: object
    safe: bool


async def _live(logins: _Logins, org: str, collection: str) -> int:
    """The org's points of one collection that a search still sees (not tombstoned), read as the administrator."""
    conn = await logins.env.admin()
    try:
        return await conn.fetchval(
            "SELECT count(*) FROM retrieval.points p JOIN retrieval.collections c USING (collection_id) WHERE p.org_id = $1 "
            "AND c.name = $2 AND NOT EXISTS (SELECT 1 FROM retrieval.point_tombstones t WHERE t.org_id = $1 AND t.point_sk = p.point_sk)",
            org, collection)
    finally:
        await conn.close()


async def _filled(logins: _Logins, beside: World | None = None) -> World:
    """An org whose memory holds an item in each of two partitions, written by the harness worker's (indexing) login; ``beside``:
    in that world's collection."""
    from tests.support.memory_index_contract import OTHER

    world = World(logins.indexing, "pgvector", beside.prefix if beside else None, beside.config if beside else None)
    for partition in (PERSON, OTHER):
        world.authority.put(world.org, world.item(partition, 1))
        await world.run(world.projector().catch_up(world.org, partition))
        assert set(await world.held(partition)) == {"item-1"}
    return world


def _as_query(logins: _Logins, world: World) -> object:
    """The query service's retrieval service, over the world's collection, manifest and watermarks."""
    from types import SimpleNamespace

    view = World(logins.query, "pgvector", world.prefix, world.config)
    return SimpleNamespace(collection_registry=view.registry, vector_db_service=logins.query, config_service=world.config)


def _request(org: str) -> object:
    from app.core.org_context import OrgContext

    return OrgContext(org, "u" * 24, "user", "jwt", "req-model-change")
