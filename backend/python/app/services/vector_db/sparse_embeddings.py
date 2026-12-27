"""Unified sparse embedding adapter.

Wraps fastembed ``SparseTextEmbedding`` with a consistent API used by all
three code paths (VectorStore, RetrievalService, IndexingPipeline).

Why a separate module
---------------------
The old code copy-pasted three almost-identical lazy-init blocks across
vectorstore.py, retrieval_service.py and indexing/run.py, each calling
different methods on the underlying model.  This module normalises the
surface to two typed async methods so every call site looks the same.

Thread safety
-------------
``_ensure_initialized`` uses an ``asyncio.Lock`` so concurrent callers in the
same event loop initialise the model exactly once.  Model construction is
off-loaded to ``asyncio.to_thread`` so the (30–60 s cold-start) load never
blocks the event loop.
"""
from __future__ import annotations

import asyncio
import unicodedata
from typing import TYPE_CHECKING, List, Optional

from app.services.vector_db.models import SparseVector, to_generic_sparse_vector
from app.utils.env_utils import hf_hub_offline
from app.utils.logger import create_logger
from app.utils.threaded import to_thread_in

if TYPE_CHECKING:
    from concurrent.futures import ThreadPoolExecutor

logger = create_logger("sparse_embeddings")

_MODEL_NAME = "Qdrant/bm25"


def bm25_form(text: str) -> str:
    """``text`` as BM25 sees it. In a Private mode it is NFC: BM25 compares tokens as code points, so one word in two
    Unicode forms (a precomposed Devanagari nukta letter such as U+095B against ज + nukta, a precomposed accent against
    a combining one) would be two tokens. Cloud keeps the vectors its indexes were built with (a re-index question).
    """
    from app.ai_mode.prefetch import private_mode

    return unicodedata.normalize("NFC", text) if private_mode() else text


class SparseEmbedder:
    """Thread-safe, lazy-initialised BM25 sparse embedder.

    Uses ``fastembed.SparseTextEmbedding`` as the sole backend.

    Usage::

        embedder = SparseEmbedder()
        query_vec   = await embedder.embed_query("what is AI?")
        doc_vecs    = await embedder.embed_documents(["text 1", "text 2"])
    """

    def __init__(self, model_name: str = _MODEL_NAME) -> None:
        self._model_name = model_name
        self._model: Optional[object] = None
        self._lock: Optional[asyncio.Lock] = None

    # ------------------------------------------------------------------
    # Internal initialisation
    # ------------------------------------------------------------------

    def _get_lock(self) -> asyncio.Lock:
        """Return (creating if needed) the per-instance lock.

        The lock cannot be created in ``__init__`` when the instance is
        constructed outside a running event loop.
        """
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _build_model(self):
        """Synchronous model construction — runs inside a thread pool.

        huggingface_hub otherwise probes the network even when Qdrant/bm25 is
        already cached, which can hang indexing forever on a blocked network.
        Try a cache-only load first; download only if the model is missing
        and HF_HUB_OFFLINE is not set.
        """
        from fastembed import SparseTextEmbedding  # type: ignore

        # fastembed passes local_files_only through to Bm25 since 0.7. Toggling
        # HF_HUB_OFFLINE here would not work: huggingface_hub reads it once, at import.
        try:
            return SparseTextEmbedding(model_name=self._model_name, local_files_only=True)
        except Exception:
            if hf_hub_offline():
                raise
            logger.info(
                "Sparse model '%s' not in local cache; downloading from Hub",
                self._model_name,
            )
            return SparseTextEmbedding(model_name=self._model_name)

    async def _ensure_initialized(self) -> object:
        """Ensure the model is loaded; return it."""
        if self._model is not None:
            return self._model
        async with self._get_lock():
            if self._model is None:
                self._model = await asyncio.to_thread(self._build_model)
                logger.info(
                    f"Sparse embedder initialised: model='{self._model_name}', "
                    "backend=fastembed.SparseTextEmbedding"
                )
        return self._model

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def embed_query(self, text: str) -> SparseVector:
        """Embed a single query text and return a generic ``SparseVector``.

        Uses ``query_embed`` for query-optimised BM25 scoring.
        """
        model = await self._ensure_initialized()
        text = bm25_form(text)
        raw = await asyncio.to_thread(
            lambda: next(iter(model.query_embed(text)))  # type: ignore[attr-defined]
        )
        return to_generic_sparse_vector(raw)

    async def embed_documents(self, texts: List[str], *, executor: ThreadPoolExecutor | None = None) -> List[SparseVector]:
        """Embed a list of texts and return generic ``SparseVector`` instances.

        Uses ``embed`` (batched passage embedding). BM25 is pure-Python work that holds the GIL, so a
        caller with many batches in flight passes a small thread ``executor`` (None: the loop's default one).
        A process pool is not supported: the model lives in this process and the call is not picklable.
        """
        if not texts:
            return []
        model = await self._ensure_initialized()
        texts = [bm25_form(t) for t in texts]
        raw_list = await to_thread_in(
            executor, lambda: list(model.embed(texts))  # type: ignore[attr-defined]
        )
        return [to_generic_sparse_vector(r) for r in raw_list]


# ---------------------------------------------------------------------------
# Module-level singleton — shared by VectorStore, RetrievalService and
# IndexingPipeline so the model is loaded only once per process.
# ---------------------------------------------------------------------------

_default_embedder: Optional[SparseEmbedder] = None
_default_embedder_lock: Optional[asyncio.Lock] = None


async def get_default_sparse_embedder() -> SparseEmbedder:
    """Return the process-wide ``SparseEmbedder`` singleton, creating it once."""
    global _default_embedder, _default_embedder_lock
    if _default_embedder is not None:
        return _default_embedder
    if _default_embedder_lock is None:
        _default_embedder_lock = asyncio.Lock()
    async with _default_embedder_lock:
        if _default_embedder is None:
            _default_embedder = SparseEmbedder()
    return _default_embedder
