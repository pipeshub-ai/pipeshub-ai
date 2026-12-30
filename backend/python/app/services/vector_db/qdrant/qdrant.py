"""Qdrant vector database provider.

Fully async — uses AsyncQdrantClient exclusively.
Supports: sparse + dense named vectors, RRF prefetch/fusion.
"""

import asyncio
import contextvars
import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Union
from urllib.parse import quote

from qdrant_client import AsyncQdrantClient  # type: ignore
from qdrant_client.http.models import (  # type: ignore
    BinaryQuantization,
    BinaryQuantizationConfig,
    BinaryQuantizationEncoding,
    BinaryQuantizationQueryEncoding,
    CollectionParamsDiff,
    CompressionRatio,
    Datatype,
    Disabled,
    Distance,
    Filter,
    FilterSelector,
    HasIdCondition,
    HnswConfigDiff,
    IntegerIndexParams,
    IntegerIndexType,
    KeywordIndexParams,
    KeywordIndexType,
    MatchValue,
    Memory,
    Modifier,
    OptimizersConfigDiff,
    PayloadSchemaType,
    PayloadStorageParams,
    ProductQuantization,
    ProductQuantizationConfig,
    Range,
    ReadConsistencyType,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SetPayload,
    SetPayloadOperation,
    SparseIndexParams,
    SparseVectorParams,
    TurboQuantBitSize,
    TurboQuantization,
    TurboQuantQuantizationConfig,
    VectorParams,
    VectorParamsDiff,
    WalConfigDiff,
)
from qdrant_client.http.models import (
    FieldCondition as QdrantFieldCondition,
)

from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from app.core.org_context import spawn_in_request
from app.services.permissions.scope_fields import SCOPE_FENCE_FIELD, checked_fence
from app.services.vector_db.const.const import VIRTUAL_RECORD_ID_FIELD
from app.services.vector_db.errors import (
    OrgRequired,
    ServerVersionUnknown,
    UnsupportedStorageLayout,
)
from app.services.vector_db.filters import (
    forbid_fence_in_payload,
    forbid_org_in_payload,
    is_missing,
    keep_org_in_overwrite,
    nested_payload_parts,
    require_filter_org,
    split_metadata_keys,
)
from app.services.vector_db.fusion import MAX_TIE_READ
from app.services.vector_db.interface.vector_db import (
    IVectorDBService,
    strong_reads_active,
)
from app.services.vector_db.layout_autotune.model import (
    BALANCED_HNSW_MEMORY,
    BALANCED_QUANTIZATION,
    PLACEABLE_QUANTIZATION,
    LayoutSnapshot,
)
from app.services.vector_db.models import (
    BinaryEncoding,
    BinaryQueryEncoding,
    CollectionConfig,
    DenseQuantization,
    DistanceMetric,
    FieldCondition,
    FilterExpression,
    FilterMode,
    FilterValue,
    FusionMethod,
    HealthStatus,
    HNSWConfig,
    HybridSearchRequest,
    MemoryTier,
    MRLConfig,
    QuantizationType,
    ScrollResult,
    SearchFailureKind,
    SearchResult,
    SparseVector,
    TurboBits,
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorDBHealth,
    VectorDBMemoryReport,
    VectorPoint,
    WireCosts,
)
from app.services.vector_db.qdrant import layout_tuning
from app.services.vector_db.qdrant.config import QdrantConfig, qdrant_tls_options
from app.services.vector_db.qdrant.errors import (
    classify_qdrant_search_error,
    lacks_idf_modifier,
)
from app.services.vector_db.qdrant.memory_sizing import (
    assess_memory,
    named_dense_vectors,
    parse_memory_size,
)
from app.services.vector_db.qdrant.utils import (
    ACORN_MIN_SERVER,
    MAX_HNSW_EF_CONSTRUCT,
    SCOPED_IDF_MIN_SERVER,
    QdrantUtils,
    env_number,
    rescore_pool,
    rescored_once,
)
from app.services.vector_db.qdrant.write_status import checked_write
from app.services.vector_db.wire_executor import vector_wire_executor
from app.utils.env_config import env_choice
from app.utils.error_class import error_text, log_failure
from app.utils.logger import create_logger
from app.utils.logging_fields import log_event
from app.utils.threaded import settle_through_cancellation

if TYPE_CHECKING:
    from app.services.vector_db.qdrant.record_index import QdrantRecordIndex

logger = create_logger("qdrant_service")
# Points one exact search scans (``exact_search_max_points``): a full-precision scan of 100k filtered points, quantized collection,
# vectors on disk, stayed inside the hybrid search's budget on a laptop-sized node.
EXACT_SEARCH_MAX_POINTS = 100_000

# Qdrant cannot see its own container limit (its telemetry reports host RAM), so
# the deployment states it here; compose and Helm set it from the same value
# they give Qdrant's memory limit.
QDRANT_MEMORY_LIMIT_ENV = "QDRANT_MEMORY_LIMIT"
# The first release whose telemetry ram_size is the container's limit rather than the host's RAM.
_CONTAINER_AWARE_RAM_SIZE = (1, 20, 0)
# Applies to collections created after it is set; an existing graph keeps the value it was built with.
QDRANT_HNSW_EF_CONSTRUCT_ENV = "QDRANT_HNSW_EF_CONSTRUCT"
DEFAULT_HNSW_EF_CONSTRUCT = 256
# Once a shard has taken a few segments of writes, Qdrant keeps 1.2-1.6x this size of WAL on disk for
# good, per shard: 322 MB at 256 MB against 38 MB at 32 MB. Qdrant fixes it at creation (an update
# answers ok and leaves it unchanged), and passing it here keeps it off the server's own WAL setting.
QDRANT_WAL_CAPACITY_MB_ENV = "QDRANT_WAL_CAPACITY_MB"
DEFAULT_WAL_CAPACITY_MB = 32
MAX_WAL_CAPACITY_MB = 1024
# float16 (default) or float32 for the dense originals of collections created after it is set: Qdrant fixes a
# vector's datatype at creation and cannot change it. float32 sends no datatype, the request as before.
QDRANT_DENSE_DATATYPE_ENV = "QDRANT_DENSE_DATATYPE"
# The largest segment the optimizer may build, in KB of vector data; 0 leaves it to Qdrant, which picks about 256 MB per
# CPU. A merge reads every vector of the segments it joins, at random, while it builds the new graph. Under a 4 GiB
# limit about 1.6 GiB is left for the page cache, so merges into 0.6-0.85 GiB segments evicted what they were about to
# read: 15-23 GiB read back from disk per test run, against 0.1 GiB at 300000 (about 50k points at 3072-dim float16),
# with the same search results (docs/deployment/qdrant-search-tuning.md). Reconcile moves older collections to it.
QDRANT_MAX_SEGMENT_SIZE_KB_ENV = "QDRANT_MAX_SEGMENT_SIZE_KB"
DEFAULT_MAX_SEGMENT_SIZE_KB = 300_000
MAX_MAX_SEGMENT_SIZE_KB = 64 * 1024 * 1024
_MEMORY_REPORT_CONCURRENCY = 8
_QUANTIZATION_CACHE_SECONDS = 300.0
_REPLICATION_CACHE_SECONDS = 60.0
_REPLICATION_READ_ATTEMPTS = 3


def _send_resolved_queries_as_is(client: AsyncQdrantClient) -> AsyncQdrantClient:
    """``client``, made to send a query request whose query is already resolved (a ``models.Query``) as it is.

    qdrant-client deep-copies every request of a batch query before resolving its query field, even when resolving
    leaves the field as it was: for a hybrid search that copies both legs' vectors, ~16 ms of event-loop time per
    search. A request that needs resolving (a raw vector, a point id) still goes through the client's own path.
    """
    resolve_request = getattr(client, "_resolve_query_request", None)
    resolve = getattr(client, "_resolve_query", None)
    if not callable(resolve_request) or not callable(resolve):
        return client

    def resolved_as_is(request: object) -> object:
        query = getattr(request, "query", None)
        if query is not None and resolve(query) is query:
            return request
        return resolve_request(request)

    client._resolve_query_request = resolved_as_is  # type: ignore[method-assign]
    return client


def _stored_dense_vectors(telemetry: Mapping, infos: Mapping[str, Mapping]) -> dict[str, dict[str, int]]:
    """Per collection, the vectors each dense vector name holds on this node's local shards (``num_vectors_by_name``)."""
    out: dict[str, dict[str, int]] = {}
    for collection in ((telemetry.get("collections") or {}).get("collections") or []):
        name = collection.get("id") if isinstance(collection, Mapping) else None
        if name not in infos:
            continue
        params = (infos[name].get("config") or {}).get("params") or {}
        counts: dict[str, int] = {}
        for vector_name, _ in named_dense_vectors(params):
            total = sum(
                int((((shard or {}).get("local") or {}).get("num_vectors_by_name") or {}).get(vector_name) or 0)
                for shard in collection.get("shards") or []
            )
            if total:
                counts[vector_name] = total
        if counts:
            out[name] = counts
    return out


def _is_not_found_error(exc: Exception) -> bool:
    """Return True when *exc* represents a 404-style collection-not-found condition."""
    msg = str(exc).lower()
    # qdrant-client raises UnexpectedResponse with status 404 or a message
    # containing "not found" / "doesn't exist" for missing collections.
    return (
        "not found" in msg
        or "doesn't exist" in msg
        or "does not exist" in msg
        or "404" in msg
        or getattr(exc, "status_code", None) == 404
    )


_DISTANCE_MAP = {
    DistanceMetric.COSINE: Distance.COSINE,
    DistanceMetric.L2: Distance.EUCLID,
    DistanceMetric.DOT_PRODUCT: Distance.DOT,
}

_QDRANT_CAPABILITIES = VectorDBCapabilities(
    supports_sparse_vectors=True,
    supports_server_side_text_search=False,
    supported_fusion_methods=[FusionMethod.RRF],
    supports_multi_collection=True,
    max_recommended_collections=1000,
)


# Server versions that first accept each CollectionConfig v2 setting. Over gRPC an
# older server drops a field it does not know without an error, so a layout it
# cannot build would be created as something else; these are checked first.
_BINARY_ENCODING_SINCE = (1, 15, 0)
_TURBO_SINCE = (1, 18, 0)
_TIERS_SINCE = (1, 19, 0)
_TURBO_BITS8_SINCE = (1, 20, 0)


def _required_server(config: CollectionConfig) -> Optional[tuple[tuple[int, int, int], str]]:
    """The newest server version ``config`` needs, and the setting that needs it; None when any server will do."""
    needs: list[tuple[tuple[int, int, int], str]] = []
    if config.binary_encoding is not None or config.binary_query_encoding is not None:
        needs.append((_BINARY_ENCODING_SINCE, "binary quantization encodings"))
    if config.quantization == QuantizationType.TURBO:
        bits8 = config.turbo_bits == TurboBits.BITS8
        needs.append((_TURBO_BITS8_SINCE if bits8 else _TURBO_SINCE, "TurboQuant"))
    if config.tiers.configured():
        needs.append((_TIERS_SINCE, "memory tiers"))
    return max(needs) if needs else None


# Values the filters of one batch may list: Qdrant refuses a request over 32 MB, and a record id takes about 40 bytes.
_MAX_BATCH_FILTER_VALUES = 400_000


