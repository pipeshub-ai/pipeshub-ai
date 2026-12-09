"""The byte budget that bounds what vector writes hold in memory, and the size functions that charge it.

One process-wide ``ByteBudget`` bounds the buffers of every record being written (a batch of points waiting for its
flush), and one ``WireSlots`` gate bounds the transient a store builds while it serialises a flush. They are carved out
of one capacity: buffers get three quarters, the wire gate a quarter, so a flush never waits on buffer space and the two
cannot starve each other.

The charge is a measured upper bound (``tests/unit/services/llm_gateway/test_byte_budget.py``), not an
accounting of every byte, so ``resize_down`` is the only thing the writer does with a reservation after it was granted.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.llm_gateway.limiter import ByteBudget, WireSlots
from app.services.permissions.scope_fields import ACL_SCOPE_FIELD, PATH_IDS_FIELD
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import SparseVector, VectorPoint, WireCosts

logger = logging.getLogger(__name__)

BUFFER_BYTES_ENV = "EMBEDDING_VECTOR_BUFFER_BYTES"
MIN_CAPACITY_BYTES = 64 * 1024 * 1024
#: The writer's share of the process's memory when the knob is unset.
MEMORY_SHARE = 0.10
#: Buffers get this share of the capacity, the wire gate the rest.
BUFFER_SHARE = 0.75

#: Largest flush, and the fewest points a flush is cut to however large each is.
MAX_FLUSH_POINTS = 500
MIN_FLUSH_POINTS = 50

# One point's cost besides its vector and text, measured at <= 4 KiB for the sentence and block shapes.
POINT_OVERHEAD_BYTES = 4096
# A sparse vector kept as Python lists costs this much per non-zero.
SPARSE_BYTES_PER_NNZ = 68
# A provider's float list costs this much per dimension while a batch is in flight (a Python float and its list slot).
LIST_BYTES_PER_DIM = 32


def batch_bytes(n: int, dims: int, text_bytes: int) -> int:
    """Bytes ``n`` points occupy while a provider's lists are in flight: what the embedding call reserves before it sends."""
    return n * (LIST_BYTES_PER_DIM * dims + POINT_OVERHEAD_BYTES) + text_bytes


# Every point's payload carries these arrays as lists of its own (``vector_point_payload``), 8 B per slot, the id strings shared.
ID_ARRAY_KEYS = (CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD, ROOT_RECORD_GROUP_IDS_FIELD, PATH_IDS_FIELD, ACL_SCOPE_FIELD)
ID_SLOT_BYTES = 8
TEXT_KEY = "page_content"


def membership_id_count(payload: Mapping[str, Any]) -> int:
    """The ids in a payload's five membership and scope arrays: the one count the caller's ``ids_extra_bytes`` and
    ``point_charge`` both use, so a reservation and the sum of its points' charges count the same ids."""
    total = 0
    for key in ID_ARRAY_KEYS:
        value = payload.get(key)
        if isinstance(value, (list, tuple)):
            total += len(value)
    return total


def ids_extra_bytes(n: int, ids: int) -> int:
    """What the membership arrays add to ``batch_bytes``: ``n`` points, each copying ``ids`` list slots."""
    return ID_SLOT_BYTES * n * ids


def _nnz(sparse: SparseVector | None) -> int:
    return len(sparse.indices) if sparse is not None else 0


def sparse_extra_bytes(sparse: Iterable[SparseVector | None] | None) -> int:
    """What a batch's sparse vectors add to ``batch_bytes``; 0 for a store without sparse vectors (``None`` entries)."""
    if sparse is None:
        return 0
    return SPARSE_BYTES_PER_NNZ * sum(_nnz(s) for s in sparse)


def _text(point: VectorPoint) -> str | None:
    text = (point.payload or {}).get(TEXT_KEY)
    return text if isinstance(text, str) else None


#: The header of a non-ASCII compact ``str``, measured on this interpreter (a one-character BMP string is that header plus 2 B and a NUL of 2 B).
_NON_ASCII_HEADER = sys.getsizeof(chr(0x100)) - 4


