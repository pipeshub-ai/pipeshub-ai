"""Standalone embedding server for local HuggingFace / SentenceTransformer models.

Exposes OpenAI-compatible ``POST /v1/embeddings`` and ``GET /v1/models`` so
indexing and query services can share a single in-process model load.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import ctypes
import functools
import gc
import hmac
import math
import os
import struct
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import app.utils.runtime_threads  # noqa: E402 - must precede all ML library imports
from app.ai_mode.contract import InvalidAiModeEnv
from app.ai_mode.prefetch import (
    PREFETCH_COMMAND,
    cache_holds,
    missing_model_message,
    pinned_revision,
)
from app.api.middlewares.body_limit import BodyLimitMiddleware
from app.api.validation_errors import input_free_422
from app.capacity.admission import parse_class, reserve_or_adopt
from app.capacity.budget_policy import EMBED_WEIGHT, QUERY_EMBED_WEIGHT, Demand, Family
from app.capacity.member_budget import AdmissionTimeout
from app.config.configuration_service import ConfigurationService
from app.config.constants.ai_models import (
    EMBEDDING_PRIORITY_QUERY,
    EMBEDDING_SERVER_PORT,
    LOCAL_EMBEDDING_PROVIDERS,
    TOKENIZE_MAX_CHARS,
    TOKENIZE_MAX_ITEMS,
    embedder_in_use,
    fallback_embedding_model,
)
from app.config.constants.service import config_node_constants
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.core.org_context import spawn_detached
from app.edition import check_runtime_settings
from app.modules.reranker.local_model import (
    CPU_RERANKER_MODEL,
    MAX_RERANK_DOCUMENTS,
    RERANKABLE_MODELS,
    LocalReranker,
)
from app.modules.reranker.wire_formats import RERANKER_STATE_HEADER
from app.plugins import load_plugins
from app.services.resource_governor.probe import (
    effective_cpu_count,
    effective_cpu_source,
)
from app.utils.embedding_precision import (
    INT8,
    QUANTIZER_VERSION,
    PrecisionDecision,
    PrecisionSelector,
    model_cache_state_path,
    openvino_runtime_requested,
    requested_runtime,
)
from app.utils.encryption.secret_key_ring import deployment_embedding_server_key
from app.utils.env_utils import bind_host, bind_port, env_positive_int, hf_hub_offline
from app.utils.error_class import error_text
from app.utils.gc_startup import freeze_startup_heap
from app.utils.logger import create_logger, install_log_redaction
from app.utils.process_hardening import mark_process_non_dumpable
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.logs import HarnessLog

# Stop at load on a store setting this edition does not run.
check_runtime_settings()

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable

    from sentence_transformers import SentenceTransformer
    from starlette.types import ASGIApp, Receive, Scope, Send
    from transformers import PreTrainedTokenizerBase

logger = create_logger("embedding_service")

DEFAULT_DEVICE = os.getenv("EMBEDDING_SERVER_DEVICE", "cpu")
# Texts of one batch are padded to its longest. A processor computes that padding like real text (a graphics card
# hides it), so on "cpu" the length-sorted texts go in small batches: less work, the same vectors.
CPU_ENCODE_BATCH = 4
DEFAULT_NORMALIZE = os.getenv("EMBEDDING_SERVER_NORMALIZE", "true").lower() in (
    "1",
    "true",
    "yes",
)
_ENV_MAX_CONCURRENT_EMBEDDINGS = (os.getenv("EMBEDDING_SERVER_MAX_CONCURRENCY") or "").strip()


# Above this many CPUs the slot count is the CPU count, as before.
_SMALL_TIER_MAX_CPUS = 8


def _omp_threads_per_encode() -> int:
    """Threads one encode uses, from OMP_NUM_THREADS; 2 unless it is a positive integer."""
    raw = (os.getenv("OMP_NUM_THREADS") or "").strip()
    return int(raw) if raw.isdecimal() and int(raw) > 0 else 2


def _openvino_threads() -> int:
    """Threads the OpenVINO embedder runs one encode on: ``EMBEDDING_SERVER_THREADS``, else as torch does. Encodes on
    the one compiled model wait for each other, so this, not the encode slots, is what spreads an encode over cores.
    Never more than the CPUs this process may use (affinity, cgroup quota): a value sized to the host oversubscribes a
    pinned or capped container."""
    raw = (os.getenv("EMBEDDING_SERVER_THREADS") or "").strip()
    wanted = int(raw) if raw.isdecimal() and int(raw) > 0 else _omp_threads_per_encode()
    return min(wanted, effective_cpu_count())


def _planned_slots() -> int | None:
    """``PIPESHUB_CAPACITY_PROFILE=auto`` only: this process's share of the plan's encode slots, else ``None``."""
    from app.capacity.runtime import current_plan

    plan = current_plan()
    if plan is None or plan.widths is None:
        return None
    return max(2, plan.widths.embed_slots // max(1, plan.widths.embed_processes))


def default_executor_threads(slots: int, reserved: int) -> int:
    """Threads for the loop's default executor: every encode slot runs at once, plus the reserved query slots
    and two for the model loads. The stdlib default is ``min(32, cpus + 4)``, which caps 74 slots at 32."""
    return slots + max(0, reserved) + 2


def configure_default_executor(loop: asyncio.AbstractEventLoop, slots: int, reserved: int) -> None:
    """Size the loop's default executor to the slots (``auto`` only); with the flag off nothing changes."""
    from app.capacity.knobs import capacity_profile

    if capacity_profile() == "auto":
        from concurrent.futures import ThreadPoolExecutor

        loop.set_default_executor(
            ThreadPoolExecutor(max_workers=default_executor_threads(slots, reserved), thread_name_prefix="embed")
        )


