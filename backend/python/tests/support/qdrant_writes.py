"""A mocked Qdrant client whose waited writes answer ``completed``, as a healthy server does."""
from __future__ import annotations

from unittest.mock import AsyncMock

from qdrant_client.http.models import UpdateResult, UpdateStatus

WRITE_METHODS = ("upsert", "delete", "overwrite_payload", "set_payload")


def update_result(status: UpdateStatus = UpdateStatus.COMPLETED) -> UpdateResult:
    return UpdateResult(operation_id=1, status=status)


def completed_client() -> AsyncMock:
    client = AsyncMock()
    for name in WRITE_METHODS:
        getattr(client, name).return_value = update_result()

    async def batch(*, update_operations, **_kw):  # noqa: ANN202
        return [update_result() for _ in update_operations]

    client.batch_update_points.side_effect = batch
    return client
