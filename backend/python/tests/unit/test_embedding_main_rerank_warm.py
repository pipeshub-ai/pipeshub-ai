"""The reranker is loaded and warmed before the embedding server listens, so the first chat after a start is reranked;
a model that fails to load leaves the reranker unavailable, never the server down; and a call that still finds the
model loading is answered at once, so the caller's rerank time is never spent on a load."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai_mode.prefetch import missing_model_message
from app.config.configuration_service import ConfigurationService
from app.embedding_main import app, lifespan
from app.modules.reranker.http_reranker import HttpReranker
from app.modules.reranker.interface import RerankerError, RerankerLoading
from app.modules.reranker.local_model import CPU_RERANKER_MODEL, LocalReranker
from app.modules.reranker.wire_formats import CohereWireFormat
from app.modules.retrieval.context.evidence import (
    RERANK_TIMEOUT_S,
    rerank_time_budget_s,
)
from tests.support.eventually import until
from app.utils.embedding_server_client import embedding_server_auth_headers

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

# A load slower than any rerank budget: a first call that paid for it would always time out.
SLOW_LOAD_S = 1.0
DOCUMENTS = ["the moon pulls the sea", "a recipe for bread", "tides follow the moon"]


def _model() -> MagicMock:
    model = MagicMock()
    model.predict.side_effect = lambda pairs, **_: [float(len(document)) for _, document in pairs]
    return model


def _slow_loader(model: MagicMock, loads: list[str]):  # noqa: ANN202
    def loader(name: str) -> MagicMock:
        loads.append(name)
        time.sleep(SLOW_LOAD_S)
        return model

    return loader


@contextmanager
def _server(reranker: LocalReranker) -> Iterator[None]:
    """The embedding server's start-up with the given reranker, no embedding warm-up and no settings store."""
    with (
        patch("app.embedding_main._local_model_in_use", new_callable=AsyncMock, return_value=False),
        patch("app.embedding_main.ConfigurationService", return_value=MagicMock(spec=ConfigurationService)),
        patch("app.embedding_main.local_reranker", reranker),
    ):
        yield


@asynccontextmanager
async def _listening() -> AsyncIterator[None]:
    """Uvicorn runs the lifespan's start-up to the end before it binds the port: the body is "listening"."""
    async with lifespan(app):
        yield


def _client() -> HttpReranker:
    def factory(url: str, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), headers=embedding_server_auth_headers(), timeout=timeout)

    return HttpReranker(
        url="http://embedding/v1/rerank", model=CPU_RERANKER_MODEL, wire_format=CohereWireFormat(),
        timeout_seconds=10, allowed=AsyncMock(), client_factory=factory,
    )


class TestWarmBeforeReady:
    async def test_the_server_does_not_listen_until_the_reranker_is_loaded_and_warm(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        entered, release = threading.Event(), threading.Event()
        model = _model()

        def loader(name: str) -> MagicMock:
            entered.set()
            assert release.wait(10)
            return model

        reranker = LocalReranker(threads=1, loader=loader)
        listening, stop = asyncio.Event(), asyncio.Event()

        async def serve() -> None:
            async with _listening():
                listening.set()
                await stop.wait()

        with _server(reranker):
            server = asyncio.create_task(serve())
            assert await until(entered.is_set)
            assert not listening.is_set(), "the server listened while the reranker was still loading"
            assert reranker.state(CPU_RERANKER_MODEL) == "loading"
            release.set()
            await asyncio.wait_for(listening.wait(), 5)
            assert reranker.state(CPU_RERANKER_MODEL) == "ready"
            # Warm: one tiny scoring call ran before the server listened.
            model.predict.assert_called_once()
            assert len(model.predict.call_args.args[0]) == 1
            stop.set()
            await server

    @pytest.mark.parametrize("floor", ["", "cloud", "gpu_small"])
    def test_a_mode_without_the_local_reranker_does_not_load_it_at_start(self, monkeypatch, floor) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", floor)
        loader = MagicMock()
        with _server(LocalReranker(threads=1, loader=loader)), TestClient(app, headers=embedding_server_auth_headers()) as client:
            assert client.get("/health").json()["reranker"]["state"] == "not_loaded"
        loader.assert_not_called()

    def test_a_reranker_that_fails_to_load_leaves_the_server_up_and_the_reranker_unavailable(
        self, monkeypatch, caplog,
    ) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        loader = MagicMock(side_effect=RuntimeError(missing_model_message(CPU_RERANKER_MODEL)))
        with _server(LocalReranker(threads=1, loader=loader)), TestClient(app, headers=embedding_server_auth_headers()) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["reranker"] == {"model": CPU_RERANKER_MODEL, "state": "unavailable"}
            # As before the warm-up: a call tries the load again and fails without the documents in the answer.
            response = client.post("/v1/rerank", json={"model": CPU_RERANKER_MODEL, "query": "q", "documents": ["secret"]})
            assert response.status_code == 500
            assert "secret" not in response.text
        assert loader.call_count == 2
        assert "reranker.warmup_failed" in caplog.text

    async def test_the_first_rerank_after_start_scores_within_its_budget(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        loads: list[str] = []
        reranker = LocalReranker(threads=1, loader=_slow_loader(_model(), loads))
        budget = rerank_time_budget_s(len(DOCUMENTS), ceiling_s=RERANK_TIMEOUT_S)
        assert budget < SLOW_LOAD_S
        with _server(reranker):
            async with _listening():
                hits = await asyncio.wait_for(_client().rerank("tides", DOCUMENTS), timeout=budget)
        assert [hit.index for hit in hits] == [0, 2, 1]  # longest first, as the fake scores
        assert loads == [CPU_RERANKER_MODEL]


class TestACallWhileTheModelLoads:
    async def test_is_answered_at_once_as_loading_and_the_model_loads_once_in_the_background(self, monkeypatch) -> None:
        # The install's floor has no local reranker, so nothing loads at start (an org that chose it in settings).
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cloud")
        loads: list[str] = []
        release = threading.Event()

        def held_loader(name: str) -> MagicMock:
            loads.append(name)
            release.wait(30)
            return _model()

        reranker = LocalReranker(threads=1, loader=held_loader)
        with _server(reranker):
            async with _listening():
                try:
                    for _ in range(3):
                        with pytest.raises(RerankerLoading):
                            await _client().rerank("tides", DOCUMENTS)
                        # Answered while the load is still held: the call never waited for it.
                        assert not release.is_set()
                finally:
                    release.set()
                assert await until(lambda: reranker.state(CPU_RERANKER_MODEL) == "ready")
                hits = await _client().rerank("tides", DOCUMENTS)
        assert [hit.index for hit in hits] == [0, 2, 1]  # longest first, as the fake scores
        assert loads == [CPU_RERANKER_MODEL]

    async def test_any_other_503_is_a_plain_failure_not_loading(self) -> None:
        def factory(url: str, timeout: float) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503)))

        client = HttpReranker(
            url="http://embedding/v1/rerank", model=CPU_RERANKER_MODEL, wire_format=CohereWireFormat(),
            timeout_seconds=10, allowed=AsyncMock(), client_factory=factory,
        )
        with pytest.raises(RerankerError) as raised:
            await client.rerank("q", ["a"])
        assert not isinstance(raised.value, RerankerLoading)
