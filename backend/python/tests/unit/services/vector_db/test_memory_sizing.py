"""Tests for the Qdrant memory estimate and the threshold that raises the warning."""

import copy
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vector_db.models import VectorDBMemoryReport
from app.services.vector_db.qdrant.memory_sizing import (
    BASE_BYTES,
    GIB,
    HNSW_BYTES_PER_POINT_AT_M16,
    MIN_BASE_BYTES,
    MIN_INDEX_BYTES_TO_WARN,
    RECOMMEND_SEGMENT_CAP,
    SOURCE_CONFIGURED,
    SOURCE_HOST,
    SOURCE_REPORTED,
    STATUS_INSUFFICIENT,
    STATUS_LAYOUT_COLD,
    STATUS_OK,
    STATUS_UNKNOWN,
    UNCAPPED_SEGMENT_BYTES_PER_CORE,
    assess_memory,
    collection_footprint,
    largest_merge_bytes,
    node_share,
    parse_memory_size,
)

# GET /collections/records on a 5.08M-point collection, trimmed to the fields
# the estimate reads, with the quantized copy pinned and the graph cached. Files on disk for these parts: quantized vectors 8.33e9 B,
# keyword payload indexes 1.33e9 B, HNSW 0.30e9 B, sparse index 0.24e9 B.
LARGE_COLLECTION = {
    "points_count": 5082556,
    "config": {
        "params": {
            "vectors": {"dense": {"size": 1536, "distance": "Cosine", "on_disk": True}},
            "shard_number": 1,
            "replication_factor": 1,
            "sparse_vectors": {"sparse": {"index": {"on_disk": True}, "modifier": "idf"}},
        },
        "hnsw_config": {"m": 16, "on_disk": True, "memory": "cached"},
        "quantization_config": {
            "scalar": {"type": "int8", "quantile": 0.95, "always_ram": True, "memory": "pinned"}
        },
    },
    "payload_schema": {
        "recordGroupIds": {"data_type": "keyword", "points": 5082506},
        "metadata.orgId": {"data_type": "keyword", "points": 5082556},
        "connectorIds": {"data_type": "keyword", "points": 5082556},
        "rootRecordGroupIds": {"data_type": "keyword", "points": 150000},
        "metadata.virtualRecordId": {"data_type": "keyword", "points": 5082556},
    },
}


def _collection(
    points: int, dimension: int = 1024, quantization: dict | None = None, **params: int
) -> dict:
    info = copy.deepcopy(LARGE_COLLECTION)
    info["points_count"] = points
    info["config"]["params"]["vectors"]["dense"]["size"] = dimension
    info["config"]["params"].update(params)
    if quantization is not None:
        info["config"]["quantization_config"] = quantization
    for schema in info["payload_schema"].values():
        schema["points"] = points
    return info


class TestParseMemorySize:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("4G", 4 * GIB),
            ("6g", 6 * GIB),
            ("8Gi", 8 * GIB),
            ("12GB", 12 * GIB),
            ("512m", 512 * 1024**2),
            ("4096Mi", 4 * GIB),
            ("1.5G", int(1.5 * GIB)),
            (" 2T ", 2 * 1024**4),
            ("6442450944", 6442450944),
        ],
    )
    def test_reads_docker_and_kubernetes_sizes(self, value, expected) -> None:
        assert parse_memory_size(value) == expected

    @pytest.mark.parametrize("value", [None, "", "  ", "lots", "4X", "-4G", "0", "G"])
    def test_rejects_what_is_not_a_size(self, value) -> None:
        assert parse_memory_size(value) is None


class TestCollectionFootprint:
    def test_large_collection_matches_files_on_disk(self) -> None:
        fp = collection_footprint("records", LARGE_COLLECTION)

        assert fp.points == 5082556
        assert fp.quantization == "scalar"
        assert fp.always_ram is True
        assert fp.quantized_vectors_bytes == 5082556 * (1536 + 4)
        assert fp.hnsw_bytes == 5082556 * 80
        assert fp.sparse_index_bytes == 5082556 * 50
        # Payload indexes in RAM measured about 33 B per field and point on Qdrant 1.20, half their size on disk.
        assert fp.payload_index_bytes == (5082506 + 3 * 5082556 + 150000) * 33
        assert fp.cold_hot_path == ()
        # The quantized copy, graph and sparse index within 5% of their files on disk, on the low side.
        on_disk = 8_333_677_660 + 297_276_584 + 242_166_749
        vectors = fp.quantized_vectors_bytes + fp.hnsw_bytes + fp.sparse_index_bytes
        assert 0.95 * on_disk <= vectors <= 1.05 * on_disk

    def test_empty_collection_needs_nothing(self) -> None:
        fp = collection_footprint("records", _collection(0))
        assert fp.index_bytes == 0

    def test_missing_fields_are_tolerated(self) -> None:
        fp = collection_footprint("x", {})
        assert fp.points == 0
        assert fp.index_bytes == 0
        assert fp.quantization == "none"

    def test_without_quantization_the_full_vectors_are_the_working_set(self) -> None:
        info = _collection(1000, dimension=1024)
        info["config"]["quantization_config"] = None
        fp = collection_footprint("x", info)
        assert fp.quantization == "none"
        assert fp.quantized_vectors_bytes == 1000 * 1024 * 4

    def test_product_quantization_uses_the_compression_ratio(self) -> None:
        info = _collection(1000, 1024, {"product": {"compression": "x16", "always_ram": True}})
        fp = collection_footprint("x", info)
        assert fp.quantization == "product"
        assert fp.always_ram is True
        assert fp.quantized_vectors_bytes == 1000 * 1024 * 4 // 16

    def test_binary_quantization_counts_bits(self) -> None:
        one_bit = collection_footprint("x", _collection(1000, 1536, {"binary": {}}))
        two_bits = collection_footprint(
            "x", _collection(1000, 1536, {"binary": {"encoding": "two_bits"}})
        )
        assert one_bit.quantized_vectors_bytes == 1000 * 1536 // 8
        assert two_bits.quantized_vectors_bytes == 1000 * 1536 // 4

    def test_per_vector_quantization_overrides_the_collection(self) -> None:
        info = _collection(1000, 1024)
        info["config"]["params"]["vectors"]["dense"]["quantization_config"] = {"binary": {}}
        fp = collection_footprint("x", info)
        assert fp.quantization == "binary"
        assert fp.quantized_vectors_bytes == 1000 * 1024 // 8

    def test_unnamed_vector_config(self) -> None:
        info = _collection(1000, 768)
        info["config"]["params"]["vectors"] = {"size": 768, "distance": "Cosine"}
        fp = collection_footprint("x", info)
        assert fp.quantized_vectors_bytes == 1000 * (768 + 4)

    def test_hnsw_scales_with_m_and_is_absent_at_zero(self) -> None:
        info = _collection(1000)
        info["config"]["hnsw_config"]["m"] = 32
        assert collection_footprint("x", info).hnsw_bytes == 1000 * 160
        info["config"]["hnsw_config"]["m"] = 0
        assert collection_footprint("x", info).hnsw_bytes == 0

    def test_no_sparse_vectors_means_no_sparse_index(self) -> None:
        info = _collection(1000)
        info["config"]["params"]["sparse_vectors"] = None
        assert collection_footprint("x", info).sparse_index_bytes == 0


