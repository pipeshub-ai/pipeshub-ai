"""PostgreSQL runtime tests (key-value store, work queue). They need a migrated database; without one they skip.

``PG_RUNTIME_TEST_URL`` is the login DSN of a service role (``pipeshub_connectors_login``) on a database migrated to the heads
(``python -m db.migrate``), reached directly (no pooler), e.g. ``postgresql://pipeshub_connectors_login@127.0.0.1:5432/pipeshub``.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest

from app.services import pg_runtime
from app.services.pg_runtime import RuntimeDb
from tests.integration.org_context_enforced import enforced_org_context  # noqa: F401  (autouse: enforce, no violation)
from tests.support.require_service import missing

URL = os.environ.get("PG_RUNTIME_TEST_URL", "")
INDEXING_URL = os.environ.get("PG_TEST_INDEXING_URL", "")
QUERY_URL = os.environ.get("PG_QUERY_URL", "")
#: The service the runtime connects as: it must be the role of the login in ``PG_RUNTIME_TEST_URL`` (the indexing service runs
#: the coalesced re-purge window, so that file also runs as ``indexing``: see pg-runtime.yml).
SERVICE = os.environ.get("PG_RUNTIME_TEST_SERVICE", "connectors")


@pytest.fixture(autouse=True)
async def _close_runtime_databases() -> AsyncIterator[None]:
    """The databases a test's ``RuntimeDb`` objects share live as long as its event loop. Closed while that loop still runs: left to
    the next test, their connections add up to more than the server takes."""
    yield
    unclosed: list[Exception] = []
    for started in pg_runtime._SHARED.pop(asyncio.get_running_loop(), {}).values():
        try:
            db = await started
        except Exception:      # a start that failed is its test's to report
            continue
        try:
            async with asyncio.timeout(10):
                await db.close()
        except Exception as exc:      # the other databases are closed all the same, then the test fails
            unclosed.append(exc)
    if unclosed:
        raise ExceptionGroup("a database this test opened did not close", unclosed)


@pytest.fixture
async def runtime(monkeypatch) -> RuntimeDb:
    if not URL:
        missing("PG_RUNTIME_TEST_URL is not set")
    monkeypatch.setenv("PG_CORE_URL", URL)
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", SERVICE)
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    return RuntimeDb()


@pytest.fixture
async def indexing_runtime(monkeypatch) -> RuntimeDb:
    """The database runtime as the indexing service: it writes the precision pins (with the epoch keys around them), and under
    ``PG_KV_ACCESS=enforce`` only its role may write ``/services/vectordb/embedding_pin/``. ``PG_TEST_INDEXING_URL`` is its login DSN."""
    if not INDEXING_URL:
        missing("PG_TEST_INDEXING_URL is not set")
    monkeypatch.setenv("PG_CORE_URL", INDEXING_URL)
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", "indexing")
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    return RuntimeDb()


@pytest.fixture
async def query_runtime(monkeypatch) -> RuntimeDb:
    """The database runtime as the query service (its login is ``PG_QUERY_URL``, which ``scripts/prepare_pg_test_db.sh`` exports)."""
    if not QUERY_URL:
        missing("PG_QUERY_URL is not set")
    monkeypatch.setenv("PG_CORE_URL", QUERY_URL)
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", "query")
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    return RuntimeDb()


@pytest.fixture
def uid() -> str:
    return uuid.uuid4().hex[:10]
