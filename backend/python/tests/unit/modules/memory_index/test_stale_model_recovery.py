"""Recovery when a stale-model memory point pins an org's embedding space on pgvector (#9249).

On a store with one embedding space per org (``spaces_per_org=True``), ``org_space_replace_empty`` replaces the space
only while the org holds no point. A memory write of the outgoing model that lands in either short window around an
org-scoped reset — between ``reset_since`` and ``upsert`` (check-to-commit), or between ``finish_reset`` and saving the
new model (reset-to-save) — pins the org's space to the outgoing model until those stale points are deleted.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import current_org_id, for_org
from app.modules.memory_index.host import MemoryIndexHost
from app.modules.memory_index.index import Outcome
from app.modules.memory_index.model_change import reset_for_model_change
from app.modules.memory_index.projector import MemoryProjector
from app.modules.memory_index.search import MemorySearch, SearchOutcome
from app.services.vector_db.errors import SpaceMismatch
from app.services.vector_db.models import (
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorPoint,
)
from app.services.vector_db.pgvector.sql_filters import compile_filter
from tests.support.embedding_config import (
    config_service,
    embedding_config,
    switch_embedding_model,
)
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import OTHER, PERSON, StubEmbedder, World

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.memory_index.items import PartitionKey
    from app.services.vector_db.models import HybridSearchRequest, SearchResult

logger = logging.getLogger("stale-model-recovery-test")

OLD_MODEL = "openai:old"
NEW_MODEL = "openai:new"
OLD_DIM = 8
NEW_DIM = 12


class _ModelEmbedder(StubEmbedder):
    def __init__(self, model: str, dimension: int) -> None:
        super().__init__()
        self.model = model
        self.dimension = dimension
        self.embed_calls = 0

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.embed_calls += 1
        if self.before_embed is not None:
            hook, self.before_embed = self.before_embed, None
            await hook()
        return [[1.0 + (i + 1) / 100.0] * self.dimension for i, _ in enumerate(texts)]


class _OrgSpaceVectorDB(InMemoryVectorDBService):
    """In-memory vector store enforcing pgvector's per-org embedding space rules.

    Each org has one active space ``(model, dim)``. A write for another model or dimension replaces the space only when
    the org holds zero points across all collections; otherwise ``upsert_points`` raises ``SpaceMismatch``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.spaces: dict[str, tuple[str, int]] = {}
        self.record_points: dict[str, int] = {}
        self.before_upsert: Callable[[str, list[VectorPoint]], Awaitable[None]] | None = None

    def get_capabilities(self) -> VectorDBCapabilities:
        return VectorDBCapabilities(spaces_per_org=True, supports_sparse_vectors=False)

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        if collection_name not in self.collections:
            return VectorCollectionInfo(name=collection_name, exists=False)
        try:
            org = current_org_id()
        except Exception:
            org = None
        space = self.spaces.get(org) if org else None
        if space is None:
            return VectorCollectionInfo(name=collection_name, exists=True)
        return VectorCollectionInfo(name=collection_name, exists=True, dense_dimension=space[1])

    def _org_has_points(self, org: str) -> bool:
        if self.record_points.get(org, 0) > 0:
            return True
        for points in self.collections.values():
            for point in points.values():
                if ((point.payload or {}).get("metadata") or {}).get("orgId") == org:
                    return True
        return False

    async def upsert_points(self, collection_name: str, points: list[VectorPoint], *args: object, **kwargs: object) -> None:
        if self.before_upsert is not None:
            hook, self.before_upsert = self.before_upsert, None
            await hook(collection_name, points)
        if points:
            orgs = {str(((p.payload or {}).get("metadata") or {}).get("orgId") or "") for p in points}
            models = {str(((p.payload or {}).get("metadata") or {}).get("embeddingModel") or "") for p in points}
            dims = {len(p.dense_vector or []) for p in points}
            assert len(orgs) == 1 and len(models) == 1 and len(dims) == 1
            org, model, dim = next(iter(orgs)), next(iter(models)), next(iter(dims))
            wanted = (model, dim)
            current = self.spaces.get(org)
            if current is not None and current != wanted:
                if self._org_has_points(org):
                    raise SpaceMismatch(f"the organisation's embedding space is {current}, not {wanted}")
                self.spaces[org] = wanted
            elif current is None:
                self.spaces[org] = wanted
        await super().upsert_points(collection_name, points, *args, **kwargs)

    async def query_nearest_points(
        self, collection_name: str, requests: list[HybridSearchRequest],
    ) -> list[list[SearchResult]]:
        try:
            org = current_org_id()
        except Exception:
            org = None
        space = self.spaces.get(org) if org else None
        if space is not None:
            for req in requests:
                if req.dense_query is not None and len(req.dense_query) != space[1]:
                    raise SpaceMismatch(
                        f"the query has {len(req.dense_query)} dimensions; the organisation's embedding space has {space[1]}"
                    )
        return await super().query_nearest_points(collection_name, requests)