def _condition_values(cond: Any) -> int:  # noqa: ANN401
    """Values a filter condition lists, recursing into nested filters and counting both include and exclude lists."""
    total = 0
    for clause in (getattr(cond, "must", None), getattr(cond, "should", None), getattr(cond, "must_not", None)):
        for child in clause or ():
            total += _condition_values(child)
    match = getattr(cond, "match", None)
    if match is not None:
        total += len(getattr(match, "any", None) or ())
        total += len(getattr(match, "except_", None) or ())
    return total


def _required_records(cond: Any) -> int | None:  # noqa: ANN401
    """How many records a filter requires a point to be one of (also when that list sits in a nested ``must``; the shortest
    of several lists), or None when it lists none. Records in ``should`` or ``must_not`` do not bound what it admits."""
    counts = []
    for child in getattr(cond, "must", None) or ():
        nested = _condition_values(child) or 1 if getattr(child, "key", None) == VIRTUAL_RECORD_ID_FIELD else _required_records(child)
        if nested is not None:
            counts.append(nested)
    return min(counts, default=None)


def _condition_keys(cond: Any) -> set[str]:  # noqa: ANN401
    """The payload fields a filter reads, nested filters included."""
    keys = {key for holder in (cond, getattr(cond, "is_empty", None), getattr(cond, "is_null", None)) if isinstance(key := getattr(holder, "key", None), str)}
    for clause in (getattr(cond, "must", None), getattr(cond, "should", None), getattr(cond, "must_not", None)):
        for child in clause or ():
            keys |= _condition_keys(child)
    return keys


def _filter_values(leg: Any) -> int:  # noqa: ANN401
    """The listed values a leg sends: its filter's, plus its IDF corpus's when it carries one."""
    total = _condition_values(leg.filter) if leg.filter is not None else 0
    idf = getattr(leg.params, "idf", None)
    if idf is not None and getattr(idf, "corpus", None) is not None:
        total += _condition_values(idf.corpus)
    return total


# When the one-pool re-score is used (``_with_one_pool``): its second step costs about 2 ms per search of CPU, and what it
# saves is disk reads. The full-precision vectors of fewer admitted points than this (under 500 MB at 1536-dim float16) mostly
# stay in the page cache: over 100,000 points of a 1M collection it saved nothing, over 250,000 it more than halved a search.
ONE_POOL_MIN_POINTS = 150_000
# How the admitted points are told: a list of records by its length, any other filter by Qdrant's estimate, which takes
# 0.5 to 0.8 ms for up to about a hundred groups or connectors and grows with the list (27 ms for 10,000 records), so it is
# kept for some minutes per filter, not asked for listed records, and not asked past ``_MAX_ESTIMATED_VALUES``.
_LONG_RECORD_LIST = 5_000
_MAX_ESTIMATED_VALUES = 5_000
_ESTIMATE_TIMEOUT_SECONDS = 0.25
_MAX_ADMITTED_CACHE = 1_000


# A collection the operator chose no layout for gets the balanced one (TurboQuant 2-bit pinned, graph cached) where
# the server can build it; on an older or unreadable server it keeps int8, which every supported release builds.
# Only new collections: reconcile leaves an existing collection alone unless a layout was chosen.
_BALANCED_DEFAULT_SINCE = max(_TURBO_SINCE, _TIERS_SINCE)


def _with_store_default(config: CollectionConfig, version: Optional[tuple[int, int, int]]) -> CollectionConfig:
    """``config`` with Qdrant's default layout filled in, when the operator left the layout unchosen."""
    unchosen = (
        not config.quantization_configured
        and config.quantization == QuantizationType.SCALAR
        and not config.quantization_always_ram
        and not config.tiers.configured()
    )
    if version is None or version < _BALANCED_DEFAULT_SINCE:
        return config
    if not unchosen:
        # A chosen quantization says nothing about memory. Left without a tier, Qdrant puts the copy where the
        # on-disk originals are (cold) and the graph on disk, so every query reads both from disk: pin the copy
        # and cache the graph unless the operator placed them. Only a copy the layout autotuner can move back out is
        # pinned; an int8 or product copy is cached, so growing past the budget slows search instead of being killed.
        tiers = config.tiers
        quantized = config.quantization != QuantizationType.NONE and not config.quantization_always_ram
        copy = BALANCED_QUANTIZATION.memory if config.quantization in PLACEABLE_QUANTIZATION else MemoryTier.CACHED
        return replace(config, tiers=replace(
            tiers,
            quantized=tiers.quantized or (copy if quantized else None),
            hnsw=tiers.hnsw or BALANCED_HNSW_MEMORY,
        ))
    return replace(
        config,
        quantization=BALANCED_QUANTIZATION.kind,
        turbo_bits=BALANCED_QUANTIZATION.turbo_bits,
        tiers=replace(config.tiers, quantized=BALANCED_QUANTIZATION.memory, hnsw=BALANCED_HNSW_MEMORY),
    )


def _max_segment_size_kb() -> int | None:
    """The operator's segment cap in KB, or None to leave it to Qdrant."""
    return int(env_number(QDRANT_MAX_SEGMENT_SIZE_KB_ENV, DEFAULT_MAX_SEGMENT_SIZE_KB, 0, MAX_MAX_SEGMENT_SIZE_KB, int)) or None


def _wal_capacity_mb(config: CollectionConfig) -> int:
    """The operator's WAL capacity, lowered to what the collection says it needs at most."""
    configured = int(env_number(QDRANT_WAL_CAPACITY_MB_ENV, DEFAULT_WAL_CAPACITY_MB, 1, MAX_WAL_CAPACITY_MB, int))
    return min(configured, config.wal_capacity_mb) if config.wal_capacity_mb is not None else configured


# How long a read server release is trusted: long enough that collection creates do not each ask, short enough that an
# in-place Qdrant upgrade is seen within minutes.
_SERVER_VERSION_TTL_SECONDS = 300.0
# How long a failed or unparseable read is kept before asking again: every search asks for the release (to gate ACORN),
# so an unreadable one must not cost a round trip, or a whole client timeout, per search.
_SERVER_VERSION_RETRY_SECONDS = 30.0
# The read's own bound, far below the client's request timeout: it runs ahead of a search's dense query and inside
# connect(), and a stalled one must fall back to a search without ACORN instead of using up the caller's deadline.
_SERVER_VERSION_READ_TIMEOUT_SECONDS = 2.0


def _parse_version(text: object) -> Optional[tuple[int, int, int]]:
    parts = str(text or "").lstrip("v").split("-")[0].split(".")
    try:
        numbers = [int(p) for p in parts[:3]]
    except ValueError:
        return None
    if not numbers:
        return None
    return tuple([*numbers, 0, 0][:3])  # type: ignore[return-value]


def _memory(tier: Optional[MemoryTier]) -> Optional[Memory]:
    return Memory(tier.value) if tier is not None else None


def _on_disk(tier: Optional[MemoryTier], *, legacy: bool) -> bool:
    """The legacy ``on_disk`` flag sent next to a tier.

    It only says whether the structure leaves process memory: ``cached`` keeps
    ``on_disk: true`` so a server that ignores ``memory`` still memory-maps it
    instead of loading it into RAM. Qdrant 1.19+ lets ``memory`` win.
    """
    if tier is None:
        return legacy
    return tier != MemoryTier.PINNED


def _as_enum(enum: type, value: object) -> Optional[object]:
    if value is None:
        return None
    try:
        return enum(_as_text(value))
    except ValueError:
        return None


def _quantization_model(
    kind: QuantizationType,
    *,
    always_ram: bool,
    memory: Optional[Memory],
    binary_encoding: Optional[BinaryEncoding] = None,
    binary_query_encoding: Optional[BinaryQueryEncoding] = None,
    turbo_bits: Optional[TurboBits] = None,
) -> Optional[object]:
    if kind == QuantizationType.NONE:
        return None
    if kind == QuantizationType.PRODUCT:
        return ProductQuantization(
            product=ProductQuantizationConfig(
                compression=CompressionRatio.X4, always_ram=always_ram, memory=memory
            )
        )
    if kind == QuantizationType.BINARY:
        return BinaryQuantization(
            binary=BinaryQuantizationConfig(
                always_ram=always_ram,
                memory=memory,
                encoding=BinaryQuantizationEncoding(binary_encoding.value) if binary_encoding else None,
                query_encoding=(
                    BinaryQuantizationQueryEncoding(binary_query_encoding.value)
                    if binary_query_encoding
                    else None
                ),
            )
        )
    if kind == QuantizationType.TURBO:
        return TurboQuantization(
            turbo=TurboQuantQuantizationConfig(
                always_ram=always_ram,
                memory=memory,
                bits=TurboQuantBitSize(turbo_bits.value) if turbo_bits else None,
            )
        )
    return ScalarQuantization(
        scalar=ScalarQuantizationConfig(
            type=ScalarType.INT8, quantile=0.95, always_ram=always_ram, memory=memory
        )
    )


def _build_quantization_config(
    config: CollectionConfig,
    *,
    always_ram: Optional[bool] = None,
    memory: Optional[Memory] = None,
) -> Optional[object]:
    """Translate the provider-agnostic quantization knobs into a Qdrant config.

    NONE means "no quantization" — returns None, letting Qdrant use its own default.
    ``always_ram`` / ``memory`` override where the quantized copy lives (reconcile
    passes the collection's current placement so a type change does not move it).
    """
    tier = config.tiers.quantized
    if always_ram is None and memory is None:
        if tier is None:
            always_ram = config.quantization_always_ram
        else:
            always_ram, memory = tier == MemoryTier.PINNED, _memory(tier)
    return _quantization_model(
        config.quantization,
        always_ram=bool(always_ram),
        memory=memory,
        binary_encoding=config.binary_encoding,
        binary_query_encoding=config.binary_query_encoding,
        turbo_bits=config.turbo_bits,
    )


class CurrentQuantization(NamedTuple):
    """A collection's quantization as Qdrant reports it."""

    kind: QuantizationType
    always_ram: Optional[bool]
    memory: Optional[MemoryTier]
    binary_encoding: Optional[BinaryEncoding]
    binary_query_encoding: Optional[BinaryQueryEncoding]
    turbo_bits: Optional[TurboBits]
    inner: object


_QUANTIZATION_ATTRS = (
    ("scalar", QuantizationType.SCALAR),
    ("product", QuantizationType.PRODUCT),
    ("binary", QuantizationType.BINARY),
    ("turbo", QuantizationType.TURBO),
)


def _current_quantization(quantization_config: object) -> Optional[CurrentQuantization]:
    for attr, kind in _QUANTIZATION_ATTRS:
        inner = getattr(quantization_config, attr, None)
        if inner is None:
            continue
        always_ram = getattr(inner, "always_ram", None)
        return CurrentQuantization(
            kind=kind,
            always_ram=always_ram if isinstance(always_ram, bool) else None,
            memory=_as_enum(MemoryTier, getattr(inner, "memory", None)),  # type: ignore[arg-type]
            binary_encoding=_as_enum(BinaryEncoding, getattr(inner, "encoding", None)),  # type: ignore[arg-type]
            binary_query_encoding=_as_enum(BinaryQueryEncoding, getattr(inner, "query_encoding", None)),  # type: ignore[arg-type]
            turbo_bits=_as_enum(TurboBits, getattr(inner, "bits", None)),  # type: ignore[arg-type]
            inner=inner,
        )
    return None


def _dense_quantization_of(current: Optional[CurrentQuantization]) -> DenseQuantization:
    """The shared domain view of what Qdrant reports; no quantization reads as ``NONE``."""
    if current is None:
        return DenseQuantization(QuantizationType.NONE)
    return DenseQuantization(current.kind, binary_encoding=current.binary_encoding,
                             turbo_bits=current.turbo_bits, memory=current.memory)


