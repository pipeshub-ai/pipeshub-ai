"""Qdrant's side of the autotuner: reading a layout, spotting a rebuild, and the calls each step makes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.vector_db.layout_autotune.model import (
    BALANCED_HNSW_MEMORY,
    BALANCED_QUANTIZATION,
)
from app.services.vector_db.layout_autotune.planner import moves_lighter
from app.services.vector_db.layout_autotune.port import LayoutTunable
from app.services.vector_db.models import (
    BinaryEncoding,
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
)
from app.services.vector_db.qdrant import layout_tuning
from app.services.vector_db.qdrant.memory_sizing import payload_index_cold
from app.services.vector_db.qdrant.qdrant import QdrantService


def _index(**params) -> SimpleNamespace:
    return SimpleNamespace(data_type="keyword", params=SimpleNamespace(**params) if params else None, points=10)


def _info(quantization: object, *, hnsw_memory: str | None = None, schema: dict | None = None) -> SimpleNamespace:
    dense = SimpleNamespace(quantization_config=None)
    return SimpleNamespace(
        points_count=42,
        payload_schema=schema or {},
        config=SimpleNamespace(
            params=SimpleNamespace(vectors={"dense": dense}),
            quantization_config=quantization,
            hnsw_config=SimpleNamespace(memory=hnsw_memory),
        ),
    )


def _turbo(bits: str, memory: str = "pinned") -> SimpleNamespace:
    return SimpleNamespace(turbo=SimpleNamespace(bits=bits, memory=memory, always_ram=None))


class TestSnapshot:
    def test_turbo_and_tiers_are_read(self) -> None:
        snap = layout_tuning.snapshot_from_info("records", _info(_turbo("bits2"), hnsw_memory="cached"), (1, 20, 2))
        assert snap.quantization is not None
        assert (snap.quantization.kind, snap.quantization.turbo_bits) == (QuantizationType.TURBO, TurboBits.BITS2)
        assert snap.quantization.memory == MemoryTier.PINNED and snap.hnsw_memory == MemoryTier.CACHED
        assert snap.points == 42 and snap.server_version == (1, 20, 2)

    def test_binary_encoding_decides_its_weight(self) -> None:
        binary = SimpleNamespace(binary=SimpleNamespace(encoding="one_bit", query_encoding=None, memory=None,
                                                        always_ram=True))
        snap = layout_tuning.snapshot_from_info("r", _info(binary), None)
        assert snap.quantization.binary_encoding == BinaryEncoding.ONE_BIT
        assert snap.quantization.bits_per_dimension == 1.0

    def test_no_quantization_reads_as_none_kind(self) -> None:
        """As the planner's fakes and the hint expect: an unquantized collection is NONE, not unknown."""
        snap = layout_tuning.snapshot_from_info("r", _info(None), None)
        assert snap.quantization.kind == QuantizationType.NONE
        assert snap.original_bits_per_dimension == 32.0

    def test_float16_originals_are_read(self) -> None:
        info = _info(None)
        info.config.params.vectors["dense"].datatype = "float16"
        assert layout_tuning.snapshot_from_info("r", info, None).original_bits_per_dimension == 16.0

    @pytest.mark.parametrize("originals, memory", [
        ({"memory": "cached"}, MemoryTier.PINNED), ({}, MemoryTier.PINNED), ({"on_disk": False}, MemoryTier.PINNED),
        ({"memory": "cold"}, MemoryTier.COLD), ({"on_disk": True}, MemoryTier.COLD),
    ])
    def test_a_copy_without_a_tier_follows_the_original_vectors(self, originals, memory) -> None:
        """Qdrant pins an untiered copy whose originals are cached and keeps it cold with cold originals, so moving a
        pinned-in-effect copy to cached is a release, and pinning it needs no rewrite."""
        info = _info(SimpleNamespace(turbo=SimpleNamespace(bits="bits2", memory=None, always_ram=False)),
                     hnsw_memory="cached")
        info.config.params.vectors["dense"].__dict__.update(originals)
        snap = layout_tuning.snapshot_from_info("r", info, (1, 20, 2))
        assert snap.quantization.memory == memory
        if memory == MemoryTier.PINNED:
            assert moves_lighter(snap, MemoryTier.CACHED, snap.quantization)

    def test_cold_payload_indexes_include_the_legacy_on_disk_flag(self) -> None:
        schema = {"metadata.blockId": _index(memory="cold"), "metadata.embedKey": _index(on_disk=True),
                  "metadata.orgId": _index(on_disk=False), "connectorIds": _index()}
        snap = layout_tuning.snapshot_from_info("r", _info(None, schema=schema), None)
        assert snap.indexed_payload_fields == frozenset(schema)
        assert snap.cold_payload_indexes == {"metadata.blockId", "metadata.embedKey"}