class TestNodeShare:
    def test_single_node_holds_everything(self) -> None:
        assert node_share(LARGE_COLLECTION, 1) == 1

    def test_one_shard_on_two_nodes_still_sits_on_one_node(self) -> None:
        assert node_share(LARGE_COLLECTION, 2) == 1

    def test_shards_spread_over_nodes(self) -> None:
        info = _collection(10, shard_number=2, replication_factor=1)
        assert node_share(info, 2) == 0.5

    def test_replicas_add_copies(self) -> None:
        info = _collection(10, shard_number=3, replication_factor=2)
        assert node_share(info, 3) == pytest.approx(2 / 3)


class TestAssessMemory:
    def test_large_index_at_fourteen_gib_is_ok(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=14 * GIB,
            host_ram_bytes=61 * GIB,
        )
        assert report.status == STATUS_OK
        assert report.available_bytes == 14 * GIB
        assert report.available_source == SOURCE_CONFIGURED
        # 20 % headroom on the working set for the optimizer, then Qdrant's own base.
        assert report.needed_bytes == int(report.index_bytes * 1.2) + BASE_BYTES
        assert 12.1 * GIB < report.needed_bytes < 12.4 * GIB

    def test_large_index_at_four_gib_is_insufficient(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=4 * GIB,
            host_ram_bytes=61 * GIB,
        )
        assert report.status == STATUS_INSUFFICIENT
        assert report.available_bytes == 4 * GIB

    @pytest.mark.parametrize("points", [0, 10_000, 200_000, 1_000_000])
    def test_small_installs_at_the_shipped_four_gib_do_not_warn(self, points) -> None:
        report = assess_memory(
            {"records": _collection(points, 1024)},
            configured_limit_bytes=4 * GIB,
            host_ram_bytes=16 * GIB,
        )
        assert report.status == STATUS_OK

    def test_tiny_index_does_not_warn_when_the_limit_covers_the_base(self) -> None:
        report = assess_memory(
            {"records": _collection(50_000, 1024)},
            configured_limit_bytes=3 * GIB,
            host_ram_bytes=8 * GIB,
        )
        assert report.index_bytes < MIN_INDEX_BYTES_TO_WARN
        assert report.status == STATUS_OK

    @pytest.mark.parametrize("limit", [1 * GIB, int(1.5 * GIB), 2 * GIB - 1])
    def test_a_limit_below_the_base_is_never_ok_however_small_the_index(self, limit) -> None:
        # Run 9d: 1.5 GiB limit, 86 MB index, 2.08 GiB needed; it reported ok and Qdrant was OOM-killed.
        report = assess_memory(
            {"records": _collection(50_000, 1024)},
            configured_limit_bytes=limit,
            host_ram_bytes=8 * GIB,
        )
        assert report.index_bytes < MIN_INDEX_BYTES_TO_WARN
        assert report.available_bytes < report.base_bytes
        assert report.status == STATUS_INSUFFICIENT
        assert report.write_status == STATUS_INSUFFICIENT

    def test_the_floor_is_the_measured_base_not_the_constant(self) -> None:
        # With Qdrant's resident memory known, the base is measured; a limit that covers it but not BASE_BYTES is not a
        # shortfall for a tiny index, and one under it still is.
        info = _collection(50_000, 1024)
        fp = collection_footprint("records", info)
        resident = fp.heap_bytes + 1 * GIB

        def at(limit: int):
            return assess_memory({"records": info}, configured_limit_bytes=limit, host_ram_bytes=None,
                                 process_resident_bytes=resident)

        covers = at(1 * GIB + 1)
        assert covers.base_bytes == 1 * GIB < BASE_BYTES
        assert covers.index_bytes < MIN_INDEX_BYTES_TO_WARN
        assert covers.needed_bytes > covers.available_bytes
        assert covers.status == STATUS_OK
        assert at(1 * GIB - 1).status == STATUS_INSUFFICIENT

    def test_a_limit_at_the_base_with_a_tiny_index_stays_quiet(self) -> None:
        report = assess_memory(
            {"records": _collection(50_000, 1024)},
            configured_limit_bytes=2 * GIB,
            host_ram_bytes=8 * GIB,
        )
        assert report.status == STATUS_OK

    def test_threshold_is_the_available_memory(self) -> None:
        info = _collection(2_000_000, 1024)
        needed = assess_memory({"r": info}, configured_limit_bytes=None, host_ram_bytes=None).needed_bytes

        at = assess_memory({"r": info}, configured_limit_bytes=needed, host_ram_bytes=None)
        below = assess_memory({"r": info}, configured_limit_bytes=needed - 1, host_ram_bytes=None)
        assert at.status == STATUS_OK
        assert below.status == STATUS_INSUFFICIENT

    def test_a_container_limit_reported_by_qdrant_can_say_ok(self) -> None:
        # Qdrant 1.20.2 under a 14 GiB cgroup reports ram_size 14 GiB on a 31 GiB host.
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=None,
            host_ram_bytes=14 * GIB,
            reported_is_container_limit=True,
        )
        assert report.status == STATUS_OK
        assert report.available_source == SOURCE_REPORTED

    def test_a_container_limit_reported_by_qdrant_proves_a_shortfall(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=None,
            host_ram_bytes=6 * GIB,
            reported_is_container_limit=True,
        )
        assert report.status == STATUS_INSUFFICIENT
        assert report.available_source == SOURCE_REPORTED

    def test_a_lower_figure_qdrant_reports_is_labelled_as_reported_not_host(self) -> None:
        """Under a configured 12 GiB limit, Qdrant 1.20 reporting a 6 GiB cgroup is its own figure, not the host's RAM."""
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=12 * GIB,
            host_ram_bytes=6 * GIB,
            reported_is_container_limit=True,
        )
        assert report.available_bytes == 6 * GIB and report.available_source == SOURCE_REPORTED

    def test_a_configured_limit_still_wins_over_a_larger_container_figure(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=6 * GIB,
            host_ram_bytes=12 * GIB,
            reported_is_container_limit=True,
        )
        assert report.available_bytes == 6 * GIB
        assert report.available_source == SOURCE_CONFIGURED

    def test_host_ram_alone_can_prove_a_shortfall(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION}, configured_limit_bytes=None, host_ram_bytes=8 * GIB
        )
        assert report.status == STATUS_INSUFFICIENT
        assert report.available_source == SOURCE_HOST

    def test_host_ram_alone_cannot_prove_enough(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION}, configured_limit_bytes=None, host_ram_bytes=61 * GIB
        )
        assert report.status == STATUS_UNKNOWN
        assert report.available_bytes == 61 * GIB

    def test_host_ram_caps_a_larger_configured_limit(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION},
            configured_limit_bytes=64 * GIB,
            host_ram_bytes=8 * GIB,
        )
        assert report.available_bytes == 8 * GIB
        assert report.available_source == SOURCE_HOST
        assert report.status == STATUS_INSUFFICIENT

    def test_nothing_known_is_unknown(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION}, configured_limit_bytes=None, host_ram_bytes=None
        )
        assert report.status == STATUS_UNKNOWN
        assert report.available_bytes is None

    def test_no_collections(self) -> None:
        report = assess_memory({}, configured_limit_bytes=4 * GIB, host_ram_bytes=None)
        assert report.status == STATUS_OK
        assert report.needed_bytes == BASE_BYTES
        assert report.points == 0

    def test_collections_add_up(self) -> None:
        one = assess_memory({"a": LARGE_COLLECTION}, configured_limit_bytes=None, host_ram_bytes=None)
        two = assess_memory(
            {"a": LARGE_COLLECTION, "b": LARGE_COLLECTION},
            configured_limit_bytes=None,
            host_ram_bytes=None,
        )
        assert two.index_bytes == 2 * one.index_bytes
        assert two.points == 2 * one.points

    def test_sharded_collection_needs_less_per_node(self) -> None:
        info = _collection(5_000_000, 1536, shard_number=2, replication_factor=1)
        single = assess_memory({"r": info}, configured_limit_bytes=None, host_ram_bytes=None, nodes=1)
        spread = assess_memory({"r": info}, configured_limit_bytes=None, host_ram_bytes=None, nodes=2)
        assert spread.index_bytes == pytest.approx(single.index_bytes / 2, abs=1)
        assert spread.nodes == 2

    def test_to_dict_shape(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION}, configured_limit_bytes=4 * GIB, host_ram_bytes=None
        ).to_dict()
        assert report["status"] == STATUS_INSUFFICIENT
        assert set(report) == {
            "status", "neededBytes", "indexBytes", "baseBytes", "availableBytes",
            "availableSource", "points", "nodes", "coldHotPathBytes", "writeNeededBytes", "writeStatus", "recommendation",
        }

    def test_to_dict_leaves_out_collection_names_and_counts(self) -> None:
        report = assess_memory(
            {"records": LARGE_COLLECTION}, configured_limit_bytes=4 * GIB, host_ram_bytes=None
        )
        assert report.collections[0].name == "records"
        assert "records" not in repr(report.to_dict())


