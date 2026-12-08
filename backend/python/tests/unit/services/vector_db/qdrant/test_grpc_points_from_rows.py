"""A float32 row becomes the same gRPC point bytes as the list of floats it holds, without the list.

The reference builder below is the one the adapter used before: ``DenseVector(data=row.tolist())``. Each shape must serialise to the
same deterministic bytes through both, and a store that reads the points sees no difference.
"""
from __future__ import annotations

import numpy as np
import pytest
from qdrant_client import grpc
from qdrant_client.conversions.conversion import RestToGrpc

from app.services.vector_db.models import SparseVector, VectorPoint
from app.services.vector_db.qdrant.utils import QdrantUtils

PAYLOAD = {"page_content": "block é 中", "metadata": {"orgId": "o", "blockId": "b1", "n": 3, "ok": True}}


def _reference(point: VectorPoint) -> grpc.PointStruct:
    named: dict[str, grpc.Vector] = {}
    if point.dense_vector is not None:
        dense = point.dense_vector.tolist() if isinstance(point.dense_vector, np.ndarray) else point.dense_vector
        named["dense"] = grpc.Vector(dense=grpc.DenseVector(data=dense))
    if point.sparse_vector is not None:
        named["sparse"] = grpc.Vector(sparse=grpc.SparseVector(indices=point.sparse_vector.indices, values=point.sparse_vector.values))
    return grpc.PointStruct(
        id=RestToGrpc.convert_extended_point_id(point.id),
        vectors=grpc.Vectors(vectors=grpc.NamedVectors(vectors=named)),
        payload=RestToGrpc.convert_payload(point.payload),
    )


def _row(values: list[float]) -> np.ndarray:
    return np.asarray(values, dtype=np.float32)


_BIG = (np.arange(8) * 0.37).astype(">f4")  # big endian: the product of an array is native, so it is cast after
assert _BIG.dtype.str == ">f4"
_STRIDED = (np.arange(32, dtype=np.float32) * 1.1)[::4]  # sliced after the product, which is contiguous: a native-endian strided view
assert not _STRIDED.flags.c_contiguous and _STRIDED.dtype.isnative
SHAPES = {
    "row": _row([0.1, -2.5, 3.75, 1e-30, 1e30, 0.0, 7.0, 8.0]),
    "row and sparse": _row([0.5] * 8),
    "sparse only": None,
    "nan inf and negative zero": _row([float("nan"), float("inf"), float("-inf"), -0.0, 0.0, 1.0, 2.0, 3.0]),
    "strided view": _STRIDED,
    "big endian": _BIG,
    "empty row": np.zeros(0, dtype=np.float32),
    "big endian strided": (np.arange(32) * 1.7).astype(">f4")[::4],
    "signalling nan": np.array([0x7F800001, 0x7FA00000, 0xFF800001, 0x3F800000], dtype=np.uint32).view(np.float32),
    "a row of one dimension": _row([2.5]),
    "empty payload": _row([1.0, 2.0, 3.0, 4.0]),
    "wide row": np.random.default_rng(3).standard_normal(1536).astype(np.float32),
    "a list stays a list": [0.25, 0.5, 0.75],
}


def _point(name: str) -> VectorPoint:
    dense = SHAPES[name]
    sparse = SparseVector(indices=[3, 17, 9000], values=[0.5, 1.5, 2.5]) if name in ("row and sparse", "sparse only") else None
    payload = {} if name == "empty payload" else dict(PAYLOAD)
    return VectorPoint(id="00000001-0000-4000-8000-000000000001", dense_vector=dense, sparse_vector=sparse, payload=payload)


@pytest.mark.parametrize("name", list(SHAPES))
def test_a_point_serialises_to_the_same_bytes_as_the_reference_builder(name: str) -> None:
    point = _point(name)
    built = QdrantUtils.vector_points_to_grpc([point])
    assert len(built) == 1
    assert built[0].SerializeToString(deterministic=True) == _reference(point).SerializeToString(deterministic=True)


