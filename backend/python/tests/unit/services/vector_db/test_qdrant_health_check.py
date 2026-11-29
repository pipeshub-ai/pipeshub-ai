"""Qdrant's health check against the real client's method set.

The client is an autospec of ``AsyncQdrantClient``, so a call to a method the
pinned client does not have fails here instead of being read as "no version".
"""

import logging
from unittest.mock import create_autospec

import pytest

pytest.importorskip("qdrant_client", reason="qdrant_client not installed")

from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import (
    CollectionDescription,
    CollectionsResponse,
    VersionInfo,
)

from app.services.vector_db.models import HealthStatus
from app.services.vector_db.qdrant.config import QdrantConfig
from app.services.vector_db.qdrant.qdrant import QdrantService

_SECRET_DETAIL = "connection refused by qdrant.internal:6334 api-key=abc123"


def _service() -> tuple[QdrantService, AsyncQdrantClient]:
    client = create_autospec(AsyncQdrantClient, instance=True)
    client.get_collections.return_value = CollectionsResponse(
        collections=[CollectionDescription(name="records"), CollectionDescription(name="other")]
    )
    client.info.return_value = VersionInfo(title="qdrant - vector search engine", version="1.20.0", commit=None)
    service = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="", prefer_grpc=False, https=False, timeout=5))
    service.client = client
    return service, client


@pytest.mark.asyncio
async def test_a_reachable_server_reports_healthy_with_its_version() -> None:
    service, _ = _service()

    health = await service.health_check()

    assert health.status == HealthStatus.HEALTHY
    assert health.server_version == "1.20.0"
    assert health.message == "2 collection(s) visible"


@pytest.mark.asyncio
async def test_server_version_reads_the_version_the_server_reports() -> None:
    service, client = _service()

    assert await service.server_version() == "1.20.0"
    client.info.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_an_unreadable_version_keeps_the_server_healthy_and_logs_no_error_text(caplog) -> None:
    service, client = _service()
    client.info.side_effect = ConnectionError(_SECRET_DETAIL)

    with caplog.at_level(logging.DEBUG, logger="qdrant_service"):
        health = await service.health_check()

    assert health.status == HealthStatus.HEALTHY
    assert health.server_version is None
    lines = [r for r in caplog.records if r.name == "qdrant_service"]
    assert len(lines) == 1
    assert lines[0].levelno == logging.DEBUG
    assert "ConnectionError" in lines[0].getMessage()
    assert _SECRET_DETAIL not in caplog.text
    assert "api-key" not in caplog.text


@pytest.mark.asyncio
async def test_a_blank_version_is_reported_as_unknown() -> None:
    service, client = _service()
    client.info.return_value = VersionInfo(title="qdrant", version="", commit=None)

    assert await service.server_version() is None
    assert (await service.health_check()).server_version is None


@pytest.mark.asyncio
async def test_without_a_client_the_version_is_unknown_and_the_check_unhealthy() -> None:
    service = QdrantService(QdrantConfig(host="localhost", port=6333, api_key="", prefer_grpc=False, https=False, timeout=5))

    assert await service.server_version() is None
    assert (await service.health_check()).status == HealthStatus.UNHEALTHY