# GET /collections/records on the SWE-bench Lite stack (Qdrant 1.20.2), trimmed to what the estimate reads: 1.23M points,
# 1.33M stored dense vectors (8% deleted, not yet vacuumed), 3072-dim float16, TurboQuant 2-bit pinned, HNSW cached,
# 11 keyword indexes in memory. At 4 CPU / 4 GiB uncapped merges thrashed; at max_segment_size 300000 they did not.
SWE_LITE = {
    "points_count": 1227659,
    "config": {
        "params": {
            "vectors": {"dense": {"size": 3072, "distance": "Cosine", "on_disk": True, "datatype": "float16"}},
            "shard_number": 1,
            "replication_factor": 1,
            "sparse_vectors": {"sparse": {"index": {"on_disk": True}, "modifier": "idf"}},
        },
        "hnsw_config": {"m": 16, "on_disk": True, "memory": "cached"},
        "optimizer_config": {"max_segment_size": None},
        "quantization_config": {"turbo": {"always_ram": True, "memory": "pinned", "bits": "bits2"}},
    },
    "payload_schema": {f"field{i}": {"data_type": "keyword", "points": 650_000} for i in range(11)},
}
SWE_LITE_STORED = 1330435


def _capped(info: dict, cap_kb: int | None) -> dict:
    info = copy.deepcopy(info)
    info["config"]["optimizer_config"] = {"max_segment_size": cap_kb}
    return info