def _utf8_bound(text: str) -> int:
    """Bound on the UTF-8 copy a C API (protobuf, the HTTP client, asyncpg) caches on ``text`` later; 0 for ASCII (the copy is the ``str``)."""
    if text.isascii():
        return 0
    n = len(text)
    k = (sys.getsizeof(text) - _NON_ASCII_HEADER) // (n + 1)  # bytes per character of the ``str`` itself: 1, 2 or 4
    return min(k + 1, 4) * n + 1


def text_charge(text: str) -> int:
    """The text's CPython memory: its ``str`` (with any UTF-8 copy already cached on it) and the bound on one cached later. O(1)."""
    return sys.getsizeof(text) + _utf8_bound(text)


def text_reserve(text: str) -> int:
    """What the reserve side holds for a text: ``text_charge`` plus the largest UTF-8 copy that can be cached between the
    reservation and the hand-over, so ``point_charge`` never exceeds what was reserved."""
    return text_charge(text) + (0 if text.isascii() else 4 * len(text) + 1)


def _text_charge(point: VectorPoint) -> int:
    text = _text(point)
    return text_charge(text) if text is not None else 0


def _text_reserve(point: VectorPoint) -> int:
    text = _text(point)
    return text_reserve(text) if text is not None else 0


def point_charge(point: VectorPoint) -> int:
    """What one point holds once its dense vector is a float32 row: ``4d + text + 4,096 + 68 * nnz + 8 * ids``.

    Never more than its share of ``batch_bytes + sparse_extra_bytes + ids_extra_bytes``, so handing a reservation over only shrinks it.
    """
    dims = 0 if point.dense_vector is None else len(point.dense_vector)
    return (
        4 * dims + _text_charge(point) + POINT_OVERHEAD_BYTES + SPARSE_BYTES_PER_NNZ * _nnz(point.sparse_vector)
        + ID_SLOT_BYTES * membership_id_count(point.payload or {})
    )


@dataclass(frozen=True)
class PointSize:
    """The three lengths of a point that its wire bytes need and only the point can tell, taken once when it is pushed."""

    payload_bytes: int
    keys: int
    text_bytes: int


def _json_len(value: Any) -> int:  # noqa: ANN401
    return len(json.dumps(value, default=str))


class PayloadSizer:
    """Sizes points for one store (``costs``): O(1) in dimensions and text, and a pointer compare over the membership ids.

    ``payload_bytes`` is ``len(json.dumps(payload without its text, default=str))``, exactly. The five id arrays are the
    bulk of a large payload and equal on every point of a record, so each array's JSON length is cached with **a copy** of
    the list it was measured on and measured again only when a point's list differs from that copy (equal lists of the same
    string objects compare in C; a list mutated in place after it was sized still differs from the copy).
    """

    def __init__(self, costs: WireCosts) -> None:
        self._escaped = costs.text_escaped
        self._arrays: dict[str, tuple[list[Any], int]] = {}

    def _array_len(self, key: str, value: list[Any]) -> int:
        # The cache holds only copies of lists of str (what the builders produce), so a list equal to one is a list of str and
        # encodes alike. Any other list (numbers that compare equal and encode differently, nested lists mutated in place,
        # values whose comparison raises) is encoded in full and never cached.
        cached = self._arrays.get(key)
        if cached is not None and type(value) is list:
            try:
                if cached[0] == value:
                    return cached[1]
            except Exception:  # (a comparison that raises is a list that is not the cached one)
                pass
        n = _json_len(value)
        if type(value) is list and all(type(x) is str for x in value):
            self._arrays[key] = (list(value), n)
        return n

    def measure(self, point: VectorPoint) -> PointSize:
        payload = point.payload or {}
        rest = {k: v for k, v in payload.items() if k != TEXT_KEY and not (k in ID_ARRAY_KEYS and isinstance(v, list))}
        arrays = [(k, payload[k]) for k in ID_ARRAY_KEYS if isinstance(payload.get(k), list)]
        members_rest = len(rest)
        total = _json_len(rest)
        if arrays:
            inner = sum(_json_len(k) + 2 + self._array_len(k, v) for k, v in arrays)
            # `{` + members joined by ", " + `}`: the arrays' members join the rest's with one separator each
            total += inner + 2 * (len(arrays) if members_rest else len(arrays) - 1)
        metadata = payload.get("metadata")
        keys = len(payload) + (len(metadata) if isinstance(metadata, dict) else 0)
        text = _text(point)
        if text is None:
            text_bytes = 0
        elif self._escaped:
            text_bytes = len(json.encoder.encode_basestring(text).encode("utf-8", "surrogatepass")) - 2
        else:
            text_bytes = len(text.encode("utf-8", "surrogatepass"))
        return PointSize(total, keys, text_bytes)


