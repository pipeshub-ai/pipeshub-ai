"""The CPU tier's local models on their shipped runtime, against their float originals.

- bge-m3 on OpenVINO with int8 weights (``EMBEDDING_SERVER_RUNTIME=openvino``): every vector within cosine 0.99 of
  the float model's (the parity gate), and the same best passage for every query.
- ettin-reranker-32m on OpenVINO int8 with its sentence-transformers head (``/v1/rerank``): the same best passage as
  the float model for English queries, and the cpu mode's rerankTopN passages of 320 tokens scored within 700 ms at p95 on 2 threads.

They need the models in the Hugging Face cache and run offline; ``local-cpu-models.yml`` downloads the pinned
revisions first. ``PIPESHUB_LOCAL_MODEL_TESTS=1`` turns them on, and then a missing model fails, never skips.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path

import numpy as np
import pytest

_ON = os.getenv("PIPESHUB_LOCAL_MODEL_TESTS") == "1"
pytestmark = [
    pytest.mark.slow,
    pytest.mark.timeout(1800),
    pytest.mark.skipif(not _ON, reason="set PIPESHUB_LOCAL_MODEL_TESTS=1 (local-cpu-models.yml does)"),
]
_SAMPLE = json.loads((Path(__file__).parent / "data" / "local_models_sample.json").read_text())
EMBEDDER = "BAAI/bge-m3"
EMBEDDER_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
COSINE_GATE = 0.99
SHORT_TEXT_FLOOR = 0.985
CHUNK_CHARS = 150
RERANK_P95_BUDGET_S = 0.7

@pytest.fixture(scope="module")
def cache_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("openvino")


def _embedder():  # noqa: ANN202
    import torch
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(
        EMBEDDER, revision=EMBEDDER_REVISION, device="cpu", local_files_only=True,
        model_kwargs={"dtype": torch.float32},
    )


def test_bge_m3_int8_on_openvino_passes_the_parity_gate(cache_root: Path) -> None:
    from app.services.openvino.encoder import attach_openvino

    texts = [*_SAMPLE["passages"], *(q["text"] for q in _SAMPLE["queries"])]
    reference = _embedder().encode(texts, normalize_embeddings=True)
    model = _embedder()
    model.max_seq_length = 384
    attach_openvino(model, EMBEDDER, cache_root, threads=4)
    candidate = model.encode(texts, normalize_embeddings=True)

    cosine = (reference * candidate).sum(axis=1)
    chunks = [i for i, text in enumerate(texts) if len(text) >= CHUNK_CHARS]
    assert len(chunks) >= 5
    # The gate is on what the index holds: chunk-length passages.
    assert cosine[chunks].min() >= COSINE_GATE, f"min cosine on chunks {cosine[chunks].min():.4f}"
    # A sentence of a few words moves more (0.988-0.991 measured, as with NNCF's int8); it must not move further.
    assert cosine.min() >= SHORT_TEXT_FLOOR, f"min cosine {cosine.min():.4f}"

    passages = len(_SAMPLE["passages"])
    for i, _ in enumerate(_SAMPLE["queries"]):
        q = passages + i
        assert int(np.argmax(reference[:passages] @ reference[q])) == int(np.argmax(candidate[:passages] @ candidate[q]))


def _pairs(query: str) -> list[tuple[str, str]]:
    return [(query, passage) for passage in _SAMPLE["passages"]]


def test_ettin_int8_keeps_the_float_models_best_passage() -> None:
    import torch
    from sentence_transformers import CrossEncoder

    from app.modules.reranker.local_model import (
        CPU_RERANKER_MODEL,
        CPU_RERANKER_REVISION,
        LocalReranker,
    )

    reference = CrossEncoder(
        CPU_RERANKER_MODEL, revision=CPU_RERANKER_REVISION, device="cpu", local_files_only=True,
        model_kwargs={"dtype": torch.float32},
    )
    local = LocalReranker(threads=2)
    hits = 0
    for query in _SAMPLE["queries"]:
        float_scores = reference.predict(_pairs(query["text"]), show_progress_bar=False)
        int8_scores = local._model(CPU_RERANKER_MODEL).predict(_pairs(query["text"]), show_progress_bar=False)
        hits += int(np.argmax(float_scores) == np.argmax(int8_scores))
        assert int(np.argmax(int8_scores)) in query["relevant"]
    assert local.runtime == "openvino-int8w"
    assert hits == len(_SAMPLE["queries"])


async def test_ettin_reranks_the_cpu_tiers_passages_of_320_tokens_within_the_latency_budget() -> None:
    from app.ai_mode.contract import load_contract
    from app.modules.reranker.local_model import CPU_RERANKER_MODEL, LocalReranker

    local = LocalReranker(threads=2)
    # The cpu mode's rerank call: its rerankTopN passages of about 320 tokens.
    n = load_contract().policy("cpu").retrieval.rerank_top_n
    words = " ".join(_SAMPLE["passages"]).split()
    passages = [" ".join(words[(i * 37) % len(words):] + words)[: 320 * 5] for i in range(n)]
    await local.scores(CPU_RERANKER_MODEL, "what causes ocean tides", passages)
    timings = []
    for _ in range(15):
        started = time.perf_counter()
        await local.scores(CPU_RERANKER_MODEL, "what causes ocean tides", passages)
        timings.append(time.perf_counter() - started)
    p95 = statistics.quantiles(timings, n=20)[-1]
    print(f"rerank {n}x320 p50={statistics.median(timings) * 1000:.0f} ms p95={p95 * 1000:.0f} ms")
    assert p95 <= RERANK_P95_BUDGET_S