def _projector(world: World, *, configured_model: Callable[[], Awaitable[str]] | None = None) -> MemoryProjector:
    kwargs: dict[str, object] = {
        "period_seconds": 3600.0,
        "clock": lambda: world.clock[0],
        "sparse": world.sparse,
    }
    if configured_model is not None:
        kwargs["configured_model"] = configured_model
    return MemoryProjector(world.index, world.authority, world.embedder, world.watermarks, logger, **kwargs)  # type: ignore[arg-type]


async def _point_models(world: World, partition: PartitionKey) -> set[str]:
    with for_org(world.org, job="test"):
        held = await world.index.indexed(world.org, partition)
    return {getattr(h, "model", "") for h in held}


async def test_window1_check_to_commit_stale_point_is_cleared_before_write_and_space_replaces() -> None:
    """Window 1: a reset lands between ``reset_since`` and ``upsert``, leaving a stale-model point that pins the org's
    space. The reconciler deletes the stale-model point before writing and replaces the space with the new model."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))

    # Simulate reset landing in the window after reset_since() returned False and before upsert_points() commits.
    async def reset_between_check_and_commit(_col: str, _pts: list[VectorPoint]) -> None:
        with for_org(world.org, job="test"):
            await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

    db.before_upsert = reset_between_check_and_commit
    await world.run(_projector(world).catch_up(world.org, PERSON))

    # The stale-model point landed after the reset and holds the org's space to OLD_MODEL.
    assert db.spaces[world.org] == (OLD_MODEL, OLD_DIM)
    assert await world.held(PERSON) == {"item-1": "v1"}

    # Switch to NEW_MODEL; reconciler must clear the stale-model point first so org_space_replace_empty succeeds.
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    stored_model = NEW_MODEL

    async def read_stored() -> str:
        return stored_model

    with for_org(world.org, job="test"):
        round_result = await _projector(world, configured_model=read_stored).reconcile_due(world.org)
        cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))

    assert round_result.failed == 0 and round_result.incomplete == 0 and round_result.reconciled == 1
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert cov.outcome is Outcome.COMPLETE
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}


async def test_window2_reset_to_save_current_generation_stale_point_is_recovered_immediately() -> None:
    """Window 2: a pass starts after ``finish_reset`` and before the new model is saved, so it writes a point of the
    current epoch and generation stamped with the outgoing model and advances the watermark. Once the new model is
    configured, ``reconcile_due`` recovers immediately without waiting a full reconcile period."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world).catch_up(world.org, PERSON))

    with for_org(world.org, job="test"):
        await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

    # Pass runs after finish_reset while config still holds OLD_MODEL: lands with the new generation and a fresh watermark.
    res = await world.run(_projector(world).catch_up(world.org, PERSON))
    assert res.complete is True
    assert db.spaces[world.org] == (OLD_MODEL, OLD_DIM)

    # New model is now saved; reconciler runs immediately (same clock, well before period_seconds elapses).
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)

    async def read_stored() -> str:
        return NEW_MODEL

    with for_org(world.org, job="test"):
        round_result = await _projector(world, configured_model=read_stored).reconcile_due(world.org)
        cov = await world.index.coverage(world.org, PERSON, world.authority.head(world.org, PERSON))

    assert round_result.failed == 0 and round_result.incomplete == 0 and round_result.reconciled == 1
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert cov.outcome is Outcome.COMPLETE
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}


