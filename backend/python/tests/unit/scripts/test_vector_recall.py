"""vector_recall's pure parts: config parsing, the search bodies it sends, recall and percentiles, and the key it never prints."""

from __future__ import annotations

import json

import pytest

from app.scripts import vector_recall as vr


def test_a_config_spec_becomes_search_params() -> None:
    cfg = vr.parse_config("ef=128,oversampling=2,rescore=false")
    assert cfg.params() == {"exact": False, "hnsw_ef": 128,
                            "quantization": {"rescore": False, "oversampling": 2.0}}
    assert cfg.label == "ef=128,oversampling=2,rescore=false"
    assert vr.parse_config("default").params() == {"exact": False}
    assert vr.parse_config("ignore=true,indexed_only=yes").params() == {
        "exact": False, "indexed_only": True, "quantization": {"ignore": True}}


@pytest.mark.parametrize("spec", ["ef=0", "ef", "oversampling=0.5", "rescore=maybe", "exact=true", "ef=abc"])
def test_a_bad_config_spec_is_refused(spec: str) -> None:
    with pytest.raises(ValueError):
        vr.parse_config(spec)


def test_ground_truth_is_exact_and_full_precision_unless_asked() -> None:
    assert vr.truth_params(vr.TRUTH_FULL) == {"exact": True, "quantization": {"ignore": True}}
    assert vr.truth_params(vr.TRUTH_QUANTIZED)["exact"] is True


def test_a_query_body_is_compact_and_bounded() -> None:
    vector = [0.123456789123] * 3072
    body = vr.query_body(vector, using="dense", limit=11, params={"exact": False},
                         query_filter={"must": [{"key": "org", "match": {"value": "o1"}}]}, max_body_bytes=100 * 1024)
    parsed = json.loads(body)
    assert parsed["using"] == "dense" and parsed["limit"] == 11 and parsed["with_vector"] is False
    assert parsed["query"][0] == 0.1234568
    assert len(body) < 100 * 1024
    with pytest.raises(ValueError, match="over the"):
        vr.query_body(vector, using=None, limit=11, params={}, query_filter=None, max_body_bytes=1024)


def test_recall_drops_the_query_point_and_counts_the_overlap() -> None:
    exact = vr.top_ids([{"id": 7}, {"id": 1}, {"id": 2}, {"id": 3}], self_id=7, k=3)
    approx = vr.top_ids([{"id": 1}, {"id": 7}, {"id": 9}, {"id": 3}], self_id=7, k=3)
    assert exact == [1, 2, 3] and approx == [1, 9, 3]
    assert vr.recall_at_k(approx, exact, 3) == pytest.approx(2 / 3)
    assert vr.recall_at_k([], [], 3) is None
    assert vr.recall_at_k([5], [5], 10) == 1.0


def test_percentiles_interpolate() -> None:
    assert vr.percentile([], 50) is None
    assert vr.percentile([4.0], 99) == 4.0
    assert vr.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert vr.percentile([10.0, 0.0], 100) == 10.0


def test_the_vector_to_query_is_found_or_must_be_named() -> None:
    def info(vectors):  # noqa: ANN202
        return {"config": {"params": {"vectors": vectors}}}

    assert vr.pick_vector(info({"size": 128, "distance": "Cosine"}), None) == (None, {"size": 128, "distance": "Cosine"})
    assert vr.pick_vector(info({"dense": {"size": 1536}, "other": {"size": 8}}), None) == ("dense", {"size": 1536})
    assert vr.pick_vector(info({"img": {"size": 512}}), None) == ("img", {"size": 512})
    assert vr.pick_vector(info({"a": {"size": 1}, "b": {"size": 2}}), "b") == ("b", {"size": 2})
    with pytest.raises(ValueError):
        vr.pick_vector(info({"a": {"size": 1}, "b": {"size": 2}}), None)
    with pytest.raises(ValueError):
        vr.pick_vector(info({"dense": {"size": 1}}), "missing")


def test_the_exact_scan_estimate() -> None:
    assert vr.exact_scan_bytes(1000, {"size": 1536}, vr.TRUTH_FULL) == 1000 * 1536 * 4
    assert vr.exact_scan_bytes(1000, {"size": 1536}, vr.TRUTH_QUANTIZED) == 1000 * 1540


