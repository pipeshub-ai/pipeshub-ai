"""The cross-encoder the built-in embedding server runs for ``/v1/rerank``.

One small English model, sized for a CPU: its transformer runs on OpenVINO with int8 weights (the file the model's
repository ships), and its scoring head stays the sentence-transformers modules, so the scores are the model's own.
Without OpenVINO it runs on torch, slower but with the same scores.
"""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from app.ai_mode.prefetch import PREFETCH_COMMAND, missing_model_message
from app.core.org_context import spawn_detached
from app.services.resource_governor.probe import effective_cpu_count
from app.utils.env_utils import hf_hub_offline
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = create_logger("local_reranker")

# The CPU default: about 18 ms per passage of 320 tokens on 4 threads (OpenVINO int8; 35 ms on 2), +0.01-0.02 nDCG@10
# on English.
CPU_RERANKER_MODEL: Final = "cross-encoder/ettin-reranker-32m-v1"
# Pinned: a new upload of the model must not change scores, files or the code path under a running install.
CPU_RERANKER_REVISION: Final = "b33e5ceb5110773ea9cf5e00c9bedc83a8c2afdd"
_PREBUILT_INT8: Final = "openvino/openvino_model_qint8_quantized.xml"
RERANKABLE_MODELS: Final = frozenset({CPU_RERANKER_MODEL})

# Tokens of one (query, passage) pair: the passage is cut, never the query.
RERANK_MAX_TOKENS: Final = 320
# One request scores at most this many passages: each is a full forward pass.
MAX_RERANK_DOCUMENTS: Final = 64


def _positive_int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


class LocalReranker:
    """Loads the model (at start with ``warm``, else in the background on first use) and scores (query, passage)
    pairs, a bounded number of calls at a time."""

    def __init__(
        self,
        *,
        threads: int | None = None,
        max_concurrency: int | None = None,
        cache_root: Path | None = None,
        loader: Callable[[str], Any] | None = None,
    ) -> None:
        # Never more threads than the CPUs this process may use (affinity, cgroup quota).
        self._threads = min(threads or _positive_int_env("EMBEDDING_SERVER_RERANK_THREADS", 4), effective_cpu_count())
        self._slots = asyncio.Semaphore(max_concurrency or _positive_int_env("EMBEDDING_SERVER_RERANK_CONCURRENCY", 1))
        self._cache_root = cache_root
        self._loader = loader or self._load
        self._models: dict[str, Any] = {}
        self._load_lock = threading.Lock()
        self._loads: dict[str, asyncio.Future[None]] = {}
        self._failed: set[str] = set()
        self.runtime: str | None = None

    def _load(self, model_name: str) -> Any:  # noqa: ANN401
        import torch
        from huggingface_hub import hf_hub_download
        from sentence_transformers import CrossEncoder

        from app.services.openvino.encoder import OpenVinoUnavailable, attach_openvino

        kwargs: dict[str, Any] = {"device": "cpu", "revision": CPU_RERANKER_REVISION, "model_kwargs": {"dtype": torch.float32}}
        try:
            model = CrossEncoder(model_name, local_files_only=True, **kwargs)
        except Exception as exc:
            if hf_hub_offline():
                logger.error("ai_mode.model_missing", extra={"model": model_name, "fetch_command": PREFETCH_COMMAND})
                raise RuntimeError(missing_model_message(model_name)) from exc
            logger.info("reranker.download", extra={"model": model_name})
            model = CrossEncoder(model_name, **kwargs)
        model.max_length = RERANK_MAX_TOKENS
        try:
            xml = Path(hf_hub_download(model_name, _PREBUILT_INT8, revision=CPU_RERANKER_REVISION))
            hf_hub_download(model_name, _PREBUILT_INT8.removesuffix(".xml") + ".bin", revision=CPU_RERANKER_REVISION)
            attachment = attach_openvino(
                model, model_name, self._cache_root or xml.parent, threads=self._threads, prebuilt=xml,
            )
            self.runtime = attachment.runtime
        except (OpenVinoUnavailable, OSError, ValueError) as exc:
            # Slower, same scores: a reranker that runs is better than none, and nothing leaves the server either way.
            logger.warning("reranker.openvino_unavailable", extra={"model": model_name, "error_class": type(exc).__name__})
            self.runtime = "torch-fp32"
        logger.info("reranker.loaded", extra={"model": model_name, "runtime": self.runtime, "threads": self._threads})
        return model

    def _model(self, model_name: str) -> Any:  # noqa: ANN401
        with self._load_lock:
            model = self._models.get(model_name)
            if model is None:
                try:
                    model = self._models[model_name] = self._loader(model_name)
                except Exception:
                    self._failed.add(model_name)
                    raise
                self._failed.discard(model_name)
            return model

    def _load_and_warm(self, model_name: str) -> None:
        # One tiny pair: the first inference's own set-up is paid here, not by a caller's time budget.
        self._model(model_name).predict([("warm-up", "warm-up")], show_progress_bar=False)

    def state(self, model_name: str) -> str:
        """``loading``, ``ready`` (loaded and warm), ``unavailable`` (the last load failed) or ``not_loaded``."""
        if model_name in self._loads:
            return "loading"
        if model_name in self._models:
            return "ready"
        return "unavailable" if model_name in self._failed else "not_loaded"

    def start_loading(self, model_name: str) -> asyncio.Future[None]:
        """Loads and warms ``model_name`` off the event loop, once however many callers ask while it runs."""
        load = self._loads.get(model_name)
        if load is None:
            load = self._loads[model_name] = spawn_detached(
                asyncio.to_thread(self._load_and_warm, model_name), name="reranker-load",
            )

            def _settled(done: asyncio.Future[None]) -> None:
                self._loads.pop(model_name, None)
                if not done.cancelled() and done.exception() is not None:
                    logger.error(
                        "reranker.load_failed",
                        extra={"model": model_name, "error_class": type(done.exception()).__name__},
                    )

            load.add_done_callback(_settled)
        return load

    async def warm(self, model_name: str) -> None:
        """Loads ``model_name`` and runs one tiny scoring call; raises what the load raised."""
        await self.start_loading(model_name)

    async def scores(self, model_name: str, query: str, documents: list[str]) -> list[float]:
        """One score per document, in document order. Higher is more relevant; comparable within one call only."""
        if model_name not in RERANKABLE_MODELS:
            raise ValueError("model is not a reranker this server runs")

        def _predict() -> list[float]:
            model = self._model(model_name)
            raw = model.predict([(query, document) for document in documents], show_progress_bar=False)
            return [float(score) for score in raw]

        async with self._slots:
            return await asyncio.to_thread(_predict)
