"""Redis vector database provider.

Uses Redis >= 8.4 with the Redis Query Engine (RediSearch module built-in).
Hybrid search combines, each leg an ``FT.SEARCH``:
  - Dense KNN leg   (HNSW index on the ``dense_embedding`` field)
  - Lexical leg (TEXT index on ``page_content``): BM25; with a filter, term frequency times an IDF counted over the points the
    filter admits (``readable_idf``)
  - Fused by RRF here (``fusion.rrf``), so equal scores are ranked by id rather than by where Redis holds the points.

Storage layout
--------------
Each point is stored as a Redis Hash at key::

    {collection_name}:{point_id}

Hash fields::

    page_content       TEXT    (BM25 lexical leg)
    dense_embedding    bytes   (binary FLOAT16/FLOAT32 blob for HNSW)
    metadata_orgId     str     (TAG-indexed for tenant filtering)
    metadata_virtualRecordId  str  (TAG-indexed)
    connectorIds       str     (comma-joined TAG; instance UUIDs)
    recordGroupIds     str     (comma-joined TAG; record-group UUIDs)
    metadata_*         str     (any additional metadata, stored but not indexed)

The Search index is named::

    {collection_name}_idx

Multiple collections on one Redis instance are isolated by key-prefix / index.
Collection names are resolved by CollectionStrategy and sanitized by
``collections.sanitize_collection_name`` before they reach this provider.

Minimum Redis version: 8.4 (FT.HYBRID command).  Health check enforces this.

Note: The ReJSON module is NOT required — all documents are stored as Redis Hashes
(``ON HASH``), not as JSON documents.  Only the RediSearch module must be loaded.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import time
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

from app import platform_events
from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from app.core.org_context import spawn_in_request
from app.modules.retrieval import degraded_notice
from app.services.permissions.scope_fields import (
    PATH_IDS_FIELD,
    SCOPE_FENCE_FIELD,
    checked_fence,
)
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    SCOPE_KEYWORD_INDEXES,
)
from app.services.vector_db.errors import (
    EXACT_BUSY,
    ExactSearchRefused,
    OrgRequired,
    PartialResult,
    VectorsNotFetchable,
)
from app.services.vector_db.filters import (
    ScopeFilterTooLarge,
    build_generic_conditions,
    forbid_fence_in_payload,
    forbid_org_in_payload,
    is_missing,
    keep_org_in_overwrite,
    require_filter_org,
    split_values_count_conditions,
)
from app.services.vector_db.fusion import read_leg, rrf, stable_ties
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    CollectionConfig,
    DistanceMetric,
    FieldCondition,
    FilterExpression,
    FilterMode,
    FilterValue,
    FusionMethod,
    HealthStatus,
    HybridSearchRequest,
    MemoryTier,
    QuantizationType,
    ScrollResult,
    ScrollWindowExceededError,
    SearchFailureKind,
    SearchResult,
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorDBHealth,
    VectorPoint,
    WireCosts,
)
from app.services.vector_db.readable_idf import established, idf, is_filtered
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.errors import (
    FilterFieldNotIndexed,
    IndexBackfilling,
    classify_redis_search_error,
)
from app.services.vector_db.redis.utils import (
    bytes_to_vector,
    coerce_payload_hash_value,
    decode_hash_doc,
    escape_redisearch_text,
    fields_match,
    filter_expression_to_redis_query,
    ft_search_cut,
    ft_search_total,
    hash_doc_to_payload,
    parse_aggregate_rows,
    parse_ft_scored_keys,
    parse_ft_search_reply,
    parse_search_rows,
    query_fields,
    query_words,
    redisearch_any_term_query,
    refuse_unsafe_ids,
    scope_query,
    vector_point_to_hash_fields,
    vector_to_bytes,
    weighted_terms_query,
    whole_ft_reply,
    within_values_count,
)
from app.services.vector_db.storage_layout import refuse_unsupported
from app.utils.env_config import env_positive_int
from app.utils.error_class import error_text
from app.utils.logger import create_logger
from app.utils.loop_local import LoopLocal
from app.utils.request_deadline import seconds_left
from redis.exceptions import ResponseError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping, Sequence

    import redis.asyncio as aioredis
    from app.services.redis.connection_provider import RedisClient
    from app.services.vector_db.filters import ScopeFilter

logger = create_logger("redis_vector_service")

#: The most candidates a scoped Redis search asks for while it looks for ``limit`` points that pass the exact rule.
MAX_SCOPE_CANDIDATES = 1000

_REDIS_CAPABILITIES = VectorDBCapabilities(
    supports_sparse_vectors=False,
    supports_server_side_text_search=True,
    supported_fusion_methods=[FusionMethod.RRF],
    supports_multi_collection=True,
    max_recommended_collections=500,
)

# RediSearch caps offset+limit at MAXSEARCHRESULTS; the default is 10000.
_MAX_SEARCH_RESULTS = 10000

# Scans that select points to act on (delete, payload write, scroll) must see
# every match. RediSearch's default ON_TIMEOUT is RETURN: a query past its
# timeout (500 ms by default) answers with the rows it had, so a delete or
# payload write would miss points. ``TIMEOUT 0`` lifts the limit for these
# page-bounded queries. Newer servers cap a foreground (``search-workers 0``)
# query at 60 s; a reply cut by that raises (``whole_ft_reply``).
_NO_TIMEOUT = ("TIMEOUT", "0")
# A search leg's own TIMEOUT: the server's default (500 ms) is too short for a wide filter, and no limit would let a query nobody waits for
# hold a search thread. It is cut to what the caller still waits (the search attempt's deadline, see search_retry), less the time the
# server's cut reply needs to arrive: a reply that arrives after the caller gave up cannot be flagged as partial.
_SEARCH_TIMEOUT_MS = 20_000
_REPLY_MARGIN_MS = 250


def _search_timeout() -> tuple[str, str]:
    left = seconds_left()
    ms = _SEARCH_TIMEOUT_MS if left is None else min(_SEARCH_TIMEOUT_MS, int(left * 1000) - _REPLY_MARGIN_MS)
    return ("TIMEOUT", str(max(1, ms)))      # never 0: that is no limit at all


_T = TypeVar("_T")


async def _all_or_cancel(*coros: Coroutine[Any, Any, _T]) -> list[_T]:
    """Every coroutine's result, in order; when one fails (or this is cancelled), the rest are cancelled and awaited before the error
    is raised. A bare gather leaves them running: the search slot its caller holds would be freed while they still load the server."""
    tasks = [spawn_in_request(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


# RediSearch's default dialect is 1, which drops a clause on a field that is not in the schema (the query then matches every document);
# dialect 2 answers "Unknown field". Every FT.SEARCH / FT.AGGREGATE names it rather than depend on the server's DEFAULT_DIALECT.
# Search queries are also checked against the schema (`_require_indexed`), so every path raises the same typed error.
_DIALECT = ("DIALECT", "2")
# The counts of one search's words sent side by side.
_COUNTS_AT_ONCE = 8
# Points one exact search scans (``exact_search_max_points``). Lower than the other stores: the brute-force leg's cost follows the
# number of admitted records in its TAG union, and 40k points of short records took ~0.5 s on a laptop-sized node.
EXACT_SEARCH_MAX_POINTS = 20_000
# The KNN leg's distance, as its query names it; and the RRF constant the legs are fused with (the one FT.HYBRID was given).
_KNN_DISTANCE = "__knn_distance"
_RRF_CONSTANT = 60
# How long a delete or payload write that names a field still being back-filled waits for the scan (seconds). A back-fill took
# about 2.5 minutes per 300k documents, so the default covers roughly a million. The wait is inside the call: the
# message is not redelivered, so it does not use up delivery attempts.
_BACKFILL_WAIT_ENV = "REDIS_VECTOR_BACKFILL_WAIT_SECONDS"
_DEFAULT_BACKFILL_WAIT_SECONDS = 600.0
_BACKFILL_POLL_SECONDS = 1.0
# Fields a read may not use while the index is still filling them. A read is not held back in general (a search over a filling index sees
# the documents reached so far, as for any field), but a filter on one of these works by *exclusion* (``codeVectorScope: summary`` leaves
# out the points that carry the field), so a partial back-fill would silently let the points not reached yet through. Such a read is refused.
# A memory search by period (``metadata_saidAt``) is refused too: it presents what it finds as the period's parts, and falls back by itself.
_READ_NEEDS_COMPLETE_FIELDS = frozenset({"metadata_unitKind", "metadata_saidAt"})
# The set holds the run id of the server that recorded it: a restart that replays FT.CREATE or FT.ALTER from the AOF rebuilds the
# index in the background while the server answers, and the set, persisted with the data, must not vouch for that rebuild.
_THIS_RUN = "local run = 'run:' .. string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')\n"
# KEYS[1] the set of complete fields, ARGV[1] the index: when FT.INFO says no scan is running, the set becomes the schema of that
# reply and this run. Lua sees FT.INFO's simple-string replies as {ok = "..."} tables.
_NOTE_COMPLETE_FIELDS = _THIS_RUN + """
local function str(v) if type(v) == 'table' then return v.ok end return v end
local info = redis.call('FT.INFO', ARGV[1])
local indexing, percent, names = nil, nil, {}
for i = 1, #info - 1, 2 do
  local key = str(info[i])
  if key == 'indexing' then indexing = tonumber(str(info[i + 1]))
  elseif key == 'percent_indexed' then percent = tonumber(str(info[i + 1]))
  elseif key == 'attributes' then
    for _, attribute in ipairs(info[i + 1]) do
      for j = 1, #attribute - 1 do
        if str(attribute[j]) == 'attribute' then names[#names + 1] = str(attribute[j + 1]) end
      end
    end
  end
end
if indexing == 0 and percent == 1 and #names > 0 then
  redis.call('DEL', KEYS[1])
  redis.call('SADD', KEYS[1], run, unpack(names))
  return 1
end
return 0
"""
# KEYS[1] the set of complete fields: its members when this server run recorded it, else none.
_COMPLETE_FIELDS = _THIS_RUN + """
if redis.call('SISMEMBER', KEYS[1], run) == 1 then return redis.call('SMEMBERS', KEYS[1]) end
return {}
"""
# How long a key lookup waits for documents written just before it to show up in the index (0.75 s in all).
_SETTLE_ATTEMPTS = 5
_SETTLE_DELAY_SECONDS = 0.05

# Page size for paged deletes and aggregate-cursor reads.
_DELETE_PAGE_SIZE = 500
# Points one delete command takes. Redis serves nobody else while it runs, and taking a point out of the vector index is slow.
_DELETE_STEP = 50
# KEYS: points. ARGV: how many fields, the fields, then for each point their values as the search read them ('' for none). Deletes each point
# that still holds them, in one step on the server, and answers how many it left alone: one that another connector has taken over since the
# search must stay, and a filter cannot be checked here (FT.SEARCH is refused inside a script when search-workers are on).
_DELETE_UNCHANGED = """
local n, left = tonumber(ARGV[1]), 0
for i, key in ipairs(KEYS) do
  local now, same = redis.call('HMGET', key, unpack(ARGV, 2, n + 1)), true
  for f = 1, n do
    if (now[f] or '') ~= ARGV[1 + n * i + f] then same = false end
  end
  if same then redis.call('DEL', key) else left = left + 1 end
end
return left
"""

# How long RediSearch keeps an idle aggregate cursor alive between reads.
_CURSOR_MAX_IDLE_MS = 300000
# Past the search window a scroll reads by cursor: rows read per round trip, and cursors kept open for the next page of a scroll.
_SCROLL_CURSOR_COUNT = 10000
_SCROLL_CURSORS_KEPT = 8

# Fallback for when the service was built without a parsed config.
_DEFAULT_MAX_CONCURRENT_SEARCHES = 8
# Searches one event loop runs at once, across every request it serves (a process with
# several loops runs this many on each). The per-request fan-out bound alone let N
# concurrent chats run 8*N searches on the one shared Redis.
_INFLIGHT_SEARCHES_ENV = "REDIS_VECTOR_MAX_INFLIGHT_SEARCHES"
_DEFAULT_INFLIGHT_SEARCHES = 32

# Minimum Redis version supported: the query engine it is tested on
_MIN_REDIS_MAJOR = 8
_MIN_REDIS_MINOR = 4

# Distance type mapping (Redis HNSW supports COSINE, L2, IP)
_DIST_MAP = {
    DistanceMetric.COSINE: "COSINE",
    DistanceMetric.L2: "L2",
    DistanceMetric.DOT_PRODUCT: "IP",
}


def _is_unknown_index_error(exc: Exception) -> bool:
    """True only for RediSearch's "index does not exist" reply.

    Everything else — connection refused, timeout, auth, MISCONF — must surface,
    because callers read ``exists=False`` as "not created yet" and respond by
    creating the collection.
    """
    message = str(exc).lower()
    return (
        "unknown index name" in message
        or "no such index" in message
        # Redis 8.8 and later, which the floating redis:8 tag now serves.
        or "search_index_not_found" in message
    )


def _backfill_wait_seconds() -> float:
    """The bound on waiting for a field's back-fill: ``REDIS_VECTOR_BACKFILL_WAIT_SECONDS``, or the default when unset or not a number."""
    try:
        wait = float(os.environ[_BACKFILL_WAIT_ENV])
    except (KeyError, ValueError):
        return _DEFAULT_BACKFILL_WAIT_SECONDS
    return max(0.0, wait) if math.isfinite(wait) else _DEFAULT_BACKFILL_WAIT_SECONDS


class RedisVectorService(IVectorDBService):
    """Redis >= 8.4 vector DB provider implementing IVectorDBService."""

    def __init__(
        self,
        config_service: ConfigurationService | RedisVectorConfig,
    ) -> None:
        self.config_service = config_service
        # A redis.asyncio pool binds to the loop that first uses it, and this service is shared
        # by the server loop and every consumer's worker loop. Set by connect().
        self._clients: LoopLocal[RedisClient] | None = None
        # RESP3 clients for the queries: only a RESP3 reply says that the server ran out of time or memory and answered with part of the matches.
        self._search_clients: LoopLocal[RedisClient] | None = None
        # Assigned through `client` (tests); served to every loop as-is.
        self._client_override: RedisClient | None = None
        # Cached collection metadata: name → CollectionConfig used at creation
        self._collection_configs: dict[str, CollectionConfig] = {}
        # Dense vector dtype applied to all indexes; set from config on connect().
        self._dense_dtype: str = "FLOAT16"
        # (index, query) -> (position, cursor id) of the cursor the last past-the-window page left open
        self._scroll_cursors: dict[tuple[str, str], tuple[int, int]] = {}
        self._max_concurrent_searches: int = _DEFAULT_MAX_CONCURRENT_SEARCHES
        self._inflight_searches = env_positive_int(_INFLIGHT_SEARCHES_ENV, _DEFAULT_INFLIGHT_SEARCHES)
        # Per loop: an asyncio.Semaphore binds to the loop that first waits on it.
        self._search_slots: LoopLocal[asyncio.Semaphore] = LoopLocal(
            lambda: asyncio.Semaphore(self._inflight_searches)
        )

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    async def create(
        cls,
        config: ConfigurationService | RedisVectorConfig,
    ) -> "RedisVectorService":
        service = cls(config)
        await service.connect()
        return service

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        try:
            cfg = await self._load_config()
            self._dense_dtype = cfg.dense_dtype
            self._max_concurrent_searches = cfg.max_concurrent_searches

            # Always the standalone provider, regardless of the process-wide
            # REDIS_MODE: RediSearch's FT.HYBRID/FT.SEARCH have no Redis
            # Cluster support in this implementation (VectorDBProviderFactory
            # refuses to select this backend on a cluster/MemoryDB
            # deployment), and `_load_config` already enforces db=0.
            from app.services.redis.config import ClientOptions, RedisConnectionConfig
            from app.services.redis.connection_provider_factory import (
                get_redis_provider,
            )

            provider = get_redis_provider(
                RedisConnectionConfig.from_host_port(
                    host=cfg.host, port=cfg.port, password=cfg.password, db=cfg.db
                ),
                mode="standalone",
            )
            options = ClientOptions(
                decode_responses=False,  # we handle bytes ourselves for vectors
                socket_timeout_seconds=cfg.timeout,
                socket_connect_timeout_seconds=cfg.timeout,
                # Queues for a connection, waiting as long as a command may take.
                # Room for every search slot and the writes and scrolls beside them.
                blocking=True,
                max_connections=max(100, 2 * self._inflight_searches),
                pool_timeout_seconds=cfg.timeout,
            )
            clients: LoopLocal[RedisClient] = LoopLocal(partial(provider.create_client, options))
            search_clients: LoopLocal[RedisClient] = LoopLocal(partial(provider.create_client, replace(options, protocol=3)))
            # Verified on the calling loop; other loops build their client on first use. The search client too: a server or proxy that
            # refuses RESP3 (HELLO 3) must fail here, not on every search while writes still work.
            try:
                await clients.get().ping()
                await search_clients.get().ping()
            except BaseException:
                # Caller-owned clients: a failed or cancelled ping must not leak their connections (neither set is stored yet, so
                # disconnect() could not close them).
                _ = await clients.aclose_all(lambda client: client.aclose())
                _ = await search_clients.aclose_all(lambda client: client.aclose())
                raise
            self._clients = clients
            self._search_clients = search_clients
            logger.info(f"Connected to Redis vector store at {cfg.host}:{cfg.port}")
        except Exception as e:
            logger.error(f"Failed to connect to Redis: {error_text(e)}")
            raise

    @property
    def client(self) -> RedisClient | None:
        """The running loop's client, or None before connect()."""
        if self._client_override is not None:
            return self._client_override
        if self._clients is None:
            return None
        return self._clients.get()

    @client.setter
    def client(self, value: RedisClient | None) -> None:
        self._client_override = value

    @property
    def search_client(self) -> RedisClient | None:
        """The running loop's RESP3 client for the queries (the override when one is set, which answers RESP2: no warnings)."""
        if self._client_override is not None or self._search_clients is None:
            return self.client
        return self._search_clients.get()

    async def disconnect(self) -> None:
        """Close every loop's client, each on the loop that owns it."""
        override, self._client_override = self._client_override, None
        clients, self._clients = self._clients, None
        search_clients, self._search_clients = self._search_clients, None
        if override is None and clients is None and search_clients is None:
            return
        errors = [] if clients is None else await clients.aclose_all(lambda client: client.aclose())
        if search_clients is not None:
            errors += await search_clients.aclose_all(lambda client: client.aclose())
        if override is not None:
            try:
                await override.aclose()
            except Exception as e:
                errors.append(e)
        for error in errors:
            logger.warning(f"Error during Redis disconnect: {error}")
        logger.info("Disconnected from Redis vector store")

    async def _load_config(self) -> RedisVectorConfig:
        if isinstance(self.config_service, ConfigurationService):
            raw = await self.config_service.get_config(
                config_node_constants.REDIS_VECTOR.value
            )
            if not raw:
                # Backward-compatible fallback: reuse the KV Redis config node
                raw = await self.config_service.get_config(
                    config_node_constants.REDIS.value
                )
            if not raw:
                raise ValueError(
                    "Redis vector configuration not found "
                    "(expected /services/redis-vector or /services/redis)"
                )
            cfg = RedisVectorConfig.from_dict(raw)  # type: ignore
        else:
            cfg = self.config_service  # type: ignore
        if cfg.db != 0:
            raise ValueError(
                f"Redis vector store must use DB 0 (RediSearch limitation); "
                f"got db={cfg.db}. Set redis.db=0 in your configuration."
            )
        return cfg

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------

    def get_service_name(self) -> str:
        return "redis"

    def get_service(self) -> "RedisVectorService":
        return self

    def get_service_client(self) -> aioredis.Redis:
        return self.client  # type: ignore

    # ------------------------------------------------------------------
    # Capabilities and health
    # ------------------------------------------------------------------

    def wire_costs(self) -> WireCosts:
        # a raw blob (2 B per dimension at FLOAT16); arrays go comma-joined, at most their JSON; per_key covers each field's
        # `metadata_` prefix and RESP framing, per_point the key with a 64-character collection name and HSET framing
        per_dim = 2 if self._dense_dtype.upper() == "FLOAT16" else 4
        return WireCosts(per_point=320, dense_per_dim=per_dim, sparse_per_nnz=0, payload_factor=1.0, per_key=24, text_escaped=False, per_flush=0)

    def exact_search_max_points(self) -> int:
        return EXACT_SEARCH_MAX_POINTS

    def get_capabilities(self) -> VectorDBCapabilities:
        return _REDIS_CAPABILITIES

    def transient_search_error(self, error: BaseException) -> SearchFailureKind | None:
        # The client's own Retry (services/redis/standalone_provider.py) has
        # already re-sent the command by the time an error gets here; the
        # search retry's time budget is what keeps the two from compounding.
        return classify_redis_search_error(error)

    async def health_check(self) -> VectorDBHealth:
        start = time.monotonic()
        if self.client is None:
            return VectorDBHealth(status=HealthStatus.UNHEALTHY, message="Not connected")
        try:
            await self.client.ping()
            # Fetch server version.  With decode_responses=False the client returns
            # bytes; we must decode the version string before comparing.
            info_bytes = await self.client.info("server")
            version_str: str | None = None
            if isinstance(info_bytes, dict):
                raw_version = info_bytes.get("redis_version") or info_bytes.get(b"redis_version")
                if isinstance(raw_version, bytes):
                    raw_version = raw_version.decode(errors="replace")
                version_str = raw_version

            latency_ms = round((time.monotonic() - start) * 1000, 2)

            # Enforce minimum version requirement
            if version_str:
                ok, msg = _check_version(version_str)
                if not ok:
                    return VectorDBHealth(
                        status=HealthStatus.UNHEALTHY,
                        latency_ms=latency_ms,
                        server_version=version_str,
                        message=msg,
                    )

            # Check Search module is available
            try:
                await self.client.execute_command("FT._LIST")
            except Exception as e:
                return VectorDBHealth(
                    status=HealthStatus.UNHEALTHY,
                    latency_ms=latency_ms,
                    server_version=version_str,
                    message=f"Redis Search module not available: {e}",
                )

            return VectorDBHealth(
                status=HealthStatus.HEALTHY,
                latency_ms=latency_ms,
                server_version=version_str,
                message="Redis Search module reachable",
            )
        except Exception as e:
            latency_ms = round((time.monotonic() - start) * 1000, 2)
            return VectorDBHealth(
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency_ms,
                message=str(e),
            )

    # ------------------------------------------------------------------
    # Internal naming helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _index_name(collection_name: str) -> str:
        return f"{collection_name}_idx"

    @staticmethod
    def _key(collection_name: str, point_id: str) -> str:
        return f"{collection_name}:{point_id}"

    # ------------------------------------------------------------------
    # Collection management
    # ------------------------------------------------------------------

    async def create_collection(
        self,
        collection_name: str,
        config: CollectionConfig | None = None,
    ) -> None:
        self._assert_connected()
        if config is None:
            config = CollectionConfig()

        dist = _DIST_MAP.get(config.distance_metric, "COSINE")
        idx = self._index_name(collection_name)

        # Redis holds vectors in memory by definition and RediSearch HNSW accepts
        # only FLOAT32/FLOAT16, so neither CollectionConfig.quantization (INT8) nor
        # quantization_always_ram=False can be honoured here. dense_dtype=FLOAT16
        # is the equivalent lever, giving ~2x reduction against Qdrant's ~4x.
        # Everything RediSearch holds is in process memory: "pinned" is the only tier
        # it has, and Qdrant's rules keep that tier off the originals and the payload.
        refuse_unsupported(
            "Redis", collection_name, config,
            quantization_ok=lambda c: c.quantization == QuantizationType.NONE,
            allowed_tiers={
                name: frozenset({MemoryTier.PINNED})
                for name in ("quantized", "hnsw", "payload_indexes", "sparse_index")
            },
        )
        if config.quantization not in (QuantizationType.NONE, QuantizationType.SCALAR):
            logger.warning(
                "Redis ignores quantization=%s; dense_dtype=%s is the only lever",
                config.quantization.value,
                self._dense_dtype,
            )

        # Idempotency: check if the index already exists with the correct dimension.
        existing_info = await self.get_collection_info(collection_name)
        if existing_info.exists:
            if existing_info.dense_dimension == config.embedding_size:
                logger.info(
                    f"Redis index '{idx}' already exists with correct dim={config.embedding_size}; skipping."
                )
                self._collection_configs[collection_name] = config
                return
            raise ValueError(
                f"Redis index '{idx}' dimension mismatch: "
                f"existing dim={existing_info.dense_dimension}, "
                f"expected {config.embedding_size}. "
                f"Delete the collection explicitly before recreating."
            )

        self._collection_configs[collection_name] = config

        # FT.CREATE schema (ON HASH):
        #   page_content       TEXT  (BM25 lexical leg)
        #   dense_embedding    VECTOR HNSW (binary blob stored directly in hash field)
        #   metadata_orgId     TAG   (tenant filter)
        #   metadata_virtualRecordId TAG
        #
        # No JSONPath (``$.``) prefixes — hash field names map directly to
        # the SCHEMA field names.  The HNSW index reads the binary blob from
        # the ``dense_embedding`` hash field on every HSET, converting it from
        # dense_dtype to the internal graph representation in the background
        # (when search-workers > 0).
        cmd = [
            "FT.CREATE", idx,
            "ON", "HASH",
            "PREFIX", "1", f"{collection_name}:",
            "SCHEMA",
            "page_content", "TEXT",
            "dense_embedding", "VECTOR",
            "HNSW", "6",
            "TYPE", self._dense_dtype,
            "DIM", str(config.embedding_size),
            "DISTANCE_METRIC", dist,
            "metadata_orgId", "TAG",
            "metadata_virtualRecordId", "TAG",
            "connectorIds", "TAG",
            "recordGroupIds", "TAG",
            "rootRecordGroupIds", "TAG",
        ]
        self._schema_fields.pop(idx, None)
        # A record left by an earlier index of this name must not vouch for this one, which may be reading stored hashes.
        await self.client.execute_command("DEL", self._complete_key(idx))  # type: ignore
        try:
            await self.client.execute_command(*cmd)  # type: ignore
        finally:
            self._schema_fields.pop(idx, None)
        logger.info(
            f"Created Redis collection/index '{idx}' "
            f"(dim={config.embedding_size}, dtype={self._dense_dtype})"
        )

    async def get_collections(self) -> object:
        self._assert_connected()
        return await self.client.execute_command("FT._LIST")  # type: ignore

    async def get_collection(self, collection_name: str) -> object:
        self._assert_connected()
        idx = self._index_name(collection_name)
        return await self.client.execute_command("FT.INFO", idx)  # type: ignore

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        self._assert_connected()
        idx = self._index_name(collection_name)
        try:
            raw = await self.client.execute_command("FT.INFO", idx)  # type: ignore
            info = _parse_ft_info(raw)
            num_docs = int(info.get("num_docs", 0) or 0)
            # Prefer cached config (always accurate); fall back to parsing FT.INFO attributes.
            dim: int | None = None
            cfg = self._collection_configs.get(collection_name)
            if cfg:
                dim = cfg.embedding_size
            else:
                dim = _extract_dim_from_ft_info_attributes(info.get("attributes", []))
            return VectorCollectionInfo(
                name=collection_name,
                exists=True,
                dense_dimension=dim,
                points_count=num_docs,
            )
        except Exception as exc:
            if _is_unknown_index_error(exc):
                return VectorCollectionInfo(name=collection_name, exists=False)
            raise

    async def collection_exists(self, collection_name: str) -> bool:
        info = await self.get_collection_info(collection_name)
        return info.exists

    async def delete_collection(self, collection_name: str) -> None:
        self._assert_connected()
        idx = self._index_name(collection_name)
        # Drop index (DD = also delete documents)
        try:
            await self.client.execute_command("FT.DROPINDEX", idx, "DD")  # type: ignore
        except Exception as e:
            if not _is_unknown_index_error(e):
                raise
        with contextlib.suppress(Exception):  # create_collection clears it again before it reuses the name
            await self.client.execute_command("DEL", self._complete_key(idx))  # type: ignore
        self._collection_configs.pop(collection_name, None)
        self._schema_fields.pop(idx, None)
        logger.info(f"Deleted Redis collection '{collection_name}'")

    async def create_index(
        self,
        collection_name: str,
        field_name: str,
        field_schema: dict,
    ) -> None:
        """Add/update a field in the search index via FT.ALTER.

        field_name uses ``metadata.`` prefix convention (e.g. ``metadata.orgId``).
        We convert ``metadata.x`` → ``metadata_x`` for the Redis hash field alias.
        No JSONPath prefix is needed for ON HASH indexes. A failure other than
        "already in the schema" is raised so the caller knows the field is not
        searchable.
        """
        self._assert_connected()
        idx = self._index_name(collection_name)
        redis_alias = field_name.replace(".", "_")
        field_type = _redis_field_type(field_schema)
        # Before the ALTER: its scan would hide, until it ends, that every field already in the schema is complete. Best effort: a
        # failure here only makes writes by those fields wait for the scan.
        with contextlib.suppress(Exception):
            await self._note_complete_fields(idx)
        try:
            # The scope fields are new in this release line: tags that tell `X` from `x`, so an exclusion can be carried by the query. (The membership
            # tags created with the index in older releases cannot be changed and keep matching without case.)
            case = ["CASESENSITIVE"] if field_type == "TAG" and field_name in {name for name, _ in SCOPE_KEYWORD_INDEXES} else []
            try:
                await self.client.execute_command(  # type: ignore
                    "FT.ALTER", idx,
                    "SCHEMA", "ADD",
                    redis_alias, field_type, *case,
                )
            finally:
                self._schema_fields.pop(idx, None)
        except Exception as e:
            err = str(e).lower()
            # Silently skip fields that are already part of the schema.
            # Redis surfaces this as either "already exists" or
            # "duplicate field in schema".
            if "already exists" in err or "duplicate field" in err:
                return
            raise

    async def existing_payload_indexes(
        self, collection_name: str, fields: Mapping[str, dict]
    ) -> frozenset[str] | None:
        """From ``FT.INFO``: a field counts when its hash alias is in the schema with the type ``create_index`` gives it.

        ``create_index`` would not change a field already in the schema either (``FT.ALTER`` refuses a duplicate),
        so skipping one here changes nothing on the index.
        """
        self._assert_connected()
        idx = self._index_name(collection_name)
        try:
            raw = await self.client.execute_command("FT.INFO", idx)  # type: ignore
        except Exception as exc:
            if _is_unknown_index_error(exc):
                return frozenset()
            raise
        types: dict[str, str] = {}
        for attribute in _parse_ft_info(raw).get("attributes") or []:
            tokens = [t.decode() if isinstance(t, bytes) else str(t) for t in attribute]
            lowered = [t.lower() for t in tokens[:-1]]
            kind = tokens[lowered.index("type") + 1].upper() if "type" in lowered else ""
            for key in ("attribute", "identifier"):
                if key in lowered:
                    types[tokens[lowered.index(key) + 1]] = kind
        return frozenset(
            name for name, schema in fields.items()
            if types.get(name.replace(".", "_")) == _redis_field_type(schema)
        )

    # ------------------------------------------------------------------
    # Filter construction
    # ------------------------------------------------------------------

    async def filter_collection(
        self,
        filter_mode: str | FilterMode = FilterMode.MUST,
        must: dict[str, FilterValue] | None = None,
        should: dict[str, FilterValue] | None = None,
        must_not: dict[str, FilterValue] | None = None,
        min_should_match: int | None = None,
        max_values: dict[str, int] | None = None,
        ranges: Mapping[str, tuple[int | None, int | None]] | None = None,
        **kwargs: FilterValue,
    ) -> FilterExpression:
        # Redis does not support min_should_match — reject early before the
        # shared helper is invoked.
        if min_should_match is not None:
            raise NotImplementedError(
                "min_should_match is not supported by the Redis vector provider. "
                "Redis FT.SEARCH only supports implicit OR for SHOULD clauses. "
                "Use a different provider or restructure your filter."
            )

        from app.services.vector_db.filters import build_filter_expression

        return build_filter_expression(
            filter_mode,
            must=must,
            should=should,
            must_not=must_not,
            min_should_match=None,
            max_values=max_values, ranges=ranges,
            extra_kwargs=kwargs or None,
            build_conditions=_build_generic_conditions,
        )

    # ------------------------------------------------------------------
    # Data operations — all async
    # ------------------------------------------------------------------

    async def upsert_points(
        self,
        collection_name: str,
        points: list[VectorPoint],
        batch_size: int = 500,
    ) -> None:
        self._assert_connected()
        start = time.perf_counter()
        total = len(points)

        for batch_start in range(0, total, batch_size):
            batch = points[batch_start:batch_start + batch_size]
            pipeline = self.client.pipeline(transaction=False)  # type: ignore
            for point in batch:
                key = self._key(collection_name, point.id)
                fields = vector_point_to_hash_fields(point, self._dense_dtype)
                # HSET key field1 val1 field2 val2 ...
                # Flatten the dict into a positional args list for execute_command.
                flat: list[Any] = []
                for fname, fval in fields.items():
                    flat.append(fname)
                    flat.append(fval)
                pipeline.execute_command("HSET", key, *flat)
            results = await pipeline.execute()
            # Check for per-command errors in the pipeline result
            failed = [
                i for i, r in enumerate(results or [])
                if isinstance(r, Exception)
            ]
            if failed:
                raise RuntimeError(
                    f"Redis pipeline upsert had {len(failed)} failed HSET command(s) "
                    f"in batch starting at index {batch_start}. "
                    f"First error: {results[failed[0]] if results else 'unknown'}"
                )

        elapsed = time.perf_counter() - start
        logger.info(
            f"Upserted {total} points into Redis collection '{collection_name}' "
            f"in {elapsed:.2f}s"
        )

    async def delete_points(
        self,
        collection_name: str,
        filter: FilterExpression,  # noqa: A002 - IVectorDBService's parameter name
        refresh: bool = False,  # noqa: FBT001, FBT002 - IVectorDBService's signature
    ) -> None:
        """Delete points matching *filter* using paged deletes.

        With no array-length condition this re-queries from offset 0 after each
        page: the deleted page is gone, so what was page 2 is now page 1, and
        memory stays bounded by page_size rather than by the matching set.

        Array-length conditions have no RediSearch equivalent, so they are
        peeled off and applied to each page here. That makes some matches
        survive, so the offset-0 shortcut no longer holds and a real cursor is
        needed: it advances past the rows this pass deliberately kept.

        A point that changed since it was read is left alone and read again: it
        may not match any more. One whose own fields do not match, though the
        index found it by them, is somebody else's and stays (``fields_match``).
        """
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

        idx = self._index_name(collection_name)
        base_filter, raw_count_limits = split_values_count_conditions(filter)
        query = filter_expression_to_redis_query(base_filter)
        # Before the first page is read: a clause on a field the index lacks must stop the delete, not shrink it.
        await self._require_indexed(idx, query)
        await self._require_settled(idx, query)
        # Redis hash fields cannot contain dots, so a canonical key like
        # "metadata.x" is stored and echoed back as "metadata_x". Normalise once:
        # looking the value up under the canonical name misses, and a miss reads
        # as zero values, which silently widens the delete.
        count_limits = [
            (key.replace(".", "_"), limit) for key, limit in raw_count_limits
        ]

        total_deleted = stuck = 0
        by_cursor = bool(count_limits)
        while True:
            if by_cursor:
                deleted, left = await self._delete_filtered(collection_name, idx, query, base_filter, count_limits)
                again = deleted > 0
            else:
                deleted, left, by_cursor = await self._delete_all_matching(collection_name, idx, query, base_filter)
                again = by_cursor
            total_deleted += deleted
            stuck = stuck + 1 if left and not deleted else 0
            if stuck == _SETTLE_ATTEMPTS:
                raise RuntimeError(
                    f"Delete on '{collection_name}' left {left} point(s) behind after {total_deleted}: they kept changing"
                )
            if stuck:
                await asyncio.sleep(_SETTLE_DELAY_SECONDS * 2 ** (stuck - 1))
            # The filtered walk passes the points it keeps, so only one that deletes nothing proves that nothing is left.
            if left or again:
                continue
            # A scan that started during the walk (the collection re-created over hashes an asynchronous FT.DROPINDEX DD had not
            # removed yet) can hold matches the pages did not see: once it ends, walk again.
            if not await self._require_settled(idx, query):
                break

        logger.info(
            f"Deleted {total_deleted} points from Redis collection '{collection_name}'"
        )

    async def _delete_unchanged(self, fields: list[str], rows: list[tuple]) -> int:
        """Delete the points of *rows* (key, field values) that still hold the values of *fields* the search read. Returns how many were
        left alone."""
        left = 0
        for start in range(0, len(rows), _DELETE_STEP):
            step = rows[start:start + _DELETE_STEP]
            left += int(await self.client.execute_command(  # type: ignore
                "EVAL", _DELETE_UNCHANGED, len(step), *(key for key, _ in step),
                len(fields), *fields, *(read.get(field) or b"" for _, read in step for field in fields),
            ))
        return left

    async def _delete_all_matching(
        self, collection_name: str, idx: str, query: str, wanted: FilterExpression
    ) -> tuple[int, int, bool]:
        """Delete every document matching *query*. Returns how many it deleted, how many of the last page it left because
        they changed after the search read them, and whether to go on by cursor: the page also held points that do not
        match by their own fields, which every search from the start would show first again.

        Re-queries from offset 0 after each page: the deleted page is gone, so
        what was page 2 is now page 1 and neither memory nor the offset grows
        with the size of the matching set.
        """
        fields = _fields_decided_on(query)
        total_deleted = 0
        while True:
            try:
                raw = await self._ft_query(
                    "FT.SEARCH", idx, query,
                    "RETURN", str(len(fields)), *fields,
                    "LIMIT", "0", str(_DELETE_PAGE_SIZE),
                    *_NO_TIMEOUT,
                )
            except FilterFieldNotIndexed:
                raise
            except Exception as e:
                # Do not swallow: callers treat a returned delete as complete and
                # go on to drop the VRID->doc mapping, which would leave the
                # surviving points orphaned *and* no longer discoverable.
                raise RuntimeError(
                    f"Paged delete on '{collection_name}' aborted after "
                    f"{total_deleted} point(s): FT.SEARCH failed: {e}"
                ) from e

            rows, row_count = parse_search_rows(raw)
            matching = [(key, read) for key, read in rows if fields_match(read, wanted)]
            changed = await self._delete_unchanged(fields, matching)
            total_deleted += len(matching) - changed
            # A row without fields is a point that was rewritten or deleted while the query ran.
            left = row_count - len(rows) + changed
            if len(matching) < len(rows):
                return total_deleted, left, True
            # No short-page exit: only an empty re-query proves nothing is left.
            if left == row_count:
                return total_deleted, left, False

    async def _delete_filtered(
        self, collection_name: str, idx: str, query: str, wanted: FilterExpression, count_limits: list[tuple]
    ) -> tuple[int, int]:
        """Delete matches of *query* that also satisfy *wanted* by their own fields, and the array-length limits. Returns how
        many it deleted, and how many it left because they changed after the search read them.

        Array-length conditions have no RediSearch equivalent, so they are
        applied here and some matches deliberately survive. Survivors rule out
        the re-query-from-0 trick and force a forward cursor, which FT.SEARCH
        cannot give: its offset is capped by MAXSEARCHRESULTS, so a connector
        sharing that many chunks would strand every one of them. FT.AGGREGATE
        carries no such bound.
        """
        fields = _fields_decided_on(query, count_limits)
        load = ["@__key"] + [f"@{field}" for field in fields]
        try:
            raw = await self._ft_query(
                "FT.AGGREGATE", idx, query,
                "LOAD", str(len(load)), *load,
                *_NO_TIMEOUT,
                "WITHCURSOR", "COUNT", str(_DELETE_PAGE_SIZE),
                "MAXIDLE", str(_CURSOR_MAX_IDLE_MS),
            )
        except (FilterFieldNotIndexed, PartialResult):
            raise
        except Exception as e:
            logger.warning(
                f"FT.AGGREGATE cursor unavailable on '{collection_name}' ({error_text(e)}); "
                f"falling back to offset paging, which cannot advance past "
                f"{_MAX_SEARCH_RESULTS} retained matches"
            )
            return await self._delete_filtered_paged(
                collection_name, idx, query, wanted, count_limits
            )

        total_deleted = left = 0
        cursor_id = 0
        try:
            while True:
                rows, cursor_id, unparsed = parse_aggregate_rows(raw)
                matching = [
                    (key, read) for key, read in rows
                    if within_values_count(read, count_limits) and fields_match(read, wanted)
                ]
                changed = await self._delete_unchanged(fields, matching)
                total_deleted += len(matching) - changed
                # A row without fields is a point that was rewritten or deleted while the query ran.
                left += changed + unparsed
                if not cursor_id:
                    break
                raw = await self._read_cursor(idx, cursor_id, _DELETE_PAGE_SIZE)
        except Exception as e:
            if cursor_id:
                with contextlib.suppress(Exception):
                    await self.client.execute_command(  # type: ignore
                        "FT.CURSOR", "DEL", idx, str(cursor_id)
                    )
            raise RuntimeError(
                f"Filtered delete on '{collection_name}' aborted after "
                f"{total_deleted} point(s): {e}"
            ) from e
        return total_deleted, left

    async def _delete_filtered_paged(
        self, collection_name: str, idx: str, query: str, wanted: FilterExpression, count_limits: list[tuple]
    ) -> tuple[int, int]:
        """Offset-paged fallback for a RediSearch without aggregate cursors.

        Bounded by MAXSEARCHRESULTS, so it raises rather than return short.
        """
        fields = _fields_decided_on(query, count_limits)
        total_deleted = left = 0
        offset = 0

        while True:
            if offset + _DELETE_PAGE_SIZE > _MAX_SEARCH_RESULTS:
                # Retained rows mean the cursor cannot be reset to 0. Fail loudly
                # rather than return as if the delete were complete: the caller
                # would go on to drop the mapping rows for points still present.
                raise RuntimeError(
                    f"Paged delete on '{collection_name}' cannot continue past "
                    f"offset {offset}: FT.SEARCH is bounded by MAXSEARCHRESULTS "
                    f"({_MAX_SEARCH_RESULTS}) and {total_deleted} point(s) were "
                    f"deleted so far. Narrow the filter or raise MAXSEARCHRESULTS."
                )
            try:
                raw = await self._ft_query(
                    "FT.SEARCH", idx, query,
                    "RETURN", str(len(fields)), *fields,
                    "LIMIT", str(offset), str(_DELETE_PAGE_SIZE),
                    *_NO_TIMEOUT,
                )
            except FilterFieldNotIndexed:
                raise
            except Exception as e:
                raise RuntimeError(
                    f"Paged delete on '{collection_name}' aborted after "
                    f"{total_deleted} point(s): FT.SEARCH failed: {e}"
                ) from e

            if not raw or not isinstance(raw, (list, tuple)):
                break
            rows, row_count = parse_search_rows(raw)
            if row_count == 0:
                break
            matching = [
                (key, read) for key, read in rows
                if within_values_count(read, count_limits) and fields_match(read, wanted)
            ]
            changed = await self._delete_unchanged(fields, matching)
            deleted = len(matching) - changed
            total_deleted += deleted
            left += changed + row_count - len(rows)

            offset += row_count - deleted  # step over the rows we kept
            if row_count < _DELETE_PAGE_SIZE:
                break
        return total_deleted, left


    async def overwrite_payload(
        self,
        collection_name: str,
        payload: dict,
        points: FilterExpression,
        refresh: bool = False,  # noqa: FBT001, FBT002 - IVectorDBService's signature
    ) -> None:
        if points.is_empty():
            raise ValueError(
                "overwrite_payload called with an empty filter — this would rewrite "
                "every point in the collection. Populate at least one filter "
                "condition (e.g. virtualRecordId)."
            )
        require_filter_org(points)
        keep_org_in_overwrite(payload, points)
        self._assert_connected()
        await self._hset_matching(collection_name, payload, points)

    async def set_payload(
        self,
        collection_name: str,
        payload: dict,
        filter: FilterExpression,  # noqa: A002 - IVectorDBService's parameter name
        refresh: bool = False,  # noqa: FBT001, FBT002 - IVectorDBService's signature
    ) -> None:
        if filter.is_empty():
            raise ValueError(
                "set_payload called with an empty filter — this would update the entire "
                "collection. Populate at least one filter condition (e.g. virtualRecordId)."
            )
        require_filter_org(filter)
        forbid_org_in_payload(payload)
        self._assert_connected()
        await self._hset_matching(collection_name, payload, filter)

    async def update_payload_by_ids(
        self,
        collection_name: str,
        point_ids: list[str],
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
        # HSET on a missing key would create a bare hash; only touch stored points of this org
        # (HGET is nil for a missing key and for another org's point alike).
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for point_id in point_ids:
            pipeline.execute_command("HGET", self._key(collection_name, point_id), "metadata_orgId")
        owners = await pipeline.execute()
        keys = [
            self._key(collection_name, point_id)
            for point_id, owner in zip(point_ids, owners)
            if owner is not None and str(owner.decode() if isinstance(owner, bytes) else owner) == org_id
        ]
        await self._hset_keys(collection_name, payload, keys)

    generation_fence = True

    # One script is one atomic step on the server: the org and the fence are read and the hash written with no other command between.
    # A stored fence that is not a number is an error, not a skip or an overwrite. A missing key and another org's point are left alone (HSET would create a bare hash); a hash without a fence counts as the oldest.
    _FENCED_HSET = (
        "if redis.call('HGET', KEYS[1], 'metadata_orgId') ~= ARGV[2] then return 0 end "
        "local f = redis.call('HGET', KEYS[1], ARGV[3]) "
        "if f then if not tonumber(f) then return redis.error_reply('stored scopeFence is not a number') end "
        "if tonumber(f) > tonumber(ARGV[1]) then return 0 end end "
        "redis.call('HSET', KEYS[1], ARGV[3], ARGV[1], unpack(ARGV, 4)) return 1")

    async def update_payloads_by_ids(self, collection_name: str, updates: Mapping[str, dict], *, org_id: str, **extra: object) -> None:
        """With ``fence=n``: one pipeline of ``_FENCED_HSET`` scripts, one per point. Without a fence it is ``update_payload_by_ids`` for
        each distinct payload."""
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
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for point_id, payload in updates.items():
            flat: list[Any] = []
            for field, value in payload.items():
                flat += [field.replace(".", "_"), coerce_payload_hash_value(value)]
            pipeline.execute_command("EVAL", self._FENCED_HSET, 1, self._key(collection_name, point_id), int(fence), org_id,
                                     SCOPE_FENCE_FIELD, *flat)
        results = await pipeline.execute()
        failed = [r for r in results or [] if isinstance(r, Exception)]
        if failed:
            raise RuntimeError(f"Redis fenced payload write on '{collection_name}' had {len(failed)} failed command(s) of {len(updates)}. "
                               f"First error: {failed[0]}")

    async def _hset_matching(
        self,
        collection_name: str,
        payload: dict,
        filter_expr: FilterExpression,
    ) -> None:
        """Merge ``payload`` into every hash matching ``filter_expr``.

        Redis HSET is inherently a merge, so overwrite and set share one body.
        """
        idx, query = self._index_name(collection_name), filter_expression_to_redis_query(filter_expr)
        while True:
            keys = await self._keys_matching_filter(collection_name, filter_expr)
            await self._hset_keys(collection_name, payload, keys)
            # As in delete_points: a scan that started meanwhile can hold matches the key scan did not see.
            if not await self._require_settled(idx, query):
                break

    async def _hset_keys(self, collection_name: str, payload: dict, keys: list[str]) -> None:
        """Per-command results are checked for the same reason upsert_points
        checks them: a pipeline reports failures per command rather than raising."""
        if not keys:
            return
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for key in keys:
            flat: list[Any] = []
            for field, value in payload.items():
                # ``metadata.x`` → ``metadata_x`` hash-field convention.
                flat.append(field.replace(".", "_"))
                flat.append(coerce_payload_hash_value(value))
            if flat:
                pipeline.execute_command("HSET", key, *flat)
        results = await pipeline.execute()
        failed = [i for i, r in enumerate(results or []) if isinstance(r, Exception)]
        if failed:
            raise RuntimeError(
                f"Redis payload write on '{collection_name}' had {len(failed)} "
                f"failed HSET command(s) of {len(keys)}. "
                f"First error: {results[failed[0]]}"
            )

    async def count_points(self, collection_name: str, count_filter: FilterExpression) -> int:
        self._assert_connected()
        counted = await self._ft_query(
            "FT.SEARCH", self._index_name(collection_name), filter_expression_to_redis_query(count_filter), "NOCONTENT", "LIMIT", "0", "0", *_NO_TIMEOUT,
        )
        if not isinstance(counted, (list, tuple)) or not counted:
            raise PartialResult(f"{collection_name}: unexpected count reply {counted!r}")
        return int(counted[0])

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: str | None = None,
        with_payload: list[str] | None = None,
    ) -> ScrollResult:
        """Return one page of points.

        ``offset`` is the opaque integer cursor returned in the previous
        ``ScrollResult.next_offset``.  Pass ``None`` (or ``"0"``) for the
        first page.

        ``with_payload`` maps to an ``FT.SEARCH RETURN`` clause. Dots become
        underscores because Redis hash field names cannot contain them.

        A point whose own fields do not match (``fields_match``) is left out,
        and so are pages of nothing else: callers take an empty one for the end.
        """
        while True:
            page, left_out = await self._scroll_page(collection_name, scroll_filter, limit, offset, with_payload)
            if page.points or not left_out or page.next_offset is None:
                return page
            offset = page.next_offset

    async def _scroll_page(
        self, collection_name: str, scroll_filter: FilterExpression, limit: int, offset: str | None,
        with_payload: list[str] | None,
    ) -> tuple[ScrollResult, int]:
        """The page of ``scroll`` at *offset*, and how many points it leaves out."""
        self._assert_connected()
        query = filter_expression_to_redis_query(scroll_filter)
        idx = self._index_name(collection_name)

        int_offset = 0
        if offset is not None:
            try:
                int_offset = int(offset)
            except (ValueError, TypeError):
                int_offset = 0

        # FT.SEARCH refuses offsets past MAXSEARCHRESULTS (10k by default), and its pages of an unsorted match set can repeat and skip
        # points (the order of a LIMIT without SORTBY is not guaranteed, and it moved with other indexes' writes on a shared server). A
        # match set larger than the window is therefore read by one cursor, start to end (FT.AGGREGATE ... WITHCURSOR, no offset
        # bound), and so is every page the cursor already left a place for.
        cached = self._cursor_cache().get((idx, query))
        if int_offset >= _MAX_SEARCH_RESULTS or (cached is not None and cached[0] == int_offset):
            try:
                return await self._scroll_past_window(collection_name, idx, query, int_offset, limit, with_payload, scroll_filter)
            except FilterFieldNotIndexed:
                raise
            except Exception as e:
                raise ScrollWindowExceededError(
                    f"Scroll of '{collection_name}' reached the RediSearch result ceiling at offset {int_offset} "
                    f"(MAXSEARCHRESULTS) and FT.AGGREGATE could not continue it: {e}"
                ) from e

        # With ON HASH and no RETURN/NOCONTENT clause, FT.SEARCH returns all
        # hash fields for each matching document.  dense_embedding is skipped
        # by decode_hash_doc since it's a binary blob with no payload value.
        asked = [key.replace(".", "_") for key in with_payload or ()]
        return_fields = _with_fields_of(query, asked)
        if return_fields:
            raw = await self._ft_query(
                "FT.SEARCH", idx, query,
                "RETURN", str(len(return_fields)), *return_fields,
                "LIMIT", str(int_offset), str(limit),
                *_NO_TIMEOUT,
            )
        else:
            raw = await self._ft_query(
                "FT.SEARCH", idx, query,
                "LIMIT", str(int_offset), str(limit),
                *_NO_TIMEOUT,
            )

        if int_offset == 0 and isinstance(raw, (list, tuple)) and raw and str(raw[0]).isdigit() and int(raw[0]) > _MAX_SEARCH_RESULTS:
            try:
                return await self._scroll_past_window(collection_name, idx, query, 0, limit, with_payload, scroll_filter)
            except FilterFieldNotIndexed:
                raise
            except Exception as e:
                raise ScrollWindowExceededError(
                    f"Scroll of '{collection_name}' has more than {_MAX_SEARCH_RESULTS} matches and FT.AGGREGATE could not read it: {e}"
                ) from e

        points: list[VectorPoint] = []
        total_count = 0
        returned_docs = 0
        left_out = 0
        if raw and isinstance(raw, (list, tuple)) and len(raw) > 1:
            try:
                total_count = int(raw[0])
            except (TypeError, ValueError):
                total_count = 0

            items = list(raw[1:])
            i = 0
            while i < len(items) - 1:
                key = items[i]
                fields_list = items[i + 1]
                i += 2
                returned_docs += 1
                if not isinstance(fields_list, (list, tuple)):
                    continue
                try:
                    from app.services.vector_db.redis.utils import _parse_fields_list
                    doc = decode_hash_doc(_parse_fields_list(fields_list))
                    if not fields_match(doc, scroll_filter):
                        left_out += 1
                        continue
                    if asked:
                        doc = {name: doc[name] for name in asked if name in doc}
                    point_id = (
                        key.decode() if isinstance(key, bytes) else key
                    ).split(":")[-1]
                    points.append(
                        VectorPoint(
                            id=point_id,
                            payload=hash_doc_to_payload(doc),
                        )
                    )
                except Exception:
                    pass

        # LIMIT offset is the result-set position Redis already walked, not
        # how many documents we managed to decode.
        next_page_start = int_offset + returned_docs
        more_available = next_page_start < total_count

        next_offset: str | None = str(next_page_start) if more_available else None
        return ScrollResult(points=points, next_offset=next_offset), left_out

    async def _scroll_past_window(
        self, collection_name: str, idx: str, query: str, offset: int, limit: int, with_payload: list[str] | None,
        scroll_filter: FilterExpression,
    ) -> tuple[ScrollResult, int]:
        """One page at *offset* (past MAXSEARCHRESULTS) through ``FT.AGGREGATE ... WITHCURSOR``: the keys of the page, then their fields.
        A cursor is not bounded by the offset cap (``LIMIT`` is). The order is the index's, the same as the pages before the window, so the
        position is a cursor that survives a call: the cursor the last page left is kept for the page that follows it, and any other
        offset reads and drops the rows before it."""
        keys = await self._cursor_keys(idx, query, offset, limit)
        total = await self._ft_query("FT.SEARCH", idx, query, "NOCONTENT", "LIMIT", "0", "0", *_NO_TIMEOUT)
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        asked = [key.replace(".", "_") for key in with_payload or ()]
        wanted = _with_fields_of(query, asked)
        for key in keys:
            if wanted:
                pipeline.execute_command("HMGET", key, *wanted)
            else:
                pipeline.execute_command("HGETALL", key)
        replies = await pipeline.execute()
        points: list[VectorPoint] = []
        left_out = 0
        for key, reply in zip(keys, replies):
            if isinstance(reply, Exception):
                raise reply
            if wanted:
                doc = decode_hash_doc({name: value for name, value in zip(wanted, reply) if value is not None})
            else:
                doc = decode_hash_doc(reply)
            if not fields_match(doc, scroll_filter):
                left_out += 1
                continue
            if asked:
                doc = {name: doc[name] for name in asked if name in doc}
            if doc:
                points.append(VectorPoint(id=key.split(":")[-1], payload=hash_doc_to_payload(doc)))
        nxt = offset + len(keys)
        more = len(keys) == limit and nxt < int(total[0])
        return ScrollResult(points=points, next_offset=str(nxt) if more else None), left_out

    def _cursor_cache(self) -> dict[tuple[str, str], tuple[int, int]]:
        return self.__dict__.setdefault("_scroll_cursors", {})

    async def _cursor_keys(self, idx: str, query: str, offset: int, limit: int) -> list[str]:
        """The document keys at positions ``offset`` .. ``offset + limit`` of the query's match set, by cursor."""
        cache = self._cursor_cache()
        cached = cache.pop((idx, query), None)
        cursor, position = 0, 0
        raw = None
        if cached is not None and cached[0] == offset:
            cursor, position = cached[1], offset
            try:
                raw = await self._read_cursor(idx, cursor, limit)
            except Exception:  # expired or evicted: read again from the start
                cursor, position, raw = 0, 0, None
        elif cached is not None:
            with contextlib.suppress(Exception):
                await self.client.execute_command("FT.CURSOR", "DEL", idx, cached[1])  # type: ignore
        keys: list[str] = []
        try:
            while True:
                if raw is None:
                    raw = await self._ft_query(
                        "FT.AGGREGATE", idx, query, "LOAD", "1", "@__key", *_NO_TIMEOUT,
                        "WITHCURSOR", "COUNT", str(max(1, min(_SCROLL_CURSOR_COUNT, offset or limit))), "MAXIDLE", str(_CURSOR_MAX_IDLE_MS),
                    )
                rows, cursor, _ = parse_aggregate_rows(raw)
                for key, _fields in rows:
                    if position >= offset and len(keys) < limit:
                        keys.append(key.decode() if isinstance(key, bytes) else key)
                    position += 1
                if len(keys) >= limit or not cursor:
                    break
                raw = await self._read_cursor(
                    idx, cursor, min(_SCROLL_CURSOR_COUNT, offset - position) if position < offset else limit,
                )
        except BaseException:
            if cursor:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.client.execute_command("FT.CURSOR", "DEL", idx, cursor))  # type: ignore
            raise
        if cursor and len(keys) >= limit and position == offset + len(keys):
            cache[(idx, query)] = (position, cursor)
            while len(cache) > _SCROLL_CURSORS_KEPT:
                (evicted_idx, _), (_, evicted) = next(iter(cache.items()))
                del cache[next(iter(cache))]
                with contextlib.suppress(Exception):
                    await self.client.execute_command("FT.CURSOR", "DEL", evicted_idx, evicted)  # type: ignore
        elif cursor:
            with contextlib.suppress(Exception):
                await self.client.execute_command("FT.CURSOR", "DEL", idx, cursor)  # type: ignore
        return keys

    def scroll_offset_after_delete(
        self, next_offset: str | None, deleted: int,
    ) -> str | None:
        # next_offset is an FT.SEARCH LIMIT position; deleting points already
        # read moves every later match that many places earlier.
        if next_offset is None or deleted <= 0:
            return next_offset
        try:
            return str(max(0, int(next_offset) - deleted))
        except (TypeError, ValueError):
            return next_offset

    async def scroll_with_vectors(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: str | None = None,
    ) -> ScrollResult:
        """``scroll`` plus each point's stored ``dense_embedding`` (one pipelined ``HGET`` per point, decoded with the index's dtype).

        The whole match set comes back in **one** query (one snapshot, no paging: the pages of an unsorted match set can repeat and skip
        points), so *limit* is not a page size here and ``next_offset`` is always None. A match set larger than one query can return
        (``MAXSEARCHRESULTS``, 10,000) raises ``VectorsNotFetchable``: the caller embeds instead of moving points.
        """
        if offset:
            return ScrollResult(points=[], next_offset=None)  # everything came with the first call
        idx = self._index_name(collection_name)
        counted = await self._ft_query(
            "FT.SEARCH", idx, filter_expression_to_redis_query(scroll_filter), "NOCONTENT", "LIMIT", "0", "0", *_NO_TIMEOUT,
        )
        total = int(counted[0]) if isinstance(counted, (list, tuple)) and counted else 0
        if total == 0:
            return ScrollResult(points=[], next_offset=None)
        if total > _MAX_SEARCH_RESULTS:
            raise VectorsNotFetchable(f"'{collection_name}': {total} matches, more than one query returns ({_MAX_SEARCH_RESULTS})")
        page = await self.scroll(collection_name, scroll_filter, total, None)
        page.next_offset = None
        if not page.points:
            return page
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for point in page.points:
            pipeline.execute_command("HGET", self._key(collection_name, point.id), "dense_embedding")
        replies = await pipeline.execute()
        for point, reply in zip(page.points, replies):
            if isinstance(reply, Exception):
                raise reply
            point.dense_vector = bytes_to_vector(reply, self._dense_dtype) if reply else None
        return page

    async def retrieve_points(
        self,
        collection_name: str,
        ids: list[str],
    ) -> list[VectorPoint]:
        self._assert_connected()
        if not ids:
            return []
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for point_id in ids:
            pipeline.execute_command("HGETALL", self._key(collection_name, point_id))
        replies = await pipeline.execute()
        points: list[VectorPoint] = []
        for point_id, reply in zip(ids, replies):
            if isinstance(reply, Exception):
                raise reply
            doc = decode_hash_doc(reply)
            if doc:
                points.append(VectorPoint(id=point_id, payload=hash_doc_to_payload(doc)))
        return points

    async def existing_point_ids(self, collection_name: str, ids: list[str]) -> set[str]:
        self._assert_connected()
        if not ids:
            return set()
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for point_id in ids:
            pipeline.execute_command("EXISTS", self._key(collection_name, point_id))
        replies = await pipeline.execute()
        found: set[str] = set()
        for point_id, reply in zip(ids, replies):
            if isinstance(reply, Exception):
                raise reply
            if reply:
                found.add(point_id)
        return found

    async def query_nearest_points(
        self,
        collection_name: str,
        requests: list[HybridSearchRequest],
    ) -> list[list[SearchResult]]:
        self._assert_connected()
        idx = self._index_name(collection_name)
        # Bound the fan-out: one request per agent source means a wide query
        # would otherwise issue unbounded concurrent searches.
        semaphore = asyncio.Semaphore(self._max_concurrent_searches)
        slots = self._search_slots.get()

        async def _bounded(req: HybridSearchRequest) -> list[SearchResult]:
            async with semaphore, slots:
                return await self._run_single_hybrid_query(idx, collection_name, req)

        return await _all_or_cancel(*[_bounded(r) for r in requests])

    # ------------------------------------------------------------------
    # Internal query helpers
    # ------------------------------------------------------------------

    async def _run_single_hybrid_query(
        self,
        idx: str,
        collection_name: str,
        req: HybridSearchRequest,
    ) -> list[SearchResult]:
        """One search; with a scope filter, until ``req.limit`` points pass the exact rule or the candidates run out.

        The query is already narrowed by the scope filter, but a tag query compares without case (and the connectors it excludes were read just
        before): a point it returns that the exact rule refuses is dropped (:meth:`_exact_scope`). Dropping after the limit was applied would
        leave fewer than ``limit`` points although the next candidates are valid, so a search that lost points asks for twice as many, up to
        ``MAX_SCOPE_CANDIDATES``, and keeps the first ``limit`` that pass."""
        if req.scope_filter is None:
            return await self._search_once(idx, collection_name, req, req.limit)
        asked = req.limit
        while True:
            # A candidate set the loop widens past is not the answer: only the returned one's cut is published.
            with degraded_notice.held() as noted:
                found = await self._search_once(idx, collection_name, req, asked)
            kept = self._exact_scope(req, found, count=False)
            if len(kept) >= req.limit or len(found) < asked or asked >= MAX_SCOPE_CANDIDATES:
                for reason in noted:
                    degraded_notice.note(reason)
                if len(kept) != len(found):      # counted once, on the answer that is returned, not on every widening
                    platform_events.emit("permission.scope_prefilter.dropped", store="redis", count=len(found) - len(kept))
                if len(kept) < req.limit and len(found) >= asked:      # the candidates ran into the cap, not out: an answer that may be short
                    platform_events.emit("permission.scope_prefilter.capped", store="redis")
                    logger.warning("scoped Redis search asked for %d candidates, %d passed the exact rule, %d wanted: the answer may be short",
                                   asked, len(kept), req.limit)
                return kept[: req.limit]
            asked = min(asked * 2, MAX_SCOPE_CANDIDATES)

    async def _search_once(
        self,
        idx: str,
        collection_name: str,
        req: HybridSearchRequest,
        limit: int,
    ) -> list[SearchResult]:
        """Search for ``limit`` points (a lexical and a KNN ``FT.SEARCH``, fused by RRF) and return SearchResult list.

        When ``dense_query`` is None the caller expects text-only search
        (e.g. no embedding model configured).  All other errors propagate so
        callers are aware of real failures rather than silently getting empty
        results.
        """
        if self.client is None:
            return []

        filter_query = ""
        held: frozenset[str] = frozenset()
        if req.filter is not None and not req.filter.is_empty():
            filter_query = filter_expression_to_redis_query(req.filter)
        if req.scope_filter is not None:
            held = await self._connectors_held(idx, req.scope_filter)
            scope = await self._scope_query(idx, req.scope_filter, held)
            filter_query = scope if filter_query in ("", "*") else f"({filter_query}) {scope}"      # ANDed with the request's own filter, never in its place

        text_query = redisearch_any_term_query(req.text_query or "")
        search_query = _combine_text_and_filter(text_query, filter_query)
        # Same typed refusal as the FT.SEARCH paths (the server would also error here, but with a message only).
        await self._require_indexed(idx, search_query, filter_query)
        await self._require_complete_for_read(idx, search_query, filter_query)

        scorer: tuple[str, ...] = ()
        if text_query and is_filtered(req):
            weights = await self._word_weights(idx, req, filter_query, held)
            search_query, scorer = weighted_terms_query(weights, filter_query), ("SCORER", "DISMAX")

        # What each leg's replies said: a leg the server cut short (its TIMEOUT, or another limit) answered with part of its matches, maybe none.
        cut: dict[str, str] = {}

        def _heard(leg: str, reply: Any) -> None:  # noqa: ANN401
            # A leg read again for a tie answers from its last reply alone, so an earlier reply's cut does not outlive it.
            cut.pop(leg, None)
            if reason := ft_search_cut(reply):
                cut[leg] = reason

        if req.dense_query is None:
            found = await read_leg(lambda size: self._text_only_search(idx, search_query, size, *scorer, heard=partial(_heard, "text")), limit)
            return self._flag_cut(found, cut, decisive="text")

        # The legs are searched apart and fused here, not by FT.HYBRID: inside a leg Redis ranks equal scores by where it holds the points,
        # and a point's rank in a leg sets its fused score, so two copies of one corpus would answer differently.
        vec_bytes = vector_to_bytes(req.dense_query, self._dense_dtype)
        knn_filter = "*" if filter_query in ("", "*") else f"({filter_query})"      # the same filter as the lexical leg: org isolation on both
        # ADHOC_BF: brute force over the points the filter admits, never the HNSW walk the engine may pick for a wide filter.
        policy = " HYBRID_POLICY ADHOC_BF" if req.exact else ""
        knn_query = f"{knn_filter}=>[KNN $k @dense_embedding $vec{policy} AS {_KNN_DISTANCE}]"

        async def _keys(leg: str, cmd: list[Any], field: str | None = None) -> list[tuple[str, float]]:
            try:
                reply = await self._bounded_search(*cmd)
            except ResponseError as e:
                await self._refuse_if_unknown_field(idx, e, search_query, filter_query)
                raise
            _heard(leg, reply)
            return parse_ft_scored_keys(reply, field)

        async def _lexical(size: int) -> list[tuple[str, float]]:
            return await _keys("lexical", ["FT.SEARCH", idx, search_query, *_DIALECT, *scorer, "WITHSCORES", "NOCONTENT",
                                           "LIMIT", "0", str(size)])

        async def _dense(size: int) -> list[tuple[str, float]]:
            return await _keys("dense", ["FT.SEARCH", idx, knn_query, *_DIALECT, "RETURN", "1", _KNN_DISTANCE, "SORTBY", _KNN_DISTANCE, "ASC",
                                         "LIMIT", "0", str(size), "PARAMS", "4", "k", str(size), "vec", vec_bytes], _KNN_DISTANCE)

        # A request without words has no lexical leg: every point would tie on it.
        fetches = [_lexical, _dense] if text_query else [_dense]
        # The KNN beam is max(EF_RUNTIME, K): K keeps the window a dense-only query had, the fusion cuts to ``limit``.
        depth = max(limit * 2, 20)
        pair = {"score": lambda p: p[1], "ident": lambda p: p[0]}
        answers = await _all_or_cancel(*(read_leg(fetch, depth, **pair) for fetch in fetches))
        if req.exact and "dense" in cut:
            # A cut brute-force leg ranked only part of the admitted points: no exact answer, so none (the lexical leg's cut
            # leaves the dense order exact and is flagged as for any search).
            raise ExactSearchRefused(f"exact search on {collection_name} was cut short ({cut['dense']})", reason=EXACT_BUSY)
        await self._confirm_complete_after_read(idx, search_query, filter_query)
        key_score_pairs = rrf([[key for key, _ in answer] for answer in answers], limit, _RRF_CONSTANT)

        if not key_score_pairs:
            return self._flag_cut([], cut, decisive="dense")

        if not req.with_payload and req.scope_filter is None:
            return self._flag_cut([
                SearchResult(
                    id=key.rsplit(":", 1)[-1] if ":" in key else key,
                    score=score,
                )
                for key, score in key_score_pairs
            ], cut, decisive="dense")

        # Pipeline HGETALL for each key to retrieve full document payload.
        # All fields including dynamic metadata_* keys are returned in one shot.
        pipeline = self.client.pipeline(transaction=False)  # type: ignore
        for key, _ in key_score_pairs:
            pipeline.hgetall(key)
        hash_docs = await pipeline.execute()

        results: list[SearchResult] = []
        for (key, score), raw_doc in zip(key_score_pairs, hash_docs or []):
            point_id = key.rsplit(":", 1)[-1] if ":" in key else key
            doc = decode_hash_doc(raw_doc)
            payload = hash_doc_to_payload(doc)
            results.append(SearchResult(id=point_id, score=score, payload=payload))

        return self._flag_cut(results, cut, decisive="dense")

    async def _word_weights(self, idx: str, req: HybridSearchRequest, filter_query: str, held: frozenset[str]) -> dict[str, float]:
        """Each query word's IDF over the points the search may read (:mod:`readable_idf`): one count per word and one of the points."""
        counted = established(req)
        if counted.scope_filter is not None:
            scope = await self._scope_query(idx, counted.scope_filter, held, exclude_all=True)
            own = "" if req.filter is None or req.filter.is_empty() else filter_expression_to_redis_query(req.filter)
            filter_query = scope if own in ("", "*") else f"({own}) {scope}"
        words = query_words(req.text_query or "")
        gate = asyncio.Semaphore(_COUNTS_AT_ONCE)

        async def _count(query: str) -> int:
            async with gate:
                reply = await self._ft_query("FT.SEARCH", idx, query, "NOCONTENT", "LIMIT", "0", "0", bounded=True)
            if reason := ft_search_cut(reply):
                degraded_notice.note(reason)
            return ft_search_total(reply)

        points, *holding = await _all_or_cancel(
            _count(filter_query), *(_count(f"({filter_query}) ({escape_redisearch_text(word)})") for word in words))
        return {word: idf(points, count) for word, count in zip(words, holding, strict=True)}

    @staticmethod
    def _flag_cut(results: list[SearchResult], cut: dict[str, str], *, decisive: str) -> list[SearchResult]:
        """The provider contract for a search answered from part of its legs' matches: the hits are kept, each carries the reason of the leg
        that sees every candidate (``decisive``: the KNN leg, or the text leg of a search without a vector) or else of the leg that was cut,
        and every leg's reason is noted, so an answer left empty by the cut is flagged too. Raising instead would fail every other query of
        the batch with it (one ``query_nearest_points`` call answers or fails as a whole), though their answers are usable."""
        if not cut:
            return results
        for reason in sorted(set(cut.values())):
            degraded_notice.note(reason)
        reason = cut.get(decisive) or next(iter(cut.values()))
        logger.warning("redis_search.cut", extra={"legs_cut": ",".join(sorted(cut)), "reason": reason, "hits": len(results)})
        return [replace(r, degraded=reason) for r in results]

    @staticmethod
    def _exact_scope(req: HybridSearchRequest, results: list[SearchResult], *, count: bool = True) -> list[SearchResult]:
        """What the scope filter admits, decided again on the points themselves with the exact rule (case-sensitive ids, the connectors the point
        holds now). The query already narrowed the search, but a tag query compares without case and the connectors it excludes were read just
        before the search: a point it let through that the rule refuses is dropped and counted, so the answer never holds more than the rule admits."""
        if req.scope_filter is None:
            return results
        node = sx.admits(req.scope_filter)
        kept = [r for r in results if sx.evaluate(node, r.payload)]
        if count and len(kept) != len(results):
            platform_events.emit("permission.scope_prefilter.dropped", store="redis", count=len(results) - len(kept))
        return kept if req.with_payload else [replace(r, payload={}) for r in kept]

    async def _connectors_held(self, idx: str, flt: ScopeFilter) -> frozenset[str]:
        """The connectors the index holds; none for a filter that can match nothing, which needs no list."""
        if sx.admits(flt) == sx.FALSE:
            return frozenset()
        held = await self.client.execute_command("FT.TAGVALS", idx, CONNECTOR_IDS_FIELD)  # type: ignore
        return frozenset(v.decode() if isinstance(v, bytes) else str(v) for v in held)

    async def _scope_query(self, idx: str, flt: ScopeFilter, held: frozenset[str], *, exclude_all: bool = False) -> str:
        """The scope filter as an FT query. "Every connector is current" needs the connectors the index holds that are not (RediSearch can only
        exclude values): ``held`` is read with ``FT.TAGVALS`` just before the search. A connector that first appears in between could be missed; the
        post-check still applies."""
        sx.check_size(flt, "Redis")
        refuse_unsafe_ids(flt)
        node = sx.admits(flt)
        # With a case-sensitive ``pathIds`` the query carries the excluded and pending scopes. Without it they are left out and enforced by the exact
        # check on the points the query returns: a case-insensitive tag query would drop a point that stores ``X`` for an excluded ``x``. Blocked
        # connectors are always left to the exact check (``connectorIds`` is not case-sensitive in the indexes that exist).
        # shortcut: on an index with case-insensitive tags, blocked (always) and pending (and excluded) are filtered after top-k, a recall cost the
        # widening loop covers; it goes away when the index is rebuilt with CASESENSITIVE tags (blocked stays: connectorIds is not case-sensitive)
        leave_out = [sx.Has(CONNECTOR_IDS_FIELD, tuple(sorted(flt.blocked)))]
        if PATH_IDS_FIELD not in await self._case_sensitive_fields(idx):      # an index from before the scope tags were case-sensitive
            leave_out += [sx.Has(PATH_IDS_FIELD, tuple(sorted(flt.excluded))), sx.Has(PATH_IDS_FIELD, tuple(sorted(flt.pending)))]
        # ``exclude_all``: for a count, which no exact check follows. It must leave out every excluded point, and may leave out a few more.
        if not exclude_all:
            node = sx.relax(node, leave_out)
        outside: dict[str, tuple[str, ...]] = {}
        if node != sx.FALSE:
            stale = tuple(sorted(held - flt.current))
            if len(stale) > sx.MAX_IDS["Redis"]:
                raise ScopeFilterTooLarge(f"Redis: the index holds more than {sx.MAX_IDS['Redis']} connectors outside the filter")
            outside[CONNECTOR_IDS_FIELD] = stale
        return scope_query(node, outside)

    async def _case_sensitive_fields(self, idx: str) -> frozenset[str]:
        """The TAG fields of the index declared ``CASESENSITIVE`` (read from ``FT.INFO``, kept for a minute; unreadable means none)."""
        cache: dict[str, tuple[float, frozenset[str]]] = self.__dict__.setdefault("_case_fields", {})
        hit = cache.get(idx)
        now = time.monotonic()
        if hit is not None and hit[0] > now:
            return hit[1]
        found: set[str] = set()
        try:
            attributes = _parse_ft_info(await self.client.execute_command("FT.INFO", idx)).get("attributes") or []  # type: ignore
            for attribute in attributes:
                tokens = [t.decode() if isinstance(t, bytes) else str(t) for t in attribute]
                if "CASESENSITIVE" in tokens and "identifier" in tokens:
                    found.add(tokens[tokens.index("identifier") + 1])
        except Exception:
            found = set()
        cache[idx] = (now + 60.0, frozenset(found))
        return cache[idx][1]

    async def _text_only_search(
        self, idx: str, query: str, limit: int, *scorer: str, heard: Callable[[Any], None] | None = None,
    ) -> list[SearchResult]:
        """Text-only FT.SEARCH — used only when no dense query is provided.

        With ON HASH and no RETURN clause, all hash fields are returned by
        default. ``parse_ft_search_reply`` handles the flat field list and
        ignores the binary ``dense_embedding`` blob via ``decode_hash_doc``.
        ``heard`` is given the raw reply, so the caller can read its warnings.
        """
        raw = await self._ft_query(
            "FT.SEARCH", idx, query or "*",
            *scorer, "WITHSCORES", "LIMIT", "0", str(limit),
            bounded=True,
        )
        if heard is not None:
            heard(raw)
        # Real scores, so only points that really tie are put in id order; the rest keep their relevance order.
        return stable_ties(parse_ft_search_reply(raw, with_scores=True))

    async def _keys_matching_filter(
        self, collection_name: str, filter_expr: FilterExpression
    ) -> list[bytes]:
        """Return all Redis keys in a collection matching a filter expression, waiting briefly for an index
        still settling after a write: a scan that finds fewer than it counted is read again, and raises only
        when it stays short. Callers such as the scope back-fill do not retry, so a short scan would cost them
        the record."""
        delay = _SETTLE_DELAY_SECONDS
        for attempt in range(_SETTLE_ATTEMPTS):
            keys, total = await self._scan_matching_keys(collection_name, filter_expr)
            if len(keys) >= total:
                return keys
            if attempt + 1 < _SETTLE_ATTEMPTS:
                await asyncio.sleep(delay)
                delay *= 2
        raise RuntimeError(f"Key lookup on '{collection_name}' returned {len(keys)} of {total} counted key(s)")

    async def _scan_matching_keys(
        self, collection_name: str, filter_expr: FilterExpression
    ) -> tuple[list[bytes], int]:
        """The keys a scan finds and the number a count query reported for the same filter.

        Read through an aggregate cursor, not ``FT.SEARCH ... LIMIT offset``: an unsorted offset page is not
        stable across calls (documents still settling in the index move between pages), so a page-by-page
        scan repeats some keys and misses others, and a payload write would then skip the missed points.
        A cursor can still repeat a key, so keys are de-duplicated, and a scan that ends with fewer distinct
        keys than a count query reported for the same filter raises instead of answering with a part. The
        count is a separate ``FT.SEARCH ... LIMIT 0 0``: the first integer of an aggregate reply is not
        defined as the number of matches. Documents may change between the two calls, so only a scan that
        finds fewer than counted is short.
        """
        idx = self._index_name(collection_name)
        query = filter_expression_to_redis_query(filter_expr)
        await self._require_indexed(idx, query)
        await self._require_settled(idx, query)

        found: dict[bytes, None] = {}
        total = 0
        cursor = 0
        try:
            counted = await self._ft_query(
                "FT.SEARCH", idx, query, "NOCONTENT", "LIMIT", "0", "0", *_NO_TIMEOUT,
            )
            if not isinstance(counted, (list, tuple)) or not counted:
                raise RuntimeError(f"unexpected count reply {counted!r}")
            total = int(counted[0])
            reply = await self._ft_query(
                "FT.AGGREGATE", idx, query, "LOAD", "1", "@__key",
                "WITHCURSOR", "COUNT", "1000", *_NO_TIMEOUT,
            )
            while True:
                if not isinstance(reply, (list, tuple)) or len(reply) != 2:
                    raise RuntimeError(f"unexpected reply {reply!r}")
                rows, cursor = reply
                for row in rows[1:]:
                    fields = dict(zip(row[::2], row[1::2]))
                    key = fields.get(b"__key") or fields.get("__key")
                    if key is not None:
                        found[key if isinstance(key, bytes) else key.encode()] = None
                if not cursor:
                    break
                reply = await self._read_cursor(idx, cursor, 1000)
        except asyncio.CancelledError:
            # Not an Exception: a cancelled scan would leave its cursor open until the server expires it,
            # and cursors are limited per shard. The delete itself is shielded from the cancellation.
            if cursor:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.client.execute_command("FT.CURSOR", "DEL", idx, cursor))  # type: ignore
            raise
        except FilterFieldNotIndexed:
            raise
        except Exception as e:
            if cursor:
                with contextlib.suppress(Exception):  # best effort; the cursor expires on its own
                    await self.client.execute_command("FT.CURSOR", "DEL", idx, cursor)  # type: ignore
            # A partial key list would silently update only some of a VRID's
            # chunks while reporting success.
            raise RuntimeError(
                f"Key lookup on '{collection_name}' failed after {len(found)} key(s): {e}"
            ) from e

        return list(found), total

    # ------------------------------------------------------------------
    # Query guards
    # ------------------------------------------------------------------

    @property
    def _schema_fields(self) -> dict[str, frozenset[str]]:
        """index name → the fields of its schema (FT.INFO), dropped when this process creates, alters or drops the index."""
        return self.__dict__.setdefault("_schema_cache", {})

    async def _read_index(self, idx: str) -> tuple[frozenset[str], float | None, bool] | None:
        """``FT.INFO`` of the index as (schema fields, percent indexed, still back-filling); None when the index does not exist.

        A reply with no schema attribute, or with no way to tell whether it is still indexing, is an error: the caller would
        refuse everything, or trust a search that may be missing documents.
        """
        try:
            raw = await self.client.execute_command("FT.INFO", idx)  # type: ignore
        except Exception as e:
            if _is_unknown_index_error(e):
                return None
            raise
        info = _parse_ft_info(raw)
        names: set[str] = set()
        for attribute in info.get("attributes") or []:
            tokens = [t.decode() if isinstance(t, bytes) else str(t) for t in attribute]
            for key in ("attribute", "identifier"):
                if key in tokens[:-1]:
                    names.add(tokens[tokens.index(key) + 1])
        if not names:
            raise RuntimeError(f"Redis index '{idx}': FT.INFO reply carries no schema attributes")
        try:
            percent = float(info["percent_indexed"])
            indexing = int(info["indexing"])
        except (KeyError, TypeError, ValueError) as e:
            raise RuntimeError(f"Redis index '{idx}': FT.INFO reply does not say whether the index is still indexing") from e
        fields = frozenset(names)
        self._schema_fields[idx] = fields
        return fields, percent, bool(indexing) or percent < 1.0

    async def _indexed_fields(self, idx: str, *, refresh: bool = False) -> frozenset[str] | None:
        """The fields of the index's schema, or None when the index does not exist.

        Kept until this process creates, alters or drops the index. Another process can alter it too, so a
        field missing from the kept copy is looked up again before it is refused (`_require_indexed`).
        """
        known = None if refresh else self._schema_fields.get(idx)
        if known is not None:
            return known
        read = await self._read_index(idx)
        return None if read is None else read[0]

    @staticmethod
    def _complete_key(idx: str) -> str:
        """The set beside the index (``<index>.complete_fields``) of the fields an idle FT.INFO showed in its schema. No ``:``: a
        document key is ``<collection>:<id>`` and a collection name is ``[a-z0-9_]``, so it is never a document's key or under a prefix."""
        return f"{idx}.complete_fields"

    async def _note_complete_fields(self, idx: str) -> bool:
        """An idle FT.INFO reply proves every field in its schema fully indexed. Read and recorded in one script, so a drop and
        re-create of the index in between cannot make the old schema vouch for the new index. A field does not become incomplete
        again until the index is dropped (create_collection and delete_collection clear the set) or the server restarts (the set
        is only read back in the run that recorded it)."""
        return bool(await self.client.execute_command("EVAL", _NOTE_COMPLETE_FIELDS, "1", self._complete_key(idx), idx))  # type: ignore

    async def _complete_fields(self, idx: str) -> frozenset[str]:
        raw = await self.client.execute_command("EVAL", _COMPLETE_FIELDS, "1", self._complete_key(idx))  # type: ignore
        return frozenset(m.decode() if isinstance(m, bytes) else str(m) for m in raw or ())

    async def _require_settled(self, idx: str, query: str) -> bool:
        """Hold a delete or payload write until the fields its filter names are fully indexed (:class:`IndexBackfilling` after the bound).

        ``FT.CREATE`` over stored hashes and an ``FT.ALTER`` that adds a field return at once and index the stored documents in the
        background (minutes on a large collection); until then a field matches only the documents reached, so a write built on it
        would leave some behind. FT.INFO does not say which fields are being filled, so a field counts as complete only once some
        process saw it in the schema of an idle index (:meth:`_note_complete_fields`, also called by create_index before its ALTER).
        Proof, not a record of work in flight: no interleaving of processes, lost reply or clock can make a field being filled look
        complete. A write that names only complete fields runs during a scan; one that names any other field waits inside this call,
        polling ``FT.INFO``, for at most ``REDIS_VECTOR_BACKFILL_WAIT_SECONDS`` (a wait is not a failed delivery), then raises.
        Returns whether it waited: the scan it waited for may have indexed matches the caller has not seen yet.
        """
        named = query_fields(query)
        deadline = time.monotonic() + _backfill_wait_seconds()
        waited = False
        while True:
            read = await self._read_index(idx)
            if read is None:
                return waited
            # The script reads FT.INFO again: an index re-created in between is busy there, and its answer decides.
            if not read[2] and await self._note_complete_fields(idx):
                return waited
            if named <= await self._complete_fields(idx):
                return waited
            if time.monotonic() >= deadline:
                raise IndexBackfilling(idx, read[1])
            waited = True
            await asyncio.sleep(_BACKFILL_POLL_SECONDS)

    async def _require_complete_for_read(self, idx: str, *queries: str) -> None:
        """Refuse a read that filters on a field of ``_READ_NEEDS_COMPLETE_FIELDS`` before the index has finished filling it
        (:class:`IndexBackfilling`, at once: a request does not wait out a scan). The completeness proof is `_require_settled`'s."""
        named = frozenset().union(*(query_fields(q) for q in queries)) & _READ_NEEDS_COMPLETE_FIELDS
        if not named:
            return
        read = await self._read_index(idx)
        if read is None:
            return
        if not read[2] and await self._note_complete_fields(idx):
            return
        if named <= await self._complete_fields(idx):
            return
        raise IndexBackfilling(idx, read[1])

    async def _confirm_complete_after_read(self, idx: str, *queries: str) -> None:
        """The proof `_require_complete_for_read` relied on still stands once the server has answered. A collection dropped and created
        again in between clears the record of complete fields (`create_collection`, `delete_collection`), and the new index may still
        be filling: the answer could then come from it with matches missing, so the read is refused like one made before the check."""
        named = frozenset().union(*(query_fields(q) for q in queries)) & _READ_NEEDS_COMPLETE_FIELDS
        if named and not named <= await self._complete_fields(idx):
            raise IndexBackfilling(idx, None)

    async def _require_indexed(self, idx: str, *queries: str) -> None:
        """Refuse a query that names a field the index does not hold (:class:`FilterFieldNotIndexed`)."""
        wanted = frozenset().union(*(query_fields(q) for q in queries))
        if not wanted:
            return
        known = await self._indexed_fields(idx)
        if known is None:  # no such index: the command itself reports it
            return
        if wanted <= known:
            return
        known = await self._indexed_fields(idx, refresh=True) or frozenset()
        if not wanted <= known:
            raise FilterFieldNotIndexed(idx, wanted - known)

    async def _bounded_search(self, *cmd: Any) -> Any:  # noqa: ANN401
        """A search leg's command, on the RESP3 search client, with its own TIMEOUT read once a pool connection is held: waiting for a free
        connection (or opening one) spends the caller's deadline too, and the server starts the TIMEOUT clock only when it runs the command.
        A TIMEOUT read before that could outlast the deadline, and the server's flagged partial reply would arrive after the caller gave up.
        The held connection's due health check (a PING round trip, every ``health_check_interval``) is made here for the same reason:
        redis-py would otherwise make it inside ``execute_command``, after the TIMEOUT was read, and then skips it as already done."""
        async with self.search_client.client() as held:  # type: ignore[union-attr]
            await held.connection.check_health()
            return await held.execute_command(*cmd, *_search_timeout())

    async def _ft_query(
        self, command: str, idx: str, query: str, *args: Any, bounded: bool = False,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """``FT.SEARCH`` / ``FT.AGGREGATE`` with the query checked against the schema and the dialect pinned. ``bounded`` runs it as a
        search leg (:meth:`_bounded_search`), whose caller flags a reply the server cut. Any other query decides what is stored or left, so a
        cut reply raises ``PartialResult``: it is sent on the RESP3 client, as only a RESP3 reply says it was cut."""
        await self._require_indexed(idx, query)
        await self._require_complete_for_read(idx, query)
        try:
            if bounded:
                reply = await self._bounded_search(command, idx, query, *_DIALECT, *args)
            else:
                reply = await self.search_client.execute_command(command, idx, query, *_DIALECT, *args)  # type: ignore
        except ResponseError as e:
            await self._refuse_if_unknown_field(idx, e, query)
            raise
        try:
            if not bounded:
                reply = whole_ft_reply(reply, idx, ids_only="NOCONTENT" in args)
            await self._confirm_complete_after_read(idx, query)
        except BaseException:
            # The caller never sees the reply, so a cursor it opened would stay until its idle timeout: close it here.
            cursor = parse_aggregate_rows(reply)[1] if command == "FT.AGGREGATE" and "WITHCURSOR" in args else 0
            if cursor:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.client.execute_command("FT.CURSOR", "DEL", idx, cursor))  # type: ignore
            raise
        return reply

    async def _read_cursor(self, idx: str, cursor: int, count: int) -> Any:  # noqa: ANN401
        """The next rows of an open aggregate cursor, held to the same check as the query that opened it."""
        return whole_ft_reply(
            await self.search_client.execute_command("FT.CURSOR", "READ", idx, cursor, "COUNT", str(count)), idx,  # type: ignore
        )

    async def _refuse_if_unknown_field(self, idx: str, error: ResponseError, *queries: str) -> None:
        """The server answered "Unknown field": the kept schema is out of date (the index was dropped and rebuilt without the field).
        Forget it, read the live one and raise the typed refusal; any other error is left to the caller."""
        if "unknown field" not in str(error).lower():
            return
        self._schema_fields.pop(idx, None)
        known = await self._indexed_fields(idx, refresh=True) or frozenset()
        missing = frozenset().union(*(query_fields(q) for q in queries)) - known
        if missing:
            raise FilterFieldNotIndexed(idx, missing) from error

    # ------------------------------------------------------------------
    # Internal guards
    # ------------------------------------------------------------------

    def _assert_connected(self) -> None:
        if self.client is None:
            raise RuntimeError("Redis client not connected. Call connect() first.")


