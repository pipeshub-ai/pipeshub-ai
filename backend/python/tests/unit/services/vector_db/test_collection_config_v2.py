"""CollectionConfig v2: quantization encodings, memory tiers, the operator knobs, and how each store maps or refuses them."""

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client.http.models import (
    BinaryQuantization,
    BinaryQuantizationConfig,
    BinaryQuantizationEncoding,
    BinaryQuantizationQueryEncoding,
    Datatype,
    Disabled,
    HnswConfig,
    IntegerIndexParams,
    KeywordIndexParams,
    Memory,
    PayloadSchemaType,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SparseIndexParams,
    SparseVectorParams,
    TurboQuantization,
    VectorParams,
)

from app.services.vector_db import storage_layout as sl
from app.services.vector_db.errors import ServerVersionUnknown, UnsupportedStorageLayout
from app.services.vector_db.models import (
    BinaryEncoding,
    BinaryQueryEncoding,
    CollectionConfig,
    DenseQuantization,
    HybridSearchRequest,
    MemoryTier,
    QuantizationType,
    StorageTiers,
    TurboBits,
)
from app.services.vector_db.qdrant import qdrant as q
from app.services.vector_db.qdrant.memory_sizing import collection_footprint
from app.services.vector_db.qdrant.utils import (
    DEFAULT_OVERSAMPLING,
    QDRANT_OVERSAMPLING_ENV,
    dense_search_params,
)
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    from app.services.vector_db.opensearch.opensearch import OpenSearchService
    from app.services.vector_db.pgvector.pgvector import PgVectorService
    from app.services.vector_db.redis.redis_vector import RedisVectorService