class TestStoredVectors:
    def test_unvacuumed_vectors_count_for_the_quantized_copy_and_the_graph(self) -> None:
        fp = collection_footprint("records", SWE_LITE, {"dense": SWE_LITE_STORED})
        base = collection_footprint("records", SWE_LITE)
        assert fp.quantized_vectors_bytes == SWE_LITE_STORED * 768
        assert base.quantized_vectors_bytes == 1227659 * 768
        assert fp.hnsw_bytes == SWE_LITE_STORED * HNSW_BYTES_PER_POINT_AT_M16
        # The sparse and payload indexes are counted per point as before.
        assert fp.sparse_index_bytes == base.sparse_index_bytes
        assert fp.payload_index_bytes == base.payload_index_bytes

    def test_fewer_stored_than_points_never_lowers_the_estimate(self) -> None:
        assert collection_footprint("records", SWE_LITE, {"dense": 10}).quantized_vectors_bytes == 1227659 * 768


    def test_each_dense_vector_counts_its_own_stored_vectors(self) -> None:
        info = copy.deepcopy(SWE_LITE)
        dense = info["config"]["params"]["vectors"]["dense"]
        info["config"]["params"]["vectors"] = {"a": dense, "b": dense}
        fp = collection_footprint("records", info, {"a": 1_300_000, "b": 1_250_000})
        assert fp.quantized_vectors_bytes == (1_300_000 + 1_250_000) * 768
        assert fp.full_vector_bytes == (1_300_000 + 1_250_000) * 3072 * 2

class TestLargestMerge:
    def test_a_capped_collection_merges_at_most_its_cap(self) -> None:
        fp = collection_footprint("records", _capped(SWE_LITE, 300_000), {"dense": SWE_LITE_STORED})
        assert largest_merge_bytes(fp, cores=4) == 300_000 * 1024

    def test_uncapped_follows_the_cpu_count(self) -> None:
        fp = collection_footprint("records", SWE_LITE, {"dense": SWE_LITE_STORED})
        assert largest_merge_bytes(fp, cores=4) == 4 * UNCAPPED_SEGMENT_BYTES_PER_CORE
        assert largest_merge_bytes(fp, cores=None) == UNCAPPED_SEGMENT_BYTES_PER_CORE

    def test_a_merge_is_never_larger_than_the_collection(self) -> None:
        small = _capped(SWE_LITE, 300_000)
        small["points_count"] = 1000
        fp = collection_footprint("records", small, {"dense": 1000})
        assert largest_merge_bytes(fp, cores=4) == 1000 * 3072 * 2