# ------------------------------------------------------------------
# Module-level helpers
# ------------------------------------------------------------------

def _build_generic_conditions(filters: dict[str, FilterValue]) -> list[FieldCondition]:
    """Build generic FieldCondition list from a key→value dict.
    Redis uses ``metadata_x`` (underscore) as field names in the index.
    We store the canonical ``metadata.x`` key here; conversion to Redis
    query syntax happens in utils.field_conditions_to_redis_query.
    """
    return build_generic_conditions(filters)


def _fields_decided_on(query: str, count_limits: Sequence[tuple] = ()) -> list[str]:
    """The hash fields a delete's filter looks at: a point it found is taken only while these hold what the search read."""
    return sorted(query_fields(query) | {field for field, _ in count_limits})


def _with_fields_of(query: str, asked: list[str]) -> list[str]:
    """The fields a caller asked for and the ones its filter looks at; none when it asked for all."""
    return [*asked, *(field for field in _fields_decided_on(query) if field not in asked)] if asked else []


def _combine_text_and_filter(text_query: str, filter_query: str) -> str:
    """Combine a free-text query and a tag/filter query into one FT query string."""
    parts = []
    if text_query and text_query.strip():
        parts.append(text_query.strip())
    if filter_query and filter_query.strip() and filter_query.strip() != "*":
        parts.append(filter_query.strip())
    return " ".join(parts) if parts else "*"


