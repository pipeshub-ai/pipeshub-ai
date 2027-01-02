"""VectorStore transformer — provider-agnostic indexing pipeline.

Indexing strategy
-----------------
1. Obtain dense embeddings from the configured embedding model.
2. Compute BM25 sparse vectors via SparseEmbedder *only* when the provider declares
   ``capabilities.supports_sparse_vectors == True`` (Qdrant and pgvector).
3. Always store ``page_content`` as plain text in each VectorPoint payload so
   that server-side text-search providers (Redis, OpenSearch) can use it for
   their lexical leg.
4. Upsert all points in batches via ``await vector_db_service.upsert_points()``.

No LangChain QdrantVectorStore is imported or used.
"""

import asyncio
import codecs
import concurrent.futures
import contextlib
import contextvars
import hashlib
import inspect
import json
import logging
import math
import os
import re
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, List, Optional, Tuple

import numpy as np
import openai
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from app import platform_events
from app.config.constants.ai_models import TOKENIZE_MAX_CHARS, TOKENIZE_MAX_ITEMS
from app.config.constants.arangodb import CollectionNames, EventTypes
from app.connectors.core.constants import ConnectorStateKeys
from app.core.org_context import (
    MissingOrgContext,
    current_or_system,
    for_org,
)
from app.exceptions.indexing_exceptions import (
    ChunkingError,
    DocumentProcessingError,
    EmbeddingError,
    EmbeddingModelUnavailableError,
    EmbeddingNotConfiguredError,
    IndexingError,
    VectorStoreError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import (
    Block,
    BlockGroup,
    BlocksContainer,
    BlockSubType,
    BlockType,
    DataFormat,
    GroupSubType,
    SemanticMetadata,
)
from app.models.entities import Record
from app.modules.code_graph.connectors import (
    is_repo_doc_file,
    is_repo_file_without_points,
)
from app.modules.indexing import keep_old_copy
from app.modules.indexing.deleted_org import org_deleted
from app.modules.indexing.embed_resume import (
    EMBED_DELIVERY_ID,
    EMBED_DIGEST,
    EMBED_DONE,
    EMBED_KEY,
    EMBED_REV,
    EMBED_SECONDS,
    EMBED_STARTED_MS,
    EMBED_TOTAL,
    EMBED_UNCOUNTED,
    EMBED_VRID,
    POINT_KEY,
    POINT_PRECISION,
    POINT_REV,
    EmbedAttempt,
    current_attempt,
    digest_of,
    fresh_vrid_token,
    is_fresh_vrid,
)
from app.modules.indexing.record_progress import carried_counters, current_progress
from app.modules.indexing.stray_sweep import (
    BLOCK_ID_FIELD,
    sweep_enabled,
    sweep_max_points,
    sweep_stray_points,
)
from app.modules.parsers.link_text import anchor_text_only
from app.modules.parsers.table_titles import table_titles
from app.modules.parsers.text_splitting import detect_language, split_into_sentences
from app.modules.pipeline.leases import LeaseLost, RecordBusy
from app.modules.transformers import embed_admission
from app.modules.transformers.block_context import block_contexts
from app.modules.transformers.code_units import (
    RESIDUE_UNIT_KIND,
    SYMBOL_UNIT_KIND,
    _pieces,
    class_header_unit,
    code_units,
    group_members,
    residue_pieces,
)
from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.modules.transformers.transformer import TransformContext, Transformer
from app.modules.transformers.vector_budget import (
    ids_extra_bytes,
    membership_id_count,
    point_charge,
    sparse_extra_bytes,
)
from app.services.embeddings.multimodal.config import MultimodalProviderConfig
from app.services.embeddings.multimodal.interface import ImageEmbeddingResult
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.llm_gateway import wire
from app.services.llm_gateway.embedding_gateway import (
    EmbeddingGateway,
    charge_failed_attempt,
    get_embedding_gateway,
    retry_after_of,
)
from app.services.llm_gateway.limiter import Reservation, ReservationHold
from app.services.llm_gateway.rate_bucket import RepackNeeded
from app.services.messaging.backpressure import get_default_backpressure_coordinator
from app.services.messaging.config import Topic, messaging_env
from app.services.messaging.consumer_concurrency import RecordLeaseHeld
from app.services.messaging.error_classifier import format_exception_chain
from app.services.messaging.precision_flip import FenceMoved, PrecisionFlip
from app.services.permissions.mode import scope_fields_enabled
from app.services.resource_governor.feedback import get_default_downstream_feedback
from app.services.spend_guard.retry_policy import RetryKind
from app.services.vector_db import membership_seq
from app.services.vector_db.collection_epoch import POINT_EPOCH, Fence
from app.services.vector_db.collection_locator import VirtualRecordCollectionLocator
from app.services.vector_db.collection_pin import IMAGE_TAG, CollectionPinStore
from app.services.vector_db.collection_registry import (
    CollectionRegistry,
    sets_ollama_dimension,
)
from app.services.vector_db.const.const import (
    CONTENT_REV_FIELD,
    VIRTUAL_RECORD_ID_FIELD,
)
from app.services.vector_db.errors import PartialResult, VectorsNotFetchable
from app.services.vector_db.filters import OrgRequired, org_for_filter
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.membership import (
    STALE_SCOPE,
    BoundMembership,
    current_bound,
    mark_scope_stale,
    reset_membership_context,
    resolve_virtual_record_state,
    scope_fields_for_state,
    scope_org_id,
    set_membership_context,
    sync_vector_membership,
    vector_point_payload,
)
from app.services.vector_db.models import (
    SparseVector,
    VectorChunkPayload,
    VectorPoint,
)
from app.services.vector_db.precision_guard import (
    UNCONFIRMED_WRITE,
    PrecisionGuard,
)
from app.services.vector_db.search_retry import store_unavailable
from app.services.vector_db.sparse_embeddings import SparseEmbedder
from app.services.vector_db.strategy import RecordContext
from app.utils.aimodels import (
    AMBIENT_MULTIMODAL_PROVIDERS,
    INDEXING_SDK_RETRIES,
    EmbeddingProvider,
    _ambient_cloud_credentials_allowed,
    configured_region,
    embedding_client_key,
    is_local_cpu_embedding_provider,
    rate_limit_of,
    served_on_gpu,
)
from app.utils.embedding_gate import BulkGate, GateFailFast
from app.utils.embedding_retry import (
    is_retriable_embedding_error,
    retry_delay_seconds,
    signal_backpressure_if_rate_limited,
)
from app.utils.embedding_server_client import EmbeddingServerEmbeddings
from app.utils.error_class import error_text, innermost_type, log_failure, mark_error
from app.utils.image_utils import normalize_image_to_base64
from app.utils.indexing_timing import note, note_embed_started, stage
from app.utils.llm import (
    LLMUnavailableError,
    ModelNotAllowedError,
    build_embeddings,
    build_multimodal_embeddings,
    load_ai_models,
    require_embeddings_placement,
)
from app.utils.model_call_events import embedding_call
from app.utils.openai_hosts import is_openai_api_url
from app.utils.precision_witness import get_precision_witness
from app.utils.threaded import to_thread_in, to_thread_timed_from_start

# A record re-keyed from random block ids reads this many old blocks' points per query and this many points per page.
_REKEY_BLOCKS_PER_READ = 100
_REKEY_PAGE = 500
# Records whose stray sweep stopped at its bound, with where to resume (per process; losing it only restarts that record's sweep).
_SWEEP_RESUME_RECORDS = 2048
# Bound on the graph read that names the connector of a queued membership sync.
_CONNECTOR_READ_TIMEOUT_S = 5.0
if TYPE_CHECKING:
    from app.modules.pipeline.leases import LeaseHandle, RecordLeases
    from app.modules.pipeline.publisher import DeferredPublisher

RECORD_SUMMARY_BLOCK_ID_SUFFIX = "_summary"
CODE_RESIDUE_BLOCK_ID_SUFFIX = "_code_residue"

# Point ids are derived from what a point represents rather than minted per
# write, so a retried or partially applied upsert overwrites its own points
# instead of leaving duplicates beside them.
_POINT_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "pipeshub:vector-point")


def embed_key(provider: str | None, model: str | None, size: int | None, *, multimodal: bool, sparse: bool) -> str:
    """The ``metadata.embedKey`` a point written by this embedding setup carries."""
    parts = (
        provider or "",
        model or "",
        str(size),
        str(bool(multimodal)),
        SparseEmbedder.__name__ if sparse else "",
        _point_policy(),
        str(_rows_per_point()),
        str(_max_row_points_per_table()),
        # Only under W, so the key of every other policy, and the resume of a run it describes, stays as it was.
        *((str(_sentence_points_per_block()),) if _point_policy() == "W" else ()),
        # The weights are not part of it, and must not be: the key is fixed for the whole attempt and every retry of
        # it, and what a batch comes back with is known only after the first one. One precision per index is held by
        # the pin, checked in front of every write, and points of another one are removed at the end of a record,
        # so no point a resume would keep can be of a precision other than the index's.
    )
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def deterministic_point_id(metadata: dict[str, object], page_content: str, fence: Fence | None = None) -> str:
    """Stable id for the point *metadata*/*page_content* becomes.

    Keyed on (virtual record, block, kind, text): the same point written twice
    gets one id, while every piece of one block keeps its own. Whole-block,
    group and summary points are not one per block -- `_bounded_documents`
    splits an over-long table, row or SQL text into several pieces sharing one
    metadata. An edited block is not overwritten in place by id; every write
    path deletes the block's stored points first.

    With *fence* (the epoch the batch was accepted under) the id is also specific to that epoch once the collection
    has been reset, so a batch that outlived a reset cannot replace what a later batch wrote for the same chunk.

    Missing identity still hashes canonical metadata and text so a retry
    overwrites the same point instead of inserting a duplicate.
    """
    virtual_record_id = metadata.get("virtualRecordId")
    block_id = metadata.get("blockId")
    if not virtual_record_id or not block_id:
        canonical = json.dumps(metadata, sort_keys=True, default=str, separators=(",", ":"))
        name = f"anon|{canonical}|{page_content}"
    else:
        is_sub_chunk = (
            metadata.get("isBlock") is False
            and not metadata.get("isBlockGroup")
            and not metadata.get("isRecordSummary")
        )
        kind = "chunk" if is_sub_chunk else "unit"
        name = f"{virtual_record_id}|{block_id}|{kind}|{page_content}"
    base = str(uuid.uuid5(_POINT_ID_NAMESPACE, name))
    return fence.point_id(base) if fence is not None else base


def _attempt_rev(virtual_record_id: str | None) -> str | None:
    """The content revision this run writes the points of *virtual_record_id* for, when the run knows it (an attempt of a kind whose
    stored blocks are the whole content); None otherwise, and the points' revision field is then left as it is."""
    attempt = current_attempt()
    if attempt is None or not attempt.eligible or not attempt.rev or attempt.vrid != virtual_record_id:
        return None
    return attempt.rev


# A kept point's stored fields that follow its block's place in the record and the revision written.
_KEPT_POINT_FIELDS = [BLOCK_ID_FIELD, "metadata.blockIndex", "metadata.blockGroupIndex", CONTENT_REV_FIELD]

_DEFAULT_DOCUMENT_BATCH_SIZE = 50
# Residue units read back per scroll page when checking which records already have them.
_RESIDUE_UNIT_SCAN_PAGE = 500


def _resolve_batch_concurrency(env_value: str | None, *, default: int = 5) -> int:
    """Parse EMBEDDING_BATCH_CONCURRENCY, rejecting values below 1.

    asyncio.Semaphore(0) is locked from creation — every remote embedding
    batch would hang forever at `async with semaphore` instead of failing
    visibly, so reject this at configuration time rather than at first use.
    """
    limit = int(env_value) if env_value else default
    if limit < 1:
        raise ValueError(f"EMBEDDING_BATCH_CONCURRENCY must be >= 1, got {limit}")
    return limit


# Bounds concurrent remote-embedding batch calls per record (the local-CPU
# path is sequential and unaffected — see use_local_sequential below).
# Tunable via EMBEDDING_BATCH_CONCURRENCY since it interacts with
# EMBEDDING_SERVER_MAX_CONCURRENCY: too high here just queues on the server.
_DEFAULT_CONCURRENCY_LIMIT = _resolve_batch_concurrency(os.getenv("EMBEDDING_BATCH_CONCURRENCY"))
_LOCAL_CPU_DOCUMENT_BATCH_SIZE = 20

# A batch is bounded by characters as well as document count: one Document is
# anywhere from a single sentence to a whole text block capped only by
# text_splitting.MAX_TEXT_BLOCK_CHARS (50k), or an uncapped code symbol. Sized
# by count alone, the same "batch of 50" carries ~2KB on one record and
# megabytes on the next, and no fixed per-batch timeout can hold for both.
# The remote budget also keeps a batch under langchain_openai's
# MAX_TOKENS_PER_REQUEST, above which it silently splits one aembed_documents
# call into several *sequential* HTTP requests inside that one timeout.
_DEFAULT_DOCUMENT_BATCH_CHARS = 100_000
# Document metadata key for text that feeds the sparse (keyword) vector only.
_SPARSE_EXTRA = "_sparseExtra"
# Document metadata key for the line (block_context) embedded, dense and sparse, ahead of the text. Never stored.
_INDEX_CONTEXT = "_indexContext"
_INDEX_ONLY_KEYS = frozenset({_SPARSE_EXTRA, _INDEX_CONTEXT})
# Code units carry their own context line; SQL and summaries name their subject.
_CONTEXT_TYPES = frozenset({BlockType.TEXT.value, BlockType.TABLE_ROW.value, BlockType.TABLE.value, BlockType.IMAGE.value})
_CONTEXT_MAX_TOKENS = 64
_LOCAL_CPU_DOCUMENT_BATCH_CHARS = 40_000

# OpenAI and Azure OpenAI batches are bounded by tokens instead of by document
# count. Records are mostly many small documents (every sentence of a long
# block is embedded on its own as well as the block), so the 50-document cap,
# not the size budget, decided how many requests a record made: a typical pull
# request's diffs came to about 11 requests of roughly 1,000 tokens each.
# These two providers take far larger requests (langchain_openai packs up to
# 1,000 inputs per request for OpenAI and 2,048 for Azure, within 300k
# tokens), and their tokenizer is the one ``_token_len`` counts with.
# The budget is about what the 100k-character cap allowed for prose, so the
# largest request is no bigger than before; only small documents pack tighter.
# Fewer requests also means fewer vector upserts and record-presence checks,
# which run once per batch.
_TOKEN_BATCHED_EMBEDDING_PROVIDERS = frozenset({
    EmbeddingProvider.OPENAI.value,
    EmbeddingProvider.AZURE_OPENAI.value,
})
_TOKEN_BATCH_MAX_DOCUMENTS = 1000
_TOKEN_BATCH_MAX_TOKENS = 25_000

# One positive answer to "does the record still exist" covers the batches of
# that record starting within this many seconds. Each check is a graph read on
# the indexing loop (about 1 ms of driver CPU on Neo4j), and a large record
# runs one per batch: 160 for 8,000 blocks remotely, 400 on local CPU. A record
# deleted inside the window costs at most that much extra embedding; its
# points are still removed by _cleanup_orphaned_embeddings_if_needed.
_RECORD_PRESENCE_MAX_AGE_S = 2.0
# Points per flush, flushes in flight per record, how long a partial buffer waits for company, and how long the completion check
# polls for points the store has not shown yet. A value that is not a number in range is an error naming the variable, never a
# silent default; 0 is accepted only where it means something (no linger timer, no polling).
def _write_knob(name: str, default: float, *, minimum: float, maximum: float | None = None, whole: bool = True) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw) if whole else float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"at least {minimum:g}" if maximum is None else f"between {minimum:g} and {maximum:g}"
        raise ValueError(f"{name} must be {bound}, got {raw!r}")
    return value


_WRITE_BATCH_POINTS = int(_write_knob("VECTOR_WRITE_BATCH_POINTS", 500, minimum=1, maximum=500))
_WRITE_INFLIGHT = int(_write_knob("VECTOR_WRITE_INFLIGHT", 2, minimum=1))
_WRITE_LINGER_S = _write_knob("VECTOR_WRITE_LINGER_MS", 1000, minimum=0) / 1000.0  # 0: no timer, a partial buffer leaves at drain or under pressure
_WRITE_VERIFY_DEADLINE_S = _write_knob("VECTOR_WRITE_VERIFY_DEADLINE_S", 2.0, minimum=0, whole=False)  # 0: one read, no polling

# Ids per existence request: bounds the request on every backend (one mget, one pipeline, one query).
_EXISTENCE_CHUNK = 500


_CONFIG_SAFETY_NET_SECONDS = 300.0


def _config_max_age(raw: str | None) -> float:
    try:
        value = float(raw) if raw is not None else _CONFIG_SAFETY_NET_SECONDS
    except ValueError:
        return _CONFIG_SAFETY_NET_SECONDS
    return value if value > 0 else _CONFIG_SAFETY_NET_SECONDS


#: A safety net, not the way a change is noticed (the configuration service's change event is): the longest the embedding settings
#: are taken as unchanged without a look, for a change event that never arrived (the subscription is down). ``EMBED_CONFIG_MAX_AGE_SECONDS``, default 300.
EMBED_CONFIG_MAX_AGE_SECONDS = _config_max_age(os.getenv("EMBED_CONFIG_MAX_AGE_SECONDS"))

# Blocks are already capped at this size by the parsers (text_splitting.MAX_TEXT_BLOCK_CHARS),
# but connector-authored blocks can bypass that path — guard defensively here too.
_MAX_BLOCK_CHARS_FOR_SENTENCE_SPLIT = 50_000
_OVERSIZED_CHUNK_SIZE = 1500
_OVERSIZED_CHUNK_OVERLAP = 200
_LANGUAGE_DETECTION_SAMPLE_CHARS = 2000
_DEFAULT_SENTENCE_EMBED_MIN_WORDS = 100

# How a record's text becomes points (``EMBED_POINT_POLICY``):
#   A (default) sentence points plus the block, one point per table row.
#   B           one point per text block, no sentence points.
#   C           B, and ``EMBED_TABLE_ROWS_PER_POINT`` table rows per point.
#   W           A, with at most ``EMBED_SENTENCE_POINTS_PER_BLOCK`` sentence
#               points a block: the sentences of a block with more are packed
#               into that many windows.
_POINT_POLICY_ENV = "EMBED_POINT_POLICY"
_ROW_GROUP_META = "_rowGroup"
# Policies that cut a block to the model's window instead of splitting it into sentences.
_BLOCK_POLICIES = ("B", "C")
def _point_policy() -> str:
    p = os.getenv(_POINT_POLICY_ENV, "A").strip().upper()
    return p if p in ("A", "B", "C", "W") else "A"


_DEFAULT_SENTENCE_POINTS_PER_BLOCK = 32


def _sentence_points_per_block() -> int:
    return _env_positive_int("EMBED_SENTENCE_POINTS_PER_BLOCK", _DEFAULT_SENTENCE_POINTS_PER_BLOCK)


# Under A, a block with more sentences than this has them packed into this many windows (``_sentence_windows``)
# rather than one point each: a log or flattened list of thousands of fragments is otherwise thousands of points.
_DEFAULT_SENTENCE_POINTS_CAP = 256


def _sentence_points_cap() -> int:
    return _env_positive_int("EMBED_SENTENCE_POINTS_CAP", _DEFAULT_SENTENCE_POINTS_CAP)


def _sentence_windows(sentences: list[str], max_points: int) -> list[str]:
    """Policy W: a long block's *sentences* as at most *max_points* points. A block with no more sentences
    than that keeps a point per sentence, as under A; a longer one has its consecutive sentences packed
    into that many windows of about equal length.

    On staging, 85% of A's points are sentence points, median 33 characters, from blocks with a median of
    62 of them (lists, logs and forms flattened to text split into fragments). Packing every block's
    sentences into windows of 300 characters cut points 2.7x but dropped long-block sentence hit@1 from
    0.91 to 0.75: a window dilutes the sentence a query matches. A budget leaves the blocks with few
    sentences exactly as A, and packs hardest where the fragments are most numerous and shortest.
    """
    if len(sentences) <= max_points:
        return sentences
    parts = [s.strip() for s in sentences]
    total = sum(len(p) + 1 for p in parts)
    # A sentence goes to the window its first character falls in, of max_points equal spans of the text,
    # so windows come out about equal, never more than max_points, and no sentence is split.
    windows: list[list[str]] = []
    slot, at = -1, 0
    for part in parts:
        here = at * max_points // total
        if here != slot:
            windows.append([])
            slot = here
        windows[-1].append(part)
        at += len(part) + 1
    return [" ".join(w) for w in windows]


@dataclass(frozen=True)
class _Window:
    """How long one point may be, and how to count it.

    ``count`` is the embedding model's own tokenizer (through the embedding
    server); None means cl100k, which is what hosted providers get.
    """
    limit: int
    count: Callable[[list[str]], list[int]] | None = None


# bge read at most 2.13 times the cl100k count on the worst text measured (Russian, code).
_WORST_CASE_TOKEN_RATIO = 2.13
_tokenize_unavailable = False
# Fewest tokens of text a window must have room for; below this no useful point can be cut.
_MIN_TEXT_TOKENS = 16


def _tokenize_chunks(texts: list[str]) -> Iterator[list[str]]:
    """*texts* in requests the server accepts: at most TOKENIZE_MAX_ITEMS texts and
    TOKENIZE_MAX_CHARS characters each (one text longer than that goes alone)."""
    chunk: list[str] = []
    chars = 0
    for t in texts:
        if chunk and (len(chunk) >= TOKENIZE_MAX_ITEMS or chars + len(t) > TOKENIZE_MAX_CHARS):
            yield chunk
            chunk, chars = [], 0
        chunk.append(t)
        chars += len(t)
    if chunk:
        yield chunk


def _ask_chunk(ask_server: Callable[[list[str]], list[int]], chunk: list[str]) -> list[int]:
    try:
        return ask_server(chunk)
    except openai.APIStatusError as exc:
        if exc.status_code != 413 or len(chunk) < 2:
            raise
        # The client sent more than the server takes: a bug in the limits, not a reason
        # to give up exact counts.
        _module_logger.error("Embedding server refused %d texts as too large; splitting", len(chunk))
        mid = len(chunk) // 2
        return _ask_chunk(ask_server, chunk[:mid]) + _ask_chunk(ask_server, chunk[mid:])


def _server_counts(
    ask_server: Callable[[list[str]], list[int]], texts: list[str], overhead: int = 0,
) -> list[int]:
    """Model token counts from the embedding server.

    A server without ``/v1/tokenize`` (404 or 405: an older image, or another
    OpenAI-compatible server) switches this process for good, with one warning,
    to the cl100k count scaled by the worst measured ratio. Any other failure
    (a 5xx, a timeout) uses that count for this call only; the next call asks
    the server again.
    """
    global _tokenize_unavailable  # noqa: PLW0603
    if not _tokenize_unavailable:
        try:
            return [n for chunk in _tokenize_chunks(texts) for n in _ask_chunk(ask_server, chunk)]
        except openai.OpenAIError as exc:
            if getattr(exc, "status_code", None) in (404, 405):
                _tokenize_unavailable = True
                _module_logger.warning(
                    "Embedding server has no token counting; windows are sized from "
                    "cl100k counts x %s from now on", _WORST_CASE_TOKEN_RATIO,
                )
            else:
                _module_logger.warning(
                    "Embedding server could not count tokens (%s); this call uses cl100k x %s",
                    error_text(exc), _WORST_CASE_TOKEN_RATIO,
                )
    return [math.ceil(_token_len(t) * _WORST_CASE_TOKEN_RATIO) + overhead for t in texts]


async def _model_window(embeddings: object) -> _Window | None:
    """The window of the local embedding model, or None for any other provider.

    Resolved under every policy: a repository's docs take B whatever ``EMBED_POINT_POLICY`` says.
    shortcut: hosted providers expose neither a limit nor a tokenizer, so they
    use the ceiling (``PIPESHUB_EMBED_TOKEN_LIMIT``, default 8191) counted with
    cl100k; set that variable for a hosted model with a smaller window.
    """
    ask = getattr(embeddings, "max_input_tokens", None)
    if not inspect.iscoroutinefunction(ask):
        return None
    limit = await ask()
    if not isinstance(limit, int) or limit <= 0:
        return None
    limit = min(limit, _embed_token_ceiling())
    overhead = getattr(embeddings, "prompt_tokens", 0)
    overhead = overhead if isinstance(overhead, int) else 0
    if limit - overhead < _MIN_TEXT_TOKENS:
        raise EmbeddingNotConfiguredError(
            f"Embedding model {getattr(embeddings, 'model', 'unknown')!r} leaves {limit - overhead} tokens "
            f"for text: its input limit is {limit} and its default prompt takes {overhead} "
            f"(at least {_MIN_TEXT_TOKENS} are needed). Use a model with a longer input or no default prompt.",
            details={"limit": limit, "prompt_tokens": overhead},
        )
    ask_server = embeddings.count_tokens
    # The model's default prompt is read in front of every input and counts against the limit.

    def count(texts: list[str]) -> list[int]:
        # A token covers at least one byte, so a text of limit - 2 - overhead bytes
        # or fewer fits without asking the server.
        sizes: list[int | None] = [
            n if (n := len(t.encode("utf-8")) + 2 + overhead) <= limit else None for t in texts
        ]
        todo = [t for t, n in zip(texts, sizes) if n is None]
        asked = iter(_server_counts(ask_server, todo, overhead) if todo else [])
        return [n if n is not None else next(asked) for n in sizes]

    return _Window(limit, count)


def _with_whole_tables(blocks: list, changed: set, *, any_deleted: bool) -> set:
    """Policy C: *changed* plus every row of each table that has a changed row.

    A group point holds several rows but is stored and deleted under its first
    row's id, so a changed row can only be replaced by re-grouping its table.
    A deleted row's table is not in *blocks*, so after any deletion every table
    is re-grouped.
    """
    rows = [b for b in blocks if str(getattr(b.type, "value", b.type)).lower() == BlockType.TABLE_ROW.value]
    tables = {b.parent_index for b in rows if any_deleted or b.id in changed}
    return changed | {b.id for b in rows if b.parent_index in tables}


def _row_group_meta(parent_index: object) -> dict:
    # Only C needs the table tag; A's and B's payload stays as it was.
    return {_ROW_GROUP_META: parent_index} if _point_policy() == "C" else {}


def _env_positive_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _rows_per_point() -> int:
    return _env_positive_int("EMBED_TABLE_ROWS_PER_POINT", 5)


def _max_row_points_per_table() -> int:
    return _env_positive_int("EMBED_MAX_TABLE_POINTS", 200)

# Safety-net timeouts — prevent any single step from blocking the pipeline forever.
# asyncio.to_thread / run_in_executor cannot actually kill the underlying thread on
# timeout, but the caller unblocks, releases semaphores, and the consumer can retry
# or skip the record.
# Run time only: the wait for a free thread in the shared executor is load, not the record's
# content, so it is bounded by the record budget instead (to_thread_timed_from_start).
_TEXT_PROCESSING_TIMEOUT_S = 300  # 5 min for sentence-splitting a full record

# Chunking a record and building its code units is pure-Python CPU work, which holds the GIL. Run
# in the default executor (up to 32 threads), a burst of large records chunked at once left the worker
# loop waiting seconds for the GIL. The GIL runs one of them at a time anyway, so two threads take as
# long in total and leave the loop its turn.
_RECORD_CPU = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="record-cpu")
# Two large files hold both for as long as they take to cut (about 3 s per MB), so small records have two that take
# nothing else: each of their steps is a fraction of a second. Two, as a step can wait on the embedding server's token count.
_SMALL_RECORD_CPU = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="record-cpu-small")
_SMALL_RECORD_CHARS = 50_000
_CHARS_PER_ITEM = 40  # what a block or document costs beside its text, so that many short ones are not a small record
# BM25 sparse vectors (Qdrant, pgvector), one call per embedding batch, are pure-Python too: bounded the same way,
# but on threads of their own, so a batch of a record already embedding never queues behind the chunking of records
# just started.
_SPARSE_CPU = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="sparse-cpu")

# Local CPU-served models (default/sentence-transformers/HF) are much slower per
# batch than hosted API embedding providers, so they get a much longer allowance.
_LOCAL_EMBEDDING_BATCH_TIMEOUT_S = 600  # 10 min per embedding batch on local CPU
_REMOTE_EMBEDDING_BATCH_TIMEOUT_S = 120  # 2 min per embedding batch via hosted API