@pytest.mark.parametrize("dense, per_dimension", [
    ({"size": 1536, "datatype": "float16"}, 2),
    ({"size": 1536, "datatype": "float32"}, 4),
    ({"size": 1536}, 4),  # Qdrant leaves datatype out for float32
])
def test_the_exact_scan_reads_the_collections_datatype(dense, per_dimension) -> None:
    info = {"config": {"params": {"vectors": {"dense": dense}}}}
    _, vector = vr.pick_vector(info, None)
    assert vr.exact_scan_bytes(1000, vector, vr.TRUTH_FULL) == 1000 * 1536 * per_dimension
    # The quantized copy does not depend on the originals' datatype.
    assert vr.exact_scan_bytes(1000, vector, vr.TRUTH_QUANTIZED) == 1000 * 1540


def test_url_and_key_come_from_args_or_env(tmp_path) -> None:
    assert vr.resolve_url(None, {}) == "http://localhost:6333"
    assert vr.resolve_url(None, {"QDRANT_HOST": "qdrant", "QDRANT_PORT": "6334"}) == "http://qdrant:6334"
    assert vr.resolve_url(None, {"QDRANT_URL": "https://q.example/"}) == "https://q.example"
    assert vr.resolve_url("http://x:1/", {"QDRANT_URL": "y"}) == "http://x:1"
    key_file = tmp_path / "key"
    key_file.write_text("from-file\n")
    assert vr.resolve_api_key("QDRANT_API_KEY", str(key_file), {"QDRANT_API_KEY": "from-env"}) == "from-file"
    assert vr.resolve_api_key("MY_KEY", None, {"MY_KEY": " k "}) == "k"
    assert vr.resolve_api_key("MY_KEY", None, {}) is None


def test_a_transport_failure_prints_only_its_class(monkeypatch, capsys) -> None:
    secret = "qa-secret-key-123"
    monkeypatch.setenv("QDRANT_API_KEY", secret)

    class Boom(Exception):
        pass

    async def fail(args, env):  # noqa: ANN202
        raise Boom(f"request with api-key {env['QDRANT_API_KEY']}")

    monkeypatch.setattr(vr, "run", fail)
    assert vr.main(["--collection", "c"]) == vr.EXIT_FAILED
    out = capsys.readouterr()
    assert secret not in out.out + out.err
    assert "Boom" in out.err


def test_the_table_has_a_row_per_config() -> None:
    result = vr.ConfigResult(label="ef=64", params={}, recalls=[1.0, 0.5], client_ms=[3.0, 5.0], server_ms=[1.0])
    exact = vr.ConfigResult(label="exact (full)", params={}, client_ms=[9.0])
    table = vr.render_table({"collection": "c", "points": 2, "vector": "dense", "dimension": 4, "k": 2,
                             "queries": 2, "truth": "full", "exact": exact.summary(), "configs": [result.summary()]})
    lines = table.splitlines()
    assert len(lines) == 4 and lines[3].startswith("ef=64") and "0.75" in lines[3]


def test_a_run_with_no_comparison_fails_but_still_reports(monkeypatch, capsys) -> None:
    """Every query refused (a body over --max-body-kb) or timed out: the report prints, and the exit says nothing was measured."""
    failed = vr.ConfigResult(label="ef=64", params={}, errors=3)

    async def nothing(args, env):  # noqa: ANN202
        return {"collection": "c", "points": 10, "vector": None, "dimension": 3072, "k": 10, "queries": 3,
                "truth": "full", "filter": False, "exact": vr.ConfigResult(label="exact", params={}, errors=3).summary(),
                "configs": [failed.summary()]}

    monkeypatch.setattr(vr, "run", nothing)
    assert vr.main(["--collection", "c", "--json"]) == vr.EXIT_FAILED
    out = capsys.readouterr()
    assert '"collection": "c"' in out.out and "no exact/approximate comparison succeeded" in out.err


_BIG_FILTER = {"must": [{"key": "k", "match": {"value": "x" * 200}}]}


@pytest.mark.parametrize("call", [
    lambda reader: reader.count(_BIG_FILTER),
    lambda reader: reader.sample(3, None, _BIG_FILTER),
    lambda reader: reader.search(b"{" + b" " * 200 + b"}"),
], ids=["count", "sample", "search"])
async def test_every_request_body_is_held_to_the_limit(call) -> None:
    """count() and sample() too: a large --filter would otherwise be sent before any query is checked."""
    sent: list[bytes] = []

    class Client:
        async def request(self, method, url, content=None, headers=None):  # noqa: ANN202
            sent.append(content)
            raise AssertionError("an over-limit body was sent")

    reader = vr.QdrantReader(Client(), "c", concurrency=1, sleep_s=0, max_body_bytes=64)
    with pytest.raises(ValueError, match="over the 64-byte limit"):
        await call(reader)
    assert sent == []
