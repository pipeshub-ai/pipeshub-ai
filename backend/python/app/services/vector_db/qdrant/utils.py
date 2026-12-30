import math
import os
from dataclasses import replace
from typing import Any, Optional

import numpy as np
from qdrant_client import grpc
from qdrant_client.conversions.conversion import RestToGrpc
from qdrant_client.http.models import (  # type: ignore
    AcornSearchParams,
    Batch,
    FieldCondition,
    Filter,
    IdfCorpusParams,
    IsEmptyCondition,
    MatchAny,
    MatchExcept,
    MatchValue,
    MinShould,
    NearestQuery,
    PayloadField,
    Prefetch,
    QuantizationSearchParams,
    QueryRequest,
    Range,
    SearchParams,
    ValuesCount,
)
from qdrant_client.http.models import (
    SparseVector as QdrantSparseVector,
)

from app.services.vector_db import scope_expr as sx
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.filters import (
    build_generic_conditions,
    canonical_filter_key,
)
from app.services.vector_db.fusion import TIE_MARGIN, rrf, stable_ties, tie_at_cut
from app.services.vector_db.models import (
    DenseQuantization,
    FilterExpression,
    FilterValue,
    HybridSearchRequest,
    SearchResult,
    SparseVector,
    VectorPoint,
)
from app.services.vector_db.models import (
    FieldCondition as GenericFieldCondition,
)
from app.utils.logger import create_logger

logger = create_logger("qdrant_utils")

QDRANT_HNSW_EF_ENV = "QDRANT_HNSW_EF"
QDRANT_OVERSAMPLING_ENV = "QDRANT_OVERSAMPLING"
DEFAULT_HNSW_EF = 256
DEFAULT_OVERSAMPLING = 1.5
_MEMBERSHIP_ARRAYS = frozenset({CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD, ROOT_RECORD_GROUP_IDS_FIELD})
MAX_HNSW_EF = 4096
MAX_OVERSAMPLING = 4.0
MAX_HNSW_EF_CONSTRUCT = 4096

# A record-level filter admitting a fraction of a segment strands Qdrant's filtered HNSW walk inside islands of passing
# neighbours (recall 0.76 mean, 0.14 min at ~25 % selectivity); ACORN's second hop crosses them. Qdrant's default
# selectivity bound, 0.4, still left 1-3 % of queries at 0.90 recall around 60 % selectivity; 0.7 fixed them, 1.0 added
# nothing (measured on a 40k-point benchmark).
ACORN_MIN_SERVER = (1, 16, 0)
ACORN_MAX_SELECTIVITY = 0.7
# The first release that counts a term's document frequency over a filter's points instead of the whole collection.
SCOPED_IDF_MIN_SERVER = (1, 19, 0)

# The pool ``rescored_once`` re-scores for the collection: this many times what Qdrant would re-score in one segment, and
# never fewer points than the floor. On 200k nearly tied vectors in 17 segments, 1x lost 7-11 points of recall and 2x up to
# 2.6; 4x stayed within 0.1 at depth 102, and a depth of 22 needed about 350 points for the same.
RESCORE_POOL_FACTOR = 4
MIN_RESCORE_POOL = 400
# (kind, encoding) of the copies that order candidates well enough for one pool. A 1-bit binary copy does not: on the same
# vectors one pool of 4x lost 16-22 points of recall, so binary and the coarser TurboQuant copies keep a pool per segment.
ONE_POOL_QUANTIZATIONS = frozenset({("turbo", "bits2"), ("scalar", None)})


