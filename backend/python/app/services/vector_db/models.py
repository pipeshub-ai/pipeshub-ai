from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # numpy is imported by the stores that build arrays, not by every process that reads these types
    import numpy as np
    from numpy.typing import NDArray

FilterValue = str | int | float | bool | list[str | int | float | bool]


class FilterMode(Enum):
    MUST = "must"
    SHOULD = "should"
    MUST_NOT = "must_not"


class DistanceMetric(Enum):
    COSINE = "cosine"
    L2 = "l2"
    DOT_PRODUCT = "dot_product"


class FusionMethod(Enum):
    RRF = "rrf"
    ARITHMETIC_MEAN = "arithmetic_mean"
    HARMONIC_MEAN = "harmonic_mean"


class ScoreSemantics(Enum):
    """What a provider's ``SearchResult.score`` actually measures.

    Only matters once one search spans more than one collection. Within a
    single result list either kind ranks correctly, so nothing depended on the
    distinction until a multi-collection strategy made merging possible.

    SIMILARITY: a distance/similarity in the embedding space. Two collections'
        scores are directly comparable, because the same model and metric
        produced both, so merging is an ordinary sort.

    RANK_FUSED: the output of a rank fusion (RRF and friends), i.e. a function
        of a point's *position within its own result list* rather than of how
        well it matched. Every provider here fuses its legs by rank — Qdrant,
        OpenSearch and Redis in the service (``fusion.rrf``), pgvector in its
        own fusion module. Comparing these
        across collections compares ranks: the best hit in a tiny, irrelevant
        collection scores the same as the best hit in a huge, relevant one.
        Merging must re-fuse the rank lists instead of sorting the numbers.
    """

    SIMILARITY = "similarity"
    RANK_FUSED = "rank_fused"


