# ruff: noqa: ANN401
"""The sync's stamp write against a scope rewrite on another loop, on each real vector store (Qdrant, OpenSearch, Redis here; pgvector in
`test_pgvector_scope_sync_fence.py`). The graph is the in-memory world of the permission kit; the points are real.

The order that matters: the sync reads the graph, a structural change commits, a rewriter in another process (its own loop, so its own
virtual record locks) rewrites the subtree and finishes, and only then does the sync write what it read. The store must keep the rewrite's
stamp: the sync's older one would hide a readable record from scoped search, and nothing would list that point for repair.

    pytest tests/integration/vector_db/test_scope_sync_fence_stores.py -m integration
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from app.core.org_context import for_org
from app.services.vector_db import membership
from app.services.vector_db.membership import sync_vector_membership
from tests.integration.vector_db.conftest import make_collection
from tests.permissions.model import Mutation as M
from tests.permissions.rewrite_kit import Env, Log
from tests.permissions.scenario import WorldStore
from tests.permissions.stamp_world import ORG
from tests.permissions.store_harness import expected, read_stamps

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.asyncio(loop_scope="module")]

HR = WorldStore().world("golden/confluence_hr")
log = logging.getLogger("sync-fence-test")

#: name -> (changes settled before the race, the change that commits while the syncs are held)
CHANGES = {
    "moved_to_another_space": ((), (M("moved", "page:Handbook", "space:ALL", "space:ALL"),)),
    "moved_back": ((M("moved", "page:Handbook", "space:ALL", "space:ALL"),), (M("moved", "page:Handbook", "space:HR", "space:HR"),)),
    "inheritance_broken": ((), (M("inherit_set", "page:Handbook", "space:HR", "false"),)),
}


@pytest.fixture(autouse=True)
def _writers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)


async def sync_overtaken_by_a_rewrite(env: Env, change: tuple[M, ...], monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Every virtual record is synced; each sync reads the graph and stops before it writes. Then `change` commits and a rewriter on another
    loop settles the connector, and the syncs write. Returns the virtual records whose stamp the change changed."""
    vrids = sorted(env.loaded.records)
    loop = asyncio.get_running_loop()
    read, go, seen = asyncio.Event(), asyncio.Event(), []
    real = membership.scope_fields_for_state

    async def held(*args: Any, **kwargs: Any) -> Any:
        fields = await real(*args, **kwargs)
        if asyncio.get_running_loop() is loop:
            seen.append(fields)
            if len(seen) == len(vrids):
                read.set()
            await go.wait()
        return fields

    monkeypatch.setattr(membership, "scope_fields_for_state", held)
    with for_org(ORG, job="sync-fence-test"):
        syncs = [asyncio.create_task(sync_vector_membership(env.vdb, env.loaded.locator, env.graph, v, log)) for v in vrids]
        await asyncio.wait_for(read.wait(), 60)
        await env.change(change)
        assert env.changed, "the change moved no stamp: the race shows nothing"

        async def rewriter() -> None:
            with for_org(ORG, job="sync-fence-rewriter"):
                await env.settle()

        await asyncio.to_thread(asyncio.run, rewriter())
        assert await env.current() == set(env.apps) and not env.pending(), "the rewrite did not finish before the syncs wrote"
        go.set()
        await asyncio.gather(*syncs)
    return set(env.changed)


class _Contract:
    store: str

    async def make(self, svc: Any) -> Env:
        return await Env.make(HR, svc, collection=make_collection(self.store), settle_seconds=60.0, chunks=2)

    async def drop(self, svc: Any, env: Env) -> None:
        env.close()
        await svc.delete_collection(env.loaded.collection)

    @pytest.mark.parametrize("name", sorted(CHANGES))
    async def test_a_sync_that_read_before_a_rewrite_does_not_write_over_it(self, vector_service: Any, monkeypatch: pytest.MonkeyPatch,
                                                                           name: str) -> None:
        before, change = CHANGES[name]
        env = await self.make(vector_service)
        try:
            if before:
                await env.change(before)
                await env.settle()
                env.changed.clear()
            changed = await sync_overtaken_by_a_rewrite(env, change, monkeypatch)
            stored, want = await read_stamps(env.vdb, env.loaded), await expected(env.loaded)
            assert {v: stored.get(v) for v in changed} == {v: want.get(v) for v in changed}, "a sync's older stamp is in the store"
            seen = Log()
            await env.audit(seen)
            assert not seen.leaks and not seen.pending_admits and not seen.inexact, (seen.leaks[:3], seen.inexact[:3])
            assert not await env.problems()
        finally:
            await self.drop(vector_service, env)


class TestQdrantSyncFence(_Contract):
    store = "qdrant"

    @pytest.fixture
    async def vector_service(self, qdrant_service: Any) -> Any:
        return qdrant_service


class TestOpenSearchSyncFence(_Contract):
    store = "opensearch"

    @pytest.fixture
    async def vector_service(self, opensearch_service: Any) -> Any:
        return opensearch_service


class TestRedisSyncFence(_Contract):
    store = "redis"

    @pytest.fixture
    async def vector_service(self, redis_service: Any) -> Any:
        return redis_service