def _current_always_ram(quantization_config: object) -> Optional[bool]:
    current = _current_quantization(quantization_config)
    return current.always_ram if current is not None else None


def _quantization_differs(current: Optional[CurrentQuantization], config: CollectionConfig) -> bool:
    """Whether the collection's quantization differs from ``config`` in a setting ``config`` names.

    An encoding the config leaves unset is not compared: unset means "the server
    default", and a collection someone tuned keeps its own.
    """
    if current is None:
        return config.quantization != QuantizationType.NONE
    if current.kind != config.quantization:
        return True
    if config.quantization == QuantizationType.BINARY:
        encoding = current.binary_encoding or BinaryEncoding.ONE_BIT
        query = current.binary_query_encoding or BinaryQueryEncoding.DEFAULT
        if config.binary_encoding is not None and config.binary_encoding != encoding:
            return True
        if config.binary_query_encoding is not None and config.binary_query_encoding != query:
            return True
    if config.quantization == QuantizationType.TURBO:
        bits = current.turbo_bits or TurboBits.BITS4
        if config.turbo_bits is not None and config.turbo_bits != bits:
            return True
    return False


def _requantize(current: CurrentQuantization, *, always_ram: bool, memory: Optional[Memory]) -> object:
    """The collection's own quantization with only its placement changed: type and parameters are kept."""
    inner = current.inner.model_copy(update={"always_ram": always_ram, "memory": memory})  # type: ignore[attr-defined]
    wrapper = {
        QuantizationType.SCALAR: lambda: ScalarQuantization(scalar=inner),
        QuantizationType.PRODUCT: lambda: ProductQuantization(product=inner),
        QuantizationType.BINARY: lambda: BinaryQuantization(binary=inner),
        QuantizationType.TURBO: lambda: TurboQuantization(turbo=inner),
    }[current.kind]
    return wrapper()


def _tier_change(
    structure: object,
    chosen: Optional[MemoryTier],
    *,
    legacy_on_disk: bool,
    on_disk_attr: str = "on_disk",
) -> Optional[tuple[bool, Optional[Memory]]]:
    """``(on_disk, memory)`` to send for one structure, or None when it is already right.

    A chosen tier is applied when the structure's tier differs. Without one the
    structure's own tier is never touched (someone set it, on this collection or
    by hand), and only a structure with no tier is moved to the legacy flag.
    """
    current = _as_enum(MemoryTier, getattr(structure, "memory", None))
    if chosen is not None:
        if current == chosen:
            return None
        return _on_disk(chosen, legacy=legacy_on_disk), _memory(chosen)
    if current is not None:
        return None
    if bool(getattr(structure, on_disk_attr, False)) == legacy_on_disk:
        return None
    return legacy_on_disk, None


class StoragePatch(NamedTuple):
    """One pending storage-layout change and the update_collection kwargs for it."""

    field: str
    kwargs: dict


def _as_text(value: object) -> str:
    return str(getattr(value, "value", value) or "").lower()


def _optimizers_idle(info: object) -> bool:
    """True only when the collection is fully settled.

    Green only. "yellow" means a rebuild is in flight and "red" means the
    collection is unhealthy, but "grey" means optimizations are *pending* — and
    stacking another config change onto queued work is exactly how rebuild waves
    multiply peak disk and memory. Requiring green also serialises concurrent
    replicas: the first patch turns the collection yellow, so the others defer.
    """
    if _as_text(getattr(info, "optimizer_status", None)) != "ok":
        return False
    return _as_text(getattr(info, "status", None)) == "green"


def _named(container: object, name: str) -> Optional[object]:
    """Read one entry from a Qdrant named-vector mapping, tolerating unnamed configs."""
    if isinstance(container, dict):
        return container.get(name)
    return container


def _dense_quantization_config(collection_config: object) -> tuple[object, bool]:
    """The quantization config that applies to the dense vector, and whether it is the vector's own.

    A per-vector config (set by hand, say) overrides the collection's, so that is
    the one to read and to patch.
    """
    params = getattr(collection_config, "params", None)
    dense = _named(getattr(params, "vectors", None), "dense")
    own = getattr(dense, "quantization_config", None) if dense is not None else None
    if _current_quantization(own) is not None:
        return own, True
    return getattr(collection_config, "quantization_config", None), False


def _keeping_unset(config: CollectionConfig, current: Optional[CurrentQuantization]) -> CollectionConfig:
    """``config`` with the encodings it leaves unset taken from the collection, for a change of the same kind: Qdrant
    replaces a quantization config whole, so a field left out goes back to its default instead of staying as tuned."""
    if current is None or current.kind != config.quantization:
        return config
    return replace(
        config,
        binary_encoding=config.binary_encoding or current.binary_encoding,
        binary_query_encoding=config.binary_query_encoding or current.binary_query_encoding,
        turbo_bits=config.turbo_bits or current.turbo_bits,
    )


def _quantization_patch(collection_config: object, config: CollectionConfig) -> Optional[StoragePatch]:
    """The one quantization change still needed, or None.

    The quantization type and encodings change only when the operator chose them
    (``quantization_configured``): the default config would otherwise rebuild a
    tuned collection (binary, say) back to int8. A type change keeps the copy's
    current placement unless a quantized tier is chosen too, so it is one rebuild.
    """
    quantization_config, per_vector = _dense_quantization_config(collection_config)
    current = _current_quantization(quantization_config)
    tier = config.tiers.quantized

    def patch(field: str, quantization: object) -> StoragePatch:
        if per_vector:
            return StoragePatch(field, {"vectors_config": {"dense": VectorParamsDiff(quantization_config=quantization)}})
        return StoragePatch(field, {"quantization_config": quantization})

    if config.quantization_configured and _quantization_differs(current, config):
        if tier is not None:
            placement = {"always_ram": tier == MemoryTier.PINNED, "memory": _memory(tier)}
        elif current is not None:
            placement = {"always_ram": bool(current.always_ram), "memory": _memory(current.memory)}
        else:
            placement = {"always_ram": config.quantization_always_ram, "memory": None}
        quantization = _build_quantization_config(_keeping_unset(config, current), **placement)
        if quantization is None and per_vector and _current_quantization(
            getattr(collection_config, "quantization_config", None)
        ) is not None:
            # No quantization, asked of a collection that has both the vector's own config and a collection-level
            # one: removing only the vector's leaves the collection's in force, and nothing comes back to clear it
            # unless a later index pass runs reconcile. The dense vector is the only quantized one (sparse has none),
            # so both go in the same update: one rebuild, and the layout asked for.
            return StoragePatch("quantization", {
                "vectors_config": {"dense": VectorParamsDiff(quantization_config=Disabled.DISABLED)},
                "quantization_config": Disabled.DISABLED,
            })
        return patch("quantization", quantization if quantization is not None else Disabled.DISABLED)
    if current is None:
        return None
    if tier is not None:
        if current.memory == tier:
            return None
        return patch(
            "quantization.memory", _requantize(current, always_ram=tier == MemoryTier.PINNED, memory=_memory(tier))
        )
    # Legacy migration: only a copy with no tier of its own follows quantization_always_ram.
    if current.memory is None and current.always_ram is not None and current.always_ram != config.quantization_always_ram:
        return patch(
            "quantization.always_ram", _requantize(current, always_ram=config.quantization_always_ram, memory=None)
        )
    return None


def _pending_storage_patches(
    info: object, config: CollectionConfig
) -> List[StoragePatch]:
    """List the storage-layout changes still needed, in the order they must run.

    Ordering is deliberate: bounding optimizer concurrency and segment size comes
    first so every later rebuild costs one small segment of transient disk and
    page cache rather than many large ones, and
    releasing the RAM-pinned quantized copy comes next so the heavier vector
    rewrite has headroom to work in.

    The whole desired state is compared with the whole current one, but only
    what ``config`` chose is enforced: see ``_quantization_patch`` and
    ``_tier_change``. Payload index tiers and placement are not reconciled:
    they apply to the indexes of collections created after they are set.
    """
    collection_config = getattr(info, "config", None)
    params = getattr(collection_config, "params", None)
    tiers = config.tiers
    pending: List[StoragePatch] = []

    optimizer_config = getattr(collection_config, "optimizer_config", None)
    if getattr(optimizer_config, "max_optimization_threads", None) != 1:
        pending.append(
            StoragePatch(
                "optimizers.max_optimization_threads",
                {"optimizers_config": OptimizersConfigDiff(max_optimization_threads=1)},
            )
        )
    segment_cap = _max_segment_size_kb()
    if segment_cap is not None and getattr(optimizer_config, "max_segment_size", None) != segment_cap:
        # Takes effect for the merges that follow; existing larger segments are not split, they stop growing.
        pending.append(
            StoragePatch(
                "optimizers.max_segment_size",
                {"optimizers_config": OptimizersConfigDiff(max_segment_size=segment_cap)},
            )
        )

    quantization = _quantization_patch(collection_config, config)
    if quantization is not None:
        pending.append(quantization)

    dense = _named(getattr(params, "vectors", None), "dense")
    change = _tier_change(dense, tiers.originals, legacy_on_disk=config.on_disk_vectors) if dense is not None else None
    if change is not None:
        pending.append(
            StoragePatch(
                "vectors.dense.memory" if tiers.originals else "vectors.dense.on_disk",
                {"vectors_config": {"dense": VectorParamsDiff(on_disk=change[0], memory=change[1])}},
            )
        )

    sparse = _named(getattr(params, "sparse_vectors", None), "sparse")
    sparse_index = getattr(sparse, "index", None)
    change = _tier_change(sparse_index, tiers.sparse_index, legacy_on_disk=config.on_disk_sparse) if sparse_index is not None else None
    if change is not None:
        pending.append(
            StoragePatch(
                "sparse.index.memory" if tiers.sparse_index else "sparse.index.on_disk",
                {
                    "sparse_vectors_config": {
                        "sparse": SparseVectorParams(
                            index=SparseIndexParams(on_disk=change[0], memory=change[1])
                        )
                    }
                },
            )
        )

    hnsw = getattr(collection_config, "hnsw_config", None)
    change = _tier_change(hnsw, tiers.hnsw, legacy_on_disk=config.on_disk_hnsw) if hnsw is not None else None
    if change is not None:
        pending.append(
            StoragePatch(
                "hnsw.memory" if tiers.hnsw else "hnsw.on_disk",
                {"hnsw_config": HnswConfigDiff(on_disk=change[0], memory=change[1])},
            )
        )

    if tiers.payload is not None:
        current = _as_enum(MemoryTier, getattr(getattr(params, "payload", None), "memory", None))
        if current != tiers.payload:
            pending.append(
                StoragePatch(
                    "payload.memory",
                    {
                        "collection_params": CollectionParamsDiff(
                            on_disk_payload=True, payload=PayloadStorageParams(memory=_memory(tiers.payload))
                        )
                    },
                )
            )

    return pending