def test_a_two_dimensional_row_is_refused_as_the_list_path_refused_it() -> None:
    point = VectorPoint(id="00000001-0000-4000-8000-000000000001", dense_vector=np.ones((1, 4), dtype=np.float32), payload=dict(PAYLOAD))
    with pytest.raises(TypeError):
        _reference(point)
    with pytest.raises(TypeError):
        QdrantUtils.vector_points_to_grpc([point])


def test_the_big_endian_case_is_not_native() -> None:
    # The byte-equality case for big-endian rows must really be one, or dropping the little-endian cast would go unnoticed.
    assert SHAPES["big endian"].dtype.str == ">f4" and SHAPES["big endian strided"].dtype.str == ">f4"


@pytest.mark.parametrize("name", [n for n in SHAPES if SHAPES[n] is not None and not isinstance(SHAPES[n], list)])
def test_the_dense_values_read_back_are_the_rows_values(name: str) -> None:
    point = _point(name)
    built = QdrantUtils.vector_points_to_grpc([point])[0]
    got = list(built.vectors.vectors.vectors["dense"].dense.data)
    want = point.dense_vector.astype("<f4").tolist()
    assert np.array_equal(np.asarray(got, dtype=np.float32), np.asarray(want, dtype=np.float32), equal_nan=True)


def test_a_batch_keeps_the_order_of_its_points() -> None:
    points = [VectorPoint(id=f"00000001-0000-4000-8000-{i:012x}", dense_vector=_row([float(i)] * 4), payload={"i": i}) for i in range(6)]
    built = QdrantUtils.vector_points_to_grpc(points)
    assert [b.payload["i"].integer_value for b in built] == list(range(6))


def test_the_field_numbers_come_from_the_message_descriptors() -> None:
    # A client upgrade that renumbers a field changes these, and the byte-equality tests above then fail instead of the store.
    from app.services.vector_db.qdrant import utils

    assert utils._DENSE_DATA_FIELD == grpc.DenseVector.DESCRIPTOR.fields_by_name["data"].number
    assert utils._POINT_VECTORS_FIELD == grpc.PointStruct.DESCRIPTOR.fields_by_name["vectors"].number


@pytest.mark.parametrize("dim", [128, 384, 768, 1536, 3072])
def test_the_built_bytes_bound_what_a_built_flush_holds_in_memory(dim: int) -> None:
    """The gate is charged ``built_bytes`` for a flush built up front; it must not be below the resident size of the built messages."""
    import gc

    import psutil
    from qdrant_client import AsyncQdrantClient

    from app.modules.transformers import vector_budget as vb
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    svc = QdrantService(QdrantConfig(host="localhost", port=9, grpc_port=9))
    svc.client = AsyncQdrantClient(host="localhost", port=9, grpc_port=9, prefer_grpc=True, check_compatibility=False)
    rng = np.random.default_rng(31337)
    points = [
        VectorPoint(
            id=f"00000000-0000-4000-8000-{i:012d}", dense_vector=rng.standard_normal(dim).astype(np.float32),
            payload={"page_content": "sentence text " * 20, "metadata": {"orgId": "org-1", "virtualRecordId": "vr-1", "blockId": f"b{i}", "recordName": "doc.pdf", "isBlock": True}},
        )
        for i in range(500)
    ]
    charged = vb.built_bytes(svc, points)
    QdrantUtils.vector_points_to_grpc(points[:10])
    gc.collect()
    proc = psutil.Process()
    before = proc.memory_info().rss
    held = [QdrantUtils.vector_points_to_grpc(points) for _ in range(12)]
    gc.collect()
    per_flush = (proc.memory_info().rss - before) / len(held)
    assert charged >= per_flush, f"{dim}-d: charged {charged} B for a flush that holds {per_flush:.0f} B"
    del held