def wire_bytes(costs: WireCosts, point: VectorPoint, size: PointSize) -> int:
    """An upper bound on the bytes the store's client library emits for ``point``, rounded up to an integer."""
    dims = 0 if point.dense_vector is None else len(point.dense_vector)
    return math.ceil(
        costs.per_point + costs.dense_per_dim * dims + costs.sparse_per_nnz * _nnz(point.sparse_vector)
        + costs.payload_factor * size.payload_bytes + costs.per_key * size.keys + size.text_bytes
    )


def wire_take(store: IVectorDBService, dims: int, points: Sequence[VectorPoint], sizes: Sequence[PointSize] | None = None) -> int:
    """Bytes a flush of ``points`` needs on the wire gate while the store serialises it: the store's ``per_flush`` once, plus
    each point's ``wire_bytes`` (``dims`` is kept for the callers
    that group by dimension; each point's own length is what is counted). ``sizes`` are the points' ``PayloadSizer``
    results from when they were pushed, computed here when absent."""
    if not points:
        return 0  # an empty flush is never sent: it takes nothing, not even ``per_flush``
    costs = store.wire_costs()
    sized = sizes if sizes is not None else _sizes(costs, points)
    return costs.per_flush + sum(wire_bytes(costs, p, z) for p, z in zip(points, sized, strict=True))


def built_bytes(store: IVectorDBService, points: Sequence[VectorPoint], sizes: Sequence[PointSize] | None = None) -> int:
    """What a flush holds beyond its points while the store has built its messages up front, an upper bound (0 for a store that builds
    nothing). The writer takes it from the wire gate with the flush's wire take and gives it back with it, so the gate bounds the real
    memory of built flushes; a reservation cannot be grown (it only shrinks), and a flush never waits on the byte budget."""
    if not points:
        return 0
    costs = store.wire_costs()
    if not (costs.built_per_point or costs.built_per_dim or costs.built_payload_factor):
        return 0
    sized = sizes if sizes is not None else _sizes(costs, points)
    return sum(_built_point(costs, p, z) for p, z in zip(points, sized, strict=True))


def _built_point(costs: WireCosts, point: VectorPoint, size: PointSize) -> int:
    """One point's share of ``built_bytes`` (0 for a store that builds nothing)."""
    return math.ceil(
        costs.built_per_point + costs.built_per_dim * (0 if point.dense_vector is None else len(point.dense_vector))
        + costs.built_payload_factor * (size.payload_bytes + size.text_bytes)
    )


def _sizes(costs: WireCosts, points: Sequence[VectorPoint]) -> list[PointSize]:
    sizer = PayloadSizer(costs)
    return [sizer.measure(p) for p in points]


def flush_points(store: IVectorDBService, dims: int, wire_reserve: int | None = None) -> int:
    """The most points one flush holds: what the wire gate takes, after the flush's own ``per_flush``, at a point's fixed and dense
    bytes alone, within 50 and 500."""
    reserve = wire_slots().limit if wire_reserve is None else wire_reserve
    c = store.wire_costs()
    per_point = max(1.0, c.per_point + c.dense_per_dim * dims + c.built_per_point + c.built_per_dim * dims)
    return min(MAX_FLUSH_POINTS, max(MIN_FLUSH_POINTS, math.floor(max(reserve - c.per_flush, 0) / per_point)))