class TestWriteVerdict:
    def _report(self, cap_kb: int | None, limit_gib: float) -> VectorDBMemoryReport:
        return assess_memory(
            {"records": _capped(SWE_LITE, cap_kb)}, configured_limit_bytes=int(limit_gib * GIB),
            host_ram_bytes=None, cores=4, stored_vectors={"records": {"dense": SWE_LITE_STORED}},
        )

    def test_uncapped_at_four_gib_is_short_for_writes_and_the_cap_is_recommended(self) -> None:
        report = self._report(None, 4)
        assert report.status == STATUS_OK  # search alone fits, as it did
        assert report.write_status == STATUS_INSUFFICIENT
        assert report.recommendation == RECOMMEND_SEGMENT_CAP
        assert report.write_needed_bytes == report.needed_bytes + 4 * UNCAPPED_SEGMENT_BYTES_PER_CORE

    def test_capped_at_four_gib_fits_writes(self) -> None:
        report = self._report(300_000, 4)
        assert (report.status, report.write_status, report.recommendation) == (STATUS_OK, STATUS_OK, None)

    def test_uncapped_with_plenty_of_memory_fits_writes(self) -> None:
        report = self._report(None, 16)
        assert (report.write_status, report.recommendation) == (STATUS_OK, None)

    def test_no_recommendation_when_even_a_capped_merge_does_not_fit(self) -> None:
        report = self._report(None, 3.7)
        assert report.write_status == STATUS_INSUFFICIENT
        assert report.recommendation is None

    def test_a_collection_already_capped_gets_no_recommendation(self) -> None:
        report = self._report(300_000, 3.7)
        assert report.write_status == STATUS_INSUFFICIENT
        assert report.recommendation is None

    def test_a_hosts_ram_alone_recommends_nothing(self) -> None:
        # Only the host's RAM is known: it can prove a shortfall, never that the capped figure fits.
        report = assess_memory(
            {"records": SWE_LITE}, configured_limit_bytes=None, host_ram_bytes=4 * GIB,
            cores=4, stored_vectors={"records": {"dense": SWE_LITE_STORED}},
        )
        assert report.write_status == STATUS_INSUFFICIENT
        assert report.recommendation is None

    def test_a_cluster_node_keeps_the_unvacuumed_vectors_it_holds(self) -> None:
        # Two shards on two nodes: the node holds half the 1.23M points but 1.33M / 2 + more stored locally.
        info = copy.deepcopy(SWE_LITE)
        info["config"]["params"]["shard_number"] = 2
        local = 700_000
        report = assess_memory(
            {"records": info}, configured_limit_bytes=16 * GIB, host_ram_bytes=None, nodes=2,
            cores=4, stored_vectors={"records": {"dense": local}},
        )
        (fp,) = report.collections
        assert fp.stored_vectors == local * 2  # collection scale, halved again by the node's share
        assert fp.quantized_vectors_bytes * 0.5 == local * 768

    def test_without_a_known_limit_writing_is_unknown_too(self) -> None:
        report = assess_memory({"records": SWE_LITE}, configured_limit_bytes=None, host_ram_bytes=None)
        assert (report.status, report.write_status) == (STATUS_UNKNOWN, STATUS_UNKNOWN)


class TestQdrantServiceMemoryReport:
    """The provider gathers the inputs over raw REST and hands them to assess_memory."""

    @staticmethod
    def _service(responses: dict) -> tuple:
        pytest.importorskip("qdrant_client", reason="qdrant_client not installed")
        from app.services.vector_db.qdrant.qdrant import QdrantService

        async def request(*, type_: type, method: str, url: str, **kwargs: object) -> dict:
            outcome = responses[url]
            if isinstance(outcome, Exception):
                raise outcome
            return {"result": outcome}

        client = MagicMock()
        client.get_collections = AsyncMock(
            return_value=SimpleNamespace(
                collections=[SimpleNamespace(name=n.rsplit("/", 1)[1])
                             for n in responses if n.startswith("/collections/")]
            )
        )
        client.http.client.request = AsyncMock(side_effect=request)
        service = QdrantService(MagicMock())
        service.client = client
        return service, client

    @pytest.mark.asyncio
    async def test_uses_configured_limit_and_host_ram(self) -> None:
        service, client = self._service({
            "/collections/records": LARGE_COLLECTION,
            "/telemetry": {"app": {"system": {"ram_size": 64209252}}},
            "/cluster": {"status": "disabled"},
        })
        with patch.dict(os.environ, {"QDRANT_MEMORY_LIMIT": "4G"}):
            report = await service.memory_report()

        assert report.status == STATUS_INSUFFICIENT
        assert report.available_bytes == 4 * GIB
        assert report.nodes == 1
        telemetry_call = next(c for c in client.http.client.request.await_args_list
                              if c.kwargs["url"] == "/telemetry")
        assert telemetry_call.kwargs["params"] == {"details_level": 3}

    @pytest.mark.asyncio
    async def test_reads_cores_and_stored_vectors_from_telemetry(self) -> None:
        telemetry = {
            "app": {"system": {"ram_size": 4 * 1024 * 1024, "cores": 4}},
            "collections": {"collections": [
                {"id": "records", "shards": [{"local": {"num_points": 1227659,
                                                         "num_vectors_by_name": {"dense": 1330435, "sparse": 1330435}}}]},
                {"id": "gone", "shards": []},
            ]},
        }
        service, _ = self._service({
            "/collections/records": SWE_LITE,
            "/telemetry": telemetry,
            "/cluster": {"status": "disabled"},
        })
        with patch.dict(os.environ, {"QDRANT_MEMORY_LIMIT": "4G"}):
            report = await service.memory_report()
        assert report.collections[0].stored_vectors == 1330435
        assert report.write_status == STATUS_INSUFFICIENT
        assert report.recommendation == RECOMMEND_SEGMENT_CAP

    @pytest.mark.asyncio
    async def test_missing_telemetry_and_cluster_do_not_fail_the_report(self) -> None:
        service, _ = self._service({
            "/collections/records": LARGE_COLLECTION,
            "/telemetry": RuntimeError("telemetry disabled"),
            "/cluster": RuntimeError("no cluster"),
        })
        with patch.dict(os.environ, {"QDRANT_MEMORY_LIMIT": "14G"}):
            report = await service.memory_report()
        assert report.status == STATUS_OK
        assert report.nodes == 1

    @pytest.mark.asyncio
    async def test_counts_cluster_peers(self) -> None:
        info = _collection(5_000_000, 1536, shard_number=2, replication_factor=1)
        service, _ = self._service({
            "/collections/records": info,
            "/telemetry": {},
            "/cluster": {"status": "enabled", "peers": {"1": {}, "2": {}}},
        })
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QDRANT_MEMORY_LIMIT", None)
            report = await service.memory_report()
        assert report.nodes == 2
        assert report.status == STATUS_UNKNOWN

    @pytest.mark.asyncio
    async def test_unreadable_limit_is_ignored_with_a_warning(self) -> None:
        service, _ = self._service({
            "/collections/records": LARGE_COLLECTION,
            "/telemetry": {},
            "/cluster": {},
        })
        with patch.dict(os.environ, {"QDRANT_MEMORY_LIMIT": "plenty"}), \
             patch("app.services.vector_db.qdrant.qdrant.logger") as log:
            report = await service.memory_report()
        assert report.available_bytes is None
        assert report.status == STATUS_UNKNOWN
        log.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_collection_names_are_url_encoded(self) -> None:
        service, client = self._service({
            "/collections/a b": LARGE_COLLECTION,
            "/telemetry": {},
            "/cluster": {},
        })

        async def request(*, type_: type, method: str, url: str, **kwargs: object) -> dict:
            if url.startswith("/collections/"):
                assert url == "/collections/a%20b"
                return {"result": LARGE_COLLECTION}
            return {"result": {}}

        client.http.client.request = AsyncMock(side_effect=request)
        report = await service.memory_report()
        assert report.points == LARGE_COLLECTION["points_count"]

    @pytest.mark.asyncio
    async def test_other_providers_report_nothing(self) -> None:
        from app.services.vector_db.interface.vector_db import IVectorDBService

        class Minimal(IVectorDBService):
            pass

        for name in list(getattr(Minimal, "__abstractmethods__", ())):
            setattr(Minimal, name, lambda *_a, **_k: None)
        Minimal.__abstractmethods__ = frozenset()
        assert await Minimal().memory_report() is None