@pytest.mark.parametrize("params, cold", [
    ({"memory": "cold"}, True), ({"memory": "pinned", "on_disk": True}, False), ({"on_disk": True}, True),
    ({"on_disk": False}, False), (None, False),
])
def test_one_cold_rule_for_raw_json_and_typed_models(params, cold) -> None:
    assert payload_index_cold(params) is cold
    assert payload_index_cold(SimpleNamespace(**params) if params else None) is cold


@pytest.mark.parametrize("running, expected", [
    ([{"optimizer": "config mismatch"}], True), ([{"optimizer": "merge"}, {"optimizer": "indexing"}], False), ([], False),
])
def test_only_a_config_mismatch_counts_as_a_layout_rebuild(running, expected) -> None:
    assert layout_tuning.rebuild_running_from_optimizations({"running": running, "summary": {}}) is expected


def test_a_rebuild_waiting_in_the_queue_between_segments_still_counts() -> None:
    body = {"running": [{"optimizer": "merge"}], "queued": [{"optimizer": "config mismatch"}], "summary": {}}
    assert layout_tuning.rebuild_running_from_optimizations(body) is True


def _service(version: tuple[int, int, int] | None) -> QdrantService:
    service = QdrantService.__new__(QdrantService)
    service._client_kwargs = None
    service._version = version
    service._version_expires_at = float("inf")
    service._dense_quantization_cache = {}
    client = MagicMock()
    client.get_collection = AsyncMock(return_value=_info(SimpleNamespace(scalar=SimpleNamespace(
        type="int8", quantile=0.95, always_ram=False, memory=None)), schema={}))
    client.update_collection = AsyncMock()
    client.info = AsyncMock(return_value=SimpleNamespace(version=".".join(map(str, version)) if version else None))
    service.client = client
    return service


def test_the_qdrant_service_offers_the_port() -> None:
    assert isinstance(QdrantService.__new__(QdrantService), LayoutTunable)


class TestRebuildRunning:
    async def test_reads_the_optimizations_listing_on_a_recent_server(self) -> None:
        service = _service((1, 20, 2))
        service._rest_get = AsyncMock(return_value={"running": [{"optimizer": "config mismatch"}]})
        assert await service.layout_rebuild_running("records") is True
        service._rest_get.assert_awaited_once_with("/collections/records/optimizations?with=queued")

    async def test_falls_back_to_the_collection_status_on_an_older_server(self) -> None:
        service = _service((1, 15, 5))
        service.client.get_collection.return_value.status = "yellow"
        service.client.get_collection.return_value.optimizer_status = "ok"
        assert await service.layout_rebuild_running("records") is True


async def test_cold_write_indexes_recreate_each_index_with_the_cold_tier() -> None:
    service = _service((1, 20, 2))
    service.create_index = AsyncMock()
    await service.set_payload_index_tier("records", {"metadata.blockId": {"type": "keyword"}}, MemoryTier.COLD)
    service.create_index.assert_awaited_once_with("records", "metadata.blockId", {"type": "keyword", "memory": "cold"})


async def test_requantizing_is_one_update_with_the_graph_tier() -> None:
    service = _service((1, 20, 2))
    await service.set_dense_quantization("records", BALANCED_QUANTIZATION, BALANCED_HNSW_MEMORY)
    service.client.update_collection.assert_awaited_once()
    kwargs = service.client.update_collection.await_args.kwargs
    turbo = kwargs["quantization_config"].turbo
    assert (turbo.bits.value, turbo.memory.value, turbo.always_ram) == ("bits2", "pinned", True)
    assert kwargs["hnsw_config"].memory.value == "cached"


async def test_placing_a_binary_copy_keeps_its_query_encoding() -> None:
    """Qdrant replaces the quantization config whole, so an encoding left out would go back to its default."""
    service = _service((1, 20, 2))
    service.client.get_collection.return_value = _info(SimpleNamespace(binary=SimpleNamespace(
        encoding="one_bit", query_encoding="scalar8bits", memory="cold", always_ram=None)))
    placed = DenseQuantization(QuantizationType.BINARY, binary_encoding=BinaryEncoding.ONE_BIT,
                               memory=MemoryTier.PINNED)
    await service.set_dense_quantization("records", placed, MemoryTier.CACHED)
    binary = service.client.update_collection.await_args.kwargs["quantization_config"].binary
    assert (binary.query_encoding.value, binary.memory.value) == ("scalar8bits", "pinned")


async def test_requantizing_is_refused_on_a_server_that_would_drop_it() -> None:
    from app.services.vector_db.errors import UnsupportedStorageLayout

    with pytest.raises(UnsupportedStorageLayout):
        await _service((1, 15, 5)).set_dense_quantization("records", BALANCED_QUANTIZATION, BALANCED_HNSW_MEMORY)