_ALL_ENVS = (
    sl.PRESET_ENV, sl.QUANTIZATION_ENV, sl.BINARY_ENCODING_ENV, sl.BINARY_QUERY_ENCODING_ENV,
    sl.TURBO_BITS_ENV, *sl.TIER_ENVS.values(), QDRANT_OVERSAMPLING_ENV, q.QDRANT_DENSE_DATATYPE_ENV,
    q.QDRANT_MAX_SEGMENT_SIZE_KB_ENV,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for name in _ALL_ENVS:
        monkeypatch.delenv(name, raising=False)


def _low_memory() -> CollectionConfig:
    return sl.configured_collection_config(CollectionConfig(embedding_size=8))


# ---- the model -------------------------------------------------------------------------------------------------------------


class TestModel:
    def test_defaults_are_unchanged_and_choose_nothing(self) -> None:
        cfg = CollectionConfig()
        assert cfg.quantization == QuantizationType.SCALAR and not cfg.quantization_configured
        assert (cfg.on_disk_vectors, cfg.on_disk_sparse, cfg.on_disk_hnsw, cfg.quantization_always_ram) == (True, True, True, False)
        assert cfg.tiers.configured() == {}
        assert cfg.binary_encoding is None and cfg.binary_query_encoding is None and cfg.turbo_bits is None
        assert not cfg.uses_v2_storage()

    @pytest.mark.parametrize("kwargs", [
        {"binary_encoding": BinaryEncoding.TWO_BITS},
        {"binary_query_encoding": BinaryQueryEncoding.SCALAR8BITS},
        {"turbo_bits": TurboBits.BITS2},
        {"quantization": QuantizationType.BINARY, "turbo_bits": TurboBits.BITS2},
        {"tiers": StorageTiers(originals=MemoryTier.PINNED)},
        {"tiers": StorageTiers(payload=MemoryTier.PINNED)},
    ])
    def test_a_combination_no_store_builds_is_refused(self, kwargs) -> None:
        with pytest.raises(ValueError):
            CollectionConfig(**kwargs)


# ---- operator knobs --------------------------------------------------------------------------------------------------------


class TestKnobs:
    def test_unset_returns_the_base_untouched(self) -> None:
        base = CollectionConfig(embedding_size=8)
        assert sl.configured_collection_config(base) is base

    def test_low_memory_preset_is_stagings_layout(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low-memory")
        cfg = _low_memory()
        assert cfg.quantization == QuantizationType.BINARY and cfg.quantization_configured
        assert cfg.binary_encoding == BinaryEncoding.ONE_BIT
        assert cfg.binary_query_encoding == BinaryQueryEncoding.SCALAR8BITS
        assert cfg.tiers == StorageTiers(quantized=MemoryTier.PINNED, hnsw=MemoryTier.CACHED)
        assert (cfg.on_disk_vectors, cfg.on_disk_sparse, cfg.on_disk_hnsw) == (True, True, True)

    def test_balanced_preset_is_the_autotuners_target(self, monkeypatch) -> None:
        from app.services.vector_db.layout_autotune.model import (
            BALANCED_HNSW_MEMORY,
            BALANCED_QUANTIZATION,
        )

        monkeypatch.setenv(sl.PRESET_ENV, "balanced")
        cfg = _low_memory()
        assert cfg.quantization == QuantizationType.TURBO and cfg.quantization_configured
        assert cfg.turbo_bits == BALANCED_QUANTIZATION.turbo_bits == TurboBits.BITS2
        assert cfg.tiers == StorageTiers(quantized=BALANCED_QUANTIZATION.memory, hnsw=BALANCED_HNSW_MEMORY)
        assert cfg.binary_encoding is None

    def test_knobs_override_the_preset(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low_memory")
        monkeypatch.setenv(sl.BINARY_ENCODING_ENV, "two_bits")
        monkeypatch.setenv(sl.TIER_ENVS["hnsw"], "cold")
        cfg = _low_memory()
        assert cfg.binary_encoding == BinaryEncoding.TWO_BITS
        assert cfg.tiers.hnsw == MemoryTier.COLD and cfg.tiers.quantized == MemoryTier.PINNED

    def test_another_quantization_drops_the_presets_encodings(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low_memory")
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "scalar")
        cfg = _low_memory()
        assert cfg.quantization == QuantizationType.SCALAR and cfg.quantization_configured
        assert cfg.binary_encoding is None and cfg.binary_query_encoding is None

    def test_turbo_bits_accept_numbers(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "turbo")
        monkeypatch.setenv(sl.TURBO_BITS_ENV, "1.5")
        assert _low_memory().turbo_bits == TurboBits.BITS1_5

    def test_an_unknown_value_is_ignored(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "int3")
        monkeypatch.setenv(sl.TIER_ENVS["hnsw"], "warm")
        monkeypatch.setenv(sl.PRESET_ENV, "tiny")
        cfg = _low_memory()
        assert cfg == CollectionConfig(embedding_size=8)

    def test_an_impossible_combination_raises(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.BINARY_ENCODING_ENV, "one_bit")
        with pytest.raises(ValueError):
            _low_memory()
        monkeypatch.delenv(sl.BINARY_ENCODING_ENV)
        monkeypatch.setenv(sl.TIER_ENVS["originals"], "pinned")
        with pytest.raises(ValueError):
            _low_memory()


# ---- Qdrant: create ---------------------------------------------------------------------------------------------------------


def _qdrant(version: str | None = "1.20.2") -> q.QdrantService:
    svc = q.QdrantService.__new__(q.QdrantService)
    client = MagicMock()
    client.create_collection = AsyncMock()
    client.update_collection = AsyncMock()
    if version is None:
        client.info = AsyncMock(side_effect=RuntimeError("down"))
    else:
        client.info = AsyncMock(return_value=SimpleNamespace(version=version))
    svc._client_override = client
    svc._client_kwargs = None
    svc._reconcile_deferred_logged = set()
    return svc


class TestQdrantCreate:
    @pytest.mark.parametrize("version", ["1.18.3", None])
    async def test_default_on_a_server_without_tiers_sends_only_the_legacy_flags(self, version) -> None:
        svc = _qdrant(version)
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        kw = svc.client.create_collection.call_args.kwargs
        dense = kw["vectors_config"]["dense"]
        assert dense.on_disk is True and dense.memory is None
        assert kw["sparse_vectors_config"]["sparse"].index.memory is None
        assert kw["hnsw_config"].on_disk is True and kw["hnsw_config"].memory is None
        scalar = kw["quantization_config"].scalar
        assert scalar.type == ScalarType.INT8 and scalar.always_ram is False and scalar.memory is None
        assert "payload" not in kw and "on_disk_payload" not in kw

    @pytest.mark.parametrize("version", ["1.19.2", "1.20.2"])
    async def test_default_on_a_tiered_server_is_the_balanced_layout(self, version) -> None:
        svc = _qdrant(version)
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        kw = svc.client.create_collection.call_args.kwargs
        turbo = kw["quantization_config"]
        assert isinstance(turbo, TurboQuantization) and turbo.turbo.bits.value == "bits2"
        assert turbo.turbo.memory == Memory.PINNED and turbo.turbo.always_ram is True
        assert kw["hnsw_config"].memory == Memory.CACHED and kw["hnsw_config"].on_disk is True
        # The originals stay memory-mapped from disk: only rescoring reads them.
        assert kw["vectors_config"]["dense"].on_disk is True and kw["vectors_config"]["dense"].memory is None

    @pytest.mark.parametrize("version, config", [
        ("1.20.2", CollectionConfig(embedding_size=8)),
        ("1.18.3", CollectionConfig(embedding_size=8)),
        ("1.20.2", CollectionConfig(embedding_size=8, quantization=QuantizationType.NONE)),
    ])
    async def test_dense_originals_are_float16_by_default(self, version, config) -> None:
        svc = _qdrant(version)
        await svc.create_collection("c", config)
        assert svc.client.create_collection.call_args.kwargs["vectors_config"]["dense"].datatype == Datatype.FLOAT16

    @pytest.mark.parametrize("raw, expected", [
        ("", Datatype.FLOAT16),
        ("float32", None),
        (" FLOAT32 ", None),
        ("bfloat16", Datatype.FLOAT16),
        ("uint8", Datatype.FLOAT16),
    ])
    async def test_dense_datatype_env(self, monkeypatch, raw, expected) -> None:
        svc = _qdrant()
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        default = svc.client.create_collection.call_args.kwargs["vectors_config"]["dense"]
        monkeypatch.setenv(q.QDRANT_DENSE_DATATYPE_ENV, raw)
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        dense = svc.client.create_collection.call_args.kwargs["vectors_config"]["dense"]
        assert dense.datatype == expected
        # float32 sends no datatype: the request is the one sent before the setting existed.
        assert dense.model_dump(exclude={"datatype"}) == default.model_dump(exclude={"datatype"})

    @pytest.mark.parametrize("config", [
        CollectionConfig(embedding_size=8, quantization=QuantizationType.SCALAR, quantization_configured=True),
        CollectionConfig(embedding_size=8, tiers=StorageTiers(hnsw=MemoryTier.PINNED)),
        CollectionConfig(embedding_size=8, quantization=QuantizationType.NONE),
    ])
    async def test_a_chosen_layout_is_not_replaced_by_the_default(self, config) -> None:
        svc = _qdrant("1.20.2")
        await svc.create_collection("c", config)
        assert not isinstance(svc.client.create_collection.call_args.kwargs.get("quantization_config"), TurboQuantization)

    @pytest.mark.parametrize("env", [
        {sl.QUANTIZATION_ENV: "turbo", sl.TURBO_BITS_ENV: "2"},
        {sl.QUANTIZATION_ENV: "turbo"},
        {sl.QUANTIZATION_ENV: "binary"},
    ])
    async def test_a_chosen_quantization_without_tiers_is_pinned_with_the_graph_cached(self, monkeypatch, env) -> None:
        """A quantization env alone used to leave the copy and the graph cold, so every query read them from disk."""
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        svc = _qdrant("1.20.2")
        await svc.create_collection("c", sl.new_collection_config(8, enable_sparse=True))
        kw = svc.client.create_collection.call_args.kwargs
        inner = next(v for v in vars(kw["quantization_config"]).values() if v is not None)
        assert inner.memory == Memory.PINNED and inner.always_ram is True
        assert kw["hnsw_config"].memory == Memory.CACHED
        # The full vectors stay on disk.
        assert kw["vectors_config"]["dense"].on_disk is True and kw["vectors_config"]["dense"].memory is None

    async def test_a_chosen_int8_copy_is_cached_not_pinned(self, monkeypatch) -> None:
        """The layout autotuner never moves an int8 copy, so a pinned one could only grow past the budget."""
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "scalar")
        svc = _qdrant("1.20.2")
        await svc.create_collection("c", sl.new_collection_config(8, enable_sparse=True))
        kw = svc.client.create_collection.call_args.kwargs
        assert kw["quantization_config"].scalar.memory == Memory.CACHED
        assert not kw["quantization_config"].scalar.always_ram
        assert kw["hnsw_config"].memory == Memory.CACHED

    async def test_an_explicit_cold_tier_still_wins(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "turbo")
        monkeypatch.setenv(sl.TURBO_BITS_ENV, "2")
        monkeypatch.setenv(sl.TIER_ENVS["quantized"], "cold")
        monkeypatch.setenv(sl.TIER_ENVS["hnsw"], "cold")
        svc = _qdrant("1.20.2")
        await svc.create_collection("c", sl.new_collection_config(8, enable_sparse=True))
        kw = svc.client.create_collection.call_args.kwargs
        assert kw["quantization_config"].turbo.memory == Memory.COLD
        assert kw["hnsw_config"].memory == Memory.COLD

    async def test_a_chosen_quantization_on_a_server_without_tiers_sends_no_tier(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.QUANTIZATION_ENV, "binary")
        svc = _qdrant("1.18.3")
        await svc.create_collection("c", sl.new_collection_config(8, enable_sparse=True))
        kw = svc.client.create_collection.call_args.kwargs
        assert kw["quantization_config"].binary.memory is None and kw["hnsw_config"].memory is None

    async def test_low_memory_preset(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low_memory")
        svc = _qdrant()
        await svc.create_collection("c", _low_memory())
        kw = svc.client.create_collection.call_args.kwargs
        binary = kw["quantization_config"].binary
        assert binary.encoding == BinaryQuantizationEncoding.ONE_BIT
        assert binary.query_encoding == BinaryQuantizationQueryEncoding.SCALAR8BITS
        assert binary.memory == Memory.PINNED and binary.always_ram is True
        # cached keeps on_disk true, so a server that ignored memory would still memory-map the graph
        assert kw["hnsw_config"].on_disk is True and kw["hnsw_config"].memory == Memory.CACHED
        assert kw["vectors_config"]["dense"].on_disk is True and kw["vectors_config"]["dense"].memory is None

    async def test_every_tier_is_sent(self) -> None:
        tiers = StorageTiers(
            originals=MemoryTier.CACHED, quantized=MemoryTier.COLD, hnsw=MemoryTier.PINNED,
            payload=MemoryTier.CACHED, sparse_index=MemoryTier.PINNED,
        )
        svc = _qdrant()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, tiers=tiers))
        kw = svc.client.create_collection.call_args.kwargs
        assert kw["vectors_config"]["dense"].memory == Memory.CACHED and kw["vectors_config"]["dense"].on_disk is True
        assert kw["quantization_config"].scalar.memory == Memory.COLD and kw["quantization_config"].scalar.always_ram is False
        assert kw["hnsw_config"].memory == Memory.PINNED and kw["hnsw_config"].on_disk is False
        index = kw["sparse_vectors_config"]["sparse"].index
        assert index.memory == Memory.PINNED and index.on_disk is False
        assert kw["payload"].memory == Memory.CACHED and kw["on_disk_payload"] is True

    async def test_turbo(self) -> None:
        svc = _qdrant()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, quantization=QuantizationType.TURBO, turbo_bits=TurboBits.BITS2))
        turbo = svc.client.create_collection.call_args.kwargs["quantization_config"]
        assert isinstance(turbo, TurboQuantization) and turbo.turbo.bits.value == "bits2"

    @pytest.mark.parametrize("version,config", [
        ("1.15.5", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED))),
        ("1.17.1", CollectionConfig(quantization=QuantizationType.TURBO)),
        ("1.19.2", CollectionConfig(quantization=QuantizationType.TURBO, turbo_bits=TurboBits.BITS8)),
        ("1.14.0", CollectionConfig(quantization=QuantizationType.BINARY, binary_encoding=BinaryEncoding.TWO_BITS)),
    ])
    async def test_an_older_server_is_refused_before_create(self, version, config) -> None:
        svc = _qdrant(version)
        with pytest.raises(UnsupportedStorageLayout):
            await svc.create_collection("c", config)
        svc.client.create_collection.assert_not_awaited()

    async def test_an_unreadable_version_refuses_a_chosen_tier_for_now(self) -> None:
        """Not sent: a reachable server whose version read failed may ignore the tier and build another layout. The
        refusal is retryable, unlike a release known to be too old."""
        svc = _qdrant(None)
        with pytest.raises(ServerVersionUnknown) as raised:
            await svc.create_collection("c", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)))
        assert not isinstance(raised.value, UnsupportedStorageLayout)
        svc.client.create_collection.assert_not_awaited()

    async def test_a_create_asks_a_recovered_server_inside_the_search_backoff(self) -> None:
        """A failed read backs searches off for a while; a create still asks, since the layout it picks is kept."""
        svc = _qdrant(None)
        svc._version, svc._version_expires_at = None, 0.0
        assert await svc._server_version() is None  # a search's read failed: searches now back off
        svc.client.info = AsyncMock(return_value=SimpleNamespace(version="1.20.2"))
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        turbo = svc.client.create_collection.call_args.kwargs["quantization_config"]
        assert isinstance(turbo, TurboQuantization)
        assert svc.client.info.await_count == 1
        await svc.create_collection("c2", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)))
        assert svc.client.info.await_count == 1  # the release it read now serves the next create too

    async def test_a_chosen_tier_is_not_refused_inside_the_search_backoff(self) -> None:
        svc = _qdrant(None)
        svc._version, svc._version_expires_at = None, 0.0
        assert await svc._server_version() is None
        svc.client.info = AsyncMock(return_value=SimpleNamespace(version="1.20.2"))
        await svc.create_collection("c", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)))
        svc.client.create_collection.assert_awaited_once()

    async def test_a_create_does_not_put_the_short_search_bound_on_its_version_read(self, monkeypatch) -> None:
        """A slow but healthy server would otherwise get the int8 fallback for good. With no bound at all a bounded read
        would give up at once; the reply comes only on the loop's next turn."""
        monkeypatch.setattr(q, "_SERVER_VERSION_READ_TIMEOUT_SECONDS", 0)
        svc = _qdrant(None)
        replied = asyncio.Event()

        async def slow_info() -> SimpleNamespace:
            asyncio.get_running_loop().call_soon(replied.set)
            await replied.wait()
            return SimpleNamespace(version="1.20.2")

        svc.client.info = AsyncMock(side_effect=slow_info)
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        assert isinstance(svc.client.create_collection.call_args.kwargs["quantization_config"], TurboQuantization)

    async def test_a_create_asks_again_once_the_release_it_knew_has_expired(self, monkeypatch) -> None:
        """Upgraded in place: a search's failed read must not stretch the old release over a create."""
        clock = [1000.0]
        monkeypatch.setattr(q.time, "monotonic", lambda: clock[0])
        svc = _qdrant("1.18.3")
        assert await svc._server_version() == (1, 18, 3)
        clock[0] += q._SERVER_VERSION_TTL_SECONDS + 1
        svc.client.info = AsyncMock(side_effect=RuntimeError("restarting"))
        assert await svc._server_version() == (1, 18, 3)  # a search keeps the old release and backs off
        svc.client.info = AsyncMock(return_value=SimpleNamespace(version="1.20.2"))
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        assert isinstance(svc.client.create_collection.call_args.kwargs["quantization_config"], TurboQuantization)

    async def test_a_chosen_tier_is_sent_once_the_version_reads(self) -> None:
        svc = _qdrant("1.20.2")
        await svc.create_collection("c", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)))
        svc.client.create_collection.assert_awaited_once()

    def test_payload_index_params(self) -> None:
        assert q.payload_index_params({"type": "keyword"}) == KeywordIndexParams(type="keyword")
        # A new collection's keyword index without a tier is asked for on disk (CollectionRegistry).
        assert q.payload_index_params({"type": "keyword", "on_disk": True}) == KeywordIndexParams(type="keyword", on_disk=True)
        assert q.payload_index_params({"type": "integer"}) == PayloadSchemaType.INTEGER
        cold = q.payload_index_params({"type": "keyword", "memory": "cold"})
        assert cold.memory == Memory.COLD and cold.on_disk is True
        pinned = q.payload_index_params({"type": "integer", "memory": "pinned"})
        assert isinstance(pinned, IntegerIndexParams) and pinned.memory == Memory.PINNED and pinned.on_disk is False


