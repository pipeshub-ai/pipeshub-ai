"""The attribute catalog's v1 seal (tests/support/catalog_seal_cases.py) against a real Redis and a real etcd, through the
configuration service and the encrypted store as the services run them. PostgreSQL runs the same cases in
tests/integration/pg_runtime/test_catalog_seal_pg.py.

Needs Docker. A backend whose variable is set (CI) but cannot be reached fails the test; with the variable unset the
test is skipped (kv_backends.py):

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.kv.yml up -d --wait
  cd backend/python && REDIS_IT_HOST=127.0.0.1 REDIS_IT_PORT=6390 ETCD_IT_URL=http://127.0.0.1:2389 \
    pytest tests/integration/kv/test_catalog_seal_it.py -m integration
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService
from tests.support.catalog_seal_cases import CASES

from .kv_backends import ETCD_URL, REDIS_HOST, REDIS_PORT, require

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="function")]

log = logging.getLogger("catalog-seal-it")


@pytest.fixture(params=["redis", "etcd"])
async def config(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConfigurationService]:
    backend = request.param
    require(backend)
    monkeypatch.setenv("SECRET_KEY", "catalog-seal-it-key")
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")  # a key this short
    monkeypatch.setenv("KV_STORE_TYPE", backend)
    if backend == "redis":
        monkeypatch.setenv("REDIS_HOST", REDIS_HOST)
        monkeypatch.setenv("REDIS_PORT", str(REDIS_PORT))
        monkeypatch.setenv("REDIS_KV_PREFIX", f"catalog-seal-it:{uuid.uuid4().hex}:")
    else:
        monkeypatch.setenv("ETCD_URL", ETCD_URL)
    # The change-watch thread is not under test; the cipher is built from this test's key.
    monkeypatch.setattr(ConfigurationService, "_start_watch", lambda self: None)
    monkeypatch.setattr(EncryptionService, "_instance", None)
    service = ConfigurationService(log, EncryptedKeyValueStore(log))
    yield service
    await service.close()


@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_v1_seal(config: ConfigurationService, case: str) -> None:
    await CASES[case](config, f"seal-it-{uuid.uuid4().hex[:12]}")