async def test_multi_partition_stale_points_all_clear_before_first_write() -> None:
    """When two partitions of one org both hold stale-model points, ``reconcile_due`` clears both before writing either
    so the first partition's write succeeds in the same round without ``SpaceMismatch``."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    world.authority.put(world.org, world.item(OTHER, 2))
    await world.run(_projector(world).catch_up(world.org, PERSON))
    await world.run(_projector(world).catch_up(world.org, OTHER))
    assert db.spaces[world.org] == (OLD_MODEL, OLD_DIM)

    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)

    async def read_stored() -> str:
        return NEW_MODEL

    with for_org(world.org, job="test"):
        round_result = await _projector(world, configured_model=read_stored).reconcile_due(world.org)

    assert round_result.failed == 0 and round_result.incomplete == 0 and round_result.reconciled == 2
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await world.held(OTHER) == {"item-2": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}
    assert await _point_models(world, OTHER) == {NEW_MODEL}


async def test_catch_up_on_new_partition_clears_sibling_stale_points_and_forgets_sibling_watermark() -> None:
    """A wake-up on a new partition while a sibling partition holds a stale-model point clears the sibling's stale
    points, forgets the sibling's watermark (so coverage does not vouch for deleted points), and projects cleanly."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(OTHER, 2))
    await world.run(_projector(world).catch_up(world.org, OTHER))
    assert db.spaces[world.org] == (OLD_MODEL, OLD_DIM)

    # New model is active; a brand-new partition PERSON wakes up before reconcile_due runs.
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))

    async def read_stored() -> str:
        return NEW_MODEL

    result = await world.run(_projector(world, configured_model=read_stored).catch_up(world.org, PERSON))
    assert result.complete is True
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await world.held(OTHER) == {}

    # OTHER's watermark was forgotten when its stale points were cleared, so coverage never vouches for missing points.
    with for_org(world.org, job="test"):
        other_cov = await world.index.coverage(world.org, OTHER, world.authority.head(world.org, OTHER))
    assert other_cov.outcome is Outcome.INCOMPLETE

    # The next reconcile_due refills OTHER with NEW_MODEL.
    with for_org(world.org, job="test"):
        round_result = await _projector(world, configured_model=read_stored).reconcile_due(world.org)
        other_cov = await world.index.coverage(world.org, OTHER, world.authority.head(world.org, OTHER))
    assert round_result.failed == 0 and round_result.reconciled == 1
    assert other_cov.outcome is Outcome.COMPLETE
    assert await world.held(OTHER) == {"item-2": "v1"}
    assert await _point_models(world, OTHER) == {NEW_MODEL}


async def test_stale_cached_worker_never_deletes_new_models_points() -> None:
    """A worker that missed the model-change notification still holds the old model in its config cache. Before
    deleting points whose ``embeddingModel`` differs, it reads the stored config fresh (``use_cache=False``), sees the
    newer model is configured, deletes nothing, writes nothing, and refreshes its config cache."""
    cfg = config_service(embedding_config("openai", "old"))
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake", config=cfg)

    host = MemoryIndexHost(
        retrieval=lambda: _async(None),
        config_service=cfg,
        authority=world.authority,  # type: ignore[arg-type]
        logger=logger,
    )
    # Prime Worker A's config cache with the old model.
    assert await host._model() == OLD_MODEL

    # Another worker switches to NEW_MODEL (notification missed by Worker A) and writes NEW_MODEL's points.
    await switch_embedding_model(cfg, embedding_config("openai", "new"), notify=False)
    assert await host._model() == OLD_MODEL  # cache still stale until bypassed

    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world, configured_model=host._stored_model).catch_up(world.org, PERSON))
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)

    # Worker A runs reconcile_due, direct reconcile, and catch_up with its stale OLD_MODEL embedder.
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    stale_projector = _projector(world, configured_model=host._stored_model)
    with for_org(world.org, job="test"):
        round_result = await stale_projector.reconcile_due(world.org)
        direct_result = await stale_projector.reconcile(world.org, PERSON)
        catch_up_result = await stale_projector.catch_up(world.org, PERSON)

    assert round_result.reconciled == 0 and round_result.failed == 0 and round_result.incomplete == 1
    assert direct_result.complete is False
    assert catch_up_result.complete is False
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}
    # The fresh stored read also refreshed the config cache, so the host's next build sees NEW_MODEL.
    assert await host._model() == NEW_MODEL