class HealthStatus(Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class SearchFailureKind(Enum):
    """Why a vector store could not answer a search, when trying again may help."""

    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"


@dataclass
class SparseVector:
    indices: list[int]
    values: list[float]


_ORG_KEYS = frozenset({"orgId", "metadata.orgId"})


@dataclass
class FieldCondition:
    """One filter predicate on a payload field.

    ``values_count_lte`` bounds how many elements an array field holds. Only
    meaningful for the membership arrays (``connectorIds``,
    ``recordGroupIds``), and only ever valid in a MUST clause — callers apply
    the bound conjunctively, so under ``must_not`` it would come back with its
    meaning inverted.

    ``gte`` / ``lt`` bound an integer field to the closed-open range ``[gte, lt)``
    (either end may be open); built only by ``filter_collection(ranges=...)``,
    always in MUST. A point without the field does not match.
    """

    key: str
    value: FilterValue | None = None
    values: list[str | int | float | bool] | None = None
    values_count_lte: int | None = None
    gte: int | None = None
    lt: int | None = None

    def is_range(self) -> bool:
        return self.gte is not None or self.lt is not None


@dataclass
class FilterExpression:
    must: list[FieldCondition] = field(default_factory=list)
    should: list[FieldCondition] = field(default_factory=list)
    must_not: list[FieldCondition] = field(default_factory=list)
    min_should_match: int | None = None

    def is_empty(self) -> bool:
        return not self.must and not self.should and not self.must_not

    def has_positive_match(self) -> bool:
        """Whether anything here matches on a *value* rather than only a count.

        A point whose array field is absent satisfies an array-length bound
        too, so a count-only expression matches most of a collection. Delete
        paths refuse one on that basis.

        A condition on the organisation field does not count once ``must``
        carries a length bound: org plus a bound selects most of that org, not
        the narrow purge the caller meant. Without a bound, org alone is the
        deliberate whole-organisation removal and still counts.

        ``must_not`` never counts: it only ever *subtracts*, so a term there is
        not the positive match a bound needs. Counting it would let
        ``filter_collection(MUST_NOT, max_values=..., virtualRecordId=x)``, a
        single public call, pass every provider's delete guard and wipe the
        collection bar one record.

        ``should`` counts only when nothing in ``must`` bounds an array length.
        A SHOULD clause on its own is a real constraint — every provider
        requires one of them to match when there is no MUST beside it — and the
        legacy id-shipping delete relies on exactly that. Put a length bound in
        MUST next to it, though, and the picture inverts: OpenSearch makes SHOULD
        optional as soon as a MUST exists (``min_should_match=0`` says so
        outright), which leaves the bound standing alone as the whole filter —
        and a point whose field is absent satisfies a bound.
        """
        bounded = any(cond.values_count_lte is not None for cond in self.must)

        def _matches_a_value(conds: list[FieldCondition]) -> bool:
            return any(
                (cond.value is not None or cond.values is not None)
                and not (bounded and cond.key in _ORG_KEYS)
                for cond in conds
            )

        if _matches_a_value(self.must):
            return True
        if bounded:
            return False
        return _matches_a_value(self.should)


@dataclass
class VectorChunkMetadata:
    """Known metadata fields stored on indexed vector points.

    blockType: mirrors ``app.models.blocks.BlockType`` (e.g. "text", "image",
        "table_row", "record_summary", "sql_table", "sql_view") — set on every
        point at indexing time so retrieval can filter/branch on it without
        sniffing ``page_content`` (e.g. base64 detection). Points written
        before this field existed simply omit it (``None``); callers must
        treat ``None`` as "unknown" and fall back to legacy heuristics.
    isImage: True when the point's dense vector is a native image embedding
        (i.e. produced by a multimodal embedding provider from raw image
        bytes) rather than a text embedding of a description. Absent/None on
        VLM-description-fallback image points, which are text embeddings and
        should be treated like any other text point for search purposes.
    isBlock / isBlockGroup: whether the point embeds one block or a block group.
    isRecordSummary: True on the point holding the record's summary.
    blockGroupIndex: the group's index, on table and SQL group points.
    """
    orgId: str | None = None
    virtualRecordId: str | None = None
    blockId: str | None = None
    blockIndex: int | None = None
    blockType: str | None = None
    isImage: bool | None = None
    isBlock: bool | None = None
    isBlockGroup: bool | None = None
    isRecordSummary: bool | None = None
    blockGroupIndex: int | None = None


@dataclass
class VectorChunkPayload:
    """Typed payload for vector points crossing provider boundaries.

    ``connectorIds`` and ``recordGroupIds`` are VRID-level arrays stored as
    siblings of ``metadata`` / ``page_content`` so filter-based ``set_payload``
    can rewrite them without wiping chunk metadata.
    """
    page_content: str = ""
    metadata: VectorChunkMetadata = field(default_factory=VectorChunkMetadata)
    connectorIds: list[str] = field(default_factory=list)
    recordGroupIds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        meta = {
            k: v for k, v in asdict(self.metadata).items() if v is not None
        }
        return {
            "page_content": self.page_content,
            "metadata": meta,
            "connectorIds": list(self.connectorIds),
            "recordGroupIds": list(self.recordGroupIds),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VectorChunkPayload":
        meta_raw = data.get("metadata") or {}
        metadata = VectorChunkMetadata(
            orgId=meta_raw.get("orgId"),
            virtualRecordId=meta_raw.get("virtualRecordId"),
            blockId=meta_raw.get("blockId"),
            blockIndex=meta_raw.get("blockIndex"),
            blockType=meta_raw.get("blockType"),
            isImage=meta_raw.get("isImage"),
            isBlock=meta_raw.get("isBlock"),
            isBlockGroup=meta_raw.get("isBlockGroup"),
            isRecordSummary=meta_raw.get("isRecordSummary"),
            blockGroupIndex=meta_raw.get("blockGroupIndex"),
        )
        return cls(
            page_content=data.get("page_content", ""),
            metadata=metadata,
            connectorIds=_as_str_list(data.get("connectorIds")),
            recordGroupIds=_as_str_list(data.get("recordGroupIds")),
        )


def _as_str_list(value: Any) -> list[str]:  # noqa: ANN401
    if not value:
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    return []


@dataclass(frozen=True)
class WireCosts:
    """What one point costs on a store's wire while a flush is serialised: upper bounds, each with its reason in the store's own
    ``wire_costs`` (the contract test asserts the sum against the bytes the store's client library emits)."""

    per_point: int  # fixed bytes: ids, framing, the text's own wrapper
    dense_per_dim: float  # bytes per dimension of the dense vector
    sparse_per_nnz: int  # bytes per non-zero of the sparse vector
    payload_factor: float  # multiple of the payload's JSON length (without its text)
    per_key: int  # bytes per payload and metadata key (stores that name each field)
    text_escaped: bool  # text goes out JSON-escaped (quotes, backslashes, control characters) rather than as raw UTF-8
    per_flush: int  # fixed bytes of the largest single request or statement of a flush, charged once per flush (0 where per_point covers it)
    # What a flush holds in memory while the store has built its messages up front (a store whose ``prepare_points`` builds something),
    # beyond the points themselves: ``built_per_point + built_per_dim * dims + built_payload_factor * (payload + text bytes)`` per point.
    # 0 for a store that builds nothing before the send.
    built_per_point: int = 0
    built_per_dim: float = 0.0
    built_payload_factor: float = 0.0


@dataclass
class VectorPoint:
    id: str
    # A row of float32 is as good as a list: every store adapter encodes either, and the list is what a provider returns.
    dense_vector: "list[float] | NDArray[np.float32] | None" = None
    sparse_vector: SparseVector | None = None
    payload: dict[str, Any] = field(default_factory=dict)


# Points an exact search scans by default (``IVectorDBService.exact_search_max_points``); a store whose exact scan reaches further
# or less far says so itself.
MAX_TEXT_EXACT_POINTS = 40_000


@dataclass
class HybridSearchRequest:
    dense_query: list[float] | None = None
    sparse_query: SparseVector | None = None
    # Always populated by retrieval; used by Redis/OpenSearch as the lexical leg
    text_query: str | None = None
    filter: FilterExpression | None = None
    limit: int = 10
    fusion_method: FusionMethod = FusionMethod.RRF
    # Top-level payload keys to return, or True for all. A backend that cannot
    # select fields returns all of them.
    with_payload: bool | list[str] = True
    # What one viewer may read (filters.ScopeFilter), ANDed with ``filter``; only a store that translates it accepts a request carrying one.
    scope_filter: Any | None = None
    # Score every point the filter admits on its stored vector instead of walking the approximate index: the dense order then depends
    # only on the admitted points and the query. A store that cannot raises ``ExactSearchRefused``; it never answers approximately.
    exact: bool = False


@dataclass
class SearchResult:
    id: str
    score: float
    payload: dict[str, Any] = field(default_factory=dict)
    # Set by a provider that answered with less than its full search (the reason, e.g. "timeout"); None for a complete answer.
    # A provider with no hits to mark calls ``app.modules.retrieval.degraded_notice.note(reason)`` instead.
    # Not part of equality: a flag does not change which document ranks where.
    degraded: str | None = field(default=None, compare=False)


class QuantizationType(Enum):
    """Quantization strategy for dense vectors.

    - NONE  — no quantization, full float32 stored (default, backward-compatible).
    - SCALAR — INT8 scalar quantization (Qdrant scalar quantization).
    - PRODUCT — Product quantization (Qdrant PQ; higher compression, some recall loss).
    - BINARY — Binary quantization, 1 to 2 bits per dimension (``BinaryEncoding``).
    - TURBO — Qdrant TurboQuant (1.18+): a random rotation, then 1 to 8 bits per dimension (``TurboBits``).
    """
    NONE = "none"
    SCALAR = "scalar"
    PRODUCT = "product"
    BINARY = "binary"
    TURBO = "turbo"


class BinaryEncoding(Enum):
    """Bits per dimension of a binary-quantized vector (Qdrant 1.15+)."""

    ONE_BIT = "one_bit"
    ONE_AND_HALF_BITS = "one_and_half_bits"
    TWO_BITS = "two_bits"


class BinaryQueryEncoding(Enum):
    """How the query is encoded against binary-quantized vectors (Qdrant 1.15+).

    ``SCALAR8BITS`` / ``SCALAR4BITS`` score a finer query against the binary
    points (asymmetric quantization), which recovers recall that a 1-bit query loses.
    """

    DEFAULT = "default"
    BINARY = "binary"
    SCALAR4BITS = "scalar4bits"
    SCALAR8BITS = "scalar8bits"


class TurboBits(Enum):
    """Bits per dimension of a TurboQuant vector. ``BITS8`` needs Qdrant 1.20."""

    BITS1 = "bits1"
    BITS1_5 = "bits1_5"
    BITS2 = "bits2"
    BITS4 = "bits4"
    BITS8 = "bits8"


class MemoryTier(Enum):
    """Where a structure's data lives while the store runs (Qdrant 1.19 ``memory``).

    Data is always persisted on disk; the tier only says how it is held in RAM.
    PINNED: process memory, never evicted (cannot be reclaimed under a cgroup limit).
    CACHED: memory-mapped and read into the page cache at load; evictable.
    COLD: memory-mapped and read on demand.
    """

    PINNED = "pinned"
    CACHED = "cached"
    COLD = "cold"


# Bits per dimension each encoding stores: the planner compares them so it never moves to a heavier layout.
_BINARY_BITS = {"one_bit": 1.0, "one_and_half_bits": 1.5, "two_bits": 2.0}
_TURBO_BITS = {"bits1": 1.0, "bits1_5": 1.5, "bits2": 2.0, "bits4": 4.0, "bits8": 8.0}
_KIND_BITS = {"none": 32.0, "scalar": 8.0, "product": 8.0}
# What Qdrant builds when no encoding is named.
_DEFAULT_ENCODING = {"binary": "one_bit", "turbo": "bits4"}


@dataclass(frozen=True)
class DenseQuantization:
    """A collection's dense-vector quantization as the store reports it: what search tunes its rescoring for
    and what the layout autotuner reasons about."""

    kind: QuantizationType
    binary_encoding: BinaryEncoding | None = None
    turbo_bits: TurboBits | None = None
    memory: MemoryTier | None = None

    @property
    def encoding(self) -> str | None:
        """The encoding or bit size as named in the store, the store's default when none was chosen."""
        chosen = self.binary_encoding or self.turbo_bits
        if chosen is not None:
            return chosen.value
        return _DEFAULT_ENCODING.get(self.kind.value)

    @property
    def bits_per_dimension(self) -> float:
        if self.kind == QuantizationType.BINARY:
            return _BINARY_BITS[self.encoding or "one_bit"]
        if self.kind == QuantizationType.TURBO:
            return _TURBO_BITS[self.encoding or "bits4"]
        return _KIND_BITS.get(self.kind.value, 32.0)


@dataclass
class StorageTiers:
    """A memory tier per structure. ``None`` leaves the structure to the legacy
    ``on_disk_*`` / ``quantization_always_ram`` flags (and the store's default),
    and tells ``reconcile_storage_layout`` the operator did not choose one."""

    originals: MemoryTier | None = None       # full-precision dense vectors
    quantized: MemoryTier | None = None       # the quantized copy of the dense vectors
    hnsw: MemoryTier | None = None            # the dense HNSW graph
    payload: MemoryTier | None = None         # stored payloads
    payload_indexes: MemoryTier | None = None  # keyword / integer payload indexes
    sparse_index: MemoryTier | None = None    # the sparse (lexical) inverted index

    def configured(self) -> dict[str, MemoryTier]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class HNSWConfig:
    """HNSW index tuning knobs.

    All fields default to ``None`` which means "use the provider's own defaults".
    Providers should only forward non-None values to the underlying index.
    """
    m: int | None = None               # Number of bi-directional links per node
    ef_construct: int | None = None    # Construction-time ef (higher = better recall, slower build)
    ef: int | None = None              # Query-time ef (higher = better recall, slower query)
    full_scan_threshold: int | None = None  # Qdrant: fallback to full-scan below this count


@dataclass
class MRLConfig:
    """Matryoshka Representation Learning (MRL) dimension-reduction config.

    Set ``dimensions`` to an integer < ``CollectionConfig.embedding_size`` to
    instruct the provider to store and search only the leading N dimensions.
    Providers that do not support MRL should raise ``NotImplementedError``.
    """
    dimensions: int | None = None     # Target reduced dimensionality (None = full size)


@dataclass
class CollectionConfig:
    embedding_size: int = 1024
    distance_metric: DistanceMetric = DistanceMetric.COSINE
    enable_sparse: bool = True
    # The sparse leg is fastembed's Qdrant/bm25, which emits term-frequency
    # weights only and relies on the store for IDF. Without it a common word
    # scores like a rare name, and hybrid search ranks below dense-only.
    sparse_idf: bool = True
    # Performance / accuracy tuning knobs.
    # quantization defaults to SCALAR to preserve the original INT8 scalar behaviour.
    # Set to NONE to explicitly disable quantization.
    quantization: QuantizationType = QuantizationType.SCALAR
    hnsw: HNSWConfig | None = None
    mrl: MRLConfig | None = None
    # Keep bulk structures memory-mapped rather than RAM-resident. Page cache is
    # reclaimable under a cgroup limit; anonymous memory is not, so pinning these
    # is what turns a large collection into an OOM kill instead of a slow query.
    on_disk_vectors: bool = True
    on_disk_sparse: bool = True
    on_disk_hnsw: bool = True
    # The quantized copy is ~1/4 the size of the originals but still scales linearly
    # with point count (1 byte per dimension per point), so pinning it only fits
    # small collections. Operators with RAM to spare can set this True for speed.
    quantization_always_ram: bool = False
    # CollectionConfig v2. Every field below defaults to "not chosen", which keeps
    # the layout above unchanged; a store that cannot honour a chosen value raises
    # at collection creation instead of ignoring it.
    # None leaves the encoding to the store (Qdrant: one_bit / no asymmetric query).
    binary_encoding: BinaryEncoding | None = None
    binary_query_encoding: BinaryQueryEncoding | None = None
    turbo_bits: TurboBits | None = None
    tiers: StorageTiers = field(default_factory=StorageTiers)
    # True when an operator chose ``quantization`` (and its encodings) rather than
    # inheriting the default. ``reconcile_storage_layout`` changes an existing
    # collection's quantization only then, and stores that ignore the default
    # quantization refuse one that was chosen.
    quantization_configured: bool = False
    # The most write-ahead log the collection needs, in MB. Qdrant creates it with the smaller of this and
    # QDRANT_WAL_CAPACITY_MB and cannot change it afterwards; only Qdrant sizes a log per collection, so the other
    # stores ignore the field.
    wal_capacity_mb: int | None = None

    def __post_init__(self) -> None:
        if self.wal_capacity_mb is not None and self.wal_capacity_mb < 1:
            raise ValueError("wal_capacity_mb must be at least 1")
        binary_chosen = self.binary_encoding is not None or self.binary_query_encoding is not None
        if binary_chosen and self.quantization != QuantizationType.BINARY:
            raise ValueError("binary_encoding and binary_query_encoding need quantization=binary")
        if self.turbo_bits is not None and self.quantization != QuantizationType.TURBO:
            raise ValueError("turbo_bits needs quantization=turbo")
        # Qdrant rejects pinned for these two: they are always memory-mapped.
        for name in ("originals", "payload"):
            if getattr(self.tiers, name) == MemoryTier.PINNED:
                raise ValueError(f"memory tier 'pinned' is not allowed for {name}; use cached or cold")

    def uses_v2_storage(self) -> bool:
        """Whether this config asks for anything a pre-v2 store layout cannot express."""
        return bool(
            self.tiers.configured()
            or self.binary_encoding is not None
            or self.binary_query_encoding is not None
            or self.quantization == QuantizationType.TURBO
        )


class VectorWriteNotCompleted(RuntimeError):
    """A store answered a waited write without saying it was applied: ``status`` is what it reported (``wait_timeout``,
    ``acknowledged``, ``clock_rejected``, or ``unknown`` when it reported none). The write may or may not land later, so a caller must
    treat it as failed and try again; it never counts as stored. Retryable, unlike the org errors."""

    def __init__(self, op: str, status: str) -> None:
        super().__init__(f"vector store write '{op}' was not completed (status={status})")
        self.op = op
        self.status = status


class ScrollWindowExceededError(RuntimeError):
    """A scroll offset lies past what the provider can page to (RediSearch's
    MAXSEARCHRESULTS). Every page before it was returned; the rest cannot be."""


@dataclass
class ScrollResult:
    points: list[VectorPoint]
    next_offset: str | None = None


# ---------------------------------------------------------------------------
# Capability and health types (new)
# ---------------------------------------------------------------------------

@dataclass
class VectorDBCapabilities:
    """Describes what a provider natively supports.

    supports_sparse_vectors: provider stores/queries client-computed sparse
        vectors (e.g. FastEmbed BM25 indices/values).  If False, the lexical
        leg is handled server-side via text search (Redis BM25 / OpenSearch BM25).
    supports_server_side_text_search: provider performs lexical search
        internally when text_query is supplied (Redis FT.SEARCH / OpenSearch match).
    supported_fusion_methods: fusion algorithms the provider supports.
    supports_multi_collection: provider can hold many independent collections
        without a shared-infrastructure penalty (all current providers do;
        exists so a future provider without this capability can opt out and
        CollectionRegistry can fail fast rather than silently degrading).
    max_recommended_collections: soft ceiling used only for a startup warning
        when a multi-collection strategy's projected collection count exceeds
        it (Qdrant ~1000, OpenSearch ~200, Redis ~500). None means "no known
        practical limit for typical deployments".
    score_semantics: what ``SearchResult.score`` measures, which decides how a
        search spanning several collections may merge them. Defaults to
        RANK_FUSED because every provider here fuses its legs; a provider
        returning raw similarity should say so and get a cheaper merge.
    """
    supports_sparse_vectors: bool = False
    supports_server_side_text_search: bool = False
    supported_fusion_methods: list[FusionMethod] = field(
        default_factory=lambda: [FusionMethod.RRF]
    )
    supports_multi_collection: bool = True
    max_recommended_collections: int | None = None
    score_semantics: ScoreSemantics = ScoreSemantics.RANK_FUSED
    # The collection stamp is kept by the provider itself (get/set_collection_stamp), not as a point.
    stamps_in_catalog: bool = False
    # The embedding model and dimension belong to each org's space, not to the collection.
    spaces_per_org: bool = False


@dataclass
class VectorDBHealth:
    status: HealthStatus = HealthStatus.HEALTHY
    latency_ms: float = 0.0
    server_version: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class CollectionMemoryFootprint:
    """The part of one collection that every search touches, in bytes."""

    name: str
    points: int
    quantization: str
    always_ram: bool
    quantized_vectors_bytes: int
    hnsw_bytes: int
    sparse_index_bytes: int
    payload_index_bytes: int
    # Full-precision vectors held in the cached tier; 0 when they are only read to rescore.
    original_vectors_bytes: int = 0
    # The part of payload_index_bytes that only the write path filters on (WRITE_PATH_PAYLOAD_INDEX_FIELDS).
    write_path_payload_index_bytes: int = 0
    segments: int = 0
    # Structures every query walks that sit in the cold tier ("quantized", "hnsw"): counted above all the same.
    cold_hot_path: tuple[str, ...] = ()
    # Bytes of those cold structures, counted per dense vector.
    cold_hot_path_bytes: int = 0
    # Bytes on Qdrant's heap (every pinned structure: copies, graphs, sparse and payload indexes), in its allocator's figure.
    heap_bytes: int = 0
    # The part of the collection the busiest node holds (1 on a single node): the bytes above are the whole collection.
    node_share: float = 1.0
    # Dense vectors the segments hold: the points, plus deleted ones not yet vacuumed when telemetry tells.
    stored_vectors: int = 0
    # Bytes of the stored full-precision dense vectors, and the collection's segment cap (None: Qdrant's choice).
    full_vector_bytes: int = 0
    max_segment_size_kb: int | None = None

    @property
    def index_bytes(self) -> int:
        return (
            self.original_vectors_bytes
            + self.quantized_vectors_bytes
            + self.hnsw_bytes
            + self.sparse_index_bytes
            + self.payload_index_bytes
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "points": self.points,
            "quantization": self.quantization,
            "alwaysRam": self.always_ram,
            "indexBytes": self.index_bytes,
            "quantizedVectorsBytes": self.quantized_vectors_bytes,
            "hnswBytes": self.hnsw_bytes,
            "sparseIndexBytes": self.sparse_index_bytes,
            "payloadIndexBytes": self.payload_index_bytes,
            "originalVectorsBytes": self.original_vectors_bytes,
            "coldHotPath": list(self.cold_hot_path),
        }


@dataclass
class VectorDBMemoryReport:
    """How much memory the vector database needs for fast search, against what it has."""

    status: str
    needed_bytes: int
    index_bytes: int
    base_bytes: int
    available_bytes: int | None
    available_source: str | None
    points: int
    nodes: int
    collections: list[CollectionMemoryFootprint] = field(default_factory=list)
    # Writing: search plus the page cache the largest merge reads, judged on its own.
    write_needed_bytes: int | None = None
    write_status: str | None = None
    recommendation: str | None = None  # "cap_segments" when capping merges would make writing fit

    def to_dict(self) -> dict[str, Any]:
        # The HTTP body: the verdict and totals an admin needs to size Qdrant.
        # Per-collection names and counts stay server-side.
        return {
            "status": self.status,
            "neededBytes": self.needed_bytes,
            "indexBytes": self.index_bytes,
            "baseBytes": self.base_bytes,
            "availableBytes": self.available_bytes,
            "availableSource": self.available_source,
            "points": self.points,
            "nodes": self.nodes,
            # Bytes of the search working set that sit cold (read from disk on every query); 0 when none.
            "coldHotPathBytes": self.cold_hot_path_bytes,
            "writeNeededBytes": self.write_needed_bytes,
            "writeStatus": self.write_status,
            "recommendation": self.recommendation,
        }

    @property
    def cold_hot_path_bytes(self) -> int:
        return int(sum(fp.cold_hot_path_bytes * fp.node_share for fp in self.collections))


@dataclass
class VectorCollectionInfo:
    """Provider-neutral collection metadata."""
    name: str
    exists: bool = False
    dense_dimension: int | None = None
    points_count: int = 0


def to_generic_sparse_vector(sparse: Any) -> SparseVector:  # noqa: ANN401
    """Convert various sparse embedding formats to a generic SparseVector.

    Works for:
    - SparseVector instances (pass-through)
    - Objects with .indices / .values attributes (FastEmbed output)
    - Dicts with 'indices' / 'values' keys
    """
    if isinstance(sparse, SparseVector):
        return sparse
    if hasattr(sparse, "indices") and hasattr(sparse, "values"):
        return SparseVector(indices=list(sparse.indices), values=list(sparse.values))
    if isinstance(sparse, dict) and "indices" in sparse and "values" in sparse:
        return SparseVector(indices=sparse["indices"], values=sparse["values"])
    raise ValueError(f"Cannot convert {type(sparse)} to SparseVector")