# Attempts per batch. Bounds the blast radius of a transient provider failure to
# the batch rather than the record: without this one 429 or dropped connection
# discards the embeddings of every other batch already upserted for the record,
# which only a full re-index restores.
_EMBEDDING_BATCH_MAX_ATTEMPTS = 3


def _record_cpu(data: Iterable[object]) -> concurrent.futures.Executor:
    """The threads for one step of a record's CPU work, by the text or block data that step reads."""
    chars = 0
    for item in data:
        # A table row's data is a dict that holds its text.
        for text in item.values() if isinstance(item, dict) else (item,):
            chars += (len(text) if isinstance(text, str) else 0) + _CHARS_PER_ITEM
        if chars > _SMALL_RECORD_CHARS:
            return _RECORD_CPU
    return _SMALL_RECORD_CPU


def _code_step_data(blocks: Iterable[Block], class_groups: Iterable[BlockGroup], context: str) -> Iterator[object]:
    """What ``code_documents_for_record`` reads: the blocks, each class's signature and docstring, and the line that leads each unit."""
    for block in blocks:
        yield block.data
        yield _code_header(context, block)
    for group in class_groups:
        yield _code_header(context, group)
        meta = group.code_metadata
        yield {"signature": meta.signature, "docstring": meta.docstring} if meta else None


def _batch_documents_by_size(
    documents: List[Document], max_documents: int, max_chars: int
) -> List[Tuple[int, List[Document]]]:
    """Pack *documents* into ``(start_index, batch)`` pairs bounded by both limits.

    A single document over *max_chars* gets a batch to itself rather than being
    split or dropped — the provider's own context handling decides what to do
    with it, but it must not drag a batch of ordinary documents past the budget.
    ``start_index`` indexes into *documents* so batch failures stay locatable.
    """
    batches: List[Tuple[int, List[Document]]] = []
    current: List[Document] = []
    current_start = 0
    current_chars = 0

    for index, document in enumerate(documents):
        size = len(_indexed_text(document))
        if current and (
            len(current) >= max_documents or current_chars + size > max_chars
        ):
            batches.append((current_start, current))
            current = []
            current_start = index
            current_chars = 0
        current.append(document)
        current_chars += size

    if current:
        batches.append((current_start, current))
    return batches


def _is_openai_api(endpoint: str) -> bool:
    """True for no endpoint (the SDK's default) or OpenAI's own API host."""
    return not endpoint or is_openai_api_url(endpoint)


def _batch_documents_by_tokens(
    documents: list[Document], max_documents: int, max_tokens: int
) -> list[tuple[int, list[Document]]]:
    """Pack *documents* into ``(start_index, batch)`` pairs of at most
    *max_tokens* tokens and *max_documents* documents.

    The token-counted counterpart of ``_batch_documents_by_size``, with the
    same contract: order is kept, a single document over the budget gets a
    batch to itself, and ``start_index`` indexes into *documents*. Counting
    tokens is CPU work, so async callers should run this in a thread.
    """
    batches: list[tuple[int, list[Document]]] = []
    current: list[Document] = []
    current_start = 0
    current_tokens = 0

    for index, document in enumerate(documents):
        tokens = _token_len(_indexed_text(document))
        if current and (
            len(current) >= max_documents or current_tokens + tokens > max_tokens
        ):
            batches.append((current_start, current))
            current = []
            current_start = index
            current_tokens = 0
        current.append(document)
        current_tokens += tokens

    if current:
        batches.append((current_start, current))
    return batches


def _distinct_points(documents: list[Document]) -> list[Document]:
    """*documents* with one per point id, in the order each id first appears.

    The id follows the virtual record, block, kind and text, so a sentence repeated in a block is one point: the store
    keeps one copy of it (the last written), and embedding the others is waste. Copies share their payload.
    """
    return list({deterministic_point_id(d.metadata, d.page_content): d for d in documents}.values())


# _process_document_chunks plans fewer documents than this on the loop, and more in a _RECORD_CPU thread.
_INLINE_PLAN_MAX_DOCUMENTS = 64
# ... and fewer characters than this in all: 63 table rows near the embedding ceiling are not hashed and counted on the loop.
_INLINE_PLAN_MAX_CHARS = 16_000


def _plans_inline(documents: list[Document]) -> bool:
    """Whether the batches of *documents* are cheap enough to plan on the event loop."""
    return len(documents) < _INLINE_PLAN_MAX_DOCUMENTS and sum(len(_indexed_text(d)) for d in documents) < _INLINE_PLAN_MAX_CHARS


def _plan_batches(
    documents: list[Document],
    *,
    by_tokens: bool,
    max_documents: int,
    max_chars: int,
    cap_tokens: int | None = None,
    cap_documents: int | None = None,
    token_batch_documents: int = _TOKEN_BATCH_MAX_DOCUMENTS,
) -> list[tuple[int, list[Document]]]:
    """The embedding batches of *documents*, each point once. CPU work (an id per document, tokens): run it in a thread.

    *max_documents* and *max_chars* bound size batches only; token batches have their own limits
    (``_TOKEN_BATCH_MAX_DOCUMENTS``, ``_TOKEN_BATCH_MAX_TOKENS``). Under a rate limit, *cap_tokens* and *cap_documents* (from
    ``embed_admission.batch_caps``) bound a request to a fraction of the key's rate, and *token_batch_documents* is the document
    bound of a token batch.
    """
    documents = _distinct_points(documents)
    if cap_tokens is not None:
        return _batch_documents_by_tokens(
            documents, min(cap_documents or _TOKEN_BATCH_MAX_DOCUMENTS, token_batch_documents), min(cap_tokens, _TOKEN_BATCH_MAX_TOKENS)
        )
    if cap_documents is not None:
        return _batch_documents_by_size(documents, min(max_documents, cap_documents), max_chars)
    if by_tokens:
        return _batch_documents_by_tokens(documents, _TOKEN_BATCH_MAX_DOCUMENTS, _TOKEN_BATCH_MAX_TOKENS)
    return _batch_documents_by_size(documents, max_documents, max_chars)


def _detect_record_language(text_blocks: List) -> str:
    """Detect language once per record from a sample of its text blocks.

    Per-block detection is wasteful and unstable on short blocks (headings,
    list items), so a handful of blocks are sampled up to a char budget and
    detected together.
    """
    sample_parts: List[str] = []
    sample_len = 0
    for block in text_blocks:
        text = block.data or ""
        if not text:
            continue
        sample_parts.append(text)
        sample_len += len(text)
        if sample_len >= _LANGUAGE_DETECTION_SAMPLE_CHARS:
            break
    if not sample_parts:
        return "en"
    return detect_language(" ".join(sample_parts))


def _min_words_for_sentence_embeddings() -> int:
    """Blocks at or below this word count embed as one document (no sentence split).

    ``EMBED_SENTENCE_MIN_WORDS`` (default 100). ``0`` restores splitting every
    multi-sentence block.
    """
    raw = os.getenv("EMBED_SENTENCE_MIN_WORDS", str(_DEFAULT_SENTENCE_EMBED_MIN_WORDS))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_SENTENCE_EMBED_MIN_WORDS


# The sentence splitter cuts code and markup at line breaks, so a block of either yields pieces such as `"""`,
# `else:`, `) -> None:` or `| --- |`: 12% of the sentence points of connector source and 6% of the docs' prose had
# 4 or fewer letters and digits, and none of those was a sentence. Such a point matches no question, and its text
# is still in the block point. At 6 to 8 real fragments ("It asks", "A sandbox") start to appear.
_DEFAULT_SENTENCE_MIN_ALNUM = 5


def _min_alnum_for_sentence_point() -> int:
    """Sentence points with fewer letters and digits than this are not written.

    ``EMBED_SENTENCE_MIN_ALNUM`` (default 5). ``0`` keeps every sentence point.
    """
    raw = os.getenv("EMBED_SENTENCE_MIN_ALNUM", str(_DEFAULT_SENTENCE_MIN_ALNUM))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_SENTENCE_MIN_ALNUM


def _has_alnum(text: str, at_least: int) -> bool:
    if at_least <= 0:
        return True
    found = 0
    for ch in text:
        if ch.isalnum():
            found += 1
            if found >= at_least:
                return True
    return False


# Token-aware sizing for the embedder's context limit.
#
# Every character constant above bounds *characters*, but the limit that
# actually rejects input is the embedding model's, in *tokens*. The two are not
# proportional: English prose runs ~4 chars/token while base64 or dense code can
# run under 2, so no single characters-per-token constant is correct for both.
# These helpers make the decision in the unit the limit is expressed in.
_module_logger = logging.getLogger(__name__)

_EMBED_TOKEN_LIMIT_DEFAULT = 8191  # text-embedding-3-{small,large}; ada-002 is 2048
_EMBED_TOKEN_ENV = "PIPESHUB_EMBED_TOKEN_LIMIT"
# Halving from the ceiling, this reaches a step of 1 for any realistic limit.
_MAX_SPLIT_ATTEMPTS = 16
# Used only when no tokenizer resolves. A BPE token encodes at least one byte,
# so the UTF-8 byte length is a guaranteed upper bound on the token count for
# any input -- unlike a characters-per-token ratio, which is unsafe in exactly
# the cases that matter: measured against cl100k_base, one character is ~0.17
# tokens for ASCII prose but ~1.1 for CJK and ~3 for emoji.


def _embed_token_ceiling() -> int:
    """Maximum tokens the embedding model accepts in one input.

    Overridable so a deployment on a smaller model can lower it. A malformed
    value falls back to the default rather than disabling the ceiling.
    """
    raw = os.getenv(_EMBED_TOKEN_ENV)
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _EMBED_TOKEN_LIMIT_DEFAULT


def _token_encoder() -> object | None:
    """A tiktoken encoding, or None when tiktoken is unavailable.

    Cached, so indexing a corpus does not re-resolve it per block. None is a
    supported state rather than an error -- callers fall back to a character
    estimate.
    """
    cached = getattr(_token_encoder, "_cached", False)
    if cached is not False:
        return cached
    encoder = None
    try:
        import tiktoken

        encoder = tiktoken.get_encoding("cl100k_base")
    except Exception:
        # tiktoken absent or the encoding unavailable; the character estimate
        # below is the documented fallback.
        encoder = None
    _token_encoder._cached = encoder
    return encoder


def _token_len(text: str) -> int:
    """Exact token count, or a guaranteed upper bound when no tokenizer exists."""
    encoder = _token_encoder()
    if encoder is None:
        return len(text.encode("utf-8"))
    # disallowed_special=(): this counts text, it does not prompt a model.
    # By default tiktoken raises on any text that spells a special token such
    # as "<|endoftext|>", which source code and chat logs about models do.
    return len(encoder.encode(text, disallowed_special=()))


def _exceeds_token_ceiling(text: str, ceiling: int) -> bool:
    """True when *text* will not embed as a single input.

    The length check first is a cheap guard, not an approximation: a token
    encodes at least one byte, so text of at most *ceiling* BYTES cannot exceed
    it and the common case never pays for tokenization.

    The guard must measure bytes, not characters. A character count is not an
    upper bound on tokens -- one emoji is a single character and three tokens
    against cl100k_base -- so a character-based guard would wave through exactly
    the dense input this function exists to catch.
    """
    if len(text) <= ceiling and text.isascii():
        return False  # ASCII: one byte per character, so chars bound tokens
    if len(text.encode("utf-8")) <= ceiling:
        return False
    return _token_len(text) > ceiling


def _slice_on_character_boundaries(text: str, step: int, *, whole: bool = True) -> List[str]:
    """Cut *text* into pieces of at most *step* tokens (or bytes) each.

    Slices on tokens when an encoder is available and on UTF-8 bytes otherwise,
    but reassembles on CHARACTER boundaries either way: neither cut is
    guaranteed to fall between characters, and decoding a partial sequence
    substitutes U+FFFD, which corrupts the text and stops the pieces joining
    back to the source. An incremental decoder carries an incomplete trailing
    sequence into the next piece instead.
    """
    encoder = _token_encoder()
    if encoder is None:
        raw = text.encode("utf-8")
        chunks = (raw[i : i + step] for i in range(0, len(raw), step))
    else:
        # disallowed_special=(), as in _token_len: "<|endoftext|>" in the
        # text is text to split, not a reason to fail the record.
        tokens = encoder.encode(text, disallowed_special=())
        chunks = (
            encoder.decode_bytes(tokens[i : i + step])
            for i in range(0, len(tokens), step)
        )

    decoder = codecs.getincrementaldecoder("utf-8")()
    pieces: List[str] = []
    for chunk in chunks:
        piece = decoder.decode(chunk)
        if piece:
            pieces.append(piece)
    tail = decoder.decode(b"", True)
    if tail:
        pieces.append(tail)
    if text.isascii() or not whole or not _keeps_syllables_whole():
        return pieces  # ASCII has no marks to keep whole; cloud and gpu_large cut as they always did
    return _whole_clusters(pieces)


# The AI modes whose last-resort cut keeps written syllables whole: the CPU and small-GPU Private modes, where Hindi
# documents are read. Cloud and gpu_large keep their cuts byte for byte, so the chunks of indexes built with them stay
# as they are.
_SYLLABLE_CUT_MODES: Final = frozenset({"cpu", "gpu_small"})


def _keeps_syllables_whole() -> bool:
    from app.ai_mode.contract import AI_MODE_ENV

    return (os.getenv(AI_MODE_ENV) or "").strip() in _SYLLABLE_CUT_MODES


def _whole_clusters(pieces: list[str]) -> list[str]:
    """*pieces* with every cut moved forward past the marks that belong to the character before it.

    A cut between a consonant and its vowel sign, nukta or joiner, or right after a virama, splits one written
    syllable (Devanagari and the other Indic scripts, Thai, combining accents): each chunk then holds half of it, and
    neither matches the word when searched. A run longer than ``_MAX_CLUSTER`` code points is no syllable (hundreds
    of stacked marks, a virama chain) and is cut at code points, so halving the step still shrinks every piece.
    """
    # The distinct characters that start or end a piece decide whether any cut needs moving: one pass in C for the
    # pieces of normal text, which then come back as they are.
    starts = {piece[0] for piece in pieces[1:]}
    ends = {piece[-1] for piece in pieces[:-1]}
    if not any(_continues(" ", char) for char in starts) and not any(unicodedata.combining(c) == 9 for c in ends):
        return pieces
    out: list[str] = []
    for piece in pieces:
        if not out or (piece[0] < "\u0300" and out[-1][-1] < "\u0900") or not _continues(out[-1][-1], piece[0]):
            out.append(piece)  # no mark starts before U+0300 and no virama before U+0900: normal text costs one check
            continue
        start = 0
        while start < len(piece) and _continues(out[-1][-1], piece[start]) and _cluster_tail(out[-1]) < _MAX_CLUSTER:
            out[-1] += piece[start]
            start += 1
        if start < len(piece):
            out.append(piece[start:])
    return out


# The longest written syllable is about a dozen code points (र्त्स्न्य with a vowel sign and a nasal); combining
# accents stack two or three.
_MAX_CLUSTER = 32


def _continues(before: str, char: str) -> bool:
    """Whether *char*, right after the character *before*, belongs to its syllable: a mark, a joiner, or any letter
    after a virama."""
    return (
        unicodedata.category(char).startswith("M")
        or char in "\u200c\u200d"
        or unicodedata.combining(before) == 9
    )


def _cluster_tail(text: str) -> int:
    """How many code points at the end of *text* continue the syllable before them (up to ``_MAX_CLUSTER``)."""
    n = 0
    while n < _MAX_CLUSTER and n + 1 < len(text) and _continues(text[-n - 2], text[-n - 1]):
        n += 1
    return n