def payload_index_params(field_schema: dict) -> object:
    """The Qdrant schema for one payload index; a ``memory`` entry in ``field_schema`` sets its tier."""
    tier = _as_enum(MemoryTier, field_schema.get("memory"))
    kind = field_schema.get("type")
    if kind == "keyword":
        if tier is None:
            # ``on_disk`` without a tier: memory-mapped, as the indexes of a new collection are created (see
            # CollectionRegistry). Absent, the index is created where Qdrant puts it by default (in memory).
            return KeywordIndexParams(type=KeywordIndexType.KEYWORD, on_disk=True if field_schema.get("on_disk") else None)
        return KeywordIndexParams(
            type=KeywordIndexType.KEYWORD, on_disk=_on_disk(tier, legacy=False), memory=_memory(tier)  # type: ignore[arg-type]
        )
    if kind == "integer":
        if tier is None:
            return PayloadSchemaType.INTEGER
        return IntegerIndexParams(
            type=IntegerIndexType.INTEGER, lookup=True, range=True,
            on_disk=_on_disk(tier, legacy=False), memory=_memory(tier),  # type: ignore[arg-type]
        )
    return field_schema


def _sparse_modifier(config: CollectionConfig) -> Optional[Modifier]:
    return Modifier.IDF if config.sparse_idf else None


def _missing_sparse_idf(info: object, config: CollectionConfig) -> bool:
    """True when ``config`` wants IDF on the sparse vector and the collection lacks it."""
    if not (config.enable_sparse and config.sparse_idf):
        return False
    params = getattr(getattr(info, "config", None), "params", None)
    sparse = _named(getattr(params, "sparse_vectors", None), "sparse")
    if sparse is None:
        return False
    return getattr(sparse, "modifier", None) != Modifier.IDF


class PreparedGrpcPoints(list):
    """The protos ``QdrantService.prepare_points`` built, with the points they were built from (for the fallback in
    ``upsert_points``). A list to everything else."""

    def __init__(self, protos: list, source: list[VectorPoint]) -> None:
        super().__init__(protos)
        self.source = source