# ---- Qdrant: reconcile -------------------------------------------------------------------------------------------------------


def _info(
    quantization=None, *, hnsw=None, dense=None, sparse_index=None, payload=None, threads=1,
    segment_cap=q.DEFAULT_MAX_SEGMENT_SIZE_KB,
) -> SimpleNamespace:
    return SimpleNamespace(
        status="green",
        optimizer_status="ok",
        config=SimpleNamespace(
            params=SimpleNamespace(
                vectors={"dense": dense or VectorParams(size=8, distance="Cosine", on_disk=True)},
                sparse_vectors={"sparse": SparseVectorParams(index=sparse_index or SparseIndexParams(on_disk=True))},
                payload=payload,
            ),
            hnsw_config=hnsw or HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=True),
            optimizer_config=SimpleNamespace(max_optimization_threads=threads, max_segment_size=segment_cap),
            quantization_config=quantization,
        ),
    )


def _staging() -> SimpleNamespace:
    """What staging's records collection reports on Qdrant 1.20.2."""
    return _info(
        BinaryQuantization(binary=BinaryQuantizationConfig(memory="pinned", encoding="one_bit", query_encoding="scalar8bits")),
        hnsw=HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=True, memory="cached"),
    )


def _int8(always_ram=False, memory=None) -> ScalarQuantization:
    return ScalarQuantization(scalar=ScalarQuantizationConfig(type="int8", quantile=0.95, always_ram=always_ram, memory=memory))


