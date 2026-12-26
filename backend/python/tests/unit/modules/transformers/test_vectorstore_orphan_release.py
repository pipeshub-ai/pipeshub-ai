"""A record deleted while it was being indexed releases its copy through the one release owner, under the copy's guard."""
from __future__ import annotations

import logging

import pytest

from app.modules.transformers.vectorstore import VectorStore
from app.services.vector_db import membership
from tests.support.vrid_release_world import World

ORG = "org-1"
VRID = "v-orphan"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)


def _store(world: World, *, wired: bool = True) -> VectorStore:
    store = object.__new__(VectorStore)
    store.logger = world.logger
    store.graph_provider = world.graph
    if wired:
        store.release_abandoned_virtual_record = world.pipeline.release_abandoned_virtual_record
    return store


async def test_an_orphaned_record_releases_its_stored_content() -> None:
    world = World()
    world.graph.rows[VRID] = {"id": VRID, "orgId": ORG, "documentId": "doc-1"}

    await _store(world)._cleanup_orphaned_embeddings_if_needed("rec-gone", VRID, ORG)

    assert world.events == ["points", "blobs", "stage_states", "mapping"]
    assert world.blobs.purges == [(ORG, VRID)] and world.graph.rows == {}


async def test_a_record_that_still_exists_releases_nothing() -> None:
    world = World()
    world.hold(VRID, key="rec-here")

    await _store(world)._cleanup_orphaned_embeddings_if_needed("rec-here", VRID, ORG)

    assert world.events == []


async def test_an_unwired_store_releases_nothing_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    world = World()

    await _store(world, wired=False)._cleanup_orphaned_embeddings_if_needed("rec-gone", VRID, ORG)

    assert world.events == []
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and VRID in errors[0] and "No release owner is wired" in errors[0], errors
