"""Writes carry no ordering argument at any replication factor; id reads ask for every replica only inside
``strong_reads()`` on a replicated collection."""

from __future__ import annotations

import asyncio
import logging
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
from tests.support.log_capture import failure_line
from tests.support.qdrant_writes import completed_client

ID = "2ecd54bc-c6bb-6338-de51-f61fcb4b88ef"


def _service(replication_factor: int | None, *, prefer_grpc: bool = False) -> QdrantService:
    svc = QdrantService(QdrantConfig(host="h", port=6333, api_key="k", prefer_grpc=prefer_grpc, https=False, timeout=30))
    svc._client_kwargs = {"prefer_grpc": prefer_grpc}
    client = completed_client()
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
    assert {k: v[1] for k, v in svc._replication_cache().items()} == {"records": 2}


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
async def test_a_factor_read_that_was_in_flight_during_an_invalidation_is_read_again(invalidate: str) -> None:
    """The first answer (3) was read before the invalidation, so it may describe the old collection: it is neither cached nor returned."""
    svc = _service(2)
    entered, release = asyncio.Event(), asyncio.Event()
    stale = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=3)))
    fresh = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=2)))
    calls = 0

    async def get_collection(*_a: object, **_k: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        if calls > 1:
            return fresh
        entered.set()
        await release.wait()
        return stale

    svc.client.get_collection = get_collection
    lookup = asyncio.create_task(svc._replication_factor("records"))
    await asyncio.wait_for(entered.wait(), 5)
    if invalidate == "new_client":
        svc.client = AsyncMock()
        svc.client.get_collection = get_collection
    elif invalidate == "disconnect":
        await svc.disconnect()
        svc.client = AsyncMock()
        svc.client.get_collection = get_collection
    else:
        svc._forget_replication("records")
    release.set()
    assert await asyncio.wait_for(lookup, 5) == 2
    assert calls == 2 and svc._replication_cache()["records"][1] == 2


async def test_a_factor_that_keeps_changing_under_the_read_fails_the_read() -> None:
    svc = _service(2)

    async def get_collection(*_a: object, **_k: object) -> SimpleNamespace:
        svc._forget_replication("records")  # an invalidation during every attempt
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=1)))

    svc.client.get_collection = get_collection
    with pytest.raises(RuntimeError):
        await svc._replication_factor("records")


async def test_forgetting_one_collection_keeps_the_others_and_a_cached_factor_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _service(2)
    now = [1000.0]
    monkeypatch.setattr("app.services.vector_db.qdrant.qdrant.time.monotonic", lambda: now[0])
    await svc._replication_factor("a")
    await svc._replication_factor("b")
    svc._forget_replication("a")
    assert set(svc._replication_cache()) == {"b"}
    await svc._replication_factor("b")
    assert svc.client.get_collection.await_count == 2  # b came from the cache
    now[0] += 61.0  # another process may have changed the factor: it is read again
    await svc._replication_factor("b")
    assert svc.client.get_collection.await_count == 3


async def test_prepare_points_keeps_waiting_for_a_cancelled_build_so_the_caller_s_wire_hold_covers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    svc = _service(None, prefer_grpc=True)
    started, finish = threading.Event(), threading.Event()

    def slow_build(points: list) -> list:
        started.set()
        finish.wait(10)
        return list(points)

    monkeypatch.setattr("app.services.vector_db.qdrant.qdrant.QdrantUtils.vector_points_to_grpc", staticmethod(slow_build))
    task = asyncio.create_task(svc.prepare_points([_point()]))
    await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
    drained = asyncio.Event()
    shields: list[int] = []
    real_shield = asyncio.shield

    def spy(awaitable: object) -> object:
        shields.append(1)
        drained.set()  # installed after the first wait began, so the first call here is the drain after the cancellation
        return real_shield(awaitable)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "shield", spy)
    task.cancel()
    await asyncio.wait_for(drained.wait(), 5)
    await asyncio.sleep(0)  # let the task enter that wait
    assert not task.done(), "the cancelled call returned while its build was still running"
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)


async def test_a_strong_read_reads_the_factor_through_the_client_that_sends_it() -> None:
    svc = _service(2)
    first = svc.client
    entered, release = asyncio.Event(), asyncio.Event()
    real = first.get_collection.return_value

    async def slow(*_a: object, **_k: object) -> object:
        entered.set()
        await release.wait()
        return real  # factor 2, on the client the request is bound to

    first.get_collection = slow
    with svc.strong_reads():
        read = asyncio.create_task(svc.existing_point_ids("records", [ID]))
        await asyncio.wait_for(entered.wait(), 5)
        other = AsyncMock()
        other.get_collection = AsyncMock(return_value=SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(replication_factor=1))))
        svc.client = other  # replaced while the factor is being read
        release.set()
        await asyncio.wait_for(read, 5)
    assert first.retrieve.mock_calls[-1].kwargs["consistency"] == ReadConsistencyType.ALL
    other.retrieve.assert_not_called()
    assert svc._replication_cache() == {}, "a factor read for the old client must not be cached for the new one"


async def test_a_replaced_client_that_fails_to_close_is_logged_as_a_classified_failure_and_the_connect_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    svc = QdrantService(QdrantConfig(host="h", port=6333, api_key="k", prefer_grpc=False, https=False, timeout=30))
    built: list[MagicMock] = []

    def make_client(**kwargs: object) -> MagicMock:
        client = MagicMock()
        client.close = AsyncMock(side_effect=ConnectionError("SENTINEL-close-text"))
        built.append(client)
        return client

    monkeypatch.setattr("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient", make_client)
    await svc.connect()
    svc.config_service = QdrantConfig(host="h", port=6333, api_key="k", prefer_grpc=True, https=False, timeout=30)
    with caplog.at_level("WARNING"):
        await svc.connect()
    failure_line(caplog.records, "qdrant.replaced_client_close_failed", "unavailable", logging.WARNING, "SENTINEL-close-text")
    assert svc.client is built[1]


async def test_connecting_again_with_other_settings_replaces_the_clients_so_the_transport_follows_them(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = lambda grpc: QdrantConfig(host="h", port=6333, api_key="k", prefer_grpc=grpc, https=False, timeout=30)  # noqa: E731
    svc = QdrantService(cfg(False))
    svc._client_kwargs = None
    built: list[MagicMock] = []

    def make_client(**kwargs: object) -> MagicMock:
        client = MagicMock()
        client._client._prefer_grpc = kwargs["prefer_grpc"]
        client.close = AsyncMock()
        built.append(client)
        return client

    monkeypatch.setattr("app.services.vector_db.qdrant.qdrant.AsyncQdrantClient", make_client)
    await svc.connect()
    assert svc.client is built[0] and not svc._grpc_wire()
    svc.config_service = cfg(True)
    await svc.connect()
    assert svc.client is built[1], "the REST client was reused for settings that say gRPC"
    built[0].close.assert_awaited_once()
    assert svc.wire_costs().dense_per_dim == 4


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