class TestPayloadIndexTiers:
    def test_cold_and_legacy_on_disk_indexes_leave_the_hot_set(self) -> None:
        hot = collection_footprint("r", LARGE_COLLECTION).payload_index_bytes
        info = copy.deepcopy(LARGE_COLLECTION)
        info["payload_schema"]["metadata.virtualRecordId"]["params"] = {"type": "keyword", "memory": "cold"}
        info["payload_schema"]["connectorIds"]["params"] = {"type": "keyword", "on_disk": True}
        cooled = collection_footprint("r", info).payload_index_bytes
        assert cooled < hot
        assert cooled == pytest.approx(hot * (5082506 + 5082556 + 150000) / (5082506 + 3 * 5082556 + 150000), rel=1e-6)


def _turbo_info(points: int, dim: int, quantization: dict | None) -> dict:
    info = _collection(points, dim, quantization)
    if quantization is None:
        info["config"].pop("quantization_config")
    return info


class TestQuantizationFollowsTheCollection:
    def test_an_empty_collection_created_without_quantization_reports_none(self) -> None:
        # The app sets quantization_config on every collection it creates with one, so a null one means none.
        from app.services.vector_db.qdrant.memory_sizing import collection_footprint

        fp = collection_footprint("records", _turbo_info(0, 384, None))
        assert fp.quantization == "none"
        assert fp.always_ram is False
        assert fp.quantized_vectors_bytes == 0

    def test_an_empty_int8_collection_reports_scalar(self) -> None:
        from app.services.vector_db.qdrant.memory_sizing import collection_footprint

        fp = collection_footprint("records", _turbo_info(0, 384, {"scalar": {"type": "int8", "always_ram": True}}))
        assert fp.quantization == "scalar"
        assert fp.always_ram is True
        assert fp.quantized_vectors_bytes == 0

    @pytest.mark.parametrize(
        "quantization,kind,per_point",
        [
            ({"turbo": {"bits": "bits4"}}, "turbo", 192),
            ({"turbo": {"bits": "bits2"}}, "turbo", 96),
            ({"scalar": {"type": "int8"}}, "scalar", 388),
            ({"binary": {}}, "binary", 48),
            (None, "none", None),
        ],
    )
    def test_an_existing_collection_keeps_the_sizing_of_its_own_config(self, quantization, kind, per_point) -> None:
        from app.services.vector_db.qdrant.memory_sizing import collection_footprint

        fp = collection_footprint("records", _turbo_info(10_000, 384, quantization))
        assert fp.quantization == kind
        if per_point is not None:
            assert fp.quantized_vectors_bytes == 10_000 * per_point


# GET /collections/records on the test site (Qdrant 1.20.2, 3.67M points), trimmed: only VECTOR_QUANTIZATION=turbo
# and VECTOR_TURBO_BITS=2 were set, so the 2-bit copy and the graph were created cold. The cgroup was reclaiming
# continuously while the old estimate said "ok".
SITE_COLLECTION = {
    "points_count": 3_670_713,
    "segments_count": 30,
    "config": {
        "params": {
            "vectors": {"dense": {"size": 1536, "distance": "Cosine", "on_disk": True}},
            "sparse_vectors": {"sparse": {"index": {"on_disk": True}, "modifier": "idf"}},
        },
        "hnsw_config": {"m": 16, "ef_construct": 256, "on_disk": True},
        "quantization_config": {"turbo": {"bits": "bits2", "always_ram": False}},
    },
    "payload_schema": {
        name: {"data_type": "keyword", "points": 3_670_000}
        for name in ("metadata.virtualRecordId", "metadata.orgId", "metadata.blockId", "metadata.contentRev",
                     "metadata.embedKey", "connectorIds", "recordGroupIds")
    },
}