class TestQdrantReconcile:
    def test_staging_matches_the_preset(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low_memory")
        assert q._pending_storage_patches(_staging(), _low_memory()) == []

    def test_the_default_config_leaves_staging_alone(self) -> None:
        assert q._pending_storage_patches(_staging(), CollectionConfig()) == []

    def test_a_binary_copy_with_always_ram_is_not_rebuilt_as_int8(self) -> None:
        info = _info(BinaryQuantization(binary=BinaryQuantizationConfig(always_ram=True, encoding="two_bits")))
        (patch,) = q._pending_storage_patches(info, CollectionConfig())
        assert patch.field == "quantization.always_ram"
        binary = patch.kwargs["quantization_config"].binary
        assert binary.always_ram is False and binary.encoding == BinaryQuantizationEncoding.TWO_BITS

    def test_legacy_always_ram_keeps_the_scalar_parameters(self) -> None:
        (patch,) = q._pending_storage_patches(_info(_int8(always_ram=True)), CollectionConfig())
        scalar = patch.kwargs["quantization_config"].scalar
        assert scalar.always_ram is False and scalar.type == ScalarType.INT8 and scalar.quantile == 0.95

    def test_a_chosen_quantization_is_applied_in_place(self) -> None:
        cfg = CollectionConfig(
            quantization=QuantizationType.BINARY, quantization_configured=True,
            binary_query_encoding=BinaryQueryEncoding.SCALAR8BITS,
        )
        (patch,) = q._pending_storage_patches(_info(_int8(memory="pinned")), cfg)
        assert patch.field == "quantization"
        binary = patch.kwargs["quantization_config"].binary
        # the copy stays where it was: one rebuild, not two
        assert binary.memory == Memory.PINNED and binary.query_encoding == BinaryQuantizationQueryEncoding.SCALAR8BITS

    def test_no_quantization_clears_the_vectors_and_the_collections_config_together(self) -> None:
        """With both levels set, removing only the vector's own config would leave the collection's in force."""
        dense = VectorParams(size=8, distance="Cosine", on_disk=True, quantization_config=_int8())
        cfg = CollectionConfig(quantization=QuantizationType.NONE, quantization_configured=True)
        (patch,) = q._pending_storage_patches(_info(_int8(), dense=dense), cfg)
        assert patch.kwargs["quantization_config"] == Disabled.DISABLED
        assert patch.kwargs["vectors_config"]["dense"].quantization_config == Disabled.DISABLED

    def test_no_quantization_with_only_the_vectors_config_clears_just_that(self) -> None:
        dense = VectorParams(size=8, distance="Cosine", on_disk=True, quantization_config=_int8())
        cfg = CollectionConfig(quantization=QuantizationType.NONE, quantization_configured=True)
        (patch,) = q._pending_storage_patches(_info(None, dense=dense), cfg)
        assert "quantization_config" not in patch.kwargs
        assert patch.kwargs["vectors_config"]["dense"].quantization_config == Disabled.DISABLED

    def test_changing_only_the_stored_encoding_keeps_the_query_encoding(self) -> None:
        """Qdrant replaces a binary config whole: an encoding the operator left unset keeps the collection's value."""
        cfg = CollectionConfig(
            quantization=QuantizationType.BINARY, quantization_configured=True, binary_encoding=BinaryEncoding.TWO_BITS,
        )
        (patch,) = q._pending_storage_patches(_staging(), cfg)
        binary = patch.kwargs["quantization_config"].binary
        assert binary.encoding == BinaryQuantizationEncoding.TWO_BITS
        assert binary.query_encoding == BinaryQuantizationQueryEncoding.SCALAR8BITS

    def test_an_encoding_the_operator_sets_still_wins(self) -> None:
        cfg = CollectionConfig(
            quantization=QuantizationType.BINARY, quantization_configured=True, binary_encoding=BinaryEncoding.TWO_BITS,
            binary_query_encoding=BinaryQueryEncoding.BINARY,
        )
        (patch,) = q._pending_storage_patches(_staging(), cfg)
        assert patch.kwargs["quantization_config"].binary.query_encoding == BinaryQuantizationQueryEncoding.BINARY

    def test_a_change_of_kind_takes_nothing_from_the_old_copy(self) -> None:
        cfg = CollectionConfig(quantization=QuantizationType.TURBO, quantization_configured=True)
        (patch,) = q._pending_storage_patches(_staging(), cfg)
        assert patch.kwargs["quantization_config"].turbo.bits is None

    def test_an_unchosen_type_is_not_compared(self) -> None:
        cfg = CollectionConfig(quantization=QuantizationType.BINARY)
        assert q._pending_storage_patches(_info(_int8()), cfg) == []

    def test_an_unset_encoding_is_not_compared(self) -> None:
        cfg = CollectionConfig(quantization=QuantizationType.BINARY, quantization_configured=True)
        info = _info(BinaryQuantization(binary=BinaryQuantizationConfig(encoding="two_bits")))
        assert q._pending_storage_patches(info, cfg) == []

    def test_choosing_none_disables(self) -> None:
        cfg = CollectionConfig(quantization=QuantizationType.NONE, quantization_configured=True)
        (patch,) = q._pending_storage_patches(_info(_int8()), cfg)
        assert patch.kwargs["quantization_config"] == Disabled.DISABLED

    def test_a_per_vector_quantization_is_patched_on_the_vector(self) -> None:
        dense = VectorParams(size=8, distance="Cosine", on_disk=True, quantization_config=_int8(always_ram=True))
        (patch,) = q._pending_storage_patches(_info(None, dense=dense), CollectionConfig())
        assert patch.kwargs["vectors_config"]["dense"].quantization_config.scalar.always_ram is False

    def test_a_chosen_tier_is_applied(self) -> None:
        cfg = CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED, quantized=MemoryTier.PINNED, payload=MemoryTier.CACHED))
        fields = [p.field for p in q._pending_storage_patches(_info(_int8()), cfg)]
        assert fields == ["quantization.memory", "hnsw.memory", "payload.memory"]

    def test_a_tier_nobody_chose_is_never_moved(self) -> None:
        info = _info(
            _int8(memory="cold"),
            hnsw=HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=False, memory="pinned"),
            dense=VectorParams(size=8, distance="Cosine", on_disk=False, memory="cached"),
            sparse_index=SparseIndexParams(on_disk=False, memory="pinned"),
        )
        assert q._pending_storage_patches(info, CollectionConfig()) == []

    def test_a_structure_without_a_tier_still_follows_the_legacy_flag(self) -> None:
        info = _info(_int8(), hnsw=HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=False))
        (patch,) = q._pending_storage_patches(info, CollectionConfig())
        assert patch.field == "hnsw.on_disk" and patch.kwargs["hnsw_config"].memory is None

    def test_threads_come_first(self, monkeypatch) -> None:
        monkeypatch.setenv(sl.PRESET_ENV, "low_memory")
        fields = [p.field for p in q._pending_storage_patches(_info(_int8(), threads=None, segment_cap=None), _low_memory())]
        assert fields == [
            "optimizers.max_optimization_threads", "optimizers.max_segment_size", "quantization", "hnsw.memory",
        ]

    def test_an_uncapped_collection_gets_the_segment_cap(self) -> None:
        (patch,) = q._pending_storage_patches(_info(_int8(), segment_cap=None), CollectionConfig())
        assert patch.field == "optimizers.max_segment_size"
        assert patch.kwargs["optimizers_config"].model_dump(exclude_none=True) == {"max_segment_size": 300_000}

    def test_the_operator_cap_replaces_another(self, monkeypatch) -> None:
        monkeypatch.setenv(q.QDRANT_MAX_SEGMENT_SIZE_KB_ENV, "1000000")
        (patch,) = q._pending_storage_patches(_info(_int8()), CollectionConfig())
        assert patch.kwargs["optimizers_config"].max_segment_size == 1_000_000

    def test_a_cap_left_to_qdrant_moves_nothing(self, monkeypatch) -> None:
        monkeypatch.setenv(q.QDRANT_MAX_SEGMENT_SIZE_KB_ENV, "0")
        assert q._pending_storage_patches(_info(_int8(), segment_cap=None), CollectionConfig()) == []
        assert q._pending_storage_patches(_info(_int8(), segment_cap=123_456), CollectionConfig()) == []

    async def test_a_live_float32_collection_is_left_alone(self) -> None:
        # The float16 default applies at creation only: reconcile neither patches the datatype nor recreates.
        svc = _qdrant()
        svc.client.get_collection = AsyncMock(return_value=_info(_int8()))
        assert await svc.reconcile_storage_layout("c", CollectionConfig()) is None
        svc.client.update_collection.assert_not_awaited()
        svc.client.create_collection.assert_not_awaited()
        svc.client.delete_collection.assert_not_called()

    async def test_reconcile_refuses_tiers_on_an_old_server(self) -> None:
        svc = _qdrant("1.15.5")
        svc.client.get_collection = AsyncMock(return_value=_info(_int8()))
        with pytest.raises(UnsupportedStorageLayout):
            await svc.reconcile_storage_layout("c", CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)))
        svc.client.update_collection.assert_not_awaited()

    async def test_a_deferral_with_pending_changes_is_logged_once_at_info(self, caplog) -> None:
        svc = _qdrant()
        busy = _info(_int8(), hnsw=HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=False))
        busy.optimizer_status = "indexing"
        svc.client.get_collection = AsyncMock(return_value=busy)
        with caplog.at_level(logging.INFO, logger="qdrant_service"):
            for _ in range(3):
                assert await svc.reconcile_storage_layout("c", CollectionConfig()) is None
        deferred = [r for r in caplog.records if r.getMessage() == "vector_db.storage_reconcile.deferred"]
        assert len(deferred) == 1 and deferred[0].levelno == logging.INFO
        assert log_record_fields(deferred[0]) == {"collection": "c", "pending": "hnsw.on_disk"}
        svc.client.update_collection.assert_not_awaited()

    async def test_nothing_pending_logs_no_deferral_and_rearms_it(self, caplog) -> None:
        svc = _qdrant()
        svc._reconcile_deferred_logged.add("c")
        settled = _info(_int8())
        settled.optimizer_status = "indexing"
        svc.client.get_collection = AsyncMock(return_value=settled)
        with caplog.at_level(logging.DEBUG, logger="qdrant_service"):
            logging.getLogger("qdrant_service").debug("test.control")  # a capture that sees nothing would pass assert_not_logged by accident
            assert await svc.reconcile_storage_layout("c", CollectionConfig()) is None
        assert_not_logged(caplog.records, "vector_db.storage_reconcile")
        assert "c" not in svc._reconcile_deferred_logged

    async def test_an_applied_change_is_logged_at_info(self, caplog) -> None:
        svc = _qdrant()
        info = _info(_int8(), hnsw=HnswConfig(m=16, ef_construct=256, full_scan_threshold=10000, on_disk=False))
        svc.client.get_collection = AsyncMock(return_value=info)
        with caplog.at_level(logging.INFO, logger="qdrant_service"):
            assert await svc.reconcile_storage_layout("c", CollectionConfig()) == "hnsw.on_disk"
        (applied,) = [r for r in caplog.records if r.getMessage() == "vector_db.storage_reconcile.applied"]
        assert applied.levelno == logging.INFO
        assert log_record_fields(applied) == {"collection": "c", "field": "hnsw.on_disk", "remaining": 0}


