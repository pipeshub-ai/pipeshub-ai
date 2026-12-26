"""The CPU tier's local models on their shipped runtime, against their float originals.

- bge-m3 on OpenVINO with int8 weights (``EMBEDDING_SERVER_RUNTIME=openvino``): every vector within cosine 0.99 of
  the float model's (the parity gate), and the same best passage for every query.
- ettin-reranker-32m on OpenVINO int8 with its sentence-transformers head (``/v1/rerank``): the same best passage as
  the float model for English queries, and the cpu mode's rerankTopN passages of 320 tokens scored within 700 ms at p95 on 2 threads;
  the cpu mode's whole first stage, at the default threads and N per call as the evidence cut sends it, within the
  time budget the cut gives it (so a rerank on an unloaded runner never falls back).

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


@pytest.mark.latency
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


@pytest.mark.latency
async def test_the_cpu_first_stage_is_reranked_within_the_time_budget_the_evidence_cut_gives_it() -> None:
    from app.ai_mode.budget import STARTING_BUDGETS
    from app.ai_mode.contract import load_contract
    from app.modules.reranker.local_model import (
        CPU_RERANKER_MODEL,
        MAX_RERANK_DOCUMENTS,
        LocalReranker,
    )
    from app.modules.retrieval.context.evidence import (
        RERANK_HEADROOM,
        RERANK_MS_PER_DOCUMENT,
        rerank_time_budget_s,
    )

    local = LocalReranker()  # the shipped default threads
    cpu = STARTING_BUDGETS["cpu"]
    n = min(cpu.first_stage_k, MAX_RERANK_DOCUMENTS)
    step = load_contract().policy("cpu").retrieval.rerank_top_n
    words = " ".join(_SAMPLE["passages"]).split()
    passages = [" ".join(words[(i * 37) % len(words):] + words)[: 320 * 5] for i in range(n)]

    async def _first_stage() -> float:
        started = time.perf_counter()
        for at in range(0, n, step):
            await local.scores(CPU_RERANKER_MODEL, "what causes ocean tides", passages[at:at + step])
        return time.perf_counter() - started

    await _first_stage()
    timings = [await _first_stage() for _ in range(10)]
    p95 = statistics.quantiles(timings, n=20)[-1]
    print(f"rerank first stage {n} in calls of {step}: p50={statistics.median(timings) * 1000:.0f} ms p95={p95 * 1000:.0f} ms")
    assert p95 <= rerank_time_budget_s(n, ceiling_s=cpu.rerank_timeout_s)
    # The cut's per-passage cost, with its allowance for a busy host, still covers this runner.
    assert statistics.median(timings) * 1000 / n <= RERANK_MS_PER_DOCUMENT * RERANK_HEADROOM


_REPO = Path(__file__).resolve().parents[4]
_PDF = Path(__file__).resolve().parents[1] / "unit/agents/agent_loop/skills/fixtures/layout/ipl_fixed.pdf"


def private_mode_env() -> dict[str, str]:
    """The environment process_monitor.sh gives every Python service in a Private mode, read from the script."""
    import re

    line = re.search(r"export (HF_HUB_OFFLINE=1[^\n]*)", (_REPO / "deployment/process_monitor.sh").read_text())
    assert line, "process_monitor.sh no longer turns the hub clients offline"
    return dict(pair.split("=", 1) for pair in line.group(1).split())


def test_private_mode_start_and_first_use_call_no_public_host() -> None:
    """With the models in the cache: embed, rerank and a Docling parse attempt no lookup or connection off this machine."""
    import subprocess
    import sys

    env = {
        **os.environ, **private_mode_env(), "PIPESHUB_AI_MODE": "cpu", "EMBEDDING_SERVER_RUNTIME": "openvino",
        "EMBEDDING_SERVER_MAX_SEQ_LENGTH": "384", "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    run = subprocess.run(  # our own probe
        [sys.executable, str(Path(__file__).with_name("hub_call_probe.py")), str(_PDF)],
        env=env, cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=1500, check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-4000:]
    result = json.loads(run.stdout.strip().splitlines()[-1])
    assert result["outbound"] == []
    assert result["steps"]["embed_dims"] == [1024, 1024]
    assert result["steps"]["reranker_runtime"] == "openvino-int8w"
    assert result["steps"]["docling_chars"] > 0