def _default_max_concurrent_embeddings() -> int:
    """Encode slots when not set explicitly.

    On a small container every slot is a torch encode running ``omp`` threads,
    so as many slots as CPUs would oversubscribe it several times over and
    stretch every batch (queries included). Slots are sized so the threads
    fill the CPUs once. Larger containers keep one slot per CPU.
    """
    if (planned := _planned_slots()) is not None:
        return planned
    cpus = effective_cpu_count()
    if cpus <= _SMALL_TIER_MAX_CPUS:
        return max(2, cpus // _omp_threads_per_encode())
    return max(2, cpus)


MAX_CONCURRENT_EMBEDDINGS = (
    int(_ENV_MAX_CONCURRENT_EMBEDDINGS)
    if _ENV_MAX_CONCURRENT_EMBEDDINGS
    else _default_max_concurrent_embeddings()
)
# Tokens per input for a model run on OpenVINO (the CPU runtime): shorter chunks embed 1.4-1.9x faster on a CPU.
# Unset keeps the model's own limit.
_ENV_CPU_MAX_SEQ_LENGTH = (os.getenv("EMBEDDING_SERVER_MAX_SEQ_LENGTH") or "").strip()
CPU_MAX_SEQ_LENGTH: int | None = int(_ENV_CPU_MAX_SEQ_LENGTH) if _ENV_CPU_MAX_SEQ_LENGTH else None
MAX_EMBEDDING_REQUEST_BYTES = env_positive_int("EMBEDDING_SERVER_MAX_REQUEST_BYTES", 16 * 1024 * 1024)
MAX_EMBEDDING_INPUTS = env_positive_int("EMBEDDING_SERVER_MAX_INPUTS", 2048)

if MAX_CONCURRENT_EMBEDDINGS < 1:
    raise ValueError(
        f"EMBEDDING_SERVER_MAX_CONCURRENCY must be at least 1, got {MAX_CONCURRENT_EMBEDDINGS}"
    )
# Encode slots bulk (indexing) requests may never take, kept for search
# queries so a query does not wait for an indexing batch to finish. Capped
# below the total so bulk always keeps at least one slot; 0 keeps only the
# ordering (queries ahead of queued bulk requests).
_ENV_QUERY_RESERVED_SLOTS = (os.getenv("EMBEDDING_SERVER_QUERY_RESERVED_SLOTS") or "").strip()
QUERY_RESERVED_SLOTS = int(_ENV_QUERY_RESERVED_SLOTS) if _ENV_QUERY_RESERVED_SLOTS else 1
if QUERY_RESERVED_SLOTS < 0:
    raise ValueError(
        f"EMBEDDING_SERVER_QUERY_RESERVED_SLOTS must be at least 0, got {QUERY_RESERVED_SLOTS}"
    )

# Seconds a local model may sit unused before it is dropped from memory. The
# next request loads it again (a cold load takes a few seconds for bge-large on
# a warm disk cache). 0 keeps every loaded model for the life of the process.
_ENV_MODEL_IDLE_SECONDS = (os.getenv("EMBEDDING_SERVER_MODEL_IDLE_SECONDS") or "").strip()


def default_model_idle_seconds(ai_mode: str | None) -> float:
    """An install held to a Private mode embeds every chat question here, and a CPU reload takes close to a minute,
    so its models stay loaded; otherwise idle models are dropped after 15 minutes."""
    return 0.0 if (ai_mode or "").strip() not in ("", "cloud") else 900.0


MODEL_IDLE_SECONDS = (
    float(_ENV_MODEL_IDLE_SECONDS) if _ENV_MODEL_IDLE_SECONDS
    else default_model_idle_seconds(os.getenv("PIPESHUB_AI_MODE"))
)
# Kept loaded by that default, only the model used last stays for good: any other (one the organisation moved off, or
# the fallback warmed before an embedding model was saved) is dropped after the usual 15 idle minutes.
OTHER_MODEL_IDLE_SECONDS: float | None = (
    900.0 if not _ENV_MODEL_IDLE_SECONDS and MODEL_IDLE_SECONDS == 0 else None
)
if MODEL_IDLE_SECONDS < 0:
    raise ValueError(
        f"EMBEDDING_SERVER_MODEL_IDLE_SECONDS must be at least 0, got {MODEL_IDLE_SECONDS}"
    )

# Providers whose embeddings are computed by this server. Every other provider
# calls a remote API (or a separate server) and never touches the local model.
_LOCAL_EMBEDDING_PROVIDERS = LOCAL_EMBEDDING_PROVIDERS

# Bound any Hub HTTP call so a slow/blocked network can never hang model load
# indefinitely. huggingface_hub reads this on import, so set it before the
# library is imported inside ``_load``.
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")

# ---------------------------------------------------------------------------
# Server-side security policy (evaluated once at startup)
# ---------------------------------------------------------------------------

# EMBEDDING_SERVER_ALLOW_REMOTE_CODE=true must be explicitly opt-in.
# When false (the default), any request that sets trust_remote_code=true is
# rejected with 403 — a compromised internal caller cannot trigger RCE via a
# malicious model repo.
ALLOW_REMOTE_CODE: bool = os.getenv(
    "EMBEDDING_SERVER_ALLOW_REMOTE_CODE", "false"
).lower() in ("1", "true", "yes")

# EMBEDDING_SERVER_ALLOWED_MODELS is an optional comma-separated allowlist.
# When set, only listed model names are accepted; requests for any other model
# are rejected with 403, preventing disk-exhaustion DoS via arbitrary Hub
# downloads. When unset, any model name is allowed (original behaviour).
_allowed_models_raw = os.getenv("EMBEDDING_SERVER_ALLOWED_MODELS", "").strip()
ALLOWED_MODELS: frozenset[str] | None = (
    frozenset(m.strip() for m in _allowed_models_raw.split(",") if m.strip())
    if _allowed_models_raw
    else None
)

# Formats sentence-transformers never needs at inference time on CPU/GPU
# (alternate export formats for other runtimes). Skipping them keeps the
# tracked download size close to what actually gets used and avoids paying
# for multi-format repos when only the PyTorch weights are needed.
MODEL_DOWNLOAD_IGNORE_PATTERNS: list[str] = [
    "*.onnx",
    "*.msgpack",
    "*.h5",
    "*.tflite",
    "*.ot",
    "onnx/**",
    "openvino/**",
    "coreml/**",
]

# Progress is measured by polling on-disk blob size rather than hooking
# huggingface_hub's internal tqdm bars (whose class is bound by reference
# inside huggingface_hub.file_download at import time, so patching the
# public `huggingface_hub.utils.tqdm.tqdm` class does not affect per-file
# download bars). Polling the cache directory is version-stable and works
# for both regular HTTP and hf_transfer/xet download backends since all of
# them stream into the same on-disk blob (as a growing `.incomplete` file).
DOWNLOAD_PROGRESS_POLL_INTERVAL_SECONDS = 1.0


@dataclass
class DownloadStatus:
    """Snapshot of a single model's download/load lifecycle.

    status transitions: checking -> downloading -> loading -> ready
                                                            \\-> failed
    """

    status: str = "checking"
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "progress": round(self.progress, 1),
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "error": self.error,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }


def _model_cache_blobs_dir(model_name: str) -> str:
    from huggingface_hub.constants import HF_HUB_CACHE

    repo_folder = f"models--{model_name.replace('/', '--')}"
    return os.path.join(HF_HUB_CACHE, repo_folder, "blobs")


