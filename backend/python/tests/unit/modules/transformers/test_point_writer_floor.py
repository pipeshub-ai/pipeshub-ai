"""At the smallest byte budget (64 MiB: a wire gate of 16 MiB) a flush of built gRPC messages is cut to fit the gate, so it is granted
normally and flushes of several records still run together; it is not 500 points that take more than the whole gate."""
from __future__ import annotations

import asyncio

import numpy as np
import pytest

from app.modules.transformers import vector_budget as vb
from app.modules.transformers.point_writer import PointWriter, PrecisionKey
from app.services.llm_gateway.limiter import ByteBudget, WireSlots
from app.services.vector_db.models import VectorPoint, WireCosts

KEY = PrecisionKey(None, None, False)
def _grpc_costs() -> WireCosts:
    """The coefficients the Qdrant service gives a gRPC client, so a change to them is exercised here too."""
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    svc = QdrantService(QdrantConfig(host="localhost", port=9, grpc_port=9))
    svc._client_kwargs = {"prefer_grpc": True}
    costs = svc.wire_costs()
    assert costs.built_per_point > 0, "not the gRPC coefficients"
    return costs


GRPC = _grpc_costs()
CAP = 64 * 1024 * 1024
GATE = CAP // 4


class Store:
    def __init__(self, write_s: float = 0.01) -> None:
        self.write_s, self.in_store, self.max_in_store, self.sizes = write_s, 0, 0, []

    def wire_costs(self) -> WireCosts:
        return GRPC

    async def prepare_points(self, points: list[VectorPoint]) -> list[VectorPoint]:
        return points

    async def upsert_points(self, *, collection_name, points) -> None:
        self.in_store += 1
        self.max_in_store = max(self.max_in_store, self.in_store)
        self.sizes.append(len(points))
        await asyncio.sleep(self.write_s)
        self.in_store -= 1


def _points(n: int, dims: int, start: int = 0) -> list[VectorPoint]:
    rows = np.random.default_rng(start).standard_normal((n, dims)).astype(np.float32)
    return [VectorPoint(id=f"p{start + i}", dense_vector=rows[i], payload={"page_content": "sentence " * 30, "metadata": {"orgId": "o", "blockId": f"b{i}"}}) for i in range(n)]


@pytest.mark.parametrize("dims", [384, 1536, 3072])
def test_a_flush_is_cut_so_that_its_wire_and_built_bytes_fit_the_gate(dims: int) -> None:
    points = _points(500, dims)
    sizer = vb.PayloadSizer(GRPC)
    sizes = [sizer.measure(p) for p in points]
    cut = vb.cut_flush(Store(), dims, points, GATE, sizes)
    taken = vb.wire_take(Store(), dims, points[:cut], sizes[:cut]) + vb.built_bytes(Store(), points[:cut], sizes[:cut])
    assert taken <= GATE or cut == vb.MIN_FLUSH_POINTS, f"{dims}-d: {cut} points take {taken} of a gate of {GATE}"
    if dims == 3072:
        assert cut < 500, "at this size 500 points do not fit the gate with their built messages"
    else:
        assert cut == 500


@pytest.mark.parametrize("dims", [1536, 3072])
async def test_no_flush_is_granted_alone_for_being_larger_than_the_gate_at_the_floor(dims: int) -> None:
    budget = ByteBudget(CAP, buffer_share=CAP * 3 // 4)
    wire = WireSlots(GATE)
    store = Store()
    takes: list[int] = []
    real = wire.take

    def spy(n: int) -> object:
        takes.append(n)
        return real(n)

    wire.take = spy  # type: ignore[method-assign]

    async def record(r: int) -> None:
        async with PointWriter(store, "c", dims=dims, budget=budget, wire=wire, linger_s=0.01) as w:
            for i in range(6):
                pts = _points(100, dims, r * 1000 + i * 100)
                await w.push(pts, [None] * 100, None, KEY)
            await w.drain()

    await asyncio.wait_for(asyncio.gather(*[record(r) for r in range(8)]), 60)
    assert takes and max(takes) <= GATE, f"a flush took {max(takes)} of a gate of {GATE}"
    assert store.max_in_store > 1, "flushes of several records run together at the floor"
    assert budget.held == 0 and wire.in_use == 0


def test_the_start_up_check_counts_built_bytes() -> None:
    points = _points(500, 3072)
    capacity = vb.batch_bytes(500, 3072, sum(vb.text_reserve(p.payload["page_content"]) for p in points))
    wire_only = vb.wire_take(Store(), 3072, points[:50])
    assert vb.undersized(capacity + wire_only, Store(), 3072, points) is True, "the batch plus the built flush does not fit"
