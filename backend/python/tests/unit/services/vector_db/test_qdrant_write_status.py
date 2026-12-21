"""A Qdrant write the server did not complete is an error: only ``completed`` means the points are applied."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from unittest.mock import AsyncMock

pytest.importorskip("qdrant_client", reason="qdrant_client not installed")

from qdrant_client.http.models import UpdateStatus

from app.services.vector_db.models import FieldCondition as GenericFieldCondition
from app.services.vector_db.models import (
    FilterExpression,
    SearchFailureKind,
    VectorPoint,
    VectorWriteNotCompleted,
)
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.traffic import transient_failure_kind
from tests.support.platform_event_capture import event_calls
from tests.support.qdrant_writes import completed_client, update_result

ORG = "a" * 24
BAD = [UpdateStatus.WAIT_TIMEOUT, UpdateStatus.ACKNOWLEDGED]


class _RecordingCounter:
    def __init__(self) -> None:
        self.incs: list[tuple[str, ...]] = []

    def inc(self, *labels: str, value: float = 1.0) -> None:
        self.incs.append(labels)


@pytest.fixture(autouse=True)
def counter() -> Iterator[_RecordingCounter]:
    recording = _RecordingCounter()
    with event_calls("vector.write.status_reported", "operation", "status", to=recording.inc):
        yield recording


def _service(client) -> QdrantService:
    svc = QdrantService(QdrantConfig("localhost", 6333, "", True, False, 180))
    svc.client = client
    return svc


def _grpc_service(client) -> QdrantService:
    svc = _service(client)
    svc._client_kwargs = {"prefer_grpc": True, "check_compatibility": False}
    return svc


async def _upsert_prepared(s: QdrantService) -> None:
    prepared = await s.prepare_points([VectorPoint(id="p", dense_vector=[1.0], payload={"metadata": {"orgId": ORG}})])
    assert type(prepared).__name__ == "PreparedGrpcPoints"
    await s.upsert_points("c", prepared)


def _filter() -> FilterExpression:
    return FilterExpression(must=[GenericFieldCondition(key="metadata.orgId", value=ORG),
                                   GenericFieldCondition(key="metadata.virtualRecordId", value="v1")])


async def _upsert(s: QdrantService) -> None:
    await s.upsert_points("c", [VectorPoint(id="p", dense_vector=[1.0], payload={"metadata": {"orgId": ORG}})])


async def _delete(s: QdrantService) -> None:
    await s.delete_points("c", _filter())


async def _overwrite(s: QdrantService) -> None:
    await s.overwrite_payload("c", {"a": 1}, _filter())


async def _set(s: QdrantService) -> None:
    await s.set_payload("c", {"a": 1}, _filter())


async def _by_ids(s: QdrantService) -> None:
    await s.update_payload_by_ids("c", ["p"], {"a": 1}, org_id=ORG)


async def _batch(s: QdrantService) -> None:
    await s.update_payloads_by_ids("c", {"p": {"a": 1}}, org_id=ORG, fence=1)


OPS = {
    "upsert": (_upsert, "upsert"),
    "delete": (_delete, "delete"),
    "overwrite_payload": (_overwrite, "overwrite_payload"),
    "set_payload": (_set, "set_payload"),
    "set_payload_by_ids": (_by_ids, "set_payload"),
    "batch_update_points": (_batch, "batch_update_points"),
}


def _client_returning(method: str, result) -> AsyncMock:
    client = completed_client()
    client.set_payload.side_effect = None
    if method == "batch_update_points":
        client.batch_update_points.side_effect = None
    getattr(client, method).return_value = result
    return client


METHOD = {"upsert": "upsert", "delete": "delete", "overwrite_payload": "overwrite_payload", "set_payload": "set_payload",
          "set_payload_by_ids": "set_payload", "batch_update_points": "batch_update_points"}


@pytest.mark.parametrize("status", BAD, ids=lambda s: s.value)
@pytest.mark.parametrize("name", OPS)
async def test_non_completed_status_raises(name: str, status: UpdateStatus, counter: _RecordingCounter) -> None:
    run, op = OPS[name]
    result = [update_result(status)] if name == "batch_update_points" else update_result(status)
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await run(_service(_client_returning(METHOD[name], result)))
    assert (caught.value.op, caught.value.status) == (op, status.value)
    assert counter.incs == [(op, status.value)]


@pytest.mark.parametrize("name", OPS)
async def test_completed_passes_and_is_counted(name: str, counter: _RecordingCounter) -> None:
    run, op = OPS[name]
    await run(_service(completed_client()))
    assert counter.incs and set(counter.incs) == {(op, "completed")}


@pytest.mark.parametrize("status", BAD, ids=lambda s: s.value)
async def test_a_prepared_grpc_upsert_that_is_not_completed_raises(status: UpdateStatus, counter: _RecordingCounter) -> None:
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _upsert_prepared(_grpc_service(_client_returning("upsert", update_result(status))))
    assert (caught.value.op, caught.value.status) == ("upsert", status.value)
    assert counter.incs == [("upsert", status.value)]


async def test_a_completed_prepared_grpc_upsert_is_counted(counter: _RecordingCounter) -> None:
    await _upsert_prepared(_grpc_service(completed_client()))
    assert counter.incs == [("upsert", "completed")]


async def test_one_failed_element_of_a_batch_fails_the_call() -> None:
    client = _client_returning("batch_update_points", [update_result(), update_result(UpdateStatus.WAIT_TIMEOUT)])
    with pytest.raises(VectorWriteNotCompleted):
        await _batch(_service(client))


async def test_a_result_without_a_status_is_not_completed() -> None:
    client = _client_returning("upsert", object())
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _upsert(_service(client))
    assert caught.value.status == "unknown"


async def test_clock_rejected_value_error_is_mapped(counter: _RecordingCounter) -> None:
    client = completed_client()
    client.upsert.side_effect = ValueError("invalid UpdateStatus model: 3")
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _upsert(_service(client))
    assert caught.value.status == "clock_rejected"
    assert counter.incs == [("upsert", "clock_rejected")]


async def test_any_other_value_error_propagates_unchanged() -> None:
    client = completed_client()
    client.upsert.side_effect = ValueError("invalid UpdateStatus model: 4")
    with pytest.raises(ValueError, match="model: 4"):
        await _upsert(_service(client))


def test_the_pinned_client_raises_the_message_the_mapping_reads() -> None:
    from qdrant_client.conversions.conversion import GrpcToRest
    from qdrant_client.grpc import UpdateStatus as GrpcStatus  # noqa: F401  (import proves the enum exists)

    with pytest.raises(ValueError) as caught:
        GrpcToRest.convert_update_status(3)
    assert str(caught.value) == "invalid UpdateStatus model: 3"


@pytest.mark.parametrize(("status", "kind"), [("wait_timeout", SearchFailureKind.TIMEOUT), ("acknowledged", None), ("clock_rejected", None)])
def test_only_a_wait_timeout_reads_as_a_slow_store(status: str, kind) -> None:
    assert transient_failure_kind(_service(completed_client()), VectorWriteNotCompleted("upsert", status)) is kind


@pytest.mark.parametrize("status", BAD, ids=lambda s: s.value)
async def test_a_nested_part_of_a_set_payload_that_is_not_completed_fails_the_call(status: UpdateStatus, counter: _RecordingCounter) -> None:
    """A dotted key is written as one call for the flat keys and one for each object it names. The first completes; the nested one is not completed
    by the server: the call raises, naming that status, instead of ending as a success with half the payload unwritten."""
    client = completed_client()
    client.set_payload.side_effect = [update_result(), update_result(status)]
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _service(client).set_payload("c", {"flat": 1, "metadata.unitKind": "symbol"}, _filter())
    assert (caught.value.op, caught.value.status) == ("set_payload", status.value)
    assert client.set_payload.await_count == 2
    assert counter.incs == [("set_payload", "completed"), ("set_payload", status.value)]
