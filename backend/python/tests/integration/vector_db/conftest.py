"""
Shared fixtures for vector DB integration tests.

These tests require running Docker services:
  docker compose -f tests/integration/compose/vector-db.yml up -d

Run integration tests explicitly, naming each backend to use; one whose host
variable is unset is skipped:
  QDRANT_HOST=localhost REDIS_VECTOR_HOST=localhost OPENSEARCH_HOST=localhost \\
    pytest tests/integration/vector_db/ -m integration --timeout=120

Each provider has a dedicated integration module; shared scenarios live in
``test_contract_integration.py``.

Environment variables used:
  REDIS_VECTOR_HOST     (required for Redis)
  REDIS_VECTOR_PORT     (default: 6399)
  OPENSEARCH_HOST       (required for OpenSearch)
  OPENSEARCH_PORT       (default: 9299)
  QDRANT_HOST           (required for Qdrant)
  QDRANT_PORT           (the REST port; default QDRANT_IT_PORT, else 6333. Not the gRPC port: the record index
                         and the other REST calls go to it)
  QDRANT_GRPC_PORT      (default: 6334)
  QDRANT_PREFER_GRPC    (default: true; false talks REST to QDRANT_PORT only)
"""

import os

import pytest

from app.services.vector_db.models import HealthStatus
from tests.support import it_backends
from tests.support.exact_at_cap import deselect_exact_at_cap

# The writers read the epoch of their collection; a test that stands in a mock for the configuration service gets a fixed token.
from tests.support.mock_config_epoch import (
    _epoch_of_a_collection_whose_config_is_a_mock,  # noqa: F401  (autouse)
)

# ---------------------------------------------------------------------------
# Helper: unique collection names per test run
# ---------------------------------------------------------------------------

def make_collection(prefix: str = "test") -> str:
    """Generate a unique-ish test collection name."""
    import uuid
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


async def _connect_or_skip(svc, label: str, host: str, port: int) -> None:
    """Connect and verify the server is reachable; skip the module otherwise.

    Provider ``connect()`` may only load config (lazy client). A follow-up
    health check is what actually proves the Docker service is up.
    """
    try:
        await svc.connect()
        health = await svc.health_check()
    except Exception as exc:
        pytest.skip(f"{label} not available at {host}:{port} — {exc}")
    if health.status == HealthStatus.UNHEALTHY:
        pytest.skip(f"{label} not available at {host}:{port} — {health.message}")


# The service fixtures are module-scoped and their clients bind to the loop
# they were created on, so every test module that uses them must run on
# ``pytest.mark.asyncio(loop_scope="module")``.

# ---------------------------------------------------------------------------
# Redis provider fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
async def redis_service():
    """Connect to Redis vector service; skip if unavailable."""
    pytest.importorskip("redis", reason="redis package not installed")
    from app.services.vector_db.redis.config import RedisVectorConfig
    from app.services.vector_db.redis.redis_vector import RedisVectorService

    host = it_backends.endpoint("REDIS_VECTOR_HOST")
    port = int(os.environ.get("REDIS_VECTOR_PORT", "6399"))
    config = RedisVectorConfig(host=host, port=port)
    svc = RedisVectorService(config)
    await _connect_or_skip(svc, "Redis", host, port)
    yield svc
    await svc.disconnect()


# ---------------------------------------------------------------------------
# OpenSearch provider fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
async def opensearch_service():
    """Connect to OpenSearch vector service; skip if unavailable."""
    pytest.importorskip("opensearchpy", reason="opensearch-py package not installed")
    from app.services.vector_db.opensearch.config import OpenSearchConfig
    from app.services.vector_db.opensearch.opensearch import OpenSearchService

    host = it_backends.endpoint("OPENSEARCH_HOST")
    port = int(os.environ.get("OPENSEARCH_PORT", "9299"))
    config = OpenSearchConfig(
        host=host,
        port=port,
        username="admin",
        password="admin",
        use_ssl=False,
        verify_certs=False,
    )
    svc = OpenSearchService(config)
    await _connect_or_skip(svc, "OpenSearch", host, port)
    yield svc
    await svc.disconnect()


# ---------------------------------------------------------------------------
# Qdrant provider fixture
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
async def qdrant_service():
    """Connect to Qdrant vector service; skip if unavailable."""
    pytest.importorskip("qdrant_client", reason="qdrant_client package not installed")
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    host = it_backends.endpoint("QDRANT_HOST")
    # `port` is the REST port, `grpc_port` the gRPC one, as in production (QDRANT_PORT 6333, QDRANT_GRPC_PORT 6334).
    port = int(os.environ.get("QDRANT_PORT") or os.environ.get("QDRANT_IT_PORT") or "6333")
    # "false" keeps a test container on other ports off whatever else listens on 6334.
    prefer_grpc = os.environ.get("QDRANT_PREFER_GRPC", "true").strip().lower() not in {"0", "false", "no"}
    config = QdrantConfig.from_dict({"host": host, "port": port, "prefer_grpc": prefer_grpc,
                                   "grpc_port": int(os.environ.get("QDRANT_GRPC_PORT") or "6334")})
    svc = QdrantService(config)
    await _connect_or_skip(svc, "Qdrant", host, port)
    yield svc
    await svc.disconnect()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    deselect_exact_at_cap(config, items)