# ---- Qdrant: search ----------------------------------------------------------------------------------------------------------


def _profile(kind: str, encoding: str | None = None) -> DenseQuantization:
    """A collection's quantization as Qdrant names it, in the shared typed form."""
    k = QuantizationType(kind)
    if encoding and k == QuantizationType.BINARY:
        return DenseQuantization(k, binary_encoding=BinaryEncoding(encoding))
    if encoding and k == QuantizationType.TURBO:
        return DenseQuantization(k, turbo_bits=TurboBits(encoding))
    return DenseQuantization(k)


class TestSearchDefaults:
    @pytest.mark.parametrize("profile,oversampling,rescore", [
        (None, DEFAULT_OVERSAMPLING, True),
        (_profile("scalar"), 1.5, True),
        (_profile("binary"), 3.0, True),
        (_profile("binary", "one_bit"), 3.0, True),
        (_profile("binary", "one_and_half_bits"), 2.5, True),
        (_profile("binary", "two_bits"), 2.0, True),
        (_profile("turbo", "bits1"), 3.0, True),
        (_profile("turbo", "bits2"), 2.0, True),
    ])
    def test_defaults_per_quantization(self, profile, oversampling, rescore) -> None:
        params = dense_search_params(profile)
        assert params.quantization.oversampling == oversampling and params.quantization.rescore is rescore

    @pytest.mark.parametrize("profile", [_profile("none"), _profile("turbo"), _profile("turbo", "bits8")])
    def test_left_to_qdrant(self, profile) -> None:
        assert dense_search_params(profile).quantization is None

    @pytest.mark.parametrize("raw", ["invalid", "0.5", "inf", "nan"])
    def test_an_unusable_oversampling_leaves_both_defaults(self, monkeypatch, raw) -> None:
        """Ignored, not half-applied: TurboQuant 4-bit stays left to Qdrant (no rescore requested)."""
        monkeypatch.setenv(QDRANT_OVERSAMPLING_ENV, raw)
        assert dense_search_params(_profile("turbo")).quantization is None
        params = dense_search_params(_profile("turbo", "bits2"))
        assert params.quantization.oversampling == 2.0 and params.quantization.rescore is True

    def test_an_explicit_oversampling_wins(self, monkeypatch) -> None:
        monkeypatch.setenv(QDRANT_OVERSAMPLING_ENV, "1.5")
        for profile in (_profile("binary"), _profile("turbo")):
            params = dense_search_params(profile)
            assert params.quantization.oversampling == 1.5 and params.quantization.rescore is True

    async def test_search_reads_the_collections_quantization_once(self) -> None:
        svc = _qdrant()
        svc.client.get_collection = AsyncMock(return_value=_staging())
        svc.client.query_batch_points = AsyncMock(return_value=[SimpleNamespace(points=[])])
        svc.client.retrieve = AsyncMock(return_value=[])
        req = HybridSearchRequest(dense_query=[0.1] * 8, limit=5)
        await svc.query_nearest_points("c", [req])
        await svc.query_nearest_points("c", [req])
        assert svc.client.get_collection.await_count == 1
        (leg,) = svc.client.query_batch_points.call_args.kwargs["requests"]
        assert leg.params.quantization.oversampling == 3.0

    async def test_an_unreadable_collection_searches_with_scalar_defaults(self) -> None:
        svc = _qdrant()
        svc.client.get_collection = AsyncMock(side_effect=RuntimeError("down"))
        svc.client.query_batch_points = AsyncMock(return_value=[SimpleNamespace(points=[])])
        svc.client.retrieve = AsyncMock(return_value=[])
        await svc.query_nearest_points("c", [HybridSearchRequest(dense_query=[0.1] * 8, limit=5)])
        (leg,) = svc.client.query_batch_points.call_args.kwargs["requests"]
        assert leg.params.quantization.oversampling == DEFAULT_OVERSAMPLING


