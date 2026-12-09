"""tests/support/wire_points.respread and wire_serialisers.rest_request_bytes."""

import asyncio
import random

import numpy as np

from tests.support import wire_points as wp
from tests.support import wire_serialisers as ws


def test_respread_cycles_shared_payloads_with_rows_of_their_own() -> None:
    rng = random.Random(7)
    built = wp.make_points(rng, 2, 8, shape="sentence", membership="small")
    out = wp.respread(rng, built, 5, 16)
    assert len(out) == 5
    for i, p in enumerate(out):
        src = built[i % 2]
        assert p.payload is src.payload and p.sparse_vector is src.sparse_vector  # shared, in input order
        assert p.dense_vector.shape == (16,) and p.dense_vector.dtype == np.float32
        assert abs(float(np.linalg.norm(p.dense_vector)) - 1.0) < 1e-5
    assert len({p.id for p in out} | {p.id for p in built}) == 7  # every id new
    assert len({id(p.dense_vector) for p in out}) == 5
    assert not np.array_equal(out[0].dense_vector, out[2].dense_vector)


def test_rest_request_bytes_reuses_one_client_and_closes_each_calls_transport() -> None:
    points = wp.make_points(random.Random(3), 3, 8, nnz=2)

    async def measure() -> tuple[int, bool]:
        n = await ws.rest_request_bytes(points)
        return n, ws._rest_client()._client.http.client._async_client.is_closed

    first = asyncio.run(measure())  # one event loop
    second = asyncio.run(measure())  # another: the cached client holds nothing bound to the first
    assert first[0] > 0 and first == second == (first[0], True)
    assert ws._rest_client() is ws._rest_client()