def _measure_blobs_dir_bytes(blobs_dir: str) -> int:
    """Sum bytes on disk for a repo's blob store, including in-progress
    ``.incomplete`` files, so progress reflects partial downloads."""
    if not os.path.isdir(blobs_dir):
        return 0
    total = 0
    try:
        with os.scandir(blobs_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _compute_expected_total_bytes(model_name: str) -> int:
    """Best-effort lookup of the repo's total download size via the Hub
    metadata API. Returns 0 if the lookup fails (e.g. offline, private repo
    without credentials); progress then falls back to byte-count-only."""
    try:
        from huggingface_hub import HfApi
        from huggingface_hub.utils import filter_repo_objects

        api = HfApi()
        info = api.model_info(model_name, files_metadata=True)
        siblings = info.siblings or []
        filtered = filter_repo_objects(
            siblings,
            ignore_patterns=MODEL_DOWNLOAD_IGNORE_PATTERNS,
            key=lambda f: f.rfilename,
        )
        return sum(f.size or 0 for f in filtered)
    except Exception:
        logger.info(
            "Could not fetch expected size for '%s'; progress will show bytes downloaded only",
            model_name,
        )
        return 0


def _download_with_progress(
    model_name: str,
    status: "DownloadStatus",
    status_lock: threading.Lock,
) -> None:
    """Download a repo snapshot while polling on-disk size for progress.

    Runs on a worker thread (called from within ``ModelManager._load``, which
    is itself already off the event loop via ``asyncio.to_thread``).
    """
    from huggingface_hub import snapshot_download

    total_bytes = _compute_expected_total_bytes(model_name)
    with status_lock:
        status.total_bytes = total_bytes
        status.downloaded_bytes = 0

    blobs_dir = _model_cache_blobs_dir(model_name)
    stop_event = threading.Event()

    def _poll() -> None:
        while not stop_event.wait(DOWNLOAD_PROGRESS_POLL_INTERVAL_SECONDS):
            downloaded = _measure_blobs_dir_bytes(blobs_dir)
            with status_lock:
                status.downloaded_bytes = downloaded
                if status.total_bytes > 0:
                    status.progress = min(
                        99.0, downloaded / status.total_bytes * 100
                    )
                status.updated_at = time.time()

    poll_thread = threading.Thread(
        target=_poll, name=f"embedding-download-poll-{model_name}", daemon=True
    )
    poll_thread.start()
    try:
        snapshot_download(
            repo_id=model_name,
            ignore_patterns=MODEL_DOWNLOAD_IGNORE_PATTERNS,
        )
    finally:
        stop_event.set()
        poll_thread.join(timeout=5)

    # Final measurement so the reported total matches what's on disk even
    # if the Hub metadata lookup under-/over-estimated it.
    downloaded = _measure_blobs_dir_bytes(blobs_dir)
    with status_lock:
        status.downloaded_bytes = downloaded
        status.total_bytes = max(status.total_bytes, downloaded)
        status.progress = 100.0
        status.updated_at = time.time()


class EmbeddingRequest(BaseModel):
    model: str
    input: str | list[str]
    encoding_format: str = "float"
    user: str | None = None
    trust_remote_code: bool = False


class TokenizeResponse(BaseModel):
    model: str
    counts: list[int]


class EmbeddingData(BaseModel):
    object: str = "embedding"
    embedding: list[float] | str
    index: int


class EmbeddingUsage(BaseModel):
    prompt_tokens: int
    total_tokens: int


class EmbeddingResponse(BaseModel):
    object: str = "list"
    data: list[EmbeddingData]
    model: str
    usage: EmbeddingUsage


class ModelListItem(BaseModel):
    id: str
    object: str = "model"
    created: int
    owned_by: str = "pipeshub"
    # Longest input in tokens; longer text is silently cut by the model.
    max_seq_length: int | None = None
    # Tokens the model adds to every input from its default prompt; they count against max_seq_length.
    prompt_tokens: int = 0
    # How the loaded weights are stored (fp32 or int8-w) and why; None until the model is loaded.
    precision: str | None = None
    quantizer_version: str | None = None
    precision_reason: str | None = None
    precision_intent: str | None = None
    precision_fallback: bool | None = None
    # What the next load will use, once a decision exists (the decision is taken once per process).
    precision_next: str | None = None


class ModelListResponse(BaseModel):
    object: str = "list"
    data: list[ModelListItem]


class PrepareModelRequest(BaseModel):
    model: str
    trust_remote_code: bool = False


class RerankRequest(BaseModel):
    """The Cohere/Jina rerank request shape."""

    model: str
    query: str = Field(min_length=1)
    documents: list[str] = Field(min_length=1, max_length=MAX_RERANK_DOCUMENTS)
    top_n: int | None = Field(default=None, ge=1)


class RerankResult(BaseModel):
    index: int
    relevance_score: float


class RerankResponse(BaseModel):
    model: str
    results: list[RerankResult]


class EncodePriority(StrEnum):
    """Who is waiting on an encode. A search query has a person waiting on
    it; a bulk request is an indexing batch, which can wait."""

    QUERY = "query"
    BULK = "bulk"

    @classmethod
    def from_header(cls, value: str | None) -> "EncodePriority":
        if value is not None and value.strip().lower() == EMBEDDING_PRIORITY_QUERY:
            return cls.QUERY
        return cls.BULK


class EncodeAbandoned(Exception):
    """The caller left before its vectors were wanted; nobody will read the result."""


class ModelMissingOffline(RuntimeError):
    """The model is not whole in the cache (``cache_holds``) and hub downloads are off. Its text is
    ``missing_model_message``: the model's name and the command that fetches it, never the input, so it is safe to
    answer with."""


# The longest an encode waits for its member tokens; a wait is always bounded.
# How long an encode that holds an encode slot waits for its member tokens before it answers 429. Short on purpose:
# the wait is spent holding an encode slot and a model lease, so a long one would let bulk requests queued for tokens
# take every slot; a caller that is told to back off (Retry-After) retries and queues behind the others instead.
EMBED_PERMIT_WAIT_S = 10.0
EMBED_BACKPRESSURE_RETRY_AFTER_SECONDS = 5


def embed_class(priority: EncodePriority, header: str | None) -> str | None:
    """The cost class an encode runs under: a search query is small work, an indexing batch carries its record's
    class in ``X-Parse-Class`` (no header: small, as light-format records send none), and a value that is not a class
    is unclassified (big work), never trusted."""
    if priority is EncodePriority.QUERY:
        return "small"
    if header is None:
        return "small"
    return parse_class(header)


def embed_demand(priority: EncodePriority, cls: str | None) -> Demand:
    if priority is EncodePriority.QUERY:
        return Demand(Family.QUERY_EMBED, QUERY_EMBED_WEIGHT, 0, "small")
    return Demand(Family.EMBED, EMBED_WEIGHT, 0, cls)


class EncodeGate:
    """Encode slots shared by search queries and bulk indexing batches.

    A plain semaphore serves requests in arrival order, so while an indexing
    run keeps every slot busy a search query waits behind every batch queued
    before it, each one seconds of CPU on a local model. Here a query is
    admitted ahead of any waiting bulk request, and bulk requests may hold at
    most ``capacity - reserved_for_queries`` slots, so a query normally starts
    at once instead of waiting for a batch to finish. Within each class,
    first come first served.

    Bulk is never shut out. While a bulk request is waiting and no bulk
    request holds a slot, queries may not take the last free slot, and the
    next slot a query frees goes to bulk; so a steady stream of queries
    slows indexing to one encode at a time but cannot stop it. A slot a
    batch frees goes to a waiting query first, so a steady stream of
    batches cannot keep queries waiting either. With a single slot the two
    take turns. Event-loop only; no locking.

    ``stats()`` reads accounting kept on the side (when each slot was taken,
    recent queue waits); none of it takes part in admission.
    """

    # Wait samples kept per priority for the percentile in ``stats()``.
    _WAIT_WINDOW = 256

    def __init__(
        self,
        capacity: int,
        reserved_for_queries: int = 1,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity < 1:
            raise ValueError(f"capacity must be at least 1, got {capacity}")
        self._capacity = capacity
        self._bulk_limit = max(1, capacity - max(0, reserved_for_queries))
        self._in_use = 0
        self._bulk_in_use = 0
        self._waiting: dict[EncodePriority, deque[asyncio.Future[int]]] = {
            EncodePriority.QUERY: deque(),
            EncodePriority.BULK: deque(),
        }
        self._clock = clock
        # Class rank of each waiting bulk request (0 = small): under PARSE_ADMISSION=classes small waits ahead of large and huge.
        self._rank: dict[asyncio.Future[int], int] = {}
        self._next_token = 0
        # token -> (priority, time taken); a token tells a release which slot it frees.
        self._held: dict[int, tuple[EncodePriority, float]] = {}
        self._waits: dict[EncodePriority, deque[float]] = {
            p: deque(maxlen=self._WAIT_WINDOW) for p in EncodePriority
        }

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def bulk_limit(self) -> int:
        return self._bulk_limit

    def waiting(self, priority: EncodePriority) -> int:
        return sum(1 for f in self._waiting[priority] if not f.done())

    def _bulk_shut_out(self) -> bool:
        """A bulk request is waiting and no bulk request holds a slot."""
        return self._bulk_in_use == 0 and self.waiting(EncodePriority.BULK) > 0

    def _has_room(self, priority: EncodePriority) -> bool:
        if self._in_use >= self._capacity:
            return False
        if priority is EncodePriority.QUERY:
            # Leave the last free slot to bulk work that has none.
            return not (self._bulk_shut_out() and self._in_use >= self._capacity - 1)
        if self._bulk_in_use == 0:
            return True
        return self._in_use < self._bulk_limit and not self.waiting(EncodePriority.QUERY)

    def _take(self, priority: EncodePriority) -> int:
        self._in_use += 1
        if priority is EncodePriority.BULK:
            self._bulk_in_use += 1
        self._next_token += 1
        self._held[self._next_token] = (priority, self._clock())
        return self._next_token

    def _grant_next(self, priority: EncodePriority, *, any_free_slot: bool = False) -> bool:
        queue = self._waiting[priority]
        while queue and queue[0].done():
            queue.popleft()
        if not queue:
            return False
        room = self._in_use < self._capacity if any_free_slot else self._has_room(priority)
        if not room:
            return False
        # The slot is taken on the waiter's behalf, so nothing that runs
        # before it resumes can take it first.
        queue.popleft().set_result(self._take(priority))
        return True

    def _wake(self, *, bulk_released: bool = False) -> None:
        if bulk_released:
            # A finished batch hands its slot to a waiting query first, even
            # the last free one: otherwise, with batches always queued, the
            # slot would pass from batch to batch and a query would wait for
            # the whole queue. Bulk gets the next slot a query frees.
            self._grant_next(EncodePriority.QUERY, any_free_slot=True)
        while True:
            # Bulk first only when it holds nothing; otherwise queries first.
            order = (
                (EncodePriority.BULK, EncodePriority.QUERY)
                if self._bulk_shut_out()
                else (EncodePriority.QUERY, EncodePriority.BULK)
            )
            if not any(self._grant_next(priority) for priority in order):
                return

    def stats(self) -> dict[str, object]:
        """Gate state for ``/health``. Read-only."""
        now = self._clock()

        def p95_ms(priority: EncodePriority) -> float:
            waits = sorted(self._waits[priority])
            return round(waits[max(0, math.ceil(0.95 * len(waits)) - 1)] * 1000, 1) if waits else 0.0

        def oldest_age_s(priority: EncodePriority) -> float:
            taken = [t for p, t in self._held.values() if p is priority]
            return round(now - min(taken), 1) if taken else 0.0

        return {
            "slots": self._capacity,
            # What bulk cannot use; the configured reservation is capped so bulk keeps a slot.
            "reserved": self._capacity - self._bulk_limit,
            "bulk_limit": self._bulk_limit,
            "in_use": self._in_use,
            "waiting": self.waiting(EncodePriority.QUERY) + self.waiting(EncodePriority.BULK),
            "wait_p95_ms": {"query": p95_ms(EncodePriority.QUERY), "bulk": p95_ms(EncodePriority.BULK)},
            "oldest_in_use_age_s": {
                "query": oldest_age_s(EncodePriority.QUERY),
                "bulk": oldest_age_s(EncodePriority.BULK),
            },
        }

    async def acquire(self, priority: EncodePriority, *, rank: int = 0) -> int:
        """Take a slot; the returned token goes back to ``release`` to say which one.

        *rank* orders the waiting bulk requests: a lower rank is served first, first come first served inside a
        rank. Left at 0 for every request, the queue is the plain arrival order it always was."""
        started = self._clock()
        if not self.waiting(priority) and self._has_room(priority):
            token = self._take(priority)
            self._waits[priority].append(0.0)
            return token
        waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        queue = self._waiting[priority]
        if rank:
            self._rank[waiter] = rank
            queue.append(waiter)
        elif not self._rank:
            queue.append(waiter)  # nobody waits with a rank: the plain arrival order
        else:
            # Behind every waiter of rank 0, ahead of the first of a higher rank.
            at = next((i for i, w in enumerate(queue) if self._rank.get(w, 0) > 0 and not w.done()), len(queue))
            queue.insert(at, waiter)
        # Settles the queue at once if there is room after all (its head
        # was only waiters that have since given up).
        self._wake()
        try:
            token = await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # Granted, then cancelled before it could run: hand it back.
                self.release(priority, waiter.result())
            raise
        finally:
            self._rank.pop(waiter, None)
        self._waits[priority].append(self._clock() - started)
        return token

    def release(self, priority: EncodePriority, token: int | None = None) -> None:
        if token is None:
            # No token (a caller that did not keep it): the oldest of that priority.
            token = next((t for t, (p, _) in self._held.items() if p is priority), None)
        if token is None or self._held.pop(token, None) is None:
            return  # nothing held under that token: a second release must not free another slot
        self._in_use = max(0, self._in_use - 1)
        if priority is EncodePriority.BULK:
            self._bulk_in_use = max(0, self._bulk_in_use - 1)
        self._wake(bulk_released=priority is EncodePriority.BULK)

    @asynccontextmanager
    async def slot(self, priority: EncodePriority) -> AsyncIterator[None]:
        token = await self.acquire(priority)
        try:
            yield
        finally:
            self.release(priority, token)


def _stamp_precision(model: object, decision: PrecisionDecision) -> None:
    """Keep the decision on the model object itself, so the response header names the weights that encoded.

    Looking the precision up by name after the encode would race a reload that decides again.
    """
    try:
        model._pipeshub_precision = decision  # type: ignore[attr-defined]
    except Exception:
        logger.debug("could not record the precision on %s", type(model).__name__, exc_info=True)


def release_memory() -> None:
    """Hand freed model memory back to the OS (a dropped model is not enough).

    Python frees the tensors, but glibc keeps the freed arenas and the process
    RSS stays high until they are trimmed.
    """
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        logger.debug("torch cache release skipped", exc_info=True)
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


@dataclass(eq=False)
class _Counter:
    """What counting needs from one loaded model.

    ``tokenizer`` is a private copy, or ``None`` when none could be made.
    ``lock`` serialises counts on the event loop.
    """

    model: Any
    tokenizer: PreTrainedTokenizerBase | None
    prompt_tokens: int
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ModelManager:
    """Thread-safe cache of loaded SentenceTransformer models."""

    def __init__(
        self,
        *,
        device: str = DEFAULT_DEVICE,
        normalize_embeddings: bool = DEFAULT_NORMALIZE,
        max_concurrency: int = MAX_CONCURRENT_EMBEDDINGS,
        query_reserved_slots: int = QUERY_RESERVED_SLOTS,
        idle_seconds: float = MODEL_IDLE_SECONDS,
        other_idle_seconds: float | None = OTHER_MODEL_IDLE_SECONDS,
    ) -> None:
        self._device = device
        self._idle_seconds = idle_seconds
        self._other_idle_seconds = other_idle_seconds
        # Requests that hold a model right now, and when each model was last
        # released. Both are touched only on the event loop, so a check and the
        # change that follows it cannot interleave with another coroutine.
        self._in_use: dict[str, int] = {}
        self._last_used: dict[str, float] = {}
        self._normalize = normalize_embeddings
        self._models: dict[str, Any] = {}
        # Counting tokenizers, one per loaded model (see ``_build_counter``).
        self._counters: dict[str, _Counter] = {}
        # In-flight builds, so concurrent first counts share one copy.
        self._counter_builds: dict[str, tuple[Any, asyncio.Future[_Counter]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._global_lock = asyncio.Lock()
        self._encode_gate = EncodeGate(max_concurrency, query_reserved_slots)
        self._download_status: dict[str, DownloadStatus] = {}
        self._download_status_lock = threading.Lock()
        self._prepare_tasks: dict[str, asyncio.Task] = {}
        self._precisions: dict[str, PrecisionDecision] = {}

    @staticmethod
    def _cache_key(model_name: str) -> str:
        # One entry per model. ``trust_remote_code`` is deliberately not part of
        # the key: the same weights loaded twice only cost memory. The policy
        # that refuses remote code is enforced by the request handlers.
        return model_name

    def list_loaded_models(self) -> list[str]:
        return list(self._models)

    def precision_of(self, model_name: str) -> PrecisionDecision | None:
        return self._precisions.get(self._cache_key(model_name))

    def _load_with_precision(self, load: Any, model_name: str) -> tuple[Any, PrecisionDecision]:  # noqa: ANN401
        """Load with *load*, then back its linear layers with the int8 file when the decision says so.

        Runs on a worker thread. The fp32 model is built first (its weights are
        mapped, not read), and the linear layers are swapped only once the int8
        file is verified and mapped. On any failure the model stays fp32, the
        reason is reported, and the saved decision is left alone so int8 is
        tried again on the next start.
        """
        decision = precision_selector.decide(self._device)
        model = load()
        if decision.precision != INT8:
            _stamp_precision(model, decision)
            return model, decision
        if openvino_runtime_requested():
            return self._attach_openvino(model, model_name, decision)
        try:
            from app.utils.int8_file import (
                Int8FileError,
                apply_int8_file,
                eligible_linears,
                ensure_int8_file,
                source_keys,
            )

            root = getattr(model[0], "auto_model", model)

            def key_map_for(file_keys: set[str]) -> dict[str, str]:
                return source_keys(list(eligible_linears(root)), file_keys)

            from huggingface_hub import hf_hub_download
            from huggingface_hub.constants import HF_HUB_CACHE

            # Only the one weights file is needed; a whole-snapshot lookup fails when an unrelated file is not cached.
            snapshot = Path(hf_hub_download(model_name, "model.safetensors", local_files_only=True)).parent
            path = ensure_int8_file(model_name, snapshot, key_map_for, Path(HF_HUB_CACHE) / "int8-weights")
            if apply_int8_file(root, path) == 0:
                raise Int8FileError("the model has no linear layers to convert")
        except Exception as exc:
            logger.exception("Backing the embedding model with int8 weights failed")
            decision = precision_selector.downgrade_for_boot(f"{type(exc).__name__}: {exc}")
            _stamp_precision(model, decision)
            return model, decision
        release_memory()
        _stamp_precision(model, decision)
        return model, decision

    def _attach_openvino(self, model: Any, model_name: str, decision: PrecisionDecision) -> tuple[Any, PrecisionDecision]:  # noqa: ANN401
        """Run the model's transformer on OpenVINO with int8 weights; on failure fp32 for this boot, as for torch int8."""
        from huggingface_hub.constants import HF_HUB_CACHE

        from app.services.openvino.encoder import OpenVinoUnavailable, attach_openvino

        try:
            attach_openvino(model, model_name, Path(HF_HUB_CACHE) / "openvino", threads=_openvino_threads())
        except OpenVinoUnavailable as exc:
            logger.error("embedding.openvino_unavailable", extra={"error_class": type(exc).__name__})
            decision = precision_selector.downgrade_for_boot(type(exc).__name__)
            _stamp_precision(model, decision)
            return model, decision
        if CPU_MAX_SEQ_LENGTH is not None:
            # The window indexing chunks to: it reads the model's limit from /v1/models.
            model.max_seq_length = min(model.max_seq_length or CPU_MAX_SEQ_LENGTH, CPU_MAX_SEQ_LENGTH)
        release_memory()
        _stamp_precision(model, decision)
        return model, decision

    @staticmethod
    def _default_prompt(model: object) -> str:
        """The prompt ``encode`` puts in front of every text, as it resolves it."""
        name = getattr(model, "default_prompt_name", None)
        prompts = getattr(model, "prompts", None)
        prompt = prompts.get(name) if name and isinstance(prompts, dict) else None
        return prompt if isinstance(prompt, str) else ""

    def prompt_tokens(self, model_name: str) -> int:
        model = self._models.get(self._cache_key(model_name))
        if model is None or not self._default_prompt(model):
            return 0
        counter = self._counters.get(self._cache_key(model_name))
        if counter is None or counter.model is not model:
            # Normally built when the model loads. Never build here: this runs
            # on the event loop, and counting on the encoders' tokenizer would
            # bring the truncation race back. Start the shared build instead
            # and report 0 until it is done (the next listing has the number).
            try:
                asyncio.get_running_loop()
            except RuntimeError:  # no running loop: nothing to start
                return 0
            self._start_counter_build(model_name, model)
            return 0
        return counter.prompt_tokens

    def _build_counter(
        self, model_name: str, model: SentenceTransformer, *, trust_remote_code: bool = False,
    ) -> _Counter:
        """A tokenizer that only counting uses, with the default prompt's length.

        Fast tokenizers keep their truncation and padding settings on the
        instance, and a call with ``truncation=False`` rewrites them for as
        long as it runs. Sharing the model's tokenizer with the encoders let a
        count running beside them make some encodes come back untruncated, so
        counting works on a private copy. If neither a copy nor a fresh load is
        possible, counting falls back to the model's own tokenizer, as it always
        did, and goes through the encode gate.

        Blocking (copying can take a while for a large vocabulary): run it off
        the event loop.
        """
        tokenizer: PreTrainedTokenizerBase | None
        try:
            tokenizer = copy.deepcopy(model.tokenizer)
        except Exception:
            try:
                from transformers import AutoTokenizer

                tokenizer = AutoTokenizer.from_pretrained(
                    model_name, local_files_only=True, trust_remote_code=trust_remote_code,
                )
            except Exception:
                logger.warning(
                    "Model '%s': no private tokenizer for counting; counting shares the "
                    "encoder's tokenizer and takes an encode slot",
                    model_name,
                )
                tokenizer = None
        prompt = self._default_prompt(model)
        source = tokenizer if tokenizer is not None else model.tokenizer
        prompt_tokens = len(source([prompt], add_special_tokens=False)["input_ids"][0]) if prompt else 0
        return _Counter(model=model, tokenizer=tokenizer, prompt_tokens=prompt_tokens)

    async def _counter(
        self, model_name: str, model: SentenceTransformer, *, trust_remote_code: bool = False,
    ) -> _Counter:
        key = self._cache_key(model_name)
        counter = self._counters.get(key)
        if counter is not None and counter.model is model:
            return counter
        build = self._start_counter_build(model_name, model, trust_remote_code=trust_remote_code)
        # Shielded: a waiter that goes away must not cancel the build the others wait on.
        return await asyncio.shield(build)

    def _start_counter_build(
        self, model_name: str, model: SentenceTransformer, *, trust_remote_code: bool = False,
    ) -> asyncio.Future[_Counter]:
        """The one build in flight for *model*, started if there is none. Needs a running loop."""
        key = self._cache_key(model_name)
        pending = self._counter_builds.get(key)
        if pending is not None and pending[0] is model:
            return pending[1]
        build = spawn_detached(
            self._build_and_store(key, model_name, model, trust_remote_code), name="embedding-counter-build",
        )
        pending = (model, build)
        self._counter_builds[key] = pending

        def _forget(_: object) -> None:
            if self._counter_builds.get(key) is pending:
                del self._counter_builds[key]
            if not build.cancelled() and build.exception() is not None:
                # Waiters raise it themselves; this covers a build nobody awaits.
                logger.warning("Model '%s': could not prepare token counting", model_name)

        build.add_done_callback(_forget)
        return build

    async def _build_and_store(
        self, key: str, model_name: str, model: SentenceTransformer, trust_remote_code: bool,  # noqa: FBT001
    ) -> _Counter:
        built = await asyncio.to_thread(
            self._build_counter, model_name, model, trust_remote_code=trust_remote_code,
        )
        counter = self._counters.get(key)
        if counter is not None and counter.model is model:
            return counter
        self._counters[key] = built
        return built

    def max_seq_length(self, model_name: str) -> int | None:
        limit = getattr(self._models.get(self._cache_key(model_name)), "max_seq_length", None)
        return limit if isinstance(limit, int) and limit > 0 else None

    def is_ready(self, model_name: str) -> bool:
        return model_name in self.list_loaded_models()

    def _get_or_create_status(self, model_name: str) -> DownloadStatus:
        with self._download_status_lock:
            status = self._download_status.get(model_name)
            if status is None:
                status = DownloadStatus()
                self._download_status[model_name] = status
            return status

    def get_download_status(self, model_name: str) -> DownloadStatus | None:
        with self._download_status_lock:
            return self._download_status.get(model_name)

    def start_prepare(
        self,
        model_name: str,
        *,
        trust_remote_code: bool = False,
    ) -> DownloadStatus:
        """Kick off (or reuse) a background load/download for ``model_name``.

        Returns immediately with the current status; the caller polls
        ``get_download_status`` for progress instead of blocking on the
        request that triggered it.
        """
        if self.is_ready(model_name):
            status = self._get_or_create_status(model_name)
            status.status = "ready"
            status.progress = 100.0
            status.updated_at = time.time()
            return status

        existing_task = self._prepare_tasks.get(model_name)
        if existing_task is not None and not existing_task.done():
            return self._get_or_create_status(model_name)

        status = self._get_or_create_status(model_name)
        status.status = "checking"
        status.error = None
        status.updated_at = time.time()

        async def _run() -> None:
            try:
                async with self._lease(model_name, trust_remote_code=trust_remote_code):
                    pass
            except Exception as exc:
                logger.exception(
                    "Background model preparation failed for '%s'", model_name
                )
                with self._download_status_lock:
                    status.status = "failed"
                    status.error = str(exc)
                    status.updated_at = time.time()
            finally:
                self._prepare_tasks.pop(model_name, None)

        self._prepare_tasks[model_name] = asyncio.create_task(_run())
        return status

    async def warmup(self, model_name: str) -> None:
        async with self._lease(model_name):
            pass

    @asynccontextmanager
    async def _lease(
        self, model_name: str, *, trust_remote_code: bool = False
    ) -> AsyncIterator[Any]:
        """Hold ``model_name`` in memory for the duration of the block.

        The count goes up before the load is awaited, so the idle reaper can
        never drop a model that a request is waiting for or running on.
        """
        key = self._cache_key(model_name)
        self._in_use[key] = self._in_use.get(key, 0) + 1
        try:
            yield await self.get_model(model_name, trust_remote_code=trust_remote_code)
        finally:
            self._drop_lease(key)

    def _drop_lease(self, key: str) -> None:
        remaining = self._in_use[key] - 1
        if remaining:
            self._in_use[key] = remaining
        else:
            del self._in_use[key]
        self._last_used[key] = time.monotonic()

    def reap_idle(self, now: float | None = None) -> list[str]:
        """Drop models nobody has used for ``idle_seconds``; return their names.

        Runs on the event loop without awaiting, so it cannot interleave with a
        request taking or releasing a lease.
        """
        idle = self._other_idle_seconds or self._idle_seconds
        if idle <= 0:
            return []
        now = time.monotonic() if now is None else now
        kept = (
            max(self._models, key=lambda k: self._last_used.get(k, 0.0), default=None)
            if self._other_idle_seconds else None
        )
        dropped = [
            key
            for key in self._models
            if key not in self._in_use
            and key != kept
            and now - self._last_used.get(key, 0.0) >= idle
        ]
        for key in dropped:
            del self._models[key]
            self._last_used.pop(key, None)
            self._locks.pop(key, None)
            self._counters.pop(key, None)
            self._precisions.pop(key, None)
        return dropped

    async def run_idle_reaper(self) -> None:
        interval = max(1.0, min(60.0, (self._other_idle_seconds or self._idle_seconds) / 4))
        while True:
            await asyncio.sleep(interval)
            dropped = self.reap_idle()
            if dropped:
                logger.info("Unloaded idle embedding model(s): %s", ", ".join(dropped))
                await asyncio.to_thread(release_memory)

    async def get_model(
        self,
        model_name: str,
        *,
        trust_remote_code: bool = False,
    ) -> Any:
        cache_key = self._cache_key(model_name)
        if cache_key in self._models:
            return self._models[cache_key]

        status = self._get_or_create_status(model_name)

        async with self._global_lock:
            if cache_key not in self._locks:
                self._locks[cache_key] = asyncio.Lock()

        async with self._locks[cache_key]:
            if cache_key in self._models:
                return self._models[cache_key]

            logger.info(
                "Loading embedding model '%s' on device '%s' (trust_remote_code=%s)",
                model_name,
                self._device,
                trust_remote_code,
            )
            status.status = "checking"
            status.error = None
            status.updated_at = time.time()

            def _load() -> Any:
                import torch
                from sentence_transformers import SentenceTransformer

                # transformers 5 loads weights at the dtype in the model's config, so a
                # repo published in fp16/bf16 would no longer load in fp32 and its vectors
                # would drift from the ones already stored.
                load_kwargs: dict[str, Any] = {
                    "device": self._device,
                    "model_kwargs": {"dtype": torch.float32},
                }
                if trust_remote_code:
                    load_kwargs["trust_remote_code"] = True
                if revision := pinned_revision(model_name):
                    load_kwargs["revision"] = revision

                # Prefer cached weights: loading with local_files_only avoids the
                # Hub round-trip that can hang for a long time on a slow/blocked
                # network even when the model is already in the HF cache. Only
                # reach out to the network when the model is not cached yet.
                try:
                    model = SentenceTransformer(
                        model_name,
                        local_files_only=True,
                        **load_kwargs,
                    )
                    with self._download_status_lock:
                        status.status = "ready"
                        status.progress = 100.0
                        status.updated_at = time.time()
                    return model
                except Exception as local_exc:
                    if hf_hub_offline():
                        if cache_holds(model_name, load_kwargs.get("revision")):
                            # Every file is on disk, so this is not a missing model (a bad config, a broken
                            # modules.json, no memory, ...): fetching would not help. The caller logs it, as it does
                            # any other load failure.
                            with self._download_status_lock:
                                status.status = "failed"
                                status.error = str(local_exc)
                                status.updated_at = time.time()
                            raise
                        # Never a download attempt: on an air-gapped host it can only fail, after a timeout.
                        # The handler answers without logging, so the cause and its stack are kept on this line.
                        logger.error(
                            "ai_mode.model_missing",
                            extra={"model": model_name, "fetch_command": PREFETCH_COMMAND},
                            exc_info=local_exc,
                        )
                        message = missing_model_message(model_name)
                        with self._download_status_lock:
                            status.status = "failed"
                            status.error = message
                            status.updated_at = time.time()
                        raise ModelMissingOffline(message) from local_exc
                    logger.info(
                        "Model '%s' not found in local cache; downloading from Hub",
                        model_name,
                    )
                    with self._download_status_lock:
                        status.status = "downloading"
                        status.started_at = time.time()
                        status.updated_at = status.started_at
                    try:
                        _download_with_progress(
                            model_name, status, self._download_status_lock
                        )
                    except Exception as download_exc:
                        with self._download_status_lock:
                            status.status = "failed"
                            status.error = str(download_exc)
                            status.updated_at = time.time()
                        raise download_exc

                    with self._download_status_lock:
                        status.status = "loading"
                        status.updated_at = time.time()
                    model = SentenceTransformer(
                        model_name,
                        local_files_only=True,
                        **load_kwargs,
                    )
                    with self._download_status_lock:
                        status.status = "ready"
                        status.progress = 100.0
                        status.updated_at = time.time()
                    return model

            model, precision = await asyncio.to_thread(self._load_with_precision, _load, model_name)
            # Best effort: a model that can embed must load even if its counting
            # tokenizer cannot be prepared; the first count tries again.
            try:
                self._counters[cache_key] = await asyncio.to_thread(
                    self._build_counter, model_name, model, trust_remote_code=trust_remote_code,
                )
            except Exception:
                logger.warning(
                    "Model '%s': could not prepare token counting; it will be retried on first use",
                    model_name,
                    exc_info=True,
                )
            self._models[cache_key] = model
            self._precisions[cache_key] = precision
            self._last_used[cache_key] = time.monotonic()
            logger.info("Embedding model '%s' loaded", model_name)
            return model

    async def count_tokens(
        self, model_name: str, texts: list[str], *, trust_remote_code: bool = False,
    ) -> list[int]:
        """Tokens the model itself reads for each text, special tokens included."""
        async with self._lease(model_name, trust_remote_code=trust_remote_code) as model:
            prompt = self._default_prompt(model)
            counter = await self._counter(model_name, model, trust_remote_code=trust_remote_code)
            tokenizer = counter.tokenizer if counter.tokenizer is not None else model.tokenizer

            def _count() -> list[int]:
                # What encode reads: the default prompt, then the text.
                ids = tokenizer([prompt + t for t in texts], add_special_tokens=True, truncation=False)["input_ids"]
                return [len(i) for i in ids]

            if counter.tokenizer is None:
                # Uses the model's own tokenizer, so it holds an encode slot and
                # the model's lease until its thread ends, even if this request is
                # cancelled meanwhile: the idle reaper must not drop the model.
                token = await self._encode_gate.acquire(EncodePriority.BULK)
                try:
                    fallback = spawn_detached(asyncio.to_thread(_count), name="embedding-count")
                except BaseException:
                    self._encode_gate.release(EncodePriority.BULK, token)
                    raise
                lease_key = self._cache_key(model_name)
                self._in_use[lease_key] += 1

                def _release_slot(done: asyncio.Future[list[int]]) -> None:
                    self._drop_lease(lease_key)
                    self._encode_gate.release(EncodePriority.BULK, token)
                    if not done.cancelled():
                        done.exception()  # mark retrieved when nobody is waiting any more

                fallback.add_done_callback(_release_slot)
                return await asyncio.shield(fallback)
            # No encode slot: counting never touches the model weights, so it
            # must not compete with indexing for encode capacity. Counts queue
            # on the event loop, not on worker threads: a thread parked behind
            # another count would be taken from every other ``to_thread`` call,
            # query encodes included.
            # The lock is held until the thread has finished, not until this
            # coroutine stops waiting: a cancelled request must not let the next
            # count onto a tokenizer that is still in use.
            await counter.lock.acquire()
            work = spawn_detached(asyncio.to_thread(_count), name="embedding-count")

            def _release(done: asyncio.Future[list[int]]) -> None:
                counter.lock.release()
                if not done.cancelled():
                    done.exception()  # mark retrieved when nobody is waiting any more

            work.add_done_callback(_release)
            return await asyncio.shield(work)

    def encode_gate_stats(self) -> dict[str, object]:
        return self._encode_gate.stats()

    async def encode(
        self,
        model_name: str,
        texts: list[str],
        *,
        trust_remote_code: bool = False,
        priority: EncodePriority = EncodePriority.BULK,
        should_stop: Callable[[], Awaitable[bool]] | None = None,
        parse_class: str | None = None,
        witness: dict[str, Any] | None = None,
    ) -> list[list[float]]:
        """Embed ``texts``.

        ``witness``, when given, receives the precision decision of the model object that
        did the encoding (key ``decision``), for the response header.

        ``should_stop`` (for a request: whether the client has gone) is asked
        once the slot is held and again before the vectors are returned. A
        request whose caller left while it queued costs an instant skip rather
        than a batch of CPU. Work already inside the model cannot be
        interrupted, so the slot is held until that thread ends even if this
        request is cancelled meanwhile.
        """

        async def _abandoned(stage: str) -> bool:
            if should_stop is None:
                return False
            try:
                if not await should_stop():
                    return False
            except Exception:
                # A broken check must not fail work the caller may still want.
                logger.debug("Disconnect check failed %s; treating the client as present", stage, exc_info=True)
                return False
            logger.info("Embedding request abandoned %s: model=%s inputs=%d", stage, model_name, len(texts))
            return True

        async with self._lease(model_name, trust_remote_code=trust_remote_code) as model:

            def _encode() -> list[list[float]]:
                # Left unset, sentence-transformers draws a progress bar on stderr
                # for every call while its logger is at INFO.
                embeddings = model.encode(
                    texts,
                    **({"batch_size": CPU_ENCODE_BATCH} if self._device == "cpu" else {}),
                    normalize_embeddings=self._normalize,
                    convert_to_numpy=True,
                    show_progress_bar=False,
                )
                if witness is not None:
                    witness["decision"] = getattr(model, "_pipeshub_precision", None)
                return embeddings.tolist()

            cls = embed_class(priority, parse_class)
            token = await self._encode_gate.acquire(priority, rank=0 if cls == "small" else 1)
            try:
                # PIPESHUB_CAPACITY_PROFILE=auto: the encode holds its member tokens (embed, or query_embed for a search),
                # with the class of its record; no component upstream reserves them (reserved once, here).
                permit = await reserve_or_adopt(None, embed_demand(priority, cls), deadline_s=EMBED_PERMIT_WAIT_S)
            except BaseException:
                self._encode_gate.release(priority, token)
                raise
            try:
                if await _abandoned("before start"):
                    raise EncodeAbandoned
                work = spawn_detached(asyncio.to_thread(_encode), name="embedding-encode")
            except BaseException:
                if permit is not None:
                    permit.release()
                self._encode_gate.release(priority, token)
                raise
            # The thread outlives a cancelled request, so it keeps the model leased
            # too: the idle reaper must not drop a model that is still encoding.
            lease_key = self._cache_key(model_name)
            self._in_use[lease_key] += 1

            def _release(done: asyncio.Future[list[list[float]]]) -> None:
                self._drop_lease(lease_key)
                if permit is not None:
                    permit.release()
                self._encode_gate.release(priority, token)
                if not done.cancelled():
                    done.exception()  # mark retrieved when nobody is waiting any more

            work.add_done_callback(_release)
            vectors = await asyncio.shield(work)
            if await _abandoned("after encode"):
                raise EncodeAbandoned
            return vectors


# An invalid runtime setting stops the server at start, not at the first encode.
requested_runtime()
precision_selector = PrecisionSelector(
    state_path=model_cache_state_path, quantizer_version=QUANTIZER_VERSION,
)
model_manager = ModelManager()


def _normalize_input(raw: str | list[str]) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if not raw:
        raise HTTPException(status_code=400, detail="'input' must not be empty")
    if len(raw) > MAX_EMBEDDING_INPUTS:
        raise HTTPException(
            status_code=413,
            detail=f"'input' has {len(raw)} items; the limit is {MAX_EMBEDDING_INPUTS}.",
        )
    return list(raw)


def _format_embedding_vector(
    vector: list[float],
    encoding_format: str,
) -> list[float] | str:
    """Format a single embedding per OpenAI encoding_format semantics."""
    if encoding_format == "base64":
        packed = struct.pack(f"<{len(vector)}f", *vector)
        return base64.b64encode(packed).decode("ascii")
    if encoding_format == "float":
        return vector
    raise HTTPException(
        status_code=400,
        detail=f"Unsupported encoding_format: {encoding_format}",
    )


async def _local_model_in_use(config_service: ConfigurationService | None) -> bool:
    """Whether the organisation embeds with a model this server runs.

    Mirrors the choice indexing makes: no saved embedding model means the
    built-in local one; otherwise the default entry (else the first) decides.
    When the settings cannot be read the answer is "no", so the model loads on
    the first request instead of sitting in memory for a remote-only install.
    """
    if config_service is None:
        return False
    try:
        ai_models = await config_service.get_config(
            config_node_constants.AI_MODELS.value, use_cache=False, raise_on_error=True
        )
    except Exception as exc:
        logger.warning("Could not read AI model settings; skipping warm-up: %s", error_text(exc))
        return False
    return embedder_in_use(ai_models)[0] in _LOCAL_EMBEDDING_PROVIDERS


async def _saved_local_model(config_service: ConfigurationService | None) -> str | None:
    """The model this server runs for the saved embedding entry (the built-in, huggingFace or sentenceTransformers
    provider), or the fallback when none is saved: the one to warm, never a model the install does not use. None for a
    hosted provider or when the settings cannot be read."""
    try:
        ai_models = await config_service.get_config(config_node_constants.AI_MODELS.value, use_cache=False)  # type: ignore[union-attr]
    except Exception:
        return None
    provider, model = embedder_in_use(ai_models)
    return model if provider in _LOCAL_EMBEDDING_PROVIDERS else None


async def _warm_local_reranker() -> None:
    """Loads and warms the reranker before the server listens when the install's AI mode reranks with it, so the
    first chat after a start is reranked. A model that fails to load leaves the reranker unavailable, not the server
    down: a call then fails as it would have without the warm-up."""
    from app.ai_mode.contract import env_deployment_floor, load_contract
    from app.modules.reranker.factory import CPU_RERANKER_CLASS

    try:
        floor = env_deployment_floor()
        if floor is None or load_contract().policy(floor).reranker_class != CPU_RERANKER_CLASS:
            return
        await local_reranker.warm(CPU_RERANKER_MODEL)
        logger.info("reranker.warm", extra={"model": CPU_RERANKER_MODEL, "runtime": local_reranker.runtime})
    except Exception as exc:
        logger.error("reranker.warmup_failed", extra={"model": CPU_RERANKER_MODEL, "error_class": type(exc).__name__})


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    mark_process_non_dumpable()
    install_log_redaction()
    # What the imports built lives as long as the process: frozen out of the cyclic collector, so no generation-2 collection
    # walks it again (up to 700 ms each on the imported app). Frozen before anything starts, so no work in flight is kept for good.
    _ = freeze_startup_heap(HarnessLog(logger))
    app.state.model_manager = model_manager
    configure_default_executor(asyncio.get_running_loop(), MAX_CONCURRENT_EMBEDDINGS, QUERY_RESERVED_SLOTS)
    logger.info(
        "Starting embedding server (max_concurrency=%d, "
        "slots reserved for search queries=%d, model idle unload=%ss, other models=%ss)",
        MAX_CONCURRENT_EMBEDDINGS,
        min(QUERY_RESERVED_SLOTS, MAX_CONCURRENT_EMBEDDINGS - 1),
        MODEL_IDLE_SECONDS or "off",
        OTHER_MODEL_IDLE_SECONDS or MODEL_IDLE_SECONDS or "off",
    )
    logger.info(
        "Security policy: allow_remote_code=%s, allowed_models=%s",
        ALLOW_REMOTE_CODE,
        sorted(ALLOWED_MODELS) if ALLOWED_MODELS is not None else "unrestricted",
    )
    if _server_key() is None:
        logger.error("embedding_server.no_secret_key: every route but /health refuses calls until SECRET_KEY is set")

    config_service: ConfigurationService | None = None
    try:
        config_service = ConfigurationService(
            logger=logger,
            key_value_store=EncryptedKeyValueStore(logger=logger),
        )
    except Exception as exc:
        logger.warning("Failed to create configuration service: %s", error_text(exc))

    # Alongside the embedding model's warm-up; uvicorn binds the port only after both.
    reranker_warm = spawn_detached(_warm_local_reranker(), name="reranker-warm")
    if await _local_model_in_use(config_service):
        try:
            await model_manager.warmup(await _saved_local_model(config_service) or fallback_embedding_model())
            logger.info("Default embedding model ready")
        except Exception as exc:
            logger.error(
                "Failed to warm up default embedding model (will retry on first request): %s",
                error_text(exc),
            )
    else:
        logger.info(
            "Skipping default embedding model warm-up: no local embedding is "
            "configured (it loads on the first request that needs it)"
        )

    await reranker_warm

    reaper: asyncio.Task | None = None
    if MODEL_IDLE_SECONDS > 0 or OTHER_MODEL_IDLE_SECONDS:
        reaper = spawn_detached(model_manager.run_idle_reaper(), name="embedding-idle-reaper")

    if config_service is not None:
        await plugin_host.start(config_service=config_service, logger=logger)

    yield

    logger.info("Shutting down embedding server")
    if reaper is not None:
        reaper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reaper
    await plugin_host.stop()
    if config_service is not None:
        try:
            await config_service.close()
        except Exception as exc:
            logger.error("Error closing configuration service: %s", error_text(exc))


from app.api.middlewares.request_context import RequestContextMiddleware


async def _invalid_ai_mode_env(request: Request, exc: InvalidAiModeEnv) -> JSONResponse:
    """A deployment floor that names no mode: no model is named or served for it, and the answer says why."""
    logger.error("embedding_server.invalid_ai_mode_env", extra={"reason_code": exc.reason_code})
    return JSONResponse(
        status_code=503,
        content={"status": "unhealthy", "error": str(exc), "reason_code": exc.reason_code,
                 "timestamp": get_epoch_timestamp_in_ms()},
    )


app = FastAPI(
    title="Embedding Server API",
    description="OpenAI-compatible API for local dense embedding models",
    version="1.0.0",
    lifespan=lifespan,
    exception_handlers={RequestValidationError: input_free_422, InvalidAiModeEnv: _invalid_ai_mode_env},
)

# Size caps: refuse before the body is buffered. The indexing client sends at
# most ~100k characters per request; the item cap matches the OpenAI limit.
app.add_middleware(
    BodyLimitMiddleware,
    limits={"/v1/embeddings": MAX_EMBEDDING_REQUEST_BYTES, "/v1/rerank": MAX_EMBEDDING_REQUEST_BYTES},
)

_server_key = functools.cache(deployment_embedding_server_key)


class ServerKeyMiddleware:
    """Every route but ``/health`` takes the bearer key its callers derive from ``SECRET_KEY``. Raw ASGI, so a call
    without it is refused before its body is read, and a route added later is covered without opting in."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and scope.get("path") != "/health":
            expected = _server_key()
            sent = [value for name, value in scope.get("headers") or [] if name.lower() == b"authorization"]
            if expected is None or len(sent) != 1 or not hmac.compare_digest(sent[0], f"Bearer {expected}".encode()):
                await JSONResponse(
                    {"detail": "Missing or invalid credentials"}, status_code=401, headers={"WWW-Authenticate": "Bearer"},
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(ServerKeyMiddleware)

# Trace context — outermost.
app.add_middleware(RequestContextMiddleware)

# Plug-ins (app.plugins_manifest) add their request middleware here; started and stopped in lifespan.
plugin_host = load_plugins("embedding_service")
plugin_host.install(app)


PRECISION_HEADER = "X-Embedding-Precision"
PRECISION_FALLBACK_HEADER = "X-Embedding-Precision-Fallback"


def _precision_fields(decision: PrecisionDecision | None) -> dict[str, Any]:
    known = isinstance(decision, PrecisionDecision)
    return {
        "precision": decision.precision if known else None,
        "quantizer_version": decision.quantizer_version if known else None,
        "precision_reason": decision.reason if known else None,
        "precision_intent": decision.intent if known else None,
        "precision_fallback": decision.fallback if known else None,
    }


@app.get("/health")
async def health_check() -> JSONResponse:
    try:
        loaded = model_manager.list_loaded_models()
        # The server answers once its lifespan startup has finished; a model
        # that is not loaded yet (or was unloaded when idle) loads on demand.
        status = "healthy"
        return JSONResponse(
            status_code=200,
            content={
                "status": status,
                "loaded_models": loaded,
                "default_model": fallback_embedding_model(),
                **_precision_fields(precision_selector.decision),
                "cpu": {
                    "effective_cpus": effective_cpu_count(),
                    "source": effective_cpu_source(),
                    "max_concurrent_embeddings": MAX_CONCURRENT_EMBEDDINGS,
                },
                "encode_gate": model_manager.encode_gate_stats(),
                "reranker": {"model": CPU_RERANKER_MODEL, "state": local_reranker.state(CPU_RERANKER_MODEL)},
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )
    except InvalidAiModeEnv:
        raise
    except Exception:
        logger.exception("Health check failed")
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "error": "Health check failed",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )


def _next_precision() -> str | None:
    decision = precision_selector.decision
    return decision.precision if isinstance(decision, PrecisionDecision) else None


def _intent_of_decision() -> str:
    return precision_selector.intent(getattr(model_manager, "_device", "cpu"))


@app.get("/v1/models")
async def list_models() -> ModelListResponse:
    created = int(time.time())
    models = [
        ModelListItem(
            id=name, created=created, max_seq_length=model_manager.max_seq_length(name),
            prompt_tokens=model_manager.prompt_tokens(name),
            precision_next=_next_precision(),
            **_precision_fields(model_manager.precision_of(name)),
        )
        for name in model_manager.list_loaded_models()
    ]
    if not models:
        models.append(
            ModelListItem(
                id=fallback_embedding_model(), created=created,
                precision_intent=_intent_of_decision(), precision_next=_next_precision(),
            )
        )
    return ModelListResponse(data=models)


@app.post("/prepare-model")
async def prepare_model(request: PrepareModelRequest) -> JSONResponse:
    """Kick off a non-blocking model load/download and return its status.

    Callers (the Node.js config manager) poll ``GET /download-progress`` for
    progress instead of blocking a single request on a multi-GB download,
    which is what previously tripped health-check and axios timeouts.
    """
    if ALLOWED_MODELS is not None and request.model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=403,
            detail=f"Model '{request.model}' is not in the server's allowed model list.",
        )
    if request.trust_remote_code and not ALLOW_REMOTE_CODE:
        raise HTTPException(
            status_code=403,
            detail=(
                "trust_remote_code is disabled on this server. "
                "Set environment variable EMBEDDING_SERVER_ALLOW_REMOTE_CODE=true to enable it."
            ),
        )

    status = model_manager.start_prepare(
        request.model, trust_remote_code=request.trust_remote_code
    )
    return JSONResponse(
        status_code=202,
        content={"model": request.model, **status.to_dict()},
    )


@app.get("/download-progress/{model_name:path}")
async def download_progress(model_name: str) -> JSONResponse:
    import urllib.parse

    decoded_name = urllib.parse.unquote(model_name)
    status = model_manager.get_download_status(decoded_name)
    if status is None:
        return JSONResponse(
            status_code=200,
            content={
                "model": decoded_name,
                "status": "ready" if model_manager.is_ready(decoded_name) else "not_found",
                "progress": 100.0 if model_manager.is_ready(decoded_name) else 0.0,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "error": None,
            },
        )
    return JSONResponse(
        status_code=200,
        content={"model": decoded_name, **status.to_dict()},
    )


def _precision_headers(decision: object) -> dict[str, str]:
    """Which weights computed these vectors: absent when the model reports none (a plain fp32 load of an older build)."""
    if not isinstance(decision, PrecisionDecision):
        return {}
    headers = {PRECISION_HEADER: decision.precision}
    if decision.fallback:
        headers[PRECISION_FALLBACK_HEADER] = "1"
    return headers


@app.post("/v1/embeddings")
async def create_embeddings(
    request: EmbeddingRequest,
    http_request: Request,
    x_embedding_priority: Annotated[str | None, Header()] = None,
    x_parse_class: Annotated[str | None, Header()] = None,
) -> EmbeddingResponse:
    # --- server-side policy checks (fail fast, before any I/O) ---
    if ALLOWED_MODELS is not None and request.model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=403,
            detail=f"Model '{request.model}' is not in the server's allowed model list.",
        )
    if request.trust_remote_code and not ALLOW_REMOTE_CODE:
        raise HTTPException(
            status_code=403,
            detail=(
                "trust_remote_code is disabled on this server. "
                "Set environment variable EMBEDDING_SERVER_ALLOW_REMOTE_CODE=true to enable it."
            ),
        )

    texts = _normalize_input(request.input)
    encoding_format = request.encoding_format or "float"
    witness: dict[str, Any] = {}

    try:
        vectors = await model_manager.encode(
            request.model,
            texts,
            trust_remote_code=request.trust_remote_code,
            priority=EncodePriority.from_header(x_embedding_priority),
            should_stop=http_request.is_disconnected,
            **({"parse_class": x_parse_class} if x_parse_class is not None else {}),
            witness=witness,
        )
    except EncodeAbandoned:
        # Nobody is reading this; 499 is the conventional "client closed request".
        raise HTTPException(status_code=499, detail="Client closed request") from None
    except AdmissionTimeout:
        # The node is busy, not broken: no member tokens came free in time. The client treats a 429 with Retry-After as
        # backpressure (its own bounded retry), not as a failure that feeds retry counts and circuit breakers.
        raise HTTPException(
            status_code=429,
            detail="Embedding capacity is busy; retry shortly.",
            headers={"Retry-After": str(EMBED_BACKPRESSURE_RETRY_AFTER_SECONDS)},
        ) from None
    except ModelMissingOffline as exc:
        # Already logged where the load failed (ai_mode.model_missing, with the cause's stack). Still a 500, not a
        # 503: clients retry a 503, and no retry helps until an operator fetches the model. The answer says how.
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Embedding failed for model=%s", request.model)
        raise HTTPException(
            status_code=500,
            # Not the exception text: it can quote the input. logger.exception above keeps it.
            detail="Failed to generate embeddings",
        ) from exc

    token_estimate = sum(max(1, len(t.split()) * 4 // 3) for t in texts)
    data = [
        EmbeddingData(
            embedding=_format_embedding_vector(vec, encoding_format),
            index=i,
        )
        for i, vec in enumerate(vectors)
    ]
    return JSONResponse(
        EmbeddingResponse(
            data=data,
            model=request.model,
            usage=EmbeddingUsage(
                prompt_tokens=token_estimate,
                total_tokens=token_estimate,
            ),
        ).model_dump(),
        headers=_precision_headers(witness.get("decision")),
    )


local_reranker = LocalReranker()


@app.post("/v1/rerank")
async def rerank(request: RerankRequest) -> RerankResponse:
    """Scores each document against the query with a local cross-encoder; most relevant first."""
    if ALLOWED_MODELS is not None and request.model not in ALLOWED_MODELS:
        raise HTTPException(status_code=403, detail="This model is not in the server's allowed model list.")
    if request.model in RERANKABLE_MODELS and local_reranker.state(request.model) in ("loading", "not_loaded"):
        # A load takes seconds, more than the caller's rerank time: answer now and load in the background. After a
        # failed load the call below tries again and fails as before.
        local_reranker.start_loading(request.model)
        raise HTTPException(
            status_code=503, detail="The reranker is loading.", headers={RERANKER_STATE_HEADER: "loading"},
        )
    try:
        scores = await local_reranker.scores(request.model, request.query, request.documents)
    except ValueError:
        raise HTTPException(status_code=404, detail="This server does not run that reranker.") from None
    except Exception as exc:
        # No exception text: it can quote the documents.
        logger.error("rerank.failed", extra={"error_class": type(exc).__name__, "documents": len(request.documents)})
        raise HTTPException(status_code=500, detail="Reranking failed.") from None
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    if request.top_n is not None:
        order = order[: request.top_n]
    return RerankResponse(
        model=request.model, results=[RerankResult(index=i, relevance_score=scores[i]) for i in order],
    )


@app.post("/v1/tokenize")
async def tokenize(request: EmbeddingRequest) -> TokenizeResponse:
    """Token counts under the model's own tokenizer, so a caller can size its inputs exactly."""
    if ALLOWED_MODELS is not None and request.model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=403,
            detail=f"Model '{request.model}' is not in the server's allowed model list.",
        )
    if request.trust_remote_code and not ALLOW_REMOTE_CODE:
        raise HTTPException(status_code=403, detail="trust_remote_code is disabled on this server.")
    texts = _normalize_input(request.input)
    if len(texts) > TOKENIZE_MAX_ITEMS or sum(len(t) for t in texts) > TOKENIZE_MAX_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"Send at most {TOKENIZE_MAX_ITEMS} texts and {TOKENIZE_MAX_CHARS} characters at a time.",
        )
    counts = await model_manager.count_tokens(
        request.model, texts, trust_remote_code=request.trust_remote_code,
    )
    return TokenizeResponse(model=request.model, counts=counts)


def run(
    host: str | None = None,
    port: int | None = None,
    reload: bool = False,
) -> None:
    # Only processes in this container call the embedding server, and every call is model work for whoever reaches it.
    host = host or bind_host("127.0.0.1")
    resolved_port = port if port is not None else bind_port(EMBEDDING_SERVER_PORT, "EMBEDDING_SERVER_PORT")
    uvicorn.run(
        "app.embedding_main:app",
        host=host,
        port=resolved_port,
        log_level="info",
        reload=reload,
    )


if __name__ == "__main__":
    run(reload=False)