# ---- memory sizing -----------------------------------------------------------------------------------------------------------


def _rest(quantization, *, dense_extra=None, hnsw_memory=None, sparse_memory=None, index_memory=None, points=1000) -> dict:
    hnsw = {"m": 16}
    if hnsw_memory:
        hnsw["memory"] = hnsw_memory
    sparse_index = {"on_disk": True}
    if sparse_memory:
        sparse_index["memory"] = sparse_memory
    params = {"type": "keyword"}
    if index_memory:
        params["memory"] = index_memory
    return {
        "points_count": points,
        "config": {
            "params": {
                "vectors": {"dense": {"size": 1024, "on_disk": True, **(dense_extra or {})}},
                "sparse_vectors": {"sparse": {"index": sparse_index}},
            },
            "hnsw_config": hnsw,
            "quantization_config": quantization,
        },
        "payload_schema": {"orgId": {"params": params, "points": points}},
    }


class TestMemorySizing:
    @pytest.mark.parametrize("quantization,per_point", [
        ({"binary": {"encoding": "one_bit"}}, 128),
        ({"binary": {"encoding": "one_and_half_bits"}}, 192),
        ({"binary": {"encoding": "two_bits"}}, 256),
        ({"turbo": {"bits": "bits1_5"}}, 192),
        ({"turbo": {}}, 512),
    ])
    def test_encodings(self, quantization, per_point) -> None:
        assert collection_footprint("c", _rest(quantization)).quantized_vectors_bytes == 1000 * per_point

    def test_stagings_layout(self) -> None:
        fp = collection_footprint("c", _rest({"binary": {"memory": "pinned", "encoding": "one_bit"}}, hnsw_memory="cached"))
        assert fp.always_ram and fp.quantized_vectors_bytes == 128_000 and fp.hnsw_bytes == 80_000
        assert fp.original_vectors_bytes == 0

    def test_cold_structures_leave_the_hot_set_but_a_cold_copy_or_graph_is_named(self) -> None:
        fp = collection_footprint(
            "c", _rest({"scalar": {"memory": "cold"}}, hnsw_memory="cold", sparse_memory="cold", index_memory="cold")
        )
        # Every query still walks the copy and the graph, from disk: counted, and flagged.
        assert fp.index_bytes == fp.quantized_vectors_bytes + fp.hnsw_bytes > 0
        assert fp.cold_hot_path == ("hnsw", "quantized")

    def test_cached_originals_join_the_hot_set(self) -> None:
        fp = collection_footprint("c", _rest({"scalar": {}}, dense_extra={"memory": "cached"}))
        assert fp.original_vectors_bytes == 1000 * 1024 * 4
        assert fp.to_dict()["originalVectorsBytes"] == fp.original_vectors_bytes

    def test_cold_originals_without_quantization_leave_the_hot_set(self) -> None:
        fp = collection_footprint("c", _rest(None, dense_extra={"memory": "cold"}))
        assert fp.quantized_vectors_bytes == 1000 * 1024 * 4 and fp.cold_hot_path == ("quantized",)

    @pytest.mark.parametrize("datatype, per_dimension", [
        ("float16", 2), (Datatype.FLOAT16, 2), (None, 4), ("float32", 4), ("turbo8", 4),
    ])
    def test_originals_take_the_bytes_of_their_datatype(self, datatype, per_dimension) -> None:
        extra = {"memory": "cached", **({"datatype": datatype} if datatype else {})}
        assert collection_footprint("c", _rest({"scalar": {}}, dense_extra=extra)).original_vectors_bytes == (
            1000 * 1024 * per_dimension
        )

    def test_float16_without_quantization_is_what_search_reads(self) -> None:
        fp = collection_footprint("c", _rest(None, dense_extra={"datatype": "float16"}))
        assert fp.quantized_vectors_bytes == 1000 * 1024 * 2

    def test_product_quantization_ignores_the_datatype(self) -> None:
        pq = {"product": {"compression": "x4"}}
        assert collection_footprint("c", _rest(pq, dense_extra={"datatype": "float16"})).quantized_vectors_bytes == (
            collection_footprint("c", _rest(pq)).quantized_vectors_bytes
        )