def env_number(name: str, default: float, minimum: float, maximum: float, cast: type) -> float:
    """Read a finite number in [minimum, maximum] from the environment, else warn and use ``default``."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw)
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or not minimum <= value <= maximum:
        logger.warning("%s=%r is not a number in [%s, %s]; using %s", name, raw, minimum, maximum, default)
        return default
    return value


# (oversampling, rescore) when QDRANT_OVERSAMPLING is unset. Scalar int8 keeps the
# measured 1.5 (docs/deployment/qdrant-search-tuning.md). A 1-bit copy orders
# candidates far less faithfully: Qdrant's guidance for 1-bit binary is
# oversampling 3 with rescoring, which staging needed too. 1.5 and 2 bits carry
# proportionally more of the ordering, so they get less; those two are not
# measured. TurboQuant rescoring defaults to on only at 2 bits and below, and its
# 4- and 8-bit copies are scored against a full-precision query, so those keep
# Qdrant's own defaults (None: not sent).
_DEFAULT_RESCORE: dict[tuple[str, Optional[str]], tuple[Optional[float], Optional[bool]]] = {
    ("scalar", None): (DEFAULT_OVERSAMPLING, True),
    ("product", None): (DEFAULT_OVERSAMPLING, True),
    ("binary", "one_bit"): (3.0, True),
    ("binary", "one_and_half_bits"): (2.5, True),
    ("binary", "two_bits"): (2.0, True),
    ("turbo", "bits1"): (3.0, True),
    ("turbo", "bits1_5"): (2.5, True),
    ("turbo", "bits2"): (2.0, True),
    ("turbo", "bits4"): (None, None),
    ("turbo", "bits8"): (None, None),
    ("none", None): (None, None),
}


def default_rescore(quantization: Optional[DenseQuantization]) -> tuple[Optional[float], Optional[bool]]:
    """(oversampling, rescore) for a collection quantized as ``quantization``; None means scalar."""
    if quantization is None:
        return DEFAULT_OVERSAMPLING, True
    kind = quantization.kind.value
    encoding = quantization.encoding if kind in ("binary", "turbo") else None
    return _DEFAULT_RESCORE.get((kind, encoding), (DEFAULT_OVERSAMPLING, True))


# Every admitted point scored on its full-precision vector: ``ignore`` skips the quantized pass, so no oversampling decides which
# points reach the rescore.
EXACT_SEARCH_PARAMS = SearchParams(exact=True, quantization=QuantizationSearchParams(ignore=True))


def rescore_pool(leg: QueryRequest, quantization: DenseQuantization | None, segments: int | None) -> int | None:
    """How many points one re-score for the collection reads per shard for this leg (``segments``: per shard); None where ``rescored_once`` leaves the leg alone."""
    quantized = leg.params.quantization if leg.params is not None else None
    if not segments or quantized is None or not quantized.rescore or not quantized.oversampling:
        return None
    if quantization is None or (quantization.kind.value, quantization.encoding) not in ONE_POOL_QUANTIZATIONS:
        return None
    per_segment = math.ceil(leg.limit * quantized.oversampling)
    pool = max(per_segment * RESCORE_POOL_FACTOR, MIN_RESCORE_POOL)
    return pool if pool < per_segment * segments else None


def rescored_once(leg: QueryRequest, quantization: DenseQuantization | None, segments: int | None) -> QueryRequest:
    """A dense leg whose full-precision re-score reads one pool for the whole collection instead of one per segment.

    Asked to re-score, Qdrant reads the originals of ``limit * oversampling`` candidates in **every segment** before it
    merges them. Segments are capped, so those random reads grow with the collection: over 2,400 per query for 1M points
    in 12 segments, and a search in a collection larger than the page cache waited for the disk. Here the quantized copy
    picks one pool over all segments (the prefetch) and only that pool is scored on the originals. Both steps are one
    request, and Qdrant applies the leg's filter to both.

    Returned as it is: a leg that does not re-score, one of a quantization too coarse for a single pool
    (``ONE_POOL_QUANTIZATIONS``) or not known, and one in a collection of so few segments (or of an unknown number) that
    this would not read less.
    """
    pool = rescore_pool(leg, quantization, segments)
    if pool is None:
        return leg
    return leg.model_copy(update={
        "prefetch": [Prefetch(
            query=leg.query,
            using=leg.using,
            limit=pool,
            params=leg.params.model_copy(update={"quantization": QuantizationSearchParams(rescore=False)}),
        )],
        "params": EXACT_SEARCH_PARAMS,  # every point of the pool is scored, never an approximate walk over them
    })


def dense_search_params(quantization: Optional[DenseQuantization] = None, *, acorn: bool = False) -> SearchParams:
    """Query-time knobs for the dense leg, read from the environment on each call.

    ``QDRANT_HNSW_EF`` is the search beam; 0 leaves it to the collection default,
    which is the ``ef_construct`` it was built with. ``QDRANT_OVERSAMPLING`` is
    how many times the requested depth the quantized scan hands to the
    full-precision rescore; 1 rescores only the requested depth. Set, it applies
    to every quantization with rescoring on; unset, each quantization gets its
    own default (``default_rescore``). ``acorn`` is whether the server takes
    ACORN (Qdrant ``ACORN_MIN_SERVER`` or later); an older one gets none.
    """
    ef = int(env_number(QDRANT_HNSW_EF_ENV, DEFAULT_HNSW_EF, 0, MAX_HNSW_EF, int))
    oversampling, rescore = default_rescore(quantization)
    # An override that is not a usable number is warned about and ignored: it changes neither default (NaN marks it).
    override = float(env_number(QDRANT_OVERSAMPLING_ENV, math.nan, 1.0, MAX_OVERSAMPLING, float))
    if not math.isnan(override):
        oversampling, rescore = override, True
    return SearchParams(
        hnsw_ef=ef or None,
        quantization=(
            QuantizationSearchParams(rescore=rescore, oversampling=oversampling)
            if rescore is not None
            else None
        ),
        acorn=AcornSearchParams(enable=True, max_selectivity=ACORN_MAX_SELECTIVITY) if acorn else None,
    )



def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        low, n = n & 0x7F, n >> 7
        if n:
            out.append(low | 0x80)
        else:
            out.append(low)
            return bytes(out)


def _length_delimited(field: int, body: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(body)) + body


_DENSE_DATA_FIELD = grpc.DenseVector.DESCRIPTOR.fields_by_name["data"].number
_VECTOR_DENSE_FIELD = grpc.Vector.DESCRIPTOR.fields_by_name["dense"].number
_NAMED_VECTORS_FIELD = grpc.NamedVectors.DESCRIPTOR.fields_by_name["vectors"].number
_VECTORS_VECTORS_FIELD = grpc.Vectors.DESCRIPTOR.fields_by_name["vectors"].number
_POINT_VECTORS_FIELD = grpc.PointStruct.DESCRIPTOR.fields_by_name["vectors"].number
_DENSE_KEY = _length_delimited(1, b"dense")  # the map entry's key (field 1)

class QdrantUtils:
    # ------------------------------------------------------------------
    # Filter builders
    # ------------------------------------------------------------------

    @staticmethod
    def build_conditions(filters: dict[str, Any]) -> list[FieldCondition]:
        """Build Qdrant-native FieldCondition list from a key→value dict.

        Keys are automatically prefixed with ``metadata.`` except top-level
        membership arrays (``connectorIds``, ``recordGroupIds``).
        """
        conditions: list[FieldCondition] = []
        for key, value in filters.items():
            if value is None:
                continue
            field_key = canonical_filter_key(key)
            if isinstance(value, (list, tuple)):
                # An empty list matches nothing; Qdrant's MatchAny(any=[]) does.
                conditions.append(
                    FieldCondition(
                        key=field_key,
                        match=MatchAny(any=[v for v in value if v is not None]),
                    )
                )
            elif QdrantUtils._is_valid_value(value):
                conditions.append(
                    FieldCondition(
                        key=field_key,
                        match=MatchValue(value=value),
                    )
                )
        return conditions

    @staticmethod
    def build_conditions_generic(filters: dict[str, Any]) -> list[GenericFieldCondition]:
        """Build generic FieldCondition list (provider-neutral) from a key→value dict."""
        return build_generic_conditions(filters)

    @staticmethod
    def _is_valid_value(value: FilterValue) -> bool:
        if value is None:
            return False
        if isinstance(value, str) and not value.strip():
            return False
        return True

    @staticmethod
    def filter_expression_to_qdrant(expr: FilterExpression) -> Filter:
        """Convert a generic FilterExpression to a Qdrant Filter."""
        must_conds = [QdrantUtils._generic_to_qdrant(c) for c in expr.must]
        should_conds = [QdrantUtils._generic_to_qdrant(c) for c in expr.should]
        must_not_conds = [QdrantUtils._generic_to_qdrant(c) for c in expr.must_not]

        parts: dict[str, Any] = {}
        if must_conds:
            parts["must"] = must_conds
        if should_conds:
            parts["should"] = should_conds
            if expr.min_should_match is not None:
                # `min_should_match` is not a Qdrant Filter field — it requires
                # `min_should=MinShould(conditions=..., min_count=n)`.
                # Passing `min_should_match` directly raises a Pydantic ValidationError.
                parts["min_should"] = MinShould(
                    conditions=should_conds,
                    min_count=expr.min_should_match,
                )
        if must_not_conds:
            parts["must_not"] = must_not_conds

        if not parts:
            return Filter(should=[])
        return Filter(**parts)

    @staticmethod
    def payload_write_filter(flt: Filter, payload: dict) -> Filter:
        """*flt*, the filter of a payload write, narrowed so a write of only the membership arrays leaves out the points that hold them.

        Qdrant rewrites every point a payload write matches, and a point in an indexed segment is copied (vectors and all) into the
        appendable segment and indexed again. A membership resync that changed nothing on a large file held the shard's update
        queue for minutes, and every other write waited behind it until its ``wait_timeout``. A point "holds" an array when it has every
        value, none other and no more elements than that (order aside; a stored repeat is rewritten, because ``values_count`` filters
        count it); an empty array is held by an empty or absent field, which every filter reads alike.
        """
        arrays = payload.items()
        if not payload or not payload.keys() <= _MEMBERSHIP_ARRAYS or not all(
            isinstance(vs, list) and all(isinstance(v, str) for v in vs) for vs in payload.values()
        ):
            return flt
        holds = Filter(
            must=[FieldCondition(key=k, match=MatchValue(value=v)) for k, vs in arrays for v in dict.fromkeys(vs)]
            + [FieldCondition(key=k, values_count=ValuesCount(lte=len(set(vs)))) for k, vs in arrays if vs]
            + [IsEmptyCondition(is_empty=PayloadField(key=k)) for k, vs in arrays if not vs],
            must_not=[FieldCondition(key=k, match=MatchExcept(**{"except": vs})) for k, vs in arrays if vs] or None,
        )
        return flt.model_copy(update={"must_not": [*(flt.must_not or []), holds]})

    @staticmethod
    def _generic_to_qdrant(cond: GenericFieldCondition) -> FieldCondition:
        if cond.is_range():
            return FieldCondition(key=cond.key, range=Range(gte=cond.gte, lt=cond.lt))
        if cond.values_count_lte is not None:
            # Qdrant expresses an array-length bound natively, alongside an
            # optional match on the same key.
            match = None
            if cond.values is not None:
                match = MatchAny(any=cond.values)
            elif cond.value is not None:
                match = MatchValue(value=cond.value)
            return FieldCondition(
                key=cond.key,
                match=match,
                values_count=ValuesCount(lte=cond.values_count_lte),
            )
        if cond.values is not None:
            return FieldCondition(key=cond.key, match=MatchAny(any=cond.values))
        return FieldCondition(key=cond.key, match=MatchValue(value=cond.value))

    # ------------------------------------------------------------------
    # Point conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _group_points(points: list[VectorPoint]) -> list[list[VectorPoint]]:
        """Points grouped by vector set (a text point and an image point have different vector names), order within a
        set kept. If an id appears more than once, runs are kept instead, so the later write still wins."""

        def vector_set(point: VectorPoint) -> tuple[bool, bool]:
            return (point.dense_vector is not None, point.sparse_vector is not None)

        if len({p.id for p in points}) == len(points):
            groups: dict[tuple[bool, bool], list[VectorPoint]] = {}
            for point in points:
                groups.setdefault(vector_set(point), []).append(point)
            return list(groups.values())

        runs: list[list[VectorPoint]] = []
        run: list[VectorPoint] = []
        for point in points:
            if run and vector_set(point) != vector_set(run[0]):
                runs.append(run)
                run = []
            run.append(point)
        if run:
            runs.append(run)
        return runs

    @staticmethod
    def _dense_list(vector: Any) -> list[float]:  # noqa: ANN401
        """A dense vector as the list the Qdrant models take: a float32 row's values are floats exactly."""
        return vector.tolist() if isinstance(vector, np.ndarray) else vector

    @staticmethod
    def vector_points_to_batches(points: list[VectorPoint]) -> list[Batch]:
        """Column-oriented ``Batch`` es for one upsert call: one per vector set.

        ``AsyncQdrantClient.upsert`` walks every value of every
        ``PointStruct`` looking for objects that need server-side inference
        (pure Python, ~2 ms per 1536-dim point, on the caller's event loop);
        a ``Batch`` is checked in well under a millisecond, and the request
        sent is the same. A ``Batch`` names the same vectors for every point,
        so points with different vector names (an image point has no sparse
        vector) go in separate batches. Points are grouped by vector set, not
        by run, so text and image points that alternate still make at most
        one batch per set; order within a set is kept. If an id appears more
        than once, runs are kept instead, so the later write still wins.
        """
        batches: list[Batch] = []
        for group in QdrantUtils._group_points(points):
            vectors: dict[str, Any] = {}
            if group[0].dense_vector is not None:
                vectors["dense"] = [QdrantUtils._dense_list(p.dense_vector) for p in group]
            if group[0].sparse_vector is not None:
                vectors["sparse"] = [
                    QdrantSparseVector(
                        indices=p.sparse_vector.indices,
                        values=p.sparse_vector.values,
                    )
                    for p in group
                ]
            batches.append(
                Batch(
                    ids=[p.id for p in group],
                    vectors=vectors,
                    payloads=[p.payload for p in group],
                )
            )
        return batches

    @staticmethod
    def vector_points_to_grpc(points: list[VectorPoint]) -> list[grpc.PointStruct]:
        """The protobuf points a gRPC upsert sends, built once, in the order ``vector_points_to_batches`` sends them.

        Uses the ``Vector.dense`` / ``Vector.sparse`` fields (``Vector.data`` is deprecated and slower from float32).
        Pure CPU: the writer runs it on the ``vector-wire`` executor, before the governed upsert.
        """
        out: list[grpc.PointStruct] = []
        for group in QdrantUtils._group_points(points):
            for p in group:
                if isinstance(p.dense_vector, np.ndarray) and p.dense_vector.ndim == 1:  # any other shape takes the list path, which refuses it
                    # A float32 row is already the packed bytes the wire carries: parse them once instead of turning the row into a
                    # list of Python floats for the message to copy back into the same bytes.
                    point = grpc.PointStruct(
                        id=RestToGrpc.convert_extended_point_id(p.id), payload=RestToGrpc.convert_payload(p.payload),
                    )
                    point.MergeFromString(QdrantUtils._dense_point_bytes(p.dense_vector))
                    if p.sparse_vector is not None:
                        point.vectors.vectors.vectors["sparse"].CopyFrom(
                            grpc.Vector(sparse=grpc.SparseVector(indices=p.sparse_vector.indices, values=p.sparse_vector.values))
                        )
                    out.append(point)
                    continue
                named: dict[str, grpc.Vector] = {}
                if p.dense_vector is not None:
                    named["dense"] = grpc.Vector(dense=grpc.DenseVector(data=QdrantUtils._dense_list(p.dense_vector)))
                if p.sparse_vector is not None:
                    named["sparse"] = grpc.Vector(
                        sparse=grpc.SparseVector(indices=p.sparse_vector.indices, values=p.sparse_vector.values)
                    )
                out.append(
                    grpc.PointStruct(
                        id=RestToGrpc.convert_extended_point_id(p.id),
                        vectors=grpc.Vectors(vectors=grpc.NamedVectors(vectors=named)),
                        payload=RestToGrpc.convert_payload(p.payload),
                    )
                )
        return out

    @staticmethod
    def _dense_point_bytes(row: "np.ndarray") -> bytes:
        """The bytes a ``PointStruct`` that holds only this dense vector serialises to (the row's float32 values, little endian).

        ``PointStruct.vectors`` > ``Vectors.vectors`` > ``NamedVectors.vectors["dense"]`` (a map entry: key 1, value 2) >
        ``Vector.dense`` > ``DenseVector.data``. The field numbers are read from the message descriptors, never written as literals.
        """
        raw = row.astype("<f4", copy=False).tobytes()
        top = raw[3::4]  # the most significant byte of each float
        if b"\x7f" in top or b"\xff" in top:
            # Only an infinity or a NaN has an all-ones exponent, which puts 0x7f or 0xff here. A signalling NaN turns into a quiet one on
            # its way through a Python float, so it does here, and the bytes are the same for both paths. (No array call on the common
            # path: they release the interpreter lock, and the contention costs more than the check.)
            bits = np.frombuffer(raw, dtype="<u4").copy()
            nan = (bits & 0x7F800000 == 0x7F800000) & (bits & 0x007FFFFF != 0)
            bits[nan] |= 0x00400000
            raw = bits.tobytes()
        data = _length_delimited(_DENSE_DATA_FIELD, raw)
        entry = _DENSE_KEY + _length_delimited(2, _length_delimited(_VECTOR_DENSE_FIELD, data))
        return _length_delimited(_POINT_VECTORS_FIELD, _length_delimited(_VECTORS_VECTORS_FIELD, _length_delimited(_NAMED_VECTORS_FIELD, entry)))

    # ------------------------------------------------------------------
    # Search request conversion
    # ------------------------------------------------------------------

    @staticmethod
    def scope_node(node: "sx.Node") -> FieldCondition | Filter:
        """A scope tree (:mod:`~app.services.vector_db.scope_expr`) as a Qdrant condition. An empty ``should`` matches EVERY point in Qdrant, so
        FALSE is a match on an empty list (which matches none), never an empty ``should``."""
        if isinstance(node, sx.Has):
            return FieldCondition(key=node.field, match=MatchAny(any=list(node.values)))
        if isinstance(node, sx.Is):
            return FieldCondition(key=node.field, match=MatchValue(value=node.value))
        if isinstance(node, sx.Within):       # one of the values, and none outside them (MatchExcept on an array: any element outside)
            return Filter(must=[FieldCondition(key=node.field, match=MatchAny(any=list(node.values)))],
                          must_not=[FieldCondition(key=node.field, match=MatchExcept(**{"except": list(node.values)}))])
        if isinstance(node, sx.All):
            return Filter(must=[QdrantUtils.scope_node(p) for p in node.parts]) if node.parts else Filter(must=[])
        if isinstance(node, sx.Some):
            if not node.parts:
                return FieldCondition(key="metadata.orgId", match=MatchAny(any=[]))
            return Filter(should=[QdrantUtils.scope_node(p) for p in node.parts])
        return Filter(must_not=[QdrantUtils.scope_node(node.part)])

    @staticmethod
    def search_request_to_qdrant(
        req: HybridSearchRequest, quantization: Optional[DenseQuantization] = None, *, acorn: bool = False,
        scoped_idf: bool = False,
    ) -> list[QueryRequest]:
        """The request's legs (dense, then sparse) as Qdrant queries without payloads; fused by ``fuse_legs``.

        ``quantization`` is the collection's, which sets the dense leg's rescore defaults; ``acorn`` is whether the
        server takes ACORN on the dense leg. ``scoped_idf`` is whether it takes an IDF corpus on the sparse leg
        (``SCOPED_IDF_MIN_SERVER``): term rarity is then counted over the points the filter admits, so points outside it
        do not move the scores.
        """
        qdrant_filter = (
            QdrantUtils.filter_expression_to_qdrant(req.filter)
            if req.filter is not None
            else None
        )
        # The IDF corpus counts term rarity only over points whose read access the stamps establish. A deferring scope
        # admits undecided points for a later graph check (so retrieval keeps them), but counting rarity over them would
        # let a point the graph later hides move a readable hit's score; the corpus uses the established-read set instead.
        idf_filter = qdrant_filter
        if req.scope_filter is not None:
            # ANDed with the request's own filter, never in its place
            sx.check_size(req.scope_filter, "Qdrant")
            scope = QdrantUtils.scope_node(sx.admits(req.scope_filter))
            qdrant_filter = Filter(must=[scope] if qdrant_filter is None else [qdrant_filter, scope])
            read_scope = QdrantUtils.scope_node(sx.admits(replace(req.scope_filter, defer=False)))
            idf_filter = Filter(must=[read_scope] if idf_filter is None else [idf_filter, read_scope])
        # Each leg is searched with the whole filter, as Qdrant applies a fusion
        # query's filter to its prefetches: a leg's candidates are its best
        # ``limit * 2`` after the filter.
        # Each leg's query is given resolved (a ``NearestQuery``), so the client sends it without copying the vector.
        legs: list[QueryRequest] = []
        if req.dense_query is not None:
            legs.append(
                QueryRequest(
                    query=NearestQuery(nearest=req.dense_query),
                    using="dense",
                    limit=req.limit * 2 + TIE_MARGIN,
                    params=EXACT_SEARCH_PARAMS if req.exact else dense_search_params(quantization, acorn=acorn),
                    filter=qdrant_filter,
                    with_payload=False,
                )
            )
        if req.sparse_query is not None:
            legs.append(
                QueryRequest(
                    query=NearestQuery(nearest=QdrantSparseVector(
                        indices=req.sparse_query.indices,
                        values=req.sparse_query.values,
                    )),
                    using="sparse",
                    limit=req.limit * 2 + TIE_MARGIN,
                    params=(
                        SearchParams(idf=IdfCorpusParams(corpus=idf_filter))
                        if scoped_idf and idf_filter is not None else None
                    ),
                    filter=qdrant_filter,
                    with_payload=False,
                )
            )
        return legs

    @staticmethod
    def fuse_legs(legs: list[list[Any]], limit: int) -> list[tuple[str, float]]:
        """``(id, score)`` of the best ``limit`` points over the legs' answers, fused by RRF.

        Fused here rather than by Qdrant: Qdrant orders equal scores inside a leg
        differently on every call, and a tie that flips moves a point one place in
        that leg and changes its fused score. Each leg keeps Qdrant's order with its
        ties put in id order (``stable_ties``), and is cut to the depth Qdrant fuses
        (``limit * 2``), so the same query gives the same points and scores every
        time. The scores are Qdrant's own: ``1 / (2 + index)`` summed over the legs
        a point is in.
        """
        ranked = [[str(p.id) for p in QdrantUtils.stable_ties(points)[: limit * 2]] for points in legs]
        return rrf(ranked, limit)

    @staticmethod
    def stable_ties(points: list[Any]) -> list[Any]:
        """Qdrant's order, with each run of equal scores put in id order (:func:`app.services.vector_db.fusion.stable_ties`).

        Qdrant answers best first in the collection's own sense (higher for cosine and dot, lower for Euclid), so no direction is
        imposed: only equal scores, whose order Qdrant does not fix, are reordered.
        """
        return stable_ties(points)

    @staticmethod
    def tie_at_cut(points: list[Any], depth: int, asked: int) -> bool:
        """:func:`app.services.vector_db.fusion.tie_at_cut`: Qdrant chose which of the tied points to return, so the leg is read deeper."""
        return tie_at_cut(points, depth, asked)

    @staticmethod
    def qdrant_result_to_search_result(scored_point: Any) -> SearchResult:
        return SearchResult(
            id=str(scored_point.id),
            score=float(scored_point.score) if scored_point.score is not None else 0.0,
            payload=scored_point.payload or {},
        )

    # ------------------------------------------------------------------
    # Sparse vector conversion (kept for backward compatibility)
    # ------------------------------------------------------------------

    @staticmethod
    def to_generic_sparse_vector(sparse: Any) -> SparseVector:
        """Convert various sparse embedding formats to a generic SparseVector."""
        from app.services.vector_db.models import to_generic_sparse_vector
        return to_generic_sparse_vector(sparse)