def _split_to_token_ceiling(
    text: str, ceiling: int, count: Callable[[list[str]], list[int]] | None = None,
) -> list[str]:
    """Split *text* so every piece embeds. Last line of defence.

    Applies to input the sentence splitter could not break up -- a table row, a
    base64 payload, a minified line, or text in a script whose delimiters it
    does not recognise.

    The result is *verified* rather than assumed. Two effects make a slice of
    ``ceiling`` units come back over ``ceiling`` tokens: carrying an incomplete
    character forward can add a few bytes to the following piece, and
    re-encoding a decoded slice does not always reproduce its original token
    count, because BPE merges differ once the text is cut. Both are small, but
    "small" is not a bound -- so each attempt is measured and the step halved
    until every piece fits.
    """
    def fits(parts: list[str]) -> bool:
        if count is not None:
            return all(n <= ceiling for n in count(parts))
        return all(not _exceeds_token_ceiling(p, ceiling) for p in parts)

    if fits([text]):
        return [text]

    pieces = [text]
    # A syllable kept whole may alone be over the ceiling: then the cut falls inside it, as in cloud, rather than a
    # piece the model cannot take.
    for whole in (True, False):
        step = ceiling
        for _ in range(_MAX_SPLIT_ATTEMPTS):
            pieces = _slice_on_character_boundaries(text, step, whole=whole)
            if fits(pieces):
                return pieces
            step = max(1, step // 2)
        if text.isascii() or not _keeps_syllables_whole():
            break  # nothing was kept whole: the second pass would cut the same way

    if count is not None:
        # The model's own count says these pieces would be cut off by the model:
        # fail the record visibly rather than index a truncated tail.
        raise ChunkingError(
            f"Could not cut a {len(text)}-character text into pieces of at most {ceiling} "
            f"model tokens after {_MAX_SPLIT_ATTEMPTS} attempts",
            details={"characters": len(text), "limit": ceiling},
        )
    _module_logger.warning(
        "Could not split a %d-character block under the %d-token ceiling after "
        "%d attempts; emitting %d piece(s) anyway.",
        len(text), ceiling, _MAX_SPLIT_ATTEMPTS, len(pieces),
    )
    return pieces or [text]


def _word_count(text: str) -> int:
    return len(text.split()) if text else 0


def _chunk_oversized_text(
    text: str,
    language: str,
    chunk_size: int = _OVERSIZED_CHUNK_SIZE,
    overlap: int = _OVERSIZED_CHUNK_OVERLAP,
) -> List[str]:
    """Pack sentences into overlapping ~chunk_size windows.

    Used for blocks too large to embed as a single whole-block document.
    Overlap preserves cross-boundary context between adjacent chunks.
    """
    sentences = split_into_sentences(text, language=language)
    if not sentences:
        return [text]

    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    for sentence in sentences:
        added_len = len(sentence) + (1 if current else 0)
        if current and current_len + added_len > chunk_size:
            chunks.append(" ".join(current))
            overlap_sentences: List[str] = []
            overlap_len = 0
            for s in reversed(current):
                if overlap_len + len(s) > overlap:
                    break
                overlap_sentences.insert(0, s)
                overlap_len += len(s) + 1
            current, current_len = overlap_sentences, overlap_len
            added_len = len(sentence) + (1 if current else 0)
        current.append(sentence)
        current_len += added_len

    if current:
        chunks.append(" ".join(current))

    return chunks or [text]


def _with_title(title: str | None, text: str) -> str:
    return f"{title}: {text}" if title else text


def _own_record_name(record: object) -> str | None:
    """The record's name, for a record whose points no other record can share; else None.

    A copy with the same content (md5) takes its twin's virtual record and points (``app/events/dedup.py``), so a point of
    a record that has an md5 may serve records with other names: its context is built from the content alone.
    shortcut: names only records with no md5; once each record has its own points, every record can be named.
    """
    if getattr(record, "md5_hash", "unknown") is not None:
        return None
    name = getattr(record, "record_name", None)
    return name if isinstance(name, str) else None


def _indexed_text(document: Document) -> str:
    """What the dense vector embeds: the text, led by its context line when it has one."""
    context = document.metadata.get(_INDEX_CONTEXT)
    return f"{context}\n{document.page_content}" if context else document.page_content


def _add_index_context(documents: list, record_name: str | None, container: BlocksContainer, window: _Window | None) -> None:
    """Give each block's documents its context line (``block_context``), where it fits.

    The limit keeps a quarter of the model's window free: it is counted in cl100k, and a local model's own
    tokenizer can count the same text longer. When the window has the model's own count (its tokenizer, prompt
    and special tokens), the text with its context must also fit that, counted for all of them in one batch. A
    long text that leaves no room goes without; it is the terse ones that need it.
    """
    by_block, by_group = block_contexts(record_name, container.blocks, container.block_groups)
    limit = min(_embed_token_ceiling(), window.limit if window else _embed_token_ceiling()) * 3 // 4
    bounded: dict[str, str] = {}
    fitting: list[tuple[dict, str, str]] = []
    for document in documents:
        if not isinstance(document, Document) or document.metadata.get("blockType") not in _CONTEXT_TYPES:
            continue
        meta = document.metadata
        context = by_group.get(meta.get("blockGroupIndex")) if meta.get("isBlockGroup") else by_block.get(meta.get("blockIndex"))
        if not context:
            continue
        if context not in bounded:
            bounded[context] = (
                _split_to_token_ceiling(context, _CONTEXT_MAX_TOKENS)[0]
                if _exceeds_token_ceiling(context, _CONTEXT_MAX_TOKENS) else context
            )
        context = bounded[context]
        indexed = f"{context}\n{document.page_content}"
        if not _exceeds_token_ceiling(indexed, limit):
            fitting.append((meta, context, indexed))
    if fitting and window is not None and window.count is not None:
        counts = window.count([indexed for _, _, indexed in fitting])
        fitting = [entry for entry, tokens in zip(fitting, counts, strict=True) if tokens <= window.limit]
    for meta, context, _ in fitting:
        meta[_INDEX_CONTEXT] = context


def _prefetched(window: _Window | None, texts: list[str]) -> _Window | None:
    """*window* with its counts for *texts* fetched in one batch and remembered.

    Without it every group or block would ask the embedding server on its own;
    this way a record costs one request for all its texts, plus one per attempt
    to cut a text that is too long.
    """
    if window is None or window.count is None:
        return window
    cache: dict[str, int] = {}
    count = window.count

    def cached(batch: list[str]) -> list[int]:
        missing = list(dict.fromkeys(t for t in batch if t not in cache))
        if missing:
            cache.update(zip(missing, count(missing), strict=True))
        return [cache[t] for t in batch]

    cached(texts)
    return _Window(window.limit, cached)


def _window_pieces(text: str, window: _Window | None) -> list[str]:
    """*text* cut into the fewest pieces that fit one point."""
    if window is None:
        return _split_to_token_ceiling(text, _embed_token_ceiling())
    return _split_to_token_ceiling(text, window.limit, window.count)


def _row_group_points(part: list[Document], window: _Window | None) -> list[Document]:
    """Points for consecutive rows of one table: one point, or several windows.

    Each point lists only the rows its own text covers, and takes its block id
    and index from the first of them, so a partial update that re-embeds those
    rows replaces exactly this point.
    """
    texts = [d.page_content for d in part]
    pieces = _window_pieces("\n".join(texts), window)
    spans, at = [], 0
    for t in texts:
        spans.append((at, at + len(t)))
        at += len(t) + 1
    out: list[Document] = []
    off = 0
    for piece in pieces:
        lo, hi = off, off + len(piece)
        off = hi
        rows = [d for d, (a, b) in zip(part, spans) if a < hi and b > lo] or [part[-1]]
        meta = {k: v for k, v in rows[0].metadata.items() if k != _ROW_GROUP_META}
        if len(rows) > 1:
            meta["rowBlockIds"] = [d.metadata["blockId"] for d in rows]
        out.append(Document(page_content=piece, metadata=meta))
    return out


def _group_table_row_documents(documents: list, window: _Window | None = None) -> list:
    """Policy C: merge consecutive TABLE_ROW documents of one table into points
    of ``_rows_per_point()`` rows. A table with more rows than the cap allows
    gets larger groups, so it has at most ``_max_row_points_per_table()``
    groups (a group longer than the model's window is cut further, see
    ``_row_group_points``). A point lists its rows' ids in ``rowBlockIds``, which
    readers use to cite the rows."""
    # Documents passed through, and lists of rows that become one group each.
    items: list = []
    run: list[Document] = []

    def flush() -> None:
        if not run:
            return
        size = max(_rows_per_point(), -(-len(run) // _max_row_points_per_table()))
        items.extend(run[i:i + size] for i in range(0, len(run), size))
        run.clear()

    for d in documents:
        is_row = isinstance(d, Document) and d.metadata.get("blockType") == BlockType.TABLE_ROW.value
        if is_row and run and run[-1].metadata.get(_ROW_GROUP_META) != d.metadata.get(_ROW_GROUP_META):
            flush()
        if is_row:
            run.append(d)
        else:
            flush()
            items.append(d)
    flush()
    groups = [g for g in items if isinstance(g, list)]
    window = _prefetched(window, ["\n".join(d.page_content for d in g) for g in groups])
    out: list = []
    for item in items:
        out.extend(_row_group_points(item, window) if isinstance(item, list) else [item])
    return out


def _bounded_documents(text: str, metadata: dict) -> list[Document]:
    """Documents for one piece of text, split to the model's token ceiling. Table
    rows, summaries, image descriptions, DDL and view text are otherwise unbounded,
    and an over-long one is rejected by the embedding API only after the full
    retry budget."""
    ceiling = _embed_token_ceiling()
    if not _exceeds_token_ceiling(text, ceiling):
        return [Document(page_content=text, metadata=metadata)]
    return [
        Document(page_content=piece, metadata={**metadata})
        for piece in _split_to_token_ceiling(text, ceiling)
    ]


def _build_text_documents(
    text_blocks: List,
    virtual_record_id: str,
    org_id: str,
    language: str,
    window: _Window | None = None,
    headings: Mapping[int, str] | None = None,
    packed: Counter | None = None,
    policy: str | None = None,
) -> List[Document]:
    """Sentence-split each text block into embeddable Documents.

    Under policies B and C a block over the model's window is cut into as few
    windows as fit, all carrying the block's id and index. Policy W packs the
    sentences of a block that has many into windows (``_sentence_windows``),
    and A does the same past ``EMBED_SENTENCE_POINTS_CAP`` sentences.
    Under A and W a sentence point with too few letters and digits is not
    written (``_min_alnum_for_sentence_point``), and a code block (a diff, a
    fenced snippet) is cut into whole lines up to 256 tokens instead of
    sentences, each piece led by ``headings[block.index]``.
    ``packed`` counts the blocks packed either way. ``policy`` overrides
    ``EMBED_POINT_POLICY`` for this record.

    CPU-bound (regex/rule-based sentence segmentation); callers run it on
    ``_RECORD_CPU`` to keep the event loop responsive.
    """
    documents: List[Document] = []
    policy = policy or _point_policy()
    # Links stay in the stored block for citations; only the embedded
    # text loses their targets.
    block_texts = [anchor_text_only(b.data or "") for b in text_blocks]
    if policy in _BLOCK_POLICIES:
        window = _prefetched(window, [t for t in block_texts if _embeddable(t)])
    for block, block_text in zip(text_blocks, block_texts, strict=True):
        # A text block can legitimately carry no text. Blob storage strips keys
        # whose value is "" (_clean_top_level_empty_values), so a block that was
        # empty at parse time re-hydrates with data=None — which is why this only
        # shows up on the blob-backed reindex path and not during normal
        # indexing. There is nothing to embed either way: an empty document would
        # just be a useless retrieval unit.
        if not _embeddable(block_text):
            continue
        metadata = {
            "virtualRecordId": virtual_record_id,
            "blockId": block.id,
            "blockIndex": block.index,
            "orgId": org_id,
            "isBlockGroup": False,
            "blockType": BlockType.TEXT.value,
        }

        if policy in _BLOCK_POLICIES:
            documents.extend(
                Document(page_content=piece, metadata={**metadata, "isBlock": i == 0})
                for i, piece in enumerate(_window_pieces(block_text, window))
            )
            continue

        if _is_code_text(block):
            # The sentence splitter cuts code at every line: a 600-line diff was 600 points.
            pieces = _code_text_pieces(block_text, (headings or {}).get(block.index, ""))
            documents.extend(
                Document(page_content=piece, metadata={**metadata, "isBlock": len(pieces) == 1})
                for piece in pieces
            )
            if packed is not None:
                packed["code"] += 1
            continue

        # The character cap stays as a cheap upper guard for pathological
        # blocks; the ceiling that decides whether this can embed as one
        # document is the model's, in tokens.
        if (
            len(block_text) > _MAX_BLOCK_CHARS_FOR_SENTENCE_SPLIT
            or _exceeds_token_ceiling(block_text, _embed_token_ceiling())
        ):
            # Too large to also embed as one whole-block document (would be a
            # useless retrieval unit) — pack into overlapping windows instead.
            ceiling = _embed_token_ceiling()
            documents.extend(
                Document(page_content=piece, metadata={**metadata, "isBlock": False})
                for chunk in _chunk_oversized_text(block_text, language)
                # A sentence longer than the window is emitted whole by
                # _chunk_oversized_text; bound it rather than let it be rejected.
                for piece in _split_to_token_ceiling(chunk, ceiling)
            )
            continue

        table = _table_parts(block_text)
        # A table's rows are not sentences: only the text before the table is split into them.
        sentence_text = table[0] if table else block_text
        if _word_count(sentence_text) > _min_words_for_sentence_embeddings():
            sentences = split_into_sentences(sentence_text, language=language)
            cap = _sentence_points_per_block() if policy == "W" else _sentence_points_cap()
            if len(sentences) > cap:
                sentences = _sentence_windows(sentences, cap)
                if packed is not None:
                    packed["sentences"] += 1
            # One window is the whole block again: the block point below already holds it. Not so before a table.
            if len(sentences) > 1 or table:
                ceiling = _embed_token_ceiling()
                min_alnum = _min_alnum_for_sentence_point()
                documents.extend(
                    Document(page_content=piece, metadata={**metadata, "isBlock": False})
                    for sentence in sentences
                    for piece in _split_to_token_ceiling(sentence, ceiling)
                    if _has_alnum(piece, min_alnum)
                )
        if table and not _fits_window(block_text, window):
            # The model reads only the start of an over-long block point (bge: 512 tokens), so the rows past it get
            # points of their own, each led by the header so a row keeps its column names.
            documents.extend(
                Document(page_content=piece, metadata={**metadata, "isBlock": False})
                for piece in _table_pieces(table[1], table[2], window)
            )
        documents.append(
            Document(
                page_content=block_text,
                metadata={**metadata, "isBlock": True},
            )
        )
    return documents


_TABLE_SEPARATOR = re.compile(r"^\|(?:\s*:?-{3,}:?\s*\|)+$", re.MULTILINE)


def _is_table_text(text: str) -> bool:
    """Text that ends in a markdown table, as a slide chart's blocks do."""
    return _table_parts(text) is not None


def _table_parts(text: str) -> tuple[str, str, str] | None:
    """(text before the table, its header and separator rows, its other rows) when *text* ends in a markdown table;
    None otherwise."""
    separator = _TABLE_SEPARATOR.search(text)
    if separator is None:
        return None
    lines = text[separator.end():].split("\n")
    # A blank line ends the table: whatever follows it is prose, even when it starts with a pipe ("|x| is ...").
    rows = next((i for i, line in enumerate(lines) if i and not line.strip()), len(lines))
    if not all(line.startswith("|") for line in lines[1:rows]) or any(line.strip() for line in lines[rows:]):
        return None
    before = text[:separator.start()].rstrip("\n")
    lead, _, header = before.rpartition("\n")
    if not header.startswith("|"):
        lead, header = before, ""
    head = f"{header}\n{separator.group()}" if header else separator.group()
    return lead, head, "\n".join(lines[1:rows])


def _fits_window(text: str, window: _Window | None) -> bool:
    if window is None:
        return not _exceeds_token_ceiling(text, _embed_token_ceiling())
    if window.count is None:
        return not _exceeds_token_ceiling(text, window.limit)
    return window.count([text])[0] <= window.limit


def _table_pieces(head: str, rows: str, window: _Window | None) -> list[str]:
    """*rows* packed whole into pieces that fit *window*, each led by *head*. No row is left out."""
    limit = window.limit if window is not None else _embed_token_ceiling()
    # Packed in cl100k; the local model may read the same text in up to this many times the tokens.
    ratio = _WORST_CASE_TOKEN_RATIO if window is not None and window.count is not None else 1
    room = int(limit / ratio) - _token_len(head) - 1
    if room < _MIN_CODE_PIECE_TOKENS or not rows.strip():
        # A header this long leaves rows no room: plain windows, still covering every row.
        return _window_pieces(f"{head}\n{rows}", window)
    pieces = _pieces(rows, room, _token_len, _split_to_token_ceiling)
    # Verified with the model's own count: a piece still over the window is cut again rather than read in part.
    return [part for piece in pieces for part in _window_pieces(f"{head}\n{piece}", window)]


def _is_code_text(block: object) -> bool:
    """A text block that holds code: a fenced or indented snippet, a diff."""
    return getattr(block, "sub_type", None) == BlockSubType.CODE or getattr(block, "format", None) == DataFormat.CODE


# The smallest budget code_units._pieces packs to.
_MIN_CODE_PIECE_TOKENS = 16


def _code_text_pieces(text: str, heading: str) -> list[str]:
    """*text*'s whole lines packed into pieces of up to 256 tokens, each led by *heading*. No line is left out."""
    # Counted in cl100k: a 512-token piece is over the default local model's 512-token window (bge reads code in
    # about 1.3x the tokens), and the model drops the rest of the piece from its vector.
    # A deployment that lowers the model's input (PIPESHUB_EMBED_TOKEN_LIMIT) lowers the piece with it.
    piece_tokens = min(256, _embed_token_ceiling())
    heading_cap = min(64, piece_tokens // 4)
    if heading and _token_len(heading) > heading_cap:
        # A path or group name this long would leave a piece no room for its lines.
        heading = _split_to_token_ceiling(heading, heading_cap)[0] if heading_cap else ""
    room = piece_tokens - (_token_len(heading) + 1 if heading else 0)
    if room < _MIN_CODE_PIECE_TOKENS:
        # _pieces never packs below this, so a heading here would push the piece over the limit.
        heading, room = "", piece_tokens
    pieces = _pieces(text, room, _token_len, _split_to_token_ceiling)
    return [f"{heading}\n{p}" if heading else p for p in pieces]


def code_text_headings(text_blocks: list, block_groups: list, context: str) -> dict[int, str]:
    """Block index -> the line that leads a code text block's pieces: "File change: <path>" for a pull or
    merge request's file change, else the name of the nearest named group above it, else *context* (the
    record's name and path)."""
    groups = {g.index: g for g in block_groups if g.index is not None}
    headings: dict[int, str] = {}
    for block in text_blocks:
        if not _is_code_text(block):
            continue
        heading, at, seen = "", block.parent_index, set()
        while not heading and at is not None and at not in seen and at in groups:
            seen.add(at)
            group = groups[at]
            path = getattr(group.file_change_metadata, "path", None)
            heading = f"File change: {path}" if path else (group.name or "").strip()
            at = group.parent_index
        headings[block.index] = heading or context
    return headings


def _record_context_line(record: "Record | None") -> str:
    """``name — path`` for the record a block belongs to, or "".

    The words that identify a file live in its name and path, and none of them
    appear in the source text of the symbols inside it. An abstract method is
    the worst case: `BaseConnector.stream_record` is a signature and a
    docstring, so a search for "stream record implementation" matched it on
    almost nothing and returned six test files instead. Repeating this line on
    every block is what puts those terms in front of the index at all.
    """
    if record is None:
        return ""
    name = (getattr(record, "record_name", None) or "").strip()
    path = (getattr(record, "external_record_id", None) or "").strip()
    # Repo-hosting connectors prefix the path with routing noise
    # ("/org/repo/-/blob/HEAD/") that is identical for every file in the repo
    # and so separates nothing.
    for marker in ("/-/blob/HEAD/", "/-/raw/HEAD/", "/blob/HEAD/"):
        if marker in path:
            path = path.split(marker, 1)[1]
            break
    parts = [p for p in (name, path) if p]
    if len(parts) == 2 and parts[0] == parts[1]:
        parts = parts[:1]
    return " — ".join(parts)


def _code_header(context: str, item: object) -> str:
    """``context · qualifiedName``: the line that leads every code unit."""
    code_meta = getattr(item, "code_metadata", None)
    qualified_name = (getattr(code_meta, "qualified_name", None) or "").strip()
    return " · ".join(p for p in (context, qualified_name) if p)


def code_documents_for_record(
    code_blocks: list,
    block_groups: list,
    virtual_record_id: str,
    org_id: str,
    context: str = "",
    member_blocks: list | None = None,
) -> list[Document]:
    """Everything a code record embeds: a unit per code block (``_build_code_documents``), a
    header unit per class (``code_units.class_header_unit``) and the file's residue unit
    (``code_residue_documents``). The benchmark builds its units with this same function, so what
    it measures is what is shipped.

    ``member_blocks`` is every block of the record when ``code_blocks`` and ``block_groups`` are only
    the changed ones (a reconciliation): a re-indexed class still lists its unchanged members, and the
    residue is rebuilt from the whole file.
    """
    documents = _build_code_documents(code_blocks, virtual_record_id, org_id, context)
    members_from = code_blocks if member_blocks is None else member_blocks
    documents.extend(code_residue_documents(members_from, virtual_record_id, org_id, context))
    for group in block_groups:
        if group.sub_type != GroupSubType.CODE_CLASS:
            continue
        unit = class_header_unit(group, group_members(group, members_from), _code_header(context, group),
                                 token_len=_token_len, split_long_line=_split_to_token_ceiling)
        if unit is None:
            continue
        documents.append(Document(page_content=unit.text, metadata={
            "virtualRecordId": virtual_record_id,
            "blockId": group.id,
            "orgId": org_id,
            "isBlock": False,
            "isBlockGroup": True,
            "blockGroupIndex": group.index,
            "unitKind": "class",
        }))
    return documents


def _is_code_block(block: object) -> bool:
    kind = getattr(block, "type", None)
    return str(getattr(kind, "value", kind)).lower() == BlockType.CODE.value


class VirtualRecordBusy(IndexingError, RecordLeaseHeld):
    """Another record of the same virtual record holds the lease on it (or this run lost it): the delivery is handed back, not counted
    as an attempt, like a held record lease. An ``IndexingError`` too, so the format processors, which re-raise those and wrap any other
    exception as a terminal ``DocumentProcessingError``, let it through to the consumer."""

    pauses_consumer = False

    def __init__(self, message: str) -> None:
        IndexingError.__init__(self, message)


@dataclass(frozen=True)
class _BatchEmbedding:
    """What one batch of dense embeddings is sent with: the model, the per-attempt timeout, the service the failures
    are charged to, and the gateway (``None`` for the unpaid local server). Captured once, so a batch and the recovery
    of its short answer use the same model, bounds and accounting even if the store is reconfigured meanwhile."""

    embedder: Embeddings
    attempt_timeout: float
    service_name: str
    gateway: EmbeddingGateway | None
    dimension: int  # of the vectors this embedder returns: what a reservation for the batch is sized with
    model: str | None = None  # the name the collection's manifest knows the embedder by

    @property
    def gate(self) -> BulkGate | None:
        return self.embedder.bulk_gate() if isinstance(self.embedder, EmbeddingServerEmbeddings) else None


@dataclass(frozen=True)
class WriteCoverage:
    """What one finished write of a virtual record covered, handed down the call stack and never stored.

    Returned only by a first write (``is_fresh_vrid``) that wrote every chunk of the record into ``collection`` in one
    uninterrupted run. A resumed run, a full replace of an existing virtual record, a partial update or a summary write
    returns ``None``: they leave points the run did not write itself.
    """

    vrid: str
    collection: str
    full: bool


def _bump_unless_fresh(virtual_record_id: str | None) -> AbstractAsyncContextManager[None]:
    """The bump of a run that writes points under a virtual record: not needed for one this run minted (its token was opened before
    anything named it, and the run's own write is what that token stands for), and covered once per scope for any other."""
    vrid = virtual_record_id or ""
    return membership_seq.bump_before_write([] if not vrid or is_fresh_vrid(vrid) else [vrid])


class _PointLog:
    """What this ``apply`` knows about the record's points, to be recorded in its reconciliation metadata (``pointedBlocks``).

    Only what the writers did is recorded, never what the store lists: *wrote* holds the block id of every point a writer stored (or
    moved, or found already stored by an interrupted run of the same revision) in this run; *carried* the blocks the previous record
    had a point for and this run left alone. A listing is used to find a carried block whose point is gone (it is then written
    again), never to shrink the set. *recordable* is False when nothing says which unchanged blocks have a point (a record with no
    recorded set, changed in part): the set is then left unrecorded.
    """

    __slots__ = ("wrote", "carried", "recordable", "tokens")

    def __init__(self) -> None:
        # Every epoch token this run accepted a batch under, by collection (checked once more right before the record is marked indexed).
        self.tokens: dict[str, set[str]] = {}
        self.wrote: set[str] = set()
        self.carried: set[str] = set()
        self.recordable = True

    def note(self, points: "Iterable[VectorPoint]") -> None:
        for point in points:
            block_id = ((point.payload or {}).get("metadata") or {}).get("blockId")
            if block_id:
                self.wrote.add(block_id)


# ``ctx.settings`` key: the epoch tokens an ``apply`` wrote under, by collection.
WRITTEN_UNDER = "writtenUnder"

_POINTED: contextvars.ContextVar["_PointLog | None"] = contextvars.ContextVar("pointed_blocks", default=None)


def _note_fence(fence: Fence) -> Fence:
    """Remember the epoch a batch of this run is accepted under, and hand the fence back."""
    log = _POINTED.get()
    if log is not None:
        log.tokens.setdefault(fence.collection, set()).add(fence.token)
    return fence


def _note_points(points: "Iterable[VectorPoint]") -> None:
    log = _POINTED.get()
    if log is not None:
        log.note(points)

# The lease on the virtual record held by the ``apply`` this task is running in (None: no lease is bound, nothing to confirm).
_HELD_LEASE: contextvars.ContextVar["LeaseHandle | None"] = contextvars.ContextVar("vrid_lease", default=None)


async def _require_lease(what: str) -> None:
    """Right before a delete: confirm the virtual record's lease is still this run's (a compare-and-renew on its own token). If not
    (it lapsed and a newer run took it), nothing is deleted and the delivery is handed back."""
    handle = _HELD_LEASE.get()
    if handle is not None and not await handle.confirm():
        raise LeaseLost(f"the lease on the virtual record is no longer held; {what} was not done")


@contextlib.asynccontextmanager
async def _fenced(what: str) -> AsyncIterator[None]:
    """Around a delete: confirm the lease right before the call. While the call is in flight the hold's own renewer keeps the lease and
    is the only thing that cancels the run (it does so when the lease is really lost, not on one failed renewal): a second canceller
    here would drop the lease on a transient error while the delete could still land."""
    await _require_lease(what)
    yield


@contextlib.asynccontextmanager
async def hold_virtual_record(owner: str, org_id: str | None, virtual_record_id: str | None) -> AsyncIterator[None]:
    """Hold the lease on the virtual record for the body (unless this task already holds it), with the handle
    published so every delete under it confirms the lease. Without a lease manager the process-local lock of ``guard_virtual_record``
    stands in. A wait past the limit, or a lost lease, is a ``VirtualRecordBusy``."""
    from app.modules.indexing.vrid_guard import (
        guard_virtual_record,
        guarded_scope,
        is_guarded,
        lease_key,
    )

    leases = VectorStore.vrid_leases
    if _HELD_LEASE.get() is not None or is_guarded(org_id, virtual_record_id) or not org_id or not virtual_record_id:
        yield
        return
    if leases is None or not leases.bound:
        # No lease manager (tests, one process without distributed concurrency): the guard's process-local lock, so two runs of one
        # virtual record in this process never interleave. Other processes are not excluded in this mode.
        async with guard_virtual_record(owner, org_id, virtual_record_id):
            yield
        return
    try:
        async with leases.hold(
            lease_key(org_id, virtual_record_id), owner=owner,
            wait_s=messaging_env.record_lease_wait_seconds, still_current=_always_current,
        ) as handle:
            token = _HELD_LEASE.set(handle)
            try:
                with guarded_scope(org_id, [virtual_record_id]):
                    yield
            finally:
                _HELD_LEASE.reset(token)
    except RecordBusy as e:  # the lease stayed busy past the wait, or was lost: not a failure of this record
        raise VirtualRecordBusy(f"the virtual record {virtual_record_id} is being written by another record: {e}") from e


fenced_delete = _fenced  # for the deletes outside this module that run under ``hold_virtual_record``


async def _always_current() -> bool:
    return True


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _embeddable(text: object) -> bool:
    """True when ``text`` has something a provider can embed: not empty, not only whitespace, and not only invisible
    format characters (a zero-width space, a joiner, a byte-order mark). Providers drop or refuse such inputs."""
    return isinstance(text, str) and any(not ch.isspace() and unicodedata.category(ch) != "Cf" for ch in text)


def _embeddable_documents(documents: list[Document]) -> list[Document]:
    """The documents that carry text to embed. The expected point ids of a record and the points a batch writes must be
    built from this same list, or a resumed run waits for points that were never written."""
    return [d for d in documents if _embeddable(d.page_content)]


def _is_code_item(item: Block | BlockGroup) -> bool:
    if isinstance(item, BlockGroup):
        return str(getattr(item.sub_type, "value", item.sub_type) or "").lower() == GroupSubType.CODE_CLASS.value
    return _is_code_block(item)


def _embeds_a_point(item: Block | BlockGroup | None, *, code_unit_ids: frozenset[str] = frozenset(), multimodal: bool = False) -> bool:
    """Whether indexing writes a point for *item* itself (a block or a group), as the writers do under the active setup: text with text,
    table rows with their row text, tables and groups with a summary, DDL or view text, images with a description (or any image on a
    multimodal embedding model), and code only where the code writer emits a unit with that block or group as its own
    (*code_unit_ids*: most code folds into a class unit or the file's residue and has no point of its own)."""
    if item is None:
        return False
    kind = str(getattr(item.type, "value", item.type)).lower()
    data = item.data
    if _is_code_item(item):
        return item.id in code_unit_ids
    if isinstance(item, BlockGroup):
        if kind not in ("table", "view"):
            return False  # other groups (a JSON root, a list) are never points
        return any(_has_text(v) for v in data.values()) if isinstance(data, dict) else _has_text(data)
    if kind in ("table", "table_cell"):
        return any(_has_text(v) for v in data.values()) if isinstance(data, dict) else _has_text(data)
    if kind in ("image", "drawing"):
        # On a text model an image has a point exactly when it has a description. On a multimodal model whether it has one depends on
        # whether the provider returned an embedding for it, which nothing stored says: for a record that predates the recorded set
        # every image with a uri is expected to have a point (conservative: a provider-skipped image costs one re-embed, after which the
        # set is recorded and exact).
        if not isinstance(data, dict) or not data.get("uri"):
            return False
        return True if multimodal else bool(VectorStore._image_block_description(item))
    if kind == "table_row":
        return isinstance(data, dict) and any(_has_text(v) for k, v in data.items() if k != "row_number")
    if kind in ("text", "paragraph", "textsection", "heading", "quote"):
        return _has_text(data.get("text")) if isinstance(data, dict) else _has_text(data)
    return False


def code_residue_block_id(virtual_record_id: str) -> str:
    """The residue unit's ``blockId``: one per record, like the summary's, so a reconcile can replace it."""
    return f"{virtual_record_id}{CODE_RESIDUE_BLOCK_ID_SUFFIX}"


def code_residue_documents(blocks: list, virtual_record_id: str, org_id: str, context: str = "") -> list[Document]:
    """The file's residue unit (``code_units.residue_pieces``), from all of its code blocks. Not a symbol: it
    has no ``blockIndex``, and search_semantic and chat leave it out; the keyword index is what reads it."""
    code = [b for b in blocks if _is_code_block(b)]
    # A long line cut across two block units leaves the cut words whole in neither; the residue holds them.
    cut = (w for unit in _code_units_of(code, context) for w in unit.cut_words)
    pieces = residue_pieces(code, context, token_len=_token_len, split_long_line=_split_to_token_ceiling,
                            cut_words=cut)
    return [Document(page_content=piece, metadata={
        "virtualRecordId": virtual_record_id,
        "blockId": code_residue_block_id(virtual_record_id),
        "orgId": org_id,
        "isBlock": False,
        "isBlockGroup": False,
        "unitKind": RESIDUE_UNIT_KIND,
    }) for piece in pieces]


def _code_units_of(code_blocks: list, context: str) -> list:
    return code_units(code_blocks, lambda block: _code_header(context, block), exceeds=_exceeds_token_ceiling,
                      token_len=_token_len, split_long_line=_split_to_token_ceiling)


def _build_code_documents(
    code_blocks: List,
    virtual_record_id: str,
    org_id: str,
    context: str = "",
) -> List[Document]:
    """Embeddable Documents for a record's code symbols (see ``code_units``).

    Each carries ``context`` (see ``_record_context_line``) and the symbol's
    qualified name, so a block says WHERE it lives and not only what it
    contains. A symbol over the unit budget becomes several Documents, each
    repeating its signature; the block's subtokens go to keyword search only.
    """
    documents: List[Document] = []
    for unit in _code_units_of(code_blocks, context):
        metadata = {
            "virtualRecordId": virtual_record_id,
            "blockId": unit.block.id,
            "blockIndex": unit.block.index,
            "orgId": org_id,
            "isBlockGroup": False,
            "isBlock": unit.whole,
            "unitKind": SYMBOL_UNIT_KIND,
        }
        if unit.sparse_extra:
            metadata[_SPARSE_EXTRA] = unit.sparse_extra
        documents.append(Document(page_content=unit.text, metadata=metadata))
    return documents


def _process_text_blocks(
    text_blocks: List,
    virtual_record_id: str,
    org_id: str,
    window: _Window | None = None,
    headings: Mapping[int, str] | None = None,
    packed: Counter | None = None,
    policy: str | None = None,
) -> List[Document]:
    """Detect language and build embeddable Documents for a record's text blocks.

    Combines detection + sentence splitting so both run inside one
    ``_RECORD_CPU`` call (see call site in ``index_documents``).
    """
    language = _detect_record_language(text_blocks)
    return _build_text_documents(text_blocks, virtual_record_id, org_id, language, window, headings, packed, policy)


def _storage_reconcile_enabled() -> bool:
    """Whether to migrate an existing collection's storage layout on startup.

    Defaults off: the rewrite is expensive and unattended-unsafe (see
    VectorStore._reconcile_storage_layout).
    """
    return os.getenv("VECTOR_STORAGE_RECONCILE_ENABLED", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )


class _RecordPresence:
    """Whether one record still exists and its org is not deleted, shared by the batches that index it.

    A positive answer is reused for ``max_age_s`` from when its read began, and
    batches that start while a read is in flight wait for it instead of issuing
    their own. A negative answer is never reused, so each later batch asks again
    exactly as it did before this was shared.
    """

    def __init__(
        self, graph_provider: IGraphDBProvider, record_id: str, *, max_age_s: float
    ) -> None:
        self._graph_provider = graph_provider
        self._record_id = record_id
        self._max_age_s = max_age_s
        self._lock = asyncio.Lock()
        self._present_since: float | None = None

    async def check(self) -> bool:
        """Whether the record exists in a live org. A failed record read raises: it must not read as a deletion. A run that
        began before its org was deleted writes nothing more for it (the org's erase is waiting for indexing to end)."""
        async with self._lock:
            started = time.monotonic()
            if (
                self._present_since is not None
                and started - self._present_since < self._max_age_s
            ):
                return True
            record_doc = await self._graph_provider.get_document(
                self._record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            present = record_doc is not None and not await org_deleted(
                self._graph_provider, str(record_doc.get("orgId") or ""), cached=True,
            )
            self._present_since = started if present else None
            return present


def _unknown_clock_seconds() -> float:
    from app.services.messaging.config import messaging_env

    return messaging_env.embed_record_ceiling_seconds


_WITNESS_MAX_AGE_SECONDS = 5.0
INT8_INTENT = "int8-w"


def _float32_rows(vectors: Sequence[Sequence[float]]) -> list[Any]:
    """The batch's dense vectors as float32 rows of one matrix: 4 bytes per dimension, and the provider's lists are free once the caller drops them."""
    try:
        matrix = np.asarray(vectors, dtype=np.float32)
    except ValueError:  # rows of different lengths: the store decides what that means
        return [np.asarray(v, dtype=np.float32) for v in vectors]
    if matrix.ndim != 2:
        return [np.asarray(v, dtype=np.float32) for v in vectors]
    return list(matrix)


def _bound_org() -> str | None:
    """The org bound for this write, or None when none is (the guard keeps it only for a store with one space per org)."""
    try:
        return org_for_filter()
    except OrgRequired:
        return None


def _membership_walk_wanted(app: dict | None) -> bool:
    """Whether a failed resync should arm a membership walk of ``app``: only one the backfill completed. A missing or clear
    flag is a walk already pending, and an exhausted one was given up on."""
    return bool(
        app
        and app.get(ConnectorStateKeys.VECTOR_MEMBERSHIP_BACKFILLED) is True
        and not app.get(ConnectorStateKeys.VECTOR_MEMBERSHIP_BACKFILL_EXHAUSTED)
    )


def _throttle_in_chain(gateway: EmbeddingGateway, exc: BaseException) -> BaseException | None:
    """The first throttle (429) among *exc* and the errors it was raised from, or None: a timed-out batch carries the
    throttled send that finished before it as its cause."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if gateway.retry_kind(current) is RetryKind.THROTTLE:
            return current
        current = current.__cause__ or current.__context__
    return None


class VectorStore(Transformer):
    # The embedding model's input window, once known; None until then and for a hosted model.
    model_window: _Window | None = None
    # Releases an abandoned virtual record (points, stored content, mapping row); bound by the sink orchestrator.
    release_abandoned_virtual_record: Callable[[str, str], Awaitable[Any]] | None = None
    # The newest settings read whose limits were applied to the registry (see ``_refresh_embedding_settings``).
    _limits_applied_seq: int = 0

    def __init__(
        self,
        logger,
        config_service,
        graph_provider: IGraphDBProvider,
        collection_registry: CollectionRegistry,
        vector_db_service: IVectorDBService,
    ) -> None:
        super().__init__()
        self.logger = logger
        self.config_service = config_service
        self.graph_provider = graph_provider
        # a refused membership bump leaves its mark in this graph; every process that can bump holds a vector store, so every one registers it
        membership_seq.register(graph_provider, config_service)
        self.vector_db_service = vector_db_service
        self.collection_registry = collection_registry
        self._sweep_resume: dict[tuple[str, str, int], str] = {}
        self.collection_locator = VirtualRecordCollectionLocator(
            strategy=collection_registry.strategy,
            manifest_store=collection_registry.manifest_store,
            logger=logger,
            list_managed=collection_registry.list_managed_collections,
        )

        self.dense_embeddings = None
        self._embedding_config_hash: str | None = None
        # Output width the Ollama client was built with (None when not requested).
        self._embedding_built_dimensions: Any = None
        # Set by the configuration service's change event for the AI-model settings; cleared before each look at them.
        self._embedding_settings_dirty = True
        self._embedding_read_seq = 0
        self._embedding_change_events = 0
        self._embedding_published_seq = 0
        self._limits_applied_seq = 0
        self._embedding_checked_at = float("-inf")
        self._embedding_entry: dict[str, Any] | None = None
        # Whether the client in use was classified local (a self-hosted server): a rate limit set or cleared on an unchanged model flips it.
        self._embedding_is_local: bool | None = None
        listen = getattr(config_service, "add_change_listener", None)
        if callable(listen) and not inspect.iscoroutinefunction(listen):
            listen(self._on_config_change)
        self._embedding_model_lock = asyncio.Lock()
        self.api_key = None
        self.embedding_endpoint = None
        self.model_name = None
        self.embedding_provider = None
        self.embedding_size: int | None = None
        self.is_multimodal_embedding = False
        self.region_name = None
        self.aws_access_key_id = None
        self.aws_secret_access_key = None
        self.allow_ambient_credentials = False
        self.base_url: str | None = None
        self.locality: str | None = None

        self._capabilities = self.vector_db_service.get_capabilities()

        # Sparse embeddings — only for providers that store client-side sparse vectors.
        # SparseEmbedder lazy-initialises in a worker thread on first use.
        self._sparse_embedder: SparseEmbedder | None = None
        self._sparse_embedder_lock: asyncio.Lock | None = None

    # ------------------------------------------------------------------
    # Sparse embedding lazy initialisation
    # ------------------------------------------------------------------

    async def _ensure_sparse_embeddings(self) -> SparseEmbedder | None:
        """Return the SparseEmbedder if this provider uses client-side sparse vectors."""
        if not self._capabilities.supports_sparse_vectors:
            return None
        if self._sparse_embedder is not None:
            return self._sparse_embedder
        if self._sparse_embedder_lock is None:
            self._sparse_embedder_lock = asyncio.Lock()
        async with self._sparse_embedder_lock:
            if self._sparse_embedder is None:
                try:
                    embedder = SparseEmbedder()
                    # Trigger init now (in thread) so first index call isn't slow
                    await embedder._ensure_initialized()
                except Exception as e:
                    raise IndexingError(
                        "Failed to initialise sparse embeddings",
                        details={"error": str(e)},
                    ) from e
                self._sparse_embedder = embedder
        return self._sparse_embedder

    # ------------------------------------------------------------------
    # Transformer protocol
    # ------------------------------------------------------------------

    #: Bound by the indexing service to its ``RecordLeases``: records that share a virtual record take one lease on it for the whole of
    #: their write (the embed, the delete of replaced blocks, the stray sweep), so they serialise. The record's own lease is per
    #: record id, and the points of a virtual record are shared by every record that reuses it. Unbound (tests, a single process
    #: without a lease manager) nothing is held.
    vrid_leases: ClassVar["RecordLeases | None"] = None

    #: Bound by the indexing service before its record consumer starts: where a resync that a store outage stopped is queued again.
    #: Unbound (another service, tests) nothing is queued, and the ``membership.resync_deferred`` line is all that is left.
    membership_sync_publisher: ClassVar["DeferredPublisher | None"] = None

    def _vrid_lease(self, owner: str, org_id: str | None, virtual_record_id: str | None) -> AbstractAsyncContextManager[None]:
        return hold_virtual_record(owner, org_id, virtual_record_id)

    async def apply(self, ctx: TransformContext) -> bool | None:
        record = ctx.record
        async with (
            self._vrid_lease(f"index:{record.id}", record.org_id, record.virtual_record_id),
            # first statement under the lease: a run under a virtual record it did not mint tells every fresh run of that record
            _bump_unless_fresh(record.virtual_record_id),
        ):
            log = _PointLog()
            token = _POINTED.set(log)
            try:
                result = await self._apply_locked(ctx)
                self._record_pointed_blocks(ctx)
                rc = ctx.reconciliation_context
                if rc is not None and rc.blocks_to_index_ids is not None:
                    await self._refresh_kept_points(record)
                return result
            finally:
                # Carried out of this scope for the check that precedes the record's COMPLETED write (the sink runs it after this returns).
                ctx.settings[WRITTEN_UNDER] = {c: sorted(t) for c, t in log.tokens.items()}
                _POINTED.reset(token)

    async def require_epochs_current(self, written_under: "dict[str, list[str]]") -> None:
        """Raise ``FenceMoved`` unless every epoch the record's batches were accepted under is still current for its collection.

        A reset after the last batch was confirmed drops the collection under a record that then completes; the record is
        handed back instead and embedded again under the current epoch.
        """
        epochs = self._precision_guard()._pins.epochs
        for collection, tokens in written_under.items():
            current = await epochs.current(collection)
            if any(token != current for token in tokens):
                raise FenceMoved(f"collection '{collection}' was reset before the record was marked indexed; it is embedded again")

    async def _refresh_kept_points(self, record: "Record") -> None:
        """Write the current position, and the revision this run wrote, into the points of the blocks a reconciled update kept.

        A kept block is not embedded again, so its point still says where the block sat (``blockIndex``, or ``blockGroupIndex`` for a
        group) and which revision wrote it, as of the run that embedded it. Blocks added or removed before it move it, and a reader that
        trusts the stored position then cites another block. Only the points whose fields differ are rewritten: a listing of those
        fields finds them, they are read whole (with their vectors) and written back under the same id, so nothing is embedded. The
        caller holds the virtual record's lease. A failure is logged and leaves the points as they were; it never fails the record.
        """
        vrid = record.virtual_record_id
        if not vrid or not record.org_id:
            return
        rev = _attempt_rev(vrid)
        group_index = {g.id: g.index for g in record.block_containers.block_groups}
        block_index = {b.id: b.index for b in record.block_containers.blocks}

        def changes(meta: dict[str, Any]) -> dict[str, Any]:
            block_id = meta.get("blockId")
            wanted: dict[str, Any] = {}
            if block_id in group_index:  # a group point carries the group's index in blockGroupIndex, never in blockIndex
                wanted["blockGroupIndex"] = group_index[block_id]
            elif block_id in block_index:
                wanted["blockIndex"] = block_index[block_id]
            else:
                return {}  # the summary, code residue, or a point the stray sweep removes
            if rev is not None:
                wanted[POINT_REV] = rev
            # Compared as text: a store that keeps payload fields as strings (Redis) answers "7" for 7.
            return {k: v for k, v in wanted.items() if str(meta.get(k)) != str(v)}

        org = org_for_filter(record.org_id, match_bound=True)
        try:
            collection_name = self.collection_registry.resolve_write_collection(self._record_context(record.org_id, record))
            listing = await self.vector_db_service.filter_collection(must={"orgId": org, "virtualRecordId": vrid})
            stale: set[str] = set()
            scanned, limit, offset = 0, sweep_max_points(), None
            while scanned < limit:
                page = await self.vector_db_service.scroll(
                    collection_name, listing, min(_REKEY_PAGE, limit - scanned), offset, with_payload=_KEPT_POINT_FIELDS,
                )
                for point in page.points or []:
                    meta = (point.payload or {}).get("metadata") or {}
                    if changes(meta):
                        stale.add(meta["blockId"])
                scanned += len(page.points or [])
                if not page.next_offset or page.next_offset == offset:
                    break
                offset = page.next_offset
            if not stale:
                return
            ordered, written, attempted = sorted(stale), 0, False
            try:
                for start in range(0, len(ordered), _REKEY_BLOCKS_PER_READ):
                    writes: list[VectorPoint] = []
                    for point in await self._read_points_whole(collection_name, org, vrid, ordered[start:start + _REKEY_BLOCKS_PER_READ]):
                        meta = dict(point.payload.get("metadata") or {})
                        change = changes(meta)
                        if change and point.dense_vector is not None:
                            writes.append(VectorPoint(
                                id=point.id, dense_vector=point.dense_vector, sparse_vector=point.sparse_vector,
                                payload={**point.payload, "metadata": {**meta, **change}},
                            ))
                    for i in range(0, len(writes), _REKEY_PAGE):
                        attempted = True
                        await self.vector_db_service.upsert_points(collection_name, writes[i:i + _REKEY_PAGE])
                    written += len(writes)
            finally:
                if attempted:
                    # Written from payloads read moments earlier: membership is re-applied from the graph, as after any write of
                    # points, and also after a write that failed part way (a store may have taken some of its points).
                    await self._resync_membership_after_write(vrid, record.id)
            self.logger.debug(f"Record {record.id}: refreshed the position or revision of {written} kept point(s)")
        except VectorsNotFetchable:
            self.logger.debug(f"Record {record.id}: the vector store cannot return stored vectors; kept points keep their stored position")
        except LeaseLost:
            raise  # the delivery is handed back, as for every other write under the lease
        except Exception as e:
            self.logger.warning(f"Record {record.id}: could not refresh the kept points' position and revision: {error_text(e)}")

    def _record_pointed_blocks(self, ctx: TransformContext) -> None:
        """Write the ids of the blocks that have a point into the metadata saved with the record, so a later verification expects exactly
        those and never a block the writers gave no point (a provider-skipped image, code with no unit of its own).

        The set is what the writers wrote this run plus what the previous set held for the blocks this run left alone, limited to the
        blocks the record still has. It is never read back from the store: a point lost since stays in the set, so it is expected (and
        written again) rather than forgotten."""
        log, rc = _POINTED.get(), ctx.reconciliation_context
        if log is None or rc is None or not log.recordable or not isinstance(rc.new_metadata, dict) or not rc.new_metadata:
            return
        container = ctx.record.block_containers
        ids = {b.id for b in container.blocks} | {g.id for g in container.block_groups}
        rc.new_metadata["pointedBlocks"] = sorted((log.wrote | log.carried) & ids)

    async def _heal_lost_points(
        self, record: "Record", seen: "frozenset[str] | None", log: _PointLog | None, titles: "dict[int, str] | None", member_blocks: "list | None",
    ) -> None:
        """Write again the blocks the record had a point for whose point the sweep's whole listing did not find. A listing that is not
        whole (it hit its bound, or resumes) finds nothing missing: it never changes what is recorded."""
        if seen is None or log is None or not log.carried:
            return
        missing = log.carried - seen
        if not missing:
            return
        container = record.block_containers
        redo = BlocksContainer(
            blocks=[b for b in container.blocks if b.id in missing],
            block_groups=[g for g in container.block_groups if g.id in missing],
        )
        self.logger.warning(f"Record {record.id}: {len(missing)} recorded block(s) have no point in the store, embedding them again")
        await self.index_documents(
            redo, record.org_id, record.id, record.virtual_record_id, is_reconciliation=True,
            record=record, titles=titles, member_blocks=member_blocks,
        )

    async def _apply_locked(self, ctx: TransformContext) -> bool | None:
        record = ctx.record
        record_id = record.id
        virtual_record_id = record.virtual_record_id
        block_containers = record.block_containers
        org_id = record.org_id
        block_ids_to_delete = None
        is_reconciliation = False
        # A changed row's heading, or a re-indexed class's members, may be unchanged blocks left out below.
        titles = table_titles(block_containers.blocks, block_containers.block_groups)
        member_blocks = block_containers.blocks
        log = _POINTED.get()

        if (
            ctx.reconciliation_context
            and ctx.reconciliation_context.blocks_to_index_ids is not None
        ):
            is_reconciliation = True
            blocks_to_index_ids = ctx.reconciliation_context.blocks_to_index_ids
            block_ids_to_delete = ctx.reconciliation_context.block_ids_to_delete or set()
            rekey_ids = ctx.reconciliation_context.rekey_ids or {}
            recorded = ctx.reconciliation_context.recorded_points
            if log is not None and not rekey_ids:
                # Blocks this run leaves alone keep the point the previous run recorded for them; with no previous set, nothing says.
                log.recordable = recorded is not None

            if not blocks_to_index_ids and not block_ids_to_delete and not rekey_ids:
                self.logger.debug(
                    f"Reconciliation: No changes detected for record {record_id}"
                )
                all_ids = {b.id for b in block_containers.blocks} | {g.id for g in block_containers.block_groups}
                if log is not None and recorded is not None:
                    log.carried = set(recorded) & all_ids
                seen = await self._sweep_stray_points(record, block_containers)
                if not (recorded is None and seen is not None and not seen and all_ids):
                    await self._heal_lost_points(record, seen, log, titles, member_blocks)
                    return True
                # Nothing says which blocks had a point, and the store holds none for the record: a trash or a failure
                # removed them while its stored blocks stayed (a restore after a trash during indexing). Embedded whole.
                self.logger.warning(f"Record {record_id}: no points in the store for unchanged blocks, embedding every block")
                blocks_to_index_ids = all_ids

            # Shallow copy with only blocks/block_groups that need indexing
            if _point_policy() == "C":
                blocks_to_index_ids = _with_whole_tables(
                    block_containers.blocks, blocks_to_index_ids, any_deleted=bool(block_ids_to_delete)
                )
            if rekey_ids:
                blocks_to_index_ids, block_ids_to_delete = await self._move_points_to_new_ids(
                    record, rekey_ids, set(blocks_to_index_ids), set(block_ids_to_delete),
                    recorded=ctx.reconciliation_context.recorded_points,
                )
                if not blocks_to_index_ids and not block_ids_to_delete:
                    self.logger.debug(f"Re-key: every block of record {record_id} moved, nothing to embed")
                    # The moved points were written from payloads read moments earlier: membership is re-applied from the graph, and
                    # a record deleted meanwhile is released, as after any other write of points.
                    with stage("vector.cleanup"):
                        if not await self._cleanup_orphaned_embeddings_if_needed(record_id, virtual_record_id, org_id, record):
                            await self._resync_membership_after_write(virtual_record_id, record_id, record_checked=True)
                    await self._sweep_stray_points(record, record.block_containers)
                    return True
            if log is not None and not rekey_ids and recorded is not None:
                log.carried = {i for i in recorded if i not in blocks_to_index_ids} & (
                    {b.id for b in record.block_containers.blocks} | {g.id for g in record.block_containers.block_groups})
            block_containers = BlocksContainer(
                blocks=[b for b in block_containers.blocks if b.id in blocks_to_index_ids],
                block_groups=[
                    bg for bg in block_containers.block_groups
                    if bg.id in blocks_to_index_ids
                ],
            )

        indexed = await self.index_documents(
            block_containers,
            org_id,
            record_id,
            virtual_record_id,
            block_ids_to_delete=block_ids_to_delete,
            is_reconciliation=is_reconciliation,
            record=record,
            titles=titles,
            member_blocks=member_blocks,
        )
        with stage("vector.stray_sweep"):
            if not is_reconciliation and is_fresh_vrid(virtual_record_id):
                swept = await self._sweep_stray_points(record, record.block_containers, first_index=True)
            else:
                swept = await self._sweep_stray_points(record, record.block_containers)
        await self._heal_lost_points(record, swept, log, titles, member_blocks)
        return indexed

    async def _move_points_to_new_ids(
        self,
        record: "Record",
        rekey_ids: dict[str, str],
        blocks_to_index_ids: set[str],
        block_ids_to_delete: set[str],
        recorded: set[str] | None = None,
    ) -> tuple[set[str], set[str]]:
        """Move the points of unchanged blocks from their old ids to their content-derived ids, with the stored vectors: all or nothing.

        *recorded*: the old ids of the blocks that had a point when the record was last indexed (its reconciliation metadata), when that
        was recorded: the verification then expects exactly those. Without it (a record that predates it) a block is expected to have
        a point when the writers would give it one (``_embeds_a_point``).

        A record indexed before block ids followed content has its points under random block ids. Its blocks of unchanged content
        keep their vectors, but only if the move can be shown complete first. Pass one reads every stored point of the record's blocks
        (under their old ids, and under their new ids when an earlier run already moved some), window by window and verified against
        the store's count, and checks that every point can move (it has a vector, and lists only rows of this revision) and that every
        block that gets a point has one. Anything short of that (a read that fails or does not verify, a store that cannot return
        vectors, a point that cannot move, a block whose point is gone) and the whole record is embedded instead: a record is never
        moved in part. Pass two reads the windows again with their vectors, writes the points under the new ids, and only then deletes
        the old ids. Points already under their new id (a retry after a failed run) are recognised, so a retry continues the move.
        Returns the updated ``(blocks_to_index_ids, block_ids_to_delete)``.
        """
        vrid, org_id = record.virtual_record_id, org_for_filter(record.org_id, match_bound=True)
        new_by_old = dict(rekey_ids)
        # A block that is embedded anyway (a table that changed) is not moved: its old points are deleted.
        for old, new in list(new_by_old.items()):
            if new in blocks_to_index_ids:
                block_ids_to_delete.add(old)
                del new_by_old[old]
        if not new_by_old:
            return blocks_to_index_ids, block_ids_to_delete
        old_by_new = {new: old for old, new in new_by_old.items()}
        collection_name = self.collection_registry.resolve_write_collection(self._record_context(record.org_id, record))
        blocks_by_id: dict[str, Block | BlockGroup] = {b.id: b for b in record.block_containers.blocks}
        blocks_by_id.update({g.id: g for g in record.block_containers.block_groups})
        old_ids = sorted(new_by_old)
        windows = [old_ids[i:i + _REKEY_BLOCKS_PER_READ] for i in range(0, len(old_ids), _REKEY_BLOCKS_PER_READ)]

        def embed_whole_record(reason: str) -> tuple[set[str], set[str]]:
            for old in old_ids:
                platform_events.emit("vector.rekey.fell_back", reason=reason)
                blocks_to_index_ids.add(new_by_old[old])
                block_ids_to_delete.add(old)
            return blocks_to_index_ids, block_ids_to_delete

        def window_ids(window: list[str]) -> list[str]:
            return [*window, *(new_by_old[o] for o in window)]

        def is_old(point: VectorPoint) -> bool:
            return (point.payload.get("metadata") or {}).get("blockId") in new_by_old

        def rows_of(point: VectorPoint) -> list[str]:
            meta = point.payload.get("metadata") or {}
            return [meta.get("blockId"), *(meta.get("rowBlockIds") or ())]

        try:
            # Pass one: verify. Only ids are kept; the vectors of a window are dropped with it.
            covered: set[str] = set()  # old ids some stored point speaks for: as its blockId or in rowBlockIds
            anchors: set[str] = set()  # old ids that are the blockId of a stored point (what the recorded set names)
            counts: list[int] = []
            for window in windows:
                points = await self._read_points_whole(collection_name, org_id, vrid, window_ids(window))
                counts.append(sum(is_old(p) for p in points))
                for point in points:
                    if is_old(point):
                        if point.dense_vector is None or any(r not in new_by_old for r in rows_of(point)):
                            return embed_whole_record("unmovable")
                        covered.update(rows_of(point))
                        anchors.add(rows_of(point)[0])
                    else:  # already under its new id: an earlier run moved it
                        covered.update(old_by_new[r] for r in rows_of(point) if r in old_by_new)
                        anchors.update(old_by_new[r] for r in rows_of(point)[:1] if r in old_by_new)
            if recorded is not None:
                # What the writer recorded: a recorded block whose point is gone lost it; a block never recorded never had one.
                if any(old in recorded and old not in anchors for old in old_ids):
                    return embed_whole_record("missing")
                uncovered = []
            else:
                uncovered = [blocks_by_id.get(new_by_old[old]) for old in old_ids if old not in covered]
            if uncovered:
                code_units = await self._code_unit_ids(record) if any(i is not None and _is_code_item(i) for i in uncovered) else frozenset()
                needs_model = any(
                    i is not None and not isinstance(i, BlockGroup)
                    and str(getattr(i.type, "value", i.type)).lower() in ("image", "drawing") for i in uncovered)
                multimodal = bool(await self.get_embedding_model_instance()) if needs_model else False
                if any(_embeds_a_point(i, code_unit_ids=code_units, multimodal=multimodal) for i in uncovered):
                    return embed_whole_record("missing")
            # Pass two: move, window by window.
            index_of = {b.id: b.index for b in record.block_containers.blocks}
            group_index_of = {g.id: g.index for g in record.block_containers.block_groups}
            rev = _attempt_rev(vrid)
            for window, expected in zip(windows, counts, strict=True):
                moving = [p for p in await self._read_points_whole(collection_name, org_id, vrid, window_ids(window)) if is_old(p)]
                if len(moving) != expected:
                    return embed_whole_record("error")  # the store changed between the passes: nothing is trusted
                writes: list[VectorPoint] = []
                for point in moving:
                    payload = point.payload
                    meta = dict(payload.get("metadata") or {})
                    new_block = new_by_old[meta["blockId"]]
                    meta["blockId"] = new_block
                    if new_block in group_index_of:  # a group point carries the group's index in blockGroupIndex, never in blockIndex
                        meta["blockGroupIndex"] = group_index_of[new_block]
                    elif new_block in index_of:
                        meta["blockIndex"] = index_of[new_block]
                    if meta.get("rowBlockIds"):
                        meta["rowBlockIds"] = [new_by_old[r] for r in meta["rowBlockIds"]]
                    if rev is not None:
                        meta[POINT_REV] = rev
                    # The id keeps the epoch of the point being moved: a point written after a reset is salted by its own token, so
                    # a stale batch of another epoch cannot replace it, and the first token keeps the plain id. The payload (epoch
                    # token, precision tag) is carried over unchanged.
                    own_epoch = meta.get(POINT_EPOCH)
                    writes.append(VectorPoint(
                        id=deterministic_point_id(
                            meta, payload.get("page_content", ""), Fence(collection_name, own_epoch) if own_epoch else None,
                        ),
                        dense_vector=point.dense_vector, sparse_vector=point.sparse_vector, payload={**payload, "metadata": meta},
                    ))
                for start in range(0, len(writes), _REKEY_PAGE):
                    await self.vector_db_service.upsert_points(collection_name, writes[start:start + _REKEY_PAGE])
        except VectorsNotFetchable:
            return embed_whole_record("unsupported")
        except Exception as e:  # a read that failed or does not verify: embedding the record is always correct
            self.logger.warning(f"Re-key of {vrid} could not be verified, embedding the record instead: {error_text(e)}")
            return embed_whole_record("error")
        for start in range(0, len(old_ids), _REKEY_PAGE):
            await self.delete_blocks_by_ids(set(old_ids[start:start + _REKEY_PAGE]), vrid, collection_name, org_id=org_id)
        platform_events.emit("vector.blocks.rekeyed", store=self.vector_db_service.get_service_name(), count=float(len(old_ids)))
        log = _POINTED.get()
        if log is not None:  # the points now under their new ids are the ones this move wrote (or an earlier try of it did)
            log.wrote.update(new_by_old[o] for o in anchors)
        return blocks_to_index_ids, block_ids_to_delete

    async def _code_unit_ids(self, record: "Record") -> frozenset[str]:
        """The blocks and groups the code writer gives a unit (a point) of their own, found by running the writer on the record's code."""
        container = record.block_containers
        code_blocks = [b for b in container.blocks if _is_code_block(b)]
        class_groups = [g for g in container.block_groups if g.sub_type == GroupSubType.CODE_CLASS]
        if not code_blocks and not class_groups:
            return frozenset()
        context = _record_context_line(record)
        documents = await to_thread_in(
            _record_cpu(_code_step_data(container.blocks, class_groups, context)),
            code_documents_for_record, code_blocks, class_groups, record.virtual_record_id, record.org_id,
            context, member_blocks=container.blocks,
        )
        return frozenset(d.metadata["blockId"] for d in documents)

    async def _read_points_whole(
        self, collection_name: str, org_id: str, virtual_record_id: str, block_ids: list[str],
    ) -> list[VectorPoint]:
        scroll_filter = await self.vector_db_service.filter_collection(
            must={"orgId": org_id, "virtualRecordId": virtual_record_id, "blockId": block_ids}
        )
        await self.vector_db_service.make_searchable(collection_name)  # a point written a moment ago is in neither the scroll nor the count
        points: list[VectorPoint] = []
        offset = None
        while True:
            page = await self.vector_db_service.scroll_with_vectors(collection_name, scroll_filter, _REKEY_PAGE, offset)
            points.extend(page.points or [])
            if not page.next_offset or page.next_offset == offset:
                break
            offset = page.next_offset
        # A positional cursor can repeat a point and skip another: one entry per point id, so the count check below sees the skip.
        points = list({p.id: p for p in points}.values())
        # Complete or an error: a store can answer a scroll with fewer points than it holds, and a block counted as moved loses
        # its old points. The store's own count of the same filter must agree with what was read.
        counted = await self.vector_db_service.count_points(collection_name, scroll_filter)
        if counted != len(points):
            raise PartialResult(f"{collection_name}: the scroll saw {len(points)} points and the store counts {counted}")
        return points

    async def _still_current(self, record: "Record") -> bool:
        """Asked before each delete batch of the sweep: the virtual record's lease is still this run's, and the record is still on this
        run's revision (and readable)."""
        try:
            await _require_lease("the stray sweep")
            return not await self._run_superseded(record)
        except LeaseLost:
            raise  # the lease is gone: the run stops and the delivery is handed back, it does not just skip a sweep
        except Exception:  # cannot tell: nothing more is deleted
            return False

    async def _run_superseded(self, record: "Record", *, own_pending: bool = False) -> bool:
        """Whether the stored record is no longer the revision this run indexed (a newer run took the record meanwhile, for instance after
        this one lost its lease): its virtual record or its content checksum differs. The sweep deletes by what this run's revision
        holds, so it must not run against another one.

        ``own_pending``: a run that writes a replacement copy (``keep_old_copy``) writes under the record's pending virtual record while
        the record still serves the old one. With it, the run is current while the record names its virtual record as either the served
        or the pending one; another virtual record in both places means another run replaced it. The completion check passes it (a
        missing point of the run's own copy is written again); the stray sweep does not (it never deletes from a copy not yet served)."""
        # A failed read raises (an outage is not a deletion): every caller treats an error as "cannot tell".
        doc = await self.graph_provider.get_document(record.id, CollectionNames.RECORDS.value, raise_on_error=True)
        if doc is None:
            return True  # deleted: the orphan cleanup releases its points, not the sweep
        if not isinstance(doc, dict):
            return False
        current_vrid, current_md5 = doc.get("virtualRecordId"), doc.get("md5Checksum")
        own_copy_pending = own_pending and keep_old_copy.pending_of(doc) == record.virtual_record_id
        if current_vrid and current_vrid != record.virtual_record_id and not own_copy_pending:
            return True
        run_md5 = record.md5_hash if isinstance(record.md5_hash, str) else None
        return bool(current_md5 and run_md5 and current_md5 != run_md5)

    async def _sweep_stray_points(
        self, record: "Record", revision: BlocksContainer | None, *, first_index: bool = False,
    ) -> "frozenset[str] | None":
        """Drop the record's points that *revision* (its whole current container) does not reference.
        Best effort: the record is already searchable, so a failure here is logged and not raised. Returns the kept blocks the listing
        found a point for when it listed the record whole, else None.

        *first_index*: this run minted the virtual record id for the record's first index, so no point existed under it before this run
        and this run wrote only blocks of *revision*: there is nothing to drop and the listing is skipped. The store is still made
        searchable, which is the one effect of the sweep a first index relies on. A run that did not mint the id (a redelivery after a
        cut, a rebuild) never passes it."""
        if not sweep_enabled() or revision is None or not record.org_id or not record.virtual_record_id:
            return None
        vrid = record.virtual_record_id
        if first_index:
            try:
                await self.vector_db_service.make_searchable(self.collection_registry.resolve_write_collection(
                    self._record_context(record.org_id, record)))
            except LeaseLost:
                raise
            except Exception as e:  # a backstop must not fail an indexed record
                log_failure(
                    self.logger, "stray_sweep.refresh_failed", e,
                    level=logging.WARNING, include_error_text=False, virtual_record_id=vrid,
                )
            return None
        try:
            if await self._run_superseded(record):
                self.logger.info(f"Stray point sweep of {vrid} skipped: the record is on another revision now")
                return None
        except Exception as e:  # cannot tell: a backstop that cannot tell does not delete
            log_failure(
                self.logger, "stray_sweep.record_read_failed", e,
                level=logging.WARNING, include_error_text=False, virtual_record_id=vrid,
            )
            return None
        keep = {b.id for b in revision.blocks} | {g.id for g in revision.block_groups}
        keep |= {self.record_summary_block_id(vrid), code_residue_block_id(vrid)}
        try:
            collection_name = self.collection_registry.resolve_write_collection(
                self._record_context(record.org_id, record))
            # A record larger than one pass lists is swept in steps: the next pass of this revision resumes where the last stopped.
            where = (record.org_id, vrid, hash(frozenset(keep)))
            await self.vector_db_service.make_searchable(collection_name)  # the listing must see what this run just wrote
            result = await sweep_stray_points(
                self.vector_db_service, collection_name,
                org_id=org_for_filter(record.org_id, match_bound=True), virtual_record_id=vrid, keep_block_ids=keep,
                resume=self._sweep_resume.pop(where, None),
                may_delete=lambda: self._still_current(record),
                fence=lambda: _fenced("the stray sweep"),
            )
            if result.next_offset is not None:
                self._sweep_resume[where] = result.next_offset
                while len(self._sweep_resume) > _SWEEP_RESUME_RECORDS:
                    self._sweep_resume.pop(next(iter(self._sweep_resume)))
            return result.seen_blocks
        except LeaseLost:
            raise
        except Exception as e:  # a backstop must not fail an indexed record
            log_failure(
                self.logger, "stray_sweep.failed", e,
                level=logging.WARNING, include_error_text=False, virtual_record_id=vrid,
            )
        return None

    # ------------------------------------------------------------------
    # Record summary helpers
    # ------------------------------------------------------------------

    @staticmethod
    def record_summary_block_id(virtual_record_id: str) -> str:
        return f"{virtual_record_id}{RECORD_SUMMARY_BLOCK_ID_SUFFIX}"

    @staticmethod
    def _build_record_summary_document(
        record_id: str,
        virtual_record_id: str,
        org_id: str,
        semantic_metadata: "SemanticMetadata",
    ) -> Document | None:
        summary = (semantic_metadata.summary or "").strip()
        # Text with nothing to embed (zero-width or other invisible format characters) is no summary: the writer would drop it,
        # after the old summary point was already deleted. Like an empty summary, it leaves the previous point in place: deleting it
        # here would also erase a good summary whenever a model run answers with nothing but format characters, and a re-classification
        # of unchanged content replaces the point as soon as one run gives text.
        if not _embeddable(summary):
            return None
        metadata: dict = {
            "virtualRecordId": virtual_record_id,
            "blockId": VectorStore.record_summary_block_id(virtual_record_id),
            "orgId": org_id,
            "isBlockGroup": False,
            "isBlock": False,
            "isRecordSummary": True,
            "blockType": BlockType.RECORD_SUMMARY.value,
        }
        return Document(page_content=summary, metadata=metadata)

    async def _refresh_record_summary_documents(
        self,
        documents_to_embed: list,
        record: "Record",
        org_id: str,
        record_id: str,
        virtual_record_id: str,
    ) -> None:
        semantic_metadata = getattr(record, "semantic_metadata", None)
        if semantic_metadata is None:
            return
        summary_doc = self._build_record_summary_document(
            record_id, virtual_record_id, org_id, semantic_metadata
        )
        if summary_doc:
            documents_to_embed.extend(_bounded_documents(summary_doc.page_content, summary_doc.metadata))

    # ------------------------------------------------------------------
    # Image helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _image_block_description(block: Block) -> str:
        """Best-effort human-readable text for an image block's vector payload.

        Image ``page_content`` must never hold the raw base64 data URI — it is
        useless for lexical/BM25 search, bloats point payloads, and can leak
        image bytes into DB text indexes. The base64 URI itself always remains
        recoverable from blob storage via blockId.

        Prefers the description `ImageDescriber` wrote before the record was
        stored, since parser-captured captions are empty for most PDFs; falls
        back to caption/footnote/annotation metadata, then to an empty string.
        The author's alt text (``media_metadata.alt_text``) is added to either.
        """
        image_metadata = getattr(block, "image_metadata", None)
        if image_metadata is None:
            return ""
        alt_text = getattr(getattr(block, "media_metadata", None), "alt_text", None)
        alt_text = alt_text.strip() if isinstance(alt_text, str) else ""
        described = getattr(image_metadata, "description", None)
        if isinstance(described, str) and described.strip():
            described = described.strip()
            # The author's alt names what a generated description can only
            # depict ("Revenue FY26" vs "a bar chart").
            if alt_text and alt_text.lower() not in described.lower():
                return f"{described} {alt_text}"
            return described
        parts: List[str] = []
        for field in ("captions", "footnotes", "annotations"):
            values = getattr(image_metadata, field, None)
            if values:
                parts.extend(v for v in values if v)
        if alt_text and alt_text not in parts:
            parts.append(alt_text)
        return " ".join(parts).strip()

    async def _normalize_image_to_base64(self, image_uri: str) -> str | None:
        """Delegates to the shared ``app.utils.image_utils`` helper.

        Kept as an instance method (rather than removed) since it is part of
        this class's existing public-ish surface and covered by tests; the
        actual parsing logic lives in one place shared with the multimodal
        embedding providers.
        """
        return normalize_image_to_base64(image_uri)

    async def index_record_summary(
        self,
        record_id: str,
        virtual_record_id: str,
        org_id: str,
        semantic_metadata: SemanticMetadata,
        record: Optional["Record"] = None,
    ) -> None:
        """Embed the record-level summary after extraction completes."""
        summary_doc = self._build_record_summary_document(
            record_id, virtual_record_id, org_id, semantic_metadata
        )
        if summary_doc is None:
            return
        summary_docs = _bounded_documents(summary_doc.page_content, summary_doc.metadata)

        # The enrich phase can reach here without the index phase having built
        # the model on this instance — vector-store indexing skipped, or
        # enrichment deferred and resumed elsewhere. Without this
        # self.dense_embeddings is still None and the first use surfaces as an
        # AttributeError far from its cause, after the delete below has already
        # dropped the old summary block.
        collection_name = await self._collection_with_model(org_id, record)

        summary_block_id_set = {f"{virtual_record_id}{RECORD_SUMMARY_BLOCK_ID_SUFFIX}"}
        with stage("vector.delete"):
            await self.delete_blocks_by_ids(summary_block_id_set, virtual_record_id, collection_name, org_id=org_id)
        # The stamp is computed under the organisation of the record (enforced context checks read the ambient one), so a caller
        # with none bound gets the one it names; a context already bound is left as it is.
        try:
            current_or_system()
            org_scope: contextlib.AbstractContextManager = contextlib.nullcontext()
        except MissingOrgContext:
            org_scope = for_org(org_id, job="index_record_summary") if org_id else contextlib.nullcontext()
        # Written outside ``apply``, so its bump is sent here, before the first write, for the whole of the write and its resync.
        with org_scope:
            async with _bump_unless_fresh(virtual_record_id):
                # The record in hand is the fallback, as in ``apply``: a graph read that finds no record for the id
                # (a lagging read, a replay) must not leave the summary point without its connector.
                tokens = await self._bind_membership(virtual_record_id, record, org_id=org_id)
                # Written outside ``apply``, so it collects the epochs it wrote under itself and is checked once it is written.
                own = _PointLog()
                handle = _POINTED.set(own)
                try:
                    missing = await self._write_and_verify(summary_docs, record_id, collection_name)
                    if missing:
                        # No lease is held here, so the verify only reports. The point's id is derived from its content, so one more write
                        # is idempotent; a lagging replica or a lost write gets one chance before the stage is failed (and its model call repeated).
                        missing = await self._write_and_verify(summary_docs, record_id, collection_name)
                finally:
                    _POINTED.reset(handle)
                    reset_membership_context(tokens)
                if own.tokens:
                    await self.require_epochs_current({c: sorted(t) for c, t in own.tokens.items()})
                # The membership and the stamp were read before the embedding: what changed meanwhile is applied now, as for the other points
                await self._resync_membership_after_write(virtual_record_id, record_id)
                await self._check_for_leaks(collection_name, org_id, virtual_record_id)
                if missing:
                    # The old summary point is already deleted: report the record as without a summary rather than as indexed.
                    raise IndexingError(
                        f"Summary point of record {record_id} was not stored",
                        details={"record_id": record_id},
                    )
        self.logger.debug("Indexed record summary for record %s", record_id)

    async def _collection_with_model(self, org_id: str, record: Optional["Record"]) -> str:
        """The record's collection, with the embedding model built on this instance first: a path
        outside the index phase (enrichment, a backfill) can reach here without it."""
        with stage("embed.setup"):
            if self.dense_embeddings is None:
                try:
                    await self.get_embedding_model_instance()
                except Exception as e:
                    raise IndexingError(
                        "Failed to get embedding model instance",
                        details={"error": str(e)},
                    ) from e
            return await self._ensure_collection(org_id, record, self.embedding_size)

    async def index_class_units(
        self,
        record_id: str,
        virtual_record_id: str,
        org_id: str,
        block_containers: BlocksContainer,
        record: object | None = None,
        stored_now: Callable[[], Awaitable[BlocksContainer | None]] | None = None,
    ) -> int:
        """Embed only the class header units and the residue unit of a stored record; returns how many
        were written.

        For records indexed before those units existed (the class-units backfill). The record's block
        points, its blob and its pipeline stages are left as they are; point ids are derived from the
        unit, so a second call overwrites rather than duplicates. ``record`` needs only the fields the
        collection and the units' context line read (connector, name, external id).

        ``stored_now`` is asked once the units are written: the stored record as it is now. Units a reindex
        superseded meanwhile are dropped again and not counted (``_drop_superseded_units``).
        """
        groups = [g for g in block_containers.block_groups if g.sub_type == GroupSubType.CODE_CLASS]
        context = _record_context_line(record)
        documents = await to_thread_in(
            _RECORD_CPU,
            code_documents_for_record,
            [], groups, virtual_record_id, org_id, context, member_blocks=block_containers.blocks,
        )
        if not documents:
            return 0
        collection_name = await self._collection_with_model(org_id, record)
        # Written outside ``apply``: its bump is sent here, before the first write, for the whole of the write and its resync.
        async with _bump_unless_fresh(virtual_record_id):
            tokens = await self._bind_membership(virtual_record_id, org_id=org_id)
            try:
                missing = await self._write_and_verify(documents, record_id, collection_name)
                stale, residue_missing = await self._drop_superseded_units(
                    documents, groups, await stored_now(), record_id, virtual_record_id, org_id, context, collection_name,
                ) if stored_now else (set(), set())
                missing |= residue_missing
            finally:
                reset_membership_context(tokens)
            # What changed in the membership while the units were embedded is applied now, as for the other points.
            await self._resync_membership_after_write(virtual_record_id, record_id)
        await self._check_for_leaks(collection_name, org_id, virtual_record_id)
        if missing:
            # This write holds no lease, so nothing is sent again: the backfill counts the record failed, not as written.
            raise IndexingError(
                f"Class units of record {record_id} are incomplete: {len(missing)} of {len(documents)} are missing",
                details={"record_id": record_id},
            )
        return sum(d.metadata["blockId"] not in stale for d in documents)

    async def _drop_superseded_units(
        self, documents: list[Document], groups: list, now: BlocksContainer | None, record_id: str,
        virtual_record_id: str, org_id: str, context: str, collection_name: str,
    ) -> tuple[set[str], set[str]]:
        """Remove the units just written that the stored record ``now`` no longer holds; returns their ids, and the point ids of
        the replacement residue still missing after its write (the old residue is already deleted then, so the caller must fail).

        A class id it no longer holds is removed (a kept id's unit stays: no reconcile re-embeds an
        unchanged class), and a residue built from older text is replaced by the current one.
        """
        stale = {g.id for g in groups} - {
            g.id for g in (now.block_groups if now else []) if g.sub_type == GroupSubType.CODE_CLASS}
        residue = [d for d in documents if d.metadata.get("unitKind") == RESIDUE_UNIT_KIND]
        residue_now = await to_thread_in(
            _RECORD_CPU,
            code_residue_documents, now.blocks, virtual_record_id, org_id, context) if now else []
        if [d.page_content for d in residue_now] != [d.page_content for d in residue]:
            stale.add(code_residue_block_id(virtual_record_id))
        if stale:
            # Nothing else would remove them: no stored metadata names these ids any more.
            await self.delete_blocks_by_ids(stale, virtual_record_id, collection_name, org_id=org_id)
        missing: set[str] = set()
        if residue_now and code_residue_block_id(virtual_record_id) in stale:
            missing = await self._write_and_verify(residue_now, record_id, collection_name)
        return stale, missing

    async def virtual_records_with_residue_units(self, records: list[tuple[str, str, object]]) -> set[str]:
        """Which of ``records`` ((org id, virtual record id, record)) already have a residue unit, so were indexed
        by code that writes it and the class units both: one scroll per collection for all of them, never one
        query per record. It filters on ``blockId`` and ``virtualRecordId``, as block deletes do, so it needs no
        payload index of its own."""
        by_collection: dict[str, list[str]] = {}
        for org_id, virtual_record_id, record in records:
            name = await self._collection_with_model(org_id, record)
            by_collection.setdefault(name, []).append(virtual_record_id)
        found: set[str] = set()
        for name, virtual_record_ids in by_collection.items():
            scroll_filter = await self.vector_db_service.filter_collection(
                must={"virtualRecordId": virtual_record_ids,
                      "blockId": [code_residue_block_id(v) for v in virtual_record_ids]},
            )
            offset = None
            while True:
                page = await self.vector_db_service.scroll(
                    collection_name=name, scroll_filter=scroll_filter, limit=_RESIDUE_UNIT_SCAN_PAGE,
                    offset=offset, with_payload=[VIRTUAL_RECORD_ID_FIELD],
                )
                for point in page.points or []:
                    vrid = VectorChunkPayload.from_dict(point.payload or {}).metadata.virtualRecordId
                    if vrid:
                        found.add(vrid)
                if not page.next_offset or page.next_offset == offset:
                    break
                offset = page.next_offset
        return found

    # ------------------------------------------------------------------
    # Collection resolution (delegates lifecycle to CollectionRegistry so a
    # future non-default CollectionStrategy needs no VectorStore changes)
    # ------------------------------------------------------------------

    def _record_context(self, org_id: str, record: Optional["Record"]) -> RecordContext:
        """Build the context this record's collection is resolved from.

        Goes through ``RecordContext.from_record`` rather than reading the
        fields here, because the dedup path builds the same context from a
        graph document and the two are compared to decide whether to skip
        indexing. One normalisation, two entry points.

        The embedding model is carried too: it is not on the record, and
        without it a per-embedding-model strategy would map every model onto
        one collection.
        """
        if record is None:
            return RecordContext(
                org_id=org_id,
                embedding_model=self.model_name,
                embedding_dimension=self.embedding_size,
            )
        return RecordContext.from_record(
            record,
            org_id,
            embedding_model=self.model_name,
            embedding_dimension=self.embedding_size,
        )

    async def _ensure_collection(
        self,
        org_id: str,
        record: Optional["Record"],
        embedding_size: int,
    ) -> str:
        """Resolve + create (if needed) the collection this record's points belong in.

        Returned name is threaded explicitly through every downstream call in
        this indexing pass rather than stored on ``self`` — a future
        multi-collection strategy can vary this per record, and concurrent
        records processed by the same VectorStore instance must not race on
        shared mutable state.
        """
        ctx = self._record_context(org_id, record)
        collection_name = await self.collection_registry.ensure_collection(
            ctx, embedding_size
        )
        await self._reconcile_storage_layout(collection_name, embedding_size)
        return collection_name

    async def _reconcile_storage_layout(
        self, collection_name: str, embedding_size: int
    ) -> None:
        """Nudge a pre-existing collection toward the current storage layout.

        Opt-in, and deliberately so. Each step makes the vector store rewrite
        every segment: heavy I/O, a transient near-doubling of disk, and a memory
        spike. Run automatically on every service start it would fire unattended,
        on every replica, with no disk headroom check — and an interrupted rewrite
        leaves both the old and new segments behind, so repeated interruptions
        grow the collection until it can no longer be loaded at all.

        Operators enable it once, with headroom confirmed, via
        VECTOR_STORAGE_RECONCILE_ENABLED. Collections created with the current
        layout need nothing; this exists only to migrate older ones (Qdrant's
        on-disk defaults, an OpenSearch index that predates stemmed text).
        """
        if not _storage_reconcile_enabled():
            return
        try:
            await self.vector_db_service.reconcile_storage_layout(
                collection_name=collection_name,
                config=self.collection_registry.build_collection_config(
                    embedding_size
                ),
            )
        except Exception as e:
            self.logger.warning(
                "Storage-layout reconcile skipped for %s: %s",
                collection_name,
                error_text(e),
            )

    async def _resync_membership_after_write(
        self,
        virtual_record_id: str,
        record_id: str | None = None,
        *,
        coverage: WriteCoverage | None = None,
        record_checked: bool = False,
    ) -> None:
        """Re-apply membership from graph once the points for this VRID exist.

        Membership is bound before embedding and the points land minutes later, so
        any set_payload issued in between (a duplicate attach, a move) is either
        overwritten by the upsert or lands while no points exist yet and silently
        matches nothing. Recomputing after the write closes both windows and is
        idempotent when nothing changed.

        It also closes a window nothing else covers. The per-VRID lock guards the
        membership write and the delete, but not the embed→upsert stretch between
        them — and it cannot, because embedding takes minutes and holding it there
        would block every delete for that VRID. If the record is deleted mid-embed,
        the delete matches no points (none written yet) and removes the VRID→doc
        mapping, and the upsert then lands points for a record that no longer
        exists — unreachable, since the mapping that would find them is gone.

        The orphan branch is entered only after positively confirming that the
        record we just indexed is absent. Inferring it from an empty VRID lookup
        instead would mean every ordinary index could delete the points it just
        wrote if that lookup ever came back empty for an unrelated reason — far
        more blast radius than the stale membership this method otherwise risks.

        ``coverage`` says what the caller's write covered (see ``WriteCoverage``). A first write that covered every chunk, by a run
        that holds an open token, may skip the recomputation when nothing changed (see ``membership_seq``); every other call
        recomputes membership as before.

        ``record_checked`` says the caller read the record after its last write and found it there
        (``_cleanup_orphaned_embeddings_if_needed``, which raises when its read fails), so it is not read again.
        """
        try:
            if record_id and not record_checked and await self._record_is_gone(record_id):
                self.logger.warning(
                    "Record %s disappeared while it was being indexed; "
                    "reconciling virtual record %s so its points are not orphaned",
                    record_id,
                    virtual_record_id,
                )
                # Deletes only when no record references the VRID, behind its own
                # confirming re-read.
                await _require_lease("the release of an orphaned virtual record")
                await self._release_abandoned(org_for_filter(), virtual_record_id)
                return

            expected = self._resync_expectation(virtual_record_id, coverage)
            await sync_vector_membership(
                self.vector_db_service,
                self.collection_locator,
                self.graph_provider,
                virtual_record_id,
                self.logger,
                expected=expected,
                written_collection=coverage.collection if expected is not None and coverage is not None else None,
            )
        except LeaseLost:
            raise
        except Exception as e:
            # Non-fatal: the points are already written and correct apart from
            # membership, so failing the whole index would discard good work.
            # The per-connector backfill is the designed repair path, so it is
            # asked for here rather than left to an operator reading the log.
            unavailable = store_unavailable(self.vector_db_service, e) is not None
            log_failure(
                self.logger,
                "membership.resync_deferred" if unavailable else "membership.resync_failed",
                e,
                level=logging.WARNING if unavailable else logging.ERROR,
                include_error_text=False,
                virtual_record_id=virtual_record_id,
                record_id=record_id,
            )
            # With the store out of reach the marker is unlikely to land either; its own failure line would only repeat this one.
            await mark_scope_stale(
                self.vector_db_service, self.collection_locator, virtual_record_id, None if unavailable else self.logger,
            )
            if unavailable:
                # A store outage is not a membership problem: a walk now would only fail every VRID of the connector on
                # the same slow store, and spend the backfill's attempts. This one VRID is synced again from the broker.
                await self._queue_membership_sync(record_id, virtual_record_id)
            else:
                await self._request_membership_repair(record_id, virtual_record_id)

    @staticmethod
    def _resync_expectation(virtual_record_id: str, coverage: WriteCoverage | None) -> BoundMembership | None:
        """What this run bound onto its points, when the resync after them may be skipped: the skip is on, the write covered every
        chunk of the record, and the run holds the token it opened at the mint."""
        if coverage is None or not coverage.full or not membership_seq.resync_skip_enabled():
            return None
        bound = current_bound()
        if bound is None or bound.sync_token is None or not (coverage.vrid == virtual_record_id == bound.vrid):
            return None
        return bound

    async def _queue_membership_sync(self, record_id: str | None, virtual_record_id: str) -> None:
        """Queue one ``syncVectorMembership`` for a VRID whose resync a store outage stopped: the indexing consumer recomputes
        the membership from the graph and retries it with its own backoff. The consumer does not come through here, so a sync
        that fails again queues nothing more. Never raises: the points are written, and the index must not fail for this."""
        publisher = self.membership_sync_publisher
        if publisher is None:
            return
        try:
            org_id = org_for_filter()
            sent = await publisher.send_event(
                Topic.RECORD_EVENTS.value,
                EventTypes.SYNC_VECTOR_MEMBERSHIP.value,
                {
                    "virtualRecordId": virtual_record_id,
                    "orgId": org_id,
                    "connectorId": await self._connector_of(record_id),
                },
                key=virtual_record_id,
            )
            if not sent:
                raise VectorStoreError("The broker did not accept the membership sync")
        except Exception as exc:
            log_failure(
                self.logger, "membership.sync_queue_failed", exc,
                level=logging.ERROR, include_error_text=False,
                virtual_record_id=virtual_record_id, record_id=record_id,
            )

    async def _connector_of(self, record_id: str | None) -> str | None:
        """The record's connector, which only picks the queued sync's scheduling lane. The graph may be the store that is out,
        so the read is short, and None (the shared lane) is a good enough answer."""
        if not record_id:
            return None
        try:
            async with asyncio.timeout(_CONNECTOR_READ_TIMEOUT_S):
                doc = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value)
        except Exception as exc:
            log_failure(
                self.logger, "membership.connector_read_failed", exc,
                level=logging.DEBUG, include_error_text=False, record_id=record_id,
            )
            return None
        return (doc or {}).get("connectorId")

    async def _request_membership_repair(self, record_id: str | None, virtual_record_id: str) -> None:
        """Have the record's connector walked again by the vector membership backfill, which recomputes every VRID it
        finds from the graph: it picks up an app whose ``vectorMembershipBackfilled`` is clear. Best effort; a failure to
        ask is logged once. Without a record id there is no connector to name, and the line above is all that is left.

        Asked only of a connector the backfill finished: one whose flag is already clear has a walk pending, which this
        record's VRID is part of, and one the backfill gave up on (``vectorMembershipBackfillExhausted``) waits for an
        operator, so a run of failing records arms at most one walk rather than one after every pass."""
        if not record_id:
            return
        try:
            doc = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value)
            connector_id = (doc or {}).get("connectorId")
            if not connector_id:
                return
            app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value)
            if not _membership_walk_wanted(app):
                return
            await self.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.VECTOR_MEMBERSHIP_BACKFILLED: False},
            )
        except Exception as exc:
            # At its class's level: the stale marker the caller wrote is redone anyway, so an outage is a WARNING.
            log_failure(
                self.logger, "membership.repair_request_failed", exc, include_error_text=False,
                virtual_record_id=virtual_record_id, record_id=record_id,
            )

    async def _record_is_gone(self, record_id: str) -> bool | None:
        """True only when the graph positively reports the record as absent; False when it is there.

        A lookup failure returns None, which is falsy: not knowing is not the same
        as knowing it is gone, and the caller uses this to decide whether deleting
        is allowed.
        """
        try:
            # Without raise_on_error a provider answers a failed read with None, which would read as a deletion.
            return (
                await self.graph_provider.get_document(
                    record_id, CollectionNames.RECORDS.value, raise_on_error=True
                )
            ) is None
        except Exception as e:
            log_failure(
                self.logger, "membership.record_check_failed", e,
                level=logging.WARNING, include_error_text=False, record_id=record_id,
            )
            return None

    async def _bind_membership(
        self, virtual_record_id: str, record: Optional["Record"] = None, org_id: str | None = None
    ):
        """Resolve VRID membership and bind it for the points about to be written.

        A resolve failure must not degrade to empty arrays: points would be
        indexed with membership that looks legitimately empty, and only a
        backfill could tell the difference later. Fail the indexing attempt
        instead so it retries.
        """
        try:
            state = await resolve_virtual_record_state(
                self.graph_provider, virtual_record_id, current_record=record
            )
            connector_ids = state.connector_ids
            record_group_ids = state.record_group_ids
            root_record_group_ids = state.root_record_group_ids
        except Exception as e:
            raise VectorStoreError(
                f"Could not resolve vector membership for virtual record {virtual_record_id}",
                details={"virtual_record_id": virtual_record_id, "error": str(e)},
            ) from e
        if not connector_ids:
            self.logger.error(
                "Resolved no connectorIds for virtual record %s — points will be "
                "written without membership and will be invisible to instance-scoped "
                "vector filters until backfilled",
                virtual_record_id,
            )
        # Scope fields (permission model): written while `scope_fields_enabled`. A failure never fails indexing; the
        # point is marked stale and the post-index resync or the back-fill recomputes it.
        scope = None
        bound_org = getattr(record, "org_id", None) or org_id
        if scope_fields_enabled():
            # the summary point has no record in hand: its caller names the org, then the ambient one
            org_id = getattr(record, "org_id", None) or org_id or scope_org_id()
            scope = await scope_fields_for_state(self.graph_provider, state, org_id, self.logger) if org_id else STALE_SCOPE
        opened = fresh_vrid_token(virtual_record_id)
        bound = None if opened is None else BoundMembership(
            vrid=virtual_record_id,
            org_id=bound_org,
            connector_ids=tuple(connector_ids),
            record_group_ids=tuple(record_group_ids),
            root_record_group_ids=tuple(root_record_group_ids),
            complete=state.complete,
            roots_resolved=state.roots_resolved,
            scope=scope,
            sync_token=opened[0],
            refused_mark=opened[1],
        )
        return set_membership_context(
            connector_ids, record_group_ids, root_record_group_ids, scope, bound
        )

    # ------------------------------------------------------------------
    # Embedding model initialisation
    # ------------------------------------------------------------------

    def _on_config_change(self, key: str) -> None:
        """The configuration service's change event (from its watch thread: only sets a flag)."""
        from app.config.constants.service import config_node_constants

        if key in (config_node_constants.AI_MODELS.value, "__CLEAR_ALL__"):
            self._embedding_change_events += 1
            self._embedding_settings_dirty = True
            # Limits take effect without waiting for a record: re-read them on the home loop, never rebuilding a client.
            embed_admission.post_limits_refresh()

    async def get_embedding_model_instance(self, *, rebuild: bool = False) -> bool:
        """Initialise dense embeddings.

        Collection creation is deferred to ``_ensure_collection`` at the point
        a record is actually indexed, since the target collection can depend
        on that record's org/connector under a non-default CollectionStrategy.

        ``rebuild`` is for the explicit rebuild only: it is about to drop the
        records collections, so a saved Ollama dimension is the target width,
        whatever width those collections have. Other models are not affected.

        Returns True if multimodal embedding is active.
        """
        self.logger.debug("Getting embedding model")

        if rebuild:
            # Raises when the settings cannot be read: collections are not recreated at a guessed width.
            saved: list[dict[str, Any]] = (
                await load_ai_models(self.config_service, raise_on_error=True)
            ).get("embedding") or []
            if saved and sets_ollama_dimension(next((c for c in saved if c.get("isDefault")), saved[0])):
                async with self._embedding_model_lock:
                    return await self._build_embedding_model(saved, embedding_client_key(saved), rebuild=True)

        # Nothing changed since the last look (no change event, inside the safety net): the settings are not read at all. The
        # placement pin is another setting and is asked again for every record.
        if (
            self.dense_embeddings is not None
            and not self._embedding_settings_dirty
            and time.monotonic() - self._embedding_checked_at < EMBED_CONFIG_MAX_AGE_SECONDS
            # A rebuild (maybe in another process) changes the collections' width without a settings change event.
            and not await self._ollama_width_changed([self._embedding_entry] if self._embedding_entry else None)
        ):
            await require_embeddings_placement(self.config_service, self._embedding_entry)
            return self.is_multimodal_embedding

        # The flag stays set while the read runs, so a record that arrives meanwhile does not take the fast path with the client the
        # change made stale (it reads too; the read order below keeps the newest). The refresh clears it only when it ends in a
        # usable client and no change event came in since it began.
        try:
            return await self._refresh_embedding_settings(self._embedding_change_events)
        except BaseException:
            self._embedding_settings_dirty = True
            raise

    async def _refresh_embedding_settings(self, events_seen: int) -> bool:
        # Reads are numbered in the order they start: a read that was overtaken by a newer one that has already published must
        # not build or publish what it read (it would put the older settings back, with a fresh timestamp).
        self._embedding_read_seq += 1
        seq = self._embedding_read_seq

        # Settings never saved means the default model, like an empty list.
        try:
            ai_models = await load_ai_models(self.config_service, raise_on_error=True)
        except Exception:
            # An unreadable store is not "no model saved": the default model would be built from it. Stay dirty, so the next record
            # looks again, and go on with the client already built (a first record has none, and fails to be retried).
            self._embedding_settings_dirty = True
            if self.dense_embeddings is not None:
                await require_embeddings_placement(self.config_service, self._embedding_entry)
                return self.is_multimodal_embedding
            raise
        if seq < self._embedding_published_seq and self.dense_embeddings is not None:
            return self.is_multimodal_embedding
        embedding_configs: list[dict[str, Any]] = ai_models.get("embedding") or []
        config_hash = embedding_client_key(embedding_configs)
        entry = next((c for c in embedding_configs if c.get("isDefault")), embedding_configs[0]) if embedding_configs else None
        # On every successful read: the key's limits (and its refresher) are set here, whatever the client does next. A read that
        # started earlier than one that has already applied its limits must not put its older ones back (reads finish in any order).
        if seq > self._limits_applied_seq:
            self._limits_applied_seq = seq
            embed_admission.apply_limits(entry, self.config_service)
        is_local = embed_admission.is_local_entry(entry)

        # The config is read again only on the change event (or the safety net above), so an admin-UI change takes effect from
        # the next record. Rebuilding the client is not free: it opens a fresh
        # HTTP connection pool that the previous one never gets to reuse, and
        # the dimension probe costs an extra embed round trip per record.
        if (
            self.dense_embeddings is not None
            and self._embedding_config_hash == config_hash
            and not await self._ollama_width_changed(embedding_configs)
            and self._embedding_is_local == is_local
        ):
            # A pin saved after the client was built binds it from the next record on (MG-15).
            await require_embeddings_placement(self.config_service, entry)
            self._publish_embedding_check(entry, seq, events_seen)
            return self.is_multimodal_embedding

        async with self._embedding_model_lock:
            if seq < self._embedding_published_seq and self.dense_embeddings is not None:
                return self.is_multimodal_embedding  # a newer read published while this one waited for the lock
            if (
                self.dense_embeddings is not None
                and self._embedding_config_hash == config_hash
                and not await self._ollama_width_changed(embedding_configs)
                and self._embedding_is_local == is_local
            ):
                multimodal = self.is_multimodal_embedding
            else:
                multimodal = await self._build_embedding_model(embedding_configs, config_hash)
            # Only a client that is ready makes the check current: a replacement that failed leaves the settings dirty (the caller).
            self._publish_embedding_check(entry, seq, events_seen)
        return multimodal

    def _publish_embedding_check(self, entry: dict[str, Any] | None, seq: int, events_seen: int) -> None:
        self._embedding_published_seq = max(self._embedding_published_seq, seq)
        if self._embedding_change_events == events_seen:
            self._embedding_settings_dirty = False  # no change event arrived while this read ran
        self._embedding_entry = entry
        self._embedding_checked_at = time.monotonic()

    async def _ollama_width_changed(self, embedding_configs: List[dict] | None) -> bool:
        """Whether the cached Ollama client no longer matches the collections' width.

        A rebuild changes the width without changing the saved settings, and it may have run in
        another process, so the settings hash alone cannot tell. Reuses the registry's short-lived
        resolution; a failed read keeps the client (the dimension guard still protects the writes).
        """
        if self.embedding_provider != "ollama" or not embedding_configs:
            return False
        config = next((c for c in embedding_configs if c.get("isDefault")), embedding_configs[0])
        if not sets_ollama_dimension(config):
            return False
        try:
            resolved = await self.collection_registry.resolve_embedding_config(config)
        except Exception as exc:
            self.logger.warning("Could not re-check the Ollama embedding width: %s", type(exc).__name__)
            return False
        return (resolved.get("configuration") or {}).get("dimensions") != self._embedding_built_dimensions

    async def _build_embedding_model(
        self, embedding_configs: list[dict] | None, config_hash: str, *, rebuild: bool = False
    ) -> bool:
        """Construct the dense embedding client and publish it on ``self``."""
        is_multimodal = False
        provider = None
        configuration = None
        locality = None

        if not embedding_configs:
            self.logger.info(
                "No embedding model configured for this organisation; "
                "falling back to the local embedding service."
            )
            try:
                dense_embeddings = await build_embeddings(self.config_service, None)
            except (ModelNotAllowedError, LLMUnavailableError):
                raise
            except Exception as e:
                raise EmbeddingNotConfiguredError(
                    "No embedding model is configured for this organisation "
                    "and the local fallback embedding service is unavailable.",
                    details={"error": str(e)},
                ) from e
        else:
            config = next(
                (c for c in embedding_configs if c.get("isDefault")), embedding_configs[0]
            )
            provider = config["provider"]
            if sets_ollama_dimension(config):
                config = await self.collection_registry.resolve_embedding_config(config, rebuild=rebuild)
            configuration = config["configuration"]
            locality = config.get("locality")
            dense_embeddings = await build_embeddings(self.config_service, config, sdk_retries=INDEXING_SDK_RETRIES)
            is_multimodal = config.get("isMultimodal")

        try:
            if isinstance(dense_embeddings, EmbeddingServerEmbeddings) or is_local_cpu_embedding_provider(
                provider, (configuration or {}).get("endpoint"), rate_limit=rate_limit_of(configuration),
                on_gpu=served_on_gpu(configuration),
            ):
                # The local embedding server is not paid and keeps its own client retry: it does not pass the gateway.
                embedding_size = len(await dense_embeddings.aembed_query("test"))
            else:
                # Paid like any embedding request, so it goes through the gateway (one retry layer, kept per provider key).
                embedding_size = await get_embedding_gateway().probe_dimension(dense_embeddings)
        except Exception as e:
            raise EmbeddingModelUnavailableError(
                "Failed to get embedding model",
                details={"error": str(e)},
            ) from e

        model_name = (
            getattr(dense_embeddings, "model_name", None)
            or getattr(dense_embeddings, "model", None)
            or getattr(dense_embeddings, "model_id", None)
            or "unknown"
        )
        self.logger.debug(f"Using embedding model: {model_name}, size: {embedding_size}")

        await self._ensure_sparse_embeddings()

        read_precision = getattr(dense_embeddings, "read_precision", None)
        if inspect.iscoroutinefunction(read_precision):
            await read_precision()
        self.model_window = await _model_window(dense_embeddings)
        self.dense_embeddings = dense_embeddings
        self.embedding_provider = provider
        self.embedding_size = embedding_size
        self.api_key = (
            configuration.get("apiKey") if configuration and "apiKey" in configuration else None
        )
        self.embedding_endpoint = (
            configuration.get("endpoint") if configuration else None
        )
        self.model_name = model_name
        self.region_name = configured_region(provider, configuration)
        from app.services.embeddings.multimodal.factory import configured_base_url

        self.base_url = configured_base_url(provider, configuration)
        self.locality = locality
        if provider == EmbeddingProvider.AWS_BEDROCK.value and configuration:
            self.aws_access_key_id = configuration.get("awsAccessKeyId")
            self.aws_secret_access_key = configuration.get("awsAccessSecretKey")
        self.allow_ambient_credentials = (
            provider in AMBIENT_MULTIMODAL_PROVIDERS and _ambient_cloud_credentials_allowed(config)
        )
        self.is_multimodal_embedding = bool(is_multimodal)
        self._embedding_config_hash = config_hash
        self._embedding_built_dimensions = (
            (configuration or {}).get("dimensions") if provider == "ollama" else None
        )
        self._embedding_is_local = embed_admission.is_local_entry(config if embedding_configs else None)
        return self.is_multimodal_embedding

    # ------------------------------------------------------------------
    # Orphan / block-level cleanup
    # ------------------------------------------------------------------

    async def _cleanup_orphaned_embeddings_if_needed(
        self,
        record_id: str,
        virtual_record_id: str,
        org_id: str,
        record: Optional["Record"] = None,
    ) -> bool:
        """Release the virtual record when the record was deleted while it was indexed. True when it was released.

        A failed read raises: an outage is not a deletion, and going on would only meet the same outage at the next graph
        step. The job fails as retryable and its retry checks again.
        """
        try:
            record_doc = await self.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
        except Exception as e:
            # An IndexingError is retried wherever this runs; some callers (the re-key move) sit outside index_documents' wrapper.
            raise IndexingError(
                "Could not read the record after its points were written", details={"record_id": record_id},
            ) from e
        if record_doc is not None:
            return False

        self.logger.info(
            f"Record {record_id} not found in org {org_id}; "
            f"releasing virtual_record_id {virtual_record_id}"
        )
        # Not a raw delete: rewrite_or_delete_virtual_record keeps the points
        # while any record, in any org, still names this VRID. A same-content
        # record on another VRID is no reason to keep them; that kept them forever.
        await _require_lease("the release of an orphaned virtual record")
        await self._release_abandoned(org_id, virtual_record_id)
        return True

    async def _release_abandoned(self, org_id: str, virtual_record_id: str) -> None:
        """Release a copy whose record is gone through the one release owner: points, stored content, then the mapping row."""
        release = self.release_abandoned_virtual_record
        if release is None:
            self.logger.error(
                "No release owner is wired, so virtual record %s was left for the orphan sweeper", virtual_record_id
            )
            return
        await release(org_id, virtual_record_id)

    def _precision_guard(self) -> PrecisionGuard:
        guard = getattr(self, "_guard", None)
        if guard is None:
            guard = PrecisionGuard(CollectionPinStore(self.config_service, self.logger), self.vector_db_service, self.logger)
            self._guard = guard
        return guard

    async def require_matching_precision_before_delete(
        self, collection_name: str | None, org_id: str | None, *, build_model: bool = False,
    ) -> None:
        """Refuse, before a delete that is followed by a write, when the server no longer serves the index's precision.

        A delete in front of a write that cannot succeed would take the record's old vectors out for nothing.
        The witness is the freshest one this process has (a probe embedding when it is older than a few
        seconds); a restart inside that window is caught by the check in front of the batch itself.
        """
        embedder = self.dense_embeddings
        if embedder is None and build_model:
            await self.get_embedding_model_instance()
            embedder = self.dense_embeddings
        if not isinstance(embedder, EmbeddingServerEmbeddings):
            return

        async def probe() -> tuple[str, bool]:
            _, precision, fallback = await embedder.aembed_documents_witnessed(["."], single_attempt=True)
            return precision, fallback

        witness = await get_precision_witness().fresh(embedder.model, _WITNESS_MAX_AGE_SECONDS, probe)
        org = org_for_filter(org_id, match_bound=True)
        names = [collection_name] if collection_name else [m.name for m in await self.collection_registry.list_managed_collections()]
        for name in names:
            await self._precision_guard().verify_batch(
                name, org, witness.precision, fallback=witness.fallback, intent=INT8_INTENT, claim=False,
            )

    async def delete_blocks_by_ids(
        self, block_ids: set, virtual_record_id: str, collection_name: str, *, org_id: str | None = None,
    ) -> None:
        """Delete embeddings for specific block IDs scoped to a virtual record."""
        if not block_ids:
            return
        await self.require_matching_precision_before_delete(collection_name, org_id)
        org_id = org_for_filter(org_id, match_bound=True)
        try:
            filter_dict = await self.vector_db_service.filter_collection(
                must={"orgId": org_id, "blockId": list(block_ids), "virtualRecordId": virtual_record_id}
            )
            async with _fenced("a delete of replaced blocks"):
                await self.vector_db_service.delete_points(collection_name, filter_dict)
            self.logger.debug(
                f"Deleted {len(block_ids)} blocks from vector store "
                f"for virtual_record_id {virtual_record_id}"
            )
        except LeaseLost:
            raise
        except Exception as e:
            raise VectorStoreError(
                "Failed to delete blocks by IDs", details={"error": str(e)}
            ) from e

    # ------------------------------------------------------------------
    # Embeddings deletion (full record)
    # ------------------------------------------------------------------

    async def delete_embeddings(self, virtual_record_id: str, collection_name: str, *, org_id: str | None = None) -> None:
        org_id = org_for_filter(org_id, match_bound=True)
        try:
            filter_dict = await self.vector_db_service.filter_collection(
                must={"orgId": org_id, "virtualRecordId": virtual_record_id}
            )
            async with _fenced("a delete of the record's embeddings"):
                await self.vector_db_service.delete_points(collection_name, filter_dict)
            self.logger.debug(
                f"Deleted embeddings for virtual record '{virtual_record_id}'"
            )
        except LeaseLost:
            raise
        except Exception as e:
            raise VectorStoreError(
                "Failed to delete embeddings", details={"error": str(e)}
            ) from e

    async def purge_record_vectors(
        self, org_id: str, virtual_record_id: str, record: Optional["Record"] = None
    ) -> None:
        """Delete all vector points for a record, resolving the collection internally."""
        ctx = self._record_context(org_id, record)
        collection_name = self.collection_registry.resolve_write_collection(ctx)
        async with self._vrid_lease(f"purge:{virtual_record_id}", org_id, virtual_record_id):
            await self.delete_embeddings(virtual_record_id, collection_name, org_id=org_id)

    # ------------------------------------------------------------------
    # Image embedding (provider dispatch via MultimodalEmbeddingFactory)
    # ------------------------------------------------------------------

    def _multimodal_provider_config(self) -> MultimodalProviderConfig:
        """Build the config the factory needs from this transformer's state.

        ``normalize_fn`` is bound to ``self._normalize_image_to_base64``
        (rather than the provider defaulting to the module-level utility) so
        tests that patch that instance method keep working unchanged even
        though the normalisation call itself now lives inside the provider.
        """
        return MultimodalProviderConfig(
            provider=self.embedding_provider,
            api_key=self.api_key,
            model_name=self.model_name,
            region_name=self.region_name,
            aws_access_key_id=self.aws_access_key_id,
            aws_secret_access_key=self.aws_secret_access_key,
            allow_ambient_credentials=self.allow_ambient_credentials,
            base_url=getattr(self, "base_url", None),
            locality=getattr(self, "locality", None),
            embedding_size=self.embedding_size,
            dense_embeddings=self.dense_embeddings,
            normalize_fn=self._normalize_image_to_base64,
            logger=self.logger,
            sdk_retries=INDEXING_SDK_RETRIES,
        )

    def _build_image_points(
        self, image_chunks: List[dict], results: List[ImageEmbeddingResult]
    ) -> List[VectorPoint]:
        """Zip provider results back to their source chunk and build points.

        Skips any index that errored or came back without an embedding —
        provider implementations return one result per input index and do not
        raise for a failed image (they do raise ``EmbeddingRateLimited``, a provider's wait
        past the call's allowance, which hands the whole record back), so this is the single place that decides what
        "failed to embed" means for indexing purposes. Also skips any result
        whose dimension doesn't match the collection: mixing dimensions in
        one collection makes cosine similarity meaningless and some vector
        DBs would otherwise reject the whole upsert batch over one bad point.
        """
        points: List[VectorPoint] = []
        for result in results:
            if result.embedding is None:
                if result.error:
                    self.logger.warning(
                        f"Image embedding failed for index {result.index}: {result.error}"
                    )
                continue
            if self.embedding_size is not None and len(result.embedding) != self.embedding_size:
                self.logger.error(
                    f"Image embedding dimension mismatch for index {result.index}: "
                    f"got {len(result.embedding)}, expected {self.embedding_size}. Skipping point."
                )
                continue
            chunk: dict[str, Any] = image_chunks[result.index]
            points.append(
                VectorPoint(
                    id=deterministic_point_id(
                        chunk.get("metadata", {}), chunk.get("description", "")
                    ),
                    dense_vector=result.embedding,
                    payload=vector_point_payload(
                        {**chunk.get("metadata", {}), POINT_PRECISION: IMAGE_TAG},
                        chunk.get("description", ""),
                    ),
                )
            )
        return points

    async def _process_image_embeddings(
        self, image_chunks: List[dict], image_base64s: List[str], record_id: str = ""
    ) -> List[VectorPoint]:
        """Embed images via the provider the factory resolves for this config.

        Guard: skip entirely if the record was deleted mid-flight.
        """
        record_doc = await self.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if record_doc is None:
            self.logger.warning(
                f"Record {record_id} not found in database, skipping image embedding"
            )
            return []

        if not image_base64s:
            return []

        provider = await build_multimodal_embeddings(self.config_service, self._multimodal_provider_config())
        if provider is None or not provider.supports_multimodal():
            self.logger.warning(
                f"Unsupported embedding provider for images: {self.embedding_provider}"
            )
            return []

        limiter = embed_admission.limiter_for(self.dense_embeddings)
        # Unless the provider announces its own calls: its SDK or endpoint is called past the client the factory wraps.
        announced = (
            contextlib.nullcontext() if provider.announces_model_calls
            else embedding_call(self.embedding_provider or "unknown", self.model_name or "other", len(image_base64s))
        )
        with announced:
            if limiter is not None:
                results = await embed_admission.embed_images_admitted(limiter, provider, image_base64s)
            else:
                note_embed_started()
                results = await provider.embed_images(image_base64s)
        return self._build_image_points(image_chunks, results)

    async def _store_image_points(
        self, points: List[VectorPoint], collection_name: str
    ) -> None:
        if not points:
            self.logger.debug("No image embeddings to upsert.")
            return
        start = time.perf_counter()
        # Batch image upserts to avoid holding all VectorPoints in one call
        batch_size = 500
        for i in range(0, len(points), batch_size):
            await self.vector_db_service.upsert_points(
                collection_name=collection_name, points=points[i:i + batch_size]
            )
            _note_points(points[i:i + batch_size])
        self.logger.debug(
            f"Stored {len(points)} image points in {time.perf_counter() - start:.2f}s"
        )

    # ------------------------------------------------------------------
    # Core document upsert (unified, all providers)
    # ------------------------------------------------------------------

    def _is_local_cpu_embedding(self) -> bool:
        configuration = (getattr(self, "_embedding_entry", None) or {}).get("configuration")
        return is_local_cpu_embedding_provider(
            self.embedding_provider, self.embedding_endpoint,
            rate_limit=rate_limit_of(configuration), on_gpu=served_on_gpu(configuration),
        )

    async def ask_embedding_model(self) -> None:
        """Send the built client one small request, repeated like any other; raises what the model raised."""
        if self._is_local_cpu_embedding():
            # Its client repeats on its own.
            await self.dense_embeddings.aembed_query("test")
        else:
            await get_embedding_gateway().call(lambda: self.dense_embeddings.aembed_query("test"))

    def _batches_by_tokens(self) -> bool:
        """Whether this provider's batches are bounded by tokens (see
        ``_TOKEN_BATCHED_EMBEDDING_PROVIDERS``). OpenAI only on its own API: a
        custom endpoint may be any OpenAI-shaped server, with its own limit
        on inputs per request."""
        if self.embedding_provider not in _TOKEN_BATCHED_EMBEDDING_PROVIDERS:
            return False
        if self.embedding_provider == EmbeddingProvider.OPENAI.value:
            return _is_openai_api(self._effective_openai_endpoint())
        return True

    def _documents_per_token_batch(self, max_documents: int) -> int:
        """The most documents a batch cut by tokens (under a rate limit) may hold. On OpenAI's own API and Azure's it is the
        client's chunk size; on another OpenAI-protocol endpoint it stays the plain count bound, because such a server may cap
        the inputs of one request below that and a rejected request fails the record. A batch there is still cut by tokens
        as well, so a batch of short documents is no longer than the count bound allowed before a limit was set."""
        return _TOKEN_BATCH_MAX_DOCUMENTS if self._batches_by_tokens() else max_documents

    def _effective_openai_endpoint(self) -> str:
        """Where the OpenAI client actually sends requests. With no endpoint
        configured, LangChain still takes one from ``OPENAI_API_BASE`` and
        the OpenAI SDK from ``OPENAI_BASE_URL``, so those count too."""
        candidates = (
            self.embedding_endpoint,
            getattr(self.dense_embeddings, "openai_api_base", None),
            os.getenv("OPENAI_API_BASE"),
            os.getenv("OPENAI_BASE_URL"),
        )
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return ""

    async def _compute_sparse_embeddings(
        self, texts: List[str]
    ) -> List[SparseVector | None]:
        """Compute BM25 sparse vectors; returns list of None when not supported."""
        embedder = await self._ensure_sparse_embeddings()
        if embedder is None:
            return [None] * len(texts)
        return await embedder.embed_documents(texts, executor=_SPARSE_CPU)

    @staticmethod
    async def _close_admitted_attempt(
        admitted: "embed_admission.Attempt", *, ok: bool, hold: ReservationHold | None,
    ) -> None:
        """Settle the ticket, then give the reservation to ``hold`` (success) or back to the budget (anything else)."""
        try:
            await admitted.settle(ok=ok)
        finally:
            if ok and hold is not None and admitted.reservation is not None:
                hold.put(admitted.reservation)
                admitted.reservation = None
            else:
                admitted.release()

    def _capture_batch_embedding(self) -> _BatchEmbedding:
        """The batch's settings as they are now. Synchronous, so a caller that captures right before awaiting the
        batch gets the same values the batch captures on entry."""
        local = self._is_local_cpu_embedding()
        return _BatchEmbedding(
            embedder=self.dense_embeddings,
            attempt_timeout=_LOCAL_EMBEDDING_BATCH_TIMEOUT_S if local else _REMOTE_EMBEDDING_BATCH_TIMEOUT_S,
            service_name=self.embedding_provider or EmbeddingProvider.DEFAULT.value,
            gateway=None if local else get_embedding_gateway(),
            dimension=self.embedding_size or 0,
            model=self.model_name,
        )

    async def _embed_once(
        self,
        texts: list[str],
        *,
        attempt_timeout: float,
        gate: BulkGate | None,
        gateway: EmbeddingGateway | None,
        witness_out: list[tuple[str, bool]] | None,
        embedder: Embeddings | None = None,
        service_name: str | None = None,
        admitted: "embed_admission.Attempt | None" = None,
    ) -> list[list[float]]:
        """One embedding request with every control a batch has: the bulk gate slot, the per-attempt timeout, the
        precision witness, the wire scope with failed-send charging, 429 backpressure and progress. It raises what
        the provider raised; whether to send again is the caller's decision. ``admitted`` is the rate-limit admission the
        request is sent under (settling it is the caller's); without one, a limited key charges the send by the wire floor."""
        if embedder is None:
            embedder = self.dense_embeddings
        if service_name is None:
            service_name = self.embedding_provider or EmbeddingProvider.DEFAULT.value
        progress = current_progress()
        if progress is not None:
            progress.call_start()
        # What the attempt puts on the wire is counted: a failed request is a send of the stage job it runs in.
        attempt_wire, attempt_token = wire.open_scope() if gateway is not None else (None, None)
        try:
            # The stall timer is off while the call runs: attempt_timeout, which may be longer
            # than the stall floor on local CPU, is what bounds a hung batch. The gate is per
            # attempt so the backoff sleep in the caller does not hold a permit, and its wait is outside
            # the timeout so queueing behind other batches is not counted as embedding time.
            async with (
                gate.slot(progress, attempt_timeout=attempt_timeout, service_name=service_name)
                if gate is not None
                else contextlib.nullcontext()
            ):
                # Admitted and through the gate: the record's lead time ends at its first request, not at a wait before it.
                note_embed_started()
                # Gated: the client must not sleep through its own backoff while holding the permit;
                # the caller retries, and sleeps with the permit released.
                if isinstance(embedder, EmbeddingServerEmbeddings):
                    # The bundled server names the weights on every response; that is the precision
                    # these vectors have, whatever this client read earlier.
                    vectors, precision, fallback = await asyncio.wait_for(
                        embedder.aembed_documents_witnessed(texts, single_attempt=gate is not None),
                        timeout=attempt_timeout,
                    )
                    if witness_out is not None:
                        witness_out.append((precision, fallback))
                    if gateway is not None:
                        gateway.note_success()
                    return vectors
                with admitted.send_scope() if admitted is not None else contextlib.nullcontext():
                    vectors = await asyncio.wait_for(
                        embedder.aembed_documents(texts, single_attempt=True)
                        if gate is not None
                        else embedder.aembed_documents(texts),
                        timeout=attempt_timeout,
                    )
                if gateway is not None:
                    gateway.note_success()
                return vectors
        except asyncio.CancelledError:
            # The stage's deadline: what the attempt sent counts before the cancellation goes on, so the run that commits
            # the job's sends pays for it.
            if attempt_wire is not None:
                wire.charge_failed_sends(attempt_wire.requests)
            raise
        except asyncio.TimeoutError as e:
            if attempt_wire is not None:
                wire.charge_failed_sends(attempt_wire.requests)
            # The gate has already reported its own fail-fast, once for all waiters.
            if not isinstance(e, GateFailFast):
                get_default_downstream_feedback().report_timeout(service_name)
            # A send of the batch may have been throttled before the timeout: that 429 still pauses the consumer.
            if admitted is None:
                signal_backpressure_if_rate_limited(
                    e,
                    service_name=service_name,
                    coordinator=get_default_backpressure_coordinator(),
                )
            elif gateway is not None:
                throttle = _throttle_in_chain(gateway, e)
                if throttle is not None:
                    await admitted.throttle(retry_after_of(throttle))
            raise
        except Exception as e:
            if admitted is None:
                signal_backpressure_if_rate_limited(
                    e,
                    service_name=service_name,
                    coordinator=get_default_backpressure_coordinator(),
                )
            elif gateway is not None and gateway.retry_kind(e) is RetryKind.THROTTLE:
                # The shared bucket owns throttling: the whole fleet pauses, not just this consumer.
                await admitted.throttle(retry_after_of(e))
            if attempt_wire is not None:
                charge_failed_attempt(attempt_wire, e)
            raise
        finally:
            if attempt_token is not None:
                wire.close_scope(attempt_token)
            if progress is not None:
                progress.call_end()

    async def _recover_dense_count(
        self, texts: list[str], vectors: list[list[float]], record_id: str, witnessed: list[tuple[str, bool]],
        *, batch: _BatchEmbedding,
    ) -> list[list[float]]:
        """Return one vector per text. A provider may answer a batch with fewer vectors than texts (some servers skip
        empty inputs), and pairing them as they come would shift every vector after the gap onto the wrong chunk. The
        batch is then embedded one text at a time, each in a single request with no retry loop, so a batch costs at most
        ``1 + len(texts)`` requests per delivery attempt. A text the provider cannot embed alone is named by its position
        (never its content), and the error is transient like any other embedding failure. ``batch`` is what the batch
        was sent with: every single request uses its model, timeout, service name and gateway."""
        if len(vectors) == len(texts):
            return vectors
        self.logger.warning(
            f"Embedding provider returned {len(vectors)} vectors for {len(texts)} texts (record {record_id}); "
            "embedding the batch one text at a time"
        )
        # The short answer is wrong as a whole and is not used: release its rows now, in place (the caller still names this
        # list), so they never coexist with the replacements the loop below accumulates against the batch's reservation.
        vectors.clear()
        gate, gateway = batch.gate, batch.gateway
        batch_tuple = witnessed[-1] if witnessed else None
        recovered: list[list[float]] = []
        # Every single request is a request to the provider's key like any other: under a rate limit it reserves, is
        # admitted by the shared bucket and settles, so the recovery cannot send past what the key allows.
        limiter = None if gateway is None else embed_admission.limiter_for(batch.embedder)
        for index, text in enumerate(texts):
            single_witness: list[tuple[str, bool]] = []
            admitted: embed_admission.Attempt | None = None
            single_ok = False
            try:
                if limiter is not None:
                    admitted = await embed_admission.begin_attempt(
                        limiter, [text], dims=batch.dimension, extra_bytes=0, slept_s=0.0, progress=current_progress(), bytes_held=True,
                    )
                got = await self._embed_once(
                    [text], attempt_timeout=batch.attempt_timeout, gate=gate, gateway=gateway,
                    witness_out=single_witness, embedder=batch.embedder, service_name=batch.service_name, admitted=admitted,
                )
                single_ok = True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if wire.refused_by_allowance(e):
                    raise  # the job's send allowance is spent: not this text's failure
                if gateway is not None:
                    limited = gateway.hand_back_throttle(e)
                    if limited is not None:
                        # The provider's message can echo the chunk: logs keep the class, not the text.
                        mark_error(limited, hide_text=True)
                        raise limited from e
                failure = EmbeddingError(
                    f"Dense embedding of text {index} of {len(texts)} failed during recovery "
                    f"(record {record_id}): {type(e).__name__}"
                )
                mark_error(failure, hide_text=True)
                raise failure from e
            finally:
                if admitted is not None:
                    await self._close_admitted_attempt(admitted, ok=single_ok, hold=None)
            if len(got) != 1:
                raise EmbeddingError(
                    f"The embedding provider returned {len(got)} vectors for text {index} of {len(texts)}, "
                    f"expected 1 (record {record_id})"
                )
            single_tuple = single_witness[-1] if single_witness else None
            if single_tuple != batch_tuple:
                raise EmbeddingError("precision changed during recovery")
            recovered.append(got[0])
        # The caller reads the last witness: the batch's own entry, which every single call agreed with.
        return recovered

    async def _embed_documents_with_retry(
        self, texts: list[str], record_id: str, witness_out: list[tuple[str, bool]] | None = None,
        *, hold: ReservationHold | None = None, extra_bytes: int = 0,
    ) -> List[List[float]]:
        """Dense-embed one batch, retrying transient provider failures.

        Each attempt is bounded separately rather than the sequence as a whole:
        the timeout exists to stop one batch blocking the pipeline, and a budget
        shared across attempts would let a slow first attempt leave the retry no
        time to run. A 429 also pauses the whole consumer through the shared
        coordinator, since retrying a saturated provider harder is what made it
        rate-limit us in the first place.
        """
        # Read once: a config change can replace the fields while a batch waits in the gate. A remote provider is paid
        # per request: whether a failed one is sent again is the gateway's decision (None for the local server, which
        # is not paid and keeps its own retry).
        batch = self._capture_batch_embedding()
        embedder, attempt_timeout, service_name, gateway = (
            batch.embedder, batch.attempt_timeout, batch.service_name, batch.gateway,
        )
        gate = batch.gate
        total_chars = sum(len(text) for text in texts)
        last_error: BaseException | None = None
        progress = current_progress()
        # With a rate limit on the key every attempt reserves, is admitted by the shared bucket, and only then sends.
        limiter = None if gateway is None else embed_admission.limiter_for(embedder)
        slept_s = 0.0

        for attempt in range(1, _EMBEDDING_BATCH_MAX_ATTEMPTS + 1):
            admitted: embed_admission.Attempt | None = None
            if limiter is not None:
                # Outside the attempt's try and its timeout: its exceptions are the limiter's own hand-backs, not the provider's.
                admitted = await embed_admission.begin_attempt(
                    limiter, texts, dims=batch.dimension, extra_bytes=extra_bytes, slept_s=slept_s, progress=progress,
                )
                if admitted is not None:  # the provider's pause this admission waited out is spent from the call's allowance
                    slept_s += admitted.paused_s
            attempt_ok = False
            try:
                vectors = await self._embed_once(
                    texts, attempt_timeout=attempt_timeout, gate=gate, gateway=gateway,
                    witness_out=witness_out, embedder=embedder, service_name=service_name, admitted=admitted,
                )
                attempt_ok = True
                return vectors
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as e:
                last_error = e
            except Exception as e:
                if wire.refused_by_allowance(e):
                    # The stage job has used its sends: the request never left, and every further one of this run is
                    # refused the same way. Not a provider failure to retry (an SDK reports it as a connection error):
                    # it goes to the job, which waits for its next run.
                    raise
                # A remote provider's failure is classified by the gateway (a 500 is transient there); the local
                # server keeps the narrower filter.
                retriable = (
                    gateway.retry_kind(e) is not None if gateway is not None else is_retriable_embedding_error(e)
                )
                if not retriable:
                    raise
                last_error = e
            finally:
                if admitted is not None:
                    await self._close_admitted_attempt(admitted, ok=attempt_ok, hold=hold)

            decision = gateway.decide(attempt - 1, last_error, slept_s=slept_s) if gateway is not None and last_error is not None else None
            if decision is not None and gateway is not None and last_error is not None and not decision.retry:
                # The provider's wait goes to the caller even when this was the last attempt (the record is handed back).
                limited = gateway.rate_limited(last_error, decision)
                if limited is not None:
                    raise limited from last_error
            if attempt >= _EMBEDDING_BATCH_MAX_ATTEMPTS:
                break
            delay = retry_delay_seconds(attempt)
            if decision is not None:
                if not decision.retry:
                    break
                # The gateway's full-jitter wait, already capped to the call's sleep allowance: no fixed floor.
                delay = decision.delay_s
            if admitted is not None and admitted.pause_written and last_error is not None:
                # The fleet pause is written; the next attempt's admission waits it out, and the time it really waits there is
                # charged to slept_s when it is admitted (above), so repeated throttles end in a hand-back; the time spent queued
                # behind other batches is not. When the pause could not be written the local delay stays, so the retry cannot
                # reach the provider early.
                delay = 0.0
            if decision is not None:
                slept_s += delay
            # The innermost cause, not the text: the OpenAI SDK reports every transport failure as
            # "Connection error." with the httpx error that says which one as __cause__, and a
            # provider's text is its response body, which can echo the chunks.
            self.logger.warning(
                f"Dense embedding attempt {attempt}/{_EMBEDDING_BATCH_MAX_ATTEMPTS} "
                f"failed for batch of {len(texts)} texts / {total_chars} chars "
                f"(record {record_id}); retrying in {delay:.1f}s: {type(last_error).__name__}",
                extra={"error_type": type(last_error).__name__, "cause_type": innermost_type(last_error)},
            )
            # A failing provider is not a stalled record: the stall timer waits out the retry.
            if progress is not None:
                progress.pause()
            try:
                await asyncio.sleep(delay)
            finally:
                if progress is not None:
                    progress.resume()

        raise EmbeddingError(
            f"Dense embedding failed after {_EMBEDDING_BATCH_MAX_ATTEMPTS} attempts "
            f"({attempt_timeout}s each) for batch of {len(texts)} texts / "
            f"{total_chars} chars (record {record_id}): {format_exception_chain(last_error)}"
        ) from last_error

    async def _embed_and_upsert_documents(
        self,
        documents: List[Document],
        record_id: str,
        collection_name: str,
        presence: Optional["_RecordPresence"] = None,
        fence: Fence | None = None,
        *,
        writer: PointWriter,
        sparse: list[SparseVector | None] | None = None,
    ) -> None:
        """Embed a batch of LangChain Documents and hand its points to the record's writer.

        Guard: aborts if the record was deleted mid-flight (race condition fix
        restored from commit 839a29499). ``presence`` shares that check across
        one record's batches.
        """
        if presence is None:
            presence = _RecordPresence(self.graph_provider, record_id, max_age_s=0.0)
        # Record-existence guard before upsert
        with stage("graph.read"):
            present = await presence.check()
        if not present:
            self.logger.warning(
                f"Record {record_id} not found, or its org is deleted, before upsert — skipping batch"
            )
            return

        writer.raise_if_failed()  # a flush of this record failed: embedding more of it is paid work nobody will use
        # A document with no text has nothing to embed, and some providers skip such inputs, which shifts every
        # vector after it onto the wrong chunk. Texts, sparse vectors and points are all built from the kept list.
        kept = _embeddable_documents(documents)
        if len(kept) != len(documents):
            self.logger.debug(f"Record {record_id}: skipping {len(documents) - len(kept)} of {len(documents)} documents with no text")
            documents = kept
            if not documents:
                return
        texts = [_indexed_text(doc) for doc in documents]
        # The epoch of the collection this batch is accepted under, read before it is embedded: a cleanup that
        # drops the collection meanwhile moves it, and the batch then claims and confirms nothing.
        # Every provider has one: the id of each point depends on it. A caller that wrote ids before (a resumed record) passes its own.
        guard = self._precision_guard()
        if fence is None:
            fence = await guard.capture(collection_name)
        _note_fence(fence)

        # Sparse vectors come first: what they weigh is part of the reservation the dense embed takes.
        if sparse is None:
            with stage("embed.sparse", detail=f"batch of {len(texts)} texts"):
                sparse = await self._compute_sparse_embeddings([
                    f"{text}\n{doc.metadata[_SPARSE_EXTRA]}" if doc.metadata.get(_SPARSE_EXTRA) else text
                    for doc, text in zip(documents, texts, strict=True)
                ])
        if len(sparse) != len(documents):
            # Our own computation, so there is nothing to re-ask: a shift here would pair vectors with the wrong chunks.
            raise EmbeddingError(
                f"Sparse embedding returned {len(sparse)} vectors for {len(documents)} documents (record {record_id})"
            )
        hold = ReservationHold()
        try:
            with stage(
                "embed.dense",
                detail=f"batch of {len(texts)} texts / {sum(len(t) for t in texts)} chars",
            ):
                witnessed: list[tuple[str, bool]] = []
                # One set of settings for the batch and for its recovery: a configuration change meanwhile must not mix models.
                # The batch reads the same field before its first suspension, so this is the object it uses.
                batch_settings = self._capture_batch_embedding()
                dense_embeddings = await self._embed_documents_with_retry(
                    texts, record_id, witnessed, hold=hold,
                    extra_bytes=sparse_extra_bytes(sparse) + ids_extra_bytes(len(texts), membership_id_count(vector_point_payload({}, ""))),
                )
                dense_embeddings = await self._recover_dense_count(
                    texts, dense_embeddings, record_id, witnessed, batch=batch_settings,
                )
        except RepackNeeded as repack:
            hold.release()
            await self._embed_repacked(documents, sparse, repack, record_id, collection_name, presence, fence, writer)
            return
        except BaseException:
            hold.release()
            raise
        # The writer owns the reservation from the push, and `_write_embedded_batch` releases it when it never gets that far.
        # The provider's lists become float32 rows here and the lists are dropped before the handoff, which may wait for room: the
        # reservation shrinks to the rows' size there, so nothing else may keep the lists.
        reservation = hold.take()
        try:
            # The model of this batch is compared with the collection's right before anything is written (its precision is checked
            # by the writer before each flush).
            await self.collection_registry.check_writer_model(collection_name, batch_settings.model, fence)
            rows = _float32_rows(dense_embeddings) if len(dense_embeddings) == len(documents) else dense_embeddings
        except BaseException:
            if reservation is not None:
                reservation.release()
            raise
        del dense_embeddings
        await self._write_embedded_batch(documents, sparse, rows, witnessed, reservation, record_id, fence, writer)

    async def _embed_repacked(
        self,
        documents: list[Document],
        sparse: list[SparseVector | None],
        repack: RepackNeeded,
        record_id: str,
        collection_name: str,
        presence: Optional["_RecordPresence"],
        fence: Fence | None,
        writer: PointWriter,
    ) -> None:
        """A batch costs more than 60 s of the enforced limit: send it in parts that fit, one after the other.

        Nothing is held between parts, so a part never waits on bytes the batch itself holds. Each part has its own attempts,
        reservation (its own sparse vectors and ids) and admission wait; the parent's sparse vectors are reused."""
        parts = embed_admission.repack_parts(
            documents, repack.limit, repack.dimension, tokens_of=lambda d: _token_len(_indexed_text(d)),
        )
        for start, part in parts:
            await self._embed_and_upsert_documents(
                part, record_id, collection_name, presence, fence, writer=writer, sparse=sparse[start:start + len(part)],
            )

    async def _write_embedded_batch(
        self,
        documents: list[Document],
        sparse_embeddings: list[SparseVector | None],
        dense_embeddings: Sequence[Any],  # float32 rows (the provider's lists when their count is wrong, which is refused below)
        witnessed: list[tuple[str, bool]],
        reservation: Reservation | None,
        record_id: str,
        fence: Fence,
        writer: PointWriter,
    ) -> None:
        """Build the batch's points and push them. Takes over ``reservation``: it is released here unless ``push`` was reached,
        and from the push on the writer owns it."""
        owned = reservation
        try:
            if len(dense_embeddings) != len(documents) or len(sparse_embeddings) != len(documents):
                # A provider that drops an empty text shifts every later vector onto the wrong document: nothing is written.
                raise EmbeddingError(
                    f"The embedding provider returned {len(dense_embeddings)} dense and {len(sparse_embeddings)} sparse vectors "
                    f"for {len(documents)} texts (record {record_id})"
                )
            batch_precision: str | None = None
            batch_fallback = False
            if witnessed:
                batch_precision, batch_fallback = witnessed[-1]
            # Added after the id is derived from the metadata, so it never changes an id.
            attempt = current_attempt()
            stamp = (attempt.stamp if attempt is not None else None) or {}
            # The weights that made this batch, as its own response said: every point carries it, fp32 too.
            precision_stamp = {POINT_PRECISION: batch_precision} if batch_precision else {}
            if batch_precision:  # a provider that does not witness its weights is not confirmed after the write, so its points are not tagged
                precision_stamp[POINT_EPOCH] = fence.token
            points: List[VectorPoint] = [
                VectorPoint(
                    id=deterministic_point_id(doc.metadata, doc.page_content, fence),
                    dense_vector=dense,
                    sparse_vector=sparse,
                    payload=vector_point_payload(
                        {**{k: v for k, v in doc.metadata.items() if k not in _INDEX_ONLY_KEYS}, **stamp, **precision_stamp},
                        doc.page_content,
                    ),
                )
                for doc, dense, sparse in zip(documents, dense_embeddings, sparse_embeddings, strict=True)
            ]
            del dense_embeddings
            if owned is not None:
                # The reservation covered the provider's lists in flight; what the points hold is never more, so this only shrinks.
                owned.resize_down(sum(point_charge(p) for p in points))
            key = PrecisionKey(batch_precision, fence.token if batch_precision else None, batch_fallback)
            handed, owned = owned, None
            with stage("vector.upsert", detail=f"{len(points)} points"):
                await writer.push(points, documents, handed, key)
        finally:
            if owned is not None:
                owned.release()

    async def _still_present(self, presence: "_RecordPresence", record_id: str) -> bool:
        """Checked before an epoch is captured: a capture creates the collection's epoch when it has none, so a run of a
        record deleted meanwhile, or of a deleted org whose collection an erase dropped, would bring those keys back. A
        failed read fails the record, as it does in a batch."""
        try:
            if await presence.check():
                return True
        except Exception as e:
            raise VectorStoreError("Failed to read the record before embedding", details={"error": str(e)}) from e
        self.logger.warning(f"Record {record_id} not found, or its org is deleted, before embedding — skipping it")
        return False

    def _point_writer(self, collection_name: str, fence: Fence, *, passthrough: bool = False) -> PointWriter:
        """The writer one record's batches go through: each flush checks the precision pin, writes, confirms and notes its points."""
        guard = self._precision_guard()

        async def verify(key: PrecisionKey) -> None:
            # The precision of this flush's points is compared with the index's, right before anything is written.
            await guard.verify_batch(
                collection_name, _bound_org(), key.precision,
                fallback=key.fallback, intent=INT8_INTENT, fence=fence,
            )

        async def confirm(key: PrecisionKey, docs: list[Document]) -> None:
            await self._confirm_batch(guard, collection_name, key.precision, fence, docs)

        async def on_unconfirmed(key: PrecisionKey, docs: list[Document]) -> None:
            await self._note_unconfirmed_batch(guard, collection_name, key.precision, fence, docs)

        async def on_ack(points: list[VectorPoint]) -> None:
            _note_points(points)
            progress = current_progress()
            if progress is not None:
                progress.beat(len(points))
                await progress.report()

        return PointWriter(
            self.vector_db_service, collection_name, dims=self.embedding_size or 0,
            verify=verify, confirm=confirm, on_ack=on_ack, on_unconfirmed=on_unconfirmed,
            batch_points=_WRITE_BATCH_POINTS, inflight=_WRITE_INFLIGHT, linger_s=_WRITE_LINGER_S,
            passthrough=passthrough,
        )

    async def _process_document_chunks(
        self,
        langchain_document_chunks: List[Document],
        record_id: str,
        collection_name: str,
        fence: Fence | None = None,
    ) -> None:
        presence = _RecordPresence(
            self.graph_provider, record_id, max_age_s=_RECORD_PRESENCE_MAX_AGE_S
        )
        # One epoch for every batch of the call: the ids of its points are derived from it.
        if fence is None:
            if not await self._still_present(presence, record_id):
                return
            fence = await self._precision_guard().capture(collection_name)
        _note_fence(fence)
        use_local_sequential = self._is_local_cpu_embedding()
        max_documents, max_chars = (
            (_LOCAL_CPU_DOCUMENT_BATCH_SIZE, _LOCAL_CPU_DOCUMENT_BATCH_CHARS)
            if use_local_sequential
            else (_DEFAULT_DOCUMENT_BATCH_SIZE, _DEFAULT_DOCUMENT_BATCH_CHARS)
        )

        async with self._point_writer(collection_name, fence, passthrough=use_local_sequential) as writer:
            async def process_batch(batch_start: int, batch: List[Document]) -> int:
                await self._embed_and_upsert_documents(
                    batch, record_id, collection_name, presence, fence, writer=writer
                )
                return len(batch)

            limiter = None if use_local_sequential else embed_admission.limiter_for(self.dense_embeddings)
            cap_tokens, cap_documents = embed_admission.batch_caps(limiter) if limiter is not None else (None, None)
            plan_kwargs = {
                "by_tokens": not use_local_sequential and self._batches_by_tokens(),
                "max_documents": max_documents,
                "max_chars": max_chars,
                # Under a rate limit one request is at most half a second of the key's rate (a text over it is sent alone).
                "cap_tokens": cap_tokens,
                "cap_documents": cap_documents,
                "token_batch_documents": self._documents_per_token_batch(max_documents),
            }
            if _plans_inline(langchain_document_chunks):
                # A summary or a residue: a _RECORD_CPU slot can be held by another record's chunking for seconds.
                batches = _plan_batches(langchain_document_chunks, **plan_kwargs)
            else:
                progress = current_progress()
                if progress is not None:
                    progress.call_start()  # waiting for a _RECORD_CPU slot is not a stall of this record's embedding
                try:
                    batches = await to_thread_in(
                        _record_cpu(_indexed_text(d) for d in langchain_document_chunks),
                        _plan_batches, langchain_document_chunks, **plan_kwargs,
                    )
                finally:
                    if progress is not None:
                        progress.call_end()
            self.logger.debug(f"Embedding {sum(len(batch) for _, batch in batches)} document chunks")

            if use_local_sequential:
                for idx, (start, batch) in enumerate(batches):
                    try:
                        await process_batch(start, batch)
                    except PrecisionFlip:
                        raise
                    except Exception as e:
                        note(failed_batches=1)  # sequential: the first failure stops the rest
                        if isinstance(e, NonRetryableError):
                            raise
                        raise VectorStoreError(
                            f"Failed to store batch {idx}",
                            details={"error": str(e), "batch_index": idx},
                        ) from e
                await writer.drain()
            else:
                # 5 batches at a time per record; under a rate limit the key's window decides (see embed_admission).
                with embed_admission.RecordSlots(limiter, _DEFAULT_CONCURRENCY_LIMIT) as slots:

                    async def limited(start, batch):
                        async with slots.slot():
                            return await process_batch(start, batch)

                    results = await asyncio.gather(
                        *[limited(s, b) for s, b in batches], return_exceptions=True
                    )
                # Only the first failure is raised; the count says how many batches went with it.
                note(failed_batches=sum(isinstance(r, Exception) for r in results) or None)
                failed = [r for r in results if isinstance(r, BaseException)]
                if failed and not any(isinstance(r, asyncio.CancelledError) for r in failed) and not writer.failed:
                    # The points of the batches that did embed were paid for: write them, then raise the batch's error.
                    with contextlib.suppress(Exception):
                        await writer.drain()
                for idx, result in enumerate(results):
                    if isinstance(result, (NonRetryableError, PrecisionFlip)):
                        raise result
                    if isinstance(result, Exception):
                        raise VectorStoreError(
                            f"Failed to store batch {idx}",
                            details={"error": str(result), "batch_index": idx},
                        ) from result
                await writer.drain()

    # ------------------------------------------------------------------
    # Write and check
    # ------------------------------------------------------------------

    async def _write_and_verify(
        self,
        documents: list[Document],
        record_id: str,
        collection_name: str,
        fence: Fence | None = None,
        *,
        record: "Record | None" = None,
        verify: bool = True,
    ) -> set[str]:
        """Write ``documents`` and, once every flush is acknowledged, require every point they name to be there; returns the ids
        still missing when a write without the lease could not complete them (see ``_verify_complete``), else an empty set.

        Only the documents with text to embed are written and expected: a batch drops the others, so expecting them would wait for
        points that are never written (see ``_embeddable_documents``)."""
        documents = _embeddable_documents(documents)
        if not documents:
            return set()
        if fence is None:
            presence = _RecordPresence(self.graph_provider, record_id, max_age_s=_RECORD_PRESENCE_MAX_AGE_S)
            if not await self._still_present(presence, record_id):
                return set()
            fence = await self._precision_guard().capture(collection_name)
        wanted = {deterministic_point_id(d.metadata, d.page_content, fence): d for d in documents} if verify else {}
        await self._process_document_chunks(documents, record_id, collection_name, fence)
        if not verify:
            return set()
        return await self._verify_complete(wanted, record_id, collection_name, fence, record)

    async def _read_ids_strong(self, collection_name: str, ids: list[str]) -> set[str]:
        """The ids the store has, read at its strongest consistency; when that read fails for any reason, once at the default one."""
        try:
            with self.vector_db_service.strong_reads():
                return await self._existing_ids(collection_name, ids)
        except Exception as e:
            platform_events.emit("vector.write.check_degraded")
            log_failure(self.logger, "vector_write.verify_degraded", e, level=logging.WARNING, include_error_text=False)
        return await self._existing_ids(collection_name, ids)

    async def _poll_until_stored(self, collection_name: str, ids: list[str]) -> set[str]:
        """The ids still missing once the verify deadline passes, or an empty set once ONE strong read of all of ``ids`` found every
        one (a replica may still be catching up, so later reads only ask for what is missing). Success is never pieced together from
        several reads: a point another path deleted after an earlier read saw it would otherwise count as stored."""
        deadline = time.monotonic() + _WRITE_VERIFY_DEADLINE_S
        missing = set(ids) - await self._read_ids_strong(collection_name, ids)
        whole = True  # the last read asked for every id
        delay = 0.1
        while missing or not whole:
            if not missing:
                missing, whole = set(ids) - await self._read_ids_strong(collection_name, ids), True
                continue
            if time.monotonic() >= deadline:
                return missing
            await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(1.0, delay * 2)
            missing -= await self._read_ids_strong(collection_name, list(missing))
            whole = False
        return set()

    async def _verify_complete(
        self,
        wanted: dict[str, Document],
        record_id: str,
        collection_name: str,
        fence: Fence,
        record: "Record | None",
        *,
        strict: bool = False,
    ) -> set[str]:
        """Every wanted point is in the store, or the record does not complete.

        Polls for a short while (a replica may still be catching up), then, when this run holds the virtual record's lease, writes
        exactly the missing documents again. A run without the lease only reports what is missing: it returns those ids (the caller
        decides what an incomplete write means for it), and with ``strict`` (the end of a resumed run, which always failed on a
        missing point) raises. Otherwise returns an empty set.
        """
        if not wanted:
            return set()
        ids = list(wanted)
        missing = await self._poll_until_stored(collection_name, ids)
        if not missing:
            return set()
        presence = _RecordPresence(self.graph_provider, record_id, max_age_s=0.0)
        if not await presence.check():
            return set()  # the record is gone (or its org): the write path writes nothing more for it
        if record is None or _HELD_LEASE.get() is None:
            platform_events.emit("vector.write.points_missing", stage="unowned", count=len(missing))
            self.logger.warning("vector_write.verify_missing_unowned", extra={"missing": len(missing), "wanted": len(wanted)})
            if strict:
                raise IndexingError(
                    f"Embedding of record {record_id} is incomplete: {len(missing)} of {len(wanted)} points are missing",
                    details={"record_id": record_id},
                )
            return missing
        platform_events.emit("vector.write.points_missing", stage="after_poll", count=len(missing))
        if await self._run_superseded(record, own_pending=True):
            return set()
        await _require_lease("the completion re-send")
        resend = [wanted[i] for i in ids if i in missing]
        await self._process_document_chunks(resend, record_id, collection_name, fence)
        platform_events.emit("vector.write.points_resent", count=len(resend))
        still = await self._poll_until_stored(collection_name, ids)
        if not still:
            return set()
        if not await presence.check():
            return set()
        platform_events.emit("vector.write.points_missing", stage="after_resend", count=len(still))
        raise IndexingError(
            f"Embedding of record {record_id} is incomplete: {len(still)} of {len(wanted)} points are missing after a re-send",
            details={"record_id": record_id},
        )


    # ------------------------------------------------------------------
    # Resumable embedding
    # ------------------------------------------------------------------

    def _embed_key(self) -> str:
        """Identity of the embedding setup: points written under another one must not be kept beside these."""
        return embed_key(
            self.embedding_provider, self.model_name, self.embedding_size,
            multimodal=bool(self.is_multimodal_embedding), sparse=self._capabilities.supports_sparse_vectors,
        )

    async def _existing_ids(self, collection_name: str, ids: list[str]) -> set[str]:
        found: set[str] = set()
        for start in range(0, len(ids), _EXISTENCE_CHUNK):
            found |= await self.vector_db_service.existing_point_ids(
                collection_name, ids[start:start + _EXISTENCE_CHUNK]
            )
        return found

    async def _write_embed_marker(self, record_id: str, fields: dict[str, Any]) -> None:
        with stage("graph.embed_marker"):
            written = await self.graph_provider.update_node(record_id, CollectionNames.RECORDS.value, fields)
        if not written:
            raise IndexingError(
                f"Could not record the embedding progress of record {record_id}",
                details={"record_id": record_id},
            )

    async def _embed_resumably(
        self,
        attempt: EmbedAttempt,
        documents: list[Document],
        record_id: str,
        virtual_record_id: str,
        collection_name: str,
        org_id: str | None,
        record: "Record | None" = None,
    ) -> WriteCoverage | None:
        """Embed ``documents`` so that a retry of this event embeds only what is missing.

        The marker is written before the first point, and only then are old points removed, so
        whatever a cut leaves behind is described by a marker. A retry that is the same event,
        revision and embedding setup, and needs the same points, keeps the points that exist and
        embeds the rest; anything else is today's full replace. Errors after the first write never
        remove points: they fail the attempt, and the next one converges.

        Returns a ``WriteCoverage`` only when this run started from nothing (not resuming, first index of the virtual
        record) and wrote every document; otherwise ``None``.
        """
        if not await self._still_present(_RecordPresence(self.graph_provider, record_id, max_age_s=0.0), record_id):
            return None
        # The epoch this record is written under, once: the ids it wants and the ids its batches write are the same ones.
        fence = _note_fence(await self._precision_guard().capture(collection_name))
        # Documents with no text are never written (the batch drops them), so they are not wanted either.
        documents = _embeddable_documents(documents)
        point_ids = [deterministic_point_id(d.metadata, d.page_content, fence) for d in documents]
        digest = digest_of(point_ids)
        key = self._embed_key()
        prior = attempt.prior
        resuming = bool(
            attempt.resume
            and prior.get(EMBED_DIGEST) == digest
            and prior.get(EMBED_KEY) == key
        )
        if resuming and not self.collection_registry.fence_ready(collection_name):
            self.logger.warning(
                "Record %s: the revision and setup fields of collection %s are not indexed; "
                "embedding everything again", record_id, collection_name,
            )
            resuming = False
        if attempt.resume and not resuming:
            self.logger.warning(
                "Record %s: the stored blocks or the embedding setup differ from the interrupted run "
                "(digest %s -> %s, key %s -> %s); embedding everything again",
                record_id, prior.get(EMBED_DIGEST), digest, prior.get(EMBED_KEY), key,
            )
        attempt.stamp = {POINT_REV: attempt.rev, POINT_KEY: key}
        # The same event keeps its embedding clock even when its points have to be discarded; a
        # clock that cannot be read is treated as spent, so an unknown chain is never given a new one.
        carried_seconds, carried_uncounted = carried_counters(attempt.prior, attempt.delivery_id)
        restarted = not resuming and bool(attempt.prior) and attempt.prior.get(EMBED_DELIVERY_ID) == attempt.delivery_id
        progress = current_progress()

        fresh = False
        if not resuming:
            fresh = is_fresh_vrid(virtual_record_id)
            if not fresh:
                await self.require_matching_precision_before_delete(collection_name, org_id)
            await self._write_embed_marker(record_id, {
                EMBED_VRID: virtual_record_id,
                EMBED_REV: attempt.rev,
                EMBED_KEY: key,
                EMBED_DIGEST: digest,
                EMBED_TOTAL: len(set(point_ids)),
                EMBED_DELIVERY_ID: attempt.delivery_id,
                EMBED_STARTED_MS: int(time.time() * 1000),
                EMBED_SECONDS: carried_seconds if carried_seconds is not None else float(_unknown_clock_seconds()),
                EMBED_UNCOUNTED: carried_uncounted or 0,
                EMBED_DONE: 0,
            })
            if not fresh:
                with stage("vector.delete"):
                    await self.delete_embeddings(virtual_record_id, collection_name, org_id=org_id)
            else:
                note(vector_delete="skipped_first_index")
            todo = documents
            present = set()
        else:
            # An attempt stopped before its full delete leaves the older revision's points, under the ids this one wants (the id
            # follows the block and its text, not the revision). Counted as present, they would be skipped and then fenced.
            await self._drop_points_of_other_runs(attempt, key, virtual_record_id, collection_name, org_id)
            with stage("vector.exists"):
                present = await self._existing_ids(collection_name, list(dict.fromkeys(point_ids)))
            todo = [d for d, pid in zip(documents, point_ids) if pid not in present]
            self.logger.debug(
                "Record %s: resuming embedding, %d of %d points exist, %d to embed",
                record_id, len(present), len(set(point_ids)), len(todo),
            )

        if progress is not None:
            progress.plan(len(set(point_ids)), len(present), restarted=restarted)
            await progress.report(force=True)

        if todo:
            # A resumed run checks every wanted point at its end (``_fence_and_verify``), so only a full run checks here.
            await self._write_and_verify(todo, record_id, collection_name, fence, record=record, verify=not resuming)
        log = _POINTED.get()
        if present and log is not None:  # kept from the interrupted run of this same revision: they are this run's points too
            log.wrote.update(d.metadata["blockId"] for d, pid in zip(documents, point_ids) if pid in present and d.metadata.get("blockId"))
        if progress is not None:
            progress.finish()

        await self._check_for_leaks(collection_name, org_id, virtual_record_id)
        if not resuming:
            return WriteCoverage(virtual_record_id, collection_name, full=True) if fresh else None
        await self._fence_and_verify(
            attempt, key, point_ids, record_id, virtual_record_id, collection_name, org_id,
            documents=documents, fence=fence, record=record,
        )
        return None

    async def _drop_points_of_other_runs(
        self, attempt: EmbedAttempt, key: str, virtual_record_id: str, collection_name: str, org_id: str | None,
    ) -> None:
        """Delete the virtual record's points of another revision or embedding setup; a missing field counts as different. Both
        deletes pin the org and the virtual record."""
        org = org_for_filter(org_id, match_bound=True)
        with stage("vector.delete"):
            for field, value in ((POINT_REV, attempt.rev), (POINT_KEY, key)):
                stale = await self.vector_db_service.filter_collection(
                    must={"orgId": org, "virtualRecordId": virtual_record_id},
                    must_not={field: value},
                )
                async with _fenced("the fence of a resumed run"):
                    await self.vector_db_service.delete_points(collection_name, stale)

    async def _fence_and_verify(
        self,
        attempt: EmbedAttempt,
        key: str,
        point_ids: list[str],
        record_id: str,
        virtual_record_id: str,
        collection_name: str,
        org_id: str | None,
        *,
        documents: list[Document],
        fence: Fence,
        record: "Record | None" = None,
    ) -> None:
        """End of a resumed run: drop points of another revision or setup, and require every wanted point.

        A pod that lost its lease can still land a write after this run began, and points written
        before the revision and setup were recorded on them carry neither field; a missing field
        counts as different.
        """
        await self._drop_points_of_other_runs(attempt, key, virtual_record_id, collection_name, org_id)
        wanted = dict(zip(point_ids, documents))
        with stage("vector.exists"):
            await self._verify_complete(wanted, record_id, collection_name, fence, record, strict=True)

    # ------------------------------------------------------------------
    # Embedding creation entry point
    # ------------------------------------------------------------------

    async def _create_embeddings(
        self,
        chunks: List,
        record_id: str,
        virtual_record_id: str,
        collection_name: str,
        org_id: str | None = None,
        record: "Record | None" = None,
    ) -> WriteCoverage | None:
        if not chunks:
            raise EmbeddingError("No chunks provided for embedding creation")

        langchain_docs: List[Document] = []
        image_chunks: List[dict] = []

        for chunk in chunks:
            if isinstance(chunk, Document):
                langchain_docs.append(chunk)
            else:
                image_chunks.append(chunk)

        attempt = current_attempt()
        if (
            attempt is not None
            and attempt.eligible
            and attempt.vrid == virtual_record_id
            and langchain_docs
            and not image_chunks
        ):
            try:
                coverage = await self._embed_resumably(
                    attempt, langchain_docs, record_id, virtual_record_id, collection_name, org_id, record=record
                )
            except (NonRetryableError, RecordBusy):  # a lost lease is a handback, not a failed record
                raise
            except (IndexingError, VectorStoreError):
                raise
            except Exception as e:
                raise VectorStoreError(
                    "Failed to store documents in vector store",
                    details={"error": str(e)},
                ) from e
            note(chunks=len(langchain_docs) + len(image_chunks))
            self.logger.debug(f"Embeddings created and stored for record '{record_id}'")
            return coverage

        # Delete existing embeddings first (full replace, non-reconciliation path)
        fresh = is_fresh_vrid(virtual_record_id)
        if fresh:
            note(vector_delete="skipped_first_index")
        else:
            await self.require_matching_precision_before_delete(collection_name, org_id)
            with stage("vector.delete"):
                await self.delete_embeddings(virtual_record_id, collection_name, org_id=org_id)

        self.logger.debug(
            f"Processing {len(langchain_docs)} text + {len(image_chunks)} image chunks"
        )

        if image_chunks:
            image_base64s = [c.get("image_uri") for c in image_chunks]
            with stage("embed.image", detail=f"{len(image_chunks)} images"):
                points = await self._process_image_embeddings(image_chunks, image_base64s, record_id)
            with stage("vector.upsert", detail=f"{len(points)} image points"):
                await self._store_image_points(points, collection_name)

        if langchain_docs:
            try:
                await self._write_and_verify(langchain_docs, record_id, collection_name, record=record)
            except (NonRetryableError, RecordBusy):
                raise
            except Exception as e:
                raise VectorStoreError(
                    "Failed to store documents in vector store",
                    details={"error": str(e)},
                ) from e

        await self._check_for_leaks(collection_name, org_id, virtual_record_id)
        note(chunks=len(langchain_docs) + len(image_chunks))
        self.logger.debug(f"Embeddings created and stored for record '{record_id}'")
        # A full replace of an existing virtual record is not covered: the delete and the write are separate steps.
        return WriteCoverage(virtual_record_id, collection_name, full=True) if fresh else None

    async def _confirm_batch(
        self, guard: PrecisionGuard, collection_name: str, precision: str, fence: Fence, documents: list[Document],
    ) -> None:
        """After the write: the epoch and the pin are still the batch's, else the error is raised.

        On a definite verdict (the pin holds the other precision, or the epoch moved) the points of this batch's records at this
        precision and epoch, in the writer's organisation, are removed first: they are invalid whoever wrote them. Any other outcome
        (a pin that cannot be read or is missing, a cancellation) removes nothing and leaves a debt entry that is settled later by
        reading the pin and the epoch again; a pin that was unreadable is confirmed again before that.
        """
        org = _bound_org()
        record_ids = sorted({d.metadata.get("virtualRecordId") for d in documents if d.metadata.get("virtualRecordId")})
        extras = [{"virtualRecordId": record_ids}] if record_ids else []
        try:
            await guard.confirm_after_write(collection_name, org, precision, fence)
        except UNCONFIRMED_WRITE as exc:
            if not extras:
                self.logger.info(
                    "The points of an unconfirmed batch in '%s' were not removed: its %d documents name no record",
                    collection_name, len(documents),
                )
                raise
            settled = await guard.settle_unconfirmed(collection_name, org, precision, fence, extras, exc)
            if settled is None:
                return
            if settled is exc:
                raise
            raise settled from exc
        except asyncio.CancelledError:
            await self._note_unconfirmed_batch(guard, collection_name, precision, fence, documents, cancelled=True)
            raise

    async def _note_unconfirmed_batch(
        self, guard: PrecisionGuard, collection_name: str, precision: str, fence: Fence, documents: list[Document],
        *, cancelled: bool = False,
    ) -> None:
        """Leave a debt entry for the points of a batch whose write may still land (it was cancelled, or the store
        stopped waiting for it): the entry is settled later by reading the pin and the epoch again. Raises only a cancellation
        that arrives while it is written (see ``PrecisionGuard.note_debts``)."""
        record_ids = sorted({d.metadata.get("virtualRecordId") for d in documents if d.metadata.get("virtualRecordId")})
        if not record_ids:
            return
        await guard.note_debts(
            collection_name, _bound_org(), [(precision, {"virtualRecordId": record_ids})], fence, cancelled=cancelled,
        )

    async def _check_for_leaks(self, collection_name: str, org_id: str | None, virtual_record_id: str) -> None:
        """End of a record: no point of the record may carry the other precision's tag.

        A claim race or a pin released under a writer can leave one. Only those points are removed (the
        record's other points may be unchanged blocks of a reconciled record), and the message goes back to the queue.
        """
        if not isinstance(self.dense_embeddings, EmbeddingServerEmbeddings):
            return
        guard = self._precision_guard()
        org = org_for_filter(org_id, match_bound=True)
        await guard.sweep_dead(collection_name, org, throttle=True)
        standing = await guard.standing(collection_name, org, fresh=True)
        if standing.precision is None:
            return
        if await guard.leaked(collection_name, org, virtual_record_id, standing.precision):
            await guard.delete_leaked(collection_name, org, virtual_record_id, standing.precision)
            raise PrecisionFlip(
                f"points of the other precision were found in '{collection_name}' for this record and removed; "
                f"the index holds {standing.precision}",
            )

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def index_documents(
        self,
        block_containers: BlocksContainer,
        org_id: str,
        record_id: str,
        virtual_record_id: str,
        block_ids_to_delete: set | None = None,
        is_reconciliation: bool = False,
        record: Optional["Record"] = None,
        titles: dict[int, str] | None = None,
        member_blocks: list | None = None,
    ) -> bool | None:
        try:
            with stage("embed.setup"):
                is_multimodal_embedding = await self.get_embedding_model_instance()
                collection_name = await self._ensure_collection(org_id, record, self.embedding_size)
        except Exception as e:
            raise IndexingError(
                "Failed to get embedding model instance",
                details={"error": str(e)},
            ) from e
        attempt = current_attempt()
        if is_reconciliation and attempt is not None and attempt.stamp is None and _attempt_rev(virtual_record_id) is not None:
            # An update's points say which revision and setup wrote them, as a full index's do (the stamp is set there by
            # _embed_resumably, which an update does not go through).
            attempt.stamp = {POINT_REV: attempt.rev, POINT_KEY: self._embed_key()}

        # No LLM is resolved here any more: the only thing it was used for was
        # describing images, which now happens before the record is stored
        # (`ImageDescriber`). Text-only indexing no longer fails on a
        # deployment with no chat model configured.
        blocks = block_containers.blocks
        block_groups = block_containers.block_groups
        if titles is None:
            titles = table_titles(blocks, block_groups)

        with stage("graph.membership"):
            tokens = await self._bind_membership(virtual_record_id, record)
        progress = current_progress()

        async def embed_section(docs: list[Document]) -> None:
            # Every embed of a reconciliation is planned, so a wait at the embedding server pauses the
            # budget. Planned once (a second plan would restart the attempt's clock) and timed only while
            # embedding: the splitting and deletes between sections have no batches to beat.
            if progress is not None:
                if progress.planned:
                    progress.unfinish()
                else:
                    progress.plan(0, 0)
            await self._write_and_verify(docs, record_id, collection_name, record=record)
            if progress is not None:
                progress.finish()

        try:
            # On reconciliation: always refresh the record summary first
            if block_ids_to_delete or is_reconciliation:
                summary_block_id_set = {
                    f"{virtual_record_id}{RECORD_SUMMARY_BLOCK_ID_SUFFIX}"
                }
                await self.delete_blocks_by_ids(summary_block_id_set, virtual_record_id, collection_name, org_id=org_id)

                if record is not None:
                    semantic_metadata = getattr(record, "semantic_metadata", None)
                    if semantic_metadata:
                        summary_doc = self._build_record_summary_document(
                            record_id, virtual_record_id, org_id, semantic_metadata
                        )
                        if summary_doc:
                            await embed_section(_bounded_documents(summary_doc.page_content, summary_doc.metadata))

                # The residue spans the whole file, so any change replaces it. The code documents below
                # rebuild it; with no code block or class re-indexed (only deletions) it is rebuilt here.
                code_members = [b for b in member_blocks or [] if _is_code_block(b)]
                if code_members:
                    await self.delete_blocks_by_ids(
                        {code_residue_block_id(virtual_record_id)}, virtual_record_id, collection_name, org_id=org_id)
                    if not any(map(_is_code_block, blocks)) and not any(
                            g.sub_type == GroupSubType.CODE_CLASS for g in block_groups):
                        context = _record_context_line(record)
                        residue = await to_thread_in(_record_cpu(_code_step_data(code_members, (), context)), code_residue_documents,
                                                     code_members, virtual_record_id, org_id, context)
                        if residue:
                            await embed_section(residue)

            if not blocks and not block_groups:
                if block_ids_to_delete:
                    await self.delete_blocks_by_ids(block_ids_to_delete, virtual_record_id, collection_name, org_id=org_id)
                await self._cleanup_orphaned_embeddings_if_needed(
                    record_id, virtual_record_id, org_id, record
                )
                # A record with nothing to write still ends here: points a writer that died left are found now.
                await self._check_for_leaks(collection_name, org_id, virtual_record_id)
                return None

            text_blocks = []
            image_blocks = []
            table_blocks = []
            sql_row_blocks = []
            code_blocks = []

            for block in blocks:
                block_type = (
                    str(block.type.value).lower()
                    if hasattr(block.type, "value")
                    else str(block.type).lower()
                )
                if block_type == "code":
                    code_blocks.append(block)
                elif block_type in ["text", "paragraph", "textsection", "heading", "quote"]:
                    text_blocks.append(block)
                elif (
                    block_type in ["image", "drawing"]
                    and isinstance(block.data, dict)
                    and block.data.get("uri")
                ):
                    image_blocks.append(block)
                elif block_type == "table_row":
                    sub_type = ""
                    if hasattr(block, "sub_type") and block.sub_type:
                        sub_type = (
                            str(block.sub_type.value).lower()
                            if hasattr(block.sub_type, "value")
                            else str(block.sub_type).lower()
                        )
                    if sub_type in ["sql_table", "sql_view"]:
                        sql_row_blocks.append(block)
                    else:
                        table_blocks.append(block)
                elif block_type in ["table", "table_cell"]:
                    table_blocks.append(block)

            self.logger.debug(
                f"Processing {len(blocks)} blocks and {len(block_groups)} block_groups"
            )
            self.logger.debug(
                f"Block classification: text={len(text_blocks)}, image={len(image_blocks)}, "
                f"table={len(table_blocks)}, sql_row={len(sql_row_blocks)}, "
                f"code={len(code_blocks)}"
            )

            documents_to_embed: List = []

            # ── Code blocks and classes ──
            class_groups = [g for g in block_groups if g.sub_type == GroupSubType.CODE_CLASS]
            if code_blocks or class_groups:
                context = _record_context_line(record)
                # Tokenizing every block is CPU work, kept off the loop the consumers share.
                documents_to_embed.extend(
                    await to_thread_in(
                        _record_cpu(_code_step_data(member_blocks or code_blocks, class_groups, context)),
                        code_documents_for_record,
                        code_blocks, class_groups, virtual_record_id, org_id,
                        context, member_blocks=member_blocks,
                    )
                )
                self.logger.debug("Added code documents for embedding")

            # ── Text blocks ──
            repo_record = (getattr(record, "connector_name", None), getattr(record, "record_type", None))
            # True when the no-point rule below is the whole reason nothing is embedded: every block is text it drops.
            only_unpointed_repo_text = False
            if text_blocks and is_repo_file_without_points(
                    *repo_record, getattr(record, "record_name", None), getattr(record, "external_record_id", None)):
                if is_reconciliation or not is_fresh_vrid(virtual_record_id):
                    # Points an earlier index wrote for them go too.
                    await self.delete_blocks_by_ids(
                        {b.id for b in text_blocks}, virtual_record_id, collection_name, org_id=org_id)
                only_unpointed_repo_text = len(text_blocks) == len(blocks) and not class_groups and not any(
                    str(getattr(g.type, "value", g.type)).lower() in ("table", "view") for g in block_groups)
                text_blocks = []
            if text_blocks:
                try:
                    code_text = [b for b in text_blocks if _is_code_text(b)]
                    # A partial update passes only the changed groups; the heading may come from one left out.
                    all_groups = getattr(getattr(record, "block_containers", None), "block_groups", None)
                    # The fallback heading names the record only when no copy can share these points.
                    headings = code_text_headings(
                        code_text, all_groups if isinstance(all_groups, list) else block_groups,
                        _record_context_line(record) if _own_record_name(record) is not None else "",
                    ) if code_text else {}
                    packed: Counter = Counter()
                    with stage("chunk", detail=f"{len(text_blocks)} text blocks"):
                        text_documents = await to_thread_timed_from_start(
                            lambda: _process_text_blocks(
                                text_blocks, virtual_record_id, org_id,
                                self.model_window, headings, packed,
                                # A repo's docs as one point a block: their sentence points crowded its code out of search.
                                "B" if is_repo_doc_file(*repo_record) else None,
                            ),
                            _TEXT_PROCESSING_TIMEOUT_S,
                            _record_cpu([*(b.data for b in text_blocks), *headings.values()]),
                        )
                    if progress is not None:
                        progress.note_packed(packed)
                    documents_to_embed.extend(text_documents)
                    self.logger.debug("Added text documents for embedding")
                except asyncio.TimeoutError:
                    raise DocumentProcessingError(
                        f"Text processing timed out after {_TEXT_PROCESSING_TIMEOUT_S}s "
                        f"for record {record_id} ({len(text_blocks)} blocks)",
                        details={"record_id": record_id, "block_count": len(text_blocks)},
                    )
                except Exception as e:
                    raise DocumentProcessingError(
                        "Failed to create text document objects",
                        details={"error": str(e)},
                    ) from e

            # ── Image blocks ──
            if image_blocks:
                try:
                    valid_image_blocks = [
                        b for b in image_blocks
                        if isinstance(b.data, dict) and b.data.get("uri")
                    ]
                    if valid_image_blocks:
                        # `ImageDescriber` already wrote the prose before this
                        # record was stored (see `SinkOrchestrator.index`), so
                        # both branches read one description instead of each
                        # deriving its own -- and the text-embedding branch no
                        # longer pays a second vision call per image.
                        for block in valid_image_blocks:
                            description = self._image_block_description(block)
                            point_metadata = {
                                "virtualRecordId": virtual_record_id,
                                "blockId": block.id,
                                "blockIndex": block.index,
                                "orgId": org_id,
                                "isBlock": True,
                                "isBlockGroup": False,
                                "blockType": BlockType.IMAGE.value,
                                "isImage": True,
                            }
                            if is_multimodal_embedding:
                                documents_to_embed.append({
                                    "image_uri": block.data.get("uri"),
                                    "description": description,
                                    "metadata": point_metadata,
                                })
                            elif description:
                                # Text-only embeddings: the description IS the
                                # image as far as this index is concerned, so
                                # an image without one has nothing to embed.
                                documents_to_embed.extend(_bounded_documents(description, point_metadata))
                except Exception as e:
                    raise DocumentProcessingError(
                        "Failed to create image document objects",
                        details={"error": str(e)},
                    ) from e

            # ── Block groups (SQL tables/views and regular tables) ──
            for block_group in block_groups:
                block_group_type = (
                    str(block_group.type.value).lower()
                    if hasattr(block_group.type, "value")
                    else str(block_group.type).lower()
                )
                sub_type = ""
                if hasattr(block_group, "sub_type") and block_group.sub_type:
                    sub_type = (
                        str(block_group.sub_type.value).lower()
                        if hasattr(block_group.sub_type, "value")
                        else str(block_group.sub_type).lower()
                    )

                if block_group_type in ["table", "view"] and sub_type in [
                    "sql_table", "sql_view"
                ]:
                    block_data = block_group.data or {}
                    fqn = block_data.get("fqn", "")
                    sql_base_metadata = {
                        "virtualRecordId": virtual_record_id,
                        "blockId": block_group.id,
                        "blockGroupIndex": block_group.index,
                        "orgId": org_id,
                        "isBlock": False,
                        "isBlockGroup": True,
                        "blockType": sub_type,
                    }

                    if sub_type == "sql_table":
                        ddl = block_data.get("ddl", "")
                        table_summary = block_data.get("table_summary", "")
                        if ddl:
                            parts = []
                            if table_summary:
                                parts.append(f"/* Table Description:\n{table_summary}\n*/")
                            parts.append(ddl)
                            documents_to_embed.extend(_bounded_documents(
                                "\n\n".join(parts), sql_base_metadata,
                            ))
                            self.logger.debug(
                                f"Added SQL TABLE DDL+Summary for embedding: {fqn}"
                            )

                    elif sub_type == "sql_view":
                        definition = block_data.get("definition", "") or ""
                        source_tables = block_data.get("source_tables", [])
                        source_tables_summary = block_data.get("source_tables_summary", "")
                        source_table_ddls = block_data.get("source_table_ddls", {})
                        comment = block_data.get("comment", "") or ""
                        is_secure = block_data.get("is_secure", False)

                        view_context_parts = [f"-- View: {fqn}"]
                        if is_secure:
                            view_context_parts.append("-- Note: This is a secure view")
                        if source_tables:
                            view_context_parts.append(
                                f"-- Source Tables: {', '.join(source_tables)}"
                            )
                        if comment:
                            view_context_parts.append(f"-- Comment: {comment}")
                        if source_tables_summary:
                            view_context_parts.append(
                                f"-- Source Table Schemas:\n{source_tables_summary}"
                            )
                        if source_table_ddls:
                            view_context_parts.append("-- Source Table DDLs:")
                            for t_fqn, ddl_text in source_table_ddls.items():
                                view_context_parts.append(f"-- {t_fqn}:\n{ddl_text}")
                        if definition:
                            view_context_parts.append(f"\n{definition}")

                        view_context = "\n".join(view_context_parts)
                        if len(view_context.strip()) > len(f"-- View: {fqn}"):
                            documents_to_embed.extend(_bounded_documents(
                                view_context, sql_base_metadata,
                            ))
                            self.logger.debug(
                                f"Added SQL VIEW for embedding: {fqn}"
                            )
                        else:
                            self.logger.warning(
                                f"SQL VIEW {fqn} has no embeddable content, skipping"
                            )

                elif block_group_type == "table":
                    table_data = block_group.data
                    if table_data:
                        table_summary = anchor_text_only(table_data.get("table_summary", ""))
                        if table_summary:
                            documents_to_embed.extend(_bounded_documents(
                                _with_title(titles.get(block_group.index), table_summary),
                                {
                                    "virtualRecordId": virtual_record_id,
                                    "blockId": block_group.id,
                                    "blockGroupIndex": block_group.index,
                                    "orgId": org_id,
                                    "isBlock": False,
                                    "isBlockGroup": True,
                                    "blockType": BlockType.TABLE.value,
                                },
                            ))

            # ── SQL row blocks ──
            sql_rows_embedded = 0
            for block in sql_row_blocks:
                block_data = block.data or {}
                row_text = block_data.get("row_natural_language_text", "")
                if row_text:
                    documents_to_embed.extend(_bounded_documents(
                        row_text,
                        {
                            "virtualRecordId": virtual_record_id,
                            "blockId": block.id,
                            "blockIndex": block.index,
                            "orgId": org_id,
                            "isBlock": True,
                            "isBlockGroup": False,
                            "blockType": BlockType.TABLE_ROW.value,
                            **_row_group_meta(block.parent_index),
                        },
                    ))
                    sql_rows_embedded += 1
            if sql_rows_embedded > 0:
                self.logger.debug(f"Added {sql_rows_embedded} SQL row(s) for embedding")

            # ── Regular table blocks ──
            for block in table_blocks:
                block_type = (
                    str(block.type.value).lower()
                    if hasattr(block.type, "value")
                    else str(block.type).lower()
                )
                if block_type == "table":
                    table_data = block.data
                    if table_data:
                        table_summary = anchor_text_only(table_data.get("table_summary", ""))
                        if table_summary:
                            documents_to_embed.extend(_bounded_documents(
                                table_summary,
                                {
                                    "virtualRecordId": virtual_record_id,
                                    "blockId": block.id,
                                    "blockIndex": block.index,
                                    "orgId": org_id,
                                    "isBlock": False,
                                    # A block, not a group: readers index
                                    # block_groups with a group point's index.
                                    "isBlockGroup": False,
                                    "blockType": BlockType.TABLE.value,
                                },
                            ))
                elif block_type == "table_row":
                    table_data = block.data
                    if table_data:
                        row_text = anchor_text_only(
                            table_data.get("row_natural_language_text", "")
                        )
                        if row_text:
                            documents_to_embed.extend(_bounded_documents(
                                _with_title(titles.get(block.parent_index), row_text),
                                {
                                    "virtualRecordId": virtual_record_id,
                                    "blockId": block.id,
                                    "blockIndex": block.index,
                                    "orgId": org_id,
                                    "isBlock": True,
                                    "isBlockGroup": False,
                                    "blockType": BlockType.TABLE_ROW.value,
                                    **_row_group_meta(block.parent_index),
                                },
                            ))

            if _point_policy() == "C":
                # Counting tokens is a blocking request to the embedding server.
                documents_to_embed = await to_thread_in(
                    _record_cpu(getattr(d, "page_content", None) for d in documents_to_embed),
                    _group_table_row_documents, documents_to_embed, self.model_window
                )
            # From the record's full lists: a partial update passes only the changed blocks.
            full = getattr(record, "block_containers", None)
            full = full if isinstance(full, BlocksContainer) else block_containers
            await to_thread_in(
                # It reads every block of the record, also those a partial update leaves alone, and the text of the
                # points made from groups (table summaries, DDL), which no block holds.
                _record_cpu([*(b.data for b in full.blocks), *(
                    d.page_content for d in documents_to_embed if isinstance(d, Document) and d.metadata.get("isBlockGroup"))]),
                _add_index_context, documents_to_embed, _own_record_name(record), full, self.model_window,
            )

            # Record summary (only on fresh full index, not reconciliation/partial update)
            if record is not None and not (is_reconciliation or block_ids_to_delete):
                await self._refresh_record_summary_documents(
                    documents_to_embed, record, org_id, record_id, virtual_record_id
                )

            if not documents_to_embed:
                # A repo catalog or font-metrics file gets no points on purpose: routine. Any other record that ends
                # here lost content (an image without a description, a table without a summary) and keeps the warning.
                log_no_documents = self.logger.info if only_unpointed_repo_text else self.logger.warning
                log_no_documents("No documents to embed after filtering by block type")
                if block_ids_to_delete:
                    await self.delete_blocks_by_ids(block_ids_to_delete, virtual_record_id, collection_name, org_id=org_id)
                await self._cleanup_orphaned_embeddings_if_needed(
                    record_id, virtual_record_id, org_id, record
                )
                await self._check_for_leaks(collection_name, org_id, virtual_record_id)
                return True

            # ── Embed and store ──
            coverage: WriteCoverage | None = None
            if is_reconciliation:
                # Partial update: no full delete; only changed blocks. Points already stored
                # under a block being re-embedded (written with random ids before point ids
                # were derived from the block, or by an attempt that stopped part way) would
                # sit beside their replacements, so they go first.
                reindexed_ids = {b.id for b in blocks} | {bg.id for bg in block_groups}
                with stage("vector.delete"):
                    await self.delete_blocks_by_ids(reindexed_ids, virtual_record_id, collection_name, org_id=org_id)
                if block_ids_to_delete:
                    # A block id in both sets was just replaced; deleting it now would drop
                    # the new points.
                    block_ids_to_delete = set(block_ids_to_delete) - reindexed_ids
                langchain_docs = [d for d in documents_to_embed if isinstance(d, Document)]
                image_chunks = [d for d in documents_to_embed if not isinstance(d, Document)]
                if langchain_docs:
                    await embed_section(langchain_docs)
                if image_chunks:
                    image_base64s = [c.get("image_uri") for c in image_chunks]
                    points = await self._process_image_embeddings(
                        image_chunks, image_base64s, record_id
                    )
                    await self._store_image_points(points, collection_name)
                await self._check_for_leaks(collection_name, org_id, virtual_record_id)
            else:
                coverage = await self._create_embeddings(
                    documents_to_embed, record_id, virtual_record_id, collection_name, org_id=org_id, record=record
                )

            if progress is not None:
                progress.finish()

            if block_ids_to_delete:
                self.logger.debug(f"Deleting {len(block_ids_to_delete)} removed blocks")
                with stage("vector.delete"):
                    await self.delete_blocks_by_ids(block_ids_to_delete, virtual_record_id, collection_name, org_id=org_id)

            self.logger.debug(
                f"Indexing complete for record {record_id}: "
                f"{len(documents_to_embed)} documents"
            )

            with stage("vector.cleanup"):
                if not await self._cleanup_orphaned_embeddings_if_needed(record_id, virtual_record_id, org_id, record):
                    await self._resync_membership_after_write(virtual_record_id, record_id, coverage=coverage, record_checked=True)
            return True

        except (IndexingError, VectorStoreError, DocumentProcessingError, EmbeddingError, NonRetryableError, RecordBusy):
            raise  # a lost or busy lease (RecordBusy) is handed back by apply, not counted as a failed attempt
        except Exception as e:
            raise IndexingError(
                "Unexpected error during indexing",
                details={"error_type": type(e).__name__, "error": str(e)},
            ) from e
        finally:
            if progress is not None:
                # Nothing after the embedding has batches to time (a no-op when nothing was planned).
                progress.finish()
            reset_membership_context(tokens)