async def test_write_aborts_when_new_model_is_saved_during_window2_embed() -> None:
    """A Window-2 pass starts with the old model after ``finish_reset``; the new model is saved while the batch is
    embedding. ``_write`` checks the stored model right before ``upsert`` and stops without pinning the space."""
    cfg = config_service(embedding_config("openai", "old"))
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake", config=cfg)
    embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.embedder = embedder
    world.authority.put(world.org, world.item(PERSON, 1))

    host = MemoryIndexHost(
        retrieval=lambda: _async(None),
        config_service=cfg,
        authority=world.authority,  # type: ignore[arg-type]
        logger=logger,
    )
    with for_org(world.org, job="test"):
        await reset_for_model_change(world.index, world.registry, world.org, org_scoped=True)

    async def save_new_model_mid_embed() -> None:
        await switch_embedding_model(cfg, embedding_config("openai", "new"), notify=False)

    embedder.before_embed = save_new_model_mid_embed
    res = await world.run(_projector(world, configured_model=host._stored_model).catch_up(world.org, PERSON))

    assert res.complete is False
    assert await world.held(PERSON) == {}
    assert world.org not in db.spaces


async def test_space_mismatch_held_by_records_is_not_swallowed() -> None:
    """When another collection (records) holds the org's space to the old model, no stale memory point exists to clear
    and ``SpaceMismatch`` propagates."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    db.spaces[world.org] = (OLD_MODEL, OLD_DIM)
    db.record_points[world.org] = 1
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))

    async def read_stored() -> str:
        return NEW_MODEL

    with for_org(world.org, job="test"), pytest.raises(SpaceMismatch):
        await _projector(world, configured_model=read_stored).reconcile(world.org, PERSON)


async def test_legacy_watermark_without_model_recovers_stuck_org_and_keeps_healthy_points() -> None:
    """A pre-fix watermark lacks the ``model`` field. If held points are of the old model, ``reconcile_due`` recovers
    them immediately; if held points already match the configured model, no re-embedding happens."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world).catch_up(world.org, PERSON))

    # Strip "model" from the stored watermark to simulate a pre-fix watermark.
    key = world.watermarks.key(world.index.collection, world.org, PERSON)
    raw = await world.config.get_config(key, use_cache=False)
    assert isinstance(raw, dict)
    raw_without_model = {k: v for k, v in raw.items() if k != "model"}
    assert await world.config.compare_and_set_config(key, raw, raw_without_model)

    # Healthy org (same model): stamps model onto the watermark with zero embedding calls.
    same_embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.embedder = same_embedder
    with for_org(world.org, job="test"):
        r_same = await _projector(world).reconcile_due(world.org)
    assert r_same.reconciled == 1 and r_same.failed == 0 and same_embedder.embed_calls == 0

    # Strip "model" again and switch to NEW_MODEL: stuck pre-fix org recovers immediately.
    raw_after = await world.config.get_config(key, use_cache=False)
    assert isinstance(raw_after, dict)
    assert await world.config.compare_and_set_config(key, raw_after, raw_without_model)
    new_embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.embedder = new_embedder

    async def read_stored() -> str:
        return NEW_MODEL

    with for_org(world.org, job="test"):
        r_new = await _projector(world, configured_model=read_stored).reconcile_due(world.org)
    assert r_new.reconciled == 1 and r_new.failed == 0
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await _point_models(world, PERSON) == {NEW_MODEL}


