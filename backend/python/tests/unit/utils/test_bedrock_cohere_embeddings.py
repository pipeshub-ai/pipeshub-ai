"""Bedrock Cohere embeds indexed documents as ``search_document`` and queries as ``search_query``.

The fake client stands in for the Bedrock runtime: no network, no credentials.
"""

import asyncio
import io
import json
import threading
from unittest.mock import patch

import pytest
from langchain_aws import BedrockEmbeddings
from langchain_core.embeddings import Embeddings

from app.utils.aimodels import EmbeddingProvider, get_embedding_model

OVERLAP = 4  # sends that must be in flight together for any of them to finish
MODEL_CONFIG = {"isDefault": True, "configuration": {"apiKey": "k", "region": "us-east-1", "model": "any"}}


class FakeBedrockRuntime:
    """``invoke_model`` that records each body, tracks concurrent calls and answers like Cohere.

    With ``overlap`` set, a send answers only once that many sends are in flight together (a barrier, not a sleep), so a
    test that passes has proved the sends overlap. The vector of a text is ``[n, 0, 1]`` where ``n`` is the number in
    ``"doc-<n>"``."""

    def __init__(self, overlap: int | None = None) -> None:
        self.bodies: list[dict] = []
        self._active = 0
        self.peak = 0
        self._lock = threading.Lock()
        self._barrier = threading.Barrier(overlap) if overlap else None

    def invoke_model(self, body, modelId, accept, contentType) -> dict:
        payload = json.loads(body)
        with self._lock:
            self.bodies.append(payload)
            self._active += 1
            self.peak = max(self.peak, self._active)
        if self._barrier is not None:
            self._barrier.wait(timeout=10)  # BrokenBarrierError if the sends do not overlap
        with self._lock:
            self._active -= 1
        vectors = [[float(t.split("-")[1].split()[0]), 0.0, 1.0] for t in payload["texts"]]
        return {"body": io.BytesIO(json.dumps({"embeddings": vectors}).encode())}


def _model(model_id: str, client: FakeBedrockRuntime) -> Embeddings:
    with patch("app.utils.aimodels._create_bedrock_client", return_value=client):
        return get_embedding_model(EmbeddingProvider.AWS_BEDROCK.value, MODEL_CONFIG, model_id)


def _documents(count: int, length: int = 1500) -> list[str]:
    return [f"doc-{i} " + "x" * (length - 8) for i in range(count)]


def _vector_index(vector: list[float]) -> int:
    return int(vector[0])


async def test_documents_go_as_search_document_with_todays_concurrency() -> None:
    texts = _documents(2 * OVERLAP)

    # The library's own path overlaps its sends this way; the barrier proves it, and proves the same of ours.
    today = FakeBedrockRuntime(overlap=OVERLAP)
    await BedrockEmbeddings(model_id="cohere.embed-english-v3", client=today).aembed_documents(texts)

    client = FakeBedrockRuntime(overlap=OVERLAP)
    model = _model("cohere.embed-english-v3", client)
    vectors = await model.aembed_documents(texts)

    assert len(client.bodies) == 2 * OVERLAP
    assert {body["input_type"] for body in client.bodies} == {"search_document"}
    assert all(len(body["texts"]) == 1 for body in client.bodies)
    assert client.peak >= OVERLAP
    assert client.peak >= today.peak * 0.75
    assert [_vector_index(v) for v in vectors] == list(range(2 * OVERLAP))


async def test_a_query_is_still_a_search_query() -> None:
    client = FakeBedrockRuntime()
    model = _model("cohere.embed-english-v3", client)

    vector = await model.aembed_query("doc-7 what is it")

    assert [body["input_type"] for body in client.bodies] == ["search_query"]
    assert _vector_index(vector) == 7
    assert client.bodies[0]["texts"] == ["doc-7 what is it"]
    # The synchronous query path is the library's, unchanged.
    model.embed_query("doc-8 again")
    assert client.bodies[-1]["input_type"] == "search_query"


