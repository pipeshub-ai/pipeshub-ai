"""A Qdrant write the server did not complete is an error: only ``completed`` means the points are applied."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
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
from app.services.vector_db.qdrant.write_status import WRITE_STATUS
from app.services.vector_db.traffic import transient_failure_kind
from tests.support.qdrant_writes import completed_client, update_result

ORG = "a" * 24
BAD = [UpdateStatus.WAIT_TIMEOUT, UpdateStatus.ACKNOWLEDGED]


def _service(client) -> QdrantService:
    svc = QdrantService(QdrantConfig("localhost", 6333, "", True, False, 180))
    svc.client = client
    return svc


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
async def test_non_completed_status_raises(name: str, status: UpdateStatus) -> None:
    run, op = OPS[name]
    result = [update_result(status)] if name == "batch_update_points" else update_result(status)
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await run(_service(_client_returning(METHOD[name], result)))
    assert (caught.value.op, caught.value.status) == (op, status.value)


@pytest.mark.parametrize("name", OPS)
async def test_completed_passes_and_is_counted(name: str) -> None:
    run, op = OPS[name]
    WRITE_STATUS._metric.clear()
    await run(_service(completed_client()))
    assert WRITE_STATUS._metric.labels(op, "completed")._value.get() >= 1


async def test_one_failed_element_of_a_batch_fails_the_call() -> None:
    client = _client_returning("batch_update_points", [update_result(), update_result(UpdateStatus.WAIT_TIMEOUT)])
    with pytest.raises(VectorWriteNotCompleted):
        await _batch(_service(client))


async def test_a_result_without_a_status_is_not_completed() -> None:
    client = _client_returning("upsert", object())
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _upsert(_service(client))
    assert caught.value.status == "unknown"


async def test_clock_rejected_value_error_is_mapped() -> None:
    client = completed_client()
    client.upsert.side_effect = ValueError("invalid UpdateStatus model: 3")
    with pytest.raises(VectorWriteNotCompleted) as caught:
        await _upsert(_service(client))
    assert caught.value.status == "clock_rejected"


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