class QdrantService(IVectorDBService):
    """Fully-async Qdrant provider implementing IVectorDBService."""

    def __init__(
        self,
        config_service: ConfigurationService | QdrantConfig,
    ) -> None:
        self.config_service = config_service
        # The grpc.aio (and httpx) transports inside AsyncQdrantClient are
        # permanently bound to the event loop running when they are first
        # used. This service is shared across loops (the main loop for health
        # checks / API and the indexing consumer's worker-thread loop), so a
        # single client instance would raise "attached to a different loop".
        # Instead we keep one client per event loop, created lazily from the
        # kwargs resolved in connect().
        self._client_kwargs: Optional[dict] = None
        self._clients: Dict[Optional[asyncio.AbstractEventLoop], AsyncQdrantClient] = {}
        self._clients_lock = threading.Lock()
        # Explicitly assigned client (tests / legacy callers); served to every
        # loop as-is when set.
        self._client_override: Optional[AsyncQdrantClient] = None
        # Built here so a TLS misconfiguration fails the start; one context for every client, so a reconnect with the
        # same settings keeps its clients.
        self._tls_options = qdrant_tls_options()
        self._record_index: "QdrantRecordIndex | None" = None
        self._version: Optional[tuple[int, int, int]] = None
        self._version_expires_at = 0.0
        # Until when the release was last read successfully and still trusted: a search's backoff does not move it.
        self._version_fresh_until = 0.0
        self._acorn_off_logged = False
        self._dense_quantization_cache: dict[str, tuple[float, DenseQuantization]] = {}
        self._reconcile_deferred_logged: set[str] = set()

    @property
    def client(self) -> Optional[AsyncQdrantClient]:
        """Return the AsyncQdrantClient bound to the current event loop."""
        if self._client_override is not None:
            return self._client_override
        if self._client_kwargs is None:
            return None
        return self._get_client_for_current_loop()

    @client.setter
    def client(self, value: Optional[AsyncQdrantClient]) -> None:
        self._client_override = value
        self._drop_replication()  # another client may reach another server

    def _swap_clients_for(self, client_kwargs: dict) -> list[AsyncQdrantClient]:
        """The clients built for other connection settings, taken out of use (none when the settings are the same)."""
        if self._client_kwargs == client_kwargs:
            return []
        with self._clients_lock:
            old = list(self._clients.values())
            self._clients.clear()
        return old

    def _get_client_for_current_loop(self) -> AsyncQdrantClient:
        try:
            loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        with self._clients_lock:
            client = self._clients.get(loop)
            if client is None:
                kwargs: dict = dict(self._client_kwargs or {})
                if "grpc_options" in kwargs:
                    # Its own copy: the library writes its user agent into the dict it is given, then warns when the
                    # next client is handed that key, and the settings connect() compares would no longer match.
                    kwargs["grpc_options"] = dict(kwargs["grpc_options"])
                client = _send_resolved_queries_as_is(AsyncQdrantClient(**kwargs))
                self._clients[loop] = client
                if len(self._clients) > 1:
                    logger.info(
                        "Created additional Qdrant client for event loop %r "
                        "(%d clients total)",
                        loop,
                        len(self._clients),
                    )
            return client

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        config: ConfigurationService | QdrantConfig,
    ) -> "QdrantService":
        service = cls(config)
        await service.connect()
        return service

    # Keep legacy names for backward compatibility with VectorDBFactory
    @classmethod
    async def create_sync(cls, config: ConfigurationService | QdrantConfig) -> "QdrantService":
        return await cls.create(config)

    @classmethod
    async def create_async(cls, config: ConfigurationService | QdrantConfig) -> "QdrantService":
        return await cls.create(config)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        try:
            if isinstance(self.config_service, QdrantConfig):
                raw = self.config_service.qdrant_config
            else:
                raw = await self.config_service.get_config(
                    config_node_constants.QDRANT.value
                )

            if not raw:
                raise ValueError("Qdrant configuration not found")

            cfg = QdrantConfig.from_dict(raw)
            self._drop_replication()  # a new connection may reach another server, whose collections are laid out as it says

            client_kwargs: dict = dict(
                host=cfg.host,
                port=cfg.port,
                grpc_port=cfg.grpc_port,
                # api_key may be empty string — only pass it when truthy
                api_key=cfg.api_key or None,
                prefer_grpc=cfg.prefer_grpc,
                https=cfg.https,
                timeout=cfg.timeout,
            )
            if cfg.prefer_grpc:
                client_kwargs["grpc_options"] = {
                    "grpc.max_send_message_length": 64 * 1024 * 1024,
                    "grpc.max_receive_message_length": 64 * 1024 * 1024,
                    "grpc.keepalive_time_ms": 30000,
                    "grpc.keepalive_timeout_ms": 10000,
                    "grpc.http2.max_pings_without_data": 0,
                    "grpc.keepalive_permit_without_calls": 1,
                }
            if self._tls_options:
                tls = dict(self._tls_options)
                client_kwargs["grpc_options"] = {**client_kwargs.get("grpc_options", {}), **tls.pop("grpc_options")}
                client_kwargs.update(tls)

            stale = self._swap_clients_for(client_kwargs)
            self._client_kwargs = client_kwargs
            # A new client may reach another server (or the same one upgraded): its release is read again.
            self._version, self._version_expires_at, self._version_fresh_until = None, 0.0, 0.0
            # Eagerly create the client for the current loop so connect()
            # fails fast on bad kwargs; clients for other loops are created
            # lazily on first use.
            self._get_client_for_current_loop()
            for old in stale:  # built for the settings this call replaced; their transport must not be sized for the new ones
                try:
                    await old.close()
                except Exception as e:
                    log_failure(logger, "qdrant.replaced_client_close_failed", e, level=logging.WARNING, include_error_text=False)
            # Read here so a server that will not get ACORN is said once at startup, not found on the first search.
            # Bounded by the read's own timeout; a failed read is logged as "off" and does not fail the connect.
            await self._acorn_on()
            logger.info(
                f"Connected to Qdrant at {cfg.host}:{cfg.port} "
                f"(grpc={cfg.prefer_grpc}, https={client_kwargs['https']})"
            )
        except Exception as e:
            self._client_kwargs = None
            logger.error(f"Failed to connect to Qdrant: {error_text(e)}")
            raise

    async def disconnect(self) -> None:
        self._drop_replication()
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
        if self._client_override is not None:
            clients.append(self._client_override)
            self._client_override = None
        self._client_kwargs = None

        if not clients:
            return
        for client in clients:
            try:
                # Clients bound to other (possibly already-stopped) event
                # loops cannot be closed from here; log and move on.
                await client.close()
            except Exception as e:
                logger.warning(f"Error during Qdrant disconnect: {error_text(e)}")
        logger.info("Disconnected from Qdrant")

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------

    def get_service_name(self) -> str:
        return "qdrant"

    def get_service(self) -> "QdrantService":
        return self

    def get_service_client(self) -> AsyncQdrantClient:
        return self.client  # type: ignore

    # ------------------------------------------------------------------
    # Capabilities and health
    # ------------------------------------------------------------------

    def exact_search_max_points(self) -> int:
        return EXACT_SEARCH_MAX_POINTS

    def get_capabilities(self) -> VectorDBCapabilities:
        return _QDRANT_CAPABILITIES

    def record_index(self) -> "QdrantRecordIndex":
        from app.services.vector_db.qdrant.record_index import QdrantRecordIndex

        if self._record_index is None:
            self._record_index = QdrantRecordIndex(self)
        return self._record_index

    def transient_search_error(self, error: BaseException) -> SearchFailureKind | None:
        return classify_qdrant_search_error(error)

    async def server_version(self) -> str | None:
        """The version the server reports, or None when it cannot be read.

        Best effort: a server that answers requests but not this one is still
        usable, so a failure here never makes the store unhealthy.
        """
        client = self.client
        if client is None:
            return None
        try:
            version = (await client.info()).version
        except Exception as e:
            # Only the type: the client's error text can carry the host and port.
            logger.debug("Qdrant server version unavailable (%s)", type(e).__name__)
            return None
        return str(version) if version else None

    async def health_check(self) -> VectorDBHealth:
        start = time.monotonic()
        if self.client is None:
            return VectorDBHealth(
                status=HealthStatus.UNHEALTHY,
                message="Client not connected",
            )
        try:
            info = await self.client.get_collections()
            latency_ms = (time.monotonic() - start) * 1000
            return VectorDBHealth(
                status=HealthStatus.HEALTHY,
                latency_ms=round(latency_ms, 2),
                server_version=await self.server_version(),
                message=f"{len(info.collections)} collection(s) visible",
            )
        except Exception as e:
            latency_ms = (time.monotonic() - start) * 1000
            return VectorDBHealth(
                status=HealthStatus.UNHEALTHY,
                latency_ms=round(latency_ms, 2),
                message=str(e),
            )

    async def _rest_get(self, url: str, **kwargs: object) -> dict:
        # Raw JSON rather than the client's typed models: those are generated
        # for one server version, and the telemetry model of the pinned client
        # already fails to parse a newer server's response.
        response = await self.client.http.client.request(  # type: ignore[union-attr]
            type_=dict, method="GET", url=url, **kwargs
        )
        return (response or {}).get("result") or {}

    # --- layout autotuning (app/services/vector_db/layout_autotune/port.py) ---

    async def layout_snapshot(self, collection_name: str) -> Optional[LayoutSnapshot]:
        return await layout_tuning.layout_snapshot(self, collection_name)

    async def layout_rebuild_running(self, collection_name: str) -> Optional[bool]:
        return await layout_tuning.layout_rebuild_running(self, collection_name)

    async def set_payload_index_tier(
        self, collection_name: str, fields: Mapping[str, dict], tier: MemoryTier
    ) -> None:
        await layout_tuning.set_payload_index_tier(self, collection_name, fields, tier)

    async def set_dense_quantization(
        self, collection_name: str, quantization: DenseQuantization, hnsw_memory: Optional[MemoryTier]
    ) -> None:
        await layout_tuning.set_dense_quantization(self, collection_name, quantization, hnsw_memory)

    async def memory_report(self) -> VectorDBMemoryReport | None:
        self._assert_connected()
        listing = await self.client.get_collections()  # type: ignore[union-attr]
        names = [c.name for c in listing.collections]
        gate = asyncio.Semaphore(_MEMORY_REPORT_CONCURRENCY)

        async def _info(name: str) -> dict:
            async with gate:
                return await self._rest_get(f"/collections/{quote(name, safe='')}")

        infos = dict(zip(names, await asyncio.gather(*(_info(n) for n in names))))

        host_ram_bytes = None
        resident_bytes = None
        cores = None
        stored: dict[str, int] = {}
        try:
            # Level 3 adds each collection's shard counts: vectors stored per name, deleted-not-vacuumed included.
            telemetry = await self._rest_get("/telemetry", params={"details_level": 3})
            system = (telemetry.get("app") or {}).get("system") or {}
            ram_kib = system.get("ram_size")
            host_ram_bytes = int(ram_kib) * 1024 if ram_kib else None
            resident = (telemetry.get("memory") or {}).get("resident_bytes")
            resident_bytes = int(resident) if resident else None
            cores = int(system["cores"]) if system.get("cores") else None
            stored = _stored_dense_vectors(telemetry, infos)
        except Exception as e:
            logger.debug("Qdrant telemetry unavailable for the memory report: %s", error_text(e))

        nodes = 1
        try:
            cluster = await self._rest_get("/cluster")
            nodes = max(len(cluster.get("peers") or {}), 1)
        except Exception as e:
            logger.debug("Qdrant cluster status unavailable for the memory report: %s", error_text(e))

        raw_limit = os.getenv(QDRANT_MEMORY_LIMIT_ENV)
        configured = parse_memory_size(raw_limit)
        if raw_limit and configured is None:
            logger.warning(
                "%s=%r is not a memory size (for example 6G or 8Gi); ignoring it",
                QDRANT_MEMORY_LIMIT_ENV,
                raw_limit,
            )
        version = await self._server_version()
        return assess_memory(
            infos,
            configured_limit_bytes=configured,
            host_ram_bytes=host_ram_bytes,
            nodes=nodes,
            reported_is_container_limit=version is not None and version >= _CONTAINER_AWARE_RAM_SIZE,
            process_resident_bytes=resident_bytes,
            cores=cores,
            stored_vectors=stored,
        )

    # ------------------------------------------------------------------
    # Collection management
    # ------------------------------------------------------------------

    async def create_collection(
        self,
        collection_name: str = "records",
        config: Optional[CollectionConfig] = None,
    ) -> None:
        self._assert_connected()
        if config is None:
            config = CollectionConfig()

        qdrant_distance = _DISTANCE_MAP.get(config.distance_metric, Distance.COSINE)

        # Resolve target dimensionality (MRL dimension reduction or full size)
        effective_dim = config.embedding_size
        if config.mrl is not None and config.mrl.dimensions is not None:
            effective_dim = config.mrl.dimensions

        await self._require_server_for(config, collection_name)
        config = _with_store_default(config, await self._server_version(for_layout=True))
        tiers = config.tiers
        vectors_config = {
            "dense": VectorParams(
                size=effective_dim,
                distance=qdrant_distance,
                on_disk=_on_disk(tiers.originals, legacy=config.on_disk_vectors),
                memory=_memory(tiers.originals),
                datatype=(
                    Datatype.FLOAT16
                    if env_choice(QDRANT_DENSE_DATATYPE_ENV, "float16", ("float16", "float32")) == "float16"
                    else None
                ),
            )
        }
        sparse_vectors_config = (
            {
                "sparse": SparseVectorParams(
                    index=SparseIndexParams(
                        on_disk=_on_disk(tiers.sparse_index, legacy=config.on_disk_sparse),
                        memory=_memory(tiers.sparse_index),
                    ),
                    modifier=_sparse_modifier(config),
                )
            }
            if config.enable_sparse
            else None
        )
        # One optimization job per shard at a time: unlimited jobs on a big first load saturate the disk and stall
        # every write. Segments capped so a merge's reads fit the page cache (QDRANT_MAX_SEGMENT_SIZE_KB). Reconcile
        # moves older collections to the same values (_pending_storage_patches).
        optimizers_config = OptimizersConfigDiff(
            default_segment_number=8, max_optimization_threads=1, max_segment_size=_max_segment_size_kb()
        )

        hnsw_kwargs: dict = {
            "on_disk": _on_disk(tiers.hnsw, legacy=config.on_disk_hnsw),
            "memory": _memory(tiers.hnsw),
            "ef_construct": int(env_number(QDRANT_HNSW_EF_CONSTRUCT_ENV, DEFAULT_HNSW_EF_CONSTRUCT, 4, MAX_HNSW_EF_CONSTRUCT, int)),
        }
        if config.hnsw is not None:
            if config.hnsw.m is not None:
                hnsw_kwargs["m"] = config.hnsw.m
            if config.hnsw.ef_construct is not None:
                hnsw_kwargs["ef_construct"] = config.hnsw.ef_construct
            if config.hnsw.full_scan_threshold is not None:
                hnsw_kwargs["full_scan_threshold"] = config.hnsw.full_scan_threshold
        hnsw_config = HnswConfigDiff(**hnsw_kwargs)

        quantization_config = _build_quantization_config(config)

        create_kwargs: dict = dict(
            collection_name=collection_name,
            vectors_config=vectors_config,
            sparse_vectors_config=sparse_vectors_config,
            optimizers_config=optimizers_config,
            hnsw_config=hnsw_config,
            wal_config=WalConfigDiff(wal_capacity_mb=_wal_capacity_mb(config)),
        )
        if quantization_config is not None:
            create_kwargs["quantization_config"] = quantization_config
        if tiers.payload is not None:
            # Payload is never pinned (Qdrant refuses it), so the legacy flag is always on disk.
            create_kwargs["on_disk_payload"] = True
            create_kwargs["payload"] = PayloadStorageParams(memory=_memory(tiers.payload))

        await self.client.create_collection(**create_kwargs)  # type: ignore
        self._forget_dense_quantization(collection_name)
        self._forget_replication(collection_name)
        logger.info(f"Created Qdrant collection '{collection_name}'")

    async def reconcile_storage_layout(
        self,
        collection_name: str = "records",
        config: Optional[CollectionConfig] = None,
    ) -> Optional[str]:
        """Apply at most one pending storage-layout change to an existing collection.

        Every change makes Qdrant rewrite segments in the background, so only one is
        issued per call and the next is left until the optimizer reports idle again.
        The collection's own config is the progress marker, which keeps this
        idempotent and a no-op once the layout matches.
        """
        self._assert_connected()
        if config is None:
            config = CollectionConfig()

        await self._require_server_for(config, collection_name)
        info = await self.client.get_collection(collection_name)  # type: ignore
        pending = _pending_storage_patches(info, config)
        if not pending:
            self._reconcile_deferred_logged.discard(collection_name)
            return None

        if not _optimizers_idle(info):
            # Once per collection per process: under steady indexing this defers on every call.
            if collection_name not in self._reconcile_deferred_logged:
                self._reconcile_deferred_logged.add(collection_name)
                log_event(
                    logger,
                    "vector_db.storage_reconcile.deferred",
                    collection=collection_name,
                    pending=",".join(p.field for p in pending),
                )
            return None

        pending_patch = pending[0]
        await self.client.update_collection(  # type: ignore
            collection_name=collection_name, **pending_patch.kwargs
        )
        self._forget_dense_quantization(collection_name)
        log_event(
            logger,
            "vector_db.storage_reconcile.applied",
            collection=collection_name,
            field=pending_patch.field,
            remaining=len(pending) - 1,
        )
        return pending_patch.field

    async def _server_version(
        self, *, for_layout: bool = False, if_unknown: bool = False
    ) -> Optional[tuple[int, int, int]]:
        """The server's release, read again after ``_SERVER_VERSION_TTL_SECONDS``: Qdrant is upgraded in place under a
        running service (the stepped upgrade restarts only Qdrant), and a release read before it would keep refusing
        what the new one supports. A failed read keeps the last known release rather than forgetting it; so does one
        that takes longer than ``_SERVER_VERSION_READ_TIMEOUT_SECONDS`` or is cancelled by the caller's deadline.

        ``for_layout``: the answer picks or allows a storage layout the collection keeps, so a release that is unknown,
        or no longer fresh from a successful read, is asked for now, past the searches' backoff and without their short
        bound (only the client's own timeout): a server upgraded or recovered meanwhile would otherwise get int8 for good,
        or a refusal of a layout it can build.

        ``if_unknown``: the caller cannot go on without a release, so one that was never read is asked for past the
        backoff (still within the short bound); a known one is served from the cache as usual."""
        ask_now = for_layout and (
            getattr(self, "_version", None) is None
            or time.monotonic() >= getattr(self, "_version_fresh_until", 0.0)
        )
        unknown = if_unknown and getattr(self, "_version", None) is None
        if ask_now or unknown or time.monotonic() >= getattr(self, "_version_expires_at", 0.0):
            try:
                read = self.client.info()  # type: ignore[union-attr]
                info = await (read if ask_now else asyncio.wait_for(read, timeout=_SERVER_VERSION_READ_TIMEOUT_SECONDS))
            except asyncio.CancelledError:
                # Without this the next search would wait on the same stalled read instead of searching without it.
                self._version_expires_at = time.monotonic() + _SERVER_VERSION_RETRY_SECONDS
                raise
            except Exception as e:
                logger.debug("Qdrant version unavailable: %s", type(e).__name__)
                self._version_expires_at = time.monotonic() + _SERVER_VERSION_RETRY_SECONDS
                return getattr(self, "_version", None)
            self._version = _parse_version(getattr(info, "version", None))
            self._version_expires_at = time.monotonic() + (
                _SERVER_VERSION_TTL_SECONDS if self._version is not None else _SERVER_VERSION_RETRY_SECONDS
            )
            self._version_fresh_until = self._version_expires_at if self._version is not None else 0.0
        return self._version

    async def _acorn_on(self) -> bool:
        """Whether the dense leg carries ACORN: only on a server known to be ``ACORN_MIN_SERVER`` or later, as an
        older one does not know the field. Served from ``_server_version``'s cache, so a search does not read it."""
        version = await self._server_version()
        on = version is not None and version >= ACORN_MIN_SERVER
        said_off = getattr(self, "_acorn_off_logged", False)
        if not on and not said_off:
            self._acorn_off_logged = True
            log_event(
                logger,
                "vector_db.qdrant.acorn_off",
                level=logging.WARNING,
                server_version=".".join(map(str, version)) if version else "unknown",
                min_server_version=".".join(map(str, ACORN_MIN_SERVER)),
            )
        elif on and said_off:
            # An "off" line was written (often a server not up yet at connect): say that searches now get ACORN.
            self._acorn_off_logged = False
            log_event(logger, "vector_db.qdrant.acorn_on", server_version=".".join(map(str, version)))
        return on

    async def _require_server_for(self, config: CollectionConfig, collection_name: str) -> None:
        """Refuse a layout this server would silently build as something else.

        A layout that needs a minimum release is not sent while the release cannot be read either: a reachable server
        whose version read failed may be one that ignores the settings and builds another layout. That refusal is
        retryable (``ServerVersionUnknown``); a release known to be too old is not (``UnsupportedStorageLayout``).
        """
        required = _required_server(config)
        if required is None:
            return
        version = await self._server_version(for_layout=True)
        if version is None:
            raise ServerVersionUnknown(
                f"Qdrant's release could not be read, so {required[1]} for '{collection_name}' (which needs Qdrant "
                f"{'.'.join(map(str, required[0]))} or later) is not sent; it is tried again"
            )
        if version < required[0]:
            raise UnsupportedStorageLayout(
                f"Qdrant {'.'.join(map(str, version))} cannot build {required[1]} for "
                f"'{collection_name}'; it needs Qdrant {'.'.join(map(str, required[0]))} or later"
            )

    def _quantization_cache(self) -> dict[str, tuple[float, DenseQuantization]]:
        # setdefault: some tests build the service with __new__, skipping __init__.
        return self.__dict__.setdefault("_dense_quantization_cache", {})

    def _collection_sizes(self) -> dict[str, tuple[int, int, frozenset[str]]]:
        """``(segments per shard, points, indexed fields)`` of a collection when its quantization was last read, by collection."""
        return self.__dict__.setdefault("_collection_size_cache", {})

    def _forget_dense_quantization(self, collection_name: str) -> None:
        self._quantization_cache().pop(collection_name, None)
        self._collection_sizes().pop(collection_name, None)

    def _replication_cache(self) -> dict[str, tuple[float, int]]:
        return self.__dict__.setdefault("_replication_factors", {})

    def _replication_lock(self) -> threading.Lock:
        return self.__dict__.setdefault("_replication_lock_", threading.Lock())

    def _drop_replication(self) -> None:
        """Forget every known factor. The cache is replaced, never edited, so a read already under way keeps the old one and cannot refill this."""
        with self._replication_lock():
            self.__dict__["_replication_factors"] = {}

    def _forget_replication(self, collection_name: str) -> None:
        with self._replication_lock():  # the copy and the swap are one step: a concurrent drop is not overwritten
            self.__dict__["_replication_factors"] = {k: v for k, v in self._replication_cache().items() if k != collection_name}

    async def _replication_factor(self, collection_name: str, client: AsyncQdrantClient | None = None) -> int:
        """The collection's replication factor, kept for ``_REPLICATION_CACHE_SECONDS`` or until it is created or deleted through
        this service (another process may change it, hence the expiry).

        A failed read raises and is not cached, so a caller that needs the answer never reads as if there were one replica.
        An answer read while the cache was dropped or the collection forgotten (a recreate, a new client) may describe the
        old collection, so it is read again; if that keeps happening the read fails rather than guess.

        ``client`` is the client the caller will send its request through: the factor is read through it, so the two agree.
        If it is no longer the service's client when the answer arrives, the answer is right for that request and is not cached.
        """
        for _ in range(_REPLICATION_READ_ATTEMPTS):
            cache = self._replication_cache()
            known = cache.get(collection_name)
            if known is not None and time.monotonic() < known[0]:
                return known[1]
            if client is None:
                raw = await self.get_collection(collection_name)
            else:
                raw = await client.get_collection(collection_name)
            factor = max(int(getattr(raw.config.params, "replication_factor", None) or 1), 1)  # type: ignore[attr-defined]
            with self._replication_lock():
                if client is not None and client is not self.client:
                    return factor
                if self._replication_cache() is cache:
                    cache[collection_name] = (time.monotonic() + _REPLICATION_CACHE_SECONDS, factor)
                    return factor
        raise RuntimeError("the replication factor changed under the read; retry")

    async def _read_options(self, collection_name: str, client: AsyncQdrantClient | None = None) -> dict:
        """``consistency=ALL`` for an id read inside ``strong_reads()`` on a replicated collection; nothing otherwise, so a
        read outside the block sends today's request byte for byte."""
        if strong_reads_active() and await self._replication_factor(collection_name, client) > 1:
            return {"consistency": ReadConsistencyType.ALL}
        return {}

    def _grpc_wire(self) -> bool:
        """Whether upserts go over gRPC (the client's ``prefer_grpc``), which is when a write's protos are built up front."""
        # An assigned client is the one that sends, so it decides (a stand-in that does not say, as a mock, defers to the configuration).
        stated = getattr(getattr(self._client_override, "_client", None), "_prefer_grpc", None)  # the client's transport object holds it
        if isinstance(stated, bool):
            return stated
        if self._client_kwargs is not None:
            return bool(self._client_kwargs.get("prefer_grpc"))
        return bool(getattr(self._client_override, "_prefer_grpc", False))

    def wire_costs(self) -> WireCosts:
        if self._grpc_wire():
            # packed float32; sparse varint index <= 5 B + float 4 B; a Struct string costs <= 1.2x its JSON; a number up to 8 B
            # more than its JSON, covered by per_point for up to 16 numeric scalars (the builders put no numeric array in a payload)
            # Built protos (``prepare_points``) hold more than their wire bytes: measured with a resident-size probe on a 500-point flush,
            # 3.3 / 6.6 / 8.6 / 14.3 / 25.3 KB per point at 128 / 384 / 768 / 1,536 / 3,072 dims for a ~500 B payload; the bound
            # 2 KiB + 8 B per dim + 3 x (payload + text) is above all five.
            return WireCosts(
                per_point=192, dense_per_dim=4, sparse_per_nnz=9, payload_factor=1.25, per_key=0, text_escaped=False, per_flush=0,
                built_per_point=2048, built_per_dim=8.0, built_payload_factor=3.0,
            )
        # a float's repr is <= 24 characters + ","; sparse index <= 10 digits + value <= 24 + two separators
        return WireCosts(per_point=96, dense_per_dim=25, sparse_per_nnz=36, payload_factor=1.0, per_key=0, text_escaped=True, per_flush=0)

    async def prepare_points(self, points: list[VectorPoint]) -> list:
        """Over gRPC, the protos ``upsert_points`` sends, built on the ``vector-wire`` executor (a flush of 500 x 3,072 dims
        takes about 40 ms of pure CPU, too long for the event loop and wrong inside the governed call). REST sends today's
        ``Batch`` es, which cost less than a millisecond to build, so the points are returned as they are."""
        if not self._grpc_wire() or not points:
            return points
        source = list(points)
        loop = asyncio.get_running_loop()
        job = loop.run_in_executor(
            vector_wire_executor(), contextvars.copy_context().run, QdrantUtils.vector_points_to_grpc, source
        )
        # The thread cannot be stopped and keeps building: on a cancellation it is waited for, so the wire bytes the caller holds
        # over this call stay held until the memory is gone.
        built = await settle_through_cancellation(job)
        return PreparedGrpcPoints(built, source)

    async def _dense_quantization(self, collection_name: str) -> Optional[DenseQuantization]:
        """The collection's quantization as search tunes for it, cached for ``_QUANTIZATION_CACHE_SECONDS``.

        Another process may change it (a reconcile, an operator), hence the expiry.
        A failed read searches with the scalar defaults: the search itself reaches
        the same server and reports an outage on its own.
        """
        now = time.monotonic()
        cached = self._quantization_cache().get(collection_name)
        if cached is not None and now - cached[0] < _QUANTIZATION_CACHE_SECONDS:
            return cached[1]
        try:
            info = await self.client.get_collection(collection_name)  # type: ignore[union-attr]
        except Exception as e:
            logger.debug("Qdrant collection quantization unavailable for search tuning: %s", type(e).__name__)
            self._forget_dense_quantization(collection_name)  # the expired profile may be another one by now
            return None
        current = _current_quantization(_dense_quantization_config(getattr(info, "config", None))[0])
        profile = _dense_quantization_of(current)
        self._quantization_cache()[collection_name] = (now, profile)
        segments, points = getattr(info, "segments_count", None), getattr(info, "points_count", None)
        shards = getattr(getattr(getattr(info, "config", None), "params", None), "shard_number", None)
        if isinstance(segments, int) and isinstance(points, int):
            # Qdrant counts the segments of all shards, and re-scores a pool in each shard.
            per_shard = segments // (shards if isinstance(shards, int) and shards > 0 else 1)
            schema = getattr(info, "payload_schema", None)
            indexed = frozenset(schema) if isinstance(schema, Mapping) else frozenset()
            self._collection_sizes()[collection_name] = (per_shard, points, indexed)
        return profile

    async def reconcile_lexical_scoring(
        self,
        collection_name: str = "records",
        config: Optional[CollectionConfig] = None,
    ) -> Optional[str]:
        """Switch an existing collection's sparse vector to server-side IDF.

        Qdrant computes IDF from the inverted index at query time, so this is a
        config change only: no segment is rewritten and no point re-embedded,
        which is why it runs unconditionally rather than behind the opt-in
        storage reconcile.
        """
        self._assert_connected()
        if config is None:
            config = CollectionConfig()

        info = await self.client.get_collection(collection_name)  # type: ignore
        if not _missing_sparse_idf(info, config):
            return None

        await self.client.update_collection(  # type: ignore
            collection_name=collection_name,
            sparse_vectors_config={
                "sparse": SparseVectorParams(modifier=_sparse_modifier(config))
            },
        )
        logger.info(f"Enabled IDF scoring on sparse vectors of '{collection_name}'")
        return "sparse.modifier"

    async def get_collections(self) -> object:
        self._assert_connected()
        return await self.client.get_collections()  # type: ignore

    async def get_collection(self, collection_name: str) -> object:
        self._assert_connected()
        return await self.client.get_collection(collection_name)  # type: ignore

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        """Return normalised collection metadata.

        Only swallows NotFoundError (collection doesn't exist yet).
        Connectivity / auth errors are re-raised so callers can distinguish
        "not created yet" (safe to create) from "cluster unreachable" (unsafe).
        """
        try:
            raw = await self.get_collection(collection_name)
            vectors = raw.config.params.vectors  # type: ignore
            dense_dim: Optional[int] = None
            if isinstance(vectors, dict):
                dense_params = vectors.get("dense")
                if dense_params is not None:
                    dense_dim = getattr(dense_params, "size", None)
            points_count: int = getattr(raw, "points_count", 0) or 0
            return VectorCollectionInfo(
                name=collection_name,
                exists=True,
                dense_dimension=dense_dim,
                points_count=points_count,
            )
        except Exception as exc:
            # Treat only "not found" as a normal "doesn't exist" response.
            # Any other exception (timeout, auth, connection refused) propagates
            # so the caller can't accidentally recreate a live collection.
            if _is_not_found_error(exc):
                return VectorCollectionInfo(name=collection_name, exists=False)
            raise

    async def collection_exists(self, collection_name: str) -> bool:
        """Return True if the collection exists; False on 404.

        Re-raises on connectivity/auth errors (not a 404).
        """
        try:
            await self.get_collection(collection_name)
            return True
        except Exception as exc:
            if _is_not_found_error(exc):
                return False
            raise

    async def delete_collection(self, collection_name: str) -> None:
        self._assert_connected()
        await self.client.delete_collection(collection_name)  # type: ignore
        self._forget_dense_quantization(collection_name)
        self._forget_replication(collection_name)
        logger.info(f"Deleted Qdrant collection '{collection_name}'")

    async def create_index(
        self,
        collection_name: str,
        field_name: str,
        field_schema: dict,
    ) -> None:
        self._assert_connected()
        schema = payload_index_params(field_schema)
        try:
            await self.client.create_payload_index(collection_name, field_name, schema)  # type: ignore
        except Exception as e:
            err = str(e).lower()
            if "already exists" in err or "already exist" in err or "conflict" in err:
                return
            raise

    async def existing_payload_indexes(
        self, collection_name: str, fields: Mapping[str, dict]
    ) -> frozenset[str] | None:
        """From the collection's ``payload_schema``. A field indexed with another type is not counted, so the
        caller still asks for the type it filters with. A missing collection indexes nothing."""
        self._assert_connected()
        try:
            raw = await self.client.get_collection(collection_name)  # type: ignore
        except Exception as exc:
            if _is_not_found_error(exc):
                return frozenset()
            raise
        schema = getattr(raw, "payload_schema", None) or {}
        present: set[str] = set()
        for field_name, wanted in fields.items():
            info = schema.get(field_name)
            if info is None:
                continue
            data_type = info.get("data_type") if isinstance(info, Mapping) else getattr(info, "data_type", None)
            actual = getattr(data_type, "value", data_type)
            if actual is not None and str(actual).lower() == str(wanted.get("type", "")).lower():
                present.add(field_name)
        return frozenset(present)

    # ------------------------------------------------------------------
    # Filter construction
    # ------------------------------------------------------------------

    async def filter_collection(
        self,
        filter_mode: Union[str, FilterMode] = FilterMode.MUST,
        must: Optional[Dict[str, FilterValue]] = None,
        should: Optional[Dict[str, FilterValue]] = None,
        must_not: Optional[Dict[str, FilterValue]] = None,
        min_should_match: Optional[int] = None,
        max_values: Optional[Dict[str, int]] = None,
        ranges: Mapping[str, tuple[int | None, int | None]] | None = None,
        **kwargs: FilterValue,
    ) -> FilterExpression:
        from app.services.vector_db.filters import build_filter_expression

        return build_filter_expression(
            filter_mode,
            must=must,
            should=should,
            must_not=must_not,
            min_should_match=min_should_match,
            max_values=max_values, ranges=ranges,
            extra_kwargs=kwargs or None,
            build_conditions=QdrantUtils.build_conditions_generic,
        )

    # ------------------------------------------------------------------
    # Data operations — all async
    # ------------------------------------------------------------------

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: Optional[str] = None,
        with_payload: Optional[List[str]] = None,
    ) -> ScrollResult:
        self._assert_connected()
        qdrant_filter = QdrantUtils.filter_expression_to_qdrant(scroll_filter)
        raw_points, next_offset = await self.client.scroll(  # type: ignore
            collection_name=collection_name,
            scroll_filter=qdrant_filter,
            limit=limit,
            with_payload=list(with_payload) if with_payload else True,
            offset=offset,
        )
        points = [
            VectorPoint(
                id=str(p.id),
                payload=p.payload or {},
            )
            for p in raw_points
        ]
        return ScrollResult(
            points=points,
            next_offset=str(next_offset) if next_offset is not None else None,
        )

    async def scroll_with_vectors(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: Optional[str] = None,
    ) -> ScrollResult:
        self._assert_connected()
        raw_points, next_offset = await self.client.scroll(  # type: ignore
            collection_name=collection_name,
            scroll_filter=QdrantUtils.filter_expression_to_qdrant(scroll_filter),
            limit=limit,
            with_payload=True,
            with_vectors=True,
            offset=offset,
        )
        points: list[VectorPoint] = []
        for p in raw_points:
            vectors = p.vector if isinstance(p.vector, dict) else {"dense": p.vector}
            sparse = vectors.get("sparse")
            points.append(
                VectorPoint(
                    id=str(p.id),
                    dense_vector=list(vectors["dense"]) if vectors.get("dense") is not None else None,
                    sparse_vector=(
                        SparseVector(indices=list(sparse.indices), values=list(sparse.values))
                        if sparse is not None else None
                    ),
                    payload=p.payload or {},
                )
            )
        return ScrollResult(points=points, next_offset=str(next_offset) if next_offset is not None else None)

    async def count_points(self, collection_name: str, count_filter: FilterExpression) -> int:
        self._assert_connected()
        result = await self.client.count(  # type: ignore
            collection_name=collection_name, count_filter=QdrantUtils.filter_expression_to_qdrant(count_filter), exact=True,
        )
        return int(result.count)

    async def estimate_points(self, collection_name: str, count_filter: FilterExpression) -> int:
        """From the payload indexes, in about a millisecond; an exact count visits every point that matches.

        Counted exactly when a field of the filter has no index: Qdrant then guesses from the size of the whole collection,
        and in a shared one another organisation's points would move the answer.
        """
        self._assert_connected()
        info = await self.client.get_collection(collection_name)  # type: ignore[union-attr]
        indexed = set(getattr(info, "payload_schema", None) or ())
        clauses = (count_filter.must, count_filter.should, count_filter.must_not)
        if not {condition.key for clause in clauses for condition in clause or ()} <= indexed:
            return await self.count_points(collection_name, count_filter)
        result = await self.client.count(  # type: ignore
            collection_name=collection_name, count_filter=QdrantUtils.filter_expression_to_qdrant(count_filter), exact=False,
        )
        return int(result.count)

    async def retrieve_points(
        self,
        collection_name: str,
        ids: List[str],
    ) -> List[VectorPoint]:
        self._assert_connected()
        if not ids:
            return []
        client = self.client  # the one that sends, and the one the replication factor is read through
        options = await self._read_options(collection_name, client)
        raw_points = await client.retrieve(  # type: ignore
            collection_name=collection_name,
            ids=list(ids),
            with_payload=True,
            with_vectors=False,
            **options,
        )
        return [VectorPoint(id=str(p.id), payload=p.payload or {}) for p in raw_points]

    async def existing_point_ids(self, collection_name: str, ids: list[str]) -> set[str]:
        self._assert_connected()
        if not ids:
            return set()
        client = self.client  # the one that sends, and the one the replication factor is read through
        options = await self._read_options(collection_name, client)
        raw_points = await client.retrieve(  # type: ignore
            collection_name=collection_name,
            ids=list(ids),
            with_payload=False,
            with_vectors=False,
            **options,
        )
        return {str(p.id) for p in raw_points}

    async def query_nearest_points(
        self,
        collection_name: str,
        requests: List[HybridSearchRequest],
    ) -> List[List[SearchResult]]:
        self._assert_connected()
        dense = any(req.dense_query is not None for req in requests)
        quantization = await self._dense_quantization(collection_name) if dense else None
        acorn = await self._acorn_on() if dense else False
        scoped_idf = False
        if any(req.sparse_query is not None and (req.filter is not None or req.scope_filter is not None) for req in requests):
            version = await self._server_version(if_unknown=True)
            if version is None:
                # Running the filtered sparse leg now would count term rarity over the whole collection, letting points
                # outside the filter move the scores; refuse and retry rather than score over records the search cannot read.
                raise ServerVersionUnknown(
                    "Qdrant's release could not be read, so a filtered sparse search cannot be scored over only the "
                    "records it may read; it is tried again"
                )
            scoped_idf = version >= SCOPED_IDF_MIN_SERVER

        def build(*, scoped: bool) -> tuple[list[list[Any]], list[Any]]:
            built = [
                QdrantUtils.search_request_to_qdrant(req, quantization, acorn=acorn, scoped_idf=scoped)
                for req in requests
            ]
            return built, [leg for request_legs in built for leg in request_legs]

        # One round trip for every leg of every request, fused here, then one for the payloads.
        legs, flat = build(scoped=scoped_idf)
        try:
            raw_results = await self._query_legs(collection_name, flat) if flat else []
        except Exception as error:
            if not (scoped_idf and lacks_idf_modifier(error)):
                raise
            # A collection from an older release that ``reconcile_lexical_scoring`` has not switched yet: it counts no term
            # rarity at all, so there is none to scope.
            legs, flat = build(scoped=False)
            raw_results = await self._query_legs(collection_name, flat)
        answers = [list(r.points) for r in raw_results]
        await self._read_boundary_ties(collection_name, requests, legs, flat, answers)
        position = iter(answers)
        fused: list[list[tuple[str, float]]] = [
            QdrantUtils.fuse_legs([next(position) for _ in request_legs], req.limit)
            for req, request_legs in zip(requests, legs)
        ]
        payloads = await self._payloads_for(collection_name, requests, fused)
        results: list[list[SearchResult]] = []
        for req, ranked in zip(requests, fused):
            found = payloads.get(_payload_key(req.with_payload), {})
            results.append(
                [
                    # A point deleted between the search and the payload read is left out.
                    SearchResult(id=point_id, score=score, payload=found[point_id] if req.with_payload else {})
                    for point_id, score in ranked
                    if not req.with_payload or point_id in found
                ]
            )
        return results

    async def _with_one_pool(self, collection_name: str, legs: list[Any]) -> list[Any]:
        """The legs with ``rescored_once`` applied where it is worth its second step: where the leg's filter admits so many
        points that their full-precision vectors are likely read from disk. Anything not known leaves the leg as it is.

        Only how the legs are asked is decided here, never what they may return: the filter is the same in both forms."""
        known = self._quantization_cache().get(collection_name)
        segments, points, _ = self._collection_sizes().get(collection_name, (0, 0, frozenset()))
        if known is None or points < ONE_POOL_MIN_POINTS:
            return legs
        out = []
        asked: tuple[Any, bool] | None = None  # the phrasings of one search share their filter: it is judged once
        for leg in legs:
            if rescore_pool(leg, known[1], segments) is None:
                out.append(leg)
                continue
            if asked is None or asked[0] != leg.filter:
                asked = (leg.filter, await self._admits_many(collection_name, leg.filter))
            out.append(rescored_once(leg, known[1], segments) if asked[1] else leg)
        return out

    async def _admits_many(self, collection_name: str, admitted: Any) -> bool:  # noqa: ANN401
        """Whether a filter admits at least ``ONE_POOL_MIN_POINTS`` points, as far as can be told cheaply; False when it cannot."""
        if admitted is None:
            return True
        records = _required_records(admitted)
        if records is not None:
            # A list of records: an estimate would look each one up. A long list costs far more than the second step does.
            return records >= _LONG_RECORD_LIST
        if _condition_values(admitted) > _MAX_ESTIMATED_VALUES:
            return False
        _, _, indexed = self._collection_sizes().get(collection_name, (0, 0, frozenset()))
        if not _condition_keys(admitted) <= indexed:
            return False  # without an index Qdrant guesses from the whole collection, so a small part of it could look large
        cache, now = self.__dict__.setdefault("_admitted_points_cache", {}), time.monotonic()
        key = (collection_name, admitted.model_dump_json(exclude_none=True))
        kept = cache.get(key)
        if kept is not None and now - kept[0] < _QUANTIZATION_CACHE_SECONDS:
            return kept[1]
        try:
            counted = await asyncio.wait_for(
                self.client.count(collection_name=collection_name, count_filter=admitted, exact=False),  # type: ignore[union-attr]
                _ESTIMATE_TIMEOUT_SECONDS,
            )
            many = int(counted.count) >= ONE_POOL_MIN_POINTS
        except Exception as error:
            logger.debug("Qdrant could not estimate a filter for search tuning: %s", type(error).__name__)
            return False
        if len(cache) >= _MAX_ADMITTED_CACHE:
            cache.clear()
        cache[key] = (now, many)
        return many

    async def _query_legs(self, collection_name: str, legs: list[Any]) -> list[Any]:
        """The legs' answers, in one call; one call per leg when their filters together could pass Qdrant's request size.

        A dense leg over many points is sent so that Qdrant re-scores one pool for the collection, not one per segment
        (``rescored_once``).
        """
        legs = await self._with_one_pool(collection_name, legs)
        if len(legs) > 1 and sum(map(_filter_values, legs)) > _MAX_BATCH_FILTER_VALUES:
            tasks = [
                spawn_in_request(self.client.query_batch_points(collection_name=collection_name, requests=[leg]))  # type: ignore
                for leg in legs
            ]
            try:
                answers = await asyncio.gather(*tasks)
            except BaseException:
                # The search has failed or was cut off: a leg left running would load the store beside the retry.
                for task in tasks:
                    _ = task.cancel()
                _ = await asyncio.gather(*tasks, return_exceptions=True)
                raise
            return [answer for batch in answers for answer in batch]
        return await self.client.query_batch_points(collection_name=collection_name, requests=legs)  # type: ignore

    async def _read_boundary_ties(
        self,
        collection_name: str,
        requests: list[HybridSearchRequest],
        legs: list[list[object]],
        flat: list[object],
        answers: list[list[object]],
    ) -> None:
        """Read a leg deeper while points tied at its fusion depth may go past what it returned.

        Each leg asks for its depth and a margin. When the margin is all tied with
        the point at the cut, Qdrant chose which of the tied points to return, and
        another call could choose others. The leg is asked again for twice as many
        until the tie ends inside the answer, or it has read ``MAX_TIE_READ`` points:
        a tie at the cut that runs past that read is still Qdrant's choice. Rare: equal scores that many
        are mostly keyword matches on the same words.
        """
        depths = [req.limit * 2 for req, request_legs in zip(requests, legs) for _ in request_legs]
        # Each round at least doubles a leg's read, so this ends by MAX_TIE_READ.
        while True:
            deeper = [
                i for i, points in enumerate(answers)
                if flat[i].limit < MAX_TIE_READ and QdrantUtils.tie_at_cut(points, depths[i], flat[i].limit)
            ]
            if not deeper:
                return
            for i in deeper:
                flat[i] = flat[i].model_copy(update={"limit": min(flat[i].limit * 2, MAX_TIE_READ)})
            more = await self._query_legs(collection_name, [flat[i] for i in deeper])
            for i, result in zip(deeper, more):
                answers[i] = list(result.points)

    async def _payloads_for(
        self,
        collection_name: str,
        requests: list[HybridSearchRequest],
        fused: list[list[tuple[str, float]]],
    ) -> dict[object, dict[str, dict]]:
        """The fused points' payloads, read once per distinct payload selection."""
        wanted: dict[object, tuple[bool | list[str], set[str]]] = {}
        for req, ranked in zip(requests, fused):
            if not req.with_payload or not ranked:
                continue
            key = _payload_key(req.with_payload)
            wanted.setdefault(key, (req.with_payload, set()))[1].update(point_id for point_id, _ in ranked)
        out: dict[object, dict[str, dict]] = {}
        for key, (selection, ids) in wanted.items():
            records = await self.client.retrieve(  # type: ignore
                collection_name=collection_name,
                ids=sorted(ids),
                with_payload=selection,
                with_vectors=False,
            )
            out[key] = {str(r.id): r.payload or {} for r in records}
        return out

    async def upsert_points(
        self,
        collection_name: str,
        points: List[VectorPoint],
        batch_size: int = 500,
    ) -> None:
        self._assert_connected()

        start = time.perf_counter()
        logger.debug(
            f"Upserting {len(points)} points into '{collection_name}' "
            f"(batch_size={batch_size})"
        )

        if isinstance(points, PreparedGrpcPoints):
            await self._upsert_prepared(collection_name, points, batch_size)
        else:
            await self._upsert_points_as_batches(collection_name, points, batch_size)

        elapsed = time.perf_counter() - start
        logger.debug(
            f"Upsert complete: {len(points)} points in {elapsed:.2f}s "
            f"({len(points)/elapsed:.0f} pts/s)"
        )

    async def _upsert_points_as_batches(self, collection_name: str, points: list[VectorPoint], batch_size: int) -> None:
        for i in range(0, len(points), batch_size):
            # Batch, not a list of PointStruct: the client's per-point
            # inference check is CPU on the indexing event loop, and at
            # ~100 ms per 50-point upsert it was the largest single cost on
            # that loop while large records were being embedded.
            for batch in QdrantUtils.vector_points_to_batches(points[i : i + batch_size]):
                await checked_write("upsert", self.client.upsert(  # type: ignore
                    collection_name=collection_name,
                    points=batch,
                ))

    async def _upsert_prepared(self, collection_name: str, prepared: "PreparedGrpcPoints", batch_size: int) -> None:
        """Send the protos ``prepare_points`` built, as they are. The client reports once per process that gRPC points are
        deprecated for ``upsert``; they are what we mean to send, and no warnings filter is changed for these calls.

        If a client upgrade stops accepting them (a ``TypeError`` before anything was sent), the call is made again from
        the points they were built from, as ``Batch`` es.
        """
        sent = False
        try:
            for i in range(0, len(prepared), batch_size):
                # the client reports the deprecation of ``grpc.PointStruct`` once per process; no warnings filter is touched here, as a
                # filter saved and restored around an await would undo what other tasks install meanwhile
                await checked_write("upsert", self.client.upsert(  # type: ignore
                    collection_name=collection_name,
                    points=list(prepared[i : i + batch_size]),
                ))
                sent = True
        except TypeError:
            if sent:
                raise
            logger.warning("qdrant.prepared_points_refused", extra={"points": len(prepared)})
            await self._upsert_points_as_batches(collection_name, prepared.source, batch_size)

    async def delete_points(
        self,
        collection_name: str,
        filter: FilterExpression,
        refresh: bool = False,
    ) -> None:
        if filter.is_empty():
            raise ValueError(
                "delete_points called with an empty filter — this would wipe the entire "
                "collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        if not filter.has_positive_match():
            raise ValueError(
                "delete_points called with only array-length conditions — a point "
                "whose field is absent satisfies those too, so this would delete "
                "most of the collection. Pair it with a value match "
                "(e.g. connectorIds)."
            )
        require_filter_org(filter)
        self._assert_connected()
        qdrant_filter = QdrantUtils.filter_expression_to_qdrant(filter)
        # wait=True: callers sequence work after a delete (the connector cleanup
        # re-reads what survived, and mapping rows are dropped next), so an
        # unacknowledged delete would let them act on points still present.
        await checked_write("delete", self.client.delete(  # type: ignore
            collection_name=collection_name,
            points_selector=FilterSelector(filter=qdrant_filter),
            wait=True,
        ))
        logger.debug(f"Deleted points from Qdrant collection '{collection_name}'")

    async def overwrite_payload(
        self,
        collection_name: str,
        payload: dict,
        points: FilterExpression,
        refresh: bool = False,
    ) -> None:
        if points.is_empty():
            raise ValueError(
                "overwrite_payload called with an empty filter — on Qdrant this "
                "replaces the whole payload, so it would strip page_content from "
                "every point in the collection. Populate at least one filter "
                "condition (e.g. virtualRecordId)."
            )
        require_filter_org(points)
        keep_org_in_overwrite(payload, points)
        self._assert_connected()
        qdrant_filter = QdrantUtils.filter_expression_to_qdrant(points)
        await checked_write("overwrite_payload", self.client.overwrite_payload(  # type: ignore
            collection_name=collection_name,
            payload=payload,
            points=FilterSelector(filter=qdrant_filter),
        ))

    async def set_payload(
        self,
        collection_name: str,
        payload: dict,
        filter: FilterExpression,
        refresh: bool = False,
    ) -> None:
        if filter.is_empty():
            raise ValueError(
                "set_payload called with an empty filter — this would update the entire "
                "collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        require_filter_org(filter)
        forbid_org_in_payload(payload)
        self._assert_connected()
        qdrant_filter = QdrantUtils.filter_expression_to_qdrant(filter)
        # wait=True for the same reason as delete_points: the connector cleanup
        # re-reads the matched set after each write to decide when it is done.
        # A dotted key ("metadata.unitKind") is a path, as on the other stores: it is merged into the object it names, not stored as a
        # key with a dot in it (which no filter would find).
        for parent, part in nested_payload_parts(payload):
            await checked_write("set_payload", self.client.set_payload(  # type: ignore
                collection_name=collection_name,
                payload=part,
                key=parent,
                points=FilterSelector(filter=qdrant_filter if parent else QdrantUtils.payload_write_filter(qdrant_filter, part)),
                wait=True,
            ))

    async def update_payload_by_ids(
        self,
        collection_name: str,
        point_ids: List[str],
        payload: dict,
        *,
        org_id: str,
    ) -> None:
        self._assert_connected()
        if is_missing(org_id):
            raise OrgRequired("update_payload_by_ids needs the org of the points")
        forbid_org_in_payload(payload)
        if not point_ids:
            return
        # A plain id list fails the whole call with a 404 if any id is missing;
        # an id filter skips those, as the interface requires.
        points = FilterSelector(filter=Filter(must=[
            HasIdCondition(has_id=list(point_ids)),
            QdrantFieldCondition(key="metadata.orgId", match=MatchValue(value=org_id)),
        ]))
        top, nested = split_metadata_keys(payload)
        if top:
            await checked_write("set_payload", self.client.set_payload(  # type: ignore
                collection_name=collection_name, payload=top, points=points, wait=True,
            ))
        if nested:
            # Qdrant takes a dotted key literally; ``key`` merges into the nested object instead.
            await checked_write("set_payload", self.client.set_payload(  # type: ignore
                collection_name=collection_name, payload=nested, points=points, key="metadata", wait=True,
            ))

    generation_fence = True

    async def update_payloads_by_ids(self, collection_name: str, updates: Mapping[str, dict], *, org_id: str, **extra: object) -> None:
        """With ``fence=n``: one batch of set-payload operations, each selecting its point by id and org and only while the point's
        ``scopeFence`` is not above ``n`` (a point without one passes), and setting it to ``n``; the check and the write are one
        operation in the store. Without a fence it is ``update_payload_by_ids`` for each distinct payload."""
        fence = extra.pop("fence", None)
        if fence is None:
            await super().update_payloads_by_ids(collection_name, updates, org_id=org_id, **extra)
            return
        fence = checked_fence(fence)
        self._assert_connected()
        if is_missing(org_id):
            raise OrgRequired("update_payload_by_ids needs the org of the points")
        for payload in updates.values():
            forbid_org_in_payload(payload)
            forbid_fence_in_payload(payload)
        if not updates:
            return
        # shortcut: a stored scopeFence that is not a number passes this filter (must_not on a Range matches a string), so it is overwritten;
        # only this path writes the field, so it is always a number. Upgrade if another writer may set it: read the points first and refuse.
        newer = QdrantFieldCondition(key=SCOPE_FENCE_FIELD, range=Range(gt=int(fence)))
        await checked_write("batch_update_points", self.client.batch_update_points(  # type: ignore
            collection_name=collection_name,
            update_operations=[SetPayloadOperation(set_payload=SetPayload(
                payload={**payload, SCOPE_FENCE_FIELD: int(fence)},
                filter=Filter(must=[HasIdCondition(has_id=[point_id]),
                                    QdrantFieldCondition(key="metadata.orgId", match=MatchValue(value=org_id))],
                              must_not=[newer]))) for point_id, payload in updates.items()],
            wait=True,
        ))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _assert_connected(self) -> None:
        if self.client is None:
            raise RuntimeError("Qdrant client not connected. Call connect() first.")


def _payload_key(selection: object) -> object:
    """A hashable key for a request's payload selection."""
    return tuple(selection) if isinstance(selection, list) else bool(selection)
