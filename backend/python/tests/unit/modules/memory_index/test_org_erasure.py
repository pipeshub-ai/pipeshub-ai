"""An org's erasure removes its memory points and its projection watermarks (QA-V13-9), under any records strategy."""
from __future__ import annotations

import logging

import pytest

from app.core.org_context import for_org, spawn_detached
from app.modules.memory_index.watermarks import WATERMARK_DIRECTORY
from app.services.principal_lifecycle.org_purge import (
    delete_org_global_keys,
    org_keyed_directories,
)
from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors
from app.services.vector_db.strategy import RecordContext
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import (
    DIM,
    MODEL,
    OTHER,
    PERSON,
    World,
    _Prefixed,
)

log = logging.getLogger("t")


class _OwnCollectionPerOrg(_Prefixed):
    """A strategy that gives every org a records collection of its own (dropped whole on erase)."""

    def resolve_write_collection(self, ctx) -> str:
        return f"{self._prefix}_{ctx.org_id}_{ctx.collection_type.value}"


async def _world_with_memory(own: bool) -> tuple[World, str]:
    w = World(InMemoryVectorDBService(), "in-memory")
    if own:
        w.registry._strategy = _OwnCollectionPerOrg(w.prefix)
    keep = w.org
    other = "b" * 24
    for org in (keep, other):
        w.org = org
        if own:  # the org's own records collection, which its erase drops whole
            await spawn_detached(w.registry.ensure_collection(RecordContext(org_id=org, embedding_model=MODEL), DIM))
        for p in (PERSON, OTHER):
            w.authority.put(org, w.item(p, 1))
            await w.run(w.projector().catch_up(org, p))
    w.org = keep
    return w, other


@pytest.mark.parametrize("own", [False, True], ids=["shared collections", "a collection per org"])
async def test_an_org_erase_removes_its_memory_points_and_no_other_orgs(own: bool) -> None:
    w, other = await _world_with_memory(own)
    erased = w.org
    if own:
        assert any(erased in m.name for m in await w.registry.list_managed_collections(fresh=True))
    await spawn_detached(delete_org_vectors(log, erased, w.registry, w.service, None))
    with for_org(erased, job="t"):
        assert await count_org_vectors(erased, w.registry, w.service, None) == 0
    assert await w.held(PERSON) == {} and await w.held(OTHER) == {}
    w.org = other
    assert await w.held(PERSON) == {"item-1": "v1"}


async def test_an_org_erase_removes_its_watermarks_and_no_other_orgs() -> None:
    w, other = await _world_with_memory(False)
    assert WATERMARK_DIRECTORY in org_keyed_directories()
    await delete_org_global_keys(w.config, w.org)
    with for_org(w.org, job="t"):
        assert await w.watermarks.get(w.index.collection, w.org, PERSON) is None
    with for_org(other, job="t"):
        assert await w.watermarks.get(w.index.collection, other, PERSON) is not None