def _check_version(version_str: str) -> tuple[bool, str]:
    """Return (ok, message) checking Redis >= 8.4."""
    try:
        m = re.match(r"(\d+)\.(\d+)", version_str)
        if not m:
            return True, ""  # Cannot determine; let it through
        major, minor = int(m.group(1)), int(m.group(2))
        if (major, minor) < (_MIN_REDIS_MAJOR, _MIN_REDIS_MINOR):
            return (
                False,
                f"Redis {version_str} is too old; FT.HYBRID requires >= "
                f"{_MIN_REDIS_MAJOR}.{_MIN_REDIS_MINOR}",
            )
        return True, ""
    except Exception:
        return True, ""


def _redis_field_type(field_schema: dict) -> str:
    """The schema type ``create_index`` gives a payload field."""
    return {"keyword": "TAG", "integer": "NUMERIC"}.get(field_schema.get("type"), "TEXT")


def _parse_ft_info(raw: Any) -> dict:  # noqa: ANN401
    """Parse FT.INFO flat-list reply into a dict."""
    info: dict = {}
    if not isinstance(raw, (list, tuple)):
        return info
    items = list(raw)
    i = 0
    while i < len(items) - 1:
        key = items[i]
        val = items[i + 1]
        if isinstance(key, bytes):
            key = key.decode(errors="replace")
        info[key] = val
        i += 2
    return info