async def test_other_models_and_long_texts_keep_todays_path() -> None:
    # A model of another provider is the library's own class path: no Cohere body.
    titan_bodies: list[dict] = []

    class TitanRuntime:
        def invoke_model(self, body, modelId, accept, contentType) -> dict:
            titan_bodies.append(json.loads(body))
            return {"body": io.BytesIO(json.dumps({"embedding": [1.0, 0.0]}).encode())}

    with patch("app.utils.aimodels._create_bedrock_client", return_value=TitanRuntime()):
        titan = get_embedding_model(EmbeddingProvider.AWS_BEDROCK.value, MODEL_CONFIG, "amazon.titan-embed-text-v2:0")
    vectors = await titan.aembed_documents(["alpha", "beta"])
    assert vectors == [[1.0, 0.0], [1.0, 0.0]]
    assert all("input_type" not in body and "inputText" in body for body in titan_bodies)
    assert len(titan_bodies) == 2

    # A Cohere text over the 2048-character batch limit of the library is sent as it is today.
    client = FakeBedrockRuntime()
    long_text = "doc-3 " + "y" * 3000
    vectors = await _model("cohere.embed-english-v3", client).aembed_documents([long_text])
    assert client.bodies[0]["texts"] == [long_text]
    assert client.bodies[0]["input_type"] == "search_document"
    assert _vector_index(vectors[0]) == 3

    # Cohere Embed v4 and a region-prefixed id are documents too.
    for model_id in ("cohere.embed-v4:0", "us.cohere.embed-v4:0"):
        client = FakeBedrockRuntime()
        await _model(model_id, client).aembed_documents(["doc-1 a", "doc-2 b"])
        assert {b["input_type"] for b in client.bodies} == {"search_document"}


async def test_the_library_version_is_the_one_the_fix_was_checked_against() -> None:
    import importlib.metadata

    assert importlib.metadata.version("langchain-aws") == "1.1.0", (
        "re-check that BedrockEmbeddings._embedding_func and _normalize_vector still exist and behave as used in "
        "app.utils.aimodels._bedrock_embeddings_class"
    )


@pytest.mark.parametrize("normalize", [False, True])
async def test_normalised_vectors_stay_normalised(normalize: bool) -> None:
    client = FakeBedrockRuntime()
    with patch("app.utils.aimodels._create_bedrock_client", return_value=client):
        model = get_embedding_model(EmbeddingProvider.AWS_BEDROCK.value, MODEL_CONFIG, "cohere.embed-english-v3")
    inner = getattr(model, "_inner", model)
    inner.normalize = normalize
    vectors = await model.aembed_documents(["doc-3 text"])
    expected = 3.0 if not normalize else 3.0 / (3.0**2 + 1.0) ** 0.5
    assert vectors[0][0] == pytest.approx(expected)
    assert asyncio.iscoroutinefunction(model.aembed_documents)


class _Throttled(Exception):
    pass


async def test_every_send_finishes_before_the_first_error_is_raised() -> None:
    finished: list[str] = []
    failed = threading.Event()
    release = threading.Event()

    class FailingFirstRuntime(FakeBedrockRuntime):
        def invoke_model(self, body, modelId, accept, contentType) -> dict:
            text = json.loads(body)["texts"][0]
            if text.startswith("doc-1 "):
                failed.set()
                raise _Throttled("429")
            assert release.wait(10)  # held until the test has given the loop time to raise the failure, if it would
            try:
                return super().invoke_model(body, modelId, accept, contentType)
            finally:
                finished.append(text)

    from concurrent.futures import ThreadPoolExecutor

    async def release_after_the_failure_could_have_surfaced() -> None:
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as watcher_pool:
            await loop.run_in_executor(watcher_pool, failed.wait, 10)
        for _ in range(200):  # loop turns, not time: the failure has every chance to reach the caller first
            await asyncio.sleep(0)
        release.set()

    client = FailingFirstRuntime()
    model = _model("cohere.embed-english-v3", client)
    small_pool = ThreadPoolExecutor(max_workers=2)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(small_pool)
    watcher = asyncio.ensure_future(release_after_the_failure_could_have_surfaced())
    try:
        with pytest.raises(_Throttled):
            await model.aembed_documents(_documents(20))
        # The error surfaced only after the other 19 sends were done.
        assert len(finished) == 19
    finally:
        release.set()
        await watcher
        small_pool.shutdown(wait=True)
