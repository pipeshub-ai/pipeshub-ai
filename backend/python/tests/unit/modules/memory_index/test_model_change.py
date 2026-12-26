"""A model change rebuilds the memory projection even when memory is the only managed collection."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from app.api.routes.health import handle_model_change, survey_managed_collections
from app.core.org_context import for_org, spawn_detached
from app.modules.memory_index.index import Outcome
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import PERSON, World


class _NewModel:
    model = "stub:other"
    dimension = 16

    async def embed(self, texts) -> list[list[float]]:
        return [[1.0 + i / 100.0] * 16 for i, _ in enumerate(texts)]

    async def embed_query(self, text) -> list[float]:
        return [1.0] * 16


async def test_a_model_change_with_only_memory_held_drops_it_and_the_projector_refills_it_for_the_new_model() -> None:
    w = World(InMemoryVectorDBService(), "in-memory")
    for n in (1, 2):
        w.authority.put(w.org, w.item(PERSON, n))
    await w.run(w.projector().catch_up(w.org, PERSON))
    svc = SimpleNamespace(collection_registry=w.registry, vector_db_service=w.service)
    size, points = await survey_managed_collections(svc, logging.getLogger("t"))
    assert (size, points) == (0, 0)      # memory is not records: nothing to refuse, nothing to rebuild there
    head = w.authority.head(w.org, PERSON)

    await spawn_detached(handle_model_change(svc, "stub:hash", "stub:other", size, points, 16, logging.getLogger("t")))

    with for_org(w.org, job="t"):
        cov = await w.index.coverage(w.org, PERSON, head)
    assert (cov.outcome, cov.reason) == (Outcome.INCOMPLETE, "index_rebuilding")
    w.embedder = _NewModel()
    await w.run(w.projector().catch_up(w.org, PERSON))
    with for_org(w.org, job="t"):
        assert (await w.index.coverage(w.org, PERSON, head)).outcome is Outcome.COMPLETE
    assert await w.held(PERSON) == w.live(PERSON)
    managed = {m.name: m.embedding_model for m in await w.registry.list_managed_collections(fresh=True)}
    assert managed[w.index.collection] == "stub:other"


async def test_an_unchanged_model_leaves_memory_alone() -> None:
    w = World(InMemoryVectorDBService(), "in-memory")
    w.authority.put(w.org, w.item(PERSON, 1))
    await w.run(w.projector().catch_up(w.org, PERSON))
    svc = SimpleNamespace(collection_registry=w.registry, vector_db_service=w.service)
    await spawn_detached(handle_model_change(svc, "stub:hash", "stub:hash", 0, 0, 8, logging.getLogger("t")))
    with for_org(w.org, job="t"):
        assert (await w.index.coverage(w.org, PERSON, w.authority.head(w.org, PERSON))).outcome is Outcome.COMPLETE
