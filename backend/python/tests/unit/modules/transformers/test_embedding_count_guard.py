"""A provider that answers a batch with fewer vectors than texts must not shift or drop vectors.

Some OpenAI-compatible servers skip inputs they cannot embed (empty text, for one). Pairing the answer with the
documents as it comes back would put every vector after the gap on the wrong chunk, and the record would still
complete. The batch is re-asked one text at a time instead, with the controls of a batch request.
"""

from __future__ import annotations

import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import numpy as np
import openai
import pytest
from langchain_core.documents import Document

import app.modules.transformers.vectorstore as vectorstore_module
from app.exceptions.indexing_exceptions import EmbeddingError
from app.services.llm_gateway.embedding_gateway import (
    EmbeddingGateway,
    EmbeddingRateLimited,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.spend_guard.retry_policy import RetryBudget
from tests.support.vectorstore_world import make_vectorstore
from tests.support.write_batch import write_batch

pytestmark = pytest.mark.usefixtures("bound_org")


def _vector(text: str) -> list[float]:
    return [float(len(text)), float(sum(map(ord, text)) % 997)]


class Provider:
    """Embeds each text to a vector that names it. In a batch it skips the inputs in ``skip`` (an empty one is always
    skipped when ``skips_empty``); alone it answers ``[]`` for the texts in ``refuses``."""

    def __init__(
        self, *, skip: tuple[int, ...] = (), skips_empty: bool = False, refuses: tuple[str, ...] = (),
    ) -> None:
        self.skip = skip
        self.skips_empty = skips_empty
        self.refuses = refuses
        self.calls: list[list[str]] = []

    async def aembed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:  # noqa: ANN401
        self.calls.append(list(texts))
        if len(texts) == 1:
            return [] if texts[0] in self.refuses else [_vector(texts[0])]
        return [
            _vector(t) for i, t in enumerate(texts)
            if i not in self.skip and not (self.skips_empty and not t) and t not in self.refuses
        ]


def _meta(i: int) -> dict[str, object]:
    return {"virtualRecordId": "vr-1", "blockId": f"b-{i}", "isBlock": True, "isBlockGroup": False}


def _store(provider: Any, *, gateway: EmbeddingGateway | None = None) -> Any:  # noqa: ANN401
    vs = make_vectorstore()
    vs.embedding_provider = "openAI"
    vs.dense_embeddings = provider
    vs.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    vs._compute_sparse_embeddings = AsyncMock(side_effect=lambda texts: [None] * len(texts))
    vs._is_local_cpu_embedding = lambda: False
    vs._gateway = gateway or EmbeddingGateway(retry_budget=RetryBudget())
    return vs


@contextlib.contextmanager
def _gateway_of(vs: Any) -> Any:  # noqa: ANN401
    with patch.object(vectorstore_module, "get_embedding_gateway", return_value=vs._gateway), patch.object(
        vectorstore_module.asyncio, "sleep", AsyncMock()
    ):
        yield


def _f32(vector: Any) -> list[float]:  # noqa: ANN401
    """The values the store gets: the writer sends float32 rows where the provider's lists were."""
    return np.asarray(vector, dtype=np.float32).tolist()


def _docs(*texts: str) -> list[Document]:
    return [Document(page_content=t, metadata=_meta(i)) for i, t in enumerate(texts)]


def _points(vs: Any) -> list[Any]:  # noqa: ANN401
    """Every point written, in order, over all of the writer's flushes."""
    return [p for call in vs.vector_db_service.upsert_points.await_args_list for p in call.kwargs["points"]]


async def test_a_dropped_vector_is_recovered_text_by_text() -> None:
    provider = Provider(skip=(2,))
    vs = _store(provider)
    docs = _docs("t0", "t11", "t222", "t3333", "t44444")
    with _gateway_of(vs):
        await write_batch(vs, docs, "r1", "records")
    points = _points(vs)
    assert len(points) == 5
    assert [_f32(p.dense_vector) for p in points] == [_f32(v) for v in [_vector(d.page_content) for d in docs]]


async def test_the_text_the_provider_cannot_embed_is_named() -> None:
    # (i) an empty text is never sent, and the rest stay aligned
    provider = Provider(skips_empty=True)
    vs = _store(provider)
    docs = _docs("a", "bb", "", "dddd", "eeeee")
    with _gateway_of(vs):
        await write_batch(vs, docs, "r1", "records")
    points = _points(vs)
    assert [_f32(p.dense_vector) for p in points] == [_f32(v) for v in [_vector(t) for t in ("a", "bb", "dddd", "eeeee")]]
    assert all("" not in call for call in provider.calls)
    assert len(provider.calls) == 1  # nothing was left over to recover

    # whitespace-only counts as empty
    provider = Provider()
    vs = _store(provider)
    with _gateway_of(vs):
        await write_batch(vs, _docs("a", "  \n", "c"), "r1", "records")
    assert len(_points(vs)) == 2

    # (ii) a text that answers nothing when sent alone is named by position, never by content
    provider = Provider(refuses=("secret-chunk",))
    vs = _store(provider)
    with _gateway_of(vs), pytest.raises(EmbeddingError) as raised:
        await write_batch(vs, _docs("a", "secret-chunk", "c"), "r1", "records")
    assert "text 1 of 3" in str(raised.value) and "secret-chunk" not in str(raised.value)
    vs.vector_db_service.upsert_points.assert_not_awaited()

    # (iii) a sparse count that is off is our own bug: raised before any paid dense request (sparse vectors come first)
    provider = Provider()
    vs = _store(provider)
    vs._compute_sparse_embeddings = AsyncMock(return_value=[None])
    with _gateway_of(vs), pytest.raises(EmbeddingError):
        await write_batch(vs, _docs("a", "b"), "r1", "records")
    assert provider.calls == []
    vs.vector_db_service.upsert_points.assert_not_awaited()


class _Server:
    """A bundled-server client: it names its weights on every answer and has a bulk gate."""

    def __init__(self, provider: Provider, precisions: list[tuple[str, bool]]) -> None:
        self.provider = provider
        self.precisions = list(precisions)
        self.slots = 0
        self.slot_args: list[dict[str, Any]] = []

    def bulk_gate(self) -> Any:  # noqa: ANN401
        server = self

        class Gate:
            @contextlib.asynccontextmanager
            async def slot(self, progress: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                server.slots += 1
                server.slot_args.append(kwargs)
                yield

        return Gate()

    async def aembed_documents_witnessed(self, texts: list[str], **_: Any) -> tuple[Any, str, bool]:  # noqa: ANN401
        vectors = await self.provider.aembed_documents(texts)
        precision, fallback = self.precisions.pop(0)
        return vectors, precision, fallback


def _server_store(server: _Server) -> Any:  # noqa: ANN401
    vs = _store(server.provider)
    vs.dense_embeddings = server
    return vs


async def test_the_witness_of_a_recovered_batch_is_one_agreed_entry_or_an_error() -> None:
    texts = ["a", "bb", "ccc"]
    with patch.object(vectorstore_module, "EmbeddingServerEmbeddings", _Server):
        # (v) every call agrees: the batch's own entry is the only one
        server = _Server(Provider(skip=(1,)), [("fp32", False)] * 4)
        vs = _server_store(server)
        witnessed: list[tuple[str, bool]] = []
        with _gateway_of(vs):
            vectors = await vs._embed_documents_with_retry(texts, "r1", witnessed)
            recovered = await vs._recover_dense_count(texts, vectors, "r1", witnessed, batch=vs._capture_batch_embedding())
        assert recovered == [_vector(t) for t in texts]
        assert witnessed == [("fp32", False)]

        # (iv) one single call answers with other weights
        server = _Server(Provider(skip=(1,)), [("fp32", False), ("fp32", False), ("int8", False), ("fp32", False)])
        vs = _server_store(server)
        witnessed = []
        with _gateway_of(vs):
            vectors = await vs._embed_documents_with_retry(texts, "r1", witnessed)
            with pytest.raises(EmbeddingError, match="precision changed during recovery"):
                await vs._recover_dense_count(texts, vectors, "r1", witnessed, batch=vs._capture_batch_embedding())


async def test_an_unembeddable_chunk_is_retried_within_attempts() -> None:
    error = EmbeddingError("The embedding provider returned 0 vectors for text 1 of 3, expected 1")
    assert MessageErrorClassifier.classify_by_exception(error) == MessageErrorType.TRANSIENT


async def test_a_count_mismatch_costs_at_most_one_request_per_text() -> None:
    texts = [f"chunk-{i}" for i in range(50)]
    provider = Provider(skip=(7,))
    vs = _store(provider)
    with _gateway_of(vs):
        await write_batch(vs, _docs(*texts), "r1", "records")
    assert len(provider.calls) <= 1 + 50
    assert [_f32(p.dense_vector) for p in _points(vs)] == [_f32(_vector(t)) for t in texts]

    provider = Provider()
    vs = _store(provider)
    with _gateway_of(vs):
        await write_batch(vs, _docs(*texts), "r1", "records")
    assert len(provider.calls) == 1


def _rate_limit(retry_after: str) -> openai.RateLimitError:
    response = httpx.Response(
        429, headers={"Retry-After": retry_after}, request=httpx.Request("POST", "http://x/v1/embeddings"),
    )
    return openai.RateLimitError("limited", response=response, body=None)


async def test_recovery_calls_keep_every_batch_control() -> None:
    texts = ["a", "bb", "ccc"]
    spy_calls: list[dict[str, Any]] = []
    with patch.object(vectorstore_module, "EmbeddingServerEmbeddings", _Server):
        server = _Server(Provider(skip=(1,)), [("fp32", False)] * 4)
        vs = _server_store(server)
        real = vs._embed_once

        async def spy(texts_: list[str], **kwargs: Any) -> Any:  # noqa: ANN401
            spy_calls.append(kwargs)
            return await real(texts_, **kwargs)

        progress = MagicMock()
        with _gateway_of(vs), patch.object(vs, "_embed_once", spy), patch.object(
            vectorstore_module, "current_progress", return_value=progress
        ), patch.object(vectorstore_module.wire, "open_scope", wraps=vectorstore_module.wire.open_scope) as scope:
            witnessed: list[tuple[str, bool]] = []
            vectors = await vs._embed_documents_with_retry(texts, "r1", witnessed)
            await vs._recover_dense_count(texts, vectors, "r1", witnessed, batch=vs._capture_batch_embedding())
    assert len(spy_calls) == 1 + 3  # the batch, then one call per text, all through the shared function
    assert server.slots == 4  # every call took a bulk gate slot
    assert all(kw["attempt_timeout"] == vectorstore_module._REMOTE_EMBEDDING_BATCH_TIMEOUT_S for kw in server.slot_args)
    assert all(kw["gate"] is not None and kw["gateway"] is vs._gateway for kw in spy_calls)
    assert progress.call_start.call_count == progress.call_end.call_count == 4
    assert scope.call_count == 4  # the wire scope is opened for each

    # a hung single call is bounded by the same attempt timeout
    class Hangs(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                import asyncio

                await asyncio.sleep(3600)
            return await super().aembed_documents(texts, **kw)

    vs = _store(Hangs(skip=(1,)))
    real_sleep = vectorstore_module.asyncio.sleep
    with patch.object(vectorstore_module, "get_embedding_gateway", return_value=vs._gateway), patch.object(
        vectorstore_module, "_REMOTE_EMBEDDING_BATCH_TIMEOUT_S", 0.05
    ):
        vectors = await vs._embed_documents_with_retry(texts, "r1")
        assert real_sleep is vectorstore_module.asyncio.sleep
        with pytest.raises(EmbeddingError):
            await vs._recover_dense_count(texts, vectors, "r1", [], batch=vs._capture_batch_embedding())

    # a failed single call goes once through the gateway's decision, and a rate limit is handed back as the batch path does
    class Limited(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                raise _rate_limit("300")
            return await super().aembed_documents(texts, **kw)

    provider = Limited(skip=(1,))
    vs = _store(provider)
    gateway = vs._gateway
    with _gateway_of(vs), patch.object(gateway, "decide", wraps=gateway.decide) as decide, patch.object(
        gateway, "hand_back_throttle", wraps=gateway.hand_back_throttle
    ) as limited, patch.object(vectorstore_module.wire, "charge_failed_sends") as charged:
        vectors = await vs._embed_documents_with_retry(texts, "r1")
        with pytest.raises(EmbeddingRateLimited):
            await vs._recover_dense_count(texts, vectors, "r1", [], batch=vs._capture_batch_embedding())
    assert decide.call_count == 0  # nothing is retried, so no retry-budget token is spent
    assert limited.call_count == 1
    assert charged.called  # the failed send is charged
    assert len(provider.calls) == 1  # and nothing after it was sent

    # a plain failure of a single call is an EmbeddingError
    class Broken(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                raise ValueError("boom")
            return await super().aembed_documents(texts, **kw)

    vs = _store(Broken(skip=(1,)))
    with _gateway_of(vs):
        vectors = await vs._embed_documents_with_retry(texts, "r1")
        with pytest.raises(EmbeddingError):
            await vs._recover_dense_count(texts, vectors, "r1", [], batch=vs._capture_batch_embedding())


async def test_a_short_retry_after_in_recovery_is_still_handed_back() -> None:
    # Kills: handing back only when the gateway refuses a retry (a 1 s wait is "retry allowed", so it raised a plain
    # error without the marker and spent a budget token for a retry recovery never makes).
    class Limited(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                raise _rate_limit("1")
            return await super().aembed_documents(texts, **kw)

    vs = _store(Limited(skip=(1,)))
    budget = vs._gateway._retry_budget
    tokens_before = budget.tokens
    with _gateway_of(vs), pytest.raises(EmbeddingRateLimited) as raised:
        await write_batch(vs, _docs("a", "bb", "ccc"), "r1", "records")
    assert raised.value.retry_after == 1.0
    assert budget.tokens == tokens_before  # no retry-budget token is spent for a retry that is not made


async def test_recovery_errors_hide_the_provider_text_from_logs() -> None:
    # Kills: a recovery error that logs the provider's message, which can echo the chunk, through its cause chain.
    class Echo(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                raise ValueError(f"cannot embed {texts[0]}")
            return await super().aembed_documents(texts, **kw)

    vs = _store(Echo(skip=(1,)))
    with _gateway_of(vs), pytest.raises(EmbeddingError) as raised:
        await write_batch(vs, _docs("a", "bb", "ccc"), "r1", "records")
    assert getattr(raised.value, "log_hide_text", False) is True

    class Throttled(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) == 1:
                raise _rate_limit("300")
            return await super().aembed_documents(texts, **kw)

    vs = _store(Throttled(skip=(1,)))
    with _gateway_of(vs), pytest.raises(EmbeddingRateLimited) as raised:
        await write_batch(vs, _docs("a", "bb", "ccc"), "r1", "records")
    assert getattr(raised.value, "log_hide_text", False) is True


async def test_recovery_uses_the_embedder_the_batch_used() -> None:
    # Kills: recovery re-reading the shared field, so a configuration change during the batch mixes two models.
    class Swapped(Provider):
        def __init__(self, store_ref: list[Any], **kw: Any) -> None:  # noqa: ANN401
            super().__init__(**kw)
            self.store_ref = store_ref

        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) > 1:
                self.store_ref[0].dense_embeddings = Provider()  # a new model is published while this batch runs
            return await super().aembed_documents(texts, **kw)

    ref: list[Any] = []
    old = Swapped(ref, skip=(1,))
    vs = _store(old)
    ref.append(vs)
    new_model = Provider()
    with _gateway_of(vs):
        await write_batch(vs, _docs("a", "bb", "ccc"), "r1", "records")
    assert [len(c) for c in old.calls] == [3, 1, 1, 1]  # the batch, then its three singles, all on the old model
    assert new_model.calls == []


def test_hand_back_throttle_reads_the_failure_and_spends_nothing() -> None:
    # Contract of EmbeddingGateway.hand_back_throttle: a throttle that says how long to wait is handed back as
    # EmbeddingRateLimited with that wait; any other failure, or a throttle with no wait, is None; no budget is spent.
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    tokens = gateway._retry_budget.tokens
    handed = gateway.hand_back_throttle(_rate_limit("7"))
    assert isinstance(handed, EmbeddingRateLimited) and handed.retry_after == 7.0
    assert gateway.hand_back_throttle(_rate_limit("0")) is None
    assert gateway.hand_back_throttle(ValueError("boom")) is None
    assert gateway._retry_budget.tokens == tokens


async def test_recovery_keeps_the_batch_settings_when_the_store_is_reconfigured() -> None:
    # Kills: recovery recomputing the timeout, gateway and service name from the store's current fields, so a switch
    # to the local provider mid-batch drops the gateway (no hand-back of a 429) and reports the new service name.
    ref: list[Any] = []

    class Switching(Provider):
        async def aembed_documents(self, texts: list[str], **kw: Any) -> list[list[float]]:  # noqa: ANN401
            if len(texts) > 1:
                ref[0]._is_local_cpu_embedding = lambda: True
                ref[0].embedding_provider = "sentenceTransformers"
                return await super().aembed_documents(texts, **kw)
            raise _rate_limit("300")

    vs = _store(Switching(skip=(1,)))
    ref.append(vs)
    seen: list[dict[str, Any]] = []
    real = vs._embed_once

    async def spy(texts: list[str], **kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(kwargs)
        return await real(texts, **kwargs)

    with _gateway_of(vs), patch.object(vs, "_embed_once", spy), pytest.raises(EmbeddingRateLimited):
        await write_batch(vs, _docs("a", "bb", "ccc"), "r1", "records")
    recovery_call = seen[-1]
    assert recovery_call["gateway"] is vs._gateway
    assert recovery_call["service_name"] == "openAI"
    assert recovery_call["attempt_timeout"] == vectorstore_module._REMOTE_EMBEDDING_BATCH_TIMEOUT_S