# ---- the other stores ---------------------------------------------------------------------------------------------------------

_BINARY = CollectionConfig(embedding_size=8, quantization=QuantizationType.BINARY, quantization_configured=True)


def _opensearch() -> "OpenSearchService":
    pytest.importorskip("opensearchpy")
    from app.services.vector_db.opensearch.opensearch import OpenSearchService

    svc = OpenSearchService.__new__(OpenSearchService)
    svc._cfg = None
    svc._assert_connected = AsyncMock()
    svc._forget_scope_mapping = MagicMock()
    svc._ensure_rrf_pipeline = AsyncMock()
    client = MagicMock()
    client.indices.exists = AsyncMock(return_value=False)
    client.indices.create = AsyncMock()
    svc.client = client
    return svc


class TestOpenSearch:
    async def test_default_has_no_preload(self) -> None:
        svc = _opensearch()
        await svc.create_collection("c", CollectionConfig(embedding_size=8))
        assert "index.store.preload" not in svc.client.indices.create.call_args.kwargs["body"]["settings"]

    async def test_cached_vector_structures_are_preloaded(self) -> None:
        svc = _opensearch()
        tiers = StorageTiers(hnsw=MemoryTier.CACHED, quantized=MemoryTier.CACHED, originals=MemoryTier.COLD)
        await svc.create_collection("c", CollectionConfig(embedding_size=8, tiers=tiers))
        assert svc.client.indices.create.call_args.kwargs["body"]["settings"]["index.store.preload"] == ["veq", "vex"]

    @pytest.mark.parametrize("config", [
        _BINARY,
        CollectionConfig(quantization=QuantizationType.TURBO, quantization_configured=True),
        CollectionConfig(tiers=StorageTiers(quantized=MemoryTier.PINNED)),
        CollectionConfig(tiers=StorageTiers(payload=MemoryTier.CACHED)),
    ])
    async def test_refused(self, config) -> None:
        svc = _opensearch()
        with pytest.raises(UnsupportedStorageLayout):
            await svc.create_collection("c", config)
        svc.client.indices.create.assert_not_awaited()

    async def test_an_unchosen_binary_keeps_todays_behaviour(self) -> None:
        svc = _opensearch()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, quantization=QuantizationType.BINARY))
        svc.client.indices.create.assert_awaited_once()