def _extract_dim_from_ft_info_attributes(attributes: Any) -> int | None:  # noqa: ANN401
    """Extract the DIM value for the ``dense_embedding`` VECTOR field from
    the ``attributes`` entry of an FT.INFO reply.

    FT.INFO ``attributes`` is a list of nested flat lists, e.g.::

        [[b'identifier', b'dense_embedding', b'attribute', b'dense_embedding',
          b'type', b'VECTOR', b'ALGORITHM', b'HNSW', b'data_type', b'FLOAT16',
          b'dim', b'1024', b'distance_metric', b'COSINE']]

    We locate the entry whose ``identifier`` is ``dense_embedding`` and
    extract the ``dim`` field from the same flat list.

    Note: ON HASH indexes use the bare field name (``dense_embedding``) as the
    identifier, not a JSONPath (``$.dense_embedding``) as in ON JSON indexes.
    """
    if not isinstance(attributes, (list, tuple)):
        return None
    for attr_entry in attributes:
        if not isinstance(attr_entry, (list, tuple)):
            continue
        items = list(attr_entry)
        entry: dict[str, Any] = {}
        i = 0
        while i < len(items) - 1:
            k = items[i]
            v = items[i + 1]
            if isinstance(k, bytes):
                k = k.decode(errors="replace")
            if isinstance(v, bytes):
                v = v.decode(errors="replace")
            entry[k.lower()] = v
            i += 2
        identifier = entry.get("identifier", "")
        if identifier == "dense_embedding":
            dim_val = entry.get("dim")
            if dim_val is not None:
                try:
                    return int(dim_val)
                except (ValueError, TypeError):
                    pass
    return None
