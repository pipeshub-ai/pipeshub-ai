"""Writes carry no ordering argument at any replication factor; id reads ask for every replica only inside
``strong_reads()`` on a replicated collection."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from qdrant_client.http.models import ReadConsistencyType

from app.services.vector_db.models import FieldCondition, FilterExpression, VectorPoint
from app.services.vector_db.qdrant import qdrant as qdrant_module
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService

ID = "2ecd54bc-c6bb-6338-de51-f61fcb4b88ef"


def _service(replication_factor: int | None, *, prefer_grpc: bool = False) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="h", port=6333, api_key="k", prefer_grpc=prefer_grpc, https=False, timeout=30))
    svc._client_kwargs = {"prefer_grpc": prefer_grpc}
    client = AsyncMock()
    params = SimpleNamespace(replication_factor=replication_factor)
    client.get_collection = AsyncMock(return_value=SimpleNamespace(config=SimpleNamespace(params=params)))
    client.retrieve = AsyncMock(return_value=[SimpleNamespace(id=ID, payload={})])
    svc.client = client
    return svc


def _point() -> VectorPoint:
    return VectorPoint(
        id=ID, dense_vector=np.zeros(4, dtype=np.float32), payload={"page_content": "x", "metadata": {"orgId": "o1", "virtualRecordId": "v"}}
    )


def _every_call_kwargs(client: AsyncMock) -> list[tuple[str, dict]]:
    return [(c[0], c.kwargs) for c in client.mock_calls if c[0] and not c[0].startswith("_")]


@pytest.mark.parametrize("rf", [None, 1, 2, 3])
@pytest.mark.parametrize("prefer_grpc", [False, True])
async def test_options_follow_replication_factor(rf: int | None, prefer_grpc: bool) -> None:
    svc = _service(rf, prefer_grpc=prefer_grpc)
    delete_filter = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="v")])
    prepared = await svc.prepare_points([_point()])
    await svc.upsert_points("records", prepared)
    await svc.delete_points("records", delete_filter)
    # No write names an ordering at any replication factor: the calls are today's, byte for byte.
    writes = [(name, kw) for name, kw in _every_call_kwargs(svc.client) if name in ("upsert", "delete")]
    assert {n for n, _ in writes} == {"upsert", "delete"}
    assert all("ordering" not in kw for _, kw in writes)
    # Outside strong_reads(): the id reads send no consistency argument either.
    await svc.existing_point_ids("records", [ID])
    await svc.retrieve_points("records", [ID])
    assert all("consistency" not in c.kwargs for c in svc.client.retrieve.mock_calls)
    assert svc.client.get_collection.await_count == 0, "outside strong_reads() the collection is not even looked up"

    svc.client.retrieve.reset_mock()
    with svc.strong_reads():
        await svc.existing_point_ids("records", [ID])
        await svc.retrieve_points("records", [ID])
    expected = ReadConsistencyType.ALL if (rf or 1) > 1 else None
    assert [c.kwargs.get("consistency") for c in svc.client.retrieve.mock_calls] == [expected, expected]
    assert svc.client.get_collection.await_count == 1, "the replication factor is read once and cached"


def test_no_write_in_the_service_names_an_ordering() -> None:
    source = Path(qdrant_module.__file__).read_text()
    assert not re.search(r"\bordering\b", source), "Qdrant's default ordering on every write"


async def test_strong_reads_is_scoped_to_the_task_that_set_it() -> None:
    svc = _service(2)
    seen: list[object] = []

    async def other() -> None:
        await svc.existing_point_ids("records", [ID])
        seen.append(svc.client.retrieve.mock_calls[-1].kwargs.get("consistency"))

    with svc.strong_reads():
        await asyncio.create_task(other())  # a task started inside copies the context: it is inside too
        seen.append("inside")
    svc.client.retrieve.reset_mock()
    await svc.existing_point_ids("records", [ID])
    assert seen == [ReadConsistencyType.ALL, "inside"]
    assert "consistency" not in svc.client.retrieve.mock_calls[0].kwargs
    # a task already running does not see it; an exception inside the block still leaves the flag off
    with pytest.raises(RuntimeError), svc.strong_reads():
        raise RuntimeError
    await svc.existing_point_ids("records", [ID])
    assert "consistency" not in svc.client.retrieve.mock_calls[-1].kwargs


async def test_replication_factor_cache_is_dropped_on_create_and_delete_and_a_failed_read_is_not_cached() -> None:
    svc = _service(2)
    with svc.strong_reads():
        await svc.existing_point_ids("records", [ID])
        await svc.existing_point_ids("records", [ID])
    assert svc.client.get_collection.await_count == 1
    await svc.delete_collection("records")
    with svc.strong_reads():
        await svc.existing_point_ids("records", [ID])
    assert svc.client.get_collection.await_count == 2

    svc.client.get_collection = AsyncMock(side_effect=[ConnectionError("down"), SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=2)))])
    svc._forget_replication("records")
    with svc.strong_reads(), pytest.raises(ConnectionError):
        await svc.existing_point_ids("records", [ID])  # an unknown factor is not read as one replica
    svc.client.retrieve.reset_mock()
    with svc.strong_reads():
        await svc.existing_point_ids("records", [ID])
    assert svc.client.retrieve.mock_calls[0].kwargs["consistency"] == ReadConsistencyType.ALL


async def _prime(svc: QdrantService) -> None:
    with svc.strong_reads():
        await svc.existing_point_ids("records", [ID])
    assert svc._replication_cache() == {"records": 2}


async def test_the_replication_factor_is_read_again_after_a_disconnect_a_connect_or_a_new_client(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(2)
    await _prime(svc)
    await svc.disconnect()
    assert svc._replication_cache() == {}

    svc = _service(2)
    await _prime(svc)
    monkeypatch.setattr(QdrantService, "_get_client_for_current_loop", lambda self: None)  # no client is built in this test
    await svc.connect()
    assert svc._replication_cache() == {}

    svc = _service(2)
    await _prime(svc)
    svc.client = AsyncMock()  # another client may reach another server
    assert svc._replication_cache() == {}


@pytest.mark.parametrize("invalidate", ["new_client", "disconnect", "forget_collection"])
async def test_a_factor_read_that_was_in_flight_during_an_invalidation_is_not_cached(invalidate: str) -> None:
    svc = _service(2)
    entered, release = asyncio.Event(), asyncio.Event()
    answer = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=3)))

    async def slow_get_collection(*_a: object, **_k: object) -> SimpleNamespace:
        entered.set()
        await release.wait()
        return answer

    svc.client.get_collection = slow_get_collection
    with svc.strong_reads():
        lookup = asyncio.create_task(svc._replication_factor("records"))
        await asyncio.wait_for(entered.wait(), 5)
        if invalidate == "new_client":
            svc.client = AsyncMock()
        elif invalidate == "disconnect":
            await svc.disconnect()
        else:
            svc._forget_replication("records")
        release.set()
        assert await asyncio.wait_for(lookup, 5) == 3  # the caller still gets its answer
    assert svc._replication_cache() == {}, "the answer read before the invalidation must not outlive it"


def test_the_transport_follows_the_client_that_is_assigned_not_the_stored_configuration() -> None:
    from qdrant_client import AsyncQdrantClient

    grpc_client = AsyncQdrantClient(url="http://127.0.0.1:1", prefer_grpc=True, check_compatibility=False)
    rest_client = AsyncQdrantClient(url="http://127.0.0.1:1", prefer_grpc=False, check_compatibility=False)
    svc = _service(None, prefer_grpc=True)  # configured for gRPC
    svc.client = rest_client
    assert svc._grpc_wire() is False
    assert svc.wire_costs().dense_per_dim == 25  # the REST charge
    svc2 = _service(None, prefer_grpc=False)  # configured for REST
    svc2.client = grpc_client
    assert svc2._grpc_wire() is True
    assert svc2.wire_costs().dense_per_dim == 4
    svc3 = _service(None, prefer_grpc=True)  # a stand-in that does not say defers to the configuration
    assert svc3._grpc_wire() is True


def test_interface_defaults_and_store_overrides() -> None:
    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import WireCosts

    assert IVectorDBService.wire_costs(MagicMock()) == WireCosts(320, 25, 36, 1.25, 24, True, 16_384)