class TestColdHotPath:
    def test_the_sites_cold_copy_and_graph_are_counted_and_named(self) -> None:
        fp = collection_footprint("records", SITE_COLLECTION)
        assert fp.cold_hot_path == ("hnsw", "quantized")
        assert fp.quantized_vectors_bytes == 3_670_713 * 1536 * 2 // 8
        assert fp.hnsw_bytes == 3_670_713 * 80
        assert fp.write_path_payload_index_bytes == 3 * 3_670_000 * 33
        assert fp.segments == 30

    def test_the_site_is_never_ok_under_its_6g_limit(self) -> None:
        report = assess_memory({"records": SITE_COLLECTION}, configured_limit_bytes=6 * GIB, host_ram_bytes=None)
        assert report.status == STATUS_LAYOUT_COLD
        assert report.to_dict()["coldHotPathBytes"] == report.cold_hot_path_bytes > 1.5 * GIB

    @pytest.mark.parametrize("limit", [6, 64])
    def test_a_cold_working_set_is_never_ok_at_any_limit(self, limit) -> None:
        report = assess_memory({"records": SITE_COLLECTION}, configured_limit_bytes=limit * GIB, host_ram_bytes=None)
        assert report.status != STATUS_OK

    def test_a_cold_working_set_that_does_not_fit_is_insufficient(self) -> None:
        report = assess_memory({"records": SITE_COLLECTION}, configured_limit_bytes=4 * GIB, host_ram_bytes=None)
        assert report.status == STATUS_INSUFFICIENT

    def test_explicit_tiers_override_the_legacy_flags(self) -> None:
        info = copy.deepcopy(SITE_COLLECTION)
        info["config"]["quantization_config"]["turbo"]["memory"] = "pinned"
        info["config"]["hnsw_config"]["memory"] = "cached"
        fp = collection_footprint("records", info)
        assert fp.cold_hot_path == ()
        assert assess_memory({"r": info}, configured_limit_bytes=6 * GIB, host_ram_bytes=None).status == STATUS_OK

    def test_always_ram_pins_a_copy_without_a_tier(self) -> None:
        info = copy.deepcopy(SITE_COLLECTION)
        info["config"]["quantization_config"]["turbo"]["always_ram"] = True
        assert collection_footprint("records", info).cold_hot_path == ("hnsw",)

    def test_an_empty_collection_has_nothing_cold(self) -> None:
        info = copy.deepcopy(SITE_COLLECTION)
        info["points_count"] = 0
        assert collection_footprint("records", info).cold_hot_path == ()

    def test_only_the_cold_vectors_bytes_are_cold(self) -> None:
        """Two named vectors, one copy pinned and one cold: only the cold one's bytes are read from disk."""
        info = _two_vectors(pinned={"turbo": {"bits": "bits2", "memory": "pinned"}},
                            other={"turbo": {"bits": "bits2", "memory": "cold"}})
        fp = collection_footprint("records", info)
        assert fp.cold_hot_path == ("quantized",)
        assert fp.cold_hot_path_bytes == fp.quantized_vectors_bytes // 2

    def test_cold_bytes_are_the_nodes_share_like_the_index(self) -> None:
        info = copy.deepcopy(SITE_COLLECTION)
        info["config"]["params"].update(shard_number=2, replication_factor=1)
        one = assess_memory({"records": info}, configured_limit_bytes=64 * GIB, host_ram_bytes=None, nodes=1)
        two = assess_memory({"records": info}, configured_limit_bytes=64 * GIB, host_ram_bytes=None, nodes=2)
        assert two.cold_hot_path_bytes == pytest.approx(one.cold_hot_path_bytes / 2, abs=1)
        assert two.cold_hot_path_bytes <= two.index_bytes


def _two_vectors(*, pinned: dict, other: dict) -> dict:
    """SITE_COLLECTION with two named dense vectors, each with its own quantization, and the graph cached."""
    info = copy.deepcopy(SITE_COLLECTION)
    dense = info["config"]["params"]["vectors"]["dense"]
    info["config"]["params"]["vectors"] = {"dense": {**dense, "quantization_config": pinned},
                                           "other": {**dense, "quantization_config": other}}
    info["config"]["hnsw_config"]["memory"] = "cached"
    return info