async def test_direct_reconcile_clears_own_and_sibling_stale_points_before_write() -> None:
    """Direct ``reconcile`` (e.g. from ``catch_up``) clears stale-model points in the target partition and any sibling
    partition before writing so ``org_space_replace_empty`` succeeds on the first write."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    world.authority.put(world.org, world.item(OTHER, 2))
    await world.run(_projector(world).catch_up(world.org, PERSON))
    await world.run(_projector(world).catch_up(world.org, OTHER))

    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)

    async def read_stored() -> str:
        return NEW_MODEL

    result = await world.run(_projector(world, configured_model=read_stored).reconcile(world.org, PERSON))
    assert result.complete is True
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}
    assert await world.held(OTHER) == {}


async def test_stale_cached_worker_hitting_space_mismatch_on_new_partition_keeps_sibling_points() -> None:
    """When a stale-cached worker projects a new partition and hits ``SpaceMismatch`` against another partition's
    newer-model points, reading the stored config stops it without deleting the newer-model points."""
    cfg = config_service(embedding_config("openai", "new"))
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake", config=cfg)

    host = MemoryIndexHost(
        retrieval=lambda: _async(None),
        config_service=cfg,
        authority=world.authority,  # type: ignore[arg-type]
        logger=logger,
    )
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.authority.put(world.org, world.item(OTHER, 2))
    await world.run(_projector(world, configured_model=host._stored_model).catch_up(world.org, OTHER))
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)

    # A stale worker (embedder still OLD_MODEL) tries to reconcile a new partition PERSON.
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    # Simulate _write racing past its pre-write check (e.g., model saved right before upsert) into SpaceMismatch:
    stale_projector = _projector(world, configured_model=host._stored_model)
    calls = 0

    async def stored_after_write() -> str:
        nonlocal calls
        calls += 1
        return OLD_MODEL if calls == 1 else NEW_MODEL

    stale_projector._configured_model = stored_after_write
    result = await world.run(stale_projector.reconcile(world.org, PERSON))
    assert result.complete is False
    assert db.spaces[world.org] == (NEW_MODEL, NEW_DIM)
    assert await world.held(OTHER) == {"item-2": "v1"}
    assert await _point_models(world, OTHER) == {NEW_MODEL}


async def test_stale_model_clear_failure_still_sweeps_erased_owners() -> None:
    """If ``_clear_stale_model`` fails on one held partition during ``reconcile_due``, the round logs the failure,
    leaves due partitions incomplete, and still runs ``_sweep`` so erased owners' partitions are deleted."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    world.authority.put(world.org, world.item(OTHER, 2))
    await world.run(_projector(world).catch_up(world.org, PERSON))
    await world.run(_projector(world).catch_up(world.org, OTHER))

    # Erase OTHER's owner from the authority while switching to NEW_MODEL.
    world.authority.erase_owner(world.org, OTHER)
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)

    async def fail_on_person(org_id: str, partition: PartitionKey) -> object:
        if partition == PERSON:
            raise ConnectionError("store hiccup")
        return await real_indexed(org_id, partition)

    real_indexed = world.index.indexed
    world.index.indexed = fail_on_person  # type: ignore[method-assign]
    with for_org(world.org, job="test"):
        result = await _projector(world).reconcile_due(world.org)
    world.index.indexed = real_indexed  # type: ignore[method-assign]

    assert result.failed == 1 and result.reconciled == 0 and result.incomplete >= 1
    assert result.swept == 1 and result.sweep_failed == 0
    assert await world.held(OTHER) == {}


async def test_direct_reconcile_rechecks_stored_model_before_deleting_sibling_points() -> None:
    """If the stored model moves while ``reconcile`` is clearing stale points in ``partition`` and scanning siblings,
    ``_clear_stale_model`` rechecks the stored config, leaves sibling points of the newer model untouched, and returns
    ``complete=False``."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world).catch_up(world.org, PERSON))

    # Simulate a second model ("openai:v3") being saved after PERSON's check passes but before OTHER is cleared.
    v3_model = "openai:v3"
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    checks = 0

    async def moving_stored_model() -> str:
        nonlocal checks
        checks += 1
        if checks == 1:
            return NEW_MODEL
        # Before the sibling clear check runs, another worker wrote OTHER under v3.
        return v3_model

    # Seed a sibling point already stamped with v3_model in OTHER concurrently.
    with for_org(world.org, job="test"):
        fence = await world.index.fence()
    db.collections[world.index.collection]["00000000-0000-4000-8000-000000000099"] = VectorPoint(
        id="00000000-0000-4000-8000-000000000099",
        dense_vector=[1.0] * NEW_DIM,
        payload={
            "page_content": "v3 item",
            "metadata": {
                "orgId": world.org,
                "partitionKey": str(OTHER),
                "ownerId": OTHER.owner_id,
                "itemId": "item-99",
                "itemVersion": "v1",
                "embedEpoch": fence.token,
                "memoryGeneration": 0,
                "itemLayout": "layout-v3",
                "spanCount": 1,
                "embeddingModel": v3_model,
            },
        },
    )

    result = await world.run(_projector(world, configured_model=moving_stored_model).reconcile(world.org, PERSON))
    assert result.complete is False
    assert checks == 2
    assert await world.held(OTHER) == {"item-99": "v1"}
    assert await _point_models(world, OTHER) == {v3_model}


async def test_concurrent_reconciler_stale_delete_never_removes_new_model_replacement() -> None:
    """``delete_stale_model_items`` excludes points already written under ``model`` via ``must_not``, so a delayed
    delete from a concurrent reconciler never removes a replacement that another worker just wrote."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world).catch_up(world.org, PERSON))

    # A concurrent reconciler issues a delayed stale-model delete for item-1 after NEW_MODEL already replaced it.
    with for_org(world.org, job="test"):
        await world.index.delete_stale_model_items(world.org, PERSON, ["item-1"], NEW_MODEL)

    assert await world.held(PERSON) == {"item-1": "v1"}
    assert await _point_models(world, PERSON) == {NEW_MODEL}

    # Verify pgvector's SQL filter compiler accepts must_not on metadata.embeddingModel cleanly.
    flt = await db.filter_collection(
        must={"metadata.orgId": world.org, "metadata.partitionKey": str(PERSON), "metadata.itemId": ["item-1"]},
        must_not={"metadata.embeddingModel": NEW_MODEL},
    )
    compiled = compile_filter(flt, first_param=3)
    assert compiled.needs_text is True
    assert "NOT coalesce(" in compiled.where
    assert ["metadata", "embeddingModel"] in compiled.params
    assert [NEW_MODEL] in compiled.params


