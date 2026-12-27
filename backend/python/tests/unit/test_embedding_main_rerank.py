"""The embedding server's /v1/rerank: Cohere-shaped answers, bounded requests, no document text in errors."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config.configuration_service import ConfigurationService
from app.embedding_main import app
from app.modules.reranker.local_model import (
    CPU_RERANKER_MODEL,
    MAX_RERANK_DOCUMENTS,
    LocalReranker,
)
from app.utils.embedding_server_client import embedding_server_auth_headers


@pytest.fixture
def client() -> Iterator[tuple[TestClient, MagicMock]]:
    reranker = MagicMock(spec=LocalReranker)
    reranker.scores = AsyncMock(return_value=[0.1, 2.5, -1.0])
    with (
        patch("app.embedding_main._local_model_in_use", new_callable=AsyncMock, return_value=False),
        patch("app.embedding_main.ConfigurationService", return_value=MagicMock(spec=ConfigurationService)),
        patch("app.embedding_main.local_reranker", reranker),
        TestClient(app, headers=embedding_server_auth_headers()) as test_client,
    ):
        yield test_client, reranker


def _body(**overrides: object) -> dict:
    return {"model": CPU_RERANKER_MODEL, "query": "tides", "documents": ["a", "b", "c"], **overrides}


def test_results_are_best_first_with_their_document_index(client) -> None:
    test_client, reranker = client
    response = test_client.post("/v1/rerank", json=_body())
    assert response.status_code == 200
    assert response.json() == {"model": CPU_RERANKER_MODEL, "results": [
        {"index": 1, "relevance_score": 2.5}, {"index": 0, "relevance_score": 0.1}, {"index": 2, "relevance_score": -1.0},
    ]}
    reranker.scores.assert_awaited_once_with(CPU_RERANKER_MODEL, "tides", ["a", "b", "c"])


def test_top_n_cuts_the_answer(client) -> None:
    test_client, _ = client
    assert [r["index"] for r in test_client.post("/v1/rerank", json=_body(top_n=1)).json()["results"]] == [1]


@pytest.mark.parametrize(
    "body",
    [_body(documents=[]), _body(documents=["d"] * (MAX_RERANK_DOCUMENTS + 1)), _body(query=""), _body(top_n=0)],
    ids=["no documents", "too many", "empty query", "top_n 0"],
)
def test_requests_out_of_bounds_are_refused_before_any_scoring(client, body) -> None:
    test_client, reranker = client
    assert test_client.post("/v1/rerank", json=body).status_code == 422
    reranker.scores.assert_not_awaited()


def test_a_model_this_server_does_not_rerank_with_is_a_404(client) -> None:
    test_client, reranker = client
    reranker.scores = AsyncMock(side_effect=ValueError("not a reranker"))
    assert test_client.post("/v1/rerank", json=_body(model="BAAI/bge-m3")).status_code == 404


def test_a_failure_answers_500_without_the_documents(client, caplog) -> None:
    test_client, reranker = client
    reranker.scores = AsyncMock(side_effect=RuntimeError("boom: secret passage"))
    response = test_client.post("/v1/rerank", json=_body(documents=["secret passage"]))
    assert response.status_code == 500
    assert "secret" not in response.text and "secret" not in caplog.text


async def test_the_local_reranker_runs_only_the_models_it_knows() -> None:
    model = MagicMock()
    model.predict.return_value = [0.5, 1.5]
    loaded: list[str] = []

    def loader(name: str) -> MagicMock:
        loaded.append(name)
        return model

    local = LocalReranker(threads=2, max_concurrency=1, loader=loader)
    assert await local.scores(CPU_RERANKER_MODEL, "q", ["a", "b"]) == [0.5, 1.5]
    assert await local.scores(CPU_RERANKER_MODEL, "q", ["c", "d"]) == [0.5, 1.5]
    assert loaded == [CPU_RERANKER_MODEL]
    with pytest.raises(ValueError):
        await local.scores("BAAI/bge-reranker-v2-m3", "q", ["a"])


class TestOpenVinoRuntime:
    def _decision(self):  # noqa: ANN202
        from app.utils.embedding_precision import INT8, PrecisionDecision

        return PrecisionDecision(INT8, "EMBEDDING_SERVER_RUNTIME=openvino", "1", INT8)

    def test_the_model_runs_on_openvino_and_its_window_is_the_cpu_chunk_size(self, monkeypatch) -> None:
        from app import embedding_main
        from app.embedding_main import ModelManager

        attached = []
        monkeypatch.setattr("app.services.openvino.encoder.attach_openvino", lambda *a, **k: attached.append(a[1]))
        monkeypatch.setattr(embedding_main, "CPU_MAX_SEQ_LENGTH", 384)
        model = MagicMock(max_seq_length=8192)
        got, decision = ModelManager()._attach_openvino(model, "BAAI/bge-m3", self._decision())

        assert attached == ["BAAI/bge-m3"]
        assert got.max_seq_length == 384
        assert decision.precision == "int8-w"
        assert got._pipeshub_precision is decision

    def test_a_model_openvino_cannot_build_falls_back_to_fp32_for_this_boot(self, monkeypatch) -> None:
        from app import embedding_main
        from app.embedding_main import ModelManager
        from app.services.openvino.encoder import OpenVinoUnavailable

        def refuse(*_: object, **__: object) -> None:
            raise OpenVinoUnavailable("no")

        downgraded = MagicMock(precision="fp32")
        monkeypatch.setattr("app.services.openvino.encoder.attach_openvino", refuse)
        monkeypatch.setattr(embedding_main.precision_selector, "downgrade_for_boot", lambda why: downgraded)
        model = MagicMock(max_seq_length=8192)
        got, decision = ModelManager()._attach_openvino(model, "BAAI/bge-m3", self._decision())

        assert decision is downgraded
        assert got.max_seq_length == 8192


@pytest.fixture
def usable_cpus(monkeypatch) -> Iterator:
    """Set the CPUs this process may use: ``usable_cpus(affinity, quota)``, ``quota`` as cgroup ``cpu.max`` CPUs."""
    import app.services.resource_governor.probe as probe

    def _set(affinity: int, quota: float | None = None) -> None:
        monkeypatch.setattr(probe.os, "sched_getaffinity", lambda _pid: set(range(affinity)), raising=False)
        monkeypatch.setattr(probe, "_cgroup_v2_cpu_quota", lambda: quota)
        monkeypatch.setattr(probe, "_cgroup_v1_cpu_quota", lambda: None)
        monkeypatch.delenv("PIPESHUB_CONTAINER_CPUS", raising=False)
        probe._resolve_effective_cpus.cache_clear()

    _set(64)
    yield _set
    probe._resolve_effective_cpus.cache_clear()


@pytest.mark.usefixtures("usable_cpus")
class TestOpenVinoThreads:
    """The OpenVINO embedder's threads per encode: EMBEDDING_SERVER_THREADS, else what torch uses (OMP_NUM_THREADS),
    never more than the CPUs the process may use."""

    def _attached_threads(self, monkeypatch) -> int:
        from app.embedding_main import ModelManager
        from app.utils.embedding_precision import INT8, PrecisionDecision

        seen = []
        monkeypatch.setattr("app.services.openvino.encoder.attach_openvino", lambda *a, **k: seen.append(k["threads"]))
        ModelManager()._attach_openvino(MagicMock(max_seq_length=512), "BAAI/bge-m3", PrecisionDecision(INT8, "t", "1", INT8))
        return seen[0]

    def test_the_embedder_setting_decides(self, monkeypatch) -> None:
        monkeypatch.setenv("OMP_NUM_THREADS", "2")
        monkeypatch.setenv("EMBEDDING_SERVER_THREADS", "14")
        assert self._attached_threads(monkeypatch) == 14

    @pytest.mark.parametrize(
        ("affinity", "quota", "expected"),
        [(16, None, 16), (64, 6.0, 6), (64, 2.5, 2), (8, 12.0, 8), (64, None, 62)],
        ids=["cpuset", "cpu_max_quota", "fractional_quota", "affinity_under_quota", "whole_host"],
    )
    def test_the_setting_is_clamped_to_the_cpus_the_process_may_use(
        self, monkeypatch, usable_cpus, affinity, quota, expected,
    ) -> None:
        # A host-sized value (cores - 2 on a 64-core host) in a container pinned to fewer CPUs or given a quota.
        monkeypatch.setenv("EMBEDDING_SERVER_THREADS", "62")
        usable_cpus(affinity, quota)
        assert self._attached_threads(monkeypatch) == expected

    @pytest.mark.parametrize("value", [None, "", "0", "many"])
    def test_without_a_valid_setting_it_runs_as_today(self, monkeypatch, value) -> None:
        monkeypatch.setenv("OMP_NUM_THREADS", "3")
        if value is None:
            monkeypatch.delenv("EMBEDDING_SERVER_THREADS", raising=False)
        else:
            monkeypatch.setenv("EMBEDDING_SERVER_THREADS", value)
        assert self._attached_threads(monkeypatch) == 3

    def test_the_compiled_model_runs_one_encode_on_that_many_threads(self, monkeypatch) -> None:
        import sys
        import types

        from app.services.openvino.encoder import attach_openvino

        compiled_with = []

        class _Core:
            def compile_model(self, model, device, config):  # noqa: ANN202
                compiled_with.append((device, config))
                return MagicMock(inputs=[])

        monkeypatch.setitem(sys.modules, "openvino", types.SimpleNamespace(Core=_Core))
        transformer = MagicMock()
        transformer.auto_model.parameters.return_value = []
        attach_openvino([transformer], "BAAI/bge-m3", MagicMock(), threads=14,
                        build=lambda *a, **k: (object(), "path"))
        assert compiled_with == [("CPU", {"INFERENCE_NUM_THREADS": "14", "PERFORMANCE_HINT": "LATENCY"})]