def cut_flush(
    store: IVectorDBService, dims: int, points: Sequence[VectorPoint], wire_reserve: int | None = None,
    sizes: Sequence[PointSize] | None = None,
) -> int:
    """How many of ``points`` (in order) go in the next flush.

    At most ``flush_points``, ending at the last point whose running ``wire_bytes`` and built bytes, from the flush's ``per_flush``, still fit the gate, and never fewer
    than 50 (or all of them when there are fewer): a 50-point flush that is still over the gate is granted alone.
    """
    reserve = wire_slots().limit if wire_reserve is None else wire_reserve
    costs = store.wire_costs()
    limit = min(len(points), flush_points(store, dims, reserve))
    running = costs.per_flush if limit else 0
    fit = 0
    sizer = PayloadSizer(costs) if sizes is None else None
    for i in range(limit):
        size = sizes[i] if sizes is not None else sizer.measure(points[i])  # type: ignore[union-attr]
        running += wire_bytes(costs, points[i], size) + _built_point(costs, points[i], size)
        if running > reserve:
            break
        fit = i + 1
    return max(fit, min(len(points), MIN_FLUSH_POINTS))


def undersized(capacity: int, store: IVectorDBService, dims: int, one_batch: Sequence[VectorPoint]) -> bool:
    """Whether ``capacity`` cannot hold one batch plus one flush's wire take (start-up warns, as that record would wait on itself)."""
    ids = max((membership_id_count(p.payload or {}) for p in one_batch), default=0)
    text = sum(_text_reserve(p) for p in one_batch)
    sparse = sum(_nnz(p.sparse_vector) for p in one_batch)
    batch = batch_bytes(len(one_batch), dims, text) + SPARSE_BYTES_PER_NNZ * sparse + ids_extra_bytes(len(one_batch), ids)
    cut = one_batch[: cut_flush(store, dims, one_batch, capacity // 4)]
    flush = wire_take(store, dims, cut) + built_bytes(store, cut)
    return capacity < batch + flush


def _default_capacity() -> int:
    from app.services.resource_governor.probe import _resolve_memory
    from app.utils.indexing_workers import indexing_worker_count

    total, _working, _source = _resolve_memory()
    if not total:
        return MIN_CAPACITY_BYTES
    return max(MIN_CAPACITY_BYTES, int(MEMORY_SHARE * total / indexing_worker_count()))


def vector_budget_capacity() -> int:
    """``EMBEDDING_VECTOR_BUFFER_BYTES``, or ``max(64 MiB, 10% of the process's memory / indexing workers)``."""
    raw = os.environ.get(BUFFER_BYTES_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
        logger.warning("vector_budget.invalid_env", extra={"env": BUFFER_BYTES_ENV})
    return _default_capacity()


class _Process:
    lock = threading.Lock()
    budget: ByteBudget | None = None
    wire: WireSlots | None = None


def _build() -> None:
    capacity = vector_budget_capacity()
    wire_reserve = capacity // 4
    _Process.budget = ByteBudget(capacity, buffer_share=capacity - wire_reserve)
    _Process.wire = WireSlots(max(1, wire_reserve))
    logger.info(
        "vector_budget.ready",
        extra={"capacity_bytes": capacity, "buffer_bytes": capacity - wire_reserve, "wire_bytes": wire_reserve},
    )


def vector_budget() -> ByteBudget:
    """The process-wide buffer budget (three quarters of the capacity)."""
    with _Process.lock:
        if _Process.budget is None:
            _build()
        assert _Process.budget is not None
        return _Process.budget


def wire_slots() -> WireSlots:
    """The process-wide wire gate (a quarter of the capacity)."""
    with _Process.lock:
        if _Process.wire is None:
            _build()
        assert _Process.wire is not None
        return _Process.wire


def reset_vector_budget_for_tests(capacity: int | None = None) -> None:
    """Drop the process-wide objects (or rebuild them at ``capacity``). Tests only."""
    with _Process.lock:
        _Process.budget = None
        _Process.wire = None
        if capacity is not None:
            wire_reserve = capacity // 4
            _Process.budget = ByteBudget(capacity, buffer_share=capacity - wire_reserve)
            _Process.wire = WireSlots(max(1, wire_reserve))


__all__ = [
    "BUFFER_BYTES_ENV", "PayloadSizer", "PointSize", "batch_bytes", "cut_flush", "flush_points", "ids_extra_bytes",
    "membership_id_count", "point_charge", "sparse_extra_bytes", "text_charge", "text_reserve", "undersized", "vector_budget", "vector_budget_capacity",
    "built_bytes", "wire_bytes", "wire_slots", "wire_take",
]