async def test_paused_outgoing_pass_cannot_republish_watermark_after_model_switch() -> None:
    """An outgoing-model pass that already verified its write and paused before ``_advance`` must not republish a
    stale-model watermark after the new model is saved and cleanup forgot the watermark."""
    cfg = config_service(embedding_config("openai", "old"))
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake", config=cfg)
    host = MemoryIndexHost(
        retrieval=lambda: _async(None),
        config_service=cfg,
        authority=world.authority,  # type: ignore[arg-type]
        logger=logger,
    )
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world, configured_model=host._stored_model).catch_up(world.org, PERSON))

    with for_org(world.org, job="test"):
        fence = await world.index.fence()
        generation = await world.index.generation(world.org)
    head = world.authority.head(world.org, PERSON)
    outgoing_projector = _projector(world, configured_model=host._stored_model)

    # New model is saved and incoming recovery forgets the partition watermark and removes stale points.
    await switch_embedding_model(cfg, embedding_config("openai", "new"))
    with for_org(world.org, job="test"):
        await world.watermarks.forget(world.index.collection, world.org, PERSON)
        await world.index.delete_stale_model_items(world.org, PERSON, ["item-1"], NEW_MODEL)

    # The paused outgoing pass now attempts to commit its watermark: refused because the stored model moved on.
    with for_org(world.org, job="test"):
        advanced = await outgoing_projector._advance(world.org, PERSON, fence, generation, head, full=True)
    assert advanced is False
    assert await world.watermarks.get(world.index.collection, world.org, PERSON) is None


async def test_coverage_and_search_report_incomplete_on_stale_model_watermark() -> None:
    """``MemoryIndex.coverage(..., model=...)`` and ``MemorySearch.search`` treat a watermark stamped with a different
    embedding model as ``index_rebuilding`` (never certifying ``SearchOutcome.NONE``), while legacy watermarks without
    a ``model`` field remain compatible."""
    db = _OrgSpaceVectorDB()
    world = World(db, "pgvector-fake")
    world.embedder = _ModelEmbedder(OLD_MODEL, OLD_DIM)
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(_projector(world).catch_up(world.org, PERSON))
    head = world.authority.head(world.org, PERSON)

    # Remove the old-model points while leaving the old-model watermark in place (simulating interrupted refill or late publish).
    with for_org(world.org, job="test"):
        await world.index.delete_stale_model_items(world.org, PERSON, ["item-1"], NEW_MODEL)
        cov = await world.index.coverage(world.org, PERSON, head, model=NEW_MODEL)
    assert (cov.outcome, cov.reason) == (Outcome.INCOMPLETE, "index_rebuilding")

    new_embedder = _ModelEmbedder(NEW_MODEL, NEW_DIM)
    searcher = MemorySearch(world.index, new_embedder, logger)
    with for_org(world.org, job="test"):
        answer = await searcher.search(world.org, PERSON, "line 1", authority_seq=head)
    assert answer.outcome is SearchOutcome.INCOMPLETE
    assert "index_rebuilding" in answer.reasons
    assert "dense_unavailable" in answer.reasons

    # Legacy watermark without "model" field stays compatible and reports COMPLETE.
    key = world.watermarks.key(world.index.collection, world.org, PERSON)
    raw = await world.config.get_config(key, use_cache=False)
    assert isinstance(raw, dict)
    raw_without_model = {k: v for k, v in raw.items() if k != "model"}
    assert await world.config.compare_and_set_config(key, raw, raw_without_model)
    with for_org(world.org, job="test"):
        legacy_cov = await world.index.coverage(world.org, PERSON, head, model=NEW_MODEL)
    assert legacy_cov.outcome is Outcome.COMPLETE


async def _async(value: object) -> object:
    return value