class TestMeasuredBase:
    """The base is what Qdrant's allocator holds beyond the counted heap, not a 2 GiB constant: a small install
    otherwise left the pinned layout long before its memory ran short."""

    MIB = 1024**2

    def _pinned_site(self, points: int) -> dict:
        info = copy.deepcopy(SITE_COLLECTION)
        info["points_count"] = points
        info["config"]["quantization_config"]["turbo"].update(memory="pinned", always_ram=True)
        info["config"]["hnsw_config"]["memory"] = "cached"
        for schema in info["payload_schema"].values():
            schema["points"] = points
        return info

    def test_the_base_is_resident_memory_minus_the_counted_heap(self) -> None:
        info = self._pinned_site(750_000)
        fp = collection_footprint("records", info)
        heap = fp.quantized_vectors_bytes + fp.payload_index_bytes
        report = assess_memory({"records": info}, configured_limit_bytes=2400 * self.MIB, host_ram_bytes=None,
                               process_resident_bytes=heap + 600 * self.MIB)
        assert report.base_bytes == 600 * self.MIB
        assert report.needed_bytes == int(report.index_bytes * 1.2) + 600 * self.MIB
        assert report.status == STATUS_OK

    def test_the_measured_base_has_a_floor(self) -> None:
        report = assess_memory({"records": self._pinned_site(750_000)}, configured_limit_bytes=2400 * self.MIB,
                               host_ram_bytes=None, process_resident_bytes=10 * self.MIB)
        assert report.base_bytes == MIN_BASE_BYTES

    def test_a_cached_copy_is_not_subtracted(self) -> None:
        """Only heap structures are in the allocator's figure; a cached copy lives in the page cache."""
        info = copy.deepcopy(SITE_COLLECTION)
        info["config"]["quantization_config"]["turbo"]["memory"] = "cached"
        fp = collection_footprint("records", info)
        report = assess_memory({"records": info}, configured_limit_bytes=6 * GIB, host_ram_bytes=None,
                               process_resident_bytes=fp.payload_index_bytes + 700 * self.MIB)
        assert report.base_bytes == 700 * self.MIB

    def test_a_cached_named_vector_is_not_subtracted_next_to_a_pinned_one(self) -> None:
        info = _two_vectors(pinned={"turbo": {"bits": "bits2", "memory": "pinned"}},
                            other={"turbo": {"bits": "bits2", "memory": "cached"}})
        fp = collection_footprint("records", info)
        pinned = fp.quantized_vectors_bytes // 2
        report = assess_memory({"records": info}, configured_limit_bytes=6 * GIB, host_ram_bytes=None,
                               process_resident_bytes=pinned + fp.payload_index_bytes + 700 * self.MIB)
        assert report.base_bytes == 700 * self.MIB

    def test_a_cached_payload_index_is_not_subtracted(self) -> None:
        """A cached payload index is memory-mapped; only a pinned (or legacy in-RAM) one is on Qdrant's heap."""
        info = self._pinned_site(750_000)
        info["payload_schema"]["metadata.orgId"]["params"] = {"type": "keyword", "memory": "cached"}
        fp = collection_footprint("records", info)
        cached = 750_000 * 33
        report = assess_memory({"records": info}, configured_limit_bytes=6 * GIB, host_ram_bytes=None,
                               process_resident_bytes=fp.quantized_vectors_bytes + fp.payload_index_bytes - cached
                               + 700 * self.MIB)
        assert report.base_bytes == 700 * self.MIB

    def test_a_pinned_graph_and_sparse_index_are_subtracted(self) -> None:
        """Pinned means on Qdrant's heap for the graph and the sparse index too (default for a sparse index), so the
        allocator's figure holds them; a cached graph and a cold sparse index are not."""
        info = self._pinned_site(750_000)
        info["config"]["hnsw_config"]["memory"] = "pinned"
        info["config"]["params"]["sparse_vectors"] = {"sparse": {"index": {}}, "cold": {"index": {"on_disk": True}}}
        fp = collection_footprint("records", info)
        heap = fp.quantized_vectors_bytes + fp.payload_index_bytes + fp.hnsw_bytes + 750_000 * 50
        assert fp.heap_bytes == heap
        report = assess_memory({"records": info}, configured_limit_bytes=6 * GIB, host_ram_bytes=None,
                               process_resident_bytes=heap + 700 * self.MIB)
        assert report.base_bytes == 700 * self.MIB

    def test_an_untiered_copy_next_to_cached_originals_is_on_the_heap(self) -> None:
        """Without a tier or always_ram, Qdrant pins the copy when the originals are cached."""
        info = self._pinned_site(750_000)
        info["config"]["quantization_config"]["turbo"] = {"bits": "bits2", "always_ram": False}
        info["config"]["params"]["vectors"]["dense"] = {"size": 1536, "distance": "Cosine", "memory": "cached"}
        fp = collection_footprint("records", info)
        assert fp.heap_bytes == fp.quantized_vectors_bytes + fp.payload_index_bytes
        assert "quantized" not in fp.cold_hot_path

    def test_without_telemetry_the_constant_stays(self) -> None:
        report = assess_memory({"records": self._pinned_site(750_000)}, configured_limit_bytes=2400 * self.MIB,
                               host_ram_bytes=None)
        assert report.base_bytes == BASE_BYTES

    @pytest.mark.asyncio
    async def test_the_service_reads_resident_memory_from_telemetry(self) -> None:
        service, _ = TestQdrantServiceMemoryReport._service({
            "/collections/records": self._pinned_site(150_000),
            "/telemetry": {"app": {"system": {}}, "memory": {"resident_bytes": 900 * self.MIB}},
            "/cluster": {},
        })
        with patch.dict(os.environ, {"QDRANT_MEMORY_LIMIT": "2400m"}):
            report = await service.memory_report()
        fp = report.collections[0]
        assert report.base_bytes == 900 * self.MIB - fp.quantized_vectors_bytes - fp.payload_index_bytes


def test_the_published_spec_lists_every_status_and_field_the_report_returns() -> None:
    """The route passes the report's body through; a status or field missing from pipeshub-openapi.yaml breaks
    response validation and the enums of generated clients."""
    from app.services.vector_db.qdrant import memory_sizing as ms
    from tests.support.openapi_spec import openapi_spec

    operation = next(op for path in openapi_spec()["paths"].values() for op in path.values()
                     if isinstance(op, dict) and op.get("operationId") == "getVectorDbMemoryReport")
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    statuses = {ms.STATUS_OK, ms.STATUS_INSUFFICIENT, ms.STATUS_LAYOUT_COLD, ms.STATUS_UNKNOWN, "unsupported"}
    assert statuses <= set(schema["properties"]["status"]["enum"])
    body = assess_memory({"records": SITE_COLLECTION}, configured_limit_bytes=6 * GIB, host_ram_bytes=None).to_dict()
    assert set(body) <= set(schema["properties"])