def _redis() -> "RedisVectorService":
    from app.services.vector_db.redis.config import RedisVectorConfig
    from app.services.vector_db.redis.redis_vector import RedisVectorService
    from tests.support.redis_schema import with_schema

    svc = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
    client = AsyncMock()

    async def command(*args: object) -> str:
        if args[0] == "FT.INFO":
            raise Exception("Unknown Index name")
        return "OK"

    client.execute_command = AsyncMock(side_effect=command)
    svc.client = client
    return svc


class TestRedis:
    @pytest.mark.parametrize("config", [
        _BINARY,
        CollectionConfig(quantization=QuantizationType.SCALAR, quantization_configured=True),
        CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)),
    ])
    async def test_refused(self, config) -> None:
        svc = _redis()
        with pytest.raises(UnsupportedStorageLayout):
            await svc.create_collection("c", config)
        assert not [c for c in svc.client.execute_command.call_args_list if c.args[0] == "FT.CREATE"]

    @pytest.mark.parametrize("config", [
        CollectionConfig(embedding_size=8),
        CollectionConfig(embedding_size=8, quantization=QuantizationType.NONE, quantization_configured=True),
        CollectionConfig(embedding_size=8, tiers=StorageTiers(hnsw=MemoryTier.PINNED)),
    ])
    async def test_accepted(self, config) -> None:
        svc = _redis()
        await svc.create_collection("c", config)
        assert [c for c in svc.client.execute_command.call_args_list if c.args[0] == "FT.CREATE"]


def _pgvector() -> "tuple[PgVectorService, MagicMock]":
    from app.services.vector_db.pgvector.pgvector import PgVectorService

    svc = PgVectorService.__new__(PgVectorService)
    catalog = MagicMock()
    catalog.collection = AsyncMock(return_value=None)
    catalog.create_collection = AsyncMock()
    svc._assert_connected = MagicMock(return_value=(MagicMock(), catalog))
    return svc, catalog


class TestPgvector:
    @pytest.mark.parametrize("config", [
        CollectionConfig(),
        _BINARY,
        CollectionConfig(quantization=QuantizationType.BINARY, quantization_configured=True,
                         binary_encoding=BinaryEncoding.ONE_BIT, binary_query_encoding=BinaryQueryEncoding.BINARY),
    ])
    async def test_its_own_layout_is_accepted(self, config) -> None:
        svc, catalog = _pgvector()
        await svc.create_collection("c", config)
        catalog.create_collection.assert_awaited_once()

    @pytest.mark.parametrize("config", [
        CollectionConfig(quantization=QuantizationType.SCALAR, quantization_configured=True),
        CollectionConfig(quantization=QuantizationType.BINARY, quantization_configured=True, binary_encoding=BinaryEncoding.TWO_BITS),
        CollectionConfig(quantization=QuantizationType.BINARY, quantization_configured=True,
                         binary_query_encoding=BinaryQueryEncoding.SCALAR8BITS),
        CollectionConfig(tiers=StorageTiers(hnsw=MemoryTier.CACHED)),
    ])
    async def test_refused(self, config) -> None:
        svc, catalog = _pgvector()
        with pytest.raises(UnsupportedStorageLayout):
            await svc.create_collection("c", config)
        catalog.create_collection.assert_not_awaited()


# ---- the write-ahead log a collection needs ---------------------------------------------------------------------------------


class TestWalCapacity:
    def test_unset_by_default(self) -> None:
        assert CollectionConfig().wal_capacity_mb is None
        assert sl.new_collection_config(8, enable_sparse=True).wal_capacity_mb is None

    @pytest.mark.parametrize("mb", [0, -1])
    def test_less_than_one_mb_is_refused(self, mb) -> None:
        with pytest.raises(ValueError):
            CollectionConfig(wal_capacity_mb=mb)

    @pytest.mark.parametrize("env, asked, sent", [
        (None, 8, 8),      # the default 32 lowered to what the collection needs
        ("4", 8, 4),       # the operator's smaller value stands
        ("256", 8, 8),
        (None, None, 32),  # guard: a collection that asks for nothing (records) keeps the operator's value
        ("128", None, 128),
    ])
    async def test_qdrant_creates_the_smaller_of_the_two(self, monkeypatch, env, asked, sent) -> None:
        if env is None:
            monkeypatch.delenv(q.QDRANT_WAL_CAPACITY_MB_ENV, raising=False)
        else:
            monkeypatch.setenv(q.QDRANT_WAL_CAPACITY_MB_ENV, env)
        svc = _qdrant()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, wal_capacity_mb=asked))
        assert svc.client.create_collection.call_args.kwargs["wal_config"].wal_capacity_mb == sent

    async def test_the_records_layout_keeps_32(self, monkeypatch) -> None:
        monkeypatch.delenv(q.QDRANT_WAL_CAPACITY_MB_ENV, raising=False)
        svc = _qdrant()
        await svc.create_collection("records", sl.new_collection_config(8, enable_sparse=True))
        assert svc.client.create_collection.call_args.kwargs["wal_config"].wal_capacity_mb == 32

    async def test_opensearch_ignores_it(self) -> None:
        svc = _opensearch()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, wal_capacity_mb=8))
        svc.client.indices.create.assert_awaited_once()

    async def test_redis_ignores_it(self) -> None:
        svc = _redis()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, wal_capacity_mb=8))
        assert [c for c in svc.client.execute_command.call_args_list if c.args[0] == "FT.CREATE"]

    async def test_pgvector_ignores_it(self) -> None:
        svc, catalog = _pgvector()
        await svc.create_collection("c", CollectionConfig(embedding_size=8, wal_capacity_mb=8))
        catalog.create_collection.assert_awaited_once()
